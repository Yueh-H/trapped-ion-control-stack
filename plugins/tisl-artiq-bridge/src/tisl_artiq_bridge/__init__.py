"""Client-only ARTIQ bridge plugin; the vendor gateway is deployed separately."""

from .adapter import DESCRIPTOR, ArtiqBridgeAdapter

__all__ = ["DESCRIPTOR", "ArtiqBridgeAdapter"]
