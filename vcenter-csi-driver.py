from concurrent import futures

import tools.vspheredisknodeservicer
import tools.vspherediskcontrollerservicer
import tools.vspherediskidentityservicer
import tools.diskmanager
import tools.metrics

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
logger = logging.getLogger(__name__)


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
    logger.info("metrics.server.started port=%s", port)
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


def main():
    started_at = time.time()
    stop_reason = {"why": "the gRPC server stopped by itself"}

    endpoint = os.environ.get('CSI_ENDPOINT','unix:csi.sock' )
    node_enabled = os.getenv("CSI_NODE", "1")
    controller_enabled = os.getenv("CSI_CONTROLLER", "1")
    metrics_port = int(os.getenv("METRICS_PORT", "8000"))

    logger.info(
        "server.config vmware_cluster=%s default_datastore=%s datacenter=%s disk_provisioning_type=%s",
        os.getenv("VMWARE_CLUSTER", "<unset>"),
        os.getenv("VMWARE_DATASTORE", "<unset>"),
        os.getenv("VMWARE_DATACENTER", "<unset>"),
        os.getenv("PROVISIONING_TYPE", "eagerZeroedThick"),
    )
    logger.info("server.start endpoint=%s node_enabled=%s controller_enabled=%s version=%s metrics_port=%s", endpoint, node_enabled, controller_enabled, VERSION, metrics_port)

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
    if os.getenv( "CSI_NODE", "1" ):
        csi_pb2_grpc.add_NodeServicer_to_server( tools.vspheredisknodeservicer.VSphereDiskNodeServicer(), monolith )

    # All Controller, this implements volume creation/deletion and other cluster level tasks
    if os.getenv( "CSI_CONTROLLER", "1" ):
        csi_pb2_grpc.add_ControllerServicer_to_server( tools.vspherediskcontrollerservicer.VSphereDiskControllerServicer(), monolith )

    monolith.add_insecure_port( endpoint )
    monolith.start()
    logger.info("server.started endpoint=%s", endpoint)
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
