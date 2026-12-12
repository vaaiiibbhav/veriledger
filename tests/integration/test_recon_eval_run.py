"""The reconciliation evaluation, run for real on a few cases of each kind, and the guard
on what it writes to eval/runs/."""

from pathlib import Path

import pytest
import recon_eval
from sqlalchemy import Engine


def test_every_planted_case_ends_as_expected(
    monkeypatch: pytest.MonkeyPatch, admin_engine: Engine, app_engine: Engine
) -> None:
    monkeypatch.setattr(recon_eval, "CASES", dict.fromkeys(recon_eval.CASES, 3))
    monkeypatch.setattr(recon_eval, "WALLETS", 2)
    report = recon_eval.run_cases(admin_engine, app_engine, recon_eval.generate(7), 7)
    assert [(r["planted"], r["as_expected"]) for r in report["cases"]] == [
        (kind, 3) for kind in recon_eval.CASES
    ]
    assert report["all_as_expected"]
    assert [f["lines"] for f in report["dataset"]["files"]] == [3 * 7 + 3, 3]


def test_it_writes_nothing_from_a_tree_with_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(recon_eval, "_git", lambda *args: " M src/veriledger/x.py")
    monkeypatch.setattr(recon_eval, "RUNS", tmp_path)
    assert recon_eval.main(["--seed", "7"]) == 1
    assert "commit first" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []
