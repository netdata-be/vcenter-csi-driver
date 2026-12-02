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
import socket
from pyVmomi import vim

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

def _lower_volume_context(request):
    """Return lower-cased volume_context dict, tolerating missing field."""
    raw_ctx = getattr(request, "volume_context", None) or {}
    if hasattr(raw_ctx, "items"):
        return {k.lower(): v for k, v in raw_ctx.items()}
    return {}

class VSphereDiskNodeServicer(csi_pb2_grpc.NodeServicer):
    """Provides methods that implement functionality of route guide server."""
    
    @tools.metrics.track_rpc_call('Node')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def NodeGetInfo( self, request, context ):
        response = csi_pb2.NodeGetInfoResponse()
        response.node_id = os.getenv('VMWARE_HOSTNAME', socket.gethostname())
        response.max_volumes_per_node = 15
        tools.metrics.set_node_max_volumes(15)
        logger.info("node.get_info the CO registers this node: node_id=%s (the vCenter VM name volumes are attached to), "
                    "max_volumes_per_node=%s", response.node_id, response.max_volumes_per_node)

        return response

    @tools.metrics.track_rpc_call('Node')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def NodeUnpublishVolume( self, request, context):
        logger.info("node.unpublish_volume volume_id=%s target=%s", request.volume_id, request.target_path)
        logger.debug("node.unpublish_volume.request %s", request)
        volume_ctx = _lower_volume_context(request)
        datastore_name = volume_ctx.get("vmware_datastore")

        obj = tools.diskmanager.DiskManager(datastore_name=datastore_name)
        try:
            obj.umountDisk( request.volume_id, request.target_path )
        except FileNotFoundError:
            logger.info("node.unpublish_volume already_detached volume_id=%s", request.volume_id)
            tools.metrics.track_idempotent_operation('unpublish', 'already_detached')
        tools.metrics.track_volume_operation('unpublish', status='success')
        return csi_pb2.NodeUnpublishVolumeResponse()
        
    @tools.metrics.track_rpc_call('Node')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def NodePublishVolume( self, request, context):
        logger.info("node.publish_volume volume_id=%s target=%s", request.volume_id, request.target_path)
        logger.debug("node.publish_volume.request %s", request)
        if not request.volume_capability:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Volume capability is required")
        if request.volume_capability.WhichOneof("access_type") != "mount":
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Only mount access type is supported")

        volume_ctx = _lower_volume_context(request)
        datastore_name = volume_ctx.get("vmware_datastore")

        fs_input = request.volume_capability.mount.fs_type if request.volume_capability.mount.fs_type else None
        try:
            resolved_fs = tools.disks._resolve_fs_type(fs_input)
        except ValueError as exc:
            logger.error("node.publish_volume invalid_fs volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))

        multi_writer = request.volume_capability.access_mode.mode == csi_pb2.VolumeCapability.AccessMode.MULTI_NODE_MULTI_WRITER
        if multi_writer and not tools.disks._supports_multi_writer(resolved_fs):
            context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"MULTI_NODE_MULTI_WRITER requires a cluster filesystem. "
                f"Requested '{resolved_fs}' does not support concurrent multi-node writes. "
                f"Use fs_type=gfs2."
            )

        fs_type = fs_input or resolved_fs
        mount_flags = list(request.volume_capability.mount.mount_flags)
        obj = tools.diskmanager.DiskManager(datastore_name=datastore_name)
        try:
            obj.mountDisk( request.volume_id, request.target_path, fs_type=fs_type, mount_flags=mount_flags, multi_writer=multi_writer, grpc_context=context )
        except FileNotFoundError as exc:
            logger.error("node.publish_volume not_found volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.NOT_FOUND, str(exc))
        except ValueError as exc:
            logger.error("node.publish_volume invalid volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        except tools.disks.FileLockedException as exc:
            logger.error("node.publish_volume file_locked volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.ABORTED, f"Failed to publish volume: {exc}")
        except vim.fault.InvalidState as exc:
            for fault_msg in getattr(exc, 'faultMessage', []):
                if fault_msg.key == 'vim.hostd.vmsvc.cbt.fcdCbtMismatch':
                    vmdk_path = next((a.value for a in fault_msg.arg if a.key == 'path'), 'unknown')
                    logger.error("node.publish_volume cbt_mismatch volume_id=%s disk=%s", request.volume_id, vmdk_path)
                    context.abort(
                        grpc.StatusCode.INTERNAL,
                        f"Cannot attach volume '{request.volume_id}': CBT mismatch on disk {vmdk_path}. "
                        f"A snapshot cycle was attempted automatically to activate CBT on the VM, but the attach still failed. "
                        f"Check vCenter tasks for errors on the VM, or disable CBT on the FCD manually: "
                        f"govc disk.update -cbt=false <disk-id>."
                    )
            logger.error("node.publish_volume invalid_state volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to publish volume: {exc}")
        except Exception as exc:
            logger.error("node.publish_volume failed volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to publish volume: {exc}")
        tools.metrics.track_volume_operation('publish', status='success')
        return csi_pb2.NodePublishVolumeResponse()
    
    @tools.metrics.track_rpc_call('Node')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def NodeGetCapabilities(self, request, context):
        response = csi_pb2.NodeGetCapabilitiesResponse()

        capability_rpc = csi_pb2.NodeServiceCapability.RPC(type=3)
        capability = csi_pb2.NodeServiceCapability(rpc=capability_rpc)
        response.capabilities.append(capability)

        names = [csi_pb2.NodeServiceCapability.RPC.Type.Name(c.rpc.type) for c in response.capabilities]
        logger.debug("node.get_capabilities the CO asks which node operations this plugin supports "
                     "(Nomad repeats this every ~30s); answered: %s", ", ".join(names))
        return response

    @tools.metrics.track_rpc_call('Node')
    @tools.errors.handle_vcenter_errors
    @tools.concurrency.serialized
    def NodeExpandVolume(self, request, context):
        logger.info("node.expand_volume volume_id=%s volume_path=%s staging_path=%s", request.volume_id, request.volume_path, request.staging_target_path)
        logger.debug("node.expand_volume.request %s", request)

        if not request.volume_id:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "volume_id is required")

        mount_path = request.volume_path or request.staging_target_path
        if not mount_path:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "volume_path or staging_target_path is required")

        mount_path = os.path.abspath(mount_path)

        mount_entry = None
        with open("/proc/mounts", "r") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                device, target, fs_type = parts[0], parts[1], parts[2]
                if target == mount_path:
                    mount_entry = (device, fs_type)
                    break

        if mount_entry is None:
            logger.error("node.expand_volume mount_not_found volume_id=%s path=%s", request.volume_id, mount_path)
            context.abort(grpc.StatusCode.NOT_FOUND, f"Mount point '{mount_path}' not found")

        device, fs_type = mount_entry
        if fs_type not in tools.disks._SUPPORTED_FS:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, f"Unsupported filesystem type '{fs_type}' for expansion")

        logger.info("node.expand_volume grow volume_id=%s device=%s fs=%s", request.volume_id, device, fs_type)
        device_basename = os.path.basename(device)
        unit_number = None
        if device_basename.startswith("sd") and len(device_basename) >= 3 and device_basename[2].isalpha():
            unit_number = ord(device_basename[2].lower()) - ord("a")
            if 0 <= unit_number < 26:
                try:
                    tools.disks.rescan_disk(unit_number)
                except Exception as exc:
                    logger.warning("node.expand_volume rescan_failed volume_id=%s device=%s error=%s", request.volume_id, device, exc)
            else:
                logger.warning("node.expand_volume rescan_skip invalid_unit volume_id=%s device=%s", request.volume_id, device)
        else:
            logger.warning("node.expand_volume rescan_skip unrecognized_device volume_id=%s device=%s", request.volume_id, device)

        result = tools.disks.grow_filesystem(device, mount_path, fs_type, mounted=True)

        if result.returncode != 0:
            stderr = result.stderr.decode() if result.stderr else ""
            logger.error("node.expand_volume failed volume_id=%s device=%s fs=%s stderr=%s", request.volume_id, device, fs_type, stderr)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to expand filesystem: {stderr.strip()}")

        stat = os.statvfs(mount_path)
        capacity_bytes = stat.f_frsize * stat.f_blocks

        logger.info("node.expand_volume complete volume_id=%s new_capacity_bytes=%s", request.volume_id, capacity_bytes)
        tools.metrics.track_volume_operation('expand', status='success')
        return csi_pb2.NodeExpandVolumeResponse(capacity_bytes=capacity_bytes)
