"""Platform-specific paths and fail-closed support boundaries."""
import os
import stat
import sys
from pathlib import Path

SUPPORTED = {"win32", "darwin", "linux"}
WINDOWS_COMMANDS = {"create-bound-history-client", "rotate-bound-history-client",
                    "configure-bound-history-username", "configure-agent", "agent-login", "configure-bot",
                    "configure-owner-chat", "disable-owner-chat"}


def runtime_platform():
    if sys.platform not in SUPPORTED:
        raise RuntimeError("PLATFORM_UNSUPPORTED")
    return sys.platform


def require_supported_command(platform, args):
    if platform != "win32" and (args.command in WINDOWS_COMMANDS or getattr(args, "tray", False)):
        raise RuntimeError("WINDOWS_FEATURE_UNAVAILABLE")


def data_directory(platform, environ, home):
    if platform == "win32":
        appdata = environ.get("APPDATA")
        if not appdata or not Path(appdata).is_absolute():
            raise RuntimeError("WINDOWS_APPDATA_REQUIRED")
        return Path(appdata) / "tgmcp"
    if not home.is_absolute():
        raise RuntimeError("HOME_PATH_NOT_ABSOLUTE")
    if platform == "darwin":
        return home / "Library/Application Support/tgmcp"
    if platform == "linux":
        xdg = environ.get("XDG_DATA_HOME")
        if xdg and not Path(xdg).is_absolute():
            raise RuntimeError("XDG_DATA_HOME_ABSOLUTE_REQUIRED")
        return (Path(xdg) if xdg else home / ".local/share") / "tgmcp"
    raise RuntimeError("PLATFORM_UNSUPPORTED")


def validate_private_stat(details, uid, *, directory):
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(details.st_mode) or details.st_uid != uid or stat.S_IMODE(details.st_mode) & 0o077:
        raise RuntimeError("POSIX_STATE_NOT_PRIVATE")


def prepare_private_posix(directory):
    os.umask(0o077)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    uid = os.getuid()
    validate_private_stat(directory.lstat(), uid, directory=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = directory / ("state.db" + suffix)
        try:
            details = path.lstat()
        except FileNotFoundError:
            continue
        validate_private_stat(details, uid, directory=False)


def state_path(platform):
    home = None if platform == "win32" else Path.home()
    directory = data_directory(platform, os.environ, home)
    if platform != "win32":
        prepare_private_posix(directory)
    return directory / "state.db"
