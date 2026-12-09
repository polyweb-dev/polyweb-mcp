"""Upgrade date-range provider budgets (0006 -> 0007) on real SQLite rows."""

import sqlite3
from pathlib import Path

from alembic import command

from polyweb.persistence import database_migrations as migrations


def test_provider_budget_period_upgrade_converts_grants_and_binds_admissions(
    tmp_path: Path,
) -> None:
    path = tmp_path / "budget-period.db"
    command.upgrade(migrations._config(path), "0006_keyless_credentials")
    with sqlite3.connect(path) as db:
        # Two overlapping/same-month grants for tavily/search force the window merge branch;
        # a fetch grant in the same month populates fetch_crd_text on the same budget config;
        # an exa grant in February exercises non-31-day month end calculation and default 0 fetch.
        db.executemany(
            "INSERT INTO provider_crd_grants "
            "(provider, operation, auth_mode, period_start, period_end, "
            "granted_crd_text, consumed_crd_text, reserved_crd_text, version) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "tavily",
                    "search",
                    "keyed",
                    "2026-04-01",
                    "2026-04-15",
                    "100",
                    "12.5",
                    "3.25",
                    1,
                ),
                (
                    "tavily",
                    "search",
                    "keyed",
                    "2026-04-16",
                    "2026-04-30",
                    "250",
                    "7.5",
                    "1.75",
                    2,
                ),
                (
                    "tavily",
                    "fetch",
                    "keyed",
                    "2026-04-10",
                    "2026-04-25",
                    "50",
                    "4",
                    "1",
                    3,
                ),
                (
                    "exa",
                    "search",
                    "keyed",
                    "2026-02-05",
                    "2026-02-20",
                    "80",
                    "10",
                    "0",
                    1,
                ),
            ],
        )
        db.executemany(
            "INSERT INTO provider_limit_admissions "
            "(attempt_id, provider, operation, auth_mode, pool_id, reserved_crd_text, "
            "reserved_native_text, state, created_at, expires_at, rate_reservations_json, "
            "local_only, actor_type, actor_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    "adm-in-window",
                    "tavily",
                    "search",
                    "keyed",
                    "tavily:keyed:credits",
                    "1",
                    "1",
                    "reserved",
                    "2026-04-10T10:00:00+00:00",
                    "2026-04-10T10:05:00+00:00",
                    None,
                    0,
                    "human",
                    "00000000-0000-0000-0000-000000000001",
                ),
                (
                    "adm-out-of-window",
                    "tavily",
                    "search",
                    "keyed",
                    "tavily:keyed:credits",
                    "1",
                    "1",
                    "reserved",
                    "2026-03-10T10:00:00+00:00",
                    "2026-03-10T10:05:00+00:00",
                    None,
                    0,
                    "human",
                    "00000000-0000-0000-0000-000000000001",
                ),
            ],
        )

    command.upgrade(migrations._config(path), "0007_provider_budget_period")

    with sqlite3.connect(path) as db:
        budgets = db.execute(
            "SELECT provider, auth_mode, period, search_crd_text, fetch_crd_text, version "
            "FROM provider_budgets ORDER BY provider"
        ).fetchall()
        assert budgets == [
            ("exa", "keyed", "month", "80", "0", 1),
            ("tavily", "keyed", "month", "250", "50", 3),
        ]

        grants = db.execute(
            "SELECT provider, operation, auth_mode, period_start, period_end, "
            "granted_crd_text, consumed_crd_text, reserved_crd_text, version "
            "FROM provider_crd_grants ORDER BY provider, operation"
        ).fetchall()
        assert grants == [
            ("exa", "search", "keyed", "2026-02-01", "2026-02-28", "80", "10", "0", 1),
            ("tavily", "fetch", "keyed", "2026-04-01", "2026-04-30", "50", "4", "1", 3),
            ("tavily", "search", "keyed", "2026-04-01", "2026-04-30", "250", "20.0", "5.00", 2),
        ]

        admissions = db.execute(
            "SELECT attempt_id, grant_window_start FROM provider_limit_admissions "
            "ORDER BY attempt_id"
        ).fetchall()
        assert admissions == [
            ("adm-in-window", "2026-04-01"),
            ("adm-out-of-window", None),
        ]
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
