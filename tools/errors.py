import functools
import logging

import grpc

logger = logging.getLogger(__name__)


class VCenterConnectionError(Exception):
    """Raised when the connection/login to vCenter fails."""

    def __init__(self, message, status_code=grpc.StatusCode.UNAVAILABLE):
        super().__init__(message)
        self.status_code = status_code


def handle_vcenter_errors(func):
    """Turn a VCenterConnectionError into a clean gRPC error (single log line, no traceback).

    Expects the servicer signature (self, request, context).
    """
    @functools.wraps(func)
    def wrapper(self, request, context):
        try:
            return func(self, request, context)
        except VCenterConnectionError as exc:
            # Probe fails every few seconds while vCenter is down; the vcenter.unavailable /
            # vcenter.restored lines already report that once, so keep these at DEBUG.
            level = logging.DEBUG if func.__name__ == "Probe" else logging.ERROR
            logger.log(level, "%s failed: %s", func.__qualname__, exc)
            if not hasattr(context, 'abort'):
                raise  # e.g. the /health endpoint calls Probe with a mock context
            context.abort(exc.status_code, str(exc))

    return wrapper
