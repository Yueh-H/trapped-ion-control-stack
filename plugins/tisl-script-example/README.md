# tisl-script-example

This is a packaging example for a **trusted, reviewed, installed** Python
worker. Installing the wheel adds the `trusted_script_demo` lane through the
`tisl.execution_adapters` entry-point group; no TISL core file is edited.
Version 0.3.x targets the TISL 0.3.x plugin contract.

The request cannot choose the executable, arguments, working directory, or
environment. The parent process applies strict JSONL, byte/event/time bounds,
cancellation and process-group cleanup. This is not an OS sandbox: the worker
has the service account's operating-system privileges and must not be used for
untrusted uploads.

This packaged worker declares its actual scan-shape contract: exactly one
linear axis (`min_dimensions = max_dimensions = 1`, explicit-value axes are
unsupported). The descriptor and the constructed adapter share the same
server-owned capability object, so TISL Pipeline admission rejects unsupported
0-D, explicit-axis, and N-D requests before the child process starts.
