# Development transport results

**Keep pooled TCP as the deployment default.** Unix shortened sequential backend round-trip latency on
this host. With a warm cache, Home p95 moved from 52.70 to 50.55 ms
(a difference of -2.15 ms, -4.1%). Closed-loop throughput moved from
125.80 to 132.50 requests/s (+6.70 requests/s, +5.3%).
Repeat with the target Linux host and its production resource limits before choosing Unix
for deployment. The TCP default also supports separating the services across hosts.

## Application

Medians of each mode's two runs, except the matched-writer cache-off pair. Home latency is
in milliseconds. CPU is reader-process milliseconds per completed request. Positive throughput
deltas favor Unix. The raw windows also include p50/p95/p99 for findings and changes.

| Scenario | Home TCP p50 / p95 / p99 | Home Unix p50 / p95 / p99 | Home p95 Δ (ms) | TCP → Unix req/s | req/s Δ | Reader CPU TCP → Unix ms/req |
|---|---:|---:|---:|---:|---:|---:|
| Warm, closed loop | 43.00 / 52.70 / 64.45 | 40.85 / 50.55 / 61.50 | -2.15 (-4.1%) | 125.80 → 132.50 | +6.70 (+5.3%) | 23.92 → 22.86 |
| Flushed after warm-up | 43.30 / 52.35 / 63.35 | 41.05 / 50.65 / 64.15 | -1.70 (-3.2%) | 126.75 → 132.40 | +5.65 (+4.5%) | 23.77 → 22.82 |
| Cache disabled | 45.90 / 54.90 / 61.90 | 44.40 / 51.70 / 57.50 | -3.20 (-5.8%) | 120.60 → 124.80 | +4.20 (+3.5%) | 25.27 → 24.61 |
| 10× tenant | 49.25 / 73.75 / 78.50 | 47.95 / 71.60 / 77.35 | -2.15 (-2.9%) | 110.05 → 113.05 | +3.00 (+2.7%) | 24.48 → 23.95 |
| 40 offered req/s | 46.90 / 74.40 / 78.50 | 44.95 / 72.25 / 74.15 | -2.15 (-2.9%) | 40.20 → 40.20 | +0.00 (+0.0%) | 24.30 → 23.25 |
| 120 offered req/s | 82.75 / 209.45 / 259.55 | 62.70 / 138.40 / 198.70 | -71.05 (-33.9%) | 118.90 → 119.30 | +0.40 (+0.3%) | 23.44 → 22.58 |

Warm Home p95 ranged 52.4–53.0 ms over TCP and 50.1–51.0 ms over Unix. Warm reader CPU changed by -1.06 (-4.4%) ms/request.
The invoice writer committed 4.80–4.90 writes/s in the compared windows. The second
Unix cache-off window achieved 2.50 writes/s. The cache-off row uses the first pair,
whose writer achieved 4.90 writes/s in both modes. The raw file retains both pairs.
Warm TCP had 15,106 requests, 8,355 hits, 581 misses, 84 lock waits and 0 fallbacks.
Warm Unix had 15,908 requests, 8,811 hits, 580 misses, 80 lock waits and 0 fallbacks.
Across the application windows there were 0 non-200 responses. All 40 req/s arrivals completed.
At 120 offered req/s the two runs left 7 and 9 arrivals unserved
over TCP, and 3 and 3 over Unix. The high-load tail is sensitive
to queue buildup. The short high-load windows give a capacity signal to retest on the target host.

## Components

The table shows the second original pair. The first TCP component block overlapped with the end
of validation, so its measurements are retained in the raw output and excluded from this table.
Latency is in milliseconds. Connect cases establish fresh authenticated connections.

