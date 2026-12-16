import importlib.metadata

from okp_mcp.server import mcp


__all__ = ["mcp"]
__version__ = importlib.metadata.version(__spec__.parent)
