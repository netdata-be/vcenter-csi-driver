"""
Logging helpers: one place for the log setup, redaction of CSI secrets and
human-readable sizes.

Log lines start with an event name (e.g. "volume.publish", "vcenter.connected",
"cmd.failed") followed by key=value fields, so they can be grepped and parsed.
"""

import json
import logging
import os

from google.protobuf import text_format

_configured = False


class JsonFormatter(logging.Formatter):
    """One JSON object per line: time, level, logger, event and the full message."""

    def format(self, record):
        message = record.getMessage()
        entry = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name.removeprefix("tools."),
            "event": message.split(" ", 1)[0],
            "message": message,
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def setup_logging():
    """Configure the root logger once. LOG_LEVEL (default INFO), LOG_FORMAT=text|json."""
    global _configured
    if _configured:
        return
    _configured = True
    handler = logging.StreamHandler()
    if os.getenv("LOG_FORMAT", "text").lower() == "json":
        handler.setFormatter(JsonFormatter())
    else:
        # The event prefix (server., vcenter., volume., ...) already says where a line comes
        # from, so the logger name is left out; it is still in the JSON format.
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())


def redact_request(request):
    """One-line dump of a CSI request with every value in a `secrets` field replaced by <redacted>."""
    copy = type(request)()
    copy.CopyFrom(request)
    for field in copy.DESCRIPTOR.fields:
        if field.name == "secrets":
            secrets = getattr(copy, field.name)
            for key in list(secrets.keys()):
                secrets[key] = "<redacted>"
    return text_format.MessageToString(copy, as_one_line=True)


def format_bytes(size):
    """1073741824 -> '1GiB', 1610612736 -> '1.5GiB', 0 -> '0B'."""
    try:
        size = float(size)
    except (TypeError, ValueError):
        return str(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(size) < 1024:
            return f"{size:.1f}".rstrip("0").rstrip(".") + unit
        size /= 1024
    return f"{size:.1f}".rstrip("0").rstrip(".") + "TiB"
