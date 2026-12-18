"""Задача воркера `mailing`: раз в минуту проверяет, не пора ли отправить следующее письмо рассылки.

Само расписание писем задаёт рассылка (`next_send_at` и интервал), задача только будит её. Итог пишется в
`ingest_state` с ключом `job:mailing` (виден в разделе «Система»). Без настроенной почты задача не создаётся.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from rabota import config
from rabota.accounts import csrf as csrf_mod
from rabota.accounts.mailer import Mailer, make_mailer
from rabota.alerts import conf
from rabota.clock import now as site_now
from rabota.mailing import service
from rabota.realtime import state
from rabota.realtime.scheduler import Job
from rabota.web.queries import open_conn

log = logging.getLogger("rabota.mailing")

EVERY = 60.0
KEY = "job:mailing"


def tick(db_path: Path | str, mailer: Mailer, secret: bytes, site_url: str, now: datetime) -> dict[str, Any]:
    conn = open_conn(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        result = service.send_due(conn, mailer, now, site_url=site_url, secret=secret)
        if result.get("failed"):
            state.mark_error(conn, KEY, "письмо рассылки не отправлено, причина в карточке рассылки")
        else:
            state.mark_ok(conn, KEY, now=now)
        return result
    finally:
        conn.close()


def build_mailing_jobs(
    db_path: Path | str | None = None, env: Mapping[str, str] | None = None, *, mailer: Mailer | None = None,
    clock: Callable[[], datetime] = site_now, site_url: str | None = None,
) -> list[Job]:
    path = Path(db_path) if db_path else config.DB_PATH
    base = (site_url or config.site_url()).rstrip("/")
    if mailer is None and not conf.mail_enabled(env):
        log.warning("рассылка работодателям пропущена: почта не настроена")
        return []
    try:
        the_mailer = mailer or make_mailer(env, outbox_dir=path.parent / "outbox")
    except ValueError as exc:
        log.warning("рассылка работодателям пропущена: %s", exc)
        return []
    secret = csrf_mod.load_secret(None, path.parent)

    async def run() -> None:
        res = await asyncio.to_thread(tick, path, the_mailer, secret, base, clock())
        if res.get("sent") or res.get("failed"):
            log.info("рассылка работодателям: %s", res)

    return [Job("mailing", EVERY, run, jitter=0.05, initial_delay=75.0, timeout=120)]
