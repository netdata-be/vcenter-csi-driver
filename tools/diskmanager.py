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
    logger.info("command.start cmd=%s", changes)
    
    if os.getenv('PRODUCTION') == "YES!" :
        logger.debug("command.execute env=production cmd=%s", changes)
        result = subprocess.run(changes, shell=True, capture_output=True)
        logger.debug("command.stdout %s", result.stdout.decode())
        logger.debug("command.stderr %s", result.stderr.decode())
        logger.debug("command.returncode=%s", result.returncode)
        
        return result
    else:
        process = subprocess.run( 'true', shell=True, capture_output=True)
        logger.info("command.skip env=non-production cmd=%s", changes)
        logger.debug("command.skip.process %s", process)
        return process


class DiskManager():

    def __init__(self):
        self.hostname = os.getenv('VMWARE_HOSTNAME', socket.gethostname() )
        logger.info("diskmanager.init connect host=%s", os.getenv('VMWARE_HOST'))
        self.service_instance = SmartConnect( host=os.getenv('VMWARE_HOST'),
            user=os.getenv('VMWARE_USERNAME'),
            pwd=os.getenv('VMWARE_PASSWORD'),
            disableSslCertValidation=os.getenv('INSECURE_CERTIFICATE') )
        logger.debug("diskmanager.init retrieve_content host=%s", os.getenv('VMWARE_HOST'))
        self.content = self.service_instance.RetrieveContent()

        logger.debug("diskmanager.init load_container host=%s", os.getenv('VMWARE_HOST'))
        self.container = self.content.viewManager.CreateContainerView(
            self.content.rootFolder,
            [vim.HostSystem],
            True)

        logger.info("diskmanager.init datastore name=%s", os.getenv('VMWARE_DATASTORE'))
        self.datastore = get_obj( self.content, [vim.Datastore], os.getenv('VMWARE_DATASTORE') )    

        logger.debug("diskmanager.init hostname=%s", self.hostname)
    def ping(self):
        logger.info("diskmanager.ping host=%s", self.hostname)
        get_obj( self.content, [vim.VirtualMachine], self.hostname)


    def createDisk(self, folder, name, size, fs_type=None ):
        logger.info("diskmanager.create start host=%s volume=%s size_bytes=%s folder=%s fs=%s", self.hostname, name, size, folder, fs_type)
        disk = create_disk( self.service_instance, self.content, os.getenv('VMWARE_FOLDER', 'fcd/'), self.content.vStorageObjectManager, self.datastore, name, size ) 
        logger.info("diskmanager.create prepare vm=%s volume=%s", self.hostname, name)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        prepare_disk( vm, self.datastore, disk, fs_type )

    def removeDisk(self, folder, name):
        logger.info("diskmanager.remove start host=%s volume=%s folder=%s", self.hostname, name, folder)
        disk = find_disk( self.content, self.content.vStorageObjectManager, self.datastore, name )
        logger.debug("diskmanager.remove found=%s host=%s volume=%s", bool(disk), self.hostname, name)
        remove_disk( self.content, self.content.vStorageObjectManager, self.datastore, name )
        logger.info("diskmanager.remove complete host=%s volume=%s", self.hostname, name)

    def mountDisk(self, name, target, fs_type=None, mount_flags=None):
        logger.info("diskmanager.mount start host=%s volume=%s target=%s fs=%s mount_flags=%s", self.hostname, name, target, fs_type, mount_flags)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        disk = find_disk( self.content, self.content.vStorageObjectManager, self.datastore, name )
        if disk is None:
            raise FileNotFoundError(f"Volume '{name}' not found on datastore '{self.datastore.name}'")
        unit_number = add_fcd_to_vm( vm, disk, self.datastore )
        mount_fcd( '/dev/'+ getDeviceName(unit_number), target, fs_type=fs_type, mount_flags=mount_flags )
        logger.info("diskmanager.mount complete host=%s volume=%s target=%s device=/dev/%s", self.hostname, name, target, getDeviceName(unit_number))

    def umountDisk(self, name, target):
        logger.info("diskmanager.umount start host=%s volume=%s target=%s", self.hostname, name, target)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        disk = find_disk( self.content, self.content.vStorageObjectManager, self.datastore, name )
        umount_fcd( target )
        umount_fcd( target )
        remove_fcd_from_vm( vm, disk, self.datastore )
        logger.info("diskmanager.umount complete host=%s volume=%s target=%s", self.hostname, name, target)
