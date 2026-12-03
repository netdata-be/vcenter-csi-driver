from pyVmomi import vim, vmodl
from pyVim.task import WaitForTask

import logging
import tools.logutil
import time
import os
import math
import glob
import re
import shlex

from subprocess import CalledProcessError

import subprocess
import tools.metrics
import tools.errors

from pyVim.connect import SmartConnect, Disconnect

tools.logutil.setup_logging()
logger = logging.getLogger(__name__)


DEFAULT_PROVISIONING_TYPE = "lazyZeroedThick"

# vSphere accepts exactly thin, lazyZeroedThick and eagerZeroedThick; accept common spellings too.
_PROVISIONING_TYPES = {
    "thin": "thin",
    "thick": "lazyZeroedThick",
    "lazy": "lazyZeroedThick",
    "lazyzeroed": "lazyZeroedThick",
    "lazyzeroedthick": "lazyZeroedThick",
    "eager": "eagerZeroedThick",
    "eagerzeroed": "eagerZeroedThick",
    "eagerzeroedthick": "eagerZeroedThick",
}


def provisioning_type(value=None):
    """The vSphere provisioning type for `value`, else PROVISIONING_TYPE, else lazyZeroedThick.

    Raises ValueError for an unknown value, so a typo fails before anything is created.
    """
    raw = (value or os.getenv("PROVISIONING_TYPE") or DEFAULT_PROVISIONING_TYPE).strip()
    key = raw.lower().replace("_", "").replace("-", "").replace(" ", "")
    if key not in _PROVISIONING_TYPES:
        raise ValueError(f"Unknown provisioning_type '{raw}': use thin, lazyZeroedThick (or thick) "
                         f"or eagerZeroedThick")
    return _PROVISIONING_TYPES[key]


DEFAULT_DISK_MODE = "independent_persistent"

# How a volume is attached to the VM. independent_persistent keeps it out of VM snapshots, so
# snapshot-based VM backups (Commvault, Veeam, ...) skip it and VM snapshot reverts leave it alone.
# Non-persistent modes would throw away writes and are not offered.
_DISK_MODES = {
    "persistent": "persistent",
    "independent": "independent_persistent",
    "independentpersistent": "independent_persistent",
}


def disk_mode(value=None):
    """The vSphere disk mode for `value`, else VOLUME_DISK_MODE, else independent_persistent.

    Raises ValueError for an unknown value.
    """
    raw = (value or os.getenv("VOLUME_DISK_MODE") or DEFAULT_DISK_MODE).strip()
    key = raw.lower().replace("_", "").replace("-", "").replace(" ", "")
    if key not in _DISK_MODES:
        raise ValueError(f"Unknown disk_mode '{raw}': use independent_persistent (or independent) or persistent")
    return _DISK_MODES[key]


class FileLockedException(Exception):
    """VMDK is locked by a stale VMX process (typically after a power failure)."""


class VolumeInUseError(Exception):
    """The volume is attached to another VM that may still use it."""


def _env_enabled(name, default):
    return os.getenv(name, default).strip().lower() not in ("", "0", "false", "no", "off")
    pass


def _resolve_vmfs_lock_host(content, lock_mac_str):
    """
    Resolve a VMFS lock MAC identifier to an ESXi host name.

    The VMFS lock 'MAC' (e.g. '6a33e585-6f8374b5-b7b6-62dc6750004a') is a
    UUID-like host identifier whose last 12 hex chars are the actual NIC MAC
    (e.g. '62dc6750004a' -> '62:dc:67:50:00:4a'). We match this against every
    ESXi host's vmkernel and physical NIC MACs.
    """
    hex_only = lock_mac_str.replace('-', '').replace(':', '').lower()
    if len(hex_only) < 12:
        return None
    nic_mac = ':'.join(hex_only[-12:][i:i+2] for i in range(0, 12, 2))

    container = content.viewManager.CreateContainerView(
        content.rootFolder, [vim.HostSystem], True
    )
    try:
        for host in container.view:
            try:
                net = host.config.network
                for vnic in (net.vnic or []):
                    if getattr(vnic.spec, 'mac', '').lower() == nic_mac:
                        return host.name
                for pnic in (net.pnic or []):
                    if getattr(pnic, 'mac', '').lower() == nic_mac:
                        return host.name
            except Exception:
                continue
    finally:
        container.Destroy()
    return None


def _extract_lock_mac(exc):
    """Extract the raw VMFS lock MAC string from a vim.fault.FileLocked exception."""
    for fm in getattr(exc, 'faultMessage', []):
        key = getattr(fm, 'key', '')
        if key == 'msg.disklib.lockinfo.vmfs':
            args = {a.key: a.value for a in getattr(fm, 'arg', [])}
            mac = args.get('2')
            if mac:
                return mac
        elif key == 'FileLockInfo':
            for line in getattr(fm, 'message', '').splitlines():
                if ':' in line:
                    k, _, v = line.partition(':')
                    if k.strip() == 'mac':
                        return v.strip()
    return None


