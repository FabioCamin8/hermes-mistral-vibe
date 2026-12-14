# hermes-mistral-vibe

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) model-provider
plugin that runs Hermes on **your own Mistral Vibe subscription allowance**
through the stock, unmodified `vibe-acp` binary (the Agent Client Protocol,
the transport Mistral's docs name for third-party ACP clients).

- Honest client identity (`hermes-mistral-vibe`); no spoofing of Vibe's
  identity, telemetry or billing metadata.
- Fail-closed account gate before every turn (refuses PAYG-enabled or
  otherwise non-compliant accounts).
- Vibe owns the agent loop; Hermes owns the boundary. Four Hermes tools
  (`memory`, `todo_list`, `skill_view`, `skills_list`) reach the model through
  a small MCP bridge; Vibe's built-in tools are disabled.
- Policy wording, kept exact: **documented mechanism, one seat per person**.

**Status:** preview. Works end-to-end on a test Hermes profile; not yet a
finished product.

## Quick start

Requirements: Hermes Agent with profiles, Python 3.11+, `mistral-vibe` 3.2.1
(`uv tool install mistral-vibe==3.2.1`), and your own Mistral account with a
Vibe subscription. No API key is used: do not set `MISTRAL_API_KEY`.

```bash
# 1. install the plugin into a Hermes profile
mkdir -p "$HERMES_HOME/profiles/<profile>/plugins/model-providers"
cp -r hermes_plugin/mistral_vibe_min \
  "$HERMES_HOME/profiles/<profile>/plugins/model-providers/mistral-vibe-subscription/"

# 2. sign in once, with that profile's own Vibe home
VIBE_HOME="$HERMES_HOME/profiles/<profile>/vibe-home" VIBE_TOKEN_STORE=file vibe --setup

# 3. use it
hermes -p <profile> chat -q "hello" --oneshot -Q --provider mistral-vibe -m <model>
```

Full install, configuration and known limits:
[`hermes_plugin/README.md`](hermes_plugin/README.md). Security model and
residual risks: [`SECURITY.md`](SECURITY.md). For a shared multi-user host,
see `scripts/install-vibe-shared.sh`.

## Roadmap

- Lower per-turn latency: reuse a long-lived `vibe-acp` process and ACP
  session instead of starting one per turn.
- Stream tokens to Hermes and report token usage.
- Broaden the supported `mistral-vibe` versions after each one is verified.
- Bridge more Hermes tools where it can be done safely.

## Development

Offline tests only (no network, no model calls, no Vibe binary needed):

```bash
python3 -m pytest -q
uv run --with ruff ruff check .
bash scripts/secret-scan.sh
```

| Path | Content |
|---|---|
| `hermes_plugin/` | The Hermes provider plugin |
| `vibe_core/` | Gate / ACP client / runtime code (internal, not a public API) |
| `fake_acp/` | Offline stdio fake of the Vibe ACP wire contract, used by the tests |
| `tests/` | Offline tests and fixtures |
| `scripts/` | Shared-host Vibe install, secret scan |

Never commit anything from a `VIBE_HOME` (tokens, `.env`, keys).

Licence: [MIT](LICENSE).
