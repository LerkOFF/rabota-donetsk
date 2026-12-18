"""Часы сайта: подмена времени доходит и до кода, и до SQL выдачи."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from rabota import clock, lifecycle
from rabota.db import connect, save_vacancy
from rabota.models import Vacancy
from rabota.web import queries as q


def _at(moment: datetime) -> None:
    clock.set_source(lambda: moment)


def test_set_source_and_reset_to_real_time():
    _at(datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC))
    assert clock.now() == datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert clock.sql_now() == "2030-01-02T03:04:05"
    clock.set_source(None)
    assert abs(clock.now() - datetime.now(UTC)) < timedelta(seconds=5)


def test_sql_function_is_recomputed_on_every_run():
    conn = connect(":memory:")
    sql = "SELECT site_now() FROM (SELECT 1 UNION ALL SELECT 2)"
    _at(datetime(2026, 1, 1, tzinfo=UTC))
    assert [r[0] for r in conn.execute(sql)] == ["2026-01-01T00:00:00"] * 2
    _at(datetime(2027, 5, 5, 8, 0, tzinfo=UTC))
    assert [r[0] for r in conn.execute(sql)] == ["2027-05-05T08:00:00"] * 2


def test_visibility_and_staleness_follow_site_clock():
    start = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)
    _at(start)
    conn = connect(":memory:")
    vid = save_vacancy(conn, Vacancy(profession="бариста", city="Донецк", published_at=start.isoformat()))
    visible = f"SELECT COUNT(*) FROM vacancies WHERE id = ? AND {q.VISIBLE_SQL}"
    assert conn.execute(visible, (vid,)).fetchone()[0] == 1
    created = conn.execute("SELECT created_at FROM vacancies WHERE id = ?", (vid,)).fetchone()[0]
    assert created == "2026-10-29 12:00:00"  # тот же вид, что у CURRENT_TIMESTAMP
    _at(start + timedelta(days=60))
    assert conn.execute(visible, (vid,)).fetchone()[0] == 0
    assert lifecycle.is_stale(start.isoformat()) is True