def _describe_file_locked(exc, disk_path=None, content=None):
    """Extract human-readable lock info from a vim.fault.FileLocked exception."""
    mac = None
    lock_mode = None
    locked_file = disk_path

    for fm in getattr(exc, 'faultMessage', []):
        key = getattr(fm, 'key', '')
        msg = getattr(fm, 'message', '')
        args = {a.key: a.value for a in getattr(fm, 'arg', [])}

        if key == 'msg.disklib.lockinfo.vmfs':
            locked_file = locked_file or args.get('1')
            mac = args.get('2') or mac
            lock_mode = args.get('3') or lock_mode
        elif key == 'FileLockInfo':
            for line in msg.splitlines():
                if ':' in line:
                    k, _, v = line.partition(':')
                    k, v = k.strip(), v.strip()
                    if k == 'mac' and not mac:
                        mac = v
                    elif k == 'filePath' and not locked_file:
                        locked_file = v
                    elif k == 'lockMode' and not lock_mode:
                        lock_mode = v

    host_name = None
    if mac and content is not None:
        try:
            host_name = _resolve_vmfs_lock_host(content, mac)
        except Exception:
            pass

    disk_desc = f"Disk '{locked_file}'" if locked_file else "A VMDK disk"
    if host_name:
        owner_desc = f"ESXi host '{host_name}' (MAC: {mac})" if mac else f"ESXi host '{host_name}'"
    elif mac:
        owner_desc = f"an ESXi host with MAC address {mac}"
    else:
        owner_desc = "another ESXi host"

    parts = [f"{disk_desc} is locked by {owner_desc}."]
    if lock_mode:
        parts.append(f"Lock mode: {lock_mode}.")

    if host_name:
        parts.append(
            f"To resolve: "
            f"(1) In vCenter, check whether a VM on host '{host_name}' still has this disk attached — if so and it is powered on, detach it first. "
            f"(2) If the VM/host crashed, power it off in vCenter, then remove the disk from its hardware config. "
            f"(3) If no VM claims the disk, SSH into '{host_name}' and run: "
            f"vmkfstools -D '{locked_file}' to inspect, then vmkfstools --reclaimHWLock to break the stale lock."
        )
    else:
        parts.append(
            "To resolve: "
            "(1) In vCenter, find the ESXi host with this MAC address under Hosts. "
            "(2) Check if a powered-on VM on that host still has this disk attached — if so, detach it first. "
            "(3) If the owning host/VM crashed, power it off in vCenter, then detach the disk from its hardware config. "
            "(4) If no VM claims the disk, SSH into the VMFS datastore owner host and run: "
            f"vmkfstools -D '{locked_file}' to inspect, then vmkfstools --reclaimHWLock to break the stale lock."
        )
    return " ".join(parts)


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
        logger.debug("volume.grow skip device=%s fs=%s reason=fs_must_be_mounted_to_grow", device_path, resolved_fs)
        return applyChanges("true")

    if resolved_fs == "xfs":
        cmd = f"xfs_growfs {mount_path}"
    elif resolved_fs == "btrfs":
        cmd = f"btrfs filesystem resize max {mount_path}"
    elif resolved_fs == "gfs2":
        cmd = f"gfs2_grow {mount_path}"
    else:
        cmd = f"resize2fs {device_path}"
    logger.debug("volume.grow device=%s fs=%s target=%s (grow the filesystem to the disk size)", device_path, resolved_fs, mount_path)
    return applyChanges(cmd)

def _oneline(data):
    return " ".join(data.decode(errors="replace").split()) if data else ""


def applyChanges( changes, quiet=False ):
    """Run a shell command on the node. A non-zero exit is logged as one WARNING with
    the exit code and stderr; with quiet=True (failure is expected) only at DEBUG."""
    if os.getenv('PRODUCTION') != "YES!":
        logger.info("cmd.skip cmd=%r reason=PRODUCTION_not_set (dry run, nothing executed)", changes)
        return subprocess.run('true', shell=True, capture_output=True)

    start = time.time()
    result = subprocess.run(changes, shell=True, capture_output=True)
    duration = time.time() - start
    if result.returncode == 0:
        logger.debug("cmd.ok cmd=%r duration=%.1fs stdout=%r", changes, duration, _oneline(result.stdout))
    else:
        logger.log(
            logging.DEBUG if quiet else logging.WARNING,
            "cmd.failed cmd=%r rc=%s duration=%.1fs stderr=%r stdout=%r",
            changes, result.returncode, duration, _oneline(result.stderr), _oneline(result.stdout),
        )
    return result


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

    # Fetch the names of all objects in one PropertyCollector call instead of one
    # round-trip per object (reading .name on each object), which is slow with many VMs.
    container = content.viewManager.CreateContainerView(folder, vim_type, recurse)
    try:
        pc = vmodl.query.PropertyCollector
        traversal = pc.TraversalSpec(name="view", path="view", skip=False, type=vim.view.ContainerView)
        spec = pc.FilterSpec(
            objectSet=[pc.ObjectSpec(obj=container, skip=True, selectSet=[traversal])],
            propSet=[pc.PropertySpec(type=t, pathSet=["name"], all=False) for t in vim_type],
        )
        for obj_content in content.propertyCollector.RetrieveContents([spec]):
            for prop in obj_content.propSet or []:
                if prop.name == "name" and prop.val == name:
                    return obj_content.obj
        return None
    finally:
        container.Destroy()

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

# (datastore moid, volume name) -> FCD id. FCDs can only be looked up by id, so without
# this every lookup lists all disks of a datastore and retrieves them one by one.
_disk_id_cache = {}


def _cache_key(datastore, name):
    return (getattr(datastore, '_moId', str(datastore)), name)


def _retrieve_cached(storage, datastore, name):
    """The FCD for name via the cached id, or None when not cached or no longer valid."""
    key = _cache_key(datastore, name)
    disk_id = _disk_id_cache.get(key)
    if disk_id is None:
        return None
    try:
        obj = storage.RetrieveVStorageObject(datastore=datastore, id=disk_id)
    except vim.fault.VimFault:
        obj = None  # deleted or broken since it was cached: fall back to a scan
    if obj is None or obj.config.name != name:
        _disk_id_cache.pop(key, None)
        return None
    return obj


