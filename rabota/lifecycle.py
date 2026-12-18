"""Срок жизни вакансии: через TTL дней после последней публикации она скрывается, затем уходит в архив
(rabota.employers_auto.archive), а из архива удаляется по сроку хранения.

Отсчёт идёт от `last_seen_at`. Когда та же вакансия того же работодателя встречается снова
(в любом источнике), склейка дублей переносит более позднюю дату в главную вакансию и отсчёт начинается заново.
"""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from rabota import config
from rabota.clock import now as site_now


def parse_iso(value: str | None) -> datetime | None:
    """ISO-строка (с Z, смещением или без) в aware-datetime UTC. Мусор даёт None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def to_utc_iso(value: str | None) -> str | None:
    """Канонический вид 2026-10-29T12:00:00+00:00: строки сравниваются как текст."""
    dt = parse_iso(value)
    return dt.replace(microsecond=0).isoformat() if dt else None


def later_of(a: str | None, b: str | None) -> str | None:
    da, db = parse_iso(a), parse_iso(b)
    if da is None:
        return to_utc_iso(b)
    if db is None:
        return to_utc_iso(a)
    return to_utc_iso((max(da, db)).isoformat())


def is_stale(last_seen_at: str | None, ttl_days: int | None = None, now: datetime | None = None) -> bool:
    dt = parse_iso(last_seen_at)
    if dt is None:
        return False
    ttl = config.VACANCY_TTL_DAYS if ttl_days is None else ttl_days
    return dt < (now or site_now()) - timedelta(days=ttl)


def _ttl(conn: sqlite3.Connection) -> int:
    """Срок жизни: значение из настроек админки, иначе VACANCY_TTL_DAYS."""
    from rabota.admin import settings

    return settings.ttl_days(conn)


def _keep(conn: sqlite3.Connection) -> int:
    from rabota.admin import settings

    return settings.keep_days(conn)


def _cutoff(days: int, now: datetime | None) -> str:
    return ((now or site_now()) - timedelta(days=days)).replace(microsecond=0).isoformat()


def expire(conn: sqlite3.Connection, ttl_days: int | None = None, now: datetime | None = None) -> int:
    """Скрыть вакансии, которых не видели дольше TTL. Возвращает число скрытых."""
    ttl = _ttl(conn) if ttl_days is None else ttl_days
    cur = conn.execute(
        "UPDATE vacancies SET status = 'expired' WHERE status = 'active' "
        "AND COALESCE(last_seen_at, published_at) IS NOT NULL AND COALESCE(last_seen_at, published_at) < ?",
        (_cutoff(ttl, now),),
    )
    conn.commit()
    return cur.rowcount


def archive(
    conn: sqlite3.Connection,
    ttl_days: int | None = None,
    keep_days: int | None = None,
    now: datetime | None = None,
) -> int:
    """Перенести в архив истёкшие и закрытые вакансии, которые лежат скрытыми дольше keep_days.
    Строки остаются в базе (ушли из выдачи, поиска, подписок и карты сайта). Возвращает число перенесённых."""
    from rabota.employers_auto import archive as arch

    return arch.archive_expired(conn, ttl_days, keep_days, now)


def purge(
    conn: sqlite3.Connection,
    ttl_days: int | None = None,
    keep_days: int | None = None,
    now: datetime | None = None,
    archive_days: int | None = None,
) -> int:
    """Уборка после скрытия: сначала просроченное уходит в архив, затем из архива физически удаляется всё, что
    лежит там дольше срока хранения (`archive_keep_days`, по умолчанию 365), вместе с дублями, жалобами и
    исходными постами. Возвращает число удалённых вакансий (главных и дублей)."""
    from rabota.employers_auto import archive as arch

    arch.archive_expired(conn, ttl_days, keep_days, now)
    return arch.purge_archive(conn, archive_days, now)
