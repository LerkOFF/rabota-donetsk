"""Рассылка работодателям: черновик, адресаты, очередь по одному письму, отписка.

Жизнь рассылки: `draft` (текст правится, адресаты собираются) -> `running` (воркер шлёт по одному письму раз в
`interval_minutes`) -> `paused` (можно продолжить) -> `done` (очередь кончилась) или `stopped` (остановлена насовсем).
Одновременно идёт только одна рассылка, поэтому писем с сайта по рассылкам не больше одного за интервал.

Адресаты: почты из вакансий, у которых есть карточка компании без владельца (не заблокированная и не слитая),
вакансия видна за последние `audience_days` дней. Не попадают: отписавшиеся, почты аккаунтов сайта, почты,
которым письмо по рассылке уже уходило, почты заблокированных компаний, почты с ошибкой в адресе и
государственные и муниципальные организации (школы, сады, больницы, администрации, ГУП и МУП, службы и фонды):
им приглашение подтвердить карточку не пишем.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from rabota import config
from rabota.accounts.mailer import SITE_NAME, Mail, Mailer, MailError
from rabota.admin import audit
from rabota.admin.common import Page, clamp_page, clean_line, iso

STATUSES = {
    "draft": "Черновик", "running": "Идёт", "paused": "На паузе", "stopped": "Остановлена", "done": "Завершена",
}
RCPT_STATUSES = {
    "queued": "В очереди", "sent": "Отправлено", "failed": "Ошибка", "excluded": "Исключён", "unsubscribed": "Отписался",
}
PLACEHOLDERS = {
    "{компания}": "название компании из карточки",
    "{вакансий}": "сколько её вакансий нашлось",
    "{карточка}": "ссылка на страницу компании",
    "{подтвердить}": "ссылка «Это моя компания»",
    "{разместить}": "ссылка на размещение вакансии",
    "{сайт}": "адрес сайта",
    "{отписаться}": "ссылка отписки (обязательна)",
}
UNSUB = "{отписаться}"

DEFAULT_TITLE = "Приглашение подтвердить карточку компании"
DEFAULT_SUBJECT = "Вакансии компании {компания} на сайте Работа Донецк"
DEFAULT_BODY = """Здравствуйте!

На сайте Работа Донецк собраны вакансии Донецка и ДНР из открытых источников. Среди них есть вакансии компании {компания}: {карточка}

Сейчас они отмечены как «из открытых источников, работодатель не подтверждён». Подтвердите карточку компании: это бесплатно и занимает пару минут. После проверки:

- у компании появится значок «Проверенный работодатель»;
- новые вакансии публикуются сразу, без очереди проверки, с меткой «Проверена»;
- вакансию можно поднимать в списке раз в сутки;
- отклики соискателей приходят на сайт и на почту, отвечать можно в переписке;
- собранные вакансии можно исправить или снять.

Подтвердить карточку: {подтвердить}
Разместить новую вакансию: {разместить}

Если вы не занимаетесь подбором персонала в этой компании, ответьте на письмо, и мы больше не напишем. Отписаться в один клик: {отписаться}

