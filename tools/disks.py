from pyVmomi import vim
from pyVim.task import WaitForTask

import logging
import time
import os
import socket
import math
import glob

from subprocess import CalledProcessError

import subprocess
import tools.metrics

from pyVim.connect import SmartConnect, Disconnect

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)


def _normalize_device_path(dev):
    return dev if dev.startswith("/dev/") else f"/dev/{dev}"


_SUPPORTED_FS = ("ext4", "xfs", "btrfs", "gfs2")
_MULTI_WRITER_FS = ("gfs2",)

def _resolve_fs_type(fs_type):
    resolved = (fs_type or os.getenv("FS_TYPE") or "ext4").lower()
    if resolved not in _SUPPORTED_FS:
        raise ValueError(f"Unsupported filesystem type '{resolved}'. Supported: {', '.join(_SUPPORTED_FS)}.")
    return resolved

def _supports_multi_writer(fs_type):
    return fs_type in _MULTI_WRITER_FS


def get_filesystem_type(dev: str):
    r = subprocess.run(["blkid", "-p", "-o", "export", dev], check=False, text=True, capture_output=True)
    if r.returncode == 0 and r.stdout.strip():
        for line in r.stdout.splitlines():
            if line.startswith("TYPE="):
                return line.split("=", 1)[1]
    return None


def has_filesystem(dev: str) -> bool:
    return get_filesystem_type(dev) is not None

def grow_filesystem(device: str, mount_path: str, fs_type: str, mounted: bool = True):
    """Grow the filesystem on the given device. If mounted=False and fs_type requires mount, skip gracefully."""
    device_path = _normalize_device_path(device)
    resolved_fs = _resolve_fs_type(fs_type)
    if resolved_fs in ("xfs", "btrfs", "gfs2") and not mounted:
        logger.info("fs.grow skip device=%s fs=%s reason=requires_mount", device_path, resolved_fs)
        return applyChanges("true")

    if resolved_fs == "xfs":
        cmd = f"xfs_growfs {mount_path}"
    elif resolved_fs == "btrfs":
        cmd = f"btrfs filesystem resize max {mount_path}"
    elif resolved_fs == "gfs2":
        cmd = f"gfs2_grow {mount_path}"
    else:
        cmd = f"resize2fs {device_path}"
    logger.info("fs.grow start device=%s fs=%s mounted=%s target=%s", device_path, resolved_fs, mounted, mount_path)
    return applyChanges(cmd)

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
        type_names = [t.__name__ if hasattr(t, "__name__") else str(t) for t in vim_type]
        raise RuntimeError(f"Managed object '{name}' of type(s) {type_names} not found.")
    return obj

def find_disk( content, storage, datastore, name, raw = False):
    ds_name = getattr(datastore, 'name', datastore)
    logger.debug("disk.find start name=%s datastore=%s", name, ds_name)
    for i in storage.ListVStorageObject(datastore=datastore) :
        try:
            vStorageObject = storage.RetrieveVStorageObject(datastore=datastore,id=i)
            if ( vStorageObject.config.name == name ):
                logger.info("disk.find success name=%s datastore=%s path=%s", vStorageObject.config.name, ds_name, vStorageObject.config.backing.filePath)
                if raw : 
                    return i
                else:
                    return vStorageObject
        except:
            continue
    logger.info("disk.find not_found name=%s datastore=%s", name, ds_name)
    return None
def prepare_disk(vm, datastore, disk, fs_type=None):
    disk_name = getattr(getattr(disk, "config", None), "name", "<unknown>")
    ds_name = getattr(datastore, 'name', datastore)
    logger.info("disk.prepare start name=%s vm=%s datastore=%s", disk_name, vm.name, ds_name)
    diskUnit = add_fcd_to_vm( vm, disk, datastore )
    formatDisk( getDeviceName(diskUnit), fs_type )
    remove_fcd_from_vm(vm, disk, datastore)

def remove_disk( content,storage,datastore, name):
    disk = find_disk(content,storage,datastore,name, True)

    if disk == None : 
        ds_name = getattr(datastore, 'name', datastore)
        logger.info("disk.remove already_deleted name=%s datastore=%s", name, ds_name)
        return
    ds_name = getattr(datastore, 'name', datastore)
    logger.info("disk.remove start name=%s datastore=%s", name, ds_name)
    try:
        task = storage.DeleteVStorageObject_Task(id=disk,datastore=datastore )
        logger.info("disk.remove submitted name=%s datastore=%s", name, ds_name)
        WaitForTask(task)
    except vim.fault.NoPermission as exc:
        # Some environments report NoPermission even if the object disappears.
        # If the disk is already gone after the call, treat it as success.
        if find_disk(content, storage, datastore, name, True) is None:
            logger.warning("disk.remove permission warning but disk absent name=%s datastore=%s", name, ds_name)
            return
        raise PermissionError(f"Permission denied deleting volume '{name}': {exc.msg or 'NoPermission'}") from exc
    except Exception as exc:
        # If the disk is now gone, treat as a successful, idempotent delete.
        if find_disk(content, storage, datastore, name, True) is None:
            logger.warning("disk.remove exception but disk absent name=%s datastore=%s error=%s", name, ds_name, exc)
            return
        raise

