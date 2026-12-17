import asyncio
import ctypes
import os
import subprocess
import sys
from ctypes import wintypes
from pathlib import Path

_START_GATE = """import os, subprocess, sys
if os.read(0, 1) != b'G':
    raise SystemExit(2)
raise SystemExit(subprocess.call(sys.argv[1:]))
"""


def agent_environment(home, host_environment=None):
    source = os.environ if host_environment is None else host_environment
    host = {key.upper(): value for key, value in source.items()}
    windows = Path(host["SYSTEMROOT"])
    if not windows.is_absolute() or not home.is_absolute():
        raise ValueError("AGENT_PATH_NOT_ABSOLUTE")
    temporary = home / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    return {
        "SystemRoot": str(windows),
        "WINDIR": str(windows),
        "SystemDrive": windows.drive,
        "ComSpec": str(windows / "System32" / "cmd.exe"),
        "PATH": str(windows / "System32"),
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home),
        "LOCALAPPDATA": str(home),
        "CODEX_HOME": str(home),
        "TEMP": str(temporary),
        "TMP": str(temporary),
    }


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("per_process_time", ctypes.c_int64),
        ("per_job_time", ctypes.c_int64),
        ("flags", wintypes.DWORD),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_processes", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io_counters", ctypes.c_uint64 * 6),
        ("process_memory", ctypes.c_size_t),
        ("job_memory", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class _WindowsJob:
    def __init__(self):
        if os.name != "nt":
            raise RuntimeError("WINDOWS_AGENT_REQUIRED")
        api = self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
        api.CreateJobObjectW.restype = wintypes.HANDLE
        api.SetInformationJobObject.argtypes = (
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        )
        api.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
        api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        api.OpenProcess.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.handle = api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())

        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def bind(self, pid):
        process = self.api.OpenProcess(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not self.api.AssignProcessToJobObject(self.handle, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self.api.CloseHandle(process)

    def close(self):
        if self.handle is not None:
            if not self.api.CloseHandle(self.handle):
                raise ctypes.WinError(ctypes.get_last_error())
            self.handle = None


class OwnedAgentProcess:
    def __init__(self, process, job):
        self.process = process
        self.job = job

    async def close(self):
        self.job.close()
        self.process.stdin.close()
        await asyncio.wait_for(self.process.wait(), 5)


async def launch_owned(executable, args, workspace, environment):
    if not executable.is_absolute() or executable.suffix.lower() != ".exe" or not workspace.is_absolute():
        raise ValueError("AGENT_LAUNCH_PATH_INVALID")
    # A Windows venv redirector can spawn Python before bind(). Launch the
    # actual interpreter so the start gate and all descendants share this job.
    launcher = Path(sys._base_executable if sys.prefix != sys.base_prefix else sys.executable)
    if launcher.name.lower() == "pythonw.exe":
        # The windowed tray stays hidden, but the gate must pass stdio to Codex.
        launcher = launcher.with_name("python.exe")
        if not launcher.is_file():
            raise RuntimeError("AGENT_CONSOLE_PYTHON_MISSING")
    job = _WindowsJob()
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            str(launcher), "-I", "-S", "-B", "-c", _START_GATE, str(executable), *args,
            cwd=workspace, env=environment, creationflags=subprocess.CREATE_NO_WINDOW,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            limit=2**20,
        )
        job.bind(process.pid)
        # The wrapper cannot start Codex before association with the noninheritable job.
        process.stdin.write(b"G")
        await process.stdin.drain()
        return OwnedAgentProcess(process, job)
    except BaseException:
        job.close()
        if process is not None:
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 5)
        raise
