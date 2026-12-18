"""Раздел «Рассылка» через сайт: черновик, адресаты, проверочное письмо, запуск, исключение, отписка из письма."""
import json
import re

import pytest

from rabota.mailing import service
from tests.accounts.harness import PASSWORD, login, make_user
from tests.web.admin_harness import ADMIN_EMAIL, apost, login_admin, make_env, one


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SMTP_FROM", "noreply@example.test")
    monkeypatch.delenv("MAILING_FROM", raising=False)
    e = make_env(tmp_path)
    with e.client:
        yield e


@pytest.fixture
def admin(env):
    return login_admin(env)


def seed(env, emails=("hr@romashka.test", "boss@uyut.test")):
    conn = env.db()
    try:
        for i, email in enumerate(emails):
            cid = conn.execute("INSERT INTO companies(name, origin) VALUES (?, 'auto')", (f"Компания {i}",)).lastrowid
            conn.execute("INSERT INTO vacancies(profession, contacts, company_id, status, last_seen_at) VALUES (?,?,?,?,?)",
                         ("продавец", json.dumps({"email": email}), cid, "active", env.clock.current.isoformat()))
        conn.commit()
    finally:
        conn.close()


def new_campaign(env):
    r = apost(env, "/admin/mailing/new", page="/admin/mailing")
    assert r.status_code == 303
    return int(re.search(r"/admin/mailing/(\d+)", r.headers["location"]).group(1))


def test_pages_closed_from_index(env, admin):
    cid = new_campaign(env)
    for path in ("/admin/mailing", f"/admin/mailing/{cid}"):
        r = env.client.get(path)
        assert r.status_code == 200 and "no-store" in r.headers["cache-control"]
        assert 'name="robots" content="noindex, nofollow"' in r.text and r.headers["x-robots-tag"] == "noindex, nofollow"


def test_menu_and_empty_list(env, admin):
    html = env.client.get("/admin").text
    assert 'href="/admin/mailing"' in html
    page = env.client.get("/admin/mailing")
    assert page.status_code == 200 and "Рассылок пока нет" in page.text and "mail@example.test" in page.text


def test_full_flow(env, admin):
    seed(env)
    cid = new_campaign(env)
    card = env.client.get(f"/admin/mailing/{cid}")
    assert card.status_code == 200 and "Адресатов пока нет" in card.text and "Пример компании" in card.text

    assert apost(env, f"/admin/mailing/{cid}/build", page=f"/admin/mailing/{cid}").status_code == 303
    card = env.client.get(f"/admin/mailing/{cid}").text
    assert "Компания 0" in card and "h***@romashka.test" in card
    assert "Вакансии компании Компания 1" in card  # предпросмотр по первому в очереди (по алфавиту почт)

    before = len(env.mailer.outbox)
    assert apost(env, f"/admin/mailing/{cid}/test", page=f"/admin/mailing/{cid}").status_code == 303
    test_mail = env.mailer.outbox[-1]
    assert len(env.mailer.outbox) == before + 1 and test_mail.to == ADMIN_EMAIL and test_mail.subject.startswith("[Проверка]")

    rid = one(env, "SELECT id FROM mailing_recipients WHERE email='boss@uyut.test'")["id"]
    apost(env, f"/admin/mailing/{cid}/recipients/{rid}/exclude", page=f"/admin/mailing/{cid}")
    assert one(env, "SELECT status FROM mailing_recipients WHERE id=?", rid)["status"] == "excluded"

    r = apost(env, f"/admin/mailing/{cid}/start", page=f"/admin/mailing/{cid}")
    assert r.status_code == 303 and "mailing_started" in r.headers["location"]
    assert one(env, "SELECT status FROM mailing_campaigns WHERE id=?", cid)["status"] == "running"
    assert env.mailer.outbox[-1] is test_mail  # сам сайт при запуске ничего не шлёт, письма отправляет воркер
    audit = env.client.get("/admin/audit").text
    assert "mailing.start" in audit and "mailing.build" in audit


