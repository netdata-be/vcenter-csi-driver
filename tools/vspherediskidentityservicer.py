import tools.disks
import tools.diskmanager
import tools.metrics
import tools.errors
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
    
    @tools.metrics.track_rpc_call('Identity')
    @tools.errors.handle_vcenter_errors
    def GetPluginInfo(self, request, context):
        logger.info('identity.get_plugin_info')
        obj = csi_pb2.GetPluginInfoResponse()
        obj.name='cloudli_vmware'
        obj.vendor_version=VERSION
        return obj
    
    @tools.metrics.track_rpc_call('Identity')
    @tools.errors.handle_vcenter_errors
    def GetPluginCapabilities(self, request, context):
        logger.info('identity.get_plugin_capabilities')

        response = csi_pb2.GetPluginCapabilitiesResponse()
        controller_service = csi_pb2.PluginCapability.Service(type=1)
        capability = csi_pb2.PluginCapability(service=controller_service)
        response.capabilities.append(capability)
        return response
    
    @tools.metrics.track_rpc_call('Identity')
    @tools.errors.handle_vcenter_errors
    def Probe(self,request,context):
        logger.debug('identity.probe')
        tools.diskmanager.check_vcenter(timeout=float(os.getenv('VCENTER_PROBE_TIMEOUT', '2')))
        response = csi_pb2.ProbeResponse()
        response.ready.value = True
        return response
