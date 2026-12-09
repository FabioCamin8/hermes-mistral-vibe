# hermes-mistral-vibe — Phase 0 plan and Claude Code handoff

Status as of 2026-12-08. Reference report: "Hermes × Mistral Vibe subscription — third review and implementation spec" (Claude Docs).

## Decisions

| Topic | Decision | Why |
|---|---|---|
| OpenCode side | Use **PVLPM/opencode-vibe-agent 0.4.1** as is. No adapter of our own. | Stock `vibe-acp`, account gate, MCP bridge, idle/process management, CI, MIT, very active (release 2026-12-08). Rewriting it = weeks of duplication. Known gaps (PAYG shown as `false` when unknown, #1692 limits) are Vibe-side and get reported upstream. Revisit only if a concrete gap blocks us. |
| Shared core | Python package `vibe_core` inside this repo + language-neutral `spec/` (decision tables, JSON fixtures, fake ACP agent scenarios). | Only Hermes needs our code. The `spec/` folder is what we can offer PVLPM so both stay aligned without a second implementation. |
| ACP gating proxy | **Deferred.** Build only if a second real consumer appears. | Extra hop, extra process, unverified policy treatment. |
| Repos | **One repo**: `hermes-mistral-vibe` (private until Phase 0 passes). | No OC adapter → no need for two repos. Split later if the core gets a second consumer. |

## Machines

| Host | Role | Notes |
|---|---|---|
| 192.168.1.48 (agent LXC) | Development with Claude Code; OpenCode + PVLPM; Vibe CLI (authenticated) | Phase 0 arms 1–4 run here |
| 192.168.1.19 (Hermes LXC) | Hermes (runs as user `hermes`); arm 5 (Hermes provider prototype) | Root has Vibe, user `hermes` does not. Run `scripts/install-vibe-shared.sh` as root (pinned shared install in `/opt/mistral-vibe`, links in `/usr/local/bin`), then `sudo -iu hermes env VIBE_CLI_OIDC_FLOW=device vibe --setup` with the same Mistral account. Use a **separate Hermes profile** (`vibe-test`) so the main assistant config is untouched. |

## Guardrails for Claude Code (copy into CLAUDE.md)

- Never run anything that sends a prompt to Vibe (`vibe`, `vibe -p`, `session/prompt`, OpenCode with a vibe-agent model, Hermes on the vibe provider) without an explicit "OK billable" from Fabio in the current session. Non-billable calls are fine: `initialize`, `session/new`, `_identity/read`, `_account/read`, `_auth/status`, `session/set_config_option`, `session/close`.
- Never print, copy or commit anything from `$VIBE_HOME` (tokens, `.env`, keys). Redact `Authorization`, API keys, emails and ids in fixtures.
- No `MISTRAL_API_KEY` in any shell, service or `.env` used for tests.
- Do not modify Vibe, PVLPM or Hermes core code. Do not change the main Hermes profile on .19.
- Pin: `mistral-vibe==3.2.1`, `opencode-vibe-agent` latest (unpinned, Fabio 2026-12-08; record version per arm), Hermes at the installed version (record it).
- Report state as implemented / verified / blocked. Commit coherently; secret scan before every push.

## Account preparation (Fabio, once, in admin.mistral.ai)

1. Pro individual plan (not Team).
2. Subscription → pay-as-you-go **off**; overage cap at minimum.
3. Billing → Limits → new limit, Applies to **API**, on your user, lowest accepted amount. Any request billed to API then fails with HTTP 402.
4. Note current Vibe % and API usage (screenshot) before the first test.

## Repository layout

```text
hermes-mistral-vibe/
├── CLAUDE.md                 # guardrails above
├── PLAN.md                   # this file
├── spec/
│   ├── gate.md               # account gate decision table
│   ├── fixtures/             # redacted _identity/_account/session-new captures (Vibe 3.2.1)
│   └── scenarios/            # fake-agent scenarios (JSONL)
├── vibe_core/                # Python: acp transport, runtime (spawn/group-kill/env scrub), gate, usage
├── fake_acp/                 # stdio fake vibe-acp driven by spec/scenarios
├── phase0/
│   ├── snapshot.py           # _identity + _account read → redacted CSV row with timestamp
│   ├── acp_driver.py         # minimal honest ACP client; --billable required to send a prompt
│   ├── workload.jsonl        # fixed task set used by every arm
│   ├── run_arm.sh            # snapshot → arm → snapshot schedule
│   └── results.csv
├── hermes_plugin/            # Phase 1 provider (after GO)
└── tests/
```

## Phase 0 — tasks, in order

### 0a. Non-billable (Claude Code alone)

| # | Task | Done when |
|---|---|---|
| A1 | Repo skeleton, CLAUDE.md, pins recorded (`vibe --version`, `opencode --version`, PVLPM version, Hermes version on .19) | committed |
| A2 | `vibe_core.acp` minimal client + `phase0/snapshot.py` | prints redacted `status`, `plan.kind`, `plan.title`, `apiKey.scope`, `budget.usagePercentage`, `budget.resetAt`, `budget.paygEnabled`, identity hash |
| A3 | Capture fixtures on .48: `initialize`, `session/new` (configOptions incl. model list), `_identity/read`, `_account/read`; redact; save to `spec/fixtures/` | fixtures committed, secret scan clean |
| A4 | Same snapshot on .19 after `vibe --setup` there | same account fingerprint on both hosts |
| A5 | `fake_acp` + tests for gate rejections: plan `api`, scope `workspace`, budget absent, status `unauthorized`, usage ≥ reserve, `paygEnabled:true` | tests green offline |
| A6 | Reproduce #1704 without prompts: two `vibe-acp` on the same VIBE_HOME, different model picks, read back | result written in `spec/notes.md` |
| A7 | Token persistence on .19: reboot LXC, snapshot again; repeat after 24 h and 7 days | snapshots OK without re-login |
| A8 | `phase0/workload.jsonl`: 20 short assistant turns + 5 turns needing one tool, fixed model (pick from catalogue, e.g. the DeepSeek or Mistral default) | committed |

### 0b. Calibration (billable, needs "OK billable")

| # | Task | Done when |
|---|---|---|
| B1 | Snapshot → run workload with `vibe` CLI → snapshot at +0, +15 min, +1 h, +24 h | we know reporting delay and % granularity; per-arm size set to move Vibe % by ≥ 2 points |

### 0c. Billing attribution (billable; one arm at a time, snapshots before/after, wait the delay found in B1)

| Arm | Host | How | Expected |
|---|---|---|---|
| 1 | .48 | `vibe` interactive (control) | Vibe % up |
| 2 | .48 | `vibe -p` | Vibe % up |
| 3 | .48 | `phase0/acp_driver.py --billable` (clientInfo = real name) | Vibe % up |
| 4 | .48 | OpenCode + PVLPM 0.4.1 | Vibe % up |
| 5 | .19 | Hermes `vibe-test` profile + provider prototype (minimal: one turn per completion, no bridge) | Vibe % up |
| 7 | .48 | one direct API call with the Vibe key (negative control) | 402 or API usage, Vibe % flat |

Pass: arms 1–5 raise Vibe %, API usage and PAYG flat, no 402. Fail on arm 5 → stop and redesign.

### 0d. Behaviour (billable, small)

| # | Check | Pass |
|---|---|---|
| D1 | Generated agent profile: `instructions` reach the model; `enabled_tools` really limits tools | model states the instruction marker; disallowed tool never called |
| D2 | Mode `ask` + ACP fs/terminal capabilities: permission requests arrive, file/shell go through the client | every native action visible to the client |
| D3 | Text bridge reliability on memory/todo, 100 turns | missed or invented calls ≤ 2% |
| D4 | MCP tool passed in `session/new` (#1692): used at all, latency | documented |
| D5 | Latency and token overhead vs same prompt via direct API (on the API allowance, a few calls) | ≤ 2× latency, ≤ 1.5× tokens |

### GO / NO-GO

Decide against the kill criteria in the report (section 24). If GO → Phase 1: `hermes_plugin` MVP + Hermes ACPClient PRs (process group, env hook, strict model, usage).

## Open points for Fabio

- Approve each billable step explicitly.
- Write to Mistral support (text to draft in A-phase): does stock vibe-acp driven by a personal assistant, including scheduled turns, count toward the Vibe allowance?
