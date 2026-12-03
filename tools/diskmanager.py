from pyVmomi import vim

import concurrent.futures
import logging
import tools.logutil
import os
import socket
import math
import threading
import time

from tools.disks import create_disk, remove_disk,remove_fcd_from_vm,prepare_disk,get_obj,find_disk,add_fcd_to_vm,getDeviceName,mount_fcd,umount_fcd,attached_unit,mount_targets_of,detach_unused_volumes
import tools.metrics
import tools.disks
from tools.errors import VCenterConnectionError
import tools.errors

import grpc

from pyVim.connect import SmartConnect
from pyVim.task import WaitForTask

tools.logutil.setup_logging()
logger = logging.getLogger(__name__)

# One shared vCenter session per process instead of a new login per RPC.
_session = None  # (service_instance, content)
_session_lock = threading.Lock()

# After a failed login, don't try again for a while: every probe (every 30s) would
# otherwise hit vCenter with the wrong password and may lock the account.
_LOGIN_RETRY_INTERVAL = float(os.getenv('VCENTER_LOGIN_RETRY_INTERVAL', '60'))
_login_failure = None  # (timestamp, VCenterConnectionError)

# Probe runs the session check in a background thread so it can give up after a timeout.
_probe_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="vcenter-probe")
_probe_future = None
_probe_lock = threading.Lock()

# Nomad probes the plugin every 30s and gives the whole check (Probe plus capabilities)
# 30s (managerFingerprintInterval in Nomad's csimanager). Stay well within that.
PROBE_TIMEOUT = float(os.getenv('VCENTER_PROBE_TIMEOUT', '15'))

# A short vCenter outage is a warning; it becomes an error once it lasts this long.
_ERROR_AFTER = float(os.getenv('VCENTER_ERROR_AFTER', '60'))

# vCenter reachability as seen by the driver. Only changes are logged, not every probe.
# drops: connected -> unavailable transitions since the last take_vcenter_drops().
_status = {"state": "unknown", "since": time.time(), "error": None, "escalated": False, "drops": 0}
_status_lock = threading.Lock()


def format_duration(seconds):
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def _set_vcenter_status(ok, error=None):
    """Record the vCenter state and log changes.

    The first failure is a WARNING: one missed probe is often a blip that is gone by the
    next one. It is logged again as an ERROR once the outage lasts VCENTER_ERROR_AFTER.
    """
    now = time.time()
    host = os.getenv('VMWARE_HOST')
    with _status_lock:
        previous, since, previous_error = _status["state"], _status["since"], _status["error"]
        tools.metrics.vcenter_up.set(1 if ok else 0)
        if ok:
            if previous == "connected":
                return
            _status.update(state="connected", since=now, error=None, escalated=False)
            if previous == "unavailable":
                logger.info("vcenter.restored host=%s after=%s", host, format_duration(now - since))
            return
        if previous != "unavailable":
            if previous == "connected":
                _status["drops"] += 1
                tools.metrics.vcenter_drops_total.inc()
            _status.update(state="unavailable", since=now, error=error, escalated=False)
            logger.warning("vcenter.unavailable host=%s error=%s (an error follows if this lasts %s)",
                           host, error, format_duration(_ERROR_AFTER))
            return
        _status["error"] = error
        lasting = now - since
        if lasting >= _ERROR_AFTER and not _status["escalated"]:
            _status["escalated"] = True
            logger.error("vcenter.unavailable host=%s for=%s error=%s", host, format_duration(lasting), error)
        elif error != previous_error:
            level = logging.ERROR if _status["escalated"] else logging.WARNING
            logger.log(level, "vcenter.unavailable host=%s for=%s error=%s", host, format_duration(lasting), error)


def vcenter_status():
    """Snapshot of the vCenter status: {'state': 'unknown'|'connected'|'unavailable', 'since': ts, 'error': str|None}."""
    with _status_lock:
        return {k: _status[k] for k in ("state", "since", "error")}


def take_vcenter_drops():
    """Number of times vCenter went from connected to unavailable since the previous call, and reset."""
    with _status_lock:
        drops, _status["drops"] = _status["drops"], 0
        return drops


def _login_hints(user, password):
    """Likely causes of a failed login, derived from the credentials without revealing the password."""
    hints = []
    if not user:
        hints.append("VMWARE_USERNAME is empty")
    elif "@" not in user and "\\" not in user:
        hints.append("user name has no domain (try user@domain)")
    elif user != user.strip():
        hints.append("user name has leading/trailing whitespace")
    if not password:
        hints.append("VMWARE_PASSWORD is empty")
    elif password != password.strip():
        hints.append("password has leading/trailing whitespace")
    hints.append(
        "vCenter returns this same error for a locked account or an expired password; "
        "check the vCenter SSO logs"
    )
    return "Hints: " + "; ".join(hints) + "."


