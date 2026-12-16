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

**Your account, your responsibility.** Each user runs it with their own
Mistral account and Vibe subscription and is responsible for using it within
Mistral's terms and their plan's limits. It drives Vibe's documented ACP agent
as shipped and never shares, pools or proxies accounts. Not affiliated with
Mistral AI or Nous Research.

**Status:** preview, tested on Linux with Hermes 1.0.3. Changes:
[`CHANGELOG.md`](CHANGELOG.md).

## Quick start

Requirements: Hermes Agent 1.0.3+, Python 3.11+, `mistral-vibe` 3.2.3 or
3.2.1 (`uv tool install mistral-vibe==3.2.3`), and your own Mistral account
with a Vibe subscription. No API key is used: do not set `MISTRAL_API_KEY`.

```bash
# 1. install the plugin into a Hermes profile
hermes -p <profile> plugins install FabioCamin8/hermes-mistral-vibe#hermes_plugin/mistral_vibe_min

# 2. sign in once, with that profile's own Vibe home
VIBE_HOME="$HERMES_HOME/profiles/<profile>/vibe-home" VIBE_TOKEN_STORE=file vibe --setup

# 3. use it
hermes -p <profile> chat -q "hello" --oneshot -Q --provider mistral-vibe-acp -m <model>
```

Full install (also from a checkout), configuration and known limits:
[`hermes_plugin/mistral_vibe_min/README.md`](hermes_plugin/mistral_vibe_min/README.md).
Security model and residual risks: [`SECURITY.md`](SECURITY.md). For a shared
multi-user host, see `scripts/install-vibe-shared.sh`.

## Roadmap

- Turn streaming on once Hermes streams `acp://` providers (the client already
  streams; Hermes PR #160819).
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
| `hermes_plugin/mistral_vibe_min/` | The Hermes provider plugin (what Hermes installs) |
| `hermes_plugin/mistral_vibe_min/vibe_core/` | Gate / ACP client / runtime code (internal, not a public API) |
| `fake_acp/` | Offline stdio fake of the Vibe ACP wire contract, used by the tests |
| `tests/` | Offline tests and fixtures |
| `scripts/` | Shared-host Vibe install, secret scan |

Never commit anything from a `VIBE_HOME` (tokens, `.env`, keys).

Licence: [MIT](LICENSE).
