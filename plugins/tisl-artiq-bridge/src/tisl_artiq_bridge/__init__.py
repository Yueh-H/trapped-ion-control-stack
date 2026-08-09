"""Client-only ARTIQ bridge plugin; the vendor gateway is deployed separately."""

__version__ = "0.3.0"

from .adapter import DESCRIPTOR, ArtiqBridgeAdapter

__all__ = ["DESCRIPTOR", "ArtiqBridgeAdapter", "__version__"]
