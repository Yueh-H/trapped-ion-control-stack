"""Clean-room sequence programs and an ARTIQ-like host compatibility runtime.

The package and its legacy ``daxsim``-named modules import neither ARTIQ nor DAX.
Those names are retained so existing migration examples keep resolving while the
implementation stays vendor-neutral.

Compatibility here means familiar experiment/device API shape and deterministic
sequence semantics.  It does not mean ARTIQ binary/compiler/gateware compatibility
or compatibility with any vendor-private protocol.
"""

from .device_db_sim import DEVICE_DB

__all__ = ["DEVICE_DB"]
