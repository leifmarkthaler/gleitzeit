# API Server Multi-Machine Support

## Overview

The Gleitzeit API server (`src/gleitzeit/api/main.py`) contains a discovery API (machine/instance identity and service registry in Redis). This document describes it.

> **Status (0.0.8):** For running Gleitzeit on several machines you do not need
> the discovery API - see [multi-machine-deployment.md](multi-machine-deployment.md)
> (shared Redis, the API token, a shared S3 archive). Every endpoint below needs
> the API token (`X-API-Key`, see [api/API_AUTHENTICATION.md](api/API_AUTHENTICATION.md)).
> `gleitzeit serve --instance-name` is deprecated and has no effect.

## Key Changes to API Server

### Instance Initialization

The API server initializes its instance identity at startup if `GLEITZEIT_INSTANCE_NAME` is set in its environment:

```python
# In lifespan function
instance_name = os.environ.get('GLEITZEIT_INSTANCE_NAME')
instance_role = os.environ.get('GLEITZEIT_INSTANCE_ROLE', 'standalone')
if instance_name:
    initialize_instance(instance_name, instance_role)
```

`gleitzeit serve` does not set `GLEITZEIT_INSTANCE_NAME` (it passes only
`GLEITZEIT_INSTANCE_ID` to the processes it starts), so without it
`GET /discovery/instance/current` answers "Instance not initialized".

### Environment Variables

| Variable | Read by | Description |
|----------|---------|-------------|
| `GLEITZEIT_INSTANCE_NAME` | API server | Instance name; enables instance initialization |
| `GLEITZEIT_INSTANCE_ROLE` | API server | Instance role (default `standalone`) |
| `GLEITZEIT_INSTANCE_ID` | processes started by `serve` | Instance identifier |
| `GLEITZEIT_DATACENTER`, `GLEITZEIT_RACK`, `GLEITZEIT_NETWORK_ZONE` | machine info | Location metadata (default `default`) |
| `GLEITZEIT_ENVIRONMENT` | instance metadata | e.g. `development` (default) |

### Discovery API Integration

The API server includes the discovery router; like all routers except `/health` it requires the API token:

```python
from .discovery import router as discovery_router
app.include_router(discovery_router, tags=["discovery"], dependencies=_auth)
```

## Discovery API Endpoints

### Get Current Instance
```http
GET /discovery/instance/current
```

Returns detailed information about the current API server instance:

```json
{
  "instance_id": "multi-ma-c4ca6a8f",
  "instance_name": "multi-machine-test",
  "role": "standalone",
  "deployment_id": "host-a-5556da9e:multi-ma-c4ca6a8f",
  "machine": {
    "machine_id": "host-a-5556da9e",
    "hostname": "host-a.local",
    "primary_ip": "192.0.2.10",
    "datacenter": "default",
    "rack": "default",
    "network_zone": "default"
  },
  "capabilities": {
    "cpu_count": 8,
    "memory_gb": 16.0,
    "platform": "macOS-14.5-arm64-arm-64bit"
  },
  "metadata": {
    "environment": "development",
    "region": "default",
    "zone": "default",
    "cluster": "default"
  }
}
```

### Discover Services
```http
GET /discovery/services/{service_type}
```

Find all instances of a service type across machines:

```json
{
  "services": [
    {
      "instance_id": "multi-ma-c4ca6a8f",
      "machine_id": "host-a-5556da9e",
      "machine_ip": "192.0.2.10",
      "port": 8000,
      "url": "http://192.0.2.10:8000",
      "can_communicate": true
    }
  ],
  "count": 1
}
```

Query parameters:
- `nearest_only`: Return only the nearest/preferred instance

### Discover Machines
```http
GET /discovery/machines
```

List all registered machines in the deployment:

```json
{
  "machines": [
    {
      "machine_id": "host-a-5556da9e",
      "hostname": "host-a.local",
      "primary_ip": "192.0.2.10",
      "datacenter": "default",
      "rack": "default",
      "network_zone": "default",
      "instances": ["multi-ma-c4ca6a8f"],
      "instance_count": 1
    }
  ],
  "count": 1
}
```

Query parameters:
- `datacenter`: Filter by datacenter
- `rack`: Filter by rack
- `zone`: Filter by network zone

### Get Topology
```http
GET /discovery/topology
```

Get hierarchical deployment topology:

