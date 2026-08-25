# Browser control plane

English | [简体中文](README.zh-CN.md) | [Server demos](../README.md)

This unnumbered application is a real, optional browser client for one FastSim
Server. It does not contain a fake simulator or sample telemetry. A trusted local
operator selects one existing Run config and optional lock on the command line; the
page can then launch exactly that `fastsim-server`, control its immutable Run, and
inspect live public HTTP data.

## Verification level

**The browser gates and a real visible Isaac vertical pass.** Automated tests cover
launcher argv, local path validation, one-child reaping, proxy allowlists, body
bounds, same-origin mutation, static assets, state parsing, control-state axis values,
Track construction, FPS/RTF math, and PNG dimensions. The native run additionally
proved lifecycle control, four live entities, one discovered target, a stable paused
tick, a generic Track with `0.0142 rad` maximum final error, terminal cleanup, and a
real 1280×720 `sensors.overview` PNG. Other backends remain capability-dependent.

## Install the server package

Use the same environment as FastSim and the selected backend. The reliable source
for `fastsim-plugin-server` `0.2.0` is currently the companion GitHub repository:

```bash
git clone https://github.com/FastSim-Benchmark/FastSim-Plugins.git
cd FastSim-Plugins
python -m pip install ./packages/fastsim-plugin-server
fastsim-server --help
```

The version number does not mean that this package is already on PyPI. Use a package
index command only after the package has actually been published to that index.

## Select a config and start the web launcher

From the FastSim repository root, select the camera demo Run:

```bash
python demo/server/web_client/main.py \
  --config demo/server/08_camera_rgb_and_png/run.yaml
```

Open <http://127.0.0.1:8080>. Before any child process exists, the page displays the
selected config name. Press **Launch FastSim Server** to execute that fixed local
selection. The browser never sends a config path and cannot upload, replace, or
choose a file.

To use a lock or another local Run:

```bash
python demo/server/web_client/main.py \
  --config /absolute/path/to/run.yaml \
  --lock /absolute/path/to/run.lock.yaml \
  --server-port 8000 \
  --port 8080
```

Both paths must already exist, be regular non-symlink YAML, JSON, or TOML files. The
launcher resolves the installed `fastsim-server` command and builds a fixed exec
argument vector. It does not use a shell or accept arbitrary command fragments.
The launcher explicitly forwards `--application-open-timeout 120` by default, so a
backend that never produces its first application frame fails with a bounded Server
operation instead of waiting forever. Set a different positive value, up to 3600
seconds, with the Web launcher's option of the same name.

## What the page controls

The process controls launch and reap the one child owned by this web application.
The Run controls call the real asynchronous API:

- prepare, start, pause, resume, step, reset, stop, and terminal close;
- polling accepted operations to a terminal result;
- listing retained operations and requesting cancellation;
- submitting generic `ControlTrack` data with an idempotency key.

The control editor never invents an actuator or claims free rigid-body pose control.
Every selectable robot, articulation, or object comes from
`GET /api/v1/control/targets`. An object appears only if the current Run advertises a
physical target for it. Axes, units, controller, command space, frame, semantics, and
interpolation all come from that descriptor.

Start axis values come first from `GET /api/v1/control/state`, using the target's
ordered physical state. They are never silently replaced with zero. If the current
values cannot be matched, submission stays disabled until the operator enters and
reviews verified values. Scene `joint_ids` are shown for diagnostics but are not
matched to authored command-axis names because those identities are different.

## What the page observes

While the Run is active and the tab is visible, the data plane polls real endpoints:

- Run, coherent state, control state, capabilities, and control targets;
- plugin-host status plus exact `GET /api/v1/plugins/{instance}/status` for each
  bounded instance set;
- operation history;
- paginated scene catalog and live scene state;
- scene-camera PNG from `sensors.overview` by default.

Object root poses and robot/articulation joint state are rendered automatically from
the public scene snapshots. Successive coherent state envelopes provide two observed
performance values:

- tick FPS = change in simulation tick / change in browser wall time;
- real-time factor = change in simulation time / change in browser wall time.

