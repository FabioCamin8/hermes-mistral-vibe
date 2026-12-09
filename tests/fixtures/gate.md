# Account gate — decision table (v0, Vibe 3.2.1)

Evaluated before every turn (and after every turn to refresh the cache). Any row that refuses stops the turn before `session/prompt`. Fail closed: a missing, malformed or unreadable field refuses.

| # | Input | Condition | Result |
|---|---|---|---|
| G1 | `_identity/read` | `id` non-empty string | else REFUSE `identity_missing` |
| G2 | identity fingerprint (sha256 of `id` + `organization.id`) | equals stored fingerprint for this profile (first run stores it) | else REFUSE `account_changed` (operator must reset) |
| G3 | `_account/read.status` | `== "ready"` | else REFUSE `account_<status>` |
| G4 | `plan.kind` | `== "chat"` (Vibe-scoped key or user token) | else REFUSE `plan_<kind>` (`api`, `mistral_code` bill elsewhere) |
| G5 | `plan.title` | `!= "Team"` (v0: personal plans only) | else REFUSE `team_unsupported` |
| G6 | `apiKey` | absent/null, or `scope == "vibe"` | else REFUSE `key_scope_<scope>` |
| G7 | `budget` | present object | else REFUSE `budget_unreadable` (billing read failed/timed out, 403 on `/budget`, or non-chat plan) |
| G8 | `budget.usagePercentage` | finite number | else REFUSE `budget_malformed` |
| G9 | `budget.paygEnabled` | `true` and `billing_mode == subscription_only` | REFUSE `payg_enabled` |
| G10 | `budget.paygEnabled` | `false` | ALLOW but mark `payg_state = "unverified"` (Vibe coerces unknown to false) |
| G11 | `usagePercentage` | `>= reserve_percent` (default 95) | REFUSE `reserve_reached` |
| G12 | cache age | last successful read older than 300 s | re-read; on failure REFUSE `stale` |
| G13 | in-flight turns for this account | `>= max_concurrent` (1 when usage >= 80) | WAIT up to timeout, then REFUSE `busy` |

Never fall back to another provider or to the HTTP API.

Wire shapes: see `vibe-acp-3.2.1.md`. Fixtures captured in Phase 0 (A3) go in `fixtures/`.
