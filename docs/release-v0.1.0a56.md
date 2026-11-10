# FastSim 0.1.0a56

Adds optional scene compliant connections compiled into typed UniRoboSim world
declarations, embedded single rigid-body bindings without duplicate assets, and
waiting through transient PAUSING at the native inference boundary. Validation
rejects overflowing numeric values and noncanonical locked numeric types.

The release preserves main-branch contact-diagnostics and preparation-timeout
changes, plus the previously released render-visibility and failure-diagnostics
behavior. It pins UniRoboSim Core 0.10.13 and Isaac provider 0.10.30.

Validation:

- Affected FastSim suite: 3832 passed, 3 failed.
- Core suite: 925 passed.
- Isaac adapter software suite: 907 passed in partitioned runs.
- Isolated native connector checks: 14 passed; embedded rigid-body replay: 9 passed.
- PAUSING boundary regression: 20/20 repeated runs, 40 cases.
- Completion mailbox ordering: 30/30 repeated runs, 60 cases; completion and
  early gate-winning paths: 54 tests passed. The test now waits for actual command
  admission instead of relying on thread scheduling; invariant assertions remain.

Known deferred limitation: three FastSim contact-diagnostics tests require official
upstream ContactDiagnosticsWorld, ContactDiagnosticsRequest and
ContactDiagnosticsBatch SDK contracts that are absent from the published Core
baseline. Clean FastSim main with Core 0.10.12 reproduces the same three failures.
The user explicitly deferred that investigation and authorized this GitHub update;
these failures remain recorded and are not claimed fixed or passed.

Complete phone insertion/release/cable-task acceptance remains unverified. Native
microchecks do not establish complete task success. This publication covers GitHub
source and versioned artifacts; it does not deploy or restart fleet services.
