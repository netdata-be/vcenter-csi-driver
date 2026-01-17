from pyVmomi import vim
from pyVim.task import WaitForTask

import logging
import time
import os
import socket

from subprocess import CalledProcessError

import subprocess

from pyVim.connect import SmartConnect, Disconnect

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)


def has_filesystem(dev: str) -> bool:
    # blkid returns 0 and prints info if it detects a FS signature;
    # returns non-zero if no signature found.
    r = subprocess.run(["blkid", "-p", "-o", "export", dev], check=False, text=True, capture_output=True)
    if r.returncode == 0 and r.stdout.strip():
        # If blkid detects anything, it will typically include TYPE=...
        for line in r.stdout.splitlines():
            if line.startswith("TYPE="):
                return True
        # Sometimes signatures may be detected without TYPE; be conservative:
        return True
    return False

def applyChanges( changes ):
    logger.info("Running %s", changes)
    
    if os.getenv('PRODUCTION') == "YES!" :
        logger.debug("On production, executing command")
        logger.debug(changes)
        result = subprocess.run(changes, shell=True, capture_output=True)
        logger.debug(result.stdout.decode())
        logger.debug(result.stderr.decode())
        logger.debug("returncode=%s", result.returncode)
        return result
    else:
        process = subprocess.run( 'true', shell=True, capture_output=True)
        logger.info("Ignoring command (not production): %s", changes)
        logger.debug(process)

        return process


# Everything after this line is mostly lifted from sample code / google        

# https://github.com/vmware/pyvmomi-community-samples/blob/master/samples/fcd_attach_vdisk_to_vm.py

def search_for_obj(content, vim_type, name, folder=None, recurse=True):
    """
    Search the managed object for the name and type specified
    Sample Usage:
    get_obj(content, [vim.Datastore], "Datastore Name")
    """
    if folder is None:
        folder = content.rootFolder

    obj = None
    container = content.viewManager.CreateContainerView(folder, vim_type, recurse)

    for managed_object_ref in container.view:
        if managed_object_ref.name == name:
            obj = managed_object_ref
            break
    container.Destroy()
    return obj

def get_obj(content, vim_type, name, folder=None, recurse=True):
    """
    Retrieves the managed object for the name and type specified
    Throws an exception if of not found.
    Sample Usage:
    get_obj(content, [vim.Datastore], "Datastore Name")
    """
    obj = search_for_obj(content, vim_type, name, folder, recurse)
    if not obj:
        raise RuntimeError("Managed Object " + name + " not found.")
    return obj

def find_disk( content, storage, datastore, name, raw = False):
    logger.debug("find_disk: %s", name)
    for i in storage.ListVStorageObject(datastore=datastore) :
        try:
            vStorageObject = storage.RetrieveVStorageObject(datastore=datastore,id=i)
            if ( vStorageObject.config.name == name ):
                logger.info("Found disk with name '%s' at path '%s'", vStorageObject.config.name, vStorageObject.config.backing.filePath)
                if raw : 
                    return i
                else:
                    return vStorageObject
        except:
            continue
    logger.info("Can't find disk %s", name)
    return None
def prepare_disk(vm, datastore, disk):
    logger.info("Preparing disk")
    diskUnit = add_fcd_to_vm( vm, disk, datastore )
    formatDisk( getDeviceName(diskUnit) )
    remove_fcd_from_vm(vm, disk, datastore)

def remove_disk( content,storage,datastore, name):
    disk = find_disk(content,storage,datastore,name, True)

    if disk == None : 
        logger.info("Volume %s already deleted", name)
        return
    logger.info("Deleting storage for volume %s", name)
    try:
        task = storage.DeleteVStorageObject_Task(id=disk,datastore=datastore )
        logger.info("DeleteVStorageObject task submitted for %s", name)
        WaitForTask(task)
    except vim.fault.NoPermission as exc:
        # Bubble up a clearer error to the caller so gRPC can surface it
        raise PermissionError(f"Permission denied deleting volume '{name}': {exc.msg or 'NoPermission'}") from exc

def create_disk( service_instance, content, vmware_folder, storage, datastore, name, size):

    disk = find_disk(content,storage,datastore,name)
    
    if ( disk != None ):
        logger.info("Found an existing disk with the same identity, returning it instead")
        return disk

    spec = vim.vslm.CreateSpec()
    spec.name = str(name)
    spec.capacityInMB = int( round(size / 1000 / 1000 ) ) # bytes in, megabytes out
    logger.info("Creating disk of size %s MB", spec.capacityInMB)
    spec.metadata.append( vim.KeyValue(key="isnomad",value="yes") )
    spec.backingSpec = vim.vslm.CreateSpec.DiskFileBackingSpec()
    spec.backingSpec.provisioningType = os.getenv("PROVISIONING_TYPE", "eagerZeroedThick")
    spec.backingSpec.datastore = datastore
    
    logger.debug("Disk specification: %s", spec)
    storage = content.vStorageObjectManager
    task = storage.CreateDisk_Task(spec)

    WaitForTask(task)

    return find_disk(content,storage,datastore,name)

