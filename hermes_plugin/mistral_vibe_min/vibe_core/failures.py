"""Failure classification for Vibe turn/probe errors (adopted from argo, survey §4.10).

Pure string mapping, stdlib only. Not yet wired into a caller: the M3 turn
client will classify ACP/probe failures with this instead of surfacing raw
stack traces (e.g. a 403 is not proof of an expired login, a 429 is not
proof of exhausted billing). Categories are deliberately coarse.
"""

from __future__ import annotations

CATEGORIES = (
    "credential_bootstrap",
    "auth_failed",
    "credits_exhausted",
    "model_unavailable",
    "version_unsupported",
    "account_changed",
    "timeout",
    "unknown",
)


def classify_failure(message: str) -> str:
    """Map a failure message to one coarse category (see CATEGORIES)."""
    text = (message or "").lower()
    if "unsupported" in text and "version" in text:
        return "version_unsupported"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if "account_changed" in text or "already bound to another account" in text:
        return "account_changed"
    if "402" in text or "credits exhausted" in text or "insufficient credit" in text:
        return "credits_exhausted"
    if "not signed in" in text or "no vibe sign-in" in text or "run: vibe --setup" in text:
        return "credential_bootstrap"
    if "invalid api key" in text or "unauthorized" in text or " 401" in text or text.startswith("401"):
        return "auth_failed"
    if "model" in text and ("not found" in text or "unavailable" in text or "unknown" in text):
        return "model_unavailable"
    return "unknown"
