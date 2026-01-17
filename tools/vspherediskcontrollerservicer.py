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
        logger.info("ControllerServicer.ControllerGetCapabilities")

        tmp=csi_pb2.ControllerGetCapabilitiesResponse()

        tmp3 = csi_pb2.ControllerServiceCapability.RPC(type=1)
        tmp2 = csi_pb2.ControllerServiceCapability(rpc=tmp3)
        tmp.capabilities.append(tmp2)

        tmp3 = csi_pb2.ControllerServiceCapability.RPC(type=2)
        tmp2 = csi_pb2.ControllerServiceCapability(rpc=tmp3)
        tmp.capabilities.append(tmp2)

        return tmp
    def ListVolumes(self,request,context):
        logger.info('ControllerServicer.ListVolumes')
        tmp = csi_pb2.ListVolumesResponse()
        return tmp

    def ControllerPublishVolume(self,request,context):
        tmp = csi_pb2.ControllerPublishVolumeResponse() 
        return tmp

        
    def ControllerUnpublishVolume(self,request,context):
        tmp = csi_pb2.ControllerUnpublishVolumeResponse() 
        return tmp

    def CreateVolume(self, request, context):
        logger.info("Received volume create command")
        logger.debug(request)
        size=request.capacity_range.limit_bytes
        logger.info("Requested size (bytes): %s", size)
        # Return a stable ID so callers can reference the volume later
        x = csi_pb2.Volume(capacity_bytes=size, volume_id=request.name)
        r = csi_pb2.CreateVolumeResponse(volume=x)
        
        obj = tools.diskmanager.DiskManager()
        
        obj.createDisk( 'NomadStore/', request.name, size )
        
        return r
    def DeleteVolume(self, request, context):
        
        logger.info('Received DeleteVolume for volume_id=%s', request.volume_id)
        logger.debug(request)
        r = csi_pb2.DeleteVolumeResponse()
        
        obj = tools.diskmanager.DiskManager()

        try:
            obj.removeDisk( 'NomadStore/', request.volume_id )
        except PermissionError as exc:
            logger.error("Permission denied deleting volume %s: %s", request.volume_id, exc)
            context.abort(grpc.StatusCode.PERMISSION_DENIED, str(exc))
        except Exception as exc:
            logger.error("Failed to delete volume %s: %s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to delete volume '{request.volume_id}': {exc}")

        return r