def formatDisk(disk ):
    if has_filesystem('/dev/' + disk):
        logger.info("Disk /dev/%s already has a filesystem, skipping format", disk)
        return
    
    logger.info("Formatting disk /dev/%s", disk)
    fs_type=os.getenv("FS_TYPE", "ext4")
    match fs_type:
        case 'ext4':
            r = applyChanges('mkfs.ext4 /dev/' + disk)
        case 'xfs':
            r = applyChanges('mkfs.xfs /dev/' + disk)
    if r.returncode != 0:
        raise Exception("Failed to format disk :" + r.stderr.decode() )
    logger.debug("Formatted disk /dev/%s", disk)

def getDeviceName( diskUnit ):
    deviceName = 'sd' + chr( 97 + diskUnit )
    logger.debug("getDeviceName for unit number %s is %s", diskUnit, deviceName)

    return deviceName

def add_fcd_to_vm(vm, vdisk, datastore):
    """
    Add already existing first class disk to vm
    """
    unit_number = 0
    found = None
    logger.info("Fetching devices attached to %s", vm.name)
    for dev in vm.config.hardware.device:
        if hasattr(dev.backing, 'fileName'):
            logger.debug("Device unitNumber: %s with backing fileName: %s", dev.unitNumber, dev.backing.fileName)

            if ( dev.backing.fileName == vdisk.config.backing.filePath ):
                found = dev
                unit_number = int(dev.unitNumber)
            else:
                unit_number = int(dev.unitNumber) + 1

            # unit_number 7 reserved for scsi controller
            if unit_number == 7:
                unit_number += 1
            if unit_number >= 16:
                raise Exception("We don't support this many disks.")
        if isinstance(dev, vim.vm.device.VirtualSCSIController):
            controller = dev

    if found != None :
        logger.info("Disk already mounted at unit_number %s", unit_number)
        logger.debug(dev)
    else:
        logger.info("Found empty sd slot %s", unit_number)
        # Setting backings
        spec = vim.vm.ConfigSpec()
        disk_spec = vim.vm.device.VirtualDeviceSpec()
        disk_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
        disk_spec.device = vim.vm.device.VirtualDisk()
        disk_spec.device.backing = vim.vm.device.VirtualDisk.FlatVer2BackingInfo()
        disk_spec.device.backing.diskMode = 'persistent'
        disk_spec.device.backing.fileName = vdisk.config.backing.filePath
        disk_spec.device.backing.thinProvisioned = True
        disk_spec.device.unitNumber = unit_number
        disk_spec.device.controllerKey = controller.key

        #creating the list
        dev_changes = []
        dev_changes.append( disk_spec )
        spec.deviceChange = dev_changes

        #Sending the request
        task = vm.ReconfigVM_Task( spec=spec )

        # Wait for VM to finish deployment
        WaitForTask( task )

    # Tell scsi to rescan the bus for new hardware
    applyChanges('echo "- - -" > /sys/class/scsi_host/host2/scan' )
    applyChanges('echo "- - -" > /sys/class/scsi_host/host0/scan' )
    applyChanges('echo "- - -" > /sys/class/scsi_host/host1/scan' )

    # Refresh any existing hardware
    applyChanges('echo "1" > /sys/class/block/'+getDeviceName(unit_number)+'/device/rescan')

    logger.info("Waiting for kernel to finish scanning")
    time.sleep(1)

    logger.info("Disk added to virtual host %s, checking mounts", socket.gethostname())

    mounts = []
    with open('/proc/mounts','r') as f:
        mounts = [line.split()[0] for line in f.readlines()]   
    
    logger.debug("Current mounts: %s", mounts)

    while "/dev/" + getDeviceName(unit_number) in mounts :
        logger.info("Device /dev/%s already mounted, attempting to unmount", getDeviceName(unit_number))
        r=applyChanges("umount /dev/" + getDeviceName(unit_number) )
        if r.returncode != 0 :
            raise Exception("Non zero return code from execution of " + str(r.stderr) )

    logger.info("Disk connection complete")

    return unit_number
def umount_fcd( disk ):
    applyChanges("umount " + disk +' || true ')

def mount_fcd( disk, target ):
    os.mkdir( target )

    result = applyChanges("mount " + disk + " " + target)


    if result.returncode != 0:
         raise Exception( result.stderr.decode() );


def remove_fcd_from_vm(vm, vdisk, datastore):
    """
    Remove first class disk from vm
    """
    logger.info("remove_fcd_from_vm")
    unit_number = 0
    if vdisk == None : 
        logger.info("No disk, nothing to disconnect from VM %s", vm.name)
        return 
    found = 0
    for dev in vm.config.hardware.device:
        if hasattr(dev.backing, 'fileName'):
            if ( dev.backing.fileName == vdisk.config.backing.filePath ):
                found = dev
            unit_number = int(dev.unitNumber) + 1
            # unit_number 7 reserved for scsi controller
            if unit_number == 7:
                unit_number += 1
            if unit_number >= 16:
                raise Exception("We don't support this many disks.")
        if isinstance(dev, vim.vm.device.VirtualSCSIController):
            controller = dev

    if found == 0 :
        return False

    virtual_hdd_spec = vim.vm.device.VirtualDeviceSpec()
    #virtual_hdd_spec.fileOperation = vim.vm.device.VirtualDeviceSpec.FileOperation.destroy
    virtual_hdd_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.remove
    virtual_hdd_spec.device = found
    spec = vim.vm.ConfigSpec()
    spec.deviceChange = [virtual_hdd_spec]
    WaitForTask(vm.ReconfigVM_Task(spec=spec))

    logger.info("Disk was removed from VM %s", vm.name)
    
    return True
   
