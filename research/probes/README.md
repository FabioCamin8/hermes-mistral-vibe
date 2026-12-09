# Offline probes used in the 2026-12-08 review

- `acp_probe.py <path-to-vibe-acp>` — non-billable handshake (initialize, session/new, _identity/_account read, bad model, _auth/status) in a throwaway VIBE_HOME. Never sends `session/prompt`.
- `coldstart.py <path-to-vibe-acp>` — time to `initialize` reply and parent RSS, 3 runs.
- `morez_checks.py <MorezMartin __init__.py>` — reproduces the substring-approval and process-group findings.

Run with `python3 -I`. They strip `MISTRAL_*`/`VIBE_*` from the environment; on an authenticated host `acp_probe.py` uses a temp VIBE_HOME, so it stays signed out by design.
