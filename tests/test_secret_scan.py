"""Offline tests for scripts/secret-scan.sh: it must fail on a planted secret.

Every token is built at run time so this file never matches the scanner itself.
No network, no binary beyond git: each case runs the script inside a throwaway
repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCANNER = ROOT / "scripts" / "secret-scan.sh"


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *args: subprocess.run(  # noqa: E731
        ["git", *args], cwd=repo, text=True, capture_output=True, check=True
    )
    run("init", "-q")
    run("config", "user.email", "scan@example.invalid")
    run("config", "user.name", "scan")
    (repo / "README.md").write_text("clean\n", encoding="utf-8")
    run("add", "README.md")
    run("commit", "-qm", "clean tree")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "secret-scan.sh").write_text(SCANNER.read_text(encoding="utf-8"), encoding="utf-8")
    return repo


def _scan(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo / "scripts" / "secret-scan.sh")],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
        timeout=120,
    )


def test_a_clean_repository_passes(tmp_path):
    result = _scan(_repo(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


# (label, line that must trip the scanner) — every value is fake and assembled here.
PLANTED = [
    ("bearer", "Authorization: Bearer " + "A" * 24),
    ("mistral-env", "MISTRAL_API_KEY" + "=" + "B" * 24),
    ("oidc-token", '{"access_token": "' + "C" * 24 + '"}'),
    ("openai", "key = " + "sk-" + "D" * 24),
    ("github", "token " + "gh" + "p_" + "E" * 24),
    ("slack", "hook " + "xox" + "b-" + "F" * 20),
    ("google", "AIza" + "G" * 32),
    ("jwt", "ey" + "J" + "H" * 20 + "." + "I" * 20 + ".signature"),
    ("private-key", "-----BEGIN " + "RSA PRIVATE KEY" + "-----"),
]


@pytest.mark.parametrize(("label", "line"), PLANTED, ids=[case[0] for case in PLANTED])
def test_a_planted_secret_is_caught(tmp_path, label, line):
    repo = _repo(tmp_path)
    (repo / f"leak-{label}.txt").write_text(line + "\n", encoding="utf-8")

    result = _scan(repo)

    assert result.returncode == 1, f"{label} was not caught: {result.stdout}{result.stderr}"
    assert "possible secret found" in result.stderr


def test_an_uncommitted_file_is_caught(tmp_path):
    """The scan runs before `git add`, so untracked files have to be covered."""
    repo = _repo(tmp_path)
    (repo / "notes.md").write_text("Authorization: Bearer " + "J" * 24 + "\n", encoding="utf-8")
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, text=True, capture_output=True, check=True
    ).stdout
    assert "?? notes.md" in status.splitlines()

    result = _scan(repo)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "notes.md" in result.stdout


def test_an_ignored_path_is_not_a_finding(tmp_path):
    """A gitignored raw-capture path must not be scanned (evidence stays local)."""
    repo = _repo(tmp_path)
    (repo / ".gitignore").write_text("raw/\n", encoding="utf-8")
    (repo / "raw").mkdir()
    (repo / "raw" / "capture.json").write_text("Authorization: Bearer " + "K" * 24 + "\n", encoding="utf-8")

    result = _scan(repo)

    assert result.returncode == 0, result.stdout + result.stderr


def test_this_repository_is_clean():
    result = subprocess.run(
        ["bash", str(SCANNER)], cwd=ROOT, text=True, capture_output=True, check=False, timeout=120
    )
    assert result.returncode == 0, result.stdout + result.stderr
