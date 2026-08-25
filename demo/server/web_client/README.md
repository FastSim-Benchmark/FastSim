# FastSim Web Client

English | [简体中文](README.zh-CN.md) | [Server demos](../README.md)

This Web Client is a standalone static application. It can be hosted by any static
file server or CDN and talks directly to a separately running `fastsim-server` over
its public HTTP API. The frontend does not import FastSim, start a simulator, own a
server process, read a Run configuration, or proxy requests.

## Run it locally

You need two independent terminals. The first terminal owns the simulation; the
second only serves HTML, CSS, and JavaScript.

### Terminal 1: start FastSim Server

From the FastSim repository root:

```bash
fastsim-server demo/server/08_camera_rgb_and_png/run.yaml \
  --host 127.0.0.1 \
  --port 8000 \
  --browser-origin http://127.0.0.1:8080
```

`--browser-origin` is the exact origin that may call this Server from a browser. The
scheme, host, and port must match the frontend URL exactly. Do not use `*` for a
control API.

The Server command selects the immutable Run. The browser cannot send a config path,
upload a Run, or change the backend selected by that Run.

### Terminal 2: serve the static frontend

Python's static server is a convenient example, not a runtime dependency:

```bash
python -m http.server 8080 --bind 127.0.0.1 --directory demo/server/web_client/static
```

Any equivalent static host works. Open <http://127.0.0.1:8080>, keep the default
Server URL `http://127.0.0.1:8000`, and press **Connect**.

These commands are intentionally independent. Stopping the static server does not
stop FastSim Server, and stopping FastSim Server does not affect how the frontend is
hosted.

## Connect to a Server

The Connection panel contains:

- **FastSim Server URL** — an absolute `http://` or `https://` origin. This value may
  be saved in browser local storage for convenience.
- **Bearer token** — optional authentication for a secured Server. It is held only in
  module memory, cleared from the input after connection, cleared on disconnect, and
  never written to a URL, local storage, logs, or deployment config.
- **Live** and **Ready** — separate results from `GET /health/live` and
  `GET /health/ready`.

The page sends requests with omitted browser credentials, no referrer, and no
redirect following. A connection failure remains visible; the page does not replace
missing data with simulated telemetry. Every HTTP request also has a finite transport
deadline: health and camera requests use 10 seconds, ordinary reads use 40 seconds,
and asynchronous lifecycle/control admission uses 3605 seconds so the browser does
not shorten the Server's normal application-open or control budget. A `202 Accepted`
operation belongs to the Run and is not cancelled when its originating HTTP request
or browser connection later ends.

## Disconnect is not simulation shutdown

**Disconnect** only stops this tab's requests and clears its in-memory token. It does
not call `stop`, `close`, or cancel accepted operations. The remote simulation keeps
its current state. Disconnect also aborts every outstanding browser request, so a
Server or network that never responds cannot prevent a later connection from
starting a fresh polling generation.

Simulation lifecycle buttons are explicit API commands:

- **Stop Run** calls `POST /api/v1/run/stop` and drains active control;
- **Terminal close** calls `POST /api/v1/run/close`, completes plugin
  post-processing, and releases application resources;
- closing the page or losing the network calls neither endpoint.

This distinction matters for remote operators: a network disconnect must never
silently destroy a Run.

## Available control and observation

After connection, the client uses FastSim Server routes directly:

- lifecycle: prepare, start, pause, resume, step, reset, stop, and close;
- Run identity, coherent state, simulation tick, observed FPS, and real-time factor;
- scene entity poses plus robot and general-articulation joint state;
- plugin host and per-instance status;
- asynchronous operation history and cancellation;
- portable control targets and generic `ControlTrack` submission;
- scene-camera PNG from `sensors.overview` or another sensor entity.

Control is descriptor-driven. Targets, axes, units, command spaces, controllers, and
current axis values come from `/api/v1/control/targets` and
`/api/v1/control/state`; the frontend does not assume that every articulation is a
robot. Camera frames are validated as 1280×720 PNG images and checked against the
FastSim identity headers before display.

