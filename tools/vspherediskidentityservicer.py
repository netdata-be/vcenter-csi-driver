import tools.disks
import tools.diskmanager
import tools.metrics
import tools.errors
import csi_pb2
import csi_pb2_grpc
import logging
import tools.logutil
import os
import threading
import time
from tools.version import VERSION

tools.logutil.setup_logging()
logger = logging.getLogger(__name__)

_started_at = time.time()
_healthy = None  # None until the first probe, then True/False
_health_lock = threading.Lock()


def _set_health(healthy, reason=None, received_at=None):
    """Log only when the plugin's health changes, not on every probe."""
    global _healthy
    with _health_lock:
        previous = _healthy
        if previous == healthy:
            return
        _healthy = healthy
    if healthy and previous is None:
        # Most of the time before the first probe is Nomad waiting; it probes on its own schedule.
        received_at = received_at or time.time()
        logger.info("plugin.healthy first probe received %.1fs after start (Nomad probes on its own schedule), "
                    "answered in %.1fs; ready to serve volumes",
                    received_at - _started_at, time.time() - received_at)
    elif healthy:
        logger.info("plugin.healthy probe succeeds again")
    else:
        logger.warning("plugin.unhealthy probe fails: %s", reason)


class VSphereDiskIdentityServicer(csi_pb2_grpc.IdentityServicer):
    """Provides methods that implement functionality of route guide server."""
    
    @tools.metrics.track_rpc_call('Identity')
    @tools.errors.handle_vcenter_errors
    def GetPluginInfo(self, request, context):
        obj = csi_pb2.GetPluginInfoResponse()
        obj.name='cloudli_vmware'
        obj.vendor_version=VERSION
        logger.debug("csi.get_plugin_info Nomad asks the plugin name and version (at registration); "
                     "answered: name=%s version=%s", obj.name, obj.vendor_version)
        return obj
    
    @tools.metrics.track_rpc_call('Identity')
    @tools.errors.handle_vcenter_errors
    def GetPluginCapabilities(self, request, context):
        response = csi_pb2.GetPluginCapabilitiesResponse()
        controller_service = csi_pb2.PluginCapability.Service(type=1)
        capability = csi_pb2.PluginCapability(service=controller_service)
        response.capabilities.append(capability)
        names = [csi_pb2.PluginCapability.Service.Type.Name(c.service.type) for c in response.capabilities]
        logger.debug("csi.get_plugin_capabilities Nomad asks which services this plugin offers "
                     "(at registration); answered: %s", ", ".join(names))
        return response
    
    @tools.metrics.track_rpc_call('Identity')
    @tools.errors.handle_vcenter_errors
    def Probe(self,request,context):
        received_at = time.time()
        logger.debug("csi.probe Nomad checks whether the plugin is healthy (checks the vCenter session)")
        try:
            tools.diskmanager.check_vcenter(timeout=float(os.getenv('VCENTER_PROBE_TIMEOUT', '2')))
        except Exception as exc:
            _set_health(False, exc)
            raise
        _set_health(True, received_at=received_at)
        response = csi_pb2.ProbeResponse()
        response.ready.value = True
        return response
