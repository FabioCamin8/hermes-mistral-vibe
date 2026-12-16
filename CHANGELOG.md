# Changelog

Notable changes, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- A warning in `hmv-persist.log` (`vibe_mcp_unavailable`) when Vibe's own
  interpreter cannot import `cryptography.exceptions`: Vibe then drops every MCP
  server, the Hermes tool bridge included, while its turns still run.
- Hermes records Vibe turns as included in the subscription
  (`subscription_included`) instead of an unknown cost. When Vibe prices the
  model, its list price is kept in the cost notes and in the log (`cost_usd`).
- `resume_failed` in the log says why a saved session could not be resumed
  (`cause`: `busy` when another `vibe-acp` process has it open, `not_found`, or
  `other`) before the turn falls back to the full history.

### Changed

- `vibe_core` lives inside the plugin directory, so Hermes' plugin installer
  (`hermes plugins install …#hermes_plugin/mistral_vibe_min`) installs a complete
  plugin. The plugin README and a copy of the licence moved there too.

## [0.5.0] — 2026-12-14

### Added

- Vibe's own context window (400K for DeepSeek V4.1 Flash) is reported to Hermes
  and kept across gateway restarts.
- An interrupted turn is stopped with ACP `session/cancel`; the process stays
  warm.
- `create(stream=True)` streams text and reasoning while the turn runs (Hermes
  does not stream `acp://` providers yet).
- Tool-call progress metadata (kind, name, status, duration) in the log.
- After a gateway restart a conversation resumes its saved Vibe session
  (`session/resume`) and sends only the new messages.

### Changed

- Renamed to Mistral Vibe ACP: plugin and provider `mistral-vibe-acp`.
- Settings live in the profile's `config.yaml`
  (`plugins.entries.mistral-vibe-acp.settings`); the plugin no longer reads
  `.env` files.
- The plugin uses its own ACP client instead of overriding private methods of
  Hermes' `ACPClient`.

## [0.4.0] — 2026-12-14

### Changed

- Faster persistent sessions: a private bytecode cache for `vibe-acp`,
  auxiliary calls on the warm spare, a cached `/usage`, and a pool that serves
  concurrent conversations.

## [0.3.0] — 2026-12-14

### Added

- Persistent sessions (opt-in): one warm `vibe-acp` session per Hermes
  conversation, sending only the new messages each turn, with a pre-warmed
  spare for new conversations.
