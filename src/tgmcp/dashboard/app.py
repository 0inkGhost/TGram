import asyncio
import csv
import json
import re
import sqlite3
from io import StringIO
from pathlib import Path
from urllib.parse import parse_qsl

from fastapi import FastAPI
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.datastructures import FormData, Headers, MutableHeaders
from starlette.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from ..contact_book import ContactBook
from ..policy.engine import ACTIONS, MODES, PolicyEngine
from ..read import ToolDenied
from ..stdio_bridge import config_text
from .auth import COOKIE, SESSION_SECONDS, DashboardAuth

ROOT = Path(__file__).resolve().parent
PAGES = {"accounts": "Accounts", "connect": "Connect", "tokens": "Access tokens",
         "rules": "Rules", "activity": "Activity", "settings": "Settings", "inbox": "Inbox", "contacts": "Contacts"}
MCP_CLIENTS = {"codex": "Codex", "t3": "T3 Code", "claude": "Claude Code", "cursor": "Cursor", "other": "Другой"}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
    ),
}


class Dashboard:
    def __init__(self, store, *, port, enrollment=None, bot_settings=None, bot_status=None, autostart=None, drafts=None, reader=None):
        self.store = store
        self.enrollment = enrollment
        self.bot_settings = bot_settings
        self.bot_status = bot_status
        self.autostart = autostart
        self.drafts = drafts
        self.reader = reader
        self.contact_book = ContactBook(store)
        self.policy = PolicyEngine(store)
        self.host = f"127.0.0.1:{port}"
        self.origin = f"http://{self.host}"
        self.auth = DashboardAuth()
        self.templates = Environment(
            loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(default=True),
        )
        self._router = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
        self._router.router.routes.extend([
            Route("/dashboard", self.index),
            Route("/dashboard/unlock", self.unlock, methods=["GET", "POST"]),
            Route("/dashboard/accounts", self.accounts, methods=["GET", "POST"]),
            Route("/dashboard/accounts/enroll", self.enroll, methods=["GET", "POST"]),
            Route("/dashboard/accounts/enroll/state", self.enrollment_state),
            Route("/dashboard/accounts/enroll/qr", self.enrollment_image),
            Route("/dashboard/connect", self.connect, methods=["GET", "POST"]),
            Route("/dashboard/inbox", self.inbox),
            Route("/dashboard/contacts", self.contacts, methods=["GET", "POST"]),
            Route("/dashboard/contacts/export", self.contacts_export),
            Route("/dashboard/tokens", self.tokens, methods=["GET", "POST"]),
            Route("/dashboard/rules", self.rules, methods=["GET", "POST"]),
            Route("/dashboard/activity", self.activity, methods=["GET", "POST"]),
            Route("/dashboard/activity/stream", self.activity_stream),
            Route("/dashboard/activity/export", self.activity_export),
            Route("/dashboard/settings", self.settings, methods=["GET", "POST"]),
            Route("/dashboard/stop", self.stop, methods=["POST"]),
            Mount("/dashboard/assets", app=StaticFiles(directory=ROOT / "static")),
        ])

    def owner_url(self):
        return f"{self.origin}/dashboard/unlock#{self.auth.issue_grant()}"

    async def app(self, scope, receive, send):
        if scope["type"] != "http":
            await self._router(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origins = headers.getlist("origin")

        async def protected_send(message):
            if message["type"] == "http.response.start":
                response = MutableHeaders(scope=message)
                for key, value in SECURITY_HEADERS.items():
                    response[key] = value
            await send(message)

        bad_host = headers.getlist("host") != [self.host]
        if scope["method"] in {"GET", "HEAD"}:
            bad_origin = origins not in ([], [self.origin])
        else:
            bad_origin = origins != [self.origin]
        if bad_host or bad_origin:
            await PlainTextResponse("Доступ отклонён.", status_code=403)(scope, receive, protected_send)
            return
        await self._router(scope, receive, protected_send)

    async def index(self, _request):
        return RedirectResponse("/dashboard/accounts", status_code=303)

    async def unlock(self, request):
        if request.method == "GET":
            return self.render("unlock.html")
        form = await read_form(request)
        codes = form.getlist("code") if form is not None else []
        cookie = self.auth.unlock(codes[0]) if len(codes) == 1 else None
        if cookie is None:
            return PlainTextResponse("Ссылка для входа недействительна или уже использована.", status_code=403)
        response = RedirectResponse("/dashboard/accounts", status_code=303)
        response.set_cookie(
            COOKIE, cookie, max_age=SESSION_SECONDS, path="/dashboard", httponly=True, samesite="strict",
        )
        return response

    def session(self, request):
        return self.auth.session(request.cookies.get(COOKIE))

    async def owner_form(self, request, session):
        form = await read_form(request) if session else None
        if form is None or not self.auth.check_csrf(session, form.getlist("csrf")):
            return None
        if any(len(form.getlist(name)) != 1 for name in form):
            return None
        return form

    def owner_page(self, name, session, *, status_code=200, template=None, **context):
        return self.render(
            template or f"{name}.html", status_code=status_code, csrf=session.csrf, pages=PAGES,
            page=name, title=PAGES[name], section=f"{list(PAGES).index(name) + 1:02}",
            stopped=self.policy.killswitch_active(), address=self.host, **context,
        )

    async def accounts(self, request):
        session = self.session(request)
        if session is None and request.method == "GET":
            return RedirectResponse("/dashboard/unlock", status_code=303)
        error = None
        if request.method == "POST":
            form = await self.owner_form(request, session)
            if form is None:
                return forbidden()
            try:
                self.store.update_account(numeric(form.get("account")), form.get("operation", ""),
                                          label=form.get("label", ""))
                return RedirectResponse("/dashboard/accounts", status_code=303)
            except (ValueError, sqlite3.IntegrityError):
                error = "Не удалось сохранить аккаунт. Проверьте метку и статус."
        accounts = self.store.list_accounts()
        if self.reader is not None:
            accounts = [self.reader.account_diagnostics(account) for account in accounts]
        return self.owner_page("accounts", session, accounts=accounts,
                               can_enroll=self.enrollment is not None, error=error,
                               status_code=400 if error else 200)

    async def enroll(self, request):
        session = self.session(request)
        if session is None:
            return RedirectResponse("/dashboard/unlock", status_code=303) if request.method == "GET" else forbidden()
        if self.enrollment is None:
            return PlainTextResponse("Подключение аккаунтов недоступно.", status_code=503)
        error = None
        if request.method == "POST":
            form = await self.owner_form(request, session)
            if form is None:
                return forbidden()
            operation = form.get("operation")
            try:
                if operation == "start":
                    self.enrollment.start(session.csrf, form.get("label", ""), form.get("method"), form.get("phone", ""))
                elif operation == "cancel":
                    await self.enrollment.cancel(session.csrf)
                elif not self.enrollment.submit(session.csrf, operation, form.get("answer", "")):
                    raise ValueError
                return RedirectResponse("/dashboard/accounts/enroll", status_code=303)
            except (RuntimeError, ValueError):
                error = "Не удалось продолжить. Проверьте метку, номер и реквизиты Telegram API."
        state = self.enrollment.state if self.enrollment.owner == session.csrf else None
        return self.owner_page("accounts", session, template="enroll.html", state=state,
                               error=error, status_code=400 if error else 200)

    async def enrollment_state(self, request):
        session = self.session(request)
        if session is None or self.enrollment is None or self.enrollment.owner != session.csrf:
            return forbidden()
        return PlainTextResponse(self.enrollment.state or "")

    async def enrollment_image(self, request):
        session = self.session(request)
        if session is None or self.enrollment is None or self.enrollment.owner != session.csrf:
            return forbidden()
        if self.enrollment.image is None:
            return PlainTextResponse("QR-код больше недоступен.", status_code=404)
        return Response(self.enrollment.image, media_type="image/svg+xml")

    async def inbox(self, request):
        session = self.session(request)
        if session is None:
            return RedirectResponse("/dashboard/unlock", status_code=303)
        return self.owner_page("inbox", session)

    async def connect(self, request):
        session = self.session(request)
        partial = request.headers.get("HX-Request") == "true"
        if session is None:
            if request.method == "POST" or partial:
                return forbidden()
            return RedirectResponse("/dashboard/unlock", status_code=303)
        token = error = None
        status = 200
        selection = request.query_params.get("client", "codex")
        name = ""
        if request.method == "POST":
            form = await self.owner_form(request, session)
            if form is None:
                return forbidden()
            selection = form.get("client", "")
            name = form.get("name", "")
        if selection not in MCP_CLIENTS:
            return PlainTextResponse("Клиент не найден.", status_code=404)
        if request.method == "POST":
            try:
                token = self.store.create_client(name)
                status = 201
            except (ValueError, sqlite3.IntegrityError):
                error = "Не удалось создать токен. Укажите непустое уникальное имя клиента."
                status = 400
        config = {"selection": selection, "profiles": MCP_CLIENTS, "endpoint": f"{self.origin}/mcp",
                  "token": token, "error": error, "client_name": name or MCP_CLIENTS[selection],
                  "stdio_config": config_text(int(self.host.rsplit(":", 1)[1]), "codex" if selection == "codex" else "json")}
        if partial and request.method == "GET":
            return self.render("connect_config.html", csrf=session.csrf, **config)
        return self.owner_page("connect", session, status_code=status, **config)

    async def tokens(self, request):
        session = self.session(request)
        if session is None and request.method == "GET":
            return RedirectResponse("/dashboard/unlock", status_code=303)
        token = error = None
        status = 200
        if request.method == "POST":
            form = await self.owner_form(request, session)
            if form is None:
                return forbidden()
            try:
                operation = form.get("operation", "create")
                if operation == "create":
                    token = self.store.create_client(form.get("name", ""))
                else:
                    identity = numeric(form.get("client"))
                    if operation == "block":
                        self.store.block_client(identity)
                    elif operation in {"rotate", "revoke"}:
                        token = self.store.rotate_client(identity, revoke=operation == "revoke")
                    else:
                        raise ValueError
                if token is None:
                    return RedirectResponse("/dashboard/tokens", status_code=303)
                status = 201
            except (ValueError, sqlite3.IntegrityError):
                error, status = "Проверьте имя и состояние клиента.", 400
        return self.owner_page("tokens", session, clients=self.store.list_clients(),
                               token=token, error=error, status_code=status)

    async def rules(self, request):
        session = self.session(request)
        if session is None and request.method == "GET":
            return RedirectResponse("/dashboard/unlock", status_code=303)
        error = None
        if request.method == "POST":
            form = await self.owner_form(request, session)
            if form is None:
                return forbidden()
            try:
                client_id = numeric(form.get("client"))
                account_id = numeric(form.get("account"))
                if form.get("operation") == "allow-chat":
                    self.policy.allow_chat(client_id, account_id, numeric(form.get("chat"), signed=True))
                else:
                    action, mode = form.get("action"), form.get("mode")
                    if action in {"delete", "manage"} and mode != "deny":
                        raise ValueError
                    rate = form.get("rate", "").strip()
                    self.policy.set_rule(client_id, account_id, action, mode,
                                         rate_per_hour=numeric(rate) if rate else None)
                return RedirectResponse("/dashboard/rules", status_code=303)
            except (ValueError, sqlite3.IntegrityError):
                error = "Проверьте клиента, аккаунт, действие и лимит."
        with self.store.transaction() as db:
            rules = [dict(row) for row in db.execute(
                """SELECT c.name AS client, a.label AS account, r.action, r.mode, r.rate_per_hour
                   FROM rules AS r JOIN clients AS c ON c.id = r.client_id
                   JOIN accounts AS a ON a.id = r.account_id ORDER BY c.name, a.slot, r.action"""
            )]
            chats = [dict(row) for row in db.execute(
                """SELECT c.name AS client, a.label AS account, x.chat_id FROM chat_allowlist AS x
                   JOIN clients AS c ON c.id = x.client_id
                   JOIN accounts AS a ON a.id = x.account_id ORDER BY c.name, a.slot, x.chat_id"""
            )]
        return self.owner_page("rules", session, rules=rules, chats=chats, clients=self.store.list_clients(),
                               accounts=self.store.list_accounts(), actions=sorted(ACTIONS), modes=sorted(MODES),
                               error=error, status_code=400 if error else 200)

    def audit_rows(self, filters, limit):
        with self.store.transaction() as db:
            return [dict(row) for row in db.execute(
                """SELECT l.id, l.ts, l.action, l.tool, l.chat_id, l.decision, l.reason, l.ok,
                          c.id AS client_id, c.name AS client, c.blocked, a.label AS account
                   FROM audit_log AS l LEFT JOIN clients AS c ON c.id = l.client_id
                   LEFT JOIN accounts AS a ON a.id = l.account_id
                   WHERE (? = '' OR CAST(l.client_id AS TEXT) = ?)
                     AND (? = '' OR CAST(l.account_id AS TEXT) = ?)
                     AND (? = '' OR l.action = ?) AND (? = '' OR l.decision = ?)
                   ORDER BY l.id DESC LIMIT ?""",
                (*(value for value in filters.values() for _ in range(2)), limit),
            )]

    async def activity(self, request):
        session = self.session(request)
        if session is None and request.method == "GET":
            return RedirectResponse("/dashboard/unlock", status_code=303)
        if request.method == "POST":
            form = await self.owner_form(request, session)
            if form is None:
                return forbidden()
            try:
                self.store.block_client(numeric(form.get("client")))
            except ValueError:
                return PlainTextResponse("Клиент не указан.", status_code=400)
            return RedirectResponse("/dashboard/activity", status_code=303)
        filters = activity_filters(request)
        return self.owner_page("activity", session, filters=filters, rows=self.audit_rows(filters, 50),
                               clients=self.store.list_clients(), accounts=self.store.list_accounts())

    async def activity_stream(self, request):
        if self.session(request) is None:
            return forbidden()
        filters = activity_filters(request)

        async def feed():
            previous = None
            while (session := self.session(request)) is not None:
                rows = self.audit_rows(filters, 50)
                if rows != previous:
                    html = self.templates.get_template("audit_rows.html").render(
                        rows=rows, csrf=session.csrf,
                    )
                    yield f"data: {json.dumps(html, ensure_ascii=False)}\n\n"
                    previous = rows
                else:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(2)

        return StreamingResponse(feed(), media_type="text/event-stream")

    async def activity_export(self, request):
        if self.session(request) is None:
            return forbidden()
        columns = ("id", "ts", "client", "account", "action", "tool", "chat_id", "decision", "reason", "ok")
        buffer = StringIO()
        writer = csv.writer(buffer)
        writer.writerow(columns)
        for row in self.audit_rows(activity_filters(request), 10000):
            writer.writerow(spreadsheet_cell(row[column]) for column in columns)
        return Response(buffer.getvalue(), media_type="text/csv; charset=utf-8", headers={
            "Content-Disposition": 'attachment; filename="tgmcp-activity.csv"',
        })

    async def contacts(self, request):
        session = self.session(request)
        if session is None and request.method == "GET":
            return RedirectResponse("/dashboard/unlock", status_code=303)
        error = None
        if request.method == "POST":
            form = await self.owner_form(request, session)
            if form is None:
                return forbidden()
            try:
                account_id, chat_id = numeric(form.get("account")), numeric(form.get("chat"))
                confirmed = form.get("confirmed") == "1"
                if form.get("operation") == "add":
                    self.contact_book.add(account_id, chat_id, form.get("label", ""), confirmed=confirmed)
                elif form.get("operation") == "status":
                    self.contact_book.set_status(account_id, chat_id, form.get("status"), confirmed=confirmed)
                else:
                    raise ValueError
                return RedirectResponse("/dashboard/contacts", status_code=303)
            except ValueError:
                error = "Проверьте аккаунт, точный ID личного чата, отсутствие дубликата и подтверждение согласия."
        return self.owner_page("contacts", session, accounts=self.store.list_accounts(),
                               contacts=self.contact_book.list(), error=error, status_code=400 if error else 200)

    async def contacts_export(self, request):
        if self.session(request) is None:
            return forbidden()
        columns = ("account_id", "account", "chat_id", "label", "status", "consent_confirmed_at",
                   "updated_at", "last_confirmed_at", "confirmed_count", "last_attempt_at", "last_outcome")
        buffer = StringIO()
        writer = csv.writer(buffer)
        writer.writerow(columns)
        for row in self.contact_book.list():
            writer.writerow(spreadsheet_cell(row[column]) for column in columns)
        return Response(buffer.getvalue(), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="tgmcp-contacts.csv"'})

    async def settings(self, request):
        session = self.session(request)
        if session is None and request.method == "GET":
            return RedirectResponse("/dashboard/unlock", status_code=303)
        error = None
        if request.method == "POST":
            form = await self.owner_form(request, session)
            if form is None:
                return forbidden()
            operation = form.get("operation")
            if operation == "resume":
                self.policy.set_killswitch(False)
            elif operation == "update":
                try:
                    self.store.set_dashboard_settings(numeric(form.get("timeout")), numeric(form.get("port")))
                except ValueError:
                    error = "Укажите время от 15 до 180 секунд и порт от 1024 до 65535."
            elif operation in {"send-work-draft", "dismiss-work-draft"} and self.drafts is not None:
                try:
                    if operation == "send-work-draft":
                        await self.drafts.send(form.get("draft_id", ""))
                    else:
                        self.drafts.dismiss(form.get("draft_id", ""))
                except ToolDenied:
                    error = "Черновик недоступен или уже обработан."
            elif operation == "daily-write-limit":
                try:
                    value = form.get("daily_limit", "")
                    if not re.fullmatch(r"[0-9]{1,3}", value):
                        raise ValueError
                    self.policy.set_daily_write_limit(int(value))
                except ValueError:
                    error = "Укажите лимит от 0 до 300."
            elif operation == "bot" and self.bot_settings is not None:
                try:
                    self.bot_settings.set_enabled(form.get("enabled") == "1", form.get("approvals") == "1")
                except ValueError:
                    error = "Сначала настройте токен и ID владельца через configure-bot."
            elif operation == "business-autoreply" and self.bot_settings is not None:
                try:
                    self.bot_settings.set_business_autoreply(form.get("enabled") == "1")
                except ValueError:
                    error = "Включи бот-пульт и разреши отправку для аккаунта владельца в разделе «Аккаунты»."
            elif operation == "autostart" and self.autostart is not None:
                try:
                    self.autostart.set_enabled(form.get("enabled") == "1")
                except (OSError, RuntimeError):
                    error = "Не удалось изменить автозапуск Windows."
            else:
                error = "Неизвестная настройка."
            if error is None:
                return RedirectResponse("/dashboard/settings", status_code=303)
        daily_report = self.policy.daily_write_report()
        contact_state = {(row["account_id"], row["chat_id"]): row for row in self.contact_book.list()}
        work_drafts = self.drafts.list() if self.drafts is not None else None
        if work_drafts is not None:
            for draft in work_drafts:
                draft["contact"] = contact_state.get((draft["account_id"], draft["chat_id"]))
        return self.owner_page("settings", session, timeout=self.store.confirmation_seconds(),
                               daily_report=daily_report,
                               work_drafts=work_drafts,
                               startup_port=self.store.dashboard_port(),
                               bot=self.bot_settings.snapshot() if self.bot_settings is not None else None,
                               business_autoreply=self.bot_settings.business_autoreply() if self.bot_settings else False,
                               bot_status=self.bot_status() if self.bot_status is not None else None,
                               autostart=self.autostart.enabled() if self.autostart is not None else None,
                               data_path=self.store.path.parent, error=error, status_code=400 if error else 200)

    async def stop(self, request):
        session = self.session(request)
        if await self.owner_form(request, session) is None:
            return forbidden()
        self.policy.set_killswitch(True)
        return RedirectResponse("/dashboard/accounts", status_code=303)

    def render(self, name, *, status_code=200, **context):
        return HTMLResponse(self.templates.get_template(name).render(**context), status_code=status_code)


def forbidden():
    return PlainTextResponse("Доступ отклонён.", status_code=403)


def numeric(value, *, signed=False):
    pattern = r"-?[1-9][0-9]{0,18}" if signed else r"[1-9][0-9]{0,18}"
    if value is None or not re.fullmatch(pattern, value):
        raise ValueError
    number = int(value)
    if not -(2**63) <= number < 2**63:
        raise ValueError
    return number


def activity_filters(request):
    return {key: request.query_params.get(key, "")[:40] for key in ("client", "account", "action", "decision")}


def spreadsheet_cell(value):
    if isinstance(value, str) and (value.startswith(("\t", "\r", "\n")) or
                                   value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))):
        return "'" + value
    return value


def combine_apps(mcp, dashboard):
    async def app(scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "lifespan":
            async def receive_lifespan():
                message = await receive()
                if message["type"] == "lifespan.shutdown" and dashboard.enrollment is not None:
                    await dashboard.enrollment.cancel()
                return message

            await mcp(scope, receive_lifespan, send)
            return
        selected = dashboard.app if path == "/dashboard" or path.startswith("/dashboard/") else mcp
        await selected(scope, receive, send)

    return app


async def read_form(request):
    kind = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if kind != "application/x-www-form-urlencoded":
        return None
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 32768:
            return None
        body.extend(chunk)
    try:
        return FormData(parse_qsl(body.decode("utf-8"), keep_blank_values=True, max_num_fields=64))
    except (UnicodeError, ValueError):
        return None
