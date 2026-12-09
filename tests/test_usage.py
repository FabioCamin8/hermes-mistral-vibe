from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path

import pytest

from vibe_core.usage import UsageWindow, account_to_snapshot

FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "spec" / "account_read.json"


def _fixture_account() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["result"]


def test_real_fixture_maps_to_single_account_window():
    snapshot = account_to_snapshot(_fixture_account(), "fp-123")
    assert snapshot.provider == "mistral-vibe-subscription"
    assert snapshot.source == "vibe-acp"
    assert snapshot.plan == "Student"
    assert snapshot.identity_fp == "fp-123"
    assert snapshot.unavailable_reason is None
    (window,) = snapshot.windows
    assert window.label == "Vibe subscription"
    assert window.scope == "account"
    assert window.used_percent == pytest.approx(0.05285735466666667)
    assert window.reset_at == datetime(2027, 1, 1, tzinfo=UTC)


def test_jsonrpc_envelope_is_unwrapped():
    envelope = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert account_to_snapshot(envelope, None).windows[0].used_percent == pytest.approx(
        0.05285735466666667
    )


@pytest.mark.parametrize("account", [None, "x", 42, []])
def test_missing_or_non_dict_account_is_unavailable(account):
    snapshot = account_to_snapshot(account, "fp-123")  # type: ignore[arg-type]
    assert snapshot.unavailable_reason == "account_unavailable"
    assert snapshot.windows == ()
    assert snapshot.plan is None
    assert snapshot.identity_fp == "fp-123"
    assert snapshot.provider == "mistral-vibe-subscription"
    assert snapshot.source == "vibe-acp"


@pytest.mark.parametrize("budget", [None, "x", []])
def test_absent_or_non_dict_budget_is_unavailable(budget):
    account = {"plan": {"kind": "chat", "title": "Student"}, "budget": budget}
    snapshot = account_to_snapshot(account, None)
    assert snapshot.unavailable_reason == "budget_unavailable"
    assert snapshot.windows == ()
    assert snapshot.plan == "Student"


def test_budget_key_absent_is_unavailable():
    snapshot = account_to_snapshot({"plan": {"kind": "chat", "title": "Student"}}, None)
    assert snapshot.unavailable_reason == "budget_unavailable"
    assert snapshot.windows == ()


def test_invalid_reset_at_maps_to_none_window_kept():
    account = _fixture_account()
    account["budget"]["resetAt"] = "not-a-date"
    snapshot = account_to_snapshot(account, None)
    assert snapshot.unavailable_reason is None
    (window,) = snapshot.windows
    assert window.reset_at is None
    assert window.used_percent == pytest.approx(0.05285735466666667)


def test_bool_usage_is_not_a_valid_percent():
    account = _fixture_account()
    account["budget"]["usagePercentage"] = True
    (window,) = account_to_snapshot(account, None).windows
    assert window.used_percent is None


@pytest.mark.parametrize("usage,expected", [(20, 20.0), ("20", None), (None, None)])
def test_usage_coercion(usage, expected):
    account = {"plan": {"title": "Student"}, "budget": {"usagePercentage": usage}}
    (window,) = account_to_snapshot(account, None).windows
    assert window.used_percent == expected


def test_plan_falls_back_to_kind():
    account = {"plan": {"kind": "chat"}, "budget": {"usagePercentage": 1.0}}
    assert account_to_snapshot(account, None).plan == "chat"
    account["plan"] = {"kind": "chat", "title": ""}
    assert account_to_snapshot(account, None).plan == "chat"
    account["plan"] = "nope"
    assert account_to_snapshot(account, None).plan is None


def test_snapshot_and_window_are_frozen():
    (window,) = account_to_snapshot(_fixture_account(), None).windows
    with pytest.raises(FrozenInstanceError):
        window.label = "changed"  # type: ignore[misc]
    assert isinstance(window, UsageWindow)