def test_save_validates_text(env, admin):
    cid = new_campaign(env)
    r = apost(env, f"/admin/mailing/{cid}/save", {"title": "Т", "subject": "Тема", "body": "Короткий текст без ссылки отписки, но длинный.",
                                                   "interval_minutes": "15", "audience_days": "60"}, page=f"/admin/mailing/{cid}")
    assert r.status_code == 422 and "{отписаться}" in r.text and "Короткий текст" in r.text
    ok = apost(env, f"/admin/mailing/{cid}/save", {"title": "Новая", "subject": "Тема", "body": service.DEFAULT_BODY,
                                                    "interval_minutes": "30", "audience_days": "60"}, page=f"/admin/mailing/{cid}")
    assert ok.status_code == 303
    row = one(env, "SELECT title, interval_minutes FROM mailing_campaigns WHERE id=?", cid)
    assert (row["title"], row["interval_minutes"]) == ("Новая", 30)


def test_start_without_recipients_shows_error(env, admin):
    cid = new_campaign(env)
    r = apost(env, f"/admin/mailing/{cid}/start", page=f"/admin/mailing/{cid}")
    assert r.status_code == 422 and "соберите" in r.text


def test_manual_optout(env, admin):
    r = apost(env, "/admin/mailing/optout", {"email": "No@Mail.test", "note": "просил по телефону"}, page="/admin/mailing")
    assert r.status_code == 303
    assert one(env, "SELECT source FROM mailing_optout WHERE email='no@mail.test'")["source"] == "admin"
    bad = apost(env, "/admin/mailing/optout", {"email": "нет"}, page="/admin/mailing")
    assert bad.status_code == 422


def test_posts_need_csrf_and_admin(env):
    make_user(env, "boss@example.test", role="employer")
    login(env, "boss@example.test", PASSWORD)
    assert apost(env, "/admin/mailing/new", page="/account").status_code == 404
    assert env.client.get("/admin/mailing").status_code == 404


def test_posts_reject_missing_csrf(env, admin):
    cid = new_campaign(env)
    for path in ("/admin/mailing/new", f"/admin/mailing/{cid}/build", f"/admin/mailing/{cid}/start",
                 f"/admin/mailing/{cid}/test", "/admin/mailing/optout"):
        assert env.client.post(path, data={}, follow_redirects=False).status_code == 403, path


def test_unknown_campaign_404(env, admin):
    assert env.client.get("/admin/mailing/999").status_code == 404
    assert apost(env, "/admin/mailing/999/start", page="/admin/mailing").status_code == 404


def _recipient_token(env):
    seed(env, ("hr@romashka.test",))
    cid = new_campaign(env)
    apost(env, f"/admin/mailing/{cid}/build", page=f"/admin/mailing/{cid}")
    rid = one(env, "SELECT id FROM mailing_recipients")["id"]
    return rid, service.make_token(rid, env.acc.secret)


def test_unsubscribe_from_letter(env, admin):
    rid, token = _recipient_token(env)
    page = env.client.get(f"/mailing/unsubscribe/{token}")
    assert page.status_code == 200 and "hr@romashka.test" in page.text and "noindex" in page.text
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    r = env.client.post(f"/mailing/unsubscribe/{token}", data={"csrf_token": csrf})
    assert r.status_code == 200 and "Вы отписались" in r.text
    assert one(env, "SELECT status FROM mailing_recipients WHERE id=?", rid)["status"] == "unsubscribed"
    assert one(env, "SELECT email FROM mailing_optout")["email"] == "hr@romashka.test"


def test_one_click_unsubscribe_without_form(env, admin):
    rid, token = _recipient_token(env)
    r = env.client.post(f"/mailing/unsubscribe/{token}", data={"List-Unsubscribe": "One-Click"},
                        headers={"origin": "https://mail.example"})
    assert r.status_code == 200 and r.text == "ok"
    assert one(env, "SELECT status FROM mailing_recipients WHERE id=?", rid)["status"] == "unsubscribed"


def test_bad_token_is_404(env):
    assert env.client.get("/mailing/unsubscribe/1.000000000000000000000000").status_code == 404
    assert env.client.get("/mailing/unsubscribe/nonsense").status_code == 404
