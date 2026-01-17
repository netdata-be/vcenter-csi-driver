from pyVmomi import vim

import logging
import os
import socket

from tools.disks import create_disk, remove_disk,remove_fcd_from_vm,prepare_disk,get_obj,find_disk,add_fcd_to_vm,getDeviceName,mount_fcd,umount_fcd

import subprocess

from pyVim.connect import SmartConnect

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

def applyChanges( changes ):
    logger.info("applyChanges : Running %s", changes)
    
    if os.getenv('PRODUCTION') == "YES!" :
        logger.debug("Executing the command!")
        result = subprocess.run(changes, shell=True, capture_output=True)
        logger.debug("Done executing! returncode=%s", result.returncode)
        logger.debug(result.stdout.decode())
        logger.debug(result.stderr.decode())
        
        return result
    else:
        process = subprocess.run( 'true', shell=True, capture_output=True)
        logger.info("%s", changes)
        logger.info("ignore process, it's not production")
        logger.debug(process)
        return process


class DiskManager():

    def __init__(self):
        logger.info("Connecting to: %s", os.getenv('VMWARE_HOST'))
        self.service_instance = SmartConnect( host=os.getenv('VMWARE_HOST'),
            user=os.getenv('VMWARE_USERNAME'),
            pwd=os.getenv('VMWARE_PASSWORD'),
            disableSslCertValidation=os.getenv('INSECURE_CERTIFICATE') )
        logger.debug("Load content menu")
        self.content = self.service_instance.RetrieveContent()

        logger.debug("Loading container")
        self.container = self.content.viewManager.CreateContainerView(
            self.content.rootFolder,
            [vim.HostSystem],
            True)

        logger.info("Loading data store")
        self.datastore = get_obj( self.content, [vim.Datastore], os.getenv('VMWARE_DATASTORE') )    

        logger.debug("Reading hostname")
        self.hostname = os.getenv('VMWARE_HOSTNAME', socket.gethostname() )
    def ping(self):
        logger.info("About to ping the vSphere server %s", self.hostname)
        get_obj( self.content, [vim.VirtualMachine], self.hostname)


    def createDisk(self, folder, name, size ):
        logger.info("Create Disk on host %s", self.hostname)
        disk = create_disk( self.service_instance, self.content, os.getenv('VMWARE_FOLDER', 'fcd/'), self.content.vStorageObjectManager, self.datastore, name, size ) 
        logger.info("Finding [%s] in vCenter to prepare disk", self.hostname)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        prepare_disk( vm, self.datastore, disk )

    def removeDisk(self, folder, name):
        logger.info("Search before removing disk %s", name)
        disk = find_disk( self.content, self.content.vStorageObjectManager, self.datastore, name )
        logger.info("Removing disk on host %s", self.hostname)
        remove_disk( self.content, self.content.vStorageObjectManager, self.datastore, name )
        logger.info("Remove Disk completed")

    def mountDisk(self, name, target):
        logger.info("Mount Disk on host %s", self.hostname)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        disk = find_disk( self.content, self.content.vStorageObjectManager, self.datastore, name )
        if disk is None:
            raise ValueError(f"Volume '{name}' not found on datastore '{self.datastore.name}'")
        unit_number = add_fcd_to_vm( vm, disk, self.datastore )
        mount_fcd( '/dev/'+ getDeviceName(unit_number), target )

    def umountDisk(self, name, target):
        logger.info("umount Disk %s at %s on host %s", name, target, self.hostname)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        disk = find_disk( self.content, self.content.vStorageObjectManager, self.datastore, name )
        umount_fcd( target )
        umount_fcd( target )
        remove_fcd_from_vm( vm, disk, self.datastore )
