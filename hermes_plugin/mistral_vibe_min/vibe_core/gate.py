"""Fail-closed account and concurrency gate for Vibe turns."""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class GateConfig:
    reserve_percent: float = 95.0
    billing_mode: str = "subscription_only"
    max_concurrent: int = 2
    max_concurrent_high_usage: int = 1
    cache_ttl_s: float = 300.0
    busy_timeout_s: float = 30.0


@dataclass(frozen=True)
class GateDecision:
    allow: bool
    reason: str
    payg_state: str
    fingerprint: str | None
    usage_percentage: float | None


def identity_fingerprint(identity: dict) -> str | None:
    """Hash the Vibe identity and optional organization id for profile binding."""
    if not isinstance(identity, dict):
        return None
    user_id = identity.get("id")
    if not isinstance(user_id, str) or not user_id:
        return None
    organization = identity.get("organization")
    if organization is None:
        organization_id = ""
    elif isinstance(organization, dict):
        organization_id = organization.get("id", "")
        if not isinstance(organization_id, str):
            return None
    else:
        return None
    value = f"{user_id}:{organization_id}".encode()
    return hashlib.sha256(value).hexdigest()[:16]


_FINGERPRINT_RE = re.compile(r"[0-9a-f]{16}")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _read_binding(target: Path, *, strict_mode: bool = True) -> str | None:
    """Read a binding file's fingerprint: absent -> None, anything odd -> ValueError.

    Mode/owner are validated on the opened fd (fstat), not just the path, so
    a swapped-in file cannot pass the checks and then differ on read.
    """
    try:
        info = target.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("fingerprint path is not a regular file")
    fd = os.open(target, os.O_RDONLY | _O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as handle:
        opened = os.fstat(handle.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("fingerprint path is not a regular file")
        if strict_mode and stat.S_IMODE(opened.st_mode) & 0o077:
            raise ValueError("fingerprint file is not owner-only")
        if strict_mode and hasattr(os, "getuid") and opened.st_uid != os.getuid():
            raise ValueError("fingerprint file is not owned by this user")
        content = handle.read()
    fingerprint = content.strip()
    if _FINGERPRINT_RE.fullmatch(fingerprint) is None:
        raise ValueError("fingerprint file is malformed")
    return fingerprint


def load_fingerprint(path: str | Path) -> str | None:
    """Return the stored fingerprint at *path*, or None if the file is absent.

    Raise ValueError if the content is malformed, the path is a symlink, or
    the file is not a regular owner-only file owned by this user: a binding
    file must fail closed, never be guessed at.
    """
    return _read_binding(Path(path))


def save_fingerprint(path: str | Path, fingerprint: str) -> None:
    """Publish the first binding at *path* atomically and completely (0600).

    Content is written to a private temp file in the same directory and
    published with link(2): readers only ever see the complete binding or
    none, and a concurrent first bind is never overwritten -- the loser
    either sees the same fingerprint (and just tightens its mode) or raises
    ValueError. An existing different binding is never replaced.
    """
    if not isinstance(fingerprint, str) or _FINGERPRINT_RE.fullmatch(fingerprint) is None:
        raise ValueError("invalid fingerprint")
    target = Path(path)
    if target.is_symlink():
        raise ValueError("fingerprint path is a symlink")
    tmp = target.parent / f".{target.name}.tmp{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(fingerprint + "\n")
        try:
            os.link(tmp, target)
        except FileExistsError:
            # Lenient read here: save's job is to tighten a loose same-binding file.
            existing = _read_binding(target, strict_mode=False)
            if existing != fingerprint:
                raise ValueError("fingerprint already bound to another account") from None
            existing_fd = os.open(target, os.O_WRONLY | _O_NOFOLLOW)
            try:
                os.fchmod(existing_fd, 0o600)
            finally:
                os.close(existing_fd)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _refuse(
    reason: str,
    fingerprint: str | None = None,
    usage_percentage: float | None = None,
    payg_state: str = "n/a",
) -> GateDecision:
    return GateDecision(False, reason, payg_state, fingerprint, usage_percentage)


def evaluate(
    identity: dict | None,
    account: dict | None,
    *,
    stored_fingerprint: str | None,
    config: GateConfig = GateConfig(),
) -> GateDecision:
    """Evaluate G1–G11 without side effects."""
    if not isinstance(identity, dict):
        return _refuse("identity_missing")
    user_id = identity.get("id")
    if not isinstance(user_id, str) or not user_id:
        return _refuse("identity_missing")

    fingerprint = identity_fingerprint(identity)
    if fingerprint is None or (stored_fingerprint is not None and fingerprint != stored_fingerprint):
        return _refuse("account_changed", fingerprint)

    if not isinstance(account, dict):
        return _refuse("account_unavailable", fingerprint)
    status = account.get("status")
    if status != "ready":
        reason = f"account_{status}" if isinstance(status, str) and status else "account_unavailable"
        return _refuse(reason, fingerprint)

    plan = account.get("plan")
    kind = plan.get("kind") if isinstance(plan, dict) else None
    if kind != "chat":
        return _refuse(f"plan_{kind}" if isinstance(kind, str) and kind else "plan_unknown", fingerprint)
    if not isinstance(plan.get("title"), str) or plan["title"] == "Team":
        return _refuse("team_unsupported", fingerprint)

    api_key = account.get("apiKey")
    if api_key is not None:
        scope = api_key.get("scope") if isinstance(api_key, dict) else None
        if scope != "vibe":
            return _refuse(
                f"key_scope_{scope}" if isinstance(scope, str) and scope else "key_scope_unknown",
                fingerprint,
            )

    budget = account.get("budget")
    if not isinstance(budget, dict):
        return _refuse("budget_unreadable", fingerprint)
    usage = budget.get("usagePercentage")
    if isinstance(usage, bool) or not isinstance(usage, (int, float)):
        return _refuse("budget_malformed", fingerprint)
    try:
        usage_percentage = float(usage)
    except OverflowError:
        return _refuse("budget_malformed", fingerprint)
    if not math.isfinite(usage_percentage):
        return _refuse("budget_malformed", fingerprint)

    payg_enabled = budget.get("paygEnabled")
    if payg_enabled is True:
        if config.billing_mode != "allow_payg":
            return _refuse("payg_enabled", fingerprint, usage_percentage, "enabled")
        payg_state = "enabled"
    elif payg_enabled is False:
        payg_state = "unverified"
    else:
        return _refuse("budget_malformed", fingerprint, usage_percentage)

    if usage_percentage >= config.reserve_percent:
        return _refuse("reserve_reached", fingerprint, usage_percentage, payg_state)
    return GateDecision(True, "ok", payg_state, fingerprint, usage_percentage)


class GateRefused(Exception):
    def __init__(self, decision: GateDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


class AccountGate:
    """Cache account reads and limit concurrent turns for one Vibe profile."""

    def __init__(
        self,
        reader: Callable[[], tuple[dict, dict]],
        config: GateConfig = GateConfig(),
        stored_fingerprint: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._reader = reader
        self._config = config
        self._stored_fingerprint = stored_fingerprint
        self._clock = clock
        self._condition = threading.Condition()
        self._identity: dict | None = None
        self._account: dict | None = None
        self._last_success: float | None = None
        self._in_flight = 0

    def check(self) -> GateDecision:
        with self._condition:
            now = self._clock()
            if self._last_success is None or now - self._last_success > self._config.cache_ttl_s:
                try:
                    identity, account = self._reader()
                except Exception:
                    return _refuse("stale", self._stored_fingerprint)
                self._identity, self._account = identity, account
                self._last_success = self._clock()

            decision = evaluate(
                self._identity,
                self._account,
                stored_fingerprint=self._stored_fingerprint,
                config=self._config,
            )
            if self._stored_fingerprint is None and decision.fingerprint is not None:
                self._stored_fingerprint = decision.fingerprint
            return decision

    def cached(self) -> tuple[dict, dict, float] | None:
        """``(identity, account, age_s)`` of the last successful read, or None (no read)."""
        with self._condition:
            if self._last_success is None or self._identity is None or self._account is None:
                return None
            return dict(self._identity), dict(self._account), self._clock() - self._last_success

    @contextmanager
    def turn(self) -> Iterator[GateDecision]:
        decision = self.check()
        if not decision.allow:
            raise GateRefused(decision)
        limit = self._config.max_concurrent
        if decision.usage_percentage is not None and decision.usage_percentage >= 80:
            limit = self._config.max_concurrent_high_usage

        deadline = time.monotonic() + max(0.0, self._config.busy_timeout_s)
        with self._condition:
            while self._in_flight >= limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GateRefused(_refuse("busy", decision.fingerprint, decision.usage_percentage))
                self._condition.wait(remaining)
                decision = self.check()
                if not decision.allow:
                    raise GateRefused(decision)
                limit = self._config.max_concurrent
                if decision.usage_percentage is not None and decision.usage_percentage >= 80:
                    limit = self._config.max_concurrent_high_usage
            self._in_flight += 1
        try:
            yield decision
        finally:
            with self._condition:
                self._in_flight -= 1
                self._last_success = None
                self._condition.notify()
            self.check()
