# FastSim Server demos

English | [简体中文](README.zh-CN.md) | [All demos](../README.md)

This learning path treats FastSim Server as a remote simulator: one process owns one
Run slot and at most one immutable Run at a time, while one or more clients use the
versioned `fastsim-http/1` API. The examples start with discovery, then add lifecycle,
state, control, planning data, scene-camera images, particle fluid, and terminal
cleanup. The optional Web Client also demonstrates launching a Run into an empty slot.

Every `main.py` uses only Python's standard library. It connects to a server that you
started yourself; it never launches, kills, or silently reconfigures that process.

## Verification level

**Executable HTTP clients with configuration and packaging gates.** Every program is
syntax checked, exposes `--help`, and every `run.yaml` compiles. The native cases still
require the simulator, GPU, and display stated below; compilation is not evidence that
a native camera, fluid, or control run passed on another machine.

## Install

Use the Python environment that already contains FastSim and its selected backend.
The reliable installation source for version `0.4.0` is currently the companion
GitHub repository:

```bash
git clone https://github.com/FastSim-Benchmark/FastSim-Plugins.git
cd FastSim-Plugins
python -m pip install ./packages/fastsim-plugin-server
fastsim-server --help
```

From an existing checkout, run only the install command from its repository root.
Version `0.4.0` does not by itself mean that the package is available from PyPI or
another package index. If your organization has actually published it to an index,
the equivalent indexed install is:

```bash
python -m pip install "fastsim-plugin-server==0.4.0"
```

The native Isaac examples use FastSim `0.1.0a18`, UniRoboSim Core `0.10.0`, the
UniRoboSim Isaac Lab Adapter `0.10.6`, and Isaac Lab 3.0 / Isaac Sim 6.0 in their
compatible Python 3.12 environment.

## The two-terminal workflow

Open the README for one numbered case. In terminal A, start exactly that case's Run:

```bash
cd demo/server/01_discovery_and_capabilities
fastsim-server run.yaml
```

In terminal B, run its client:

```bash
cd demo/server/01_discovery_and_capabilities
python main.py
```

The default address is `http://127.0.0.1:8000`. Use `python main.py --help` to see
`--base-url`, `--timeout`, and the optional `--token-file`. Cases remain independent;
stop terminal A before starting another case on the same port.

## Server launch options

`fastsim-server` deliberately runs one worker. Its current public launch flags are:

| Option | Purpose |
| --- | --- |
| `--launch-root ALIAS=/ABS/PATH` | Authorize one named root for remote server-path launch; repeat as needed |
| `--lock run.lock.yaml` | Use an immutable compiled Run lock |
| `--host HOST` / `--port PORT` | Select the listener; default `127.0.0.1:8000` |
| `--token-file PATH` | Read bearer authentication from a private file |
| `--tls-cert-file PATH` / `--tls-key-file PATH` | Enable TLS; both are required together |
| `--timeout SECONDS` | Set the FastSim application deadline and inherited HTTP deadlines |
| `--authority MODE` | Select `exclusive`, `operator`, `background`, or `read_only` |
| `--planning-reads` | Publish scene, frame, and planning-geometry services |
| `--application-open-timeout SECONDS` | Bound the first FastSim application open |
| `--control-timeout SECONDS` | Override the HTTP control-operation deadline |
| `--query-timeout SECONDS` | Override the deadline for public reads |
| `--body-read-timeout SECONDS` | Bound receipt of one request body |
| `--max-in-flight-requests N` | Bound concurrent HTTP requests |
| `--max-buffered-body-bytes N` | Bound request bytes buffered across all clients |
| `--max-binary-requests N` | Bound concurrent camera, fluid, and geometry byte responses |

Use `fastsim-server --help` as the executable source of truth. There are no public
`--workers`, `--reload`, or inline `--token` flags.

## Learning path

| Case | Remote capability | Server launch |
| --- | --- | --- |
| [01 — Discovery and capabilities](01_discovery_and_capabilities/README.md) | Health, API limits, OpenAPI, truthful feature discovery | Normal |
| [02 — Lifecycle](02_lifecycle/README.md) | Prepare, start, pause, step, resume, reset, stop | Normal |
| [03 — Run, Scenario, and plugins](03_run_scenario_and_plugins/README.md) | Immutable Run context and plugin status/events | Normal |
| [04 — State and control targets](04_state_and_control_targets/README.md) | Coherent state, target descriptors, control state | Normal |
| [05 — Joint paths and Tracks](05_joint_paths_and_tracks/README.md) | Simple and generic physical control | Normal |
| [06 — Operations and cancellation](06_operations_and_cancellation/README.md) | List, inspect, filter, and cancel accepted work | Normal |
| [07 — Scene, frames, and geometry](07_scene_frames_and_geometry/README.md) | Filtered planning data and scoped resource bytes | `--planning-reads` |
| [08 — Camera RGB and PNG](08_camera_rgb_and_png/README.md) | Raw and browser-ready 1280×720 scene-camera output | Normal, visible |
| [09 — Particle fluid](09_particle_fluid/README.md) | Binary positions and velocities | Normal, visible |
| [10 — Terminal close and remote security](10_terminal_close_and_remote_security/README.md) | Drain control, close the Run, authenticated remote access | Normal or secured remote |

