# Control session heartbeat lifecycle

Available in FastSim 0.1.0a43.

`PluginClient` and direct application control maintain their owned control
sessions every 0.25 wall seconds. Heartbeat coordination and authority waits do
not reuse the five-second cleanup timeout: the authority's configured session
heartbeat timeout still determines liveness. Runtime termination settles pending
control requests and authority tickets as typed failures.

If session maintenance fails, the owner retains a portable `HEARTBEAT_FAILED`
error and exposes it on subsequent capture, control submission, or control context
operations. Service revocation retains `SERVICE_REVOKED`. An owner does not
silently replace its closed session, because existing captures and operations
still refer to that session. Close remains available, cancels the maintenance
task, and uses the existing bounded cleanup policy. Reading retained operation
results and cancelling existing operations remain available for reconciliation.

A normal Runtime reset preserves the session. Old chunks and captures become
invalid across generations; new work uses the new generation on the same live
session. The heartbeat error does not replace these existing reset semantics.

This change does not make blocking work on the application event loop safe.
Plugins must still put expensive synchronous planning work on their owned worker
path: blocking the event loop longer than the configured authority heartbeat
timeout can legitimately expire the session.

Plugin preparation has a separate default budget of 1200 wall seconds (20
minutes), allowing longer solver initialization and warmup. An explicit prepare
timeout overrides that default. The start budget remains 30 seconds and cleanup
remains five seconds. The preparation budget does not extend session heartbeat
deadlines or make synchronous warmup on the event loop safe.

If close races with opening the owned session, a late returned session is closed
without starting maintenance or silently reopening the client.
