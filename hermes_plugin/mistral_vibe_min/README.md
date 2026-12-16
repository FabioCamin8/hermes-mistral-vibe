# Mistral Vibe ACP: a Hermes Agent provider for your Vibe subscription

A Hermes model-provider plugin that runs your Hermes assistant on **your own
Mistral Vibe subscription allowance** instead of a metered API key.

How it works, in one sentence: **Vibe owns the agent loop, Hermes owns the
boundary.** The plugin drives the stock, unmodified `vibe-acp` binary over
the Agent Client Protocol (ACP) — the transport Mistral's product docs name
for using Vibe in third-party ACP clients — with an honest client identity
(`hermes-mistral-vibe`), a fail-closed account gate in front of every turn,
and Hermes' own tools (`memory`, `todo_list`, `skill_view`, `skills_list`)
exposed to the model through a small MCP bridge (the only four tools
bridged). Vibe's built-in tools are disabled in the generated agent profile
(see Status below).

This is a *documented mechanism, one seat per person* — not a claim that
Mistral has approved this exact use. Mistral's docs describe ACP clients as a
supported configuration and prohibit sharing account credentials between
users; whether unattended/scheduled assistant use is covered is not
officially documented. See [SECURITY.md](https://github.com/FabioCamin8/hermes-mistral-vibe/blob/main/SECURITY.md) for the security model and residual
risks.

**Your account, your responsibility.** Each user runs this plugin with their
own Mistral account and their own Vibe subscription, signed in on their own
machine, and is responsible for using it within Mistral's terms and their
plan's limits. The plugin uses Vibe's documented ACP agent as shipped; it does
not share, pool or proxy accounts, and the authors take no responsibility for
how an account is used (see the MIT licence).

**Disclosure.** Independent project, not affiliated with or endorsed by
Mistral AI or Nous Research. It uses only your own signed-in Vibe account; it
reads no API keys and no `.env` files, sends no telemetry of its own, and writes
only inside the profile (`vibe-home/`, `logs/hmv-persist.log` with metadata,
`cache/hmv-context-windows.json`). Every model turn counts against your Vibe
allowance.

**Status:** preview. Turns run through the plugin's own ACP client
(`vibe_core/`, inside this plugin directory), so nothing has to be installed
into the interpreter Hermes runs on.
The client uses Hermes' published plugin API (`providers`, `hermes_cli.config`,
`gateway.session_context.get_session_env`) and `agent.acp_openai_bridge`, the
helper module Hermes' own ACP clients share (it declares `__all__` but is not
yet listed in Hermes 1.0.3's `plugin_api.json`, so `hermes plugins validate`
warns about it). One read is private: whether a call is an auxiliary one
(titles, summaries); without it those calls use a one-shot session. The tool
bridge subprocess imports Hermes' own `memory`, `todo` and `skills` tools.
With persistent sessions off, every turn opens one session (account gate,
explicit model, tool bridge) and closes it after the reply.

## Requirements

- Hermes Agent 1.0.3 or newer (the plugin registers the provider
  `mistral-vibe-acp`). Tested on Linux.
- `mistral-vibe` **3.2.3** or **3.2.1** (pinned), installed so `vibe` and
  `vibe-acp` are on `PATH`, e.g. `uv tool install mistral-vibe==3.2.3`. The
  plugin checks the agent version and refuses other versions.
- Python 3.11+ (the interpreter Hermes itself runs on).
- Your own Mistral account with a Vibe subscription. No API key is needed or
  used — do not set `MISTRAL_API_KEY` for this plugin.

## Install

With Hermes' plugin installer, into the profile you want to use it with
(`-p <profile>` selects it; omit it for the default profile):

```bash
hermes -p <profile> plugins install FabioCamin8/hermes-mistral-vibe#hermes_plugin/mistral_vibe_min
```

