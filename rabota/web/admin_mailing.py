"""Раздел «Рассылка» админки и страница отписки.

    /admin/mailing                       рассылки, новая рассылка, ручная отписка адреса
    /admin/mailing/{id}                  карточка: счётчики, текст с предпросмотром, адресаты, действия
    /mailing/unsubscribe/{токен}         отписка из письма (GET вопрос, POST отписка; One-Click без формы)

Все POST админки проходят admin_form: CSRF, Origin и лимит действий; действия пишутся в журнал.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from rabota.accounts.deps import check_csrf, get_current_user
from rabota.accounts.forms import read_form as public_form
from rabota.accounts.mailer import send_safely
from rabota.mailing import service
from rabota.web import admin_routes as ar

router = APIRouter()
public = APIRouter()

SECTION = "mailing"
DESCRIPTION = "Рассылка работодателям: приглашение подтвердить карточку компании, по одному письму с паузой."

ar.FLASH.update({
    "mailing_created": "Черновик рассылки создан. Проверьте текст и соберите адресатов.",
    "mailing_saved": "Текст рассылки сохранён.",
    "mailing_nochange": "Ничего не изменилось.",
    "mailing_built": "Адресаты собраны.",
    "mailing_started": "Рассылка запущена: письма уходят по одному с заданной паузой.",
    "mailing_paused": "Рассылка на паузе.",
    "mailing_stopped": "Рассылка остановлена.",
    "mailing_test": "Проверочное письмо отправлено на вашу почту.",
    "mailing_test_fail": "Проверочное письмо не ушло: почта недоступна.",
    "mailing_excluded": "Адрес исключён из рассылки.",
    "mailing_included": "Адрес возвращён в очередь.",
    "mailing_optout": "Адрес больше не получит рассылок.",
    "mailing_optout_exists": "Этот адрес уже отписан.",
})


def _cid(value: int) -> int:
    if value <= 0:
        raise HTTPException(404)
    return value


# ------------------------------------------------------------------ список

def _list_page(request: Request, *, error: str = "", status: int = 200, form: dict[str, str] | None = None) -> Response:
    with ar.dbc(request) as conn:
        items = service.listing(conn)
        optouts = service.optout_count(conn)
    return ar.render(request, "mailing.html", {
        "items": items, "optouts": optouts, "error_text": error, "form": form or {}, "sender": service.sender_address(),
    }, status, section=SECTION, title="Рассылка", description=DESCRIPTION)


@router.get("/admin/mailing")
def mailing_list(request: Request, admin: ar.Admin) -> Response:
    return _list_page(request)


@router.post("/admin/mailing/new")
async def mailing_new(request: Request, admin: ar.Admin) -> Response:
    await ar.admin_form(request, admin)

    def work() -> Response:
        with ar.dbc(request) as conn:
            cid = service.create(conn, admin, ar.state_of(request).clock())
        return ar.see_other(f"/admin/mailing/{cid}", "mailing_created")

    return await run_in_threadpool(work)


@router.post("/admin/mailing/optout")
async def mailing_optout(request: Request, admin: ar.Admin) -> Response:
    form = await ar.admin_form(request, admin)

    def work() -> tuple[bool, str]:
        with ar.dbc(request) as conn:
            try:
                return service.optout_admin(conn, form.get("email"), admin, ar.state_of(request).clock(), form.get("note")), ""
            except service.MailingError as exc:
                return False, str(exc)

    added, error = await run_in_threadpool(work)
    if error:
        return _list_page(request, error=error, status=422, form=form.first_values())
    return ar.see_other("/admin/mailing", "mailing_optout" if added else "mailing_optout_exists")


# ------------------------------------------------------------------ карточка

def _card(request: Request, cid: int, *, error: str = "", status: int = 200, draft: dict[str, str] | None = None) -> Response:
    st = ar.state_of(request)
    view = request.query_params.get("view", "")
    q = request.query_params.get("q", "")
    try:
        page_no = int(request.query_params.get("page", "1"))
    except ValueError:
        page_no = 1
    with ar.dbc(request) as conn:
        c = service.get(conn, cid)
        if c is None:
            raise HTTPException(404)
        totals = service.counts(conn, cid)
        page = service.recipients(conn, cid, view, q, page_no)
        sample = service.sample_recipient(conn, cid)
        preview = service.build_mail(c, sample, st.site_url, ar.secret_of(request))
        eta = service.eta(conn, c)
        running_other = conn.execute(
            "SELECT id FROM mailing_campaigns WHERE status='running' AND id<>?", (cid,)).fetchone()
    query = urlencode({k: v for k, v in (("view", view), ("q", q)) if v})
    return ar.render(request, "mailing_card.html", {
        "c": c, "status_label": service.STATUSES.get(c["status"], c["status"]), "totals": totals, "page": page,
        "view": view, "q": q, "query": query, "preview": preview, "sample": sample, "eta": eta, "error_text": error,
        "draft": draft or {}, "placeholders": service.PLACEHOLDERS, "rcpt_statuses": service.RCPT_STATUSES,
        "editable": c["status"] in ("draft", "paused"), "running_other": running_other[0] if running_other else None,
        "sender": service.sender_address(), "me_email": (get_current_user(request) or {}).get("email", ""),
    }, status, section=SECTION, title=f"Рассылка №{cid}", description=DESCRIPTION)


@router.get("/admin/mailing/{cid}")
def mailing_card(request: Request, admin: ar.Admin, cid: int) -> Response:
    return _card(request, _cid(cid))


async def _action(request: Request, admin: dict[str, Any], cid: int, ok: str, work: Any, back: str = "") -> Response:
    """Общий ход действия: проверки формы, работа в потоке, ошибка показывается на карточке."""
    form = await ar.admin_form(request, admin)
    _cid(cid)

    def run() -> tuple[str, str]:
        with ar.dbc(request) as conn:
            if service.get(conn, cid) is None:
                raise HTTPException(404)
            try:
                result = work(conn, form)
            except service.MailingError as exc:
                return "", str(exc)
        return (result if isinstance(result, str) and result else ok), ""

    flash, error = await run_in_threadpool(run)
    if error:
        values = form.first_values()
        draft = values if "body" in values else None
        return _card(request, cid, error=error, status=422, draft=draft)
    return ar.see_other(back or ar.next_url(form, f"/admin/mailing/{cid}"), flash)


@router.post("/admin/mailing/{cid}/save")
async def mailing_save(request: Request, admin: ar.Admin, cid: int) -> Response:
    now = ar.state_of(request).clock()

    def work(conn: Any, form: ar.Form) -> str:
        changed = service.update(conn, cid, admin, now, title=form.get("title"), subject=form.get("subject"),
                                 body=form.get("body"), interval=form.get("interval_minutes"), days=form.get("audience_days"))
        return "mailing_saved" if changed else "mailing_nochange"

    return await _action(request, admin, cid, "mailing_saved", work)


@router.post("/admin/mailing/{cid}/build")
async def mailing_build(request: Request, admin: ar.Admin, cid: int) -> Response:
    now = ar.state_of(request).clock()
    return await _action(request, admin, cid, "mailing_built", lambda conn, form: service.build(conn, cid, admin, now) and "")


@router.post("/admin/mailing/{cid}/start")
async def mailing_start(request: Request, admin: ar.Admin, cid: int) -> Response:
    now = ar.state_of(request).clock()
    return await _action(request, admin, cid, "mailing_started", lambda conn, form: service.start(conn, cid, admin, now))


@router.post("/admin/mailing/{cid}/pause")
async def mailing_pause(request: Request, admin: ar.Admin, cid: int) -> Response:
    now = ar.state_of(request).clock()
    return await _action(request, admin, cid, "mailing_paused", lambda conn, form: service.pause(conn, cid, admin, now))


@router.post("/admin/mailing/{cid}/stop")
async def mailing_stop(request: Request, admin: ar.Admin, cid: int) -> Response:
    now = ar.state_of(request).clock()
    return await _action(request, admin, cid, "mailing_stopped", lambda conn, form: service.stop(conn, cid, admin, now))


@router.post("/admin/mailing/{cid}/test")
async def mailing_test(request: Request, admin: ar.Admin, cid: int) -> Response:
    st = ar.state_of(request)
    secret = ar.secret_of(request)
    to = str(admin.get("email") or "")

    def work(conn: Any, form: ar.Form) -> str:
        if not to:
            raise service.MailingError("У вашего аккаунта нет почты.")
        mail = service.test_mail(conn, cid, to, st.site_url, secret)
        sent = send_safely(request.app.state.accounts.mailer, mail)
        from rabota.admin import audit

        audit.log(conn, admin, "mailing.test", "mailing", cid, {"доставлено": "да" if sent else "нет"}, now=st.clock())
        return "mailing_test" if sent else "mailing_test_fail"

    return await _action(request, admin, cid, "mailing_test", work)


@router.post("/admin/mailing/{cid}/recipients/{rid}/exclude")
async def mailing_exclude(request: Request, admin: ar.Admin, cid: int, rid: int) -> Response:
    now = ar.state_of(request).clock()
    return await _action(request, admin, cid, "mailing_excluded",
                         lambda conn, form: service.set_excluded(conn, cid, rid, True, admin, now) and "")


@router.post("/admin/mailing/{cid}/recipients/{rid}/include")
async def mailing_include(request: Request, admin: ar.Admin, cid: int, rid: int) -> Response:
    now = ar.state_of(request).clock()
    return await _action(request, admin, cid, "mailing_included",
                         lambda conn, form: service.set_excluded(conn, cid, rid, False, admin, now) and "")


# ------------------------------------------------------------------ отписка из письма

def _public_view(request: Request, ctx: dict[str, Any], status: int = 200) -> Response:
    from rabota.web.auth_routes import render

    ctx = {**ctx, "seo": {"title": "Отписка от писем: Работа Донецк",
                          "description": "Отписка от писем сайта Работа Донецк для работодателей.", "noindex": True}}
    return render(request, "mailing/unsubscribe.html", ctx, status)


def _rid(request: Request, token: str) -> int:
    rid = service.parse_token(token, ar.secret_of(request))
    if rid is None:
        raise HTTPException(404)
    return rid


@public.get("/mailing/unsubscribe/{token}")
def unsubscribe_page(request: Request, token: str) -> Response:
    rid = _rid(request, token)
    with ar.dbc(request) as conn:
        row = conn.execute("SELECT r.email, o.email AS done FROM mailing_recipients r"
                           " LEFT JOIN mailing_optout o ON o.email = r.email WHERE r.id=?", (rid,)).fetchone()
    if row is None:
        raise HTTPException(404)
    return _public_view(request, {"done": bool(row["done"]), "email": row["email"],
                                  "action": f"/mailing/unsubscribe/{token}"})


@public.post("/mailing/unsubscribe/{token}")
async def unsubscribe_submit(request: Request, token: str) -> Response:
    form = await public_form(request)
    one_click = form.get("List-Unsubscribe") == "One-Click"  # почтовый клиент нажал «Отписаться»: подпись в адресе
    if not one_click:
        check_csrf(request, form)
    rid = _rid(request, token)
    now = ar.state_of(request).clock()

    def work() -> dict[str, Any] | None:
        with ar.dbc(request) as conn:
            return service.unsubscribe(conn, rid, now)

    row = await run_in_threadpool(work)
    if row is None:
        raise HTTPException(404)
    if one_click:
        return Response("ok", media_type="text/plain")
    return _public_view(request, {"done": True, "email": row["email"], "action": ""})