def find_disk( content, storage, datastore, name, raw = False):
    ds_name = getattr(datastore, 'name', datastore)
    vStorageObject = _retrieve_cached(storage, datastore, name)
    if vStorageObject is None:
        logger.debug("volume.find scan volume=%s datastore=%s", name, ds_name)
        for i in storage.ListVStorageObject(datastore=datastore):
            try:
                candidate = storage.RetrieveVStorageObject(datastore=datastore, id=i)
            except vim.fault.VimFault as exc:
                # One broken or just-deleted disk must not hide the others.
                logger.debug("volume.find skip id=%s datastore=%s error=%s", getattr(i, 'id', i), ds_name, tools.errors.describe(exc))
                continue
            _disk_id_cache[_cache_key(datastore, candidate.config.name)] = i
            if candidate.config.name == name:
                vStorageObject = candidate
                break
    if vStorageObject is None:
        logger.debug("volume.find not_found volume=%s datastore=%s", name, ds_name)
        return None
    logger.debug("volume.find found volume=%s datastore=%s path=%s", name, ds_name, vStorageObject.config.backing.filePath)
    return vStorageObject.config.id if raw else vStorageObject
def prepare_disk(vm, datastore, disk, fs_type=None):
    disk_name = getattr(getattr(disk, "config", None), "name", "<unknown>")
    ds_name = getattr(datastore, 'name', datastore)
    logger.info("volume.prepare volume=%s vm=%s datastore=%s (attach to this VM, create the filesystem, detach)", disk_name, vm.name, ds_name)
    diskUnit = add_fcd_to_vm( vm, disk, datastore )
    formatDisk( getDeviceName(diskUnit), fs_type )
    remove_fcd_from_vm(vm, disk, datastore)

def _delete_fcd_snapshots(storage, disk_id, datastore, name, ds_name):
    """Delete all snapshots on an FCD. Raises if any snapshot cannot be removed."""
    try:
        snapshot_info = storage.RetrieveSnapshotInfo(id=disk_id, datastore=datastore)
        snapshots = getattr(snapshot_info, 'snapshots', None) or []
    except Exception as exc:
        logger.warning("volume.delete snapshot_list_failed volume=%s datastore=%s error=%s (deleting without removing snapshots first)", name, ds_name, tools.errors.describe(exc))
        return

    if not snapshots:
        logger.debug("volume.delete no_snapshots volume=%s datastore=%s", name, ds_name)
        return

    for snap in snapshots:
        snap_id = snap.id
        logger.info("volume.delete removing_snapshot volume=%s datastore=%s snapshot=%s (probably left by a backup tool)", name, ds_name, snap_id.id)
        try:
            task = storage.DeleteSnapshot_Task(id=disk_id, datastore=datastore, snapshotId=snap_id)
            with tools.metrics.track_vcenter_task('snapshot_delete'):
                WaitForTask(task)
            logger.debug("volume.delete snapshot_removed volume=%s datastore=%s snapshot=%s", name, ds_name, snap_id.id)
        except Exception as exc:
            raise RuntimeError(
                f"Cannot delete volume '{name}': failed to remove FCD snapshot '{snap_id.id}' "
                f"(likely left by a backup tool). "
                f"Delete it manually with: govc disk.snapshot.rm -id {disk_id.id} {snap_id.id}"
            ) from exc


def remove_disk( content,storage,datastore, name):
    disk = find_disk(content,storage,datastore,name, True)

    if disk == None :
        ds_name = getattr(datastore, 'name', datastore)
        logger.info("volume.delete already_gone volume=%s datastore=%s", name, ds_name)
        return
    ds_name = getattr(datastore, 'name', datastore)
    logger.debug("volume.delete start volume=%s datastore=%s", name, ds_name)
    _delete_fcd_snapshots(storage, disk, datastore, name, ds_name)
    _cbt_cleared = False
    for _attempt in range(2):
        try:
            task = storage.DeleteVStorageObject_Task(id=disk, datastore=datastore)
            logger.debug("volume.delete submitted volume=%s datastore=%s attempt=%d", name, ds_name, _attempt + 1)
            with tools.metrics.track_vcenter_task('disk_delete'):
                WaitForTask(task)
            return
        except vim.fault.NoPermission as exc:
            if find_disk(content, storage, datastore, name, True) is None:
                logger.warning("volume.delete permission_error_ignored volume=%s datastore=%s reason=disk_is_gone_anyway", name, ds_name)
                return
            raise PermissionError(
                f"Permission denied deleting volume '{name}'. "
                f"vSphere reported no snapshots via the API, but a stale .vmfd file on the datastore "
                f"may be blocking deletion (common after a failed backup job). "
                f"Check the datastore browser for '{name}' and remove any .vmfd files manually, "
                f"or run: vmkfstools -D <path>.vmfd on the ESXi host to inspect the lock."
            ) from exc
        except vmodl.fault.SystemError as exc:
            reason = getattr(exc, 'reason', '') or ''
            if not _cbt_cleared and 'change tracking' in reason.lower():
                logger.warning("volume.delete cbt_error volume=%s datastore=%s error=%s action=disable_cbt_and_retry",
                               name, ds_name, reason)
                try:
                    storage.ClearVStorageObjectControlFlags(
                        id=disk,
                        datastore=datastore,
                        controlFlags=[vim.vslm.VStorageObjectControlFlag.enableChangedBlockTracking],
                    )
                    _cbt_cleared = True
                    continue
                except Exception as clear_exc:
                    logger.error("volume.delete cbt_disable_failed volume=%s datastore=%s error=%s",
                                 name, ds_name, clear_exc)
                    raise RuntimeError(
                        f"Cannot delete volume '{name}': the disk has a broken Change Block Tracking state "
                        f"and clearing CBT failed ({clear_exc}). "
                        f"SSH into the ESXi host owning the datastore '{ds_name}' and remove the stale "
                        f".ctk.vmdk file alongside the VMDK manually, then retry."
                    ) from exc
            if find_disk(content, storage, datastore, name, True) is None:
                logger.warning("volume.delete error_ignored volume=%s datastore=%s reason=disk_is_gone_anyway", name, ds_name)
                return
            raise
        except Exception as exc:
            if find_disk(content, storage, datastore, name, True) is None:
                logger.warning("volume.delete error_ignored volume=%s datastore=%s reason=disk_is_gone_anyway error=%s", name, ds_name, tools.errors.describe(exc))
                return
            raise