Update it later with `hermes -p <profile> plugins update mistral-vibe-acp`, and
remove it with `hermes -p <profile> plugins remove mistral-vibe-acp`.

From a checkout of the repository instead:

```bash
scripts/install-plugin.sh "$HERMES_HOME/profiles/<profile>"
```

It installs `plugins/model-providers/mistral-vibe-acp/` and moves any previous
install (including the pre-0.5 `mistral-vibe-subscription/` directory) to
`<profile>/plugin-backups/` (move it back to roll back). Hermes picks up the new
version for new sessions. Use one of the two ways, not both: two installs would
register the provider twice.

Upgrading from 0.4: the provider is now `mistral-vibe-acp` (was `mistral-vibe`),
and the settings moved from the profile's `.env` to `config.yaml` (below); the
plugin no longer reads `.env` files.

## Sign in (your own account, per profile)

Each Hermes profile gets its **own** private Vibe home. Sign in exactly once
per profile, with that profile's home — never the ambient `~/.vibe`:

```bash
VIBE_HOME="$HERMES_HOME/profiles/<profile>/vibe-home" VIBE_TOKEN_STORE=file vibe --setup
```

If you set the absolute-path `vibe_home` setting (below), use that directory as
`VIBE_HOME` instead; the plugin resolves the same setting at runtime.

Rules that keep this inside the consumer terms:

