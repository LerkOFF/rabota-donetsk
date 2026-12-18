"""Таблицы рассылки. Вызывается из rabota.admin.schema.migrate, повторный запуск безопасен."""
from __future__ import annotations

import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS mailing_campaigns (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  title TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','running','paused','stopped','done')),
  interval_minutes INTEGER NOT NULL DEFAULT 15, audience_days INTEGER NOT NULL DEFAULT 60,
  created_at TEXT NOT NULL, created_by INTEGER, updated_at TEXT NOT NULL,
  started_at TEXT, finished_at TEXT, next_send_at TEXT, last_sent_at TEXT
);
CREATE TABLE IF NOT EXISTS mailing_recipients (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  campaign_id INTEGER NOT NULL REFERENCES mailing_campaigns(id) ON DELETE CASCADE,
  email TEXT NOT NULL, company_id INTEGER, company_name TEXT NOT NULL DEFAULT '', vacancies INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','sent','failed','excluded','unsubscribed')),
  added_at TEXT NOT NULL, sent_at TEXT, error TEXT NOT NULL DEFAULT '',
  UNIQUE (campaign_id, email)
);
CREATE INDEX IF NOT EXISTS idx_mailing_rcpt_queue ON mailing_recipients(campaign_id, status, id);
CREATE INDEX IF NOT EXISTS idx_mailing_rcpt_email ON mailing_recipients(email);
CREATE TABLE IF NOT EXISTS mailing_optout (
  email TEXT PRIMARY KEY, at TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'link', note TEXT NOT NULL DEFAULT ''
);
"""


def migrate(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
