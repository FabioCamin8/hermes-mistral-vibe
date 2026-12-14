# Security policy

This plugin lets a Hermes profile run on your own Mistral Vibe subscription
through the stock `vibe-acp` binary. This page says, in plain language, what
protects the account, what does not, and how to report a problem.

## Your credential is a bearer token — treat the home directory as the secret

After sign-in, Vibe stores your credential inside a private, per-Hermes-profile
home (by default `<profile home>/vibe-home`, overridable with an absolute
`vibe_home` plugin setting), using the file token store (`VIBE_TOKEN_STORE=file`, file
mode `0600`).

- Anyone who can read that file has your credential. A `0600` file protects it
  from other users on the machine, not from a compromised host or from the
  same user running malicious code.
- Never copy, commit, sync, or share that directory, and never point two
  people at one sign-in. One person, one account, one seat (see the plugin
  README). If the file may have leaked, sign in again / rotate per Mistral's
  account controls and assume the old value is burned.
- Do not set `MISTRAL_API_KEY` for this plugin: it changes which credential
  Vibe uses and is not needed.

## The gate refuses; it is not a spending ceiling

Before a turn, the plugin checks the signed-in account (identity binding,
plan, scope, pay-as-you-go state, version) and **refuses to run** when a check
fails. That refusal is a safety gate, not a budget: it does not cap how much
allowance a permitted turn consumes.

The real money controls stay in your Mistral console, and you should set them
regardless of this plugin:

- keep **PAYG (pay-as-you-go) off**, and
- set explicit **spending limits** for both allowances.

If those are set, spend beyond your included allowance hits the console
limit instead of becoming a metered bill — but note the locally read
pay-as-you-go state is formally unverified (the client coerces "unknown"
to `false`), so the console settings are the only real money control.

With persistent sessions (`persist: true`) the account is read when the
session opens and the decision is re-checked before every prompt; a cached
decision is never older than five minutes (a background pass refreshes idle
sessions every four). A refusal closes the session before anything is sent.
`/usage` then shows the account as read by a warm session, at most five
minutes old.

## Honest identity, no spoofing

The plugin identifies itself as `hermes-mistral-vibe` and uses the unmodified
Vibe binary. It never imitates Vibe's client identity, telemetry, or billing
metadata to select an allowance. During the security review we found evidence
that the allowance follows the credential rather than any client-written
field; that finding was
**not** exploited or tested as a bypass. We do not claim the stored
credential is unusable outside Vibe — that is unproven (see below).

## Enforcement inside a turn

The plugin installs a Vibe agent profile with Vibe's built-in tools disabled
(including `cron`) and strict hooks; those hooks are the enforcement
substrate, and permission answers default to deny (fail-closed). Hermes tools
reach the model only through the measured MCP bridge (four tools), not by
letting Vibe call Hermes tools directly. The child process runs with an
environment allowlist (no ambient secrets are passed through) and in its own
process group, so teardown only ever kills our own child.

## Residual risks we know about

- **ACP overhead.** Driving Vibe over ACP costs far more latency and tokens
  per turn than a direct API call (we measured roughly 24× latency and
  ~390× tokens on one account). Those are subscription tokens, but they are
  your allowance.
- **Session working directory.** On the fallback path (when `vibe_core` is
  not importable, e.g. a plugin copied without the vendored `vibe_core/`),
  turns use Hermes' session cwd rather than a private empty directory.
- **Bridge subprocess state.** The tool bridge runs as a subprocess; its todo
  state is private to that subprocess and is not yet the live Hermes agent's
  todo state (memory writes land on disk and reload next turn).
- **Concurrency is per-process (G13).** Two plugin processes sharing one
  account can still race; the limit is not a cross-process lock.
- **Long-lived processes (persistent sessions).** With `persist: true` each
  open conversation keeps a signed-in `vibe-acp` process (about 250 MB) for
  up to `persist_idle_s` (default 600 s) of inactivity, plus one
  pre-warmed spare; `persist_max_sessions` (default 3) caps them. A hard
  kill of the Hermes process (SIGKILL) can leave them running until their
  stdin closes. Vibe 3.2.3 harness tools that cannot be disabled
  (`run_typescript`, `search_tool_functions`) stay visible to the model;
  calls they make are still subject to the strict `pre_tool` hook.
- **Bytecode cache.** `vibe-acp` gets `PYTHONPYCACHEPREFIX` pointing at a
  cache owned by the Hermes user (mode 0700); the plugin skips it when the
  directory is not owned by that user or is group/world-writable, since
  anyone who can write there could plant code Vibe would run.
- **Credential shape is unproven.** For api-key sign-ins the stored value is
  the wire bearer; whether it is accepted off-harness is an open question for
  Mistral. File permissions and host hygiene are the controls you have today.

Residual risks are listed above; unknown policy questions are tracked with the maintainer.

## Reporting a vulnerability

Please do not open a public issue with exploit details or any credential
material. Open a private issue in this repository, or contact the maintainer
privately through the repository, describing the impact and a safe
reproduction. Never include tokens, `VIBE_HOME` contents, or personal account
identifiers in a report.
