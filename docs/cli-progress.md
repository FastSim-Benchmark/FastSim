# Terminal progress

Use `fastsim run run.yaml --progress` to print startup stages and the current application state, simulation time, and tick to stderr. Progress is opt-in, flushed immediately, and reported at most once per second except for state changes. A stationary tick remains visible while the run waits. This is snapshot progress, not a full Mission event stream. Startup and teardown operations can block between stage messages.

`fastsim run run.yaml --progress --json > result.json` keeps the final JSON result separate from terminal progress. To save both streams, use `fastsim run run.yaml --progress 2>&1 | tee run.log`.
