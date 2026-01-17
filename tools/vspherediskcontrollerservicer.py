import tools.disks
import tools.diskmanager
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
    def ControllerGetCapabilities( self,request,context):
        logger.info("controller.get_capabilities")

        tmp=csi_pb2.ControllerGetCapabilitiesResponse()

        tmp3 = csi_pb2.ControllerServiceCapability.RPC(type=1)
        tmp2 = csi_pb2.ControllerServiceCapability(rpc=tmp3)
        tmp.capabilities.append(tmp2)

        tmp3 = csi_pb2.ControllerServiceCapability.RPC(type=2)
        tmp2 = csi_pb2.ControllerServiceCapability(rpc=tmp3)
        tmp.capabilities.append(tmp2)

        return tmp
    def ListVolumes(self,request,context):
        logger.info('controller.list_volumes')
        tmp = csi_pb2.ListVolumesResponse()
        return tmp

    def ControllerPublishVolume(self,request,context):
        tmp = csi_pb2.ControllerPublishVolumeResponse() 
        return tmp

        
    def ControllerUnpublishVolume(self,request,context):
        tmp = csi_pb2.ControllerUnpublishVolumeResponse() 
        return tmp

    def CreateVolume(self, request, context):
        logger.info("controller.create_volume name=%s capacity_bytes=%s", request.name, request.capacity_range.limit_bytes)
        logger.debug("controller.create_volume.request %s", request)
        size=request.capacity_range.limit_bytes

        fs_type = None
        for capability in request.volume_capabilities:
            if capability.WhichOneof("access_type") == "mount" and capability.mount.fs_type:
                fs_type = capability.mount.fs_type
                break
        logger.info("controller.create_volume fs_type=%s", fs_type)
        # Return a stable ID so callers can reference the volume later
        x = csi_pb2.Volume(capacity_bytes=size, volume_id=request.name)
        r = csi_pb2.CreateVolumeResponse(volume=x)
        
        obj = tools.diskmanager.DiskManager()
        
        obj.createDisk( 'NomadStore/', request.name, size, fs_type=fs_type )
        
        return r
    def DeleteVolume(self, request, context):
        
        logger.info('controller.delete_volume volume_id=%s', request.volume_id)
        logger.debug("controller.delete_volume.request %s", request)
        r = csi_pb2.DeleteVolumeResponse()
        
        obj = tools.diskmanager.DiskManager()

        try:
            obj.removeDisk( 'NomadStore/', request.volume_id )
        except PermissionError as exc:
            logger.error("controller.delete_volume permission_denied volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.PERMISSION_DENIED, str(exc))
        except Exception as exc:
            logger.error("controller.delete_volume failed volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to delete volume '{request.volume_id}': {exc}")

        return r
