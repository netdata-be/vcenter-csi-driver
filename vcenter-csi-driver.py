from concurrent import futures

import tools.vspheredisknodeservicer
import tools.vspherediskcontrollerservicer
import tools.vspherediskidentityservicer
import tools.diskmanager
import tools.disks
import tools.concurrency
import tools.metrics
import tools.errors

import logging
import tools.logutil
import json
import time

import os
import signal
import sys

import grpc
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import csi_pb2
import csi_pb2_grpc
from tools.version import VERSION

tools.logutil.setup_logging()
logger = logging.getLogger("driver")


class MetricsHandler(BaseHTTPRequestHandler):
    """HTTP request handler for Prometheus metrics endpoint."""
    
    # Store reference to identity servicer for health checks
    identity_servicer = None
    
    def do_GET(self):
        if self.path == '/metrics':
            metrics_output = tools.metrics.get_metrics()
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; version=0.0.4')
            self.end_headers()
            self.wfile.write(metrics_output)
        elif self.path == '/health':
            self._handle_health_check()
        else:
            self.send_response(404)
            self.send_header('Content-Type', 'text/plain')
            self.end_headers()
            self.wfile.write(b'Not Found')
    
    def _handle_health_check(self):
        """Handle health check by probing the CSI Identity service."""
        try:
            # Call CSI Probe method to verify driver is healthy
            if self.identity_servicer:
                probe_request = csi_pb2.ProbeRequest()
                probe_context = type('MockContext', (), {})()
                self.identity_servicer.Probe(probe_request, probe_context)

                # If probe returns without raising, driver is healthy
                health_status = {
                    "status": "healthy",
                    "service": "vcenter-csi-driver",
                    "version": VERSION,
                    "csi_probe": "success"
                }
                self.send_response(200)
            else:
                health_status = {
                    "status": "starting",
                    "service": "vcenter-csi-driver",
                    "version": VERSION,
                    "csi_probe": "servicer_not_initialized"
                }
                self.send_response(503)
        except Exception as exc:
            logger.debug("health.probe failed error=%s", exc)
            health_status = {
                "status": "unhealthy",
                "service": "vcenter-csi-driver",
                "version": VERSION,
                "csi_probe": "error",
                "error": str(exc)
            }
            self.send_response(503)
        
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(health_status).encode())
    
    def log_message(self, format, *args):
        """Suppress default HTTP logging."""
        logger.debug("http.request path=%s", args[0] if args else "unknown")


