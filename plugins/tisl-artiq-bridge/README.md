# tisl-artiq-bridge client skeleton

This package is the **synthetic-only TISL-side client descriptor** for an
independently deployed ARTIQ-shaped gateway.  It imports neither `artiq` nor
`dax` and cannot authorize an `EnvExperiment`, kernel, RTIO binary, or Kasli.
Version 0.3.x targets the TISL 0.3.x plugin contract.

The gateway must implement `tisl.remote-execution/v1` and its health response
must contain `"execution_mode":"synthetic"`.  Never point this descriptor at
physical outputs.  A real ARTIQ gateway must instead implement the
`HardwareExecutionAdapter` boundary and run through approval, lease, readiness,
safe-state, and interlock controls. Configure this synthetic client with:

```text
TISL_ARTIQ_BRIDGE_URL=https://artiq-gateway.example.invalid
TISL_ARTIQ_BRIDGE_TOKEN=<deployment secret>
```

Never place either value in a run request. Plain HTTP is accepted only for a
numeric loopback endpoint used by local tests/development.