def create_disk( service_instance, content, storage, datastore, name, size, provisioning_type=DEFAULT_PROVISIONING_TYPE):

    disk = find_disk(content,storage,datastore,name)
    
    if ( disk != None ):
        ds_name = getattr(datastore, 'name', datastore)
        logger.info("volume.create already_exists volume=%s datastore=%s", name, ds_name)
        tools.metrics.track_idempotent_operation('disk_create', 'already_exists')
        return disk

    spec = vim.vslm.CreateSpec()
    spec.name = str(name)
    spec.capacityInMB = int(math.ceil(size / 1024 / 1024))
    ds_name = getattr(datastore, 'name', datastore)
    logger.info("volume.create volume=%s size=%s datastore=%s provisioning=%s", name, tools.logutil.format_bytes(spec.capacityInMB * 1024 * 1024), ds_name, provisioning_type)
    spec.metadata.append( vim.KeyValue(key="isnomad",value="yes") )
    spec.backingSpec = vim.vslm.CreateSpec.DiskFileBackingSpec()
    spec.backingSpec.provisioningType = provisioning_type
    spec.backingSpec.datastore = datastore
    
    logger.debug("volume.create spec=%s", " ".join(str(spec).split()))
    storage = content.vStorageObjectManager
    task = storage.CreateDisk_Task(spec)

    with tools.metrics.track_vcenter_task('disk_create'):
        WaitForTask(task)

    disk = find_disk(content, storage, datastore, name)
    if disk is not None:
        logger.debug("volume.create disable_cbt volume=%s", name)
        storage.ClearVStorageObjectControlFlags(
            id=disk.config.id,
            datastore=datastore,
            controlFlags=[vim.vslm.VStorageObjectControlFlag.enableChangedBlockTracking],
        )
    return disk

def formatDisk(disk, fs_type=None, name=None):
    device_path = _normalize_device_path(disk)
    resolved_fs = _resolve_fs_type(fs_type)
    if has_filesystem(device_path):
        logger.debug("volume.format skip device=%s reason=has_filesystem", device_path)
        return

    logger.info("volume.format device=%s fs=%s (new disk without a filesystem)", device_path, resolved_fs)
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
        raise Exception(f"Creating a {resolved_fs} filesystem on {device_path} failed (rc={r.returncode}): {_oneline(r.stderr)}")
    logger.debug("volume.format done device=%s fs=%s", device_path, resolved_fs)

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
        logger.debug("device.resolve unit=%s device=%s path=%s", diskUnit, device_name, matches[0])
        return device_name

    # Fallback to the previous deterministic guess
    device_name = 'sd' + chr(97 + diskUnit)
    logger.warning("device.resolve fallback unit=%s device=%s: no device for this SCSI unit in sysfs (%s); "
                   "guessing the name from the unit number, which can be wrong", diskUnit, device_name, sysfs_glob)
    return device_name

def _force_unlock_disk(content, backing_file_path, exclude_vm=None):
    """
    Find which VM still has this VMDK attached and detach it if powered off.

    After a power failure, the VMX process dies without calling ReconfigVM to
    remove the disk, leaving the VMFS lock file in place. vSphere still shows
    the disk in that VM's hardware config. Removing it there releases the lock.

    Returns (detached, owner_name):
      (True,  vm_name) — disk detached from a powered-off stale owner
      (False, vm_name) — owner found but it is powered on; not safe to detach
      (False, None)    — no owner found in the vSphere inventory
    """
    container = content.viewManager.CreateContainerView(
        content.rootFolder, [vim.VirtualMachine], True
    )
    try:
        for candidate in container.view:
            if exclude_vm is not None and candidate._moId == exclude_vm._moId:
                continue
            try:
                devices = candidate.config.hardware.device
            except Exception:
                continue
            for dev in devices:
                if not hasattr(dev.backing, 'fileName'):
                    continue
                if dev.backing.fileName != backing_file_path:
                    continue
                owner_name = candidate.name
                power_state = candidate.runtime.powerState
                logger.warning("volume.unlock owner_found vm=%s power_state=%s backing=%s",
                               owner_name, power_state, backing_file_path)
                if power_state != vim.VirtualMachine.PowerState.poweredOff:
                    logger.warning("volume.unlock skip vm=%s reason=owner_vm_powered_on", owner_name)
                    return False, owner_name
                spec = vim.vm.ConfigSpec()
                rm = vim.vm.device.VirtualDeviceSpec()
                rm.operation = vim.vm.device.VirtualDeviceSpec.Operation.remove
                rm.device = dev
                spec.deviceChange = [rm]
                logger.warning("volume.unlock detaching vm=%s unit=%s backing=%s reason=owner_vm_powered_off",
                               owner_name, dev.unitNumber, backing_file_path)
                WaitForTask(candidate.ReconfigVM_Task(spec=spec))
                logger.info("volume.unlock done vm=%s backing=%s", owner_name, backing_file_path)
                return True, owner_name
    finally:
        container.Destroy()
    logger.warning("volume.unlock no_owner backing=%s (no VM in the inventory has this disk; the lock is held elsewhere)", backing_file_path)
    return False, None