These are end-to-end observations at the configured polling rate, not backend-native
profiling counters.

The camera panel accepts only a sensor entity ID. It verifies PNG IHDR is exactly
1280×720 and checks Run/entity identity headers before displaying the frame. Pixels
come from the simulated `sensors.overview` scene camera—never the desktop, native UI,
viewport, or a window screenshot.

Unsupported API features, unavailable frames, disconnection, and typed HTTP errors
remain visible rather than being replaced with mock values. State and camera rates
have bounded controls. Simulation polling stops when the process is stopped; camera
and active-state polling stop after a terminal Run state; all periodic polling pauses
while the browser tab is hidden. Process, simulation, and camera each use a
self-scheduling single-flight lane: a slow response never creates overlapping
requests, and a response from an invalidated polling generation cannot overwrite
newer UI state.

The proxy wait budget is derived only from the trusted launcher selection and fixed
route class. Lifecycle submissions use
`max(application-open timeout, body-read timeout) + 5 seconds`; control submissions
use `max(application-open timeout, control timeout, body-read timeout) + 5 seconds`;
ordinary reads and operation cancellation use
`max(query timeout, body-read timeout) + 5 seconds`. This lets a legitimate first
application open consume its configured 120 seconds without the browser reporting a
premature 502. A browser query or JSON body cannot increase these proxy deadlines;
endpoint-level `timeout_s` remains bounded by the Server.

## Stop and close are different

`POST /api/v1/run/stop` cancels and drains active control and is terminal for further
Run work. It does not make the application reusable. The HTTP process and operation
history remain, and terminal `POST /api/v1/run/close` is the only lifecycle mutation
accepted afterward. Close completes plugin post-processing and application cleanup
and releases resources.

Use **Terminal close** when post-processing matters, wait for its operation, then use
**Stop process** to terminate and reap the local child. Stopping the web launcher also
terminates and reaps its child, but process termination is not a substitute for an
application-level close. After `SIGTERM`, the launcher automatically waits
`max(application-open timeout, query timeout, body-read timeout) + 60 seconds`. With
the default request timeouts this is 180 seconds: Uvicorn can finish its longest
admitted request, including first application open, then the launcher retains 60
seconds for bounded Core cancellation, Server operation drain, plugin stop,
application close, and 15 seconds of scheduling margin. `SIGKILL` is only a
last-resort fallback. An explicit
`--process-stop-timeout` must be at least the automatically derived minimum and at
most 7200 seconds; do not reduce it merely to make a slow plugin disappear sooner.

## Security boundary

This is a trusted local demo, not a public orchestration service:

- the web listener accepts literal loopback IPs only;
- every request `Host` must exactly match the literal loopback IP and port selected
  at launcher startup, so a DNS-rebound hostname is rejected before routing;
- its child is fixed to `127.0.0.1` and never receives a browser token;
- browser traffic uses a same-origin proxy with method-specific FastSim route
  patterns, a 1 MiB request limit, and a 16 MiB response limit;
- unknown paths, geometry-resource bytes, cross-origin mutations, arbitrary commands,
  uploaded configs, and backend-native handles are rejected;
- no bearer token, TLS key, config content, or full local path enters browser state;
- the child uses a new process session and is reaped on exit or launcher shutdown.

For a non-loopback deployment, use the secured FastSim Server directly behind a
purpose-built authenticated orchestration service. Do not expose this local launcher.

## Performance boundary

The web client is pay-for-play. FastSim core has no web polling or serialization cost
when this application is not running. With the page open, lower state or camera rates
to reduce query and rendering load; disabling camera avoids PNG encoding entirely.
The launcher enables `--planning-reads` because the page displays scene entities.

The child log is written to `demo/server/web_client/output/fastsim-server.log` and is
ignored by Git and package builds.

## Run the no-native tests

```bash
python -m pytest -q demo/server/web_client/tests/test_web_client.py
node --test demo/server/web_client/tests/test_state_parsing.mjs
python demo/server/web_client/main.py --help
```

Return to the [Server demo index](../README.md).
