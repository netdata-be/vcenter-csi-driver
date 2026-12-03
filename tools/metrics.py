"""
Prometheus metrics for the vCenter CSI Driver.
"""

from prometheus_client import Counter, Histogram, Gauge, CollectorRegistry, generate_latest
from contextlib import contextmanager
import time
import functools
import logging
import threading

logger = logging.getLogger(__name__)

# Create a registry for metrics
REGISTRY = CollectorRegistry()

# RPC call counter
rpc_calls_total = Counter(
    'csi_driver_rpc_calls_total',
    'Total number of RPC calls',
    ['service', 'method', 'status'],
    registry=REGISTRY
)

# RPC call duration histogram
rpc_call_duration_seconds = Histogram(
    'csi_driver_rpc_call_duration_seconds',
    'RPC call duration in seconds',
    ['service', 'method'],
    registry=REGISTRY,
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 7.5, 10.0)
)

# Volume operations counter
volume_operations_total = Counter(
    'csi_driver_volume_operations_total',
    'Total number of volume operations',
    ['operation', 'status'],
    registry=REGISTRY
)

# Disk operations counter
disk_operations_total = Counter(
    'csi_driver_disk_operations_total',
    'Total number of disk operations',
    ['operation', 'status'],
    registry=REGISTRY
)

# Disk operation duration histogram
disk_operation_duration_seconds = Histogram(
    'csi_driver_disk_operation_duration_seconds',
    'Disk operation duration in seconds',
    ['operation'],
    registry=REGISTRY,
    buckets=(0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 50.0)
)

# Active volumes gauge - volumes this driver run published on this node and that were not
# unpublished since. Keyed by target path, so an unpublish after a failed publish (Nomad
# always cleans up) or for a volume published before a restart does not lower it.
active_volumes = Gauge(
    'csi_driver_active_volumes',
    'Number of volumes currently mounted on this node (resets on restart)',
    registry=REGISTRY
)
_active_volumes_lock = threading.Lock()
_published_targets = set()

# Total volumes gauge - set by ListVolumes to reflect the controller-level inventory
total_volumes = Gauge(
    'csi_driver_total_volumes',
    'Total number of volumes known to the controller',
    registry=REGISTRY
)

# RPC errors counter
rpc_errors_total = Counter(
    'csi_driver_rpc_errors_total',
    'Total number of RPC errors',
    ['service', 'method', 'error_code'],
    registry=REGISTRY
)

# Last successful operation timestamp
last_successful_operation_timestamp = Gauge(
    'csi_driver_last_successful_operation_timestamp',
    'Timestamp of the last successful operation',
    ['operation'],
    registry=REGISTRY
)

# Last error timestamp
last_error_timestamp = Gauge(
    'csi_driver_last_error_timestamp',
    'Timestamp of the last error',
    ['operation', 'error_code'],
    registry=REGISTRY
)

