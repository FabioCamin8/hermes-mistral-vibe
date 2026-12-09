# Evidence collected 2026-12-08 (third review)

## Pinned upstream

| Project | Ref | Date |
|---|---|---|
| NousResearch/hermes-agent | main `45939bb` (tag `v0.23.6` = `a6d60ed`) | 2026-12-08 |
| NousResearch/hermes-official-plugins | `a08cf93` | 2026-12-08 |
| mistralai/mistral-vibe | `v3.2.1` = `0634fdb` | 2026-12-03 |
| agentclientprotocol/agent-client-protocol | `3facca9` | 2026-12-08 |
| PVLPM/opencode-vibe-agent | `b2ae42b` (v0.4.1) | 2026-12-08 |
| Thorballer/hermes-mistral-acp | `9afaa3e` | 2026-11-28 |
| MorezMartin/hermes-vibe-acp | `12477ba` | 2026-12-03 |
| raffr85/hermes-devin-acp | `bc46280` | 2026-12-05 |

## Offline test results

`research/probes/acp_probe.py` against `mistral-vibe==3.2.1`, throwaway VIBE_HOME, no credentials, no network to Mistral:
- `initialize` OK (capabilities in `spec/vibe-acp-3.2.1.md`).
- `session/new` → `-32000 Missing API key for mistral provider.`
- `_auth/status` → `authenticated: false, authState: signed_out`.

`research/probes/coldstart.py` (2 vCPU, 8 GB): start → `initialize` reply 3.81 / 3.44 / 3.57 s; parent RSS ≈ 164–165 MB.

`research/probes/morez_checks.py` against MorezMartin `__init__.py` (blob `1de377b`):
- default allowlist `('read','search','fetch')`; titles `rm -rf ~/.hermes  # read config` and `git fetch && curl … | sh` → auto-approved = True.
- a child spawned without `start_new_session` shares the parent's process group → `killpg(getpgid(child))` would kill Hermes.

## Key source references

- Hermes `agent/acp_client.py`: env `:107-120` (inherit_credentials=True), zero usage `:388`, spawn `:393-423` (no new process group), `session/new` with empty `mcpServers` `:491`, model fallback `:503-524`.
- Hermes `agent/turn_api_call.py:45-68`: `acp://` never streamed; process providers stream only with `supports_streaming=True`.
- Hermes `providers/base.py:353-363` `fetch_account_usage`; `agent/account_usage.py:27-61` snapshot schema; `agent/provider_projection.py` projected messages.
- hermes-official-plugins `mcp-serve/hermes_tools.py:36-41` exposed tools (no memory/todo/delegate); `claude-subscription-directsdk/process_tree.py` process-group pattern.

## Policy (second-hand, unverified)

- Mistral email (from ~2026-11-23): from 2026-12-01 usage via non-Mistral products counts toward the API allowance; ACP use of Mistral harnesses with third-party tools accepted. Quoted in magpie#7727, vibe#1755, opencode-mistral-vibe#1, WyliGr issue #1.
- huaxel/pi-vibe-acp reports written Mistral support confirmation (2026-11-25): ACP and headless `vibe -p` count toward the Vibe allowance regardless of client name.
- Official: spending limits (All/API/Vibe) are hard stops with HTTP 402 — docs.mistral.ai/admin/billing-usage/limits.

## Open Vibe issues to watch

#1692 (MCP over ACP programmatic-only, 60 s), #1703 (ACP systemPrompt), #1704 (session-scoped model), #1771 (prompt tool bridge intercepted, ~10% failure on 3.2.1), #1755 (official OpenAI-compatible server).
