"""Shared core for driving stock vibe-acp (transport, runtime, gate, usage)."""

__version__ = "0.3.0"
CLIENT_INFO = {"name": "hermes-mistral-vibe", "version": __version__}
# The only Vibe agent versions this client is developed against (version pin).
SUPPORTED_AGENT_VERSIONS = frozenset({"3.2.1", "3.2.3"})