## Optional browser control plane

[`web_client/`](web_client/README.md) is an unnumbered, opt-in engineering demo for
operators who want one browser page for a real FastSim Server. It is a standalone
static application hosted independently from the simulation process and connects
directly to a separately started Server origin. The Server can start with a Run chosen
on the command line, or it can start empty and let the browser upload one standalone
configuration or choose a configuration below an operator-authorized launch root.

The page uses the same public API covered by the numbered clients. It exposes Run
lifecycle, operation cancellation, plugin and scene state, observed FPS/real-time
factor, generic Tracks discovered from `/api/v1/control/targets`, and a real
1280×720 `sensors.overview` scene-camera PNG. It never captures the desktop or a
simulator window. Polling is bounded, pauses while the tab is hidden, and stops for
terminal Run states. This optional UI costs HTTP, JSON, and image work only while it
is connected; it is not on FastSim's default data-production path. Browser
**Disconnect** only ends client traffic and clears its in-memory token—it never
stops or closes the Run.

## How requests work

Lifecycle and control writes return `202 Accepted`; they do not wait for the simulator
to finish. The response contains an operation ID. The shared client polls
`GET /api/v1/operations/{operation_id}` until the state becomes `succeeded`, `failed`,
or `cancelled`. Control writes require an `Idempotency-Key`, so retrying the same
request cannot accidentally execute it twice.

When the Server owns a replaceable Run slot, every lifecycle or control write also
sends `X-FastSim-Slot-Generation` from the latest `GET /api/v1/launch` response. A
stale client receives `409 stale_slot_generation` instead of controlling a Run that
another client launched later. Fixed, non-replaceable SDK Servers keep the older
header-optional behavior.

Accepted work belongs to the Run, not to a network connection. Closing a client does
not cancel it. Cancellation is an explicit
`DELETE /api/v1/operations/{operation_id}` request.

## API groups covered here

| Group | Routes |
| --- | --- |
| Discovery | `/health/live`, `/health/ready`, `/api/v1`, `/api/v1/capabilities`, `/api/v1/launch`, OpenAPI |
| Run | `/api/v1/run`, `/api/v1/run/launch`, `/run/snapshot`, every lifecycle write including `/run/close` |
| Scenario/plugins | Scenario summary and four sections; plugin-host, exact-instance status, and paged events |
| State/control | State, targets, control state, joint paths, generic Tracks |
| Operations | List, get, filter, and delete |
| Planning reads | Paginated scene/frame/geometry catalogs, state/transforms, and standard Range resource reads |
| Binary state | Camera RGB24, camera PNG, and particle-fluid float64 data with Run/entity identity headers |

Plugin inspection has three levels. `GET /api/v1/plugins/status` returns the host and
all configured instances; `GET /api/v1/plugins/{instance}/status` returns one exact
instance plus bounded host context; `GET /api/v1/plugins/events` returns a cursor-
paginated event page. Plugins have no separate remote start/stop API: their lifecycle
follows the owning Run.

Scene, frame, and geometry catalog routes use bounded `offset` and `limit` pages.
Geometry resources support one standard `Range: bytes=...` header and return
`Accept-Ranges` and `Content-Range`. Camera and fluid responses identify their
immutable Run and requested entity through `X-FastSim-Run-Id` and
`X-FastSim-Entity-Id`, alongside generation, tick, and simulation time.

## One active Run per process

The Server may choose `run.yaml` at process startup or start with an empty Run slot.
In empty-slot mode, it accepts either one bounded YAML/JSON/TOML configuration upload
or a relative server path below an operator-authorized launch root. A later Run can be
launched only after terminal close has released the current Run. Use separate Server
processes for concurrent Runs. Remote callers cannot execute arbitrary Python or
obtain backend-native handles.
This is deliberate: a simulator process has one owner and one reproducible active
Run. Fleet scheduling and concurrent multi-Run placement remain the responsibility
of a separate authenticated orchestration service.

## Remote listener security

Loopback is the safe default. Binding to another interface requires both TLS and a
private bearer-token file. Do not put the token in `run.yaml` or on the command line:

```bash
chmod 600 ./fastsim-server.token
chmod 600 ./server.key
fastsim-server run.yaml --host 192.0.2.10 \
  --token-file ./fastsim-server.token \
  --tls-cert-file ./server.crt \
  --tls-key-file ./server.key
```

Then point a client at HTTPS and let it read the token from the same protected file:

```bash
python main.py --base-url https://192.0.2.10:8000 \
  --token-file ./fastsim-server.token
```

Authentication protects health and documentation routes as well as simulation data.
The standard-library HTTPS client validates the certificate by default.

## Terminal close

`POST /api/v1/run/stop` cancels and drains active control and is terminal for further
Run work; the stopped application is not reusable. The HTTP process and operation
history remain available, and `POST /api/v1/run/close` is the only subsequent
lifecycle mutation accepted. Close performs plugin post-processing and application
cleanup and releases resources. The closed Run cannot be reopened; end the server
process if it was started with a fixed positional Run. An empty-slot Server with
dynamic launch enabled returns to `idle`, so the browser can launch another Run.

Start with [01 — Discovery and capabilities](01_discovery_and_capabilities/README.md).
