# tisl-artiq-bridge client skeleton

This package is the **TISL-side client descriptor** for an independently
deployed ARTIQ gateway.  It imports neither `artiq` nor `dax` and cannot execute
an `EnvExperiment`, kernel, RTIO binary, or Kasli device by itself.
Version 0.3.x targets the TISL 0.3.x plugin contract.

The real gateway must run in the ARTIQ environment/VM, implement
`tisl.remote-execution/v1`, own the experiment allowlist and device admission,
and enforce hardware safety.  Configure this client on the TISL server with:

```text
TISL_ARTIQ_BRIDGE_URL=https://artiq-gateway.example.invalid
TISL_ARTIQ_BRIDGE_TOKEN=<deployment secret>
```

Never place either value in a run request. Plain HTTP is accepted only for a
numeric loopback endpoint used by local tests/development.