def _connect():
    host = os.getenv('VMWARE_HOST')
    user = os.getenv('VMWARE_USERNAME', '')
    password = os.getenv('VMWARE_PASSWORD', '')
    logger.debug("vcenter.connect host=%s", host)
    connect_start = time.time()
    try:
        service_instance = SmartConnect( host=host,
            user=user,
            pwd=password,
            disableSslCertValidation=os.getenv('INSECURE_CERTIFICATE') )
    except vim.fault.InvalidLogin as exc:
        raise VCenterConnectionError(
            f"vCenter login failed for host={host} user={user}: {exc.msg} {_login_hints(user, password)}",
            grpc.StatusCode.FAILED_PRECONDITION,
        ) from None
    except OSError as exc:
        raise VCenterConnectionError(f"Cannot connect to vCenter host={host}: {exc}") from None
    content = service_instance.RetrieveContent()
    duration = time.time() - connect_start
    tools.metrics.vcenter_connection_duration_seconds.observe(duration)
    logger.info("vcenter.connected host=%s user=%s version=\"%s\" duration=%.1fs",
                host, user, getattr(getattr(content, 'about', None), 'fullName', 'unknown'), duration)
    return service_instance, content


def _session_is_valid(content):
    try:
        return content.sessionManager.currentSession is not None
    except Exception as exc:
        logger.debug("vcenter.session check_failed error=%s", tools.errors.describe(exc))
        return False


def get_session():
    """Return the shared (service_instance, content), reconnecting only when the session is gone."""
    global _session, _login_failure
    with _session_lock:
        if _session is not None:
            if _session_is_valid(_session[1]):
                _set_vcenter_status(True)
                return _session
            logger.info("vcenter.session expired host=%s; reconnecting", os.getenv('VMWARE_HOST'))
            _session = None
        if _login_failure is not None:
            failed_at, error = _login_failure
            if time.time() - failed_at < _LOGIN_RETRY_INTERVAL:
                _set_vcenter_status(False, str(error))
                raise VCenterConnectionError(
                    f"{error} (not retrying for {_LOGIN_RETRY_INTERVAL:.0f}s to avoid locking the account)",
                    error.status_code,
                )
        try:
            _session = _connect()
        except VCenterConnectionError as exc:
            if exc.status_code == grpc.StatusCode.FAILED_PRECONDITION:  # wrong credentials
                _login_failure = (time.time(), exc)
            _set_vcenter_status(False, str(exc))
            raise
        _login_failure = None
        _set_vcenter_status(True)
        return _session


def check_vcenter(timeout):
    """Verify the vCenter session within `timeout` seconds or raise VCenterConnectionError.

    A check that is still running from an earlier probe is reused instead of starting another one.
    """
    global _probe_future
    with _probe_lock:
        if _probe_future is None or _probe_future.done():
            _probe_future = _probe_executor.submit(get_session)
        future = _probe_future
    try:
        future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        last_failure = _login_failure
        if last_failure is not None:  # a retry is running; the previous login error is more useful
            raise VCenterConnectionError(str(last_failure[1]), last_failure[1].status_code) from None
        message = f"vCenter host={os.getenv('VMWARE_HOST')} did not respond within {timeout}s"
        _set_vcenter_status(False, message)
        raise VCenterConnectionError(message) from None