Работа Донецк
{сайт}
"""

INTERVAL_MIN, INTERVAL_MAX = 15, 1440
DAYS_MIN, DAYS_MAX = 7, 365
PER_PAGE = 50
SKIP_PER_TICK = 20  # сколько отписавшихся можно пропустить за один запуск, прежде чем отправить письмо
EMAIL_RE = re.compile(r"^[a-z0-9][a-z0-9._%+-]{0,63}@[a-z0-9а-яё-]+(\.[a-z0-9а-яё-]+)*\.[a-zа-яё]{2,}$")
TOKEN_RE = re.compile(r"^(\d{1,12})\.([0-9a-f]{24})$")
_W = r"(?<![а-яёa-z])"  # начало слова
_E = r"(?![а-яёa-z])"   # конец слова
# Государственные и муниципальные организации по названию: сокращения форм (ГБОУ, МБДОУ, ГУП, ФКУ...) и слова.
PUBLIC_ABBR = (
    "гу гуп гбу гку гау гбоу гбдоу гкоу гкдоу гоу гпоу гбпоу гбуз гбусо гбук гбудо гбну гбнудо гаук "
    "фгу фгуп фгбу фгку фгбоу фгбну фку фкп фбу фбуз "
    "му муп мбу мку мау мбоу мбдоу мкоу мкдоу мбук мук мбудо мбодо мбоудод мдт "
    "цсон кцсон ифнс уфк умвд овд ужкх загс мчс мвд фнс сфр уфсин гуфсин ксп"
)
PUBLIC_RE = re.compile(
    _W + "(?:" + "|".join(PUBLIC_ABBR.split()) + ")" + _E
    + r"|администрац|министерств|комиссариат|прокуратур|департамент|муниципальн|государственн|бюджетн|казенн|казённ"
    + r"|федеральн|контрольно-сч|пенсионн|социального\s+фонда|налогов|детск\w*\s+сад"
    + "|" + _W + r"(?:училищ|школ|гимнази|лице[йя]|больниц|поликлиник)"
    + r"|центр\s+занятости|вода\s+донбасса|управа" + "|" + _W + r"(?:совет|суд|фонд|управление)" + _E,
    re.IGNORECASE,
)
PUBLIC_DOMAIN_RE = re.compile(r"\.(gov|mil)(\.ru)?$|\.edu\.ru$")


class MailingError(ValueError):
    """Действие нельзя выполнить: текст ошибки показывается администратору."""


# ------------------------------------------------------------------ отправитель и ссылки

def sender_address() -> str:
    """Адрес «От кого» и «Ответить»: MAILING_FROM, иначе mail@ на домене SMTP_FROM."""
    explicit = config.get("MAILING_FROM").strip()
    if explicit:
        return explicit
    domain = (config.get("SMTP_FROM") or "").rpartition("@")[2].strip(" >")
    return f"mail@{domain}" if domain else ""


def _sign(rid: int, secret: bytes) -> str:
    return hmac.new(secret, f"mailing-unsub:{rid}".encode(), hashlib.sha256).hexdigest()[:24]


def make_token(rid: int, secret: bytes) -> str:
    return f"{rid}.{_sign(rid, secret)}"


def parse_token(token: str, secret: bytes) -> int | None:
    m = TOKEN_RE.match(token or "")
    if not m or not hmac.compare_digest(_sign(int(m.group(1)), secret), m.group(2)):
        return None
    return int(m.group(1))


def unsubscribe_url(site_url: str, rid: int, secret: bytes) -> str:
    return f"{site_url}/mailing/unsubscribe/{make_token(rid, secret)}"


def normalize_email(value: str) -> str:
    return (value or "").strip().lower()


def valid_email(value: str) -> bool:
    return bool(EMAIL_RE.match(value)) and ".." not in value


# ------------------------------------------------------------------ письмо

def is_public_body(name: str, email: str = "") -> bool:
    """Похоже на государственную или муниципальную организацию: таким рассылку не шлём."""
    return bool(PUBLIC_RE.search(name or "")) or bool(PUBLIC_DOMAIN_RE.search((email or "").lower()))


def fill(template: str, values: dict[str, str]) -> str:
    out = template
    for key, value in values.items():
        out = out.replace(key, value)
    return out


def values_for(rcpt: dict[str, Any] | sqlite3.Row, site_url: str, secret: bytes) -> dict[str, str]:
    cid = rcpt["company_id"]
    return {
        "{компания}": str(rcpt["company_name"] or "ваша компания"),
        "{вакансий}": str(rcpt["vacancies"] or 0),
        "{карточка}": f"{site_url}/company/{cid}" if cid else f"{site_url}/vacancies",
        "{подтвердить}": f"{site_url}/company/{cid}/claim" if cid else f"{site_url}/register",
        "{разместить}": f"{site_url}/razmestit",
        "{сайт}": site_url,
        "{отписаться}": unsubscribe_url(site_url, int(rcpt["id"]), secret),
    }


def build_mail(campaign: dict[str, Any] | sqlite3.Row, rcpt: dict[str, Any] | sqlite3.Row, site_url: str, secret: bytes,
               to: str | None = None, subject_prefix: str = "") -> Mail:
    """Письмо адресату. Обычный текст без HTML; отписка ссылкой в тексте и заголовком List-Unsubscribe."""
    values = values_for(rcpt, site_url, secret)
    sender = sender_address()
    headers: list[tuple[str, str]] = [
        ("List-Unsubscribe", f"<{values[UNSUB]}>"),
        ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click"),
    ]
    if sender:
        headers.append(("Reply-To", sender))
    subject = " ".join(fill(str(campaign["subject"]), values).split())[:150]
    return Mail(to=to or str(rcpt["email"]), subject=subject_prefix + subject, body=fill(str(campaign["body"]), values),
                headers=tuple(headers), sender=sender)


# ------------------------------------------------------------------ рассылки

def _validate(title: Any, subject: Any, body: Any, interval: Any, days: Any) -> dict[str, Any]:
    title_s, subject_s = clean_line(title, 120), clean_line(subject, 150)
    body_s = str(body or "").replace("\r\n", "\n").strip()[:6000]
    if not title_s:
        raise MailingError("Укажите название рассылки.")
    if not subject_s:
        raise MailingError("Укажите тему письма.")
    if len(body_s) < 40:
        raise MailingError("Текст письма слишком короткий.")
    if UNSUB not in body_s:
        raise MailingError("В тексте письма нужна ссылка отписки: вставьте {отписаться}.")
    try:
        interval_i, days_i = int(interval), int(days)
    except (TypeError, ValueError):
        raise MailingError("Интервал и срок должны быть числами.") from None
    if not INTERVAL_MIN <= interval_i <= INTERVAL_MAX:
        raise MailingError(f"Интервал между письмами: от {INTERVAL_MIN} до {INTERVAL_MAX} минут.")
    if not DAYS_MIN <= days_i <= DAYS_MAX:
        raise MailingError(f"Вакансии за последние {DAYS_MIN}-{DAYS_MAX} дней.")
    return {"title": title_s, "subject": subject_s, "body": body_s + "\n", "interval_minutes": interval_i,
            "audience_days": days_i}


def get(conn: sqlite3.Connection, cid: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM mailing_campaigns WHERE id=?", (cid,)).fetchone()
    return dict(row) if row else None


def create(conn: sqlite3.Connection, actor: dict[str, Any] | None, now: datetime, *, title: Any = DEFAULT_TITLE,
           subject: Any = DEFAULT_SUBJECT, body: Any = DEFAULT_BODY, interval: Any = 15, days: Any = 60) -> int:
    data = _validate(title, subject, body, interval, days)
    cur = conn.execute(
        "INSERT INTO mailing_campaigns(title, subject, body, interval_minutes, audience_days, created_at, created_by, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (data["title"], data["subject"], data["body"], data["interval_minutes"], data["audience_days"], iso(now),
         (actor or {}).get("id"), iso(now)),
    )
    cid = int(cur.lastrowid or 0)
    conn.commit()
    audit.log(conn, actor, "mailing.create", "mailing", cid, {"название": data["title"]}, now=now)
    return cid


def update(conn: sqlite3.Connection, cid: int, actor: dict[str, Any] | None, now: datetime, *, title: Any, subject: Any,
           body: Any, interval: Any, days: Any) -> list[str]:
    c = _require(conn, cid)
    if c["status"] not in ("draft", "paused"):
        raise MailingError("Текст можно менять только в черновике или на паузе.")
    data = _validate(title, subject, body, interval, days)
    if c["status"] == "paused" and data["audience_days"] != c["audience_days"]:
        data["audience_days"] = c["audience_days"]  # адресаты уже собраны, срок на паузе не меняется
    changed = [k for k, v in data.items() if c[k] != v]
    if not changed:
        return []
    sets = ", ".join(f"{k}=?" for k in changed)
    conn.execute(f"UPDATE mailing_campaigns SET {sets}, updated_at=? WHERE id=?", [data[k] for k in changed] + [iso(now), cid])
    conn.commit()
    audit.log(conn, actor, "mailing.edit", "mailing", cid, {"поля": ", ".join(changed)}, now=now)
    return changed


def _require(conn: sqlite3.Connection, cid: int) -> dict[str, Any]:
    c = get(conn, cid)
    if c is None:
        raise LookupError(cid)
    return c


def counts(conn: sqlite3.Connection, cid: int) -> dict[str, int]:
    out = dict.fromkeys(RCPT_STATUSES, 0)
    for r in conn.execute("SELECT status, COUNT(*) FROM mailing_recipients WHERE campaign_id=? GROUP BY status", (cid,)):
        out[r[0]] = r[1]
    out["total"] = sum(out[k] for k in RCPT_STATUSES)
    return out


def listing(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    items = []
    for row in conn.execute("SELECT * FROM mailing_campaigns ORDER BY id DESC"):
        item = dict(row)
        item["counts"] = counts(conn, item["id"])
        item["status_label"] = STATUSES.get(item["status"], item["status"])
        items.append(item)
    return items


# ------------------------------------------------------------------ адресаты

def audience(conn: sqlite3.Connection, days: int, now: datetime) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Кандидаты и сколько отсеяно по причинам. Одна почта: одна строка, компания с большим числом вакансий."""
    since = iso(now - timedelta(days=days))[:19]
    rows = conn.execute(
        """
        SELECT lower(trim(json_extract(v.contacts, '$.email'))) AS email, c.id AS company_id, c.name AS company_name,
               COUNT(*) AS vacancies
        FROM vacancies v JOIN companies c ON c.id = v.company_id
        WHERE coalesce(json_extract(v.contacts, '$.email'), '') <> ''
          AND c.owner_user_id IS NULL AND c.blocked_at IS NULL AND c.merged_into IS NULL
          AND v.status IN ('active', 'expired', 'archived') AND v.duplicate_of IS NULL
          AND substr(replace(coalesce(v.last_seen_at, v.published_at, v.created_at), 'T', ' '), 1, 19) >= replace(?, 'T', ' ')
        GROUP BY email, c.id
        ORDER BY email, vacancies DESC, c.id
        """,
        (since,),
    ).fetchall()
    optout = {r[0] for r in conn.execute("SELECT email FROM mailing_optout")}
    users = {normalize_email(r[0]) for r in conn.execute("SELECT email FROM users WHERE coalesce(email, '') <> ''")}
    mailed = {r[0] for r in conn.execute("SELECT DISTINCT email FROM mailing_recipients WHERE status='sent'")}
    blocked = {normalize_email(r[0]) for r in conn.execute(
        "SELECT DISTINCT json_extract(v.contacts, '$.email') FROM vacancies v JOIN companies c ON c.id = v.company_id"
        " WHERE c.blocked_at IS NOT NULL AND coalesce(json_extract(v.contacts, '$.email'), '') <> ''")}
    skipped = {"bad_email": 0, "optout": 0, "user": 0, "mailed": 0, "blocked": 0, "public": 0}
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for r in rows:
        email = normalize_email(r["email"])
        if email in seen:
            continue
        seen.add(email)
        reason = ("bad_email" if not valid_email(email) else "optout" if email in optout else "user" if email in users
                  else "mailed" if email in mailed else "blocked" if email in blocked
                  else "public" if is_public_body(r["company_name"], email) else "")
        if reason:
            skipped[reason] += 1
            continue
        out.append({"email": email, "company_id": r["company_id"], "company_name": r["company_name"],
                    "vacancies": r["vacancies"]})
    return out, skipped