Health, lightweight Run status, operation status, simulation data, and camera frames
use independent single-flight lanes. A connected `cold`, `open`, or otherwise
unprepared Run polls only health, low-rate `/api/v1/run`, and `/api/v1/operations`; it does not
request plugin status, capabilities, targets, state, control state, scene state,
scene catalogs, or camera frames. Those data-plane reads start only in `prepared`,
`running`, or `paused`.

Every active `lifecycle.*` operation closes a runtime read gate. The client stops and
aborts in-flight Run status, simulation, plugin, control, scene, and camera polls;
only health and operation status remain active. This applies both to a
lifecycle command submitted by this page and to one discovered from another client.
After a terminal operation, the client reads `/api/v1/run` once before reopening the
gate and restoring its low-rate Run-status lane. Submission errors restore the gate
in `finally`, while disconnect and backend
switches invalidate the old gate generation so a stale completion cannot restart
polling on a new connection. Polling also pauses while the tab is hidden, and camera
polling can be disabled independently.

## Bearer authentication

Create a private token file and start the Server with the same browser-origin rule:

```bash
fastsim-server demo/server/08_camera_rgb_and_png/run.yaml \
  --host 127.0.0.1 \
  --port 8000 \
  --browser-origin http://127.0.0.1:8080 \
  --token-file ./fastsim-server.token
```

Paste the file's token into the password field before connecting. Do not put the
token in a query string or commit the token file. The Web Client enforces the same
RFC6750 `b64token` grammar as FastSim Server: 32 to 4096 ASCII characters, a body of
`A-Z`, `a-z`, `0-9`, `-`, `.`, `_`, `~`, `+`, or `/`, followed by optional `=`
padding only at the end. Unicode, NUL/control characters, whitespace, internal `=`,
and other punctuation are rejected. An empty field means that authentication is not
configured.

## Remote deployment

For a non-loopback Server, enable TLS and bearer authentication:

```bash
fastsim-server /srv/fastsim/run.yaml \
  --host simulation.example.com \
  --port 8443 \
  --browser-origin https://control.example.com \
  --token-file /run/secrets/fastsim-server.token \
  --tls-cert-file /run/secrets/server.crt \
  --tls-key-file /run/secrets/server.key
```

Deploy the contents of `static/` at `https://control.example.com` and enter the
Server origin `https://simulation.example.com:8443`. The hostname passed to `--host`
must resolve to an address owned by that machine, and the browser-visible Server
authority must use that same hostname and `--port`; the TLS certificate must cover
it. This version does not claim transparent support for NAT, a reverse proxy, or
external TLS termination. An HTTPS frontend deliberately refuses an HTTP backend
because browsers block mixed active content.

Configure the static host with a production Content Security Policy whose
`connect-src` names only the intended Server origin. The included portable HTML has
a broader `http: https:` connection policy because the Server URL is selected at
runtime; deployment headers should narrow it. The static host must also send both
`Content-Security-Policy: frame-ancestors 'none'` and `X-Frame-Options: DENY` to
prevent clickjacking. A CSP delivered through an HTML `<meta>` element cannot enforce
`frame-ancestors`. As defense in depth, the application also refuses to bootstrap
when `window.top !== window.self`; an embedded page sends no Server request and shows
an explicit blocked state. FastSim Server must return its exact CORS origin and the
exposed FastSim identity/range headers. It must never allow a credentialed wildcard
origin.

## Packaging and performance

The source distribution and FastSim wheel include this static application under
`share/fastsim/demo/server/web_client/static`. Those files remain ordinary static
assets: serving or modifying them does not require importing FastSim or installing a
simulator in the frontend host.

The Web Client is pay-for-play. When no browser is connected, FastSim Core has no Web
polling cost. With a page connected, lower state and camera rates or disable the
camera to reduce HTTP serialization and PNG rendering work.

## Test the frontend

The tests require Node.js but no Python package and no simulator:

```bash
node --test demo/server/web_client/tests/test_state_parsing.mjs
```

They cover URL validation, direct endpoint construction, memory-only bearer handling,
forced fetch security options, HTTP error propagation, state parsing, generic Track
construction, PNG validation, polling single-flight/generation behavior, cold-Run
suppression, and lifecycle data-plane gating and cancellation.

Return to the [Server demo index](../README.md).
