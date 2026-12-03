import functools
import logging
import re

import grpc
from pyVmomi import vmodl

logger = logging.getLogger(__name__)

# ESXi message keys that mean "the host could not open the disk file". Almost always a VMFS
# lock held by another host, VM or backup proxy; the fault does not say who.
_CANNOT_OPEN_KEYS = {
    "msg.disk.noBackEnd",
    "msg.changetracker.NOTOPEN",
    "vob.fssvec.OpenFile.file.failed",
    "msg.fileio.lock",
    "msg.disklib.LOCKED",
}


def _fault_messages(fault):
    """(key, args, text) for the fault and its causes, without duplicates."""
    seen, out = set(), []
    while fault is not None:
        items = [(None, {}, getattr(fault, "msg", None) or "")]
        for fm in getattr(fault, "faultMessage", None) or []:
            args = {a.key: a.value for a in (getattr(fm, "arg", None) or [])}
            items.append((getattr(fm, "key", None), args, getattr(fm, "message", None) or ""))
        for key, args, text in items:
            text = re.sub(r"\s+", " ", str(text)).strip().rstrip(".")
            if text and text not in seen:
                seen.add(text)
                out.append((key, args, text))
        fault = getattr(fault, "faultCause", None)
    return out


def describe(exc):
    """One readable line for an exception; vCenter faults lose their multi-line dump.

    For a vCenter fault: a hint for known causes, the fault type, then vCenter's own messages.
    """
    if not isinstance(exc, vmodl.MethodFault):
        return re.sub(r"\s+", " ", str(exc)).strip()
    messages = _fault_messages(exc)
    hint = ""
    keys = {key for key, _, _ in messages}
    if keys & _CANNOT_OPEN_KEYS:
        path = next((args.get("1") for key, args, _ in messages if key == "msg.disk.noBackEnd"), None)
        hint = ("the ESXi host cannot open the disk file; it is most likely locked by another ESXi host, "
                "VM or backup proxy that this account cannot see")
        if path:
            flat = path[:-5] + "-flat.vmdk" if path.endswith(".vmdk") else path
            hint += f" (find the owner on an ESXi host with: vmfsfilelockinfo -p {flat})"
        hint += ". "
    text = "; ".join(t for _, _, t in messages) or "no details"
    return f"{hint}vCenter {type(exc).__name__.split('.')[-1]}: {text}"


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
            # The vcenter.unavailable line (once) and the rpc.done line (per call) already
            # report this, so only log it at DEBUG here.
            logger.debug("vcenter.error rpc=%s error=%s", func.__qualname__, exc)
            if not hasattr(context, 'abort'):
                raise  # e.g. the /health endpoint calls Probe with a mock context
            context.abort(exc.status_code, str(exc))
        except vmodl.MethodFault as exc:
            # Any vCenter fault that was not handled more specifically: one clean line, no dump.
            logger.debug("vcenter.fault rpc=%s", func.__qualname__, exc_info=True)
            if not hasattr(context, 'abort'):
                raise
            context.abort(grpc.StatusCode.INTERNAL, describe(exc))

    return wrapper
