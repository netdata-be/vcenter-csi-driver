from concurrent import futures

import tools.vspheredisknodeservicer
import tools.vspherediskcontrollerservicer
import tools.vspherediskidentityservicer

import logging

import os 
import sys

import grpc

import csi_pb2
import csi_pb2_grpc
from tools.version import VERSION

obj = csi_pb2.GetPluginInfoResponse
obj.name='cloudli_vmware'
obj.vendor_version=VERSION

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

if __name__ == '__main__':
    endpoint = os.environ.get('CSI_ENDPOINT','unix:csi.sock' )
    node_enabled = os.getenv("CSI_NODE", "1")
    controller_enabled = os.getenv("CSI_CONTROLLER", "1")
    logger.info(
        "server.config vmware_cluster=%s default_datastore=%s datacenter=%s disk_provisioning_type=%s",
        os.getenv("VMWARE_CLUSTER", "<unset>"),
        os.getenv("VMWARE_DATASTORE", "<unset>"),
        os.getenv("VMWARE_DATACENTER", "<unset>"),
        os.getenv("PROVISIONING_TYPE", "eagerZeroedThick"),
    )
    logger.info("server.start endpoint=%s node_enabled=%s controller_enabled=%s version=%s", endpoint, node_enabled, controller_enabled, VERSION)

    monolith = grpc.server(futures.ThreadPoolExecutor(max_workers=1))

    # Add identity service - common services between Node and service 
    csi_pb2_grpc.add_IdentityServicer_to_server( tools.vspherediskidentityservicer.VSphereDiskIdentityServicer(), monolith )

    # Add node service - needed to publishing and unpublishing volumes ( 2 minimum requirements for this setup )
    if os.getenv( "CSI_NODE", "1" ):
        csi_pb2_grpc.add_NodeServicer_to_server( tools.vspheredisknodeservicer.VSphereDiskNodeServicer(), monolith )

    # All Controller, this implements volume creation/deletion and other cluster level tasks
    if os.getenv( "CSI_CONTROLLER", "1" ):
        csi_pb2_grpc.add_ControllerServicer_to_server( tools.vspherediskcontrollerservicer.VSphereDiskControllerServicer(), monolith )  
    
    monolith.add_insecure_port( endpoint )
    monolith.start()
    logger.info("server.started endpoint=%s", endpoint)
    monolith.wait_for_termination()
    logger.info("server.stopped endpoint=%s", endpoint)