def _remove_disk_device(vm, device):
    """Remove a disk device from a VM's configuration. The disk file itself is kept."""
    change = vim.vm.device.VirtualDeviceSpec()
    change.operation = vim.vm.device.VirtualDeviceSpec.Operation.remove
    change.device = device
    with tools.metrics.track_vcenter_task('disk_detach'):
        WaitForTask(vm.ReconfigVM_Task(spec=vim.vm.ConfigSpec(deviceChange=[change])))


def find_disk_owners(content, backing_path, exclude_vm=None):
    """VMs (other than exclude_vm) that have backing_path in their configuration.

    Returns a list of dicts: vm, name, power_state, connection_state, device.
    Looks at the VM configurations instead of the FCD association API: disks this driver
    attaches by file path are not registered as FCD attachments (no vDiskId), so that API
    may not see them. One PropertyCollector call covers all VMs.
    """
    container = content.viewManager.CreateContainerView(content.rootFolder, [vim.VirtualMachine], True)
    try:
        pc = vmodl.query.PropertyCollector
        traversal = pc.TraversalSpec(name="view", path="view", skip=False, type=vim.view.ContainerView)
        spec = pc.FilterSpec(
            objectSet=[pc.ObjectSpec(obj=container, skip=True, selectSet=[traversal])],
            propSet=[pc.PropertySpec(type=vim.VirtualMachine, all=False, pathSet=[
                "name", "runtime.powerState", "runtime.connectionState", "config.hardware.device"])],
        )
        owners = []
        for obj_content in content.propertyCollector.RetrieveContents([spec]):
            if exclude_vm is not None and obj_content.obj._moId == exclude_vm._moId:
                continue
            props = {p.name: p.val for p in obj_content.propSet or []}
            for dev in props.get("config.hardware.device") or []:
                if isinstance(dev, vim.vm.device.VirtualDisk) and getattr(dev.backing, "fileName", None) == backing_path:
                    owners.append({
                        "vm": obj_content.obj,
                        "name": props.get("name", obj_content.obj._moId),
                        "power_state": str(props.get("runtime.powerState", "unknown")),
                        "connection_state": str(props.get("runtime.connectionState", "unknown")),
                        "device": dev,
                    })
        return owners
    finally:
        container.Destroy()


def release_from_other_vms(content, vdisk, vm):
    """Make sure no other VM still has this (single-writer) disk in its configuration.

    A VM that went down keeps the disk in its configuration. Attaching it elsewhere works
    (a powered-off VM holds no lock), but the old VM then cannot power on any more because
    its disk is locked by the new one. So:
    - powered off, host connected: remove the disk from that VM, then attach here;
    - powered on or suspended: refuse, the VM may still write to the disk;
    - host not connected: refuse, the driver cannot tell whether the VM still runs
      (ATTACH_WHEN_OWNER_UNREACHABLE=1 attaches anyway).
    """
    path = vdisk.config.backing.filePath
    volume = getattr(vdisk.config, "name", path)
    for owner in find_disk_owners(content, path, exclude_vm=vm):
        name, power, conn = owner["name"], owner["power_state"], owner["connection_state"]
        if conn != "connected":
            if _env_enabled("ATTACH_WHEN_OWNER_UNREACHABLE", "0"):
                logger.warning("volume.release skip volume=%s owner_vm=%s connection=%s reason=ATTACH_WHEN_OWNER_UNREACHABLE=1 "
                               "(attaching anyway; '%s' cannot power on until the disk is removed from it)",
                               volume, name, conn, name)
                continue
            raise VolumeInUseError(
                f"Volume '{volume}' is still attached to VM '{name}', whose host is {conn}. "
                f"The driver cannot tell whether that VM still writes to the disk, so it does not attach it here. "
                f"Bring the host back and power the VM off, or remove the disk from VM '{name}' in vCenter "
                f"(Edit Settings, remove the hard disk without deleting it from the datastore). "
                f"Set ATTACH_WHEN_OWNER_UNREACHABLE=1 to attach anyway."
            )
        if power != "poweredOff":
            raise VolumeInUseError(
                f"Volume '{volume}' is attached to VM '{name}', which is {power}. "
                f"A disk without multi-writer cannot be used by two VMs: stop the allocation that uses it on "
                f"'{name}' first, or power that VM off."
            )
        logger.warning("volume.release volume=%s owner_vm=%s unit=%s reason=owner_vm_powered_off "
                       "(removing the disk from it so it can be attached here and the VM can power on again)",
                       volume, name, owner["device"].unitNumber)
        _remove_disk_device(owner["vm"], owner["device"])
        logger.info("volume.release done volume=%s owner_vm=%s", volume, name)


def _is_fcd_disk(dev):
    """A disk attached as FCD, or a disk file in the datastore's fcd/ folder (attached by path)."""
    if not isinstance(dev, vim.vm.device.VirtualDisk):
        return False
    if getattr(dev, "vDiskId", None) is not None:
        return True
    return re.match(r"^\[[^\]]+\] fcd/", getattr(dev.backing, "fileName", "") or "") is not None


def _device_for_unit_strict(unit):
    """Block device name for a SCSI unit, only when exactly one device matches; else None."""
    matches = glob.glob(f"/sys/class/scsi_device/*:*:{unit}:*/device/block/*")
    return os.path.basename(matches[0]) if len(matches) == 1 else None


