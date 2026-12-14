import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parents[1] / "scripts/bench_tps.py"
_spec = importlib.util.spec_from_file_location("bench_tps", _SCRIPT)
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)


@pytest.mark.parametrize("argv,env", [
    (["--mode", "acp", "--label", "x"], "yes"),  # no --billable
    (["--mode", "acp", "--billable"], "yes"),  # no label
    (["--mode", "acp", "--billable", "--label", "x"], ""),  # no env latch
])
def test_bench_refuses_without_every_billable_latch(monkeypatch, argv, env):
    monkeypatch.setattr(sys, "argv", ["bench_tps.py", *argv])
    monkeypatch.setenv("HMV_OK_BILLABLE", env)
    monkeypatch.setattr(bench, "run_acp", lambda *a: pytest.fail("billable path reached"))
    assert bench.main() == 2


def test_prompt_asks_for_roughly_the_target_length():
    assert "about 375 words" in bench.prompt_for(500)
