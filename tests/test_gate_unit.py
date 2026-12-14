from __future__ import annotations

import math

import pytest

from vibe_core.gate import GateConfig, evaluate, identity_fingerprint

IDENTITY = {"id": "user-fake-1", "organization": {"id": "org-fake-1"}}


def account(**changes):
    value = {
        "status": "ready",
        "plan": {"kind": "chat", "title": "Individual"},
        "budget": {"usagePercentage": 20.0, "paygEnabled": False},
    }
    value.update(changes)
    return value


GATE_ROWS = [
    ("G1", None, account(), "identity_missing"),
    ("G2", {"id": "user-fake-2", "organization": {"id": "org-fake-1"}}, account(), "account_changed"),
    ("G3", IDENTITY, account(status="unauthorized"), "account_unauthorized"),
    ("G4", IDENTITY, account(plan={"kind": "api", "title": "API"}), "plan_api"),
    (
        "G4",
        IDENTITY,
        account(plan={"kind": "mistral_code", "title": "Mistral Code"}),
        "plan_mistral_code",
    ),
    ("G5", IDENTITY, account(plan={"kind": "chat", "title": "Team"}), "team_unsupported"),
    (
        "G6",
        IDENTITY,
        account(apiKey={"preview": "fake…", "scope": "workspace"}),
        "key_scope_workspace",
    ),
    ("G7", IDENTITY, account(budget=None), "budget_unreadable"),
    (
        "G8",
        IDENTITY,
        account(budget={"usagePercentage": "unknown", "paygEnabled": False}),
        "budget_malformed",
    ),
    (
        "G9",
        IDENTITY,
        account(budget={"usagePercentage": 20.0, "paygEnabled": True}),
        "payg_enabled",
    ),
    (
        "G11",
        IDENTITY,
        account(budget={"usagePercentage": 95.0, "paygEnabled": False}),
        "reserve_reached",
    ),
]


@pytest.mark.parametrize(("row", "identity", "value", "reason"), GATE_ROWS)
def test_gate_refusal_rows(row, identity, value, reason):
    del row
    stored = identity_fingerprint(IDENTITY)
    decision = evaluate(identity, value, stored_fingerprint=stored)
    assert not decision.allow
    assert decision.reason == reason


def test_g2_first_run_binds_identity_and_allows():
    decision = evaluate(IDENTITY, account(), stored_fingerprint=None)
    assert decision.allow
    assert decision.fingerprint == identity_fingerprint(IDENTITY)


@pytest.mark.parametrize(
    "usage",
    [
        True,
        False,
        float("nan"),
        float("inf"),
        -math.inf,
        "95",
        None,
    ],
)
def test_g8_rejects_non_finite_non_number_or_boolean_usage(usage):
    value = account(budget={"usagePercentage": usage, "paygEnabled": False})
    assert evaluate(IDENTITY, value, stored_fingerprint=None).reason == "budget_malformed"


def test_payg_modes_and_false_is_unverified():
    enabled = account(budget={"usagePercentage": 20, "paygEnabled": True})
    refused = evaluate(IDENTITY, enabled, stored_fingerprint=None)
    assert refused.reason == "payg_enabled" and refused.payg_state == "enabled"
    allowed = evaluate(
        IDENTITY,
        enabled,
        stored_fingerprint=None,
        config=GateConfig(billing_mode="allow_payg"),
    )
    assert allowed.allow and allowed.payg_state == "enabled"

    disabled = account(budget={"usagePercentage": 20, "paygEnabled": False})
    unverified = evaluate(
        IDENTITY, disabled, stored_fingerprint=None, config=GateConfig(billing_mode="allow_payg")
    )
    assert unverified.allow and unverified.payg_state == "unverified"


@pytest.mark.parametrize("api_key", [None, {"scope": "vibe"}])
def test_g6_allows_missing_or_vibe_scoped_key(api_key):
    assert evaluate(IDENTITY, account(apiKey=api_key), stored_fingerprint=None).allow


def test_unknown_fields_are_ignored():
    identity = {**IDENTITY, "futureIdentityField": {"ignored": True}}
    value = account(
        futureAccountField="ignored",
        plan={"kind": "chat", "title": "Individual", "futurePlanField": 1},
        budget={"usagePercentage": 20, "paygEnabled": False, "futureBudgetField": "ignored"},
    )
    assert evaluate(identity, value, stored_fingerprint=None).allow


def test_identity_fingerprint_requires_user_id():
    assert identity_fingerprint({"organization": {"id": "org-fake-1"}}) is None