| Operation | Clients | TCP p50 / p95 / p99 | Unix p50 / p95 / p99 | p95 Δ (ms) |
|---|---:|---:|---:|---:|
| Valkey GET 256 B | 1 | 0.071 / 0.141 / 0.200 | 0.064 / 0.124 / 0.180 | -0.017 (-11.8%) |
| Valkey GET 256 B | 4 | 0.660 / 1.227 / 1.648 | 0.663 / 1.211 / 1.562 | -0.016 (-1.3%) |
| Valkey GET 8 KiB | 1 | 0.075 / 0.148 / 0.202 | 0.066 / 0.129 / 0.184 | -0.018 (-12.3%) |
| Valkey GET 8 KiB | 4 | 0.678 / 1.202 / 1.543 | 0.664 / 1.206 / 1.521 | +0.004 (+0.3%) |
| Pooled PostgreSQL SELECT 1 | 1 | 0.305 / 0.539 / 0.699 | 0.267 / 0.469 / 0.611 | -0.069 (-12.8%) |
| Pooled PostgreSQL SELECT 1 | 4 | 1.307 / 2.020 / 2.365 | 1.285 / 2.030 / 2.468 | +0.010 (+0.5%) |
| Generation token | 1 | 0.919 / 1.309 / 1.594 | 0.834 / 1.187 / 1.390 | -0.123 (-9.4%) |
| Generation token | 4 | 3.196 / 4.585 / 5.269 | 3.159 / 4.639 / 5.372 | +0.053 (+1.2%) |
| Token and Valkey hit | 1 | 1.258 / 1.804 / 2.132 | 1.163 / 1.659 / 1.981 | -0.146 (-8.1%) |
| Token and Valkey hit | 4 | 4.827 / 6.398 / 7.285 | 4.771 / 6.643 / 7.633 | +0.244 (+3.8%) |
| PostgreSQL connect | 1 | 3.712 / 4.295 / 4.714 | 3.260 / 3.723 / 4.002 | -0.572 (-13.3%) |
| Valkey connect | 1 | 1.076 / 1.505 / 1.812 | 0.655 / 0.881 / 1.056 | -0.624 (-41.5%) |

The warm token read uses a savepoint, one generation query and a savepoint release.
The token-plus-hit path adds a single Valkey GET and deserialization. Redis command counters
include the service health checks. PostgreSQL cursor counts exclude driver housekeeping.

## Environment and limits

Development WSL2 on a Core i7-12700K with 20 logical CPUs, Docker 29.8.2 and Compose 5.6.0.
Runtime probes verified PostgreSQL 16.15 and Valkey 9.1.3, using the same database and role.
TCP used no PostgreSQL TLS. The original pair order was TCP → Unix → Unix → TCP.
The four 3× tenants, one 10× tenant, four readers, writer and cache settings stayed fixed.
Warm windows lasted 60 seconds. Other application windows were 10 seconds and component
windows were 2 seconds, with warm-up for each window. There were no app or database CPU
limits. The cache container had a 128 MiB memory limit with 64 MiB configured in Valkey.

Flask test-client calls share the app processes and exclude Gunicorn, HTTP/TLS and browser
overhead. The WSL development host, synthetic tenants and short secondary windows limit
capacity conclusions. Pool checkout peaks are observed. The harness does not measure pool
wait latency or isolate the in-process Flask test client. Use the full-duration default
workflow on the target host and capture HTTP-level performance separately.

## Correctness and operations

The focused suites passed over both transports (95 each). The operational probe rejected missing
and wrong credentials on both listeners and confirmed that an unrelated UID could not connect
through the socket directories. PostgreSQL and Valkey became unavailable during a stop and
reconnected using the original client pools after startup. Unix sockets were recreated and
the final TCP probe passed. The Gunicorn service was healthy following each recreation
in the TCP → Unix → TCP sequence. [Operational results](operational-checks.json).

## Raw measurements

See [host metadata](host.json), [per-window JSONL](runs.jsonl) and [computed comparisons](comparison.json).
The first measurement used the transport worktree on top of the cache commit shown in the metadata.

The separate short cgroup pair verified service accounting. These 12-second warm windows
use the same data shape and report average CPU cores and end-of-window cgroup memory.

| Container | TCP CPU cores | Unix CPU cores | TCP memory MiB | Unix memory MiB |
|---|---:|---:|---:|---:|
| app | 3.004 | 3.045 | 863.9 | 825.7 |
| db | 0.992 | 0.952 | 499.8 | 497.9 |
| be-cache | 0.019 | 0.017 | 11.2 | 11.3 |
| rate-limit | 0.012 | 0.012 | 10.7 | 10.7 |
| stack | 4.028 | 4.027 | 1385.6 | 1345.6 |

Warm stack CPU per request moved from 31.81 to 30.10 ms (-5.4%), with nearly identical CPU per unit time.

The original run could read only the app's cgroup on this Docker host. The supplemented
run read the other cgroups through idle in-container samplers.
See [resource-run metadata](resource-host.json) and [resource-run JSONL](resource-runs.jsonl).