def create_disk( service_instance, content, vmware_folder, storage, datastore, name, size, provisioning_type="eagerZeroedThick"):

    disk = find_disk(content,storage,datastore,name)
    
    if ( disk != None ):
        ds_name = getattr(datastore, 'name', datastore)
        logger.info("disk.create exists name=%s datastore=%s", name, ds_name)
        tools.metrics.track_idempotent_operation('disk_create', 'already_exists')
        return disk

    spec = vim.vslm.CreateSpec()
    spec.name = str(name)
    spec.capacityInMB = int(math.ceil(size / 1024 / 1024))
    ds_name = getattr(datastore, 'name', datastore)
    logger.info("disk.create start name=%s sizeMB=%s datastore=%s folder=%s provisioning_type=%s", name, spec.capacityInMB, ds_name, vmware_folder, provisioning_type)
    spec.metadata.append( vim.KeyValue(key="isnomad",value="yes") )
    spec.backingSpec = vim.vslm.CreateSpec.DiskFileBackingSpec()
    spec.backingSpec.provisioningType = provisioning_type
    spec.backingSpec.datastore = datastore
    
    logger.debug("Disk specification: %s", spec)
    storage = content.vStorageObjectManager
    task = storage.CreateDisk_Task(spec)

    WaitForTask(task)

    return find_disk(content,storage,datastore,name)

def formatDisk(disk, fs_type=None):
    device_path = _normalize_device_path(disk)
    resolved_fs = _resolve_fs_type(fs_type)
    if has_filesystem(device_path):
        logger.info("disk.format skip device=%s reason=has_filesystem", device_path)
        return

    logger.info("disk.format start device=%s fs=%s", device_path, resolved_fs)
    match resolved_fs:
        case 'ext4':
            r = applyChanges('mkfs.ext4 ' + device_path)
        case 'xfs':
            r = applyChanges('mkfs.xfs ' + device_path)
        case 'btrfs':
            r = applyChanges('mkfs.btrfs ' + device_path)
        case 'gfs2':
            cluster = os.getenv('GFS2_CLUSTER_NAME', 'nomad')
            journals = os.getenv('GFS2_JOURNALS', '4')
            fs_name = name or os.path.basename(device_path)
            r = applyChanges(f'mkfs.gfs2 -p lock_dlm -t {cluster}:{fs_name} -j {journals} -O {device_path}')
    if r.returncode != 0:
        raise Exception("Failed to format disk :" + r.stderr.decode())
    logger.info("disk.format complete device=%s", device_path)

def getDeviceName( diskUnit ):
    """
    Resolve the Linux block device name for a given SCSI unit number.
    We look up /sys/class/scsi_device/*:*:<unit>:*/device/block and
    return the first match (e.g. 'sdd' for unit 3). If no mapping is
    found we fall back to the legacy alphabetical guess.
    """
    sysfs_glob = f"/sys/class/scsi_device/*:*:{diskUnit}:*/device/block/*"
    matches = glob.glob(sysfs_glob)
    if matches:
        device_name = os.path.basename(matches[0])
        logger.debug("getDeviceName resolved via sysfs unit=%s device=%s path=%s", diskUnit, device_name, matches[0])
        return device_name

    # Fallback to the previous deterministic guess
    device_name = 'sd' + chr(97 + diskUnit)
    logger.warning("getDeviceName fallback unit=%s device=%s pattern=%s", diskUnit, device_name, sysfs_glob)
    return device_name

