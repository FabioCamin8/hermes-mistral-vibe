# hermes-mistral-vibe

A Hermes Agent model-provider that uses the **Mistral Vibe subscription
allowance** through the stock, unmodified `vibe-acp` binary (ACP is the
transport Mistral's docs name for third-party ACP clients), with a
fail-closed account gate and honest client identity (`hermes-mistral-vibe`).
Vibe owns the agent loop; Hermes owns the boundary. Policy wording, kept
exact: **documented mechanism, one seat per person**.

## Status (honest)

- **Phase 0 closed:** stock `vibe-acp` driven by our client draws the Vibe
  allowance, API untouched (console-confirmed 0 USD of 15; re-confirmed
  2026-12-09); Hermes tools via an MCP bridge measured at 2% failure vs.
  11–35% for a text bridge. (Phase 0 evidence tree removed from this repo
  at publication cleanup; findings live in the commit history of the
  private development repo.)
- **Phase 1** (`hermes_plugin/`): M0 spike gate closed; M1/M2 hardening
  committed, with explicit residuals recorded in `SECURITY.md`; M3 turn
  client and the bridge are committed and wired into the provider
  (live-verified memory write on `.19`); M4 corpus acceptance met (2.0%);
  M5 live smoke done. M6 publication prep is ready in-repo; making the
  repository public is the maintainer's decision and **not yet done**.

## Start here

| Want | Read |
|---|---|
| Install / use the plugin | [`hermes_plugin/README.md`](hermes_plugin/README.md) |
| Security model & residual risks | [`SECURITY.md`](SECURITY.md) |
| Licence | [`LICENSE`](LICENSE) (MIT) |

## Repository map

| Path | Content |
|---|---|
| `hermes_plugin/` | The shippable Hermes provider plugin (`mistral_vibe_min/` until the rename in integration) |
| `vibe_core/` | Internal gate / ACP / runtime code (not a public API) |
| `fake_acp/` | Offline stdio fake of the Vibe ACP wire contract (tests) |
| `tests/` | Offline tests only (no network, no model); fixtures under `tests/fixtures/` |
| `scripts/` | Host setup (`install-vibe-shared.sh`), secret scan |
| `PLAN.md`, `CLAUDE.md` | Phase 0 plan; rules for the development agent |
| `research/` | Pinned upstream commits, evidence from the review, offline probes |

Pins: `mistral-vibe==3.2.1`, Python 3.11+ (`ruff` + `pytest`). Run
`bash scripts/secret-scan.sh` before committing; never commit anything from
a `VIBE_HOME`.

Related upstream: [Hermes Agent](https://github.com/NousResearch/hermes-agent), [Mistral Vibe](https://github.com/mistralai/mistral-vibe), [opencode-vibe-agent](https://github.com/PVLPM/opencode-vibe-agent) (used as-is for OpenCode during Phase 0).
