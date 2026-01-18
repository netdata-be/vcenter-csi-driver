import tools.disks
import tools.diskmanager
import csi_pb2
import csi_pb2_grpc
import logging
import os
from tools.version import VERSION

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

class VSphereDiskIdentityServicer(csi_pb2_grpc.IdentityServicer):
    """Provides methods that implement functionality of route guide server."""
    def GetPluginInfo(self, request, context):
        logger.info('identity.get_plugin_info')
        obj = csi_pb2.GetPluginInfoResponse()
        obj.name='cloudli_vmware'
        obj.vendor_version=VERSION
        return obj
    def GetPluginCapabilities(self, request, context):
        logger.info('identity.get_plugin_capabilities')

        response = csi_pb2.GetPluginCapabilitiesResponse()
        controller_service = csi_pb2.PluginCapability.Service(type=1)
        capability = csi_pb2.PluginCapability(service=controller_service)
        response.capabilities.append(capability)
        return response
    def Probe(self,request,context):
        logger.debug('identity.probe')
        obj = tools.diskmanager.DiskManager()
        obj.ping()
        return csi_pb2.ProbeResponse()