SKIP_LABELS = {
    "bad_email": "ошибка в адресе", "optout": "отписались раньше", "user": "уже есть аккаунт на сайте",
    "mailed": "уже получали рассылку", "blocked": "заблокированная компания", "public": "госучреждение",
}


def build(conn: sqlite3.Connection, cid: int, actor: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    """Собрать адресатов в очередь черновика. Повторный сбор добавляет только новых, исключённых не возвращает."""
    c = _require(conn, cid)
    if c["status"] != "draft":
        raise MailingError("Адресатов собирают только в черновике.")
    people, skipped = audience(conn, int(c["audience_days"]), now)
    added = 0
    for p in people:
        cur = conn.execute(
            "INSERT OR IGNORE INTO mailing_recipients(campaign_id, email, company_id, company_name, vacancies, added_at)"
            " VALUES (?,?,?,?,?,?)",
            (cid, p["email"], p["company_id"], p["company_name"], p["vacancies"], iso(now)),
        )
        added += cur.rowcount
    conn.execute("UPDATE mailing_campaigns SET updated_at=? WHERE id=?", (iso(now), cid))
    conn.commit()
    audit.log(conn, actor, "mailing.build", "mailing", cid, {"добавлено": added, **{SKIP_LABELS[k]: v for k, v in skipped.items() if v}},
              now=now)
    return {"added": added, "skipped": skipped}


def recipients(conn: sqlite3.Connection, cid: int, status: str = "", q: str = "", page: int = 1,
               per_page: int = PER_PAGE) -> Page:
    where: list[str] = ["campaign_id=?"]
    args: list[Any] = [cid]
    if status in RCPT_STATUSES:
        where.append("status=?")
        args.append(status)
    q = clean_line(q, 100).lower()
    if q:
        where.append("(email LIKE ? OR lower(company_name) LIKE ? OR CAST(company_id AS TEXT)=?)")
        args += [f"%{q}%", f"%{q}%", q]
    sql = " AND ".join(where)
    total = conn.execute(f"SELECT COUNT(*) FROM mailing_recipients WHERE {sql}", args).fetchone()[0]
    page = clamp_page(page, total, per_page)
    rows = conn.execute(f"SELECT * FROM mailing_recipients WHERE {sql} ORDER BY id LIMIT ? OFFSET ?",
                        [*args, per_page, (page - 1) * per_page]).fetchall()
    items = [{**dict(r), "status_label": RCPT_STATUSES.get(r["status"], r["status"])} for r in rows]
    return Page(items=items, total=total, page=page, per_page=per_page)


def set_excluded(conn: sqlite3.Connection, cid: int, rid: int, excluded: bool, actor: dict[str, Any] | None,
                 now: datetime) -> bool:
    _require(conn, cid)
    src, dst = ("queued", "excluded") if excluded else ("excluded", "queued")
    cur = conn.execute("UPDATE mailing_recipients SET status=? WHERE id=? AND campaign_id=? AND status=?", (dst, rid, cid, src))
    conn.commit()
    if cur.rowcount:
        email = conn.execute("SELECT email FROM mailing_recipients WHERE id=?", (rid,)).fetchone()[0]
        audit.log(conn, actor, "mailing.exclude" if excluded else "mailing.include", "mailing", cid, {"адрес": email}, now=now)
    return bool(cur.rowcount)


def first_queued(conn: sqlite3.Connection, cid: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM mailing_recipients WHERE campaign_id=? AND status='queued' ORDER BY id LIMIT 1",
                       (cid,)).fetchone()
    return dict(row) if row else None


def sample_recipient(conn: sqlite3.Connection, cid: int) -> dict[str, Any]:
    """Адресат для предпросмотра и проверочного письма: первый в очереди или выдуманный пример."""
    return first_queued(conn, cid) or {"id": 0, "email": "example@example.test", "company_id": 1,
                                       "company_name": "Пример компании", "vacancies": 3}


# ------------------------------------------------------------------ запуск, пауза, остановка

def start(conn: sqlite3.Connection, cid: int, actor: dict[str, Any] | None, now: datetime) -> None:
    c = _require(conn, cid)
    if c["status"] not in ("draft", "paused"):
        raise MailingError("Запустить можно черновик или рассылку на паузе.")
    if not sender_address():
        raise MailingError("Не задан адрес отправителя: MAILING_FROM или SMTP_FROM в настройках сервера.")
    other = conn.execute("SELECT id FROM mailing_campaigns WHERE status='running' AND id<>?", (cid,)).fetchone()
    if other:
        raise MailingError(f"Уже идёт рассылка №{other[0]}: одновременно может идти только одна.")
    if not counts(conn, cid)["queued"]:
        raise MailingError("В очереди нет адресатов: сначала соберите их.")
    nxt = now
    last = conn.execute("SELECT MAX(last_sent_at) FROM mailing_campaigns").fetchone()[0]
    if last:  # пауза между письмами держится и через паузу, и между рассылками
        nxt = max(now, datetime.fromisoformat(last) + timedelta(minutes=int(c["interval_minutes"])))
    conn.execute(
        "UPDATE mailing_campaigns SET status='running', started_at=coalesce(started_at, ?), next_send_at=?, updated_at=?"
        " WHERE id=?", (iso(now), iso(nxt), iso(now), cid))
    conn.commit()
    audit.log(conn, actor, "mailing.start" if c["status"] == "draft" else "mailing.resume", "mailing", cid, now=now)


def pause(conn: sqlite3.Connection, cid: int, actor: dict[str, Any] | None, now: datetime) -> None:
    c = _require(conn, cid)
    if c["status"] != "running":
        raise MailingError("Поставить на паузу можно только идущую рассылку.")
    conn.execute("UPDATE mailing_campaigns SET status='paused', next_send_at=NULL, updated_at=? WHERE id=?", (iso(now), cid))
    conn.commit()
    audit.log(conn, actor, "mailing.pause", "mailing", cid, now=now)


def stop(conn: sqlite3.Connection, cid: int, actor: dict[str, Any] | None, now: datetime) -> None:
    c = _require(conn, cid)
    if c["status"] in ("stopped", "done"):
        raise MailingError("Рассылка уже закончена.")
    conn.execute("UPDATE mailing_campaigns SET status='stopped', next_send_at=NULL, finished_at=?, updated_at=? WHERE id=?",
                 (iso(now), iso(now), cid))
    conn.commit()
    audit.log(conn, actor, "mailing.stop", "mailing", cid, {"осталось в очереди": counts(conn, cid)["queued"]}, now=now)


def eta(conn: sqlite3.Connection, c: dict[str, Any]) -> datetime | None:
    """Когда уйдёт последнее письмо очереди, если ничего не менять."""
    if c["status"] != "running" or not c["next_send_at"]:
        return None
    left = counts(conn, c["id"])["queued"]
    if not left:
        return None
    return datetime.fromisoformat(c["next_send_at"]) + timedelta(minutes=int(c["interval_minutes"]) * (left - 1))


# ------------------------------------------------------------------ отписка

def optout(conn: sqlite3.Connection, email: str, now: datetime, source: str = "link", note: str = "") -> bool:
    """Больше не писать на адрес: запись в mailing_optout и снятие из всех очередей. True, если адрес новый."""
    email = normalize_email(email)
    if not email:
        return False
    cur = conn.execute("INSERT OR IGNORE INTO mailing_optout(email, at, source, note) VALUES (?,?,?,?)",
                       (email, iso(now), source, clean_line(note, 300)))
    conn.execute("UPDATE mailing_recipients SET status='unsubscribed' WHERE email=? AND status IN ('queued','excluded')", (email,))
    conn.commit()
    return bool(cur.rowcount)


def unsubscribe(conn: sqlite3.Connection, rid: int, now: datetime) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM mailing_recipients WHERE id=?", (rid,)).fetchone()
    if row is None:
        return None
    if optout(conn, row["email"], now, "link"):
        audit.log(conn, None, "mailing.unsubscribe", "mailing", row["campaign_id"], {"адрес": row["email"]}, now=now)
    return dict(row)


def optout_admin(conn: sqlite3.Connection, email: str, actor: dict[str, Any] | None, now: datetime, note: str = "") -> bool:
    email = normalize_email(email)
    if not valid_email(email):
        raise MailingError("Проверьте адрес почты.")
    added = optout(conn, email, now, "admin", note)
    audit.log(conn, actor, "mailing.optout", "mailing", "", {"адрес": email}, now=now)
    return added


def optout_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM mailing_optout").fetchone()[0])


# ------------------------------------------------------------------ отправка

def send_due(conn: sqlite3.Connection, mailer: Mailer, now: datetime, *, site_url: str, secret: bytes) -> dict[str, Any]:
    """Шаг воркера: если пора, отправить одно письмо идущей рассылки. Итог для журнала."""
    c = conn.execute(
        "SELECT * FROM mailing_campaigns WHERE status='running' AND next_send_at IS NOT NULL AND next_send_at <= ?"
        " ORDER BY id LIMIT 1", (iso(now),)).fetchone()
    if c is None:
        return {"sent": 0, "failed": 0}
    cid = c["id"]
    blocked = {r[0] for r in conn.execute("SELECT email FROM mailing_optout")}
    for _ in range(SKIP_PER_TICK):
        r = first_queued(conn, cid)
        if r is None:
            break
        if r["email"] in blocked:
            conn.execute("UPDATE mailing_recipients SET status='unsubscribed' WHERE id=?", (r["id"],))
            conn.commit()
            continue
        mail = build_mail(c, r, site_url, secret)
        try:
            mailer.send(mail)
        except (MailError, OSError) as exc:
            error = str(exc)[:300] or type(exc).__name__
            conn.execute("UPDATE mailing_recipients SET status='failed', error=?, sent_at=? WHERE id=?",
                         (error, iso(now), r["id"]))
            result = {"sent": 0, "failed": 1, "campaign": cid}
        else:
            conn.execute("UPDATE mailing_recipients SET status='sent', sent_at=?, error='' WHERE id=?", (iso(now), r["id"]))
            result = {"sent": 1, "failed": 0, "campaign": cid}
        nxt = now + timedelta(minutes=int(c["interval_minutes"]))
        conn.execute("UPDATE mailing_campaigns SET last_sent_at=?, next_send_at=? WHERE id=?", (iso(now), iso(nxt), cid))
        conn.commit()
        _finish_if_empty(conn, cid, now)
        return result
    _finish_if_empty(conn, cid, now)
    return {"sent": 0, "failed": 0, "campaign": cid}


def _finish_if_empty(conn: sqlite3.Connection, cid: int, now: datetime) -> None:
    if counts(conn, cid)["queued"]:
        return
    conn.execute("UPDATE mailing_campaigns SET status='done', next_send_at=NULL, finished_at=?, updated_at=? WHERE id=?"
                 " AND status='running'", (iso(now), iso(now), cid))
    conn.commit()
    audit.log(conn, None, "mailing.done", "mailing", cid, now=now)


def test_mail(conn: sqlite3.Connection, cid: int, to: str, site_url: str, secret: bytes) -> Mail:
    """Проверочное письмо на адрес администратора: текст как у первого адресата очереди, тема с пометкой."""
    c = _require(conn, cid)
    return build_mail(c, sample_recipient(conn, cid), site_url, secret, to=to, subject_prefix="[Проверка] ")


__all__ = [
    "DEFAULT_BODY", "DEFAULT_SUBJECT", "DEFAULT_TITLE", "PLACEHOLDERS", "RCPT_STATUSES", "SITE_NAME", "SKIP_LABELS",
    "STATUSES", "MailingError", "audience", "build", "build_mail", "counts", "create", "eta", "get", "is_public_body", "listing",
    "make_token", "optout", "optout_admin", "parse_token", "pause", "recipients", "send_due", "set_excluded", "start", "stop",
    "test_mail", "unsubscribe", "update",
]
