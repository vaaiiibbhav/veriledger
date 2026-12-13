"""The evaluation against the real rules, on a few of its own cases, and the guards on
what it writes to eval/runs/."""

from pathlib import Path
from typing import Any

import pytest
import risk_eval
from alembic.script import ScriptDirectory
from sqlalchemy import URL, Engine

from veriledger.risk import model


@pytest.fixture
def evaluation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, app_test_url: URL, admin_test_url: URL
) -> Path:
    """main() on a clean tree at a made-up commit, writing to a scratch folder, with the
    cases replaced by a stub: only its guards run for real."""
    for name, url in (
        ("VERILEDGER_DATABASE_URL", app_test_url),
        ("VERILEDGER_MIGRATIONS_DATABASE_URL", admin_test_url),
    ):
        monkeypatch.setenv(name, url.render_as_string(hide_password=False))
    answers = {("status", "--porcelain"): "", ("rev-parse", "HEAD"): "c0ffee" + "0" * 34}
    monkeypatch.setattr(risk_eval, "_git", lambda *args: answers[args])
    monkeypatch.setattr(risk_eval, "RUNS", tmp_path)
    monkeypatch.setattr(risk_eval, "run_cases", lambda *args: {"rules": {}})
    return tmp_path


def test_it_writes_nothing_from_a_tree_with_changes(
    evaluation: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run names the commit it measured, which says nothing of uncommitted code."""
    monkeypatch.setattr(risk_eval, "_git", lambda *args: " M src/veriledger/risk/engine.py")
    assert risk_eval.main(["--seed", "7"]) == 1
    assert "commit first" in capsys.readouterr().err
    assert list(evaluation.iterdir()) == []


def test_it_never_overwrites_a_run(evaluation: Path) -> None:
    kept = evaluation / "risk-seed7-c0ffee0.json"
    kept.write_text("an earlier run\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        risk_eval.main(["--seed", "7"])
    assert kept.read_text(encoding="utf-8") == "an earlier run\n"


def test_it_refuses_a_database_at_another_revision(
    evaluation: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class Elsewhere:
        def get_current_head(self) -> str:
            return "9999"

    def from_config(*args: Any) -> Elsewhere:
        return Elsewhere()

    monkeypatch.setattr(ScriptDirectory, "from_config", from_config)
    assert risk_eval.main(["--seed", "7"]) == 1
    assert "not 9999" in capsys.readouterr().err
    assert list(evaluation.iterdir()) == []


def test_it_plants_the_cases_and_reports_what_the_rules_made_of_them(
    admin_engine: Engine, app_engine: Engine
) -> None:
    wanted = ("double submission", "amount one paisa off", "takeover burst", "four in an hour")
    cases = [next(c for c in risk_eval.generate(5) if c.kind == kind) for kind in wanted]

    report = risk_eval.run_cases(admin_engine, app_engine, cases)

    duplicate = report["rules"]["DUPLICATE_PAYOUT"]
    velocity = report["rules"]["VELOCITY_SPIKE"]
    assert (duplicate["tp"], duplicate["fp"], duplicate["fn"]) == (1, 0, 0)
    assert (velocity["tp"], velocity["fp"], velocity["fn"]) == (1, 0, 0)
    assert duplicate["params"] == {"window_seconds": 600}
    assert report["dataset"]["accounts"] == 4
    assert report["dataset"]["payouts"] == sum(len(case.payouts) for case in cases)
    assert [row["kind"] for row in report["cases"]] == list(wanted)
    assert report["model"] is None  # too few payouts to train on, as in the risk worker


def test_the_model_is_trained_on_the_planted_payouts_and_scored_on_them(
    admin_engine: Engine, app_engine: Engine
) -> None:
    wanted = ("burst on a busy account", "burst on a busy account", "double submission")
    planted = risk_eval.generate(5)
    cases = [c for c in planted if c.kind == wanted[0]][:2]
    cases.append(next(c for c in planted if c.kind == wanted[2]))

    report = risk_eval.run_cases(admin_engine, app_engine, cases)

    found = report["model"]
    payouts = report["dataset"]["payouts"]
    assert found["training_rows"] == payouts >= model.MIN_TRAINING_ROWS
    # Flagged above the 99th percentile of the scores it was trained on.
    assert 1 <= found["flagged_payouts"] <= payouts // 50
    assert found["against_planted_repeats"]["positives"] == 1
    assert found["against_planted_spikes"]["positives"] == 2
    overlap = found["overlap"]
    assert overlap["model_and_a_rule"] + overlap["model_only"] == found["flagged_payouts"]
    by_kind = sum(row["payouts_flagged_by_model"] for row in report["cases"])
    assert by_kind == found["flagged_payouts"]