def start_metrics_server(port=8000, identity_servicer=None):
    """Start the metrics HTTP server in a separate thread."""
    MetricsHandler.identity_servicer = identity_servicer
    # Threaded: a /health call can wait up to VCENTER_PROBE_TIMEOUT and must not block /metrics.
    server = ThreadingHTTPServer(('0.0.0.0', port), MetricsHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class StatusLogger:
    """Logs a status line when something happened, and otherwise at most once per idle_interval.

    Counters (volume RPCs, vCenter drops) are taken on every check, but only reset when a line
    is logged, so a logged line covers everything since the previous logged line (`period`).
    """

    def __init__(self, interval, idle_interval):
        self.interval = interval
        self.idle_interval = max(idle_interval, interval)
        self.last_logged = time.time()
        self.last_state = None
        self.pending = {"ok": 0, "failed": 0, "drops": 0}

    def check(self):
        now = time.time()
        status = tools.diskmanager.vcenter_status()
        rpcs = tools.metrics.take_rpc_summary()
        self.pending["ok"] += rpcs["ok"]
        self.pending["failed"] += rpcs["failed"]
        self.pending["drops"] += tools.diskmanager.take_vcenter_drops()

        state = (status["state"], status["error"])
        changed = state != self.last_state or any(self.pending.values())
        if not changed and now - self.last_logged < self.idle_interval - 1:
            return

        line = (
            f"status vcenter={status['state']} for={tools.diskmanager.format_duration(now - status['since'])} "
            f"vcenter_drops={self.pending['drops']} "
            f"volume_rpcs_ok={self.pending['ok']} volume_rpcs_failed={self.pending['failed']} "
            f"published_since_start={tools.metrics.published_volume_count()} "
            f"period={tools.diskmanager.format_duration(now - self.last_logged)}"
        )
        if status["error"]:
            line += f" error={status['error']}"
        logger.info(line)
        self.last_logged, self.last_state = now, state
        self.pending = {"ok": 0, "failed": 0, "drops": 0}


def start_status_logger(interval, idle_interval):
    """Check every `interval` seconds; log a status line on activity, else every `idle_interval` (0 disables)."""
    if interval <= 0:
        return
    status_logger = StatusLogger(interval, idle_interval)

    def loop():
        while True:
            time.sleep(interval)
            try:
                status_logger.check()
            except Exception as exc:
                logger.warning("status.log_failed error=%s", exc)

    threading.Thread(target=loop, daemon=True, name="status-logger").start()


def start_unused_volume_cleanup(attempts=10, retry_delay=30):
    """Once after start: detach volumes left attached to this VM, e.g. after the VM was down.

    Runs in the background under the same lock as the volume RPCs, and retries while
    vCenter is not reachable yet.
    """
    @tools.concurrency.serialized
    def cleanup():
        return tools.diskmanager.detach_unused_volumes_of_this_vm()

    def run():
        for attempt in range(1, attempts + 1):
            try:
                detached, in_use, skipped = cleanup()
            except Exception as exc:
                logger.warning("volume.cleanup failed attempt=%d/%d error=%s%s", attempt, attempts, tools.errors.describe(exc),
                               f" retry_in={retry_delay}s" if attempt < attempts else " (giving up)")
                if attempt < attempts:
                    time.sleep(retry_delay)
                continue
            logger.info("volume.cleanup done detached=%d in_use=%d skipped=%d", detached, in_use, skipped)
            return

    threading.Thread(target=run, daemon=True, name="volume-cleanup").start()


def _provisioning_for_log():
    """Default provisioning type for the startup line; an invalid PROVISIONING_TYPE is shown as such."""
    try:
        return tools.disks.provisioning_type()
    except ValueError:
        return f"invalid({os.getenv('PROVISIONING_TYPE')})"


def _disk_mode_for_log():
    """Default disk mode for the startup line; an invalid VOLUME_DISK_MODE is shown as such."""
    try:
        return tools.disks.disk_mode()
    except ValueError:
        return f"invalid({os.getenv('VOLUME_DISK_MODE')})"


def _enabled(name, default="1"):
    """True unless the variable is set to 0/false/no/off or empty."""
    return os.getenv(name, default).strip().lower() not in ("", "0", "false", "no", "off")


def main():
    started_at = time.time()
    stop_reason = {"why": "the gRPC server stopped by itself"}

    endpoint = os.environ.get('CSI_ENDPOINT','unix:csi.sock' )
    metrics_port = int(os.getenv("METRICS_PORT", "8000"))
    services = ["identity"]

    # Node/Controller RPCs are serialized with tools.concurrency.serialized; the extra
    # workers only let Identity RPCs (Probe) answer while a disk operation is running.
    monolith = grpc.server(futures.ThreadPoolExecutor(max_workers=4))

    # As PID 1 in a container, Python ignores SIGTERM unless a handler is installed, so
    # Docker/Nomad would wait for their timeout and then SIGKILL. Stop cleanly instead:
    # refuse new RPCs and give running ones SHUTDOWN_GRACE_PERIOD seconds to finish.
    # SIGKILL (Nomad after kill_timeout, the OOM killer) cannot be caught or logged.
    grace = float(os.getenv("SHUTDOWN_GRACE_PERIOD", "4"))

    def _shutdown(signum, frame):
        name = signal.Signals(signum).name
        stop_reason["why"] = f"received {name}"
        logger.info("server.stopping reason=\"received %s\" grace=%.0fs (running RPCs may finish, new ones are refused)",
                    name, grace)
        monolith.stop(grace)

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
            signal.signal(sig, _shutdown)

    # Create and add identity service first (needed for health checks)
    identity_servicer = tools.vspherediskidentityservicer.VSphereDiskIdentityServicer()
    csi_pb2_grpc.add_IdentityServicer_to_server(identity_servicer, monolith)

    # Start metrics server with identity servicer for health checks
    start_metrics_server(port=metrics_port, identity_servicer=identity_servicer)

    # Add node service - needed to publishing and unpublishing volumes ( 2 minimum requirements for this setup )
    if _enabled("CSI_NODE"):
        csi_pb2_grpc.add_NodeServicer_to_server( tools.vspheredisknodeservicer.VSphereDiskNodeServicer(), monolith )
        services.append("node")

    # All Controller, this implements volume creation/deletion and other cluster level tasks
    if _enabled("CSI_CONTROLLER"):
        csi_pb2_grpc.add_ControllerServicer_to_server( tools.vspherediskcontrollerservicer.VSphereDiskControllerServicer(), monolith )
        services.append("controller")

    monolith.add_insecure_port( endpoint )
    monolith.start()
    logger.info("server.started version=%s endpoint=%s services=%s metrics_port=%s "
                "cluster=%s datacenter=%s datastore=%s provisioning=%s disk_mode=%s",
                VERSION, endpoint, ",".join(services), metrics_port,
                os.getenv("VMWARE_CLUSTER", "-"), os.getenv("VMWARE_DATACENTER", "-"),
                os.getenv("VMWARE_DATASTORE", "-"), _provisioning_for_log(), _disk_mode_for_log())
    if os.getenv("VMWARE_FOLDER"):
        logger.warning("config.ignored VMWARE_FOLDER=%s (vSphere always creates volumes in fcd/ and ListVolumes "
                       "returns every volume on the datastore; remove it from the job)", os.getenv("VMWARE_FOLDER"))
    if "node" in services and _enabled("DETACH_UNUSED_VOLUMES_ON_START"):
        start_unused_volume_cleanup()
    start_status_logger(float(os.getenv("STATUS_LOG_INTERVAL", "900")),
                        float(os.getenv("STATUS_LOG_IDLE_INTERVAL", "3600")))

    monolith.wait_for_termination()
    logger.info("server.stopped reason=\"%s\" uptime=%s exit_code=0", stop_reason["why"],
                tools.diskmanager.format_duration(time.time() - started_at))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # E.g. the socket or metrics port cannot be bound: say so in one line, then the traceback.
        logger.critical("server.failed reason=\"%s: %s\" exit_code=1", type(exc).__name__, exc, exc_info=True)
        sys.exit(1)
