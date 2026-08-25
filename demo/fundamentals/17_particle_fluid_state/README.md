# 17 · Particle-fluid state

English | [简体中文](README.zh-CN.md) | [All demos](../../README.md)

This example reads a fixed-count particle fluid through FastSim's backend-neutral
simulation query API. It takes one detached snapshot, advances visible Isaac physics
by 60 explicit steps, takes a second snapshot, and compares their world-frame
centroids.

## Prerequisites

- Python 3.12
- FastSim `0.1.0a3`
- UniRoboSim Core `0.10.0`
- UniRoboSim Isaac Lab adapter `0.10.1`
- Isaac Lab 3.0 / Isaac Sim 6.0, an NVIDIA GPU, and a working display

## Configuration

The shared `fluid://fastsim/demo-water` component describes a procedural box grid:

- local minimum `[0.0, 0.0, 0.0] m`;
- local maximum `[0.08, 0.08, 0.08] m`;
- spacing `0.02 m`;
- water-like density, viscosity, and surface tension.

`run.yaml` places that grid at world height `1.0 m`. No fluid mesh asset is loaded;
the Isaac provider receives a typed particle-fluid specification.

## Key code, line by line

```python
await simulation.start()                            # Build visible Isaac physics.
await simulation.pause()                            # Freeze a known read boundary.
before = await simulation.particle_fluid(
    "fluids.water",                                 # Canonical compiled entity ID.
    timeout=30.0,
)
```

`before` is a detached `ParticleFluidSnapshot`. Its position and velocity arrays are
immutable CPU `float64` values. Reading it does not advance physics.

```python
for _ in range(60):
    await simulation.single_step()                  # Advance exactly one physics tick.
after = await simulation.particle_fluid("fluids.water", timeout=30.0)
```

The second query happens after exactly 60 requested physics steps. The application
does not infer progress from wall-clock time.

```python
centroid = tuple(float(snapshot.positions_m[:, axis].mean()) for axis in range(3))
```

The centroid is computed from world-frame particle positions. The program verifies
that particle count is unchanged, the simulation tick increased, and the centroid
moved by more than numerical noise.

## Run it

From this case directory:

```bash
cd demo/fundamentals/17_particle_fluid_state
fastsim config validate run.yaml --json
python main.py
```

Expected output reports particle count, before/after ticks, both centroids, and the
centroid displacement in metres.

## Verification level

**REAL VISIBLE ISAAC PASS.** The case passed with FastSim `0.1.0a3`, Core `0.10.0`,
Isaac adapter `0.10.1`, Isaac Lab 3.0, and Isaac Sim 6.0. The native run kept all
125 particles, advanced from tick 1 to tick 61, and moved the centroid by
`1.020471 m`. The process exited normally without leaving an Isaac worker behind.

## Common errors

- Querying `water` instead of `fluids.water`: query APIs use canonical entity IDs.
- Mutating `positions_m`: snapshots are deliberately immutable and detached.
- Reading twice without stepping: both snapshots correctly describe the same tick.
- Selecting PyBullet or MuJoCo: this example requires the particle-fluid capability
  and is currently scoped to the Isaac adapter.

This is the final fundamentals example in the current set.
