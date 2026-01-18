from pyVmomi import vim

import logging
import os
import socket
import math

from tools.disks import create_disk, remove_disk,remove_fcd_from_vm,prepare_disk,get_obj,find_disk,add_fcd_to_vm,getDeviceName,mount_fcd,umount_fcd

import subprocess

from pyVim.connect import SmartConnect
from pyVim.task import WaitForTask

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

    def expandDisk(self, name, new_size_bytes):
        logger.info("diskmanager.expand start host=%s volume=%s new_size_bytes=%s", self.hostname, name, new_size_bytes)

        ds_name = os.getenv('VMWARE_DATASTORE')
        if not ds_name:
            raise ValueError("VMWARE_DATASTORE is not set")
        datastore = get_obj(self.content, [vim.Datastore], ds_name)

        disk = find_disk(self.content, self.content.vStorageObjectManager, datastore, name)
        if disk is None:
            raise FileNotFoundError(f"Volume '{name}' not found on datastore '{ds_name}'")

        mib = 1024 * 1024
        current_mb = int(disk.config.capacityInMB)
        current_bytes = current_mb * mib

        requested_mb = int(math.ceil(new_size_bytes / mib))
        requested_bytes_aligned = requested_mb * mib

        if requested_bytes_aligned < current_bytes:
            raise ValueError(
                f"Cannot shrink volume '{name}' from {current_bytes} to {new_size_bytes} bytes"
            )
        if requested_bytes_aligned == current_bytes:
            logger.info("diskmanager.expand no-op volume=%s size_bytes=%s", name, current_bytes)
            return current_bytes

        new_size_mb = requested_mb
        disk_id = find_disk(self.content, self.content.vStorageObjectManager, datastore, name, raw=True)
        logger.info("diskmanager.expand submit volume=%s current_mb=%s new_mb=%s", name, disk.config.capacityInMB, new_size_mb)
        def _current_capacity_bytes():
            refreshed = find_disk(self.content, self.content.vStorageObjectManager, datastore, name)
            if refreshed is None:
                return None
            return int(refreshed.config.capacityInMB) * mib

        try:
            task = self.content.vStorageObjectManager.ExtendDisk_Task(
                id=disk_id,
                datastore=datastore,
                newCapacityInMB=new_size_mb,
            )
            WaitForTask(task)
        except vim.fault.NoPermission as exc:
            expanded_bytes = _current_capacity_bytes()
            if expanded_bytes is not None and expanded_bytes >= requested_bytes_aligned:
                logger.warning("diskmanager.expand permission_warning_ignored volume=%s expanded_bytes=%s requested_bytes=%s", name, expanded_bytes, requested_bytes_aligned)
                return expanded_bytes
            raise PermissionError(f"Permission denied expanding volume '{name}': {exc.msg or 'NoPermission'}") from exc
        except Exception as exc:
            expanded_bytes = _current_capacity_bytes()
            if expanded_bytes is not None and expanded_bytes >= requested_bytes_aligned:
                logger.warning("diskmanager.expand ignored_error volume=%s expanded_bytes=%s requested_bytes=%s error=%s", name, expanded_bytes, requested_bytes_aligned, exc)
                return expanded_bytes
            raise

        final_bytes = _current_capacity_bytes() or (new_size_mb * mib)
        logger.info("diskmanager.expand complete volume=%s new_bytes=%s", name, final_bytes)
        return final_bytes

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
