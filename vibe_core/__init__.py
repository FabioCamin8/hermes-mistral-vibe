"""Shared core for driving stock vibe-acp (transport, runtime, gate, usage)."""

__version__ = "0.2.0"
CLIENT_INFO = {"name": "hermes-mistral-vibe", "version": __version__}
# The only Vibe agent versions this client is developed against (CLAUDE.md pin).
SUPPORTED_AGENT_VERSIONS = frozenset({"3.2.1"})
