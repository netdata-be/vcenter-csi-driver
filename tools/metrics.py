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

# Active volumes gauge - tracks volumes currently mounted on this node.
# Resets to 0 on driver restart; clamped to 0 so it never goes negative.
active_volumes = Gauge(
    'csi_driver_active_volumes',
    'Number of volumes currently mounted on this node (resets on restart)',
    registry=REGISTRY
)
_active_volumes_lock = threading.Lock()
_active_volumes_count = 0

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


def track_rpc_call(service_name):
    """Decorator to track RPC call metrics."""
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
                
                return result
            except Exception as e:
                status = 'error'
                error_code = getattr(e, 'code', type(e).__name__)
                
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


def track_volume_operation(operation_name, status='success'):
    """Record volume operation metric."""
    global _active_volumes_count
    volume_operations_total.labels(
        operation=operation_name,
        status=status
    ).inc()
    if status == 'success':
        with _active_volumes_lock:
            if operation_name == 'publish':
                _active_volumes_count += 1
            elif operation_name == 'unpublish':
                # Clamp to 0: unpublish can arrive for volumes published before a restart
                _active_volumes_count = max(0, _active_volumes_count - 1)
            active_volumes.set(_active_volumes_count)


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
