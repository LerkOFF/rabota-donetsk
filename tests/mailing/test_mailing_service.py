"""Рассылка работодателям: адресаты, черновик, запуск, отправка по одному письму с паузой, отписка."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from rabota.accounts.mailer import MailError, MemoryMailer, build_message
from rabota.db import connect
from rabota.mailing import service

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
SITE = "https://example.test"
SECRET = b"test-secret-key-for-mailing-000000"
ADMIN = {"id": 1, "email": "admin@example.test"}


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setenv("SMTP_FROM", "noreply@example.test")
    monkeypatch.delenv("MAILING_FROM", raising=False)
    c = connect(tmp_path / "m.db")
    yield c
    c.close()


def company(conn, name, owner=None, blocked=False):
    cur = conn.execute("INSERT INTO companies(name, owner_user_id, blocked_at, origin) VALUES (?,?,?, 'auto')",
                       (name, owner, NOW.isoformat() if blocked else None))
    conn.commit()
    return cur.lastrowid


def vac(conn, cid, email, days_ago=1, status="active"):
    seen = (NOW - timedelta(days=days_ago)).isoformat()
    conn.execute("INSERT INTO vacancies(profession, contacts, company_id, status, last_seen_at) VALUES (?,?,?,?,?)",
                 ("продавец", json.dumps({"email": email}), cid, status, seen))
    conn.commit()


def user(conn, email):
    conn.execute("INSERT INTO users(email, password_hash, role) VALUES (?, 'x', 'employer')", (email,))
    conn.commit()


def draft(conn, **kw):
    return service.create(conn, ADMIN, NOW, **kw)


def test_audience_takes_unowned_cards_and_skips_the_rest(conn):
    a = company(conn, "Ромашка")
    vac(conn, a, "HR@Romashka.test")
    vac(conn, a, "hr@romashka.test")  # та же почта в другом регистре: один адресат
    vac(conn, company(conn, "Чужая", owner=7), "owner@ex.test")  # у карточки есть владелец
    vac(conn, company(conn, "Старая"), "old@ex.test", days_ago=90)  # вакансия давно не видна
    vac(conn, company(conn, "Блок", blocked=True), "blocked@ex.test")
    vac(conn, company(conn, "Аккаунт"), "acc@ex.test")
    user(conn, "acc@ex.test")
    vac(conn, company(conn, "Битый"), "not-an-email")
    vac(conn, company(conn, "Отписан"), "off@ex.test")
    service.optout(conn, "off@ex.test", NOW)
    people, skipped = service.audience(conn, 60, NOW)
    assert [(p["email"], p["company_name"], p["vacancies"]) for p in people] == [("hr@romashka.test", "Ромашка", 2)]
    assert skipped["user"] == 1 and skipped["bad_email"] == 1 and skipped["optout"] == 1


def test_one_email_many_companies_takes_the_bigger(conn):
    small, big = company(conn, "Малая"), company(conn, "Большая")
    vac(conn, small, "hr@ex.test")
    for _ in range(3):
        vac(conn, big, "hr@ex.test")
    people, _ = service.audience(conn, 60, NOW)
    assert [(p["company_name"], p["vacancies"]) for p in people] == [("Большая", 3)]


def test_validation(conn):
    with pytest.raises(service.MailingError, match="отписк"):
        draft(conn, body="Текст без ссылки отписки, но достаточно длинный для проверки.")
    with pytest.raises(service.MailingError, match="Интервал"):
        draft(conn, interval=5)
    cid = draft(conn)
    assert service.get(conn, cid)["interval_minutes"] == 15 and service.get(conn, cid)["status"] == "draft"


def test_build_is_repeatable_and_keeps_exclusions(conn):
    vac(conn, company(conn, "А"), "a@ex.test")
    vac(conn, company(conn, "Б"), "b@ex.test")
    cid = draft(conn)
    assert service.build(conn, cid, ADMIN, NOW)["added"] == 2
    rid = service.first_queued(conn, cid)["id"]
    assert service.set_excluded(conn, cid, rid, True, ADMIN, NOW)
    assert service.build(conn, cid, ADMIN, NOW)["added"] == 0
    c = service.counts(conn, cid)
    assert (c["queued"], c["excluded"], c["total"]) == (1, 1, 2)


def test_mail_has_links_unsubscribe_and_sender(conn):
    vac(conn, company(conn, "Ромашка"), "hr@ex.test")
    cid = draft(conn)
    service.build(conn, cid, ADMIN, NOW)
    r = service.first_queued(conn, cid)
    mail = service.build_mail(service.get(conn, cid), r, SITE, SECRET)
    assert mail.to == "hr@ex.test" and "Ромашка" in mail.subject
    assert f"{SITE}/company/{r['company_id']}/claim" in mail.body and f"{SITE}/razmestit" in mail.body
    unsub = f"{SITE}/mailing/unsubscribe/{service.make_token(r['id'], SECRET)}"
    assert unsub in mail.body and ("List-Unsubscribe", f"<{unsub}>") in mail.headers
    assert mail.sender == "mail@example.test" and ("Reply-To", "mail@example.test") in mail.headers
    msg = build_message(mail, "noreply@example.test")
    assert "mail@example.test" in msg["From"] and msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "{" not in mail.body


def test_token_is_signed(conn):
    token = service.make_token(42, SECRET)
    assert service.parse_token(token, SECRET) == 42
    assert service.parse_token(token, b"other-secret-key-0000000000000000") is None
    assert service.parse_token("42.zz", SECRET) is None


def started(conn, emails=("a@ex.test", "b@ex.test", "c@ex.test")):
    for i, e in enumerate(emails):
        vac(conn, company(conn, f"Компания {i}"), e)
    cid = draft(conn)
    service.build(conn, cid, ADMIN, NOW)
    service.start(conn, cid, ADMIN, NOW)
    return cid


def test_sends_one_letter_per_interval_then_finishes(conn):
    cid = started(conn)
    mailer = MemoryMailer()
    assert service.send_due(conn, mailer, NOW, site_url=SITE, secret=SECRET)["sent"] == 1
    assert service.send_due(conn, mailer, NOW + timedelta(minutes=14), site_url=SITE, secret=SECRET)["sent"] == 0
    assert len(mailer.outbox) == 1
    assert service.send_due(conn, mailer, NOW + timedelta(minutes=15), site_url=SITE, secret=SECRET)["sent"] == 1
    assert service.send_due(conn, mailer, NOW + timedelta(minutes=30), site_url=SITE, secret=SECRET)["sent"] == 1
    assert [m.to for m in mailer.outbox] == ["a@ex.test", "b@ex.test", "c@ex.test"]
    c = service.get(conn, cid)
    assert c["status"] == "done" and c["next_send_at"] is None
    assert service.send_due(conn, mailer, NOW + timedelta(hours=2), site_url=SITE, secret=SECRET)["sent"] == 0


def test_pause_and_resume_keep_the_interval(conn):
    cid = started(conn)
    mailer = MemoryMailer()
    service.send_due(conn, mailer, NOW, site_url=SITE, secret=SECRET)
    service.pause(conn, cid, ADMIN, NOW + timedelta(minutes=1))
    assert service.send_due(conn, mailer, NOW + timedelta(minutes=20), site_url=SITE, secret=SECRET)["sent"] == 0
    service.start(conn, cid, ADMIN, NOW + timedelta(minutes=2))  # продолжили раньше паузы: ждём до 15 минут
    assert service.get(conn, cid)["next_send_at"] == service.iso(NOW + timedelta(minutes=15))


def test_only_one_running_campaign(conn):
    started(conn)
    vac(conn, company(conn, "Ещё"), "z@ex.test")
    other = draft(conn)
    service.build(conn, other, ADMIN, NOW)
    with pytest.raises(service.MailingError, match="одновременно"):
        service.start(conn, other, ADMIN, NOW)


def test_start_needs_queue(conn):
    cid = draft(conn)
    with pytest.raises(service.MailingError, match="адресатов"):
        service.start(conn, cid, ADMIN, NOW)


def test_unsubscribe_removes_from_queue_and_later_campaigns(conn):
    cid = started(conn, ("a@ex.test", "b@ex.test"))
    rid = service.first_queued(conn, cid)["id"]
    row = service.unsubscribe(conn, rid, NOW)
    assert row["email"] == "a@ex.test"
    mailer = MemoryMailer()
    service.send_due(conn, mailer, NOW, site_url=SITE, secret=SECRET)
    assert [m.to for m in mailer.outbox] == ["b@ex.test"]
    assert service.counts(conn, cid)["unsubscribed"] == 1
    _, skipped = service.audience(conn, 60, NOW)
    assert skipped["optout"] == 1 and skipped["mailed"] == 1  # отписавшийся и уже получивший не попадут снова


def test_failed_send_is_recorded_and_queue_moves_on(conn):
    class Broken(MemoryMailer):
        def send(self, mail):
            raise MailError("SMTP: timeout")

    cid = started(conn, ("a@ex.test", "b@ex.test"))
    res = service.send_due(conn, Broken(), NOW, site_url=SITE, secret=SECRET)
    assert res["failed"] == 1
    assert service.counts(conn, cid)["failed"] == 1 and service.counts(conn, cid)["queued"] == 1
    assert service.get(conn, cid)["next_send_at"] == service.iso(NOW + timedelta(minutes=15))


def test_stop_is_final(conn):
    cid = started(conn)
    service.stop(conn, cid, ADMIN, NOW)
    with pytest.raises(service.MailingError):
        service.start(conn, cid, ADMIN, NOW)
    assert service.send_due(conn, MemoryMailer(), NOW, site_url=SITE, secret=SECRET)["sent"] == 0


def test_actions_are_audited(conn):
    cid = started(conn)
    actions = [r[0] for r in conn.execute("SELECT action FROM audit_log WHERE target_type='mailing' ORDER BY id")]
    assert actions == ["mailing.create", "mailing.build", "mailing.start"]
    assert service.get(conn, cid)["started_at"]


def test_interval_holds_between_campaigns(conn):
    first = started(conn, ("a@ex.test",))
    service.send_due(conn, MemoryMailer(), NOW, site_url=SITE, secret=SECRET)
    assert service.get(conn, first)["status"] == "done"
    vac(conn, company(conn, "Новая"), "n@ex.test")
    second = draft(conn)
    service.build(conn, second, ADMIN, NOW)
    service.start(conn, second, ADMIN, NOW + timedelta(minutes=1))
    assert service.get(conn, second)["next_send_at"] == service.iso(NOW + timedelta(minutes=15))


def test_worker_job_sends_through_tick(tmp_path, monkeypatch):
    from rabota.mailing import jobs

    monkeypatch.setenv("SMTP_FROM", "noreply@example.test")
    db = tmp_path / "w.db"
    c = connect(db)
    vac(c, company(c, "А"), "a@ex.test")
    cid = service.create(c, ADMIN, NOW)
    service.build(c, cid, ADMIN, NOW)
    service.start(c, cid, ADMIN, NOW)
    c.close()
    mailer = MemoryMailer()
    built = jobs.build_mailing_jobs(db, {}, mailer=mailer, site_url=SITE)
    assert [j.name for j in built] == ["mailing"]
    assert jobs.tick(db, mailer, SECRET, SITE, NOW)["sent"] == 1 and mailer.outbox[0].to == "a@ex.test"


@pytest.mark.parametrize("name", [
    "ГБОУ «СШ № 18 Шахтерского М.О.»", "Гкдоу «Детский САД № 9 Г.О.Донецк»", "МБДОУ «Ясли-сад № 5»",
    "ГУП ДНР «Почта Донбасса»", "МУП АГОД ДНР «Донецкгорсвет»", "ФКУ ИК-3 Гуфсин России", "ГБУСО ЦСОН Ленинского Района",
    "Администрация Городского Округа Донецк", "Межрайонная ИФНС России № 4", "Управление ЗАГС ДНР",
    "Главное Управление МЧС России", "Военный Комиссариат ДНР", "Шахтерский Муниципальный Совет", "Фгбну «Раними»",
    "Единый Региональный ФОНД Управления МКД ДНР", "Мбоудод «Станция Юных Техников № 2»", "Республиканская больница",
])
def test_public_bodies_recognized(name):
    assert service.is_public_body(name)


@pytest.mark.parametrize("name", [
    "ООО «ТД» Горняк", "ПАО Сбербанк", "ИП Белова Н. В", "ООО «Автошкола Лидер»", "Первый Республиканский Супермаркет",
    "Филиал № 6 «Комсомольское Рудоуправление» ООО «ЮГМК Донецк»", "«Донбассгаз» Филиал ООО", "Мега-Рост", "Чача Пури",
    "ООО «Мурка»", "ООО «Гуру»",
])
def test_business_is_not_public(name):
    assert not service.is_public_body(name)


def test_public_email_domain():
    assert service.is_public_body("ООО Ромашка", "hr@minzdrav.gov.ru")
    assert not service.is_public_body("ООО Ромашка", "hr@romashka.ru")


def test_audience_skips_public_bodies(conn):
    vac(conn, company(conn, "ГБДОУ «Детский сад № 4»"), "sad4@mail.ru")
    vac(conn, company(conn, "ООО «Уют»"), "boss@uyut.test")
    people, skipped = service.audience(conn, 60, NOW)
    assert [p["email"] for p in people] == ["boss@uyut.test"]
    assert skipped["public"] == 1
    assert service.SKIP_LABELS["public"] == "госучреждение"