# vCenter connection setup duration (SmartConnect + RetrieveContent)
vcenter_connection_duration_seconds = Histogram(
    'csi_driver_vcenter_connection_duration_seconds',
    'Time to establish a vCenter connection',
    registry=REGISTRY,
    buckets=(0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
)

# vCenter async task duration (WaitForTask), labelled by operation
vcenter_task_duration_seconds = Histogram(
    'csi_driver_vcenter_task_duration_seconds',
    'Time waiting for a vCenter async task to complete',
    ['operation'],
    registry=REGISTRY,
    buckets=(0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)
)

# Idempotent no-op counter — operation already in desired state
idempotent_operations_total = Counter(
    'csi_driver_idempotent_operations_total',
    'Total number of idempotent no-op operations',
    ['operation', 'reason'],
    registry=REGISTRY
)

# Maximum volumes this node can serve (from NodeGetInfo)
node_max_volumes = Gauge(
    'csi_driver_node_max_volumes',
    'Maximum number of volumes that can be attached to this node',
    registry=REGISTRY
)

# Provisioned volume size histogram
volume_provisioned_size_bytes = Histogram(
    'csi_driver_volume_provisioned_size_bytes',
    'Size of provisioned volumes in bytes',
    registry=REGISTRY,
    buckets=(
        1   * 1024**3,
        5   * 1024**3,
        10  * 1024**3,
        20  * 1024**3,
        50  * 1024**3,
        100 * 1024**3,
        200 * 1024**3,
        500 * 1024**3,
        1   * 1024**4,
    )
)


vcenter_up = Gauge(
    'csi_driver_vcenter_up',
    'Whether the driver has a valid vCenter session (1) or not (0)',
    registry=REGISTRY,
)

vcenter_drops_total = Counter(
    'csi_driver_vcenter_drops_total',
    'Number of times the vCenter connection went from up to down',
    registry=REGISTRY,
)

# Calls Nomad makes all the time; left out of the periodic status summary.
ROUTINE_RPCS = {
    "Probe", "GetPluginInfo", "GetPluginCapabilities",
    "NodeGetInfo", "NodeGetCapabilities", "ControllerGetCapabilities",
}
_rpc_summary = {"ok": 0, "failed": 0}
_rpc_summary_lock = threading.Lock()


def _count_rpc(method_name, ok):
    if method_name in ROUTINE_RPCS:
        return
    with _rpc_summary_lock:
        _rpc_summary["ok" if ok else "failed"] += 1


def take_rpc_summary():
    """Return {'ok': n, 'failed': n} for non-routine RPCs since the previous call, and reset."""
    with _rpc_summary_lock:
        summary = dict(_rpc_summary)
        _rpc_summary["ok"] = _rpc_summary["failed"] = 0
    return summary


def published_volume_count():
    """Volumes this driver run published on this node and that are still published."""
    with _active_volumes_lock:
        return len(_published_targets)


_CALLER_ERRORS = {"INVALID_ARGUMENT", "NOT_FOUND", "ALREADY_EXISTS", "OUT_OF_RANGE", "CANCELLED"}


def _rpc_volume(args):
    """Volume a CSI request is about (volume_id, or name for CreateVolume), or '-'."""
    request = args[1] if len(args) > 1 else None
    return getattr(request, "volume_id", "") or getattr(request, "name", "") or "-"


def _rpc_result(args, exc):
    """gRPC status of a failed call plus its message, as set by context.abort()."""
    context = args[2] if len(args) > 2 else None
    try:
        code = context.code()
        details = context.details()
    except Exception:
        code, details = None, None
    name = code.name if hasattr(code, "name") else (type(exc).__name__ if exc else "UNKNOWN")
    if isinstance(details, bytes):
        details = details.decode(errors="replace")
    return name, details or str(exc)


def _log_rpc_done(service_name, method_name, args, duration, exc=None):
    """One line per volume RPC with its outcome; routine calls (Probe, capabilities) are left out."""
    if method_name in ROUTINE_RPCS:
        return
    volume = _rpc_volume(args)
    if exc is None:
        logger.info("rpc.done %s.%s volume=%s result=OK duration=%.1fs",
                    service_name, method_name, volume, duration)
    else:
        code, details = _rpc_result(args, exc)
        # A bad or impossible request from Nomad is a warning; anything else is a driver/vCenter error.
        level = logging.WARNING if code in _CALLER_ERRORS else logging.ERROR
        logger.log(level, "rpc.done %s.%s volume=%s result=%s duration=%.1fs error=%s",
                   service_name, method_name, volume, code, duration, details)


def track_rpc_call(service_name):
    """Decorator to track RPC call metrics and log one rpc.done line per volume RPC."""
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            method_name = func.__name__
            start_time = time.time()
            status = 'success'
            
            try:
                result = func(*args, **kwargs)
                rpc_calls_total.labels(
                    service=service_name,
                    method=method_name,
                    status=status
                ).inc()
                
                # Record last successful operation
                last_successful_operation_timestamp.labels(
                    operation=f"{service_name}.{method_name}"
                ).set(time.time())
                _count_rpc(method_name, ok=True)
                _log_rpc_done(service_name, method_name, args, time.time() - start_time)

                return result
            except Exception as e:
                status = 'error'
                error_code = getattr(e, 'code', type(e).__name__)
                _count_rpc(method_name, ok=False)
                _log_rpc_done(service_name, method_name, args, time.time() - start_time, exc=e)

                rpc_calls_total.labels(
                    service=service_name,
                    method=method_name,
                    status=status
                ).inc()
                
                rpc_errors_total.labels(
                    service=service_name,
                    method=method_name,
                    error_code=str(error_code)
                ).inc()
                
                # Record last error
                last_error_timestamp.labels(
                    operation=f"{service_name}.{method_name}",
                    error_code=str(error_code)
                ).set(time.time())

                raise
            finally:
                # Record duration
                duration = time.time() - start_time
                rpc_call_duration_seconds.labels(
                    service=service_name,
                    method=method_name
                ).observe(duration)
        
        return wrapper
    return decorator


def track_disk_operation(operation_name):
    """Decorator to track disk operation metrics."""
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            start_time = time.time()
            status = 'success'
            
            try:
                result = func(*args, **kwargs)
                disk_operations_total.labels(
                    operation=operation_name,
                    status=status
                ).inc()
                
                # Record last successful operation
                last_successful_operation_timestamp.labels(
                    operation=f"disk.{operation_name}"
                ).set(time.time())
                
                return result
            except Exception as e:
                status = 'error'
                error_code = type(e).__name__
                
                disk_operations_total.labels(
                    operation=operation_name,
                    status=status
                ).inc()
                
                # Record last error
                last_error_timestamp.labels(
                    operation=f"disk.{operation_name}",
                    error_code=error_code
                ).set(time.time())
                
                raise
            finally:
                # Record duration
                duration = time.time() - start_time
                disk_operation_duration_seconds.labels(
                    operation=operation_name
                ).observe(duration)
        
        return wrapper
    return decorator


def track_volume_operation(operation_name, status='success', target_path=None):
    """Record volume operation metric; publish/unpublish pass the target path."""
    volume_operations_total.labels(
        operation=operation_name,
        status=status
    ).inc()
    if status == 'success' and target_path and operation_name in ('publish', 'unpublish'):
        with _active_volumes_lock:
            if operation_name == 'publish':
                _published_targets.add(target_path)
            else:
                _published_targets.discard(target_path)
            active_volumes.set(len(_published_targets))


def set_total_volumes(count):
    """Set the total number of volumes known to the controller."""
    total_volumes.set(count)


@contextmanager
def track_vcenter_task(operation):
    """Context manager that times a WaitForTask block."""
    start = time.time()
    try:
        yield
    finally:
        vcenter_task_duration_seconds.labels(operation=operation).observe(time.time() - start)


def track_idempotent_operation(operation, reason):
    """Record an idempotent no-op (operation already in desired state)."""
    idempotent_operations_total.labels(operation=operation, reason=reason).inc()


def set_node_max_volumes(count):
    """Set the maximum number of volumes this node can serve."""
    node_max_volumes.set(count)


def observe_volume_size(size_bytes):
    """Record the provisioned size of a volume."""
    volume_provisioned_size_bytes.observe(size_bytes)


def get_metrics():
    """Get metrics in Prometheus format."""
    return generate_latest(REGISTRY)
