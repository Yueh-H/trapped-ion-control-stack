"""TISL client descriptor for a remote ARTIQ gateway.

There are intentionally no imports of ARTIQ, DAX, SiPyCo, or vendor drivers in
this package.  Those dependencies and all physical safety responsibilities
belong to the separately deployed gateway.
"""

from __future__ import annotations

import os

from tisl.adapters.remote_bridge import RemoteBridgeAdapter
from tisl.plugin_sdk import AdapterCapability, ClaimLevel, PluginDescriptor

from . import __version__

ARTIQ_BRIDGE_CAPABILITY = AdapterCapability(
    adapter="artiq_bridge",
    max_claim_level=ClaimLevel.INTEGRATION_TESTED,
    requires_human_approval=False,
    synthetic=True,
    extra_limits=(
        (
            "this client proves only the versioned bridge integration; it does not prove "
            "that ARTIQ, RTIO, Kasli, instruments, or ions executed the request"
        ),
        (
            "the separately deployed ARTIQ gateway owns experiment allowlisting, device "
            "admission, safety interlocks, and hardware acceptance"
        ),
    ),
)


class ArtiqBridgeAdapter(RemoteBridgeAdapter):
    """Named client lane; real ARTIQ execution remains outside this package."""

    name = "artiq_bridge"

    @property
    def capability(self) -> AdapterCapability:
        return ARTIQ_BRIDGE_CAPABILITY


def _make_from_environment() -> ArtiqBridgeAdapter:
    endpoint = os.environ.get("TISL_ARTIQ_BRIDGE_URL")
    if not endpoint:
        raise ValueError("TISL_ARTIQ_BRIDGE_URL must be configured by the TISL server")
    return ArtiqBridgeAdapter(
        endpoint=endpoint,
        bearer_token=os.environ.get("TISL_ARTIQ_BRIDGE_TOKEN"),
    )


DESCRIPTOR = PluginDescriptor(
    plugin_id="artiq_bridge",
    capability=ARTIQ_BRIDGE_CAPABILITY,
    make=_make_from_environment,
    implementation_version=__version__,
    summary="Client-only descriptor for a separately deployed ARTIQ gateway.",
    limits={"max_qubits": 12, "max_concurrent_runs": 4},
)


__all__ = ["ARTIQ_BRIDGE_CAPABILITY", "DESCRIPTOR", "ArtiqBridgeAdapter"]
