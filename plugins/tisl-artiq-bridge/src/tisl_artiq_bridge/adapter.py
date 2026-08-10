"""TISL client descriptor for a synthetic-only remote ARTIQ-shaped gateway.

There are intentionally no imports of ARTIQ, DAX, SiPyCo, or vendor drivers in
this package.  It can connect only to a separately deployed gateway that
attests ``synthetic`` mode; physical execution must use HardwareControlPlane.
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
    accepted_program_kinds=("none", "qasm", "backend_ref"),
    extra_limits=(
        (
            "this client proves only the versioned bridge integration; it does not prove "
            "that ARTIQ, RTIO, Kasli, instruments, or ions executed the request"
        ),
        (
            "the gateway must attest execution_mode=synthetic; this descriptor must never "
            "be connected to physical outputs"
        ),
    ),
)


class ArtiqBridgeAdapter(RemoteBridgeAdapter):
    """Named synthetic client lane; physical ARTIQ needs a hardware adapter."""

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
    summary="Synthetic-only client descriptor for an ARTIQ-shaped gateway.",
    limits={"max_qubits": 12, "max_concurrent_runs": 4},
)


__all__ = ["ARTIQ_BRIDGE_CAPABILITY", "DESCRIPTOR", "ArtiqBridgeAdapter"]
