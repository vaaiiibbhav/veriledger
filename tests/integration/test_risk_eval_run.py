"""The evaluation against the real rules, on a few of its own cases."""

import risk_eval
from sqlalchemy import Engine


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