def _block_device_in_use(name):
    """Why /dev/<name> is in use (mounted, swap, holder such as LVM), or None."""
    pattern = re.compile(rf"^{re.escape(name)}p?\d*$")
    for dev, target, _ in read_mounts():
        if dev.startswith("/dev/") and pattern.match(os.path.basename(os.path.realpath(dev))):
            return f"mounted_at {target}"
    try:
        with open("/proc/swaps") as fh:
            for line in fh.readlines()[1:]:
                if pattern.match(os.path.basename(os.path.realpath(line.split()[0]))):
                    return "swap"
    except OSError:
        pass
    for holders in glob.glob(f"/sys/block/{name}/holders/*") + glob.glob(f"/sys/block/{name}/{name}*/holders/*"):
        return f"held_by {os.path.basename(holders)}"
    return None


def _block_device_size(name):
    try:
        with open(f"/sys/block/{name}/size") as fh:
            return int(fh.read().strip()) * 512
    except (OSError, ValueError):
        return None


def _disk_size_bytes(dev):
    """Size of a VM disk device as vCenter reports it, or None when unknown."""
    return getattr(dev, "capacityInBytes", None) or (getattr(dev, "capacityInKB", 0) or 0) * 1024 or None


def detach_unused_volumes(vm):
    """Detach FCD volumes that are attached to this VM but not in use on this node.

    After this VM was down, its volumes are still attached but nothing is mounted. Left
    attached, they cannot be used by other nodes (or they block this VM from powering on
    next time). A disk is only detached when its Linux device is found unambiguously, has
    the same size as the disk in vCenter, and is not mounted, used as swap or held by
    another device (LVM, dm). Returns (detached, in_use, skipped).
    """
    detached = in_use = skipped = 0
    for dev in vm.config.hardware.device:
        if not _is_fcd_disk(dev):
            continue
        path = dev.backing.fileName
        unit = dev.unitNumber
        name = _device_for_unit_strict(unit)
        if name is None:
            logger.warning("volume.cleanup skip vm=%s unit=%s backing=%s reason=device_not_found_unambiguously", vm.name, unit, path)
            skipped += 1
            continue
        size = _block_device_size(name)
        expected = _disk_size_bytes(dev)
        if not expected or size != expected:
            logger.warning("volume.cleanup skip vm=%s unit=%s device=/dev/%s backing=%s reason=size_mismatch device_size=%s disk_size=%s",
                           vm.name, unit, name, path, size, expected)
            skipped += 1
            continue
        reason = _block_device_in_use(name)
        if reason:
            logger.debug("volume.cleanup keep vm=%s unit=%s device=/dev/%s reason=%s", vm.name, unit, name, reason)
            in_use += 1
            continue
        logger.info("volume.cleanup detach vm=%s unit=%s device=/dev/%s backing=%s reason=attached_but_not_in_use",
                    vm.name, unit, name, path)
        _remove_disk_device(vm, dev)
        detached += 1
    return detached, in_use, skipped


