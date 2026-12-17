"""Prepare the bundled MCP in a project-local environment, without starting Telegram."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

REQUIRED = {"pyproject.toml", "uv.lock", "setup_tgmcp.py",
            "Setup-Tgmcp.cmd", "Start-Tgmcp.cmd", "Configure-Tgmcp.cmd", "SETUP-RU.md",
            "Setup-Tgmcp.sh", "Start-Tgmcp.sh", "Configure-Tgmcp.sh", "Check-Tgmcp.sh", "check_posix.py", "POSIX-RU.md",
            "src/tgmcp/__init__.py", "src/tgmcp/__main__.py"}
ROOT_FILES = {name for name in REQUIRED if "/" not in name}


class SetupError(Exception):
    pass


def verify_bundle(root):
    root = root.resolve()
    try:
        manifest = json.loads((root / "MANIFEST.json").read_text(encoding="utf-8"))
        files = manifest["files"]
        if manifest["format"] != 1 or not isinstance(files, dict) or not REQUIRED <= files.keys():
            raise SetupError("INVALID_MANIFEST")
        for name, digest in files.items():
            posix = PurePosixPath(name)
            if (posix.is_absolute() or str(posix) != name or "\\" in name or ":" in name
                    or ".." in posix.parts or not (name in ROOT_FILES or name.startswith("src/tgmcp/"))
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise SetupError("INVALID_MANIFEST")
            path = root.joinpath(*posix.parts)
            if not path.is_file() or path.resolve() != path:
                raise SetupError("PAYLOAD_PATH_INVALID")
            if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                raise SetupError("PAYLOAD_CHECKSUM_MISMATCH")
        actual = set()
        for path in (root / "src/tgmcp").rglob("*"):
            if path.is_symlink() or path.is_junction():
                raise SetupError("PAYLOAD_PATH_INVALID")
            if "__pycache__" not in path.parts and path.is_file():
                actual.add(path.relative_to(root).as_posix())
        if actual != {name for name in files if name.startswith("src/tgmcp/")}:
            raise SetupError("PAYLOAD_FILE_LIST_MISMATCH")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise SetupError("INVALID_BUNDLE") from error
    return manifest


def find_uv(root, search_path, *, platform=None):
    platform = sys.platform if platform is None else platform
    root = root.resolve()
    for entry in search_path.split(os.pathsep):
        directory = Path(entry.strip('"'))
        if not directory.is_absolute():
            continue
        path = directory / ("uv.exe" if platform == "win32" else "uv")
        if not path.is_file():
            continue
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            return resolved
    return None


def verify_installed_payload(manifest, venv, platform):
    relative = "Lib/site-packages/tgmcp" if platform == "win32" else "lib/python3.13/site-packages/tgmcp"
    runtime = venv / relative
    expected = {name.removeprefix("src/tgmcp/"): digest for name, digest in manifest["files"].items()
                if name.startswith("src/tgmcp/")}
    if not runtime.is_dir() or runtime.resolve() != runtime:
        raise SetupError("INSTALLED_PAYLOAD_MISMATCH")
    actual = set()
    for path in runtime.rglob("*"):
        if path.is_symlink() or path.is_junction():
            raise SetupError("INSTALLED_PAYLOAD_MISMATCH")
        if "__pycache__" in path.parts or not path.is_file():
            continue
        name = path.relative_to(runtime).as_posix()
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected.get(name):
            raise SetupError("INSTALLED_PAYLOAD_MISMATCH")
        actual.add(name)
    if actual != expected.keys():
        raise SetupError("INSTALLED_PAYLOAD_MISMATCH")


def setup_bundle(root, uv, *, runner=subprocess.run, platform=None):
    platform = sys.platform if platform is None else platform
    if platform not in {"win32", "linux", "darwin"}:
        raise SetupError("PLATFORM_UNSUPPORTED")
    root = root.resolve()
    manifest = verify_bundle(root)
    venv = root / ".venv"
    cache = root / ".uv-cache"
    if any(path.resolve() != path or path.is_symlink() or path.is_junction() for path in (venv, cache)):
        raise SetupError("ENVIRONMENT_PATH_INVALID")
    env = os.environ.copy()
    for name in ("VIRTUAL_ENV", "UV_ACTIVE", "PYTHONPATH", "PYTHONHOME", "UV_PROJECT", "UV_WORKING_DIR"):
        env.pop(name, None)
    env["UV_PROJECT_ENVIRONMENT"] = str(venv)
    env["UV_CACHE_DIR"] = str(cache)
    # Build from a fresh verified snapshot; a previous setuptools build directory
    # may otherwise retain old files when ZIP timestamps are reproducible.
    with TemporaryDirectory(prefix=".setup-build-", dir=root) as directory:
        stage = Path(directory)
        for name in (*manifest["files"], "MANIFEST.json"):
            target = stage / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, target)
        if verify_bundle(stage) != manifest:
            raise SetupError("PAYLOAD_CHANGED_DURING_SETUP")
        command = [str(uv), "--native-tls", "--directory", str(stage),
                   "sync", "--locked", "--no-dev", "--no-editable",
                   "--reinstall-package", "tgmcp", "--no-python-downloads",
                   "--python", str(Path(sys.executable).resolve())]
        if runner(command, cwd=stage, env=env, check=False).returncode:
            raise SetupError("SYNC_FAILED")
    verify_installed_payload(manifest, venv, platform)
    python = venv / ("Scripts/python.exe" if platform == "win32" else "bin/python")
    if not python.is_file():
        raise SetupError("ENVIRONMENT_NOT_READY")
    smoke_env = env | {"APPDATA": str(venv / "setup-smoke-appdata"),
                       "LOCALAPPDATA": str(venv / "setup-smoke-localappdata")}
    if platform != "win32":
        smoke_env.update(HOME=str(venv / "setup-smoke-home"), XDG_DATA_HOME=str(venv / "setup-smoke-data"))
    if runner([str(python), "-I", "-m", "tgmcp", "--help"],
              cwd=root, env=smoke_env, check=False).returncode:
        raise SetupError("CLI_CHECK_FAILED")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="Only verify payload, without installing")
    args = parser.parse_args(argv)
    root = Path(__file__).resolve().parent
    try:
        verify_bundle(root)
        if args.verify:
            print("Bundle integrity OK")
            return 0
        if sys.platform not in {"win32", "linux", "darwin"} or sys.version_info[:2] != (3, 13):
            raise SetupError("SUPPORTED_PLATFORM_PYTHON_3_13_REQUIRED")
        uv = find_uv(root, os.environ.get("PATH", ""))
        if not uv:
            raise SetupError("UV_REQUIRED: https://docs.astral.sh/uv/getting-started/installation/")
        setup_bundle(root, uv)
        if sys.platform == "win32":
            print("MCP package ready. Start-Tgmcp.cmd opens the owner dashboard.")
            print("For a new account, first run Configure-Tgmcp.cmd.")
        else:
            print("MCP source candidate ready. Run sh Start-Tgmcp.sh after native keyring setup.")
            print("For a new account, first run sh Configure-Tgmcp.sh.")
        print("Stop any old MCP yourself before starting.")
        return 0
    except (SetupError, OSError) as error:
        print(f"Setup stopped: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
