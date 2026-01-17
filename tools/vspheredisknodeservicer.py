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
        logger.info("node.get_info node_id=%s", tmp.node_id)
        tmp.max_volumes_per_node = 15

        #eprint(tmp)
        return tmp

    def NodeUnpublishVolume( self, request, context):
        logger.info("node.unpublish_volume volume_id=%s target=%s", request.volume_id, request.target_path)
        logger.debug("node.unpublish_volume.request %s", request)
        obj = tools.diskmanager.DiskManager()
        obj.umountDisk( request.volume_id, request.target_path )
        return csi_pb2.NodeUnpublishVolumeResponse()
        
    def NodePublishVolume( self, request, context):
        logger.info("node.publish_volume volume_id=%s target=%s", request.volume_id, request.target_path)
        logger.debug("node.publish_volume.request %s", request)
        if not request.volume_capability:
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Volume capability is required")
        if request.volume_capability.WhichOneof("access_type") != "mount":
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Only mount access type is supported")

        fs_type = request.volume_capability.mount.fs_type if request.volume_capability.mount.fs_type else None
        mount_flags = list(request.volume_capability.mount.mount_flags)
        obj = tools.diskmanager.DiskManager()
        try:
            obj.mountDisk( request.volume_id, request.target_path, fs_type=fs_type, mount_flags=mount_flags )
        except FileNotFoundError as exc:
            logger.error("node.publish_volume not_found volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.NOT_FOUND, str(exc))
        except ValueError as exc:
            logger.error("node.publish_volume invalid volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
        except Exception as exc:
            logger.error("node.publish_volume failed volume_id=%s error=%s", request.volume_id, exc)
            context.abort(grpc.StatusCode.INTERNAL, f"Failed to publish volume: {exc}")
        return csi_pb2.NodePublishVolumeResponse()
    def NodeGetCapabilities(self, request, context):

        tmp = csi_pb2.NodeGetCapabilitiesResponse()

        logger.info("node.get_capabilities")

        return tmp
        
