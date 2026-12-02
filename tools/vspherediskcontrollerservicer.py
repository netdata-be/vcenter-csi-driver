import tools.disks
import tools.diskmanager
import tools.metrics
import tools.errors
import tools.concurrency
import csi_pb2
import csi_pb2_grpc
import grpc
import logging
import os

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)


class VSphereDiskControllerServicer(csi_pb2_grpc.ControllerServicer):
    """Provides methods that implement functionality of route guide server."""
    
    @tools.metrics.track_rpc_call('Controller')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def ControllerGetCapabilities( self,request,context):
        response = csi_pb2.ControllerGetCapabilitiesResponse()

        # Only advertise capabilities that are actually implemented; publish/unpublish is node-only.
        for cap_type in (1, 3, 9):
            capability_rpc = csi_pb2.ControllerServiceCapability.RPC(type=cap_type)
            capability = csi_pb2.ControllerServiceCapability(rpc=capability_rpc)
            response.capabilities.append(capability)

        names = [csi_pb2.ControllerServiceCapability.RPC.Type.Name(c.rpc.type) for c in response.capabilities]
        logger.debug("controller.get_capabilities the CO asks which controller operations this plugin supports "
                     "(Nomad repeats this every ~30s); answered: %s", ", ".join(names))
        return response
    
    @tools.metrics.track_rpc_call('Controller')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def ListVolumes(self,request,context):
        logger.info('controller.list_volumes max_entries=%s starting_token=%s', request.max_entries, request.starting_token)
        folder = os.getenv('VMWARE_FOLDER', 'fcd/').strip()
        if folder and not folder.endswith('/'):
            folder = f"{folder}/"

        offset = 0
        if request.starting_token:
            try:
                offset = int(request.starting_token)
            except ValueError:
                context.abort(grpc.StatusCode.INVALID_ARGUMENT, "starting_token must be an integer offset")
        if offset < 0:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "starting_token must be non-negative")

        manager = tools.diskmanager.DiskManager()
        storage = manager.storage

        datastores = [manager.datastore] if manager.datastore else manager._list_datastores()
        if not datastores:
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, "No datastores configured or found")

        def _in_configured_folder(backing_path: str) -> bool:
            if not backing_path:
                return False
            # backing paths look like "[datastore] folder/name.vmdk"
            relative = backing_path.split("]", 1)[-1].strip() if "]" in backing_path else backing_path
            return relative.startswith(folder)

        entries = []
        for datastore in datastores:
            ds_name = getattr(datastore, 'name', datastore)
            try:
                identifiers = storage.ListVStorageObject(datastore=datastore)
            except Exception as exc:
                logger.error("controller.list_volumes list_failed datastore=%s error=%s", ds_name, exc)
                continue

            for identifier in identifiers:
                try:
                    obj = storage.RetrieveVStorageObject(datastore=datastore, id=identifier)
                except Exception as exc:
                    logger.warning("controller.list_volumes retrieve_failed id=%s datastore=%s error=%s", identifier, ds_name, exc)
                    continue

                backing_path = getattr(getattr(obj.config, "backing", None), "filePath", "")
                if not _in_configured_folder(backing_path):
                    logger.debug("controller.list_volumes skip volume=%s reason=folder_mismatch path=%s expected_prefix=%s", getattr(obj.config, "name", identifier), backing_path, folder)
                    continue

                try:
                    capacity_mb = int(getattr(obj.config, "capacityInMB", 0) or 0)
                except Exception:
                    capacity_mb = 0
                volume_id = getattr(obj.config, "name", None)
                if not volume_id:
                    logger.warning("controller.list_volumes skip_missing_name id=%s path=%s", identifier, backing_path)
                    continue

                volume_context = {"vmware_datastore": ds_name} if ds_name else {}
                volume = csi_pb2.Volume(
                    capacity_bytes=capacity_mb * 1024 * 1024,
                    volume_id=volume_id,
                    volume_context=volume_context,
                )
                entries.append(csi_pb2.ListVolumesResponse.Entry(volume=volume))

        entries.sort(key=lambda entry: entry.volume.volume_id)

        if offset > len(entries):
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "starting_token is past the end of the volume list")

        max_entries = int(request.max_entries)
        end = len(entries)
        next_token = ""
        if max_entries > 0 and (offset + max_entries) < len(entries):
            end = offset + max_entries
            next_token = str(end)

        response = csi_pb2.ListVolumesResponse(
            entries=entries[offset:end],
            next_token=next_token,
        )
        logger.info("controller.list_volumes complete returned=%s next_token=%s", len(response.entries), response.next_token)
        tools.metrics.track_volume_operation('list', status='success')
        tools.metrics.set_total_volumes(len(entries))
        return response

    @tools.metrics.track_rpc_call('Controller')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def ControllerPublishVolume(self,request,context):
        response = csi_pb2.ControllerPublishVolumeResponse()
        return response

    @tools.metrics.track_rpc_call('Controller')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def ControllerUnpublishVolume(self,request,context):
        response = csi_pb2.ControllerUnpublishVolumeResponse()
        return response

    @tools.metrics.track_rpc_call('Controller')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def CreateVolume(self, request, context):
        logger.info("controller.create_volume name=%s capacity_bytes=%s", request.name, request.capacity_range.limit_bytes)
        logger.debug("controller.create_volume.request %s", request)
        size=request.capacity_range.limit_bytes

        params = {k.lower(): v for k, v in request.parameters.items()}
        datastore_name = params.get("vmware_datastore") or params.get("datastore")
        provisioning_type = params.get("provisioning_type") or os.getenv("PROVISIONING_TYPE", "eagerZeroedThick")

        fs_type = None
        multi_writer = False
        for capability in request.volume_capabilities:
            if capability.WhichOneof("access_type") != "mount":
                continue
            fs_candidate = capability.mount.fs_type
            resolved_fs = tools.disks._resolve_fs_type(fs_candidate)
            if capability.access_mode.mode == csi_pb2.VolumeCapability.AccessMode.MULTI_NODE_MULTI_WRITER:
                multi_writer = True
                if resolved_fs != "xfs":
                    context.abort(grpc.StatusCode.INVALID_ARGUMENT, "MULTI_NODE_MULTI_WRITER requires fs_type=xfs")
            if fs_type is None and fs_candidate:
                fs_type = fs_candidate
        if multi_writer and provisioning_type.lower() != "eagerzeroedthick":
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "MULTI_NODE_MULTI_WRITER requires provisioning_type=eagerZeroedThick")
        logger.info("controller.create_volume fs_type=%s provisioning_type=%s multi_writer=%s", fs_type, provisioning_type, multi_writer)

        obj = None
        try:
            obj = tools.diskmanager.DiskManager(datastore_name=datastore_name, provisioning_type=provisioning_type)
            if not obj.datastore:
                available = obj._available_datastores_str()
                context.abort(grpc.StatusCode.FAILED_PRECONDITION, f"Datastore '{datastore_name or '<unspecified>'}' not found. Available datastores: {available}")
        except tools.errors.VCenterConnectionError:
            raise
        except Exception as exc:
            logger.error("controller.create_volume datastore_error name=%s error=%s", request.name, exc)
            available = ""
            try:
                available = tools.diskmanager.available_datastores_str_safe()
            except Exception:
                available = "<unknown>"
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, f"Datastore '{datastore_name or '<unspecified>'}' not found. Available datastores: {available}")

        # Return a stable ID so callers can reference the volume later
        volume_context = {}
        if obj.datastore_name:
            volume_context["vmware_datastore"] = obj.datastore_name
        x = csi_pb2.Volume(capacity_bytes=size, volume_id=request.name, volume_context=volume_context)
        r = csi_pb2.CreateVolumeResponse(volume=x)
        
        obj.createDisk( 'NomadStore/', request.name, size, fs_type=fs_type )
        tools.metrics.track_volume_operation('create', status='success')
        tools.metrics.observe_volume_size(size)
        
        return r
    
    @tools.metrics.track_rpc_call('Controller')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def DeleteVolume(self, request, context):
        
        logger.info('controller.delete_volume volume_id=%s', request.volume_id)
        logger.debug("controller.delete_volume.request %s", request)
        r = csi_pb2.DeleteVolumeResponse()
        
        obj = tools.diskmanager.DiskManager()

        try:
            obj.removeDisk( 'NomadStore/', request.volume_id )
        except PermissionError as exc:
            # Some environments report NoPermission even when the disk is already gone.
            try:
                disk_missing = tools.disks.find_disk(
                    obj.content,
                    obj.content.vStorageObjectManager,
                    obj.datastore,
                    request.volume_id,
                    raw=True,
                ) is None
            except Exception:
                disk_missing = False

            if disk_missing:
                logger.warning("controller.delete_volume permission_ignored volume_id=%s reason=disk_already_deleted", request.volume_id)
            else:
                logger.error("controller.delete_volume permission_denied volume_id=%s error=%s", request.volume_id, exc)
                context.abort(grpc.StatusCode.PERMISSION_DENIED, str(exc))
        except Exception as exc:
            # If the disk is gone after the error, treat as a successful, idempotent delete.
            try:
                disk_missing = tools.disks.find_disk(
                    obj.content,
                    obj.content.vStorageObjectManager,
                    obj.datastore,
                    request.volume_id,
                    raw=True,
                ) is None
            except Exception:
                disk_missing = False

            if disk_missing:
                logger.warning("controller.delete_volume ignored_error volume_id=%s reason=disk_already_deleted error=%s", request.volume_id, exc)
            else:
                logger.error("controller.delete_volume failed volume_id=%s error=%s", request.volume_id, exc)
                context.abort(grpc.StatusCode.INTERNAL, f"Failed to delete volume '{request.volume_id}': {exc}")

        tools.metrics.track_volume_operation('delete', status='success')
        return r

    @tools.metrics.track_rpc_call('Controller')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def ControllerExpandVolume(self, request, context):
        logger.info("controller.expand_volume volume_id=%s", request.volume_id)
        logger.debug("controller.expand_volume.request %s", request)

        if not request.volume_id:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "volume_id is required")
        if not request.capacity_range:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "capacity_range is required")

        required = int(request.capacity_range.required_bytes)
        limit = int(request.capacity_range.limit_bytes)
        if required < 0 or limit < 0:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "capacity_range values must be non-negative")
        if required and limit and limit < required:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "limit_bytes must be >= required_bytes")

        requested = max(required, limit)
        if requested <= 0:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Requested capacity must be greater than zero")

        manager = tools.diskmanager.DiskManager()
        try:
            new_size = manager.expandDisk(request.volume_id, requested)
        except FileNotFoundError as exc:
            logger.error("controller.expand_volume not_found volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.NOT_FOUND, str(exc))
        except ValueError as exc:
            logger.error("controller.expand_volume invalid volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        except Exception as exc:
            logger.error("controller.expand_volume failed volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to expand volume '{request.volume_id}': {exc}")

        logger.info("controller.expand_volume success volume_id=%s new_size_bytes=%s", request.volume_id, new_size)
        tools.metrics.track_volume_operation('expand', status='success')
        return csi_pb2.ControllerExpandVolumeResponse(
            capacity_bytes=new_size,
            node_expansion_required=True,
        )

    @tools.metrics.track_rpc_call('Controller')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def ValidateVolumeCapabilities(self, request, context):
        logger.info("controller.validate_volume volume_id=%s", request.volume_id)
        logger.debug("controller.validate_volume.request %s", request)

        if not request.volume_id:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "volume_id is required")
        if not request.volume_capabilities:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "volume_capabilities are required")

        params = {k.lower(): v for k, v in request.parameters.items()}
        volume_ctx = {k.lower(): v for k, v in request.volume_context.items()}
        datastore_name = volume_ctx.get("vmware_datastore") or params.get("vmware_datastore") or params.get("datastore")

        try:
            manager = tools.diskmanager.DiskManager(datastore_name=datastore_name)
            _, disk = manager._ensure_datastore_for_volume(request.volume_id)
        except FileNotFoundError as exc:
            logger.error("controller.validate_volume not_found volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.NOT_FOUND, str(exc))
        except tools.errors.VCenterConnectionError:
            raise
        except Exception as exc:
            logger.error("controller.validate_volume failed volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to validate volume '{request.volume_id}': {exc}")

        if disk is None:
            logger.error("controller.validate_volume not_found volume_id=%s", request.volume_id)
            context.abort(grpc.StatusCode.NOT_FOUND, f"Volume '{request.volume_id}' not found")

        supported_access_modes = {
            csi_pb2.VolumeCapability.AccessMode.SINGLE_NODE_WRITER,
            csi_pb2.VolumeCapability.AccessMode.SINGLE_NODE_SINGLE_WRITER,
            csi_pb2.VolumeCapability.AccessMode.SINGLE_NODE_MULTI_WRITER,
            csi_pb2.VolumeCapability.AccessMode.MULTI_NODE_MULTI_WRITER,
        }

        errors = []
        for capability in request.volume_capabilities:
            access_type = capability.WhichOneof("access_type")
            if access_type != "mount":
                errors.append("only mount access_type is supported")
                continue

            fs_candidate = capability.mount.fs_type
            try:
                resolved_fs = tools.disks._resolve_fs_type(fs_candidate)
            except ValueError as exc:
                errors.append(str(exc))
                continue

            if capability.access_mode.mode == csi_pb2.VolumeCapability.AccessMode.MULTI_NODE_MULTI_WRITER and resolved_fs != "xfs":
                errors.append("MULTI_NODE_MULTI_WRITER requires fs_type=xfs")

            if capability.access_mode.mode not in supported_access_modes:
                try:
                    mode_name = csi_pb2.VolumeCapability.AccessMode.Mode.Name(capability.access_mode.mode)
                except ValueError:
                    mode_name = str(capability.access_mode.mode)
                errors.append(f"unsupported access_mode '{mode_name}'")

        if errors:
            message = "; ".join(sorted(set(errors)))
            logger.error("controller.validate_volume unsupported volume_id=%s reason=%s", request.volume_id, message)
            return csi_pb2.ValidateVolumeCapabilitiesResponse(message=message)

        confirmed = csi_pb2.ValidateVolumeCapabilitiesResponse.Confirmed()
        confirmed.volume_capabilities.extend(request.volume_capabilities)

        logger.info("controller.validate_volume success volume_id=%s", request.volume_id)
        return csi_pb2.ValidateVolumeCapabilitiesResponse(confirmed=confirmed)
