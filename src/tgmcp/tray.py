import sys
from pathlib import Path
from subprocess import list2cmdline
from threading import Thread


class WindowsAutostart:
    KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
    VALUE = "tgmcp"

    def __init__(self):
        executable = Path(sys.executable).with_name("pythonw.exe")
        self.command = list2cmdline([str(executable), "-B", "-I", "-m", "tgmcp", "serve", "--tray"])
        self.available = executable.is_file()

    def _current(self, registry):
        try:
            with registry.OpenKey(registry.HKEY_CURRENT_USER, self.KEY) as key:
                return registry.QueryValueEx(key, self.VALUE)[0]
        except FileNotFoundError:
            return None

    def enabled(self):
        import winreg

        return self.available and self._current(winreg) == self.command

    def set_enabled(self, enabled):
        import winreg

        if not self.available:
            raise RuntimeError("AUTOSTART_UNAVAILABLE")
        previous = self._current(winreg)
        if previous not in (None, self.command):
            raise RuntimeError("AUTOSTART_CONFLICT")
        if enabled and previous is None:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, self.KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, self.VALUE, 0, winreg.REG_SZ, self.command)
        elif not enabled and previous == self.command:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, self.VALUE)


class Tray:
    def __init__(self, loop, policy, open_dashboard, exit_daemon):
        import pystray
        from PIL import Image, ImageDraw

        image = Image.new("RGBA", (64, 64))
        drawing = ImageDraw.Draw(image)
        drawing.rounded_rectangle((3, 3, 61, 61), radius=12, fill="#ff5d6c")
        drawing.rectangle((16, 18, 48, 25), fill="#181513")
        drawing.rectangle((28, 25, 36, 47), fill="#181513")

        def stop():
            policy.set_killswitch(True)

        def enqueue(callback):
            def clicked(_icon, _item):
                loop.call_soon_threadsafe(callback)

            return clicked

        self.icon = pystray.Icon("tgmcp", image, "Telegram MCP", pystray.Menu(
            pystray.MenuItem(lambda _: "Доступ остановлен" if policy.killswitch_active() else "Доступ работает",
                             None, enabled=False),
            pystray.MenuItem("Открыть дашборд", enqueue(open_dashboard), default=True),
            pystray.MenuItem("STOP ALL", enqueue(stop)),
            pystray.MenuItem("Выход", enqueue(exit_daemon)),
        ))
        self.thread = Thread(target=self.icon.run, name="tgmcp-tray", daemon=True)

    def start(self):
        self.thread.start()

    def close(self):
        self.icon.stop()
        self.thread.join(timeout=3)