def add_fcd_to_vm(vm, vdisk, datastore, multi_writer=False, content=None, grpc_context=None, mode=None):
    """
    Add already existing first class disk to vm.

    `mode` is the disk mode (see disk_mode()); multi-writer disks are always independent_persistent.
    """
    mode = "independent_persistent" if multi_writer else disk_mode(mode)
    found = None
    used_units = set()
    ds_name = getattr(datastore, 'name', datastore)
    logger.debug("volume.attach scan vm=%s datastore=%s backing=%s", vm.name, ds_name, vdisk.config.backing.filePath)
    for dev in vm.config.hardware.device:
        if hasattr(dev.backing, 'fileName'):
            logger.debug("volume.attach existing_device vm=%s unit=%s backing=%s", vm.name, dev.unitNumber, dev.backing.fileName)
            used_units.add(int(dev.unitNumber))
            if dev.backing.fileName == vdisk.config.backing.filePath:
                found = dev
        if isinstance(dev, vim.vm.device.VirtualSCSIController):
            controller = dev

    if found is not None:
        unit_number = int(found.unitNumber)
        tools.metrics.track_idempotent_operation('disk_attach', 'already_attached')
    else:
        # unit 7 is reserved for the SCSI controller
        free_units = [u for u in range(16) if u != 7 and u not in used_units]
        if not free_units:
            raise Exception("We don't support this many disks.")
        unit_number = free_units[0]

    if found != None :
        current_mode = getattr(found.backing, "diskMode", None)
        logger.info("volume.attach already_attached vm=%s unit=%s backing=%s disk_mode=%s", vm.name, unit_number,
                    vdisk.config.backing.filePath, current_mode)
        if current_mode and current_mode != mode:
            logger.info("volume.attach disk_mode_differs vm=%s backing=%s current=%s wanted=%s "
                        "(applied the next time the volume is attached)", vm.name, vdisk.config.backing.filePath,
                        current_mode, mode)
    else:
        # A multi-writer disk is meant to be attached to several VMs at once.
        if content is not None and not multi_writer:
            release_from_other_vms(content, vdisk, vm)
        logger.info("volume.attach vm=%s unit=%s backing=%s multi_writer=%s disk_mode=%s", vm.name, unit_number,
                    vdisk.config.backing.filePath, multi_writer, mode)
        # Setting backings
        spec = vim.vm.ConfigSpec()
        disk_spec = vim.vm.device.VirtualDeviceSpec()
        disk_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.add
        disk_spec.device = vim.vm.device.VirtualDisk()
        disk_spec.device.backing = vim.vm.device.VirtualDisk.FlatVer2BackingInfo()
        disk_spec.device.backing.diskMode = mode
        disk_spec.device.backing.fileName = vdisk.config.backing.filePath
        disk_spec.device.backing.thinProvisioned = True
        if multi_writer:
            # Enable multi-writer for shared disks (required for MULTI_NODE_MULTI_WRITER)
            sharing = getattr(getattr(vim.vm.device, "VirtualDiskOption", None), "Sharing", None)
            sharing_value = getattr(sharing, "sharingMultiWriter", None) if sharing else None
            disk_spec.device.backing.sharing = sharing_value or "sharingMultiWriter"
            disk_spec.device.backing.thinProvisioned = False
        disk_spec.device.unitNumber = unit_number
        disk_spec.device.controllerKey = controller.key

        #creating the list
        dev_changes = []
        dev_changes.append( disk_spec )
        spec.deviceChange = dev_changes

        #Sending the request
        _max_retries = int(os.getenv("FILE_LOCKED_RETRIES", "3"))
        _retry_delay = float(os.getenv("FILE_LOCKED_RETRY_DELAY", "5"))
        _last_locked_exc = None
        _cbt_disabled = False
        for attempt in range(_max_retries + 1):
            if grpc_context is not None and not grpc_context.is_active():
                logger.warning("volume.attach cancelled vm=%s backing=%s attempt=%d reason=Nomad_cancelled_the_request",
                               vm.name, vdisk.config.backing.filePath, attempt + 1)
                return None
            task = vm.ReconfigVM_Task(spec=spec)
            try:
                with tools.metrics.track_vcenter_task('disk_attach'):
                    WaitForTask(task)
                _last_locked_exc = None
                break
            except vim.fault.FileLocked as exc:
                _last_locked_exc = exc
                if attempt < _max_retries:
                    _lock_mac = _extract_lock_mac(exc)
                    _lock_host = None
                    if _lock_mac and content is not None:
                        try:
                            _lock_host = _resolve_vmfs_lock_host(content, _lock_mac)
                        except Exception:
                            pass
                    _owner = f"host '{_lock_host}'" if _lock_host else (f"MAC {_lock_mac}" if _lock_mac else "unknown host")
                    logger.warning("volume.attach file_locked vm=%s backing=%s lock_owner=%s attempt=%d/%d retry_in=%.0fs",
                                   vm.name, vdisk.config.backing.filePath, _owner, attempt + 1, _max_retries, _retry_delay)
                    if grpc_context is not None and not grpc_context.is_active():
                        logger.warning("volume.attach cancelled vm=%s backing=%s reason=Nomad_cancelled_the_request",
                                       vm.name, vdisk.config.backing.filePath)
                        return None
                    time.sleep(_retry_delay)
            except vim.fault.InvalidState as exc:
                is_cbt_mismatch = any(
                    getattr(fm, 'key', '') == 'vim.hostd.vmsvc.cbt.fcdCbtMismatch'
                    for fm in getattr(exc, 'faultMessage', [])
                )
                if is_cbt_mismatch and not _cbt_disabled and content is not None:
                    logger.warning("volume.attach cbt_mismatch vm=%s backing=%s action=disable_cbt_and_retry",
                                   vm.name, vdisk.config.backing.filePath)
                    content.vStorageObjectManager.ClearVStorageObjectControlFlags(
                        id=vdisk.config.id,
                        datastore=datastore,
                        controlFlags=[vim.vslm.VStorageObjectControlFlag.enableChangedBlockTracking],
                    )
                    _cbt_disabled = True
                else:
                    raise

        if _last_locked_exc is not None:
            # Retries exhausted — try to find and detach the stale owner VM
            if content is not None:
                logger.warning("volume.attach still_locked vm=%s backing=%s action=look_for_stale_owner_vm",
                               vm.name, vdisk.config.backing.filePath)
                try:
                    unlocked, owner_name = _force_unlock_disk(content, vdisk.config.backing.filePath, exclude_vm=vm)
                except Exception as unlock_exc:
                    logger.error("volume.unlock failed vm=%s backing=%s error=%s",
                                 vm.name, vdisk.config.backing.filePath, tools.errors.describe(unlock_exc))
                    unlocked, owner_name = False, None

                if unlocked:
                    logger.info("volume.attach retry vm=%s backing=%s reason=detached_from_stale_owner owner=%s",
                                vm.name, vdisk.config.backing.filePath, owner_name)
                    task = vm.ReconfigVM_Task(spec=spec)
                    try:
                        with tools.metrics.track_vcenter_task('disk_attach'):
                            WaitForTask(task)
                    except vim.fault.FileLocked as exc:
                        raise FileLockedException(
                            _describe_file_locked(exc, vdisk.config.backing.filePath, content=content) +
                            f" Disk was detached from stale owner VM '{owner_name}' but the lock persists. "
                            f"The VMFS datastore may need additional time to release the lock — retry in a few minutes."
                        ) from exc
                    # Fall through to rescan below
                elif owner_name is not None:
                    raise FileLockedException(
                        f"Disk '{vdisk.config.backing.filePath}' is locked by VM '{owner_name}' which is "
                        f"still powered on. Manually detach the disk from '{owner_name}' in vCenter, "
                        f"or power it off first."
                    ) from _last_locked_exc
                else:
                    raise FileLockedException(
                        _describe_file_locked(_last_locked_exc, vdisk.config.backing.filePath, content=content)
                    ) from _last_locked_exc
            else:
                raise FileLockedException(
                    _describe_file_locked(_last_locked_exc, vdisk.config.backing.filePath)
                ) from _last_locked_exc

    rescan_disk(unit_number)

    logger.debug("volume.attach rescanned vm=%s unit=%s", vm.name, unit_number)
    time.sleep(1)

    # A device that is already mounted (e.g. the same volume used by another allocation on
    # this node) is left alone: unmounting it here would pull it away from a running task.
    device = "/dev/" + getDeviceName(unit_number)
    logger.debug("volume.attach done vm=%s unit=%s device=%s mounted_at=%s",
                 vm.name, unit_number, device, ",".join(mount_targets_of(device)) or "-")

    return unit_number


