import functools
import threading

# Node/Controller RPCs (attach, mount, create, ...) must never run concurrently:
# e.g. device name detection after attaching a disk assumes nothing else changes
# in the meantime. Identity RPCs (Probe) are NOT serialized so health checks keep
# answering while a long disk operation is running.
_operation_lock = threading.Lock()


def serialized(func):
    """Run the decorated RPC while holding the global operation lock."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _operation_lock:
            return func(*args, **kwargs)

    return wrapper