- **One person, one account, one seat.** Never share, copy, or pool a
  `VIBE_HOME` / credential between people or machines (see [SECURITY.md](https://github.com/FabioCamin8/hermes-mistral-vibe/blob/main/SECURITY.md)).
- In the Mistral console, keep **PAYG off** and set spending limits. The
  plugin's gate refuses non-compliant accounts, but it is a refusal check,
  not a spending ceiling — the console limits are the real money control.

## Configure the profile

Make it the profile's provider in its `config.yaml` (`model.provider:
mistral-vibe-acp`, `model.default: <model>`), or pick it per run, with a model
from Vibe's catalogue:

```bash
hermes -p <profile> chat -q "<prompt>" --oneshot -Q \
  --provider mistral-vibe-acp -m <model>
```

The model is set explicitly per session (Vibe otherwise shares the
last-used model across processes that share a `VIBE_HOME` — another reason
each profile keeps its own). `/usage` reports the Vibe subscription window
for the signed-in account; with persistent sessions it is read from a warm
session (data at most five minutes old) instead of starting `vibe-acp`.

## Settings

In the profile's `config.yaml` (declared in `plugin.yaml`'s `config_schema`):

```yaml
plugins:
  entries:
    mistral-vibe-acp:
      settings:
        persist: true             # persistent sessions, below (default false)
        # optional
        persist_max_sessions: 3   # conversations kept warm (plus one spare)
        persist_idle_s: 600       # close a conversation's process after this idle time
        persist_model: <model>    # model to pre-warm (default: model.default)
        vibe_home: /abs/path      # this profile's VIBE_HOME (default <profile>/vibe-home)
        bridge_python: /abs/path  # interpreter for the tool bridge (default: detected)
```

Each setting falls back to a process environment variable (`HMV_PERSIST`,
`HMV_PERSIST_MAX_SESSIONS`, `HMV_PERSIST_IDLE_S`, `HMV_PERSIST_MODEL`,
`HMV_VIBE_HOME`, `HMV_BRIDGE_PYTHON`). A gateway serving several profiles shares
one environment, so set profile-specific values (above all `vibe_home`) in each
profile's `config.yaml`. `HMV_VIBE_ACP` names the `vibe-acp` binary.

## Persistent sessions (faster turns)

Off by default (`persist: true` to turn on).

Each Hermes conversation (`HERMES_SESSION_ID`) gets one `vibe-acp` process
and one ACP session. The first completion sends Hermes' full prompt; later
ones send only what Hermes appended (the new user message or tool results),
so history, compaction and prompt cache stay in Vibe. A conversation gets a
fresh session with the full prompt when its history no longer matches what
was sent (edit, retry, Hermes compression), when the toolset changes, or
after a failed turn. Hermes' auxiliary calls (titles, summaries) borrow the
warm spare, which then gets a fresh ACP session in the same process. In the
gateway a spare session is pre-warmed when the plugin loads, so a new
conversation's first turn is warm too; a turn that arrives while the spare is
still starting waits for it rather than starting a second process. When all
conversations are busy a new one waits up to 30 s for one to finish, otherwise
the least recently used idle one is closed. A plugin update retires the
previous version's processes.

`vibe-acp` runs from a read-only install that has no bytecode cache, so every
start recompiled Vibe; the plugin points `PYTHONPYCACHEPREFIX` at a private
cache (`$XDG_CACHE_HOME/hermes-mistral-vibe/pycache`, or `HMV_PYCACHE_DIR`),
used only when it is a directory owned by the Hermes user and not writable by
others. The tool bridge loads Hermes' memory store in the background, so Vibe's
tool discovery does not wait for it. Turn metadata (never text) is
logged to `<profile>/logs/hmv-persist.log`.

Measured on one host (DeepSeek flash, through the Hermes gateway API): next
turns 0.9–1.2 s, first turn of a new conversation 1.7 s from the spare, a
compression summary 4–8 s on the spare; a cold session start ~8 s when no
spare is ready (13 s before the bytecode cache).

Throughput (DeepSeek flash, medians of 3 runs, `scripts/bench_tps.py`, billable):

| Path | ~50 tokens | ~500 tokens | ~2000 tokens |
|---|---|---|---|
| Hermes gateway API, first visible text = whole turn | 3.3 s | 4.9 s | 13.4 s |
| `vibe-acp` direct, first text / whole turn | 0.9 / 1.4 s | 2.9 / 5.6 s | 9.4 / 19.1 s |
| `vibe -p` CLI, new process per prompt | 13.8 s | 16.8 s | 26.7 s |

The model generates at about 185 tokens/s (reasoning included). Hermes does not stream
`acp://` providers yet, so a reply appears when the turn ends.

## Known limits

- **Only four Hermes tools are bridged:** `memory`, `todo_list`,
  `skill_view`, `skills_list`. Other Hermes tools are not available on this
  path, and the todo state lives in the bridge subprocess for now (see
  [SECURITY.md](https://github.com/FabioCamin8/hermes-mistral-vibe/blob/main/SECURITY.md)).
- **ACP overhead is real.** We measured roughly 24× the latency and
  ~390× the tokens of a bare API call on one account. Those tokens are
  subscription tokens, but your allowance drains faster per turn.
- **Transport:** ACP only. The app-server transport is not used until
  Mistral confirms in writing that it is acceptable for this client type.
- **Version pin:** only `mistral-vibe` 3.2.3 and 3.2.1 are supported; the
  plugin refuses to run against other agent versions.
- **No streaming:** Hermes does not stream `acp://` providers; replies arrive
  whole.
- **Short compressions can be refused by Hermes.** Hermes quotes every user
  message of the compacted region verbatim (up to ~6K tokens) next to the
  summary, so a short region made mostly of user text cannot shrink and is
  kept unchanged, whatever the model writes. It does not happen once the
  region is larger than that quote.
- **Policy claim, stated honestly:** documented mechanism, one seat per
  person. No broader compliance is claimed; open questions are tracked with
  the maintainer.

## Development

Offline tests only — no network, no model calls, no Vibe binary required:

```bash
python3 -m pytest -q
uv run --with ruff ruff check .
bash scripts/secret-scan.sh
```

Live/billable runs are a maintainer-only activity gated by both latches
(`--billable` and `HMV_OK_BILLABLE=yes`) plus a per-run `--label`; never run
them against an account that is not yours, and never paste anything from a
`VIBE_HOME` into issues, logs, or commits.
