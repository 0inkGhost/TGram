import argparse
import asyncio
import os
import re
import sys
from getpass import getpass
from pathlib import Path

from .db import Store
from .platform_support import require_supported_command, runtime_platform, state_path


def _console():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("INTERACTIVE_CONSOLE_REQUIRED")


def _qr(url):
    import qrcode

    print("Telegram → Настройки → Устройства → Подключить устройство")
    qr = qrcode.QRCode(border=2)
    qr.add_data(url)
    qr.print_ascii(tty=False, invert=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="tgmcp")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("configure")
    commands.add_parser("status").add_argument("--json",action="store_true")
    commands.add_parser("logs").add_argument("-n","--limit",type=int,default=50)
    commands.add_parser("stop")
    commands.add_parser("version")
    learn_style = commands.add_parser("learn-style")
    learn_style.add_argument("--account", required=True)
    learn_style.add_argument("--limit-per-chat", type=int)
    configure_agent = commands.add_parser("configure-agent")
    configure_agent.add_argument("--codex", type=Path, required=True)
    configure_agent.add_argument("--workspace", type=Path, required=True)
    configure_chat = commands.add_parser("configure-owner-chat")
    configure_chat.add_argument("--account", required=True)
    configure_chat.add_argument("--chat", type=int, required=True)
    configure_chat.add_argument("--topic", type=int, default=0)
    configure_chat.add_argument("--style", default="Коротко, разговорно, без канцелярита. На языке поручения.")
    disable_chat = commands.add_parser("disable-owner-chat")
    disable_chat.add_argument("--chat", type=int, required=True)
    disable_chat.add_argument("--topic", type=int, default=0)
    agent_login = commands.add_parser("agent-login")
    agent_login.add_argument("--device-auth", action="store_true")
    configure_bot = commands.add_parser("configure-bot")
    configure_bot.add_argument("--owner-id", type=int, required=True)
    configure_bot.add_argument("--token-file", type=Path)
    configure_bot.add_argument("--trust-windows-ca", action="store_true",
                               help="Доверять системным центрам сертификации Windows, включая локальные")
    login = commands.add_parser("login")
    login.add_argument("--label", required=True)
    login.add_argument("--method", required=True, choices=("phone", "qr"))
    clients = commands.add_parser("create-client")
    clients.add_argument("name")
    public = commands.add_parser("create-public-client")
    public.add_argument("name")
    public.add_argument("--account", required=True, help="Label of the Telegram account")
    public.add_argument("--channel", required=True, type=int, help="Marked numeric Telegram channel ID")
    public.add_argument("--post", required=True, type=int, help="Post ID within the broadcast channel")
    bound = commands.add_parser("create-bound-history-client")
    bound.add_argument("name")
    bound.add_argument("--account-id", required=True, type=int)
    bound.add_argument("--peer-id", required=True, type=int)
    rotate_bound = commands.add_parser("rotate-bound-history-client")
    rotate_bound.add_argument("--client-id", required=True, type=int)
    bound_username = commands.add_parser("configure-bound-history-username")
    bound_username.add_argument("--client-id", required=True, type=int)
    bound_username.add_argument("--username", required=True, help="Username for the assigned Telegram peer")
    for command in (bound, rotate_bound):
        command.add_argument("--credential-name", required=True, help="New entry in Windows Credential Manager")
    commands.add_parser("clients", help="Показать ID и имена активных клиентов без ключей")
    access = commands.add_parser("tools-access", help="Расширенные команды одного клиента и аккаунта")
    access.add_argument("--client-id", type=int, required=True)
    access.add_argument("--account", required=True)
    access.add_argument("--level", choices=("off", "read", "write", "full"), required=True)
    live = commands.add_parser("live-access", help="Поток событий и автоматическое обнаружение диалогов")
    live.add_argument("--client-id", type=int, required=True)
    live.add_argument("--account", required=True)
    live.add_argument("--mode", choices=("off", "events", "dialogs"), required=True)
    owner = commands.add_parser("server-owner", help="Локальное управление сервером Linux")
    owner.add_argument("operation", choices=("list", "link", "approve", "deny"))
    owner.add_argument("request", nargs="?")
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int)
    serve.add_argument("--open-dashboard", action="store_true", help="Открыть панель владельца")
    serve.add_argument("--tray", action="store_true", help="Показать значок в трее Windows")
    stdio = commands.add_parser("stdio", help="Подключить локальный MCP-клиент через stdin/stdout")
    stdio.add_argument("--port", type=int, default=8765)
    stdio.add_argument("--no-start", action="store_true",help="Require an already running server")
    config = commands.add_parser("config", help="Напечатать конфигурацию stdio без токена")
    config.add_argument("--port", type=int, default=8765)
    config.add_argument("--client", choices=("codex", "json"), default="codex")
    check = commands.add_parser("check-read")
    check.add_argument("--port", type=int, default=8765)
    check.add_argument("--account", required=True, help="Метка тестового аккаунта")
    args = parser.parse_args(argv)

    try:
        if args.command in {"version", "status", "logs", "stop"}:
            import json

            from . import lifecycle

            if args.command == "version":
                print(lifecycle.BUILD)
                return 0
            path = state_path(runtime_platform())
            if not path.is_file() and args.command == "status":
                print('{"running":false,"accounts":[]}' if args.json else "MCP offline")
                return 3
            store = Store(path, existing_only=True)
            if args.command == "status":
                info = lifecycle.status(store)
                print(json.dumps(info, indent=None if args.json else 2))
                return 0 if info["running"] else 3
            if args.command == "stop":
                _console()
                if not lifecycle.stop(store):
                    print("MCP offline")
                    return 3
                print("MCP stopped")
                return 0
            for line in lifecycle.logs(store, args.limit):
                print(json.dumps(line))
            return 0
        if args.command in {"stdio", "config"}:
            from .stdio_bridge import config_text, run_stdio

            if args.command == "config":
                print(config_text(args.port, args.client))
            else:
                run_stdio(
                    args.port,
                    os.environ.get("TGMCP_TOKEN"),
                    sys.stdin.buffer,
                    sys.stdout.buffer,
                    autostart=not args.no_start and sys.platform == "win32",
                )
            return 0
        if args.command == "check-read":
            _console()
            from .read_probe import check_saved_messages

            count = asyncio.run(check_saved_messages(
                args.port, getpass("Токен MCP: "), args.account,
            ))
            print(f"Проверка чтения прошла. Сообщений в ответе: {count}.")
            return 0

        platform = runtime_platform()
        require_supported_command(platform, args)
        if args.command in {"clients", "tools-access", "live-access"}:
            _console()
        key_file = os.environ.get("TGMCP_SERVER_KEY_FILE")
        if args.command == "server-owner":
            _console()
            if platform != "linux" or not key_file:
                raise RuntimeError("HEADLESS_LINUX_REQUIRED")
            import json

            from .approval_window import _visible
            from .headless import console

            command = args.operation
            if command in ("approve", "deny"):
                if not re.fullmatch("[0-9a-f]{32}", args.request or ""):
                    raise ValueError("REQUEST_ID_REQUIRED")
                command += " " + args.request
            result = asyncio.run(console(state_path(platform), command))
            if result is False:
                raise RuntimeError("REQUEST_EXPIRED")
            print(result if command == "link" else _visible(json.dumps(result, ensure_ascii=False, indent=2)))
            return 0
        store = Store(state_path(platform))
        if args.command in {"create-bound-history-client", "rotate-bound-history-client"}:
            from .secrets import bound_history_delivery

            deliver = bound_history_delivery(store, args.credential_name)
            if args.command == "create-bound-history-client":
                client_id = store.create_bound_history_client(args.name, args.account_id, args.peer_id, deliver=deliver)
            else:
                client_id = args.client_id
                store.rotate_bound_history_client(client_id, deliver=deliver)
            print(f"BOUND_HISTORY_CREDENTIAL_SAVED {client_id}")
            return 0
        if args.command == "configure-bound-history-username":
            store.set_bound_history_username(args.client_id, args.username)
            print("BOUND_HISTORY_USERNAME_SAVED")
            return 0
        if args.command == "clients":
            with store.transaction() as db:
                for cid, name in db.execute("SELECT id,name FROM clients WHERE blocked=0 ORDER BY id"):
                    print(f"{cid}  {''.join(c for c in name if c.isprintable())}")
            return 0
        if args.command == "live-access":
            from .live import configure_live

            profile = store.account(args.account)
            if profile is None:
                raise ValueError("ACCOUNT_NOT_FOUND")
            configure_live(store, args.client_id, profile.id, args.mode)
            print(f"Клиент {args.client_id}, аккаунт {profile.id}, режим {args.mode}")
            return 0
        if args.command == "tools-access":
            from .extended import configure_access

            profile = store.account(args.account)
            if profile is None:
                raise ValueError("ACCOUNT_NOT_FOUND")
            configure_access(store, args.client_id, profile.id, args.level)
            print(f"Клиент {args.client_id}, аккаунт {profile.id}, расширенные инструменты {args.level}")
            return 0
        if args.command == "configure-owner-chat":
            store.configure_owner_chat(args.account, args.chat, args.topic, args.style)
            print("Чат подключён. Ответы отправляются после подтверждения.")
            return 0
        if args.command == "disable-owner-chat":
            store.disable_owner_chat(args.chat, args.topic)
            print("Вызов бота в чате отключён.")
            return 0
        if args.command == "agent-login":
            _console()
            from .agent_bridge import login_agent

            return login_agent(store, device_auth=args.device_auth)
        if args.command == "configure-agent":
            from .agent_bridge import configure_agent as save_agent_configuration

            home = save_agent_configuration(store, args.codex, args.workspace)
            print(f"CODEX_HOME: {home}")
            return 0
        if args.command == "create-client":
            _console()
            print(store.create_client(args.name))
            return 0
        if args.command == "create-public-client":
            _console()
            print(store.create_public_client(args.name, args.account, args.channel, args.post))
            return 0

        from .secrets import SessionCipher, platform_vault
        from .style_profile import StyleProfiles

        if key_file:
            from .headless import vault
            cipher = SessionCipher(vault(store.path.parent, Path(key_file)), store)
        else:
            cipher = SessionCipher(platform_vault(platform), store)
        if args.command == "learn-style":
            from .telegram import TelegramReads

            async def learn():
                reader = TelegramReads(cipher)
                try:
                    return await StyleProfiles(cipher).learn(
                        args.account, reader.style_samples, limit=args.limit_per_chat,
                        progress=lambda chats, count: print(f"Обработано: {count} сообщений, {chats} чатов.", flush=True),
                    )
                finally:
                    await reader.close()

            chats, count = asyncio.run(learn())
            print(f"Профиль сохранён: {count} исходящих сообщений в {chats} чатах.")
            return 0
        if args.command == "configure-bot":
            from .bot_runtime import BotSettings

            bot_settings = BotSettings(cipher)
            if args.token_file is None:
                _console()
                token = getpass("Токен от BotFather: ")
            else:
                with args.token_file.open("r", encoding="utf-8-sig") as delivered:
                    token = delivered.read(256).strip()
            bot_settings.configure(args.owner_id, token, windows_trust=args.trust_windows_ca)
            print("Токен сохранён. Бот включается в разделе Settings.")
            return 0
        if args.command == "configure":
            _console()
            cipher.save_api_credentials(int(getpass("Telegram api_id: ")), getpass("Telegram api_hash: "))
            return 0
        if args.command == "login":
            _console()
            from .telegram import create_client, enroll

            phone = getpass("Номер Telegram (+код страны): ") if args.method == "phone" else None
            if phone is not None and not re.fullmatch(r"\+[1-9][0-9]{5,14}", phone):
                raise ValueError("TELEGRAM_PHONE_INVALID")
            client = create_client(None, cipher.api_credentials(), login=True)
            asyncio.run(enroll(
                client, store, cipher, label=args.label, phone=phone,
                read_code=lambda: getpass("Код Telegram: "),
                read_password=lambda: getpass("Пароль 2FA: "), show_qr=_qr,
            ))
            print("Аккаунт подключён.")
            return 0

        import uvicorn

        from .approval_window import DesktopApproval
        from .dashboard.app import Dashboard, combine_apps
        from .dashboard.enrollment import Enrollment
        from .mcp_server import create_app
        from .read import ReadGateway
        from .telegram import TelegramReads
        from .work_drafts import WorkDrafts
        from .write import WriteGateway

        port = store.dashboard_port() if args.port is None else args.port
        if not 1024 <= port <= 65535:
            raise ValueError("PORT_INVALID")
        gateway = ReadGateway(store, TelegramReads(cipher), phone_digest=cipher.phone_digest)
        bot = bot_settings = autostart = bot_status = None
        if key_file:
            from .headless import ServerApproval
            approval = ServerApproval()
        else:
            approval = DesktopApproval()
        if platform == "win32":
            from .agent_bridge import configured_bridge
            from .bot_runtime import BotRuntime, BotSettings
            from .business_media import TelegramVoiceTranscriber
            from .control_bot import ApprovalChannels
            from .tray import WindowsAutostart

            try:
                agent = configured_bridge(store)
            except (OSError, ValueError, RuntimeError):
                print("AGENT_CONFIGURATION_INVALID", file=sys.stderr)
                agent = None
            bot_settings = BotSettings(cipher)
            bot = BotRuntime(bot_settings, agent=agent, voice_transcriber=TelegramVoiceTranscriber(cipher))
            bot.style_profiles = StyleProfiles(cipher)
            bot_status = lambda: bot.status
            autostart = WindowsAutostart()
            approval = ApprovalChannels(approval, bot.approve)
        writer = WriteGateway(gateway, approval)
        drafts = WorkDrafts(writer)
        dashboard = Dashboard(store, port=port, enrollment=Enrollment(store, cipher),
                              bot_settings=bot_settings, bot_status=bot_status,
                              autostart=autostart, drafts=drafts, reader=gateway)
        if bot is not None:
            bot.owner_writer = writer
        mcp = create_app(gateway, port=port, writer=writer, drafts=drafts)
        config = uvicorn.Config(combine_apps(mcp, dashboard), host="127.0.0.1", port=port,
                                access_log=False, proxy_headers=False, ws="none", timeout_graceful_shutdown=5,
                                log_config=None if sys.stderr is None else uvicorn.config.LOGGING_CONFIG)
        server = uvicorn.Server(config)
        from .lifecycle import lock
        with lock(store,"daemon") as free:
            if not free:
                raise RuntimeError("DAEMON_ALREADY_RUNNING")
            if key_file:
                from .headless import console_server

                async def headless():
                    async with await console_server(store.path, approval, dashboard):
                        await _serve(server, dashboard, bot, args)
                asyncio.run(headless())
            else:
                asyncio.run(_serve(server, dashboard, bot, args))
        return 0
    except KeyboardInterrupt:
        return 130
    # Keep upstream tracebacks out of the console, which may be captured by MCP clients.
    except Exception as error:  # noqa: BLE001
        code = str(error)
        print(code if re.fullmatch(r"[A-Z][A-Z0-9_]+", code) else
              f"TGMCP_FAILED ({type(error).__name__})", file=sys.stderr)
        return 1


async def _serve(server, dashboard, bot, args):
    import webbrowser
    from contextlib import suppress

    tray = None
    loop = asyncio.get_running_loop()

    async def open_dashboard():
        if not await asyncio.to_thread(webbrowser.open, dashboard.owner_url()):
            print("DASHBOARD_BROWSER_UNAVAILABLE", file=sys.stderr)

    async def desktop():
        nonlocal tray
        while not server.started:
            await asyncio.sleep(0.02)
        if args.tray:
            from .tray import Tray

            tray = Tray(loop, dashboard.policy, lambda: loop.create_task(open_dashboard()),
                        lambda: setattr(server, "should_exit", True))
            tray.start()
        if args.open_dashboard:
            await open_dashboard()

    from .lifecycle import monitor
    background = [asyncio.create_task(desktop())]
    if hasattr(dashboard, "store"):
        background.append(asyncio.create_task(monitor(dashboard.store, server)))
    if bot is not None:
        background.append(asyncio.create_task(bot.run()))
    try:
        await server.serve()
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        if bot is not None and bot.agent is not None:
            await bot.agent.stop()
        if tray is not None:
            with suppress(Exception):
                await asyncio.to_thread(tray.close)


if __name__ == "__main__":
    raise SystemExit(main())