class DiskManager():

    def __init__(self, datastore_name=None, provisioning_type=None):
        self.hostname = os.getenv('VMWARE_HOSTNAME', socket.gethostname() )
        self.service_instance, self.content = get_session()

        self.datacenter_name = os.getenv('VMWARE_DATACENTER')
        self.datacenter = None
        if self.datacenter_name:
            self.datacenter = self._get_datacenter(self.datacenter_name)
            logger.debug("datastore.init datacenter=%s", getattr(self.datacenter, 'name', self.datacenter_name))
        else:
            logger.debug("datastore.init datacenter=<all> (VMWARE_DATACENTER not set)")

        self.storage = self.content.vStorageObjectManager
        self.datastore_name = datastore_name or os.getenv('VMWARE_DATASTORE')
        self.datastore = None
        self.provisioning_type = provisioning_type  # resolved when a disk is created
        if self.datastore_name:
            self.datastore = self._get_datastore(self.datastore_name)
            logger.debug("datastore.init datastore=%s vm=%s", getattr(self.datastore, 'name', self.datastore_name), self.hostname)
        else:
            logger.debug("datastore.init datastore=<per volume> vm=%s (no datastore given; searched per volume)", self.hostname)

    def _get_datastore(self, datastore_name):
        logger.debug("datastore.lookup datastore=%s", datastore_name)
        if not datastore_name:
            available = self._available_datastores_str()
            raise ValueError(f"Datastore '<unspecified>' not found. Available datastores: {available}")
        try:
            datastore = get_obj(self.content, [vim.Datastore], datastore_name)
        except RuntimeError as exc:
            # Listing all datastores is only needed for the error message.
            available = self._available_datastores_str()
            logger.error("datastore.not_found datastore=%s available=%s error=%s", datastore_name, available, tools.errors.describe(exc))
            raise ValueError(f"Datastore '{datastore_name}' not found. Available datastores: {available}") from exc
        self.datastore_name = getattr(datastore, 'name', datastore_name)
        return datastore

    def _require_datastore(self):
        if not self.datastore:
            available = self._available_datastores_str()
            raise ValueError(f"Datastore '{self.datastore_name or '<unspecified>'}' not found. Available datastores: {available}")
        return self.datastore

    def _list_datastores(self):
        if self.datacenter:
            return list(getattr(self.datacenter, "datastore", []) or [])
        view = self.content.viewManager.CreateContainerView(self.content.rootFolder, [vim.Datastore], True)
        try:
            datastores = list(view.view)
        finally:
            view.Destroy()
        return datastores

    def _available_datastores_str(self):
        try:
            names = [getattr(ds, 'name', str(ds)) for ds in self._list_datastores()]
        except Exception as exc:
            logger.warning("datastore.list_failed error=%s", tools.errors.describe(exc))
            names = []
        return ", ".join(names) if names else "<none>"

    def _get_datacenter(self, datacenter_name):
        logger.debug("datastore.datacenter_lookup datacenter=%s", datacenter_name)
        if not datacenter_name:
            return None
        try:
            return get_obj(self.content, [vim.Datacenter], datacenter_name)
        except Exception as exc:
            logger.error("datastore.datacenter_not_found datacenter=%s error=%s", datacenter_name, tools.errors.describe(exc))
            raise ValueError(f"Datacenter '{datacenter_name}' not found")

    def _find_datastore_for_volume(self, volume_name):
        for datastore in self._list_datastores():
            if self.datastore and getattr(datastore, 'name', None) == getattr(self.datastore, 'name', None):
                continue
            try:
                disk = find_disk(self.content, self.storage, datastore, volume_name)
            except Exception as exc:
                logger.warning("datastore.scan_failed volume=%s datastore=%s error=%s (skipping this datastore)", volume_name, getattr(datastore, 'name', datastore), tools.errors.describe(exc))
                continue
            if disk:
                logger.debug("datastore.resolved volume=%s datastore=%s", volume_name, getattr(datastore, 'name', datastore))
                return datastore, disk
        logger.info("datastore.volume_not_found volume=%s (searched all datastores)", volume_name)
        return None, None

    def _ensure_datastore_for_volume(self, volume_name, require_disk=True):
        disk = None
        if self.datastore:
            try:
                disk = find_disk(self.content, self.storage, self.datastore, volume_name)
            except Exception as exc:
                logger.warning("datastore.scan_failed volume=%s datastore=%s error=%s (trying the other datastores)", volume_name, getattr(self.datastore, 'name', self.datastore), tools.errors.describe(exc))
            if disk:
                return self.datastore, disk

        datastore, disk = self._find_datastore_for_volume(volume_name)
        if datastore:
            self.datastore = datastore
            self.datastore_name = getattr(datastore, 'name', self.datastore_name)

        if disk or (not require_disk and datastore):
            return datastore, disk

        if require_disk:
            raise FileNotFoundError(f"Volume '{volume_name}' not found on any datastore")
        return None, None

    @tools.metrics.track_disk_operation('create')
    def createDisk(self, folder, name, size, fs_type=None ):
        datastore = self._require_datastore()
        disk = create_disk( self.service_instance, self.content, os.getenv('VMWARE_FOLDER', 'fcd/'), self.storage, datastore, name, size, provisioning_type=tools.disks.provisioning_type(self.provisioning_type) )
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        prepare_disk( vm, datastore, disk, fs_type )

    @tools.metrics.track_disk_operation('delete')
    def removeDisk(self, folder, name):
        datastore, disk = self._ensure_datastore_for_volume(name, require_disk=False)
        logger.debug("volume.delete lookup volume=%s found=%s datastore=%s", name, bool(disk), getattr(datastore, 'name', datastore))
        if not datastore:
            logger.info("volume.delete already_gone volume=%s reason=not_on_any_datastore", name)
            return
        remove_disk( self.content, self.storage, datastore, name )
        logger.debug("volume.delete done volume=%s datastore=%s", name, getattr(datastore, 'name', datastore))

    @tools.metrics.track_disk_operation('expand')
    def expandDisk(self, name, new_size_bytes):
        datastore, disk = self._ensure_datastore_for_volume(name)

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
            logger.info("volume.expand already_big_enough volume=%s size=%s", name, tools.logutil.format_bytes(current_bytes))
            return current_bytes

        new_size_mb = requested_mb
        disk_id = find_disk(self.content, self.storage, datastore, name, raw=True)
        logger.info("volume.expand volume=%s from=%s to=%s datastore=%s", name, tools.logutil.format_bytes(current_bytes), tools.logutil.format_bytes(new_size_mb * mib), getattr(datastore, 'name', datastore))
        def _current_capacity_bytes():
            refreshed = find_disk(self.content, self.storage, datastore, name)
            if refreshed is None:
                return None
            return int(refreshed.config.capacityInMB) * mib

        try:
            task = self.content.vStorageObjectManager.ExtendDisk_Task(
                id=disk_id,
                datastore=datastore,
                newCapacityInMB=new_size_mb,
            )
            with tools.metrics.track_vcenter_task('disk_expand'):
                WaitForTask(task)
        except vim.fault.NoPermission as exc:
            expanded_bytes = _current_capacity_bytes()
            if expanded_bytes is not None and expanded_bytes >= requested_bytes_aligned:
                logger.warning("volume.expand permission_error_ignored volume=%s size=%s reason=disk_was_expanded_anyway", name, tools.logutil.format_bytes(expanded_bytes))
                return expanded_bytes
            raise PermissionError(f"Permission denied expanding volume '{name}': {exc.msg or 'NoPermission'}") from exc
        except Exception as exc:
            expanded_bytes = _current_capacity_bytes()
            if expanded_bytes is not None and expanded_bytes >= requested_bytes_aligned:
                logger.warning("volume.expand error_ignored volume=%s size=%s reason=disk_was_expanded_anyway error=%s", name, tools.logutil.format_bytes(expanded_bytes), tools.errors.describe(exc))
                return expanded_bytes
            raise

        final_bytes = _current_capacity_bytes() or (new_size_mb * mib)
        logger.debug("volume.expand done volume=%s size=%s", name, tools.logutil.format_bytes(final_bytes))
        return final_bytes

    @tools.metrics.track_disk_operation('mount')
    def mountDisk(self, name, target, fs_type=None, mount_flags=None, multi_writer=False, grpc_context=None):
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        datastore, disk = self._ensure_datastore_for_volume(name)
        if disk is None:
            raise FileNotFoundError(f"Volume '{name}' not found on any datastore")
        unit_number = add_fcd_to_vm( vm, disk, datastore, multi_writer=multi_writer, content=self.content, grpc_context=grpc_context )
        if unit_number is None:
            logger.warning("volume.publish cancelled volume=%s vm=%s reason=Nomad_cancelled_the_request", name, self.hostname)
            return
        mount_fcd( '/dev/'+ getDeviceName(unit_number), target, fs_type=fs_type, mount_flags=mount_flags, name=name )

    @tools.metrics.track_disk_operation('unmount')
    def umountDisk(self, name, target):
        # Unmount first: it needs no vCenter, and must also happen when the volume no longer
        # exists. Raises when target stays mounted, so a mounted disk is never detached.
        umount_fcd( target )
        datastore, disk = self._ensure_datastore_for_volume(name)  # FileNotFoundError if gone
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)

        # The same volume can be published to several targets on this node (one per
        # allocation). Only detach when this was the last mount of the disk.
        unit = attached_unit(vm, disk)
        if unit is not None:
            device = "/dev/" + getDeviceName(unit)
            still_mounted = mount_targets_of(device)
            if still_mounted:
                logger.info("volume.detach skip volume=%s device=%s reason=still_mounted_at %s",
                            name, device, ",".join(still_mounted))
                return
        remove_fcd_from_vm( vm, disk, datastore )


def detach_unused_volumes_of_this_vm():
    """Detach volumes attached to this node's VM that nothing on this node uses (see tools.disks)."""
    _, content = get_session()
    hostname = os.getenv('VMWARE_HOSTNAME', socket.gethostname())
    vm = get_obj(content, [vim.VirtualMachine], hostname)
    return detach_unused_volumes(vm)


def available_datastores_str_safe():
    """Return available datastore names or <unknown> if listing fails."""
    try:
        helper = DiskManager(datastore_name=None)
        return helper._available_datastores_str()
    except Exception as exc:
        logger.warning("datastore.list_failed error=%s", tools.errors.describe(exc))
        return "<unknown>"
