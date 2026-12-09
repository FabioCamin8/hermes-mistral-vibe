# Mistral Vibe subscription provider for Hermes Agent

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
officially documented. See `../SECURITY.md` for the security model and residual
risks.

**Status:** preview, in development. The hardened gate, provider surface, and bridge
core are committed, and the plugin's own ACP client (`vibe_core/client.py`, M3) is
wired into the provider's turn path when the `vibe_core` package is importable in
the Hermes interpreter (install it into that interpreter, e.g. copy `vibe_core/`
into its site-packages — zero dependencies); without it the provider falls back
to Hermes' ACP session path. A live smoke test on a Hermes profile (M5) verified
a bridge memory write end-to-end. Publication (M6, including making this
repository public) is pending the maintainer. Treat the install layout below as
a preview of the supported one, not a finished product.

## Requirements

- A Hermes Agent install with profiles (the plugin registers the provider
  `mistral-vibe`).
- `mistral-vibe` **3.2.1** (pinned), installed so `vibe` and `vibe-acp` are on
  `PATH`, e.g. `uv tool install mistral-vibe==3.2.1`. The plugin checks
  the agent version and refuses other versions.
- Python 3.11+ (the interpreter Hermes itself runs on).
- Your own Mistral account with a Vibe subscription. No API key is needed or
  used — do not set `MISTRAL_API_KEY` for this plugin.

## Install

Copy the plugin into the profile you want to use it with. In this repository
the directory is still called `mistral_vibe_min`; rename it to
`mistral-vibe-subscription` as you copy (until the repo directory is renamed
in integration):

```bash
mkdir -p "$HERMES_HOME/profiles/<profile>/plugins/model-providers"
cp -r mistral_vibe_min \
  "$HERMES_HOME/profiles/<profile>/plugins/model-providers/mistral-vibe-subscription/"
```

(Replace `<profile>` with your Hermes profile name, e.g. `vibe-test`.)

## Sign in (your own account, per profile)

Each Hermes profile gets its **own** private Vibe home. Sign in exactly once
per profile, with that profile's home — never the ambient `~/.vibe`:

```bash
VIBE_HOME="$HERMES_HOME/profiles/<profile>/vibe-home" VIBE_TOKEN_STORE=file vibe --setup
```

If you set the absolute-path override `HMV_VIBE_HOME`, use that directory as
`VIBE_HOME` instead; the plugin resolves the same override at runtime.

Rules that keep this inside the consumer terms:

- **One person, one account, one seat.** Never share, copy, or pool a
  `VIBE_HOME` / credential between people or machines (see `../SECURITY.md`).
- In the Mistral console, keep **PAYG off** and set spending limits. The
  plugin's gate refuses non-compliant accounts, but it is a refusal check,
  not a spending ceiling — the console limits are the real money control.

## Configure the profile

Point the profile at the provider and pick a model from Vibe's catalogue:

```bash
hermes -p <profile> chat -q "<prompt>" --oneshot -Q \
  --provider mistral-vibe -m <model>
```

The model is set explicitly per session (Vibe otherwise shares the
last-used model across processes that share a `VIBE_HOME` — another reason
each profile keeps its own). `/usage` reports the Vibe subscription window
for the signed-in account.

## Known limits

- **Only four Hermes tools are bridged:** `memory`, `todo_list`,
  `skill_view`, `skills_list`. Other Hermes tools are not available on this
  path, and the todo state lives in the bridge subprocess for now (see
  `../SECURITY.md`).
- **ACP overhead is real.** Phase 0 measured roughly 24× the latency and
  ~390× the tokens of a bare API call on one account. Those tokens are
  subscription tokens, but your allowance drains faster per turn.
- **Transport:** ACP only. The app-server transport is not used until
  Mistral confirms in writing that it is acceptable for this client type.
- **Version pin:** only `mistral-vibe` 3.2.1 is supported; the plugin
  refuses to run against other agent versions.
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
