# FastSim changelog

English | [简体中文](CHANGELOG.zh-CN.md)

## 0.1.0a5

- Made `simulation_contract_digest` portable across simulator backends when only an
  observation provider's identity or implementation version differs.
- Kept `provider` and `provider_version` in the public Run Manifest so a recording
  retains exact provenance.
- Kept logical observation fields—including identity, schema, shape, dtype, unit,
  frame, required/failure policy, and maximum age—inside the compatibility digest.
- Confirmed that backend alias, selected component variant, and backend resource URI
  remain outside the portable simulation contract.

## 0.1.0a4

- Preserved plugin preset provenance through configuration locking.
- Added the application recording/lifecycle service contracts used by installable
  Record and Replay plugins.