def add_fcd_to_vm(vm, vdisk, datastore, multi_writer=False):
    """
    Add already existing first class disk to vm
    """
    unit_number = 0
    found = None
    ds_name = getattr(datastore, 'name', datastore)
    logger.info("vm.disk.attach scan vm=%s datastore=%s backing=%s", vm.name, ds_name, vdisk.config.backing.filePath)
    for dev in vm.config.hardware.device:
        if hasattr(dev.backing, 'fileName'):
            logger.debug("vm.disk.attach device vm=%s unit=%s backing=%s", vm.name, dev.unitNumber, dev.backing.fileName)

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
        logger.info("vm.disk.attach already_present vm=%s unit=%s backing=%s", vm.name, unit_number, vdisk.config.backing.filePath)
        logger.debug("getDeviceNamevm.disk.attach device_detail %s", dev)
    else:
        logger.info("vm.disk.attach add vm=%s unit=%s backing=%s controller=%s", vm.name, unit_number, vdisk.config.backing.filePath, controller.key)
        # Setting backings
        spec = vim.vm.ConfigSpec()
        disk_spec = vim.vm.device.VirtualDeviceSpec()
        disk_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
        disk_spec.device = vim.vm.device.VirtualDisk()
        disk_spec.device.backing = vim.vm.device.VirtualDisk.FlatVer2BackingInfo()
        disk_spec.device.backing.diskMode = 'persistent'
        disk_spec.device.backing.fileName = vdisk.config.backing.filePath
        disk_spec.device.backing.thinProvisioned = True
        if multi_writer:
            # Enable multi-writer for shared disks (required for MULTI_NODE_MULTI_WRITER)
            sharing = getattr(getattr(vim.vm.device, "VirtualDiskOption", None), "Sharing", None)
            sharing_value = getattr(sharing, "sharingMultiWriter", None) if sharing else None
            disk_spec.device.backing.sharing = sharing_value or "sharingMultiWriter"
            disk_spec.device.backing.diskMode = "independent_persistent"
            disk_spec.device.backing.thinProvisioned = False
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

    rescan_disk(unit_number)

    logger.info("vm.disk.attach rescan vm=%s unit=%s", vm.name, unit_number)
    time.sleep(1)

    logger.info("vm.disk.attach checking mounts host=%s device=/dev/%s", socket.gethostname(), getDeviceName(unit_number))

    mounts = []
    with open('/proc/mounts','r') as f:
        mounts = [line.split()[0] for line in f.readlines()]   
    
    logger.debug("vm.disk.attach mounts %s", mounts)

    while "/dev/" + getDeviceName(unit_number) in mounts :
        logger.info("vm.disk.attach pre_unmount device=/dev/%s", getDeviceName(unit_number))
        r=applyChanges("umount /dev/" + getDeviceName(unit_number) )
        if r.returncode != 0 :
            raise Exception("Non zero return code from execution of " + str(r.stderr) )

    logger.info("vm.disk.attach complete vm=%s unit=%s device=/dev/%s", vm.name, unit_number, getDeviceName(unit_number))

    return unit_number
def umount_fcd( disk ):
    logger.info("vm.disk.umount device=%s", disk)
    applyChanges("umount " + disk +' || true ')

def rescan_disk(unit_number: int):
    """Trigger SCSI bus and device rescan for the given unit number."""
    applyChanges('echo "- - -" > /sys/class/scsi_host/host2/scan' )
    applyChanges('echo "- - -" > /sys/class/scsi_host/host0/scan' )
    applyChanges('echo "- - -" > /sys/class/scsi_host/host1/scan' )
    applyChanges('echo "1" > /sys/class/block/'+getDeviceName(unit_number)+'/device/rescan')

def mount_fcd( disk, target, fs_type=None, mount_flags=None, name=None ):
    logger.info("vm.disk.mount device=%s target=%s fs=%s mount_flags=%s", disk, target, fs_type, mount_flags)
    device_path = _normalize_device_path(disk)
    os.makedirs( target, exist_ok=True )

    existing_fs = get_filesystem_type(device_path)
    if existing_fs:
        if fs_type:
            requested_fs = _resolve_fs_type(fs_type)
            if requested_fs != existing_fs:
                raise ValueError(f"Requested fs_type '{requested_fs}' does not match existing filesystem '{existing_fs}' on {device_path}")
            resolved_fs = requested_fs
        else:
            resolved_fs = _resolve_fs_type(existing_fs)
    else:
        resolved_fs = _resolve_fs_type(fs_type)
        formatDisk(device_path, resolved_fs, name=name)

    mount_cmd = ["mount"]
    mount_opts = list(mount_flags or [])
    if resolved_fs == "xfs" and "nouuid" not in mount_opts:
        # Avoid duplicate UUID issues when cloning XFS volumes
        mount_opts.append("nouuid")

    if mount_opts:
        mount_cmd.extend(["-o", ",".join(mount_opts)])

    mount_cmd.extend(["-t", resolved_fs, device_path, target])

    result = applyChanges(" ".join(mount_cmd))

    if result.returncode != 0:
         raise Exception( result.stderr.decode() );

    result = grow_filesystem(device_path, target, resolved_fs, mounted=True)
    if result.returncode != 0:
        raise Exception(f"Failed to prepare filesystem on {device_path}: {result.stderr.decode()}")


def remove_fcd_from_vm(vm, vdisk, datastore):
    """
    Remove first class disk from vm
    """
    ds_name = getattr(datastore, 'name', datastore)
    logger.info("vm.disk.detach start vm=%s datastore=%s backing=%s", vm.name, ds_name, getattr(vdisk.config.backing, "filePath", "<unknown>") if vdisk else "<none>")
    unit_number = 0
    if vdisk == None : 
        logger.info("vm.disk.detach skip vm=%s reason=no_disk", vm.name)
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
    with tools.metrics.track_vcenter_task('disk_detach'):
        WaitForTask(vm.ReconfigVM_Task(spec=spec))

    logger.info("vm.disk.detach complete vm=%s unit=%s", vm.name, unit_number)
    
    return True
   
