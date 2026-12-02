from pyVmomi import vim

import concurrent.futures
import logging
import os
import socket
import math
import threading
import time

from tools.disks import create_disk, remove_disk,remove_fcd_from_vm,prepare_disk,get_obj,find_disk,add_fcd_to_vm,getDeviceName,mount_fcd,umount_fcd
import tools.metrics
from tools.errors import VCenterConnectionError

import grpc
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


# One shared vCenter session per process instead of a new login per RPC.
_session = None  # (service_instance, content)
_session_lock = threading.Lock()

# After a failed login, don't try again for a while: every probe (~10s) would
# otherwise hit vCenter with the wrong password and may lock the account.
_LOGIN_RETRY_INTERVAL = float(os.getenv('VCENTER_LOGIN_RETRY_INTERVAL', '60'))
_login_failure = None  # (timestamp, VCenterConnectionError)

# Probe runs the session check in a background thread so it can give up after a timeout.
_probe_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="vcenter-probe")
_probe_future = None
_probe_lock = threading.Lock()

# vCenter reachability as seen by the driver. Only changes are logged, not every probe.
_status = {"state": "unknown", "since": time.time(), "error": None}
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
    now = time.time()
    with _status_lock:
        previous, since, previous_error = _status["state"], _status["since"], _status["error"]
        tools.metrics.vcenter_up.set(1 if ok else 0)
        if ok:
            if previous == "connected":
                return
            _status.update(state="connected", since=now, error=None)
        else:
            if previous == "unavailable" and previous_error == error:
                return
            _status.update(state="unavailable", since=since if previous == "unavailable" else now, error=error)
    host = os.getenv('VMWARE_HOST')
    if ok and previous == "unavailable":
        logger.info("vcenter.restored host=%s after=%s", host, format_duration(now - since))
    elif not ok:
        logger.error("vcenter.unavailable host=%s error=%s", host, error)


