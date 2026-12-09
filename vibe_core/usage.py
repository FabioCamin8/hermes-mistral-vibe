"""Pure mapping from a Vibe `_account/read` result to a usage snapshot (M2).

Stdlib only, no hermes/vibe imports.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

PROVIDER = "mistral-vibe-subscription"
SOURCE = "vibe-acp"


@dataclass(frozen=True)
class UsageWindow:
    label: str
    used_percent: float | None
    reset_at: datetime | None
    scope: str = "account"


@dataclass(frozen=True)
class UsageSnapshot:
    provider: str
    source: str
    plan: str | None
    identity_fp: str | None
    windows: tuple[UsageWindow, ...]
    unavailable_reason: str | None


def _plan_name(account: dict) -> str | None:
    plan = account.get("plan")
    if not isinstance(plan, dict):
        return None
    for key in ("title", "kind"):
        value = plan.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _used_percent(budget: dict) -> float | None:
    usage = budget.get("usagePercentage")
    if isinstance(usage, bool) or not isinstance(usage, (int, float)):
        return None
    try:
        value = float(usage)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _reset_at(budget: dict) -> datetime | None:
    raw = budget.get("resetAt")
    if not isinstance(raw, str) or not raw:
        return None
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def account_to_snapshot(account: dict | None, identity_fp: str | None) -> UsageSnapshot:
    """Map an `_account/read` result (or its JSON-RPC envelope) to a snapshot.

    Missing account/budget means unavailable (no windows); a present budget
    always yields the single "Vibe subscription" window, with unparseable
    usage/reset values mapped to None rather than dropping the window.
    """
    fingerprint = identity_fp if isinstance(identity_fp, str) and identity_fp else None
    if isinstance(account, dict) and "budget" not in account and isinstance(account.get("result"), dict):
        account = account["result"]
    if not isinstance(account, dict):
        return UsageSnapshot(PROVIDER, SOURCE, None, fingerprint, (), "account_unavailable")
    plan = _plan_name(account)
    budget = account.get("budget")
    if not isinstance(budget, dict):
        return UsageSnapshot(PROVIDER, SOURCE, plan, fingerprint, (), "budget_unavailable")
    window = UsageWindow("Vibe subscription", _used_percent(budget), _reset_at(budget))
    return UsageSnapshot(PROVIDER, SOURCE, plan, fingerprint, (window,), None)