```json
{
  "total_machines": 1,
  "total_instances": 3,
  "datacenters": {
    "us-west-1": {
      "racks": {
        "rack-42": {
          "machines": {
            "server1": {
              "hostname": "server1.example.com",
              "ip": "192.168.1.10",
              "instances": ["prod-1", "prod-2"],
              "instance_count": 2
            }
          }
        }
      }
    }
  }
}
```

### Service Health
```http
GET /discovery/health/{service_type}
```

Check health of all instances of a service type:

```json
{
  "service_type": "api",
  "total_instances": 3,
  "healthy_instances": 3,
  "instances": [
    {
      "instance_id": "multi-ma-c4ca6a8f",
      "machine_id": "server1",
      "url": "http://192.168.1.10:8000",
      "healthy": true,
      "reachable": true
    }
  ],
  "overall_health": "healthy"
}
```

## CORS and Security

The API server adds no CORS middleware: the browser only talks to the UI server,
which calls the API with the token server-side. (The `security.cors` section in
`gleitzeit.yaml` is not read.)

Access control is the API token alone - there are no users, roles, rate limiting,
audit or IP-allowlist middleware. Put a TLS-terminating proxy in front before
exposing the API to other machines. See [api/API_AUTHENTICATION.md](api/API_AUTHENTICATION.md).

## Lifecycle Management

### Startup Sequence

1. Load configuration from `gleitzeit.yaml`
2. Initialize instance from environment variables (if `GLEITZEIT_INSTANCE_NAME` is set)
3. Connect to Redis
4. Load the API token
5. Begin serving requests

### Shutdown Sequence

1. Stop accepting new requests
2. Complete in-flight requests
3. Close client connection pool
4. Disconnect from Redis
5. Clean shutdown

## Configuration

There is no `deployment:` or `discovery:` section in `gleitzeit.yaml`; location
metadata comes from the environment variables listed above.

## Integration with ProcessManager

The API server integrates with the ProcessManager for:

- Machine registration
- Service registration
- Port allocation
- Discovery operations

This happens automatically when started via the CLI `serve` command.

## Error Handling

The API server handles multi-machine specific errors:

- **Instance Not Initialized**: Returns 500 if instance identity not set
- **Service Not Found**: Returns 404 if no services match criteria
- **Machine Unreachable**: Marks services as unreachable in discovery
- **Network Tag Mismatch**: Filters out services that can't communicate

## Usage Examples

### Starting API Server with Multi-Machine Support

```bash
# With datacenter configuration
export GLEITZEIT_DATACENTER="us-west-1"
export GLEITZEIT_RACK="rack-42"
gleitzeit serve
```

### Using Discovery API from Client

```python
import requests

HEADERS = {"X-API-Key": "..."}   # `gleitzeit token` prints it

# Get current instance info (needs GLEITZEIT_INSTANCE_NAME, see above)
response = requests.get("http://localhost:8000/discovery/instance/current", headers=HEADERS)
instance = response.json()
print(f"Running on {instance['machine']['hostname']}")

# Find all API services
response = requests.get("http://localhost:8000/discovery/services/api", headers=HEADERS)
apis = response.json()
for api in apis['services']:
    print(f"API at {api['url']} on {api['machine_id']}")

# Get deployment topology
response = requests.get("http://localhost:8000/discovery/topology", headers=HEADERS)
topology = response.json()
print(f"Total machines: {topology['total_machines']}")
print(f"Total instances: {topology['total_instances']}")
```

## Best Practices

1. **Set Location Metadata**: Configure datacenter/rack/zone for optimal service selection
2. **Monitor Discovery**: Check discovery endpoints to verify deployment health

## Troubleshooting

### Instance Not Initialized

If discovery endpoints return "Instance not initialized":

1. Check that `GLEITZEIT_INSTANCE_NAME` is set in the API server's environment
2. Verify instance initialization in startup logs

### Services Not Discoverable

If services don't appear in discovery:

1. Check Redis connectivity
2. Verify machine registration in Redis
3. Check network tags match
4. Verify service registration completed

### Port Conflicts

If API server fails to start due to port conflicts:

1. Check Redis port allocations
2. Use `gleitzeit serve --restart` to stop running services first
3. Verify no manual processes on ports

## Migration Notes

### From Single-Machine to Multi-Machine

See [multi-machine-deployment.md](multi-machine-deployment.md): all machines
share one Redis and one archive (S3-compatible), and clients on other machines
need the API token (`GleitzeitClient(api_url, api_key=...)`).

### Backward Compatibility

The API server maintains full backward compatibility:
- Works without instance initialization (single-machine mode)
- Discovery endpoints gracefully handle missing instance
- All other endpoints work the same (with the API token)