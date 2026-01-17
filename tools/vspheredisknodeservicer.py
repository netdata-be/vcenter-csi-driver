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

class VSphereDiskNodeServicer(csi_pb2_grpc.NodeServicer):
    """Provides methods that implement functionality of route guide server."""
    def NodeGetInfo( self, request, context ):
        tmp = csi_pb2.NodeGetInfoResponse()
        tmp.node_id = 'potatoez'
        logger.info("NodeServicer.NodeGetInfo")
        tmp.max_volumes_per_node = 15

        #eprint(tmp)
        return tmp

    def NodeUnpublishVolume( self, request, context):
        logger.info("NodeUnpublishVolume for volume_id=%s target=%s", request.volume_id, request.target_path)
        logger.debug(request)
        obj = tools.diskmanager.DiskManager()
        obj.umountDisk( request.volume_id, request.target_path )
        return csi_pb2.NodeUnpublishVolumeResponse()
        
    def NodePublishVolume( self, request, context):
        logger.info("NodePublishVolume for volume_id=%s target=%s", request.volume_id, request.target_path)
        logger.debug(request)
        obj = tools.diskmanager.DiskManager()
        try:
            obj.mountDisk( request.volume_id, request.target_path  )
        except ValueError as exc:
            logger.error("Volume not found: %s", exc)
            context.abort(grpc.StatusCode.NOT_FOUND, str(exc))
        except Exception as exc:
            logger.error("Failed to publish volume %s: %s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to publish volume: {exc}")
        return csi_pb2.NodePublishVolumeResponse()
    def NodeGetCapabilities(self, request, context):

        tmp = csi_pb2.NodeGetCapabilitiesResponse()

        logger.info("NodeServicer.NodeGetCapabilities")

        return tmp
        
