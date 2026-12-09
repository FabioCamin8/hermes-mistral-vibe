# CLAUDE.md — hermes-mistral-vibe

Project: a Hermes Agent model-provider that uses the Mistral Vibe subscription through the stock `vibe-acp` binary. We are in **Phase 0** (validation).

Start with `docs/HANDOFF-2026-12-09.md` (state, numbers, rules, open work, traps), then `docs/FINDINGS-2026-12-09.md`: what is established, what is still open, who owns each item, and what not to do (identity or billing-metadata imitation). Then `PLAN.md`, `docs/DECISIONS.md`, `spec/`, `docs/POLICY-NOTES.md`, and the `docs/REVIEW.md` sections a task needs. Do not reread the whole review each session, and do not re-derive the measurement method: `phase0/RESULTS.md` and the findings file say how the numbers were taken and where they are contaminated.

## Hosts

- `192.168.1.48` — this host (agent LXC): Claude Code, OpenCode, Vibe CLI (authenticated as the current user). Development happens here.
- `192.168.1.19` — Hermes LXC. Hermes runs as user `hermes`. Vibe is installed shared under `/opt/mistral-vibe` by `scripts/install-vibe-shared.sh` and authenticated per user.

## Hard rules

1. **No billable call without Fabio's explicit "OK billable" in the current session.** Billable = anything that sends a prompt to a model: `vibe` (interactive or `-p`), ACP `session/prompt`, OpenCode with a `vibe-agent` model, Hermes using the vibe provider, any direct Mistral API call. Non-billable and allowed: `vibe --version`, ACP `initialize`, `session/new`, `session/set_config_option`, `session/close`, `_auth/status`, `_identity/read`, `_account/read`.
2. Never print, copy, commit or paste anything from a `VIBE_HOME` (`~/.vibe` by default): tokens, `.env`, keys. Redact `Authorization`, keys, emails, user/org/workspace ids in any fixture or log (replace with stable hashes).
3. No `MISTRAL_API_KEY` in any shell, service, `.env` or test used here.
4. Do not modify Mistral Vibe, opencode-vibe-agent (PVLPM) or Hermes core. On `.19`, do not change the main Hermes profile; use a profile named `vibe-test`.
5. Pins: `mistral-vibe==3.2.1`, `opencode-vibe-agent` unpinned (latest; record the version used per arm — Fabio 2026-12-08). Record the Hermes version found on `.19`.
6. Never spoof client identity, telemetry or request metadata. ACP `clientInfo` = `{"name":"hermes-mistral-vibe","version":<repo version>}` (or the real host name for arms that use another client).
7. Always set the Vibe model explicitly per session (`session/set_config_option` model) — the CLI, OpenCode and our client share `~/.vibe/config.toml` (vibe#1704).

## Working conventions

- Report status as **implemented / verified / blocked**, with the command that proves it.
- Commit coherently, small commits; run `scripts/secret-scan.sh` before every push; push from this canonical repo; finish with `HEAD == origin/main` and a clean worktree.
- Python 3.11+, stdlib first; `ruff` + `pytest`. Run Python that touches untrusted downloads with `-I`.
- Write results of every Phase 0 step into `phase0/RESULTS.md` (table: step, date, host, outcome, evidence path).
