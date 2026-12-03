# Prometheus Metrics for vCenter CSI Driver

This vCenter CSI Driver now exposes Prometheus metrics via an HTTP endpoint for monitoring and observability.

## Endpoints

### `/metrics`
Exposes Prometheus-formatted metrics for consumption by Prometheus or compatible monitoring systems.

**Format**: Prometheus text-based exposition format (v0.0.4)
**Content-Type**: `text/plain; version=0.0.4`

### `/health`
Simple health check endpoint that returns a JSON response.

**Response**: `{"status": "healthy"}`
**Content-Type**: `application/json`

## Configuration

The metrics server is configurable via environment variables:

- `METRICS_PORT` (default: `8000`) - HTTP port on which the metrics server listens
  - Example: `METRICS_PORT=9000`

The metrics server runs in a separate thread from the main gRPC server and does not interfere with CSI operations.

## Available Metrics

### RPC Call Metrics

#### `csi_driver_rpc_calls_total` (Counter)
Total number of RPC calls by service, method, and status.

**Labels**:
- `service`: The service name (e.g., `Controller`, `Node`, `Identity`)
- `method`: The RPC method name (e.g., `CreateVolume`, `NodePublishVolume`)
- `status`: Operation status (`success` or `error`)

**Example**:
```
csi_driver_rpc_calls_total{service="Controller",method="CreateVolume",status="success"} 42
csi_driver_rpc_calls_total{service="Node",method="NodePublishVolume",status="error"} 3
```

#### `csi_driver_rpc_call_duration_seconds` (Histogram)
RPC call duration in seconds with multiple buckets for latency analysis.

**Labels**:
- `service`: The service name
- `method`: The RPC method name

**Buckets**: `0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 7.5, 10.0`

**Example**:
```
csi_driver_rpc_call_duration_seconds_bucket{service="Controller",method="CreateVolume",le="0.1"} 40
csi_driver_rpc_call_duration_seconds_bucket{service="Controller",method="CreateVolume",le="0.5"} 42
```

#### `csi_driver_rpc_errors_total` (Counter)
Total number of RPC errors by service, method, and error code.

**Labels**:
- `service`: The service name
- `method`: The RPC method name
- `error_code`: The error code or exception type (gRPC status code)

**Example**:
```
csi_driver_rpc_errors_total{service="Controller",method="CreateVolume",error_code="INVALID_ARGUMENT"} 2
```

### Volume Metrics

#### `csi_driver_volume_operations_total` (Counter)
Total number of volume operations by operation type and status.

**Labels**:
- `operation`: The volume operation (e.g., `create`, `delete`, `list`)
- `status`: Operation status (`success` or `error`)

**Example**:
```
csi_driver_volume_operations_total{operation="create",status="success"} 50
csi_driver_volume_operations_total{operation="delete",status="error"} 1
```

#### `csi_driver_active_volumes` (Gauge)
Number of volumes this driver run published on this node and that are still published (counted per target path; volumes published before a restart are not included).

**Example**:
```
csi_driver_active_volumes 25
```

### Disk Metrics

#### `csi_driver_disk_operations_total` (Counter)
Total number of disk operations by operation type and status.

**Labels**:
- `operation`: The disk operation (e.g., `mount`, `umount`, `expand`)
- `status`: Operation status (`success` or `error`)

**Example**:
```
csi_driver_disk_operations_total{operation="mount",status="success"} 120
csi_driver_disk_operations_total{operation="expand",status="error"} 2
```

#### `csi_driver_disk_operation_duration_seconds` (Histogram)
Disk operation duration in seconds for performance monitoring.

**Labels**:
- `operation`: The disk operation

**Buckets**: `0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 25.0, 50.0`

**Example**:
```
csi_driver_disk_operation_duration_seconds_bucket{operation="mount",le="1.0"} 110
csi_driver_disk_operation_duration_seconds_bucket{operation="mount",le="5.0"} 120
```

### Operational Timestamps

#### `csi_driver_last_successful_operation_timestamp` (Gauge)
Unix timestamp of the last successful operation for each operation type.

**Labels**:
- `operation`: The operation identifier (format: `service.method` or `disk.operation`)

**Example**:
```
csi_driver_last_successful_operation_timestamp{operation="Controller.CreateVolume"} 1704067200
```

#### `csi_driver_last_error_timestamp` (Gauge)
Unix timestamp of the last error for each operation type and error code.

**Labels**:
- `operation`: The operation identifier
- `error_code`: The error code or exception type

**Example**:
```
csi_driver_last_error_timestamp{operation="Node.NodePublishVolume",error_code="NOT_FOUND"} 1704067100
```

## Monitoring Recommendations

### Prometheus Configuration

Add the following to your `prometheus.yml`:

```yaml
scrape_configs:
  - job_name: 'vcenter-csi-driver'
    static_configs:
      - targets: ['localhost:8000']
    metrics_path: '/metrics'
    scrape_interval: 30s
    scrape_timeout: 10s
```

### Useful Prometheus Queries

**RPC Success Rate**:
```promql
sum(rate(csi_driver_rpc_calls_total{status="success"}[5m])) / 
sum(rate(csi_driver_rpc_calls_total[5m]))
```

**RPC Error Rate by Method**:
```promql
sum(rate(csi_driver_rpc_errors_total[5m])) by (method)
```

**95th Percentile RPC Latency**:
```promql
histogram_quantile(0.95, sum(rate(csi_driver_rpc_call_duration_seconds_bucket[5m])) by (le, method))
```

**Disk Operation Duration**:
```promql
histogram_quantile(0.95, sum(rate(csi_driver_disk_operation_duration_seconds_bucket[5m])) by (le, operation))
```

**Active Volume Count**:
```promql
csi_driver_active_volumes
```

**Operations Since Last Error**:
```promql
time() - csi_driver_last_error_timestamp
```

## Docker Configuration

When deploying in Docker, ensure the metrics port is exposed:

```dockerfile
EXPOSE 8000
```

Or with docker run:

```bash
docker run -p 8000:8000 -e METRICS_PORT=8000 vcenter-csi-driver
```

## Security Considerations

The metrics endpoint is currently exposed on all interfaces (`0.0.0.0`). For production deployments, consider:

1. Running the CSI driver in a network namespace only accessible to Prometheus
2. Adding network policies/firewall rules to restrict access to the metrics port
3. Implementing authentication if the CSI driver is accessible from untrusted networks

## Implementation Details

Metrics are collected through Python decorators (`@track_rpc_call`, `@track_disk_operation`) applied to RPC methods in:

- `tools/vspherediskcontrollerservicer.py` - Controller service metrics
- `tools/vspheredisknodeservicer.py` - Node service metrics
- `tools/vspherediskidentityservicer.py` - Identity service metrics

The metrics module (`tools/metrics.py`) uses the `prometheus_client` library for instrumentation.

## Dependencies

The metrics implementation requires the `prometheus_client` package:

```bash
pip install prometheus-client
```

Add to your `requirements.txt`:
```
prometheus-client>=0.16.0
```