def _unescape_mount_field(value):
    """/proc/mounts writes space, tab, newline and backslash as octal escapes (\\040, ...)."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), value)


def read_mounts():
    """Current mounts as a list of (device, target, fs_type)."""
    mounts = []
    with open("/proc/mounts", "r") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) >= 3:
                mounts.append((_unescape_mount_field(parts[0]), _unescape_mount_field(parts[1]), parts[2]))
    return mounts


def _same_path(a, b):
    return os.path.realpath(a) == os.path.realpath(b)


def mount_targets_of(device):
    """All mount points of a block device."""
    return [target for dev, target, _ in read_mounts() if dev.startswith("/") and _same_path(dev, device)]


def device_mounted_at(target):
    """The device mounted on target (the top one when mounts are stacked), or None."""
    found = None
    for dev, mnt, _ in read_mounts():
        if _same_path(mnt, target):
            found = dev
    return found


def umount_fcd( target, attempts=5 ):
    """Unmount target, also when several mounts are stacked on it. Not being mounted is fine.
    Raises RuntimeError when target is still mounted afterwards, so the disk is not detached."""
    for _ in range(attempts):
        if device_mounted_at(target) is None:
            logger.debug("volume.unmount not_mounted target=%s", target)
            return
        logger.debug("volume.unmount target=%s", target)
        r = applyChanges("umount " + shlex.quote(target), quiet=True)
        if r.returncode != 0 and device_mounted_at(target) is not None:
            raise RuntimeError(f"Unmounting {target} failed (rc={r.returncode}): {_oneline(r.stderr)}")
    if os.getenv('PRODUCTION') == "YES!" and device_mounted_at(target) is not None:
        raise RuntimeError(f"{target} is still mounted after {attempts} unmounts")

def rescan_disk(unit_number: int):
    """Trigger SCSI bus and device rescan for the given unit number."""
    # Not every VM has host0..host2; a missing host is expected, so failures are quiet.
    applyChanges('echo "- - -" > /sys/class/scsi_host/host2/scan', quiet=True )
    applyChanges('echo "- - -" > /sys/class/scsi_host/host0/scan', quiet=True )
    applyChanges('echo "- - -" > /sys/class/scsi_host/host1/scan', quiet=True )
    applyChanges('echo "1" > /sys/class/block/'+getDeviceName(unit_number)+'/device/rescan')

def mount_fcd( disk, target, fs_type=None, mount_flags=None, name=None ):
    logger.debug("volume.mount device=%s target=%s fs=%s mount_flags=%s", disk, target, fs_type, mount_flags)
    device_path = _normalize_device_path(disk)
    os.makedirs( target, exist_ok=True )

    # NodePublishVolume must be idempotent: a repeated call for a target that already has
    # this device mounted succeeds without mounting it a second time.
    current = device_mounted_at(target)
    if current is not None:
        if _same_path(current, device_path):
            logger.info("volume.mount already_mounted device=%s target=%s", device_path, target)
            return
        raise ValueError(f"Target {target} already has another device mounted ({current}); expected {device_path}")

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

    result = applyChanges(" ".join(shlex.quote(part) for part in mount_cmd))

    if result.returncode != 0:
        raise Exception(f"Mounting {device_path} on {target} failed (rc={result.returncode}): {_oneline(result.stderr)}")
    logger.info("volume.mount device=%s target=%s fs=%s options=%s", device_path, target, resolved_fs, ",".join(mount_opts) or "-")

    result = grow_filesystem(device_path, target, resolved_fs, mounted=True)
    if result.returncode != 0:
        raise Exception(f"Growing the {resolved_fs} filesystem on {device_path} failed (rc={result.returncode}): {_oneline(result.stderr)}")


def remove_fcd_from_vm(vm, vdisk, datastore):
    """
    Remove first class disk from vm
    """
    ds_name = getattr(datastore, 'name', datastore)
    logger.debug("volume.detach start vm=%s datastore=%s backing=%s", vm.name, ds_name, getattr(vdisk.config.backing, "filePath", "<unknown>") if vdisk else "<none>")
    if vdisk == None :
        logger.info("volume.detach skip vm=%s reason=no_disk", vm.name)
        return
    found = 0
    for dev in vm.config.hardware.device:
        if hasattr(dev.backing, 'fileName'):
            if ( dev.backing.fileName == vdisk.config.backing.filePath ):
                found = dev
        if isinstance(dev, vim.vm.device.VirtualSCSIController):
            controller = dev

    if found == 0 :
        logger.info("volume.detach skip vm=%s backing=%s reason=not_attached_to_this_vm", vm.name, vdisk.config.backing.filePath)
        return False

    virtual_hdd_spec = vim.vm.device.VirtualDeviceSpec()
    #virtual_hdd_spec.fileOperation = vim.vm.device.VirtualDeviceSpec.FileOperation.destroy
    virtual_hdd_spec.operation = vim.vm.device.VirtualDeviceSpec.Operation.remove
    virtual_hdd_spec.device = found
    spec = vim.vm.ConfigSpec()
    spec.deviceChange = [virtual_hdd_spec]
    with tools.metrics.track_vcenter_task('disk_detach'):
        WaitForTask(vm.ReconfigVM_Task(spec=spec))

    logger.info("volume.detach vm=%s unit=%s backing=%s", vm.name, found.unitNumber, vdisk.config.backing.filePath)

    return True


def attached_unit(vm, vdisk):
    """SCSI unit number of vdisk on vm, or None when it is not attached."""
    for dev in vm.config.hardware.device:
        if getattr(dev.backing, 'fileName', None) == vdisk.config.backing.filePath:
            return int(dev.unitNumber)
    return None
   