def vcenter_status():
    """Snapshot of the vCenter status: {'state': 'unknown'|'connected'|'unavailable', 'since': ts, 'error': str|None}."""
    with _status_lock:
        return dict(_status)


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
        logger.debug("vcenter.session check_failed error=%s", exc)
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
            logger.info("diskmanager.init datacenter name=%s", getattr(self.datacenter, 'name', self.datacenter_name))
        else:
            logger.info("diskmanager.init datacenter not specified; using all datacenters")

        self.storage = self.content.vStorageObjectManager
        self.datastore_name = datastore_name or os.getenv('VMWARE_DATASTORE')
        self.datastore = None
        self.provisioning_type = provisioning_type or os.getenv("PROVISIONING_TYPE", "eagerZeroedThick")
        if self.datastore_name:
            self.datastore = self._get_datastore(self.datastore_name)
            logger.info("diskmanager.init datastore name=%s", getattr(self.datastore, 'name', self.datastore_name))
        else:
            logger.info("diskmanager.init datastore not preset; will resolve per-volume")

        logger.debug("diskmanager.init hostname=%s", self.hostname)

    def _get_datastore(self, datastore_name):
        logger.debug("diskmanager.datastore.lookup name=%s", datastore_name)
        available = self._available_datastores_str()
        if not datastore_name:
            raise ValueError(f"Datastore '<unspecified>' not found. Available datastores: {available}")
        try:
            datastore = get_obj(self.content, [vim.Datastore], datastore_name)
        except Exception as exc:
            logger.error("diskmanager.datastore.lookup_failed name=%s error=%s", datastore_name, exc)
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
            logger.warning("diskmanager.datastores.list_failed error=%s", exc)
            names = []
        return ", ".join(names) if names else "<none>"

    def _get_datacenter(self, datacenter_name):
        logger.debug("diskmanager.datacenter.lookup name=%s", datacenter_name)
        if not datacenter_name:
            return None
        try:
            return get_obj(self.content, [vim.Datacenter], datacenter_name)
        except Exception as exc:
            logger.error("diskmanager.datacenter.lookup_failed name=%s error=%s", datacenter_name, exc)
            raise ValueError(f"Datacenter '{datacenter_name}' not found")

    def _find_datastore_for_volume(self, volume_name):
        for datastore in self._list_datastores():
            if self.datastore and getattr(datastore, 'name', None) == getattr(self.datastore, 'name', None):
                continue
            try:
                disk = find_disk(self.content, self.storage, datastore, volume_name)
            except Exception as exc:
                logger.warning("diskmanager.datastore.scan_failed volume=%s datastore=%s error=%s", volume_name, getattr(datastore, 'name', datastore), exc)
                continue
            if disk:
                logger.info("diskmanager.datastore.resolved volume=%s datastore=%s", volume_name, getattr(datastore, 'name', datastore))
                return datastore, disk
        logger.info("diskmanager.datastore.not_found volume=%s", volume_name)
        return None, None

    def _ensure_datastore_for_volume(self, volume_name, require_disk=True):
        disk = None
        if self.datastore:
            try:
                disk = find_disk(self.content, self.storage, self.datastore, volume_name)
            except Exception as exc:
                logger.warning("diskmanager.datastore.find_failed volume=%s datastore=%s error=%s", volume_name, getattr(self.datastore, 'name', self.datastore), exc)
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
        logger.info("diskmanager.create start host=%s volume=%s size_bytes=%s folder=%s fs=%s", self.hostname, name, size, folder, fs_type)
        datastore = self._require_datastore()
        disk = create_disk( self.service_instance, self.content, os.getenv('VMWARE_FOLDER', 'fcd/'), self.storage, datastore, name, size, provisioning_type=self.provisioning_type )
        logger.info("diskmanager.create prepare vm=%s volume=%s", self.hostname, name)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        prepare_disk( vm, datastore, disk, fs_type )

    @tools.metrics.track_disk_operation('delete')
    def removeDisk(self, folder, name):
        logger.info("diskmanager.remove start host=%s volume=%s folder=%s", self.hostname, name, folder)
        datastore, disk = self._ensure_datastore_for_volume(name, require_disk=False)
        logger.debug("diskmanager.remove found=%s host=%s volume=%s datastore=%s", bool(disk), self.hostname, name, getattr(datastore, 'name', datastore))
        if not datastore:
            logger.info("diskmanager.remove skip host=%s volume=%s reason=datastore_not_found", self.hostname, name)
            return
        remove_disk( self.content, self.storage, datastore, name )
        logger.info("diskmanager.remove complete host=%s volume=%s datastore=%s", self.hostname, name, getattr(datastore, 'name', datastore))

    @tools.metrics.track_disk_operation('expand')
    def expandDisk(self, name, new_size_bytes):
        logger.info("diskmanager.expand start host=%s volume=%s new_size_bytes=%s", self.hostname, name, new_size_bytes)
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
            logger.info("diskmanager.expand no-op volume=%s size_bytes=%s", name, current_bytes)
            return current_bytes

        new_size_mb = requested_mb
        disk_id = find_disk(self.content, self.storage, datastore, name, raw=True)
        logger.info("diskmanager.expand submit volume=%s current_mb=%s new_mb=%s", name, disk.config.capacityInMB, new_size_mb)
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

    @tools.metrics.track_disk_operation('mount')
    def mountDisk(self, name, target, fs_type=None, mount_flags=None, multi_writer=False, grpc_context=None):
        logger.info("diskmanager.mount start host=%s volume=%s target=%s fs=%s mount_flags=%s", self.hostname, name, target, fs_type, mount_flags)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        datastore, disk = self._ensure_datastore_for_volume(name)
        if disk is None:
            raise FileNotFoundError(f"Volume '{name}' not found on any datastore")
        unit_number = add_fcd_to_vm( vm, disk, datastore, multi_writer=multi_writer, content=self.content, grpc_context=grpc_context )
        if unit_number is None:
            logger.info("diskmanager.mount aborted host=%s volume=%s reason=grpc_cancelled", self.hostname, name)
            return
        mount_fcd( '/dev/'+ getDeviceName(unit_number), target, fs_type=fs_type, mount_flags=mount_flags, name=name )
        logger.info("diskmanager.mount complete host=%s volume=%s target=%s device=/dev/%s", self.hostname, name, target, getDeviceName(unit_number))

    @tools.metrics.track_disk_operation('unmount')
    def umountDisk(self, name, target):
        logger.info("diskmanager.umount start host=%s volume=%s target=%s", self.hostname, name, target)
        vm = get_obj( self.content, [vim.VirtualMachine], self.hostname)
        datastore, disk = self._ensure_datastore_for_volume(name)
        umount_fcd( target )
        umount_fcd( target )
        remove_fcd_from_vm( vm, disk, datastore )
        logger.info("diskmanager.umount complete host=%s volume=%s target=%s", self.hostname, name, target)


def available_datastores_str_safe():
    """Return available datastore names or <unknown> if listing fails."""
    try:
        helper = DiskManager(datastore_name=None)
        return helper._available_datastores_str()
    except Exception as exc:
        logger.warning("diskmanager.datastores.safe_list_failed error=%s", exc)
        return "<unknown>"
