"""
Svit Editor Installer — вікно інсталятора (pywebview).
Запускається з launcher-а: python3 installer_ui.py <папка Resources>
"""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

RES = Path(sys.argv[1]).resolve()
IS_WIN = sys.platform == "win32"
NO_WINDOW = 0x08000000 if IS_WIN else 0     # CREATE_NO_WINDOW
RESOLVE_EXE = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Blackmagic Design" / "DaVinci Resolve" / \
    "Resolve.exe"
HOME = Path.home() / ".svit-editor"
CONFIG = HOME / "config.json"
# Версія DaVinci, під яку зроблено Svit Editor, і офіційна сторінка завантаження Blackmagic Design.
# З DaVinci 21 скрипти працюють лише в Studio-версії.
DAVINCI_VERSION = "DaVinci Resolve Studio 21"
DAVINCI_URL = "https://www.blackmagicdesign.com/support/family/davinci-resolve-and-fusion"
KEYS_URL = "https://platform.claude.com/settings/keys"
BILLING_URL = "https://platform.claude.com/settings/billing"
LINKS = {"get_davinci": DAVINCI_URL, "keys": KEYS_URL, "billing": BILLING_URL}
PF = HOME / "install-progress.txt"
LOG = HOME / "install.log"


def vlabel(v):
    """Номер, який бачить людина. Технічна нумерація (для оновлень) пішла з 3.0, а для людей
    це перший реліз — 1.0: 3.0 → 1.0, 3.0.1 → 1.0.1, 3.1 → 1.1. Старі 2.x показуються як є."""
    import re
    v = str(v)
    m = re.match(r"^(\d+)(.*)$", v)
    if m and int(m.group(1)) >= 3:
        return f"{int(m.group(1)) - 2}{m.group(2)}"
    return v


def installed_version():
    v = HOME / "VERSION"
    return v.read_text().strip() if v.exists() and (HOME / "app" / "ui.py").exists() else None


def load_cfg():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def has_key():
    return bool((load_cfg().get("api_key") or "").strip())


def open_path(p):
    try:
        if IS_WIN:
            os.startfile(str(p))   # noqa
        else:
            subprocess.run(["open", str(p)])
    except Exception:
        pass


def davinci_installed():
    if IS_WIN:
        return RESOLVE_EXE.exists()
    for base in (Path("/Applications"), Path.home() / "Applications"):
        for name in ("DaVinci Resolve/DaVinci Resolve.app", "DaVinci Resolve Studio/DaVinci Resolve Studio.app",
                     "DaVinci Resolve.app", "DaVinci Resolve Studio.app"):
            if (base / name).exists():
                return True
    return False


CHECK_KEY = r"""
import sys, anthropic
try:
    anthropic.Anthropic(api_key=sys.stdin.read().strip(), timeout=20, max_retries=1).models.list(limit=1)
    print("OK")
except Exception as e:
    print(type(e).__name__ + ": " + str(e)[:300])
"""


def check_key(key):
    """Перевіряє ключ через Python програми (там уже стоїть бібліотека anthropic). (стан, текст)"""
    # на Windows вікно інсталятора вже працює на Python програми (готове середовище з anthropic)
    py = Path(sys.executable) if IS_WIN else HOME / "venv" / "bin" / "python3"
    if not py.exists():
        return "skip", ""
    try:
        r = subprocess.run([str(py), "-c", CHECK_KEY], input=key, capture_output=True, text=True, timeout=40,
                           creationflags=NO_WINDOW)
        out = (r.stdout or r.stderr or "").strip().splitlines()[-1:] or [""]
        out = out[0]
    except Exception as e:
        return "net", str(e)
    if out == "OK":
        return "ok", ""
    if "Authentication" in out or "401" in out or "PermissionDenied" in out:
        return "bad", out
    return "net", out


def log_tail(n=14):
    try:
        return "\n".join(LOG.read_text(encoding="utf-8", errors="ignore").splitlines()[-n:])
    except Exception:
        return ""


class Api:
    def __init__(self):
        self._window = None
        self._proc = None

    def ready(self):
        inst = installed_version()
        return {"version": vlabel((RES / "payload" / "VERSION").read_text().strip()),
                "installed": vlabel(inst) if inst else None,
                "davinci": davinci_installed(), "davinci_version": DAVINCI_VERSION}

    def has_key(self):
        return has_key()

    def save_key(self, key):
        key = (key or "").strip()
        if not key.startswith("sk-ant-"):
            return {"ok": False, "msg": "Ключ має починатися з sk-ant-"}
        state, info = check_key(key)
        if state == "bad":
            return {"ok": False, "msg": "Claude не прийняв цей ключ. Перевір, що скопіював його повністю."}
        cfg = load_cfg()
        cfg["api_key"] = key
        HOME.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            CONFIG.chmod(0o600)
        except Exception:
            pass
        if state == "net":
            return {"ok": True, "msg": "Ключ збережено. Перевірити його зараз не вдалось (немає зв'язку з Claude), "
                                       "програма перевірить при першому монтажі."}
        return {"ok": True, "msg": "Ключ працює" if state == "ok" else "Ключ збережено"}

    def action(self, a):
        if a in ("install", "python"):
            if self._proc and self._proc.poll() is None:
                return
            threading.Thread(target=self._run, args=(a,), daemon=True).start()
        elif a == "davinci":
            try:
                if IS_WIN:
                    if RESOLVE_EXE.exists():
                        subprocess.Popen([str(RESOLVE_EXE)], creationflags=0x00000008)   # DETACHED_PROCESS
                else:
                    for name in ("DaVinci Resolve", "DaVinci Resolve Studio"):
                        if subprocess.run(["open", "-a", name]).returncode == 0:
                            break
            except Exception:
                pass
            threading.Timer(0.3, self._close).start()
        elif a in LINKS:
            import webbrowser
            webbrowser.open(LINKS[a]) if IS_WIN else subprocess.run(["open", LINKS[a]])
        elif a == "log":
            open_path(LOG)
        elif a == "quit":
            threading.Timer(0.1, self._close).start()

    def _close(self):
        try:
            self._window.destroy()
        except Exception:
            pass
        import os
        os._exit(0)

    def _js(self, fn, *args):
        try:
            self._window.evaluate_js(f"S.{fn}(" + ",".join(json.dumps(x, ensure_ascii=False) for x in args) + ")")
        except Exception:
            pass

    def _run(self, mode):
        HOME.mkdir(parents=True, exist_ok=True)
        if PF.exists():
            PF.unlink()
        self._js("started", mode)
        if IS_WIN:
            cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                   "-File", str(RES / "worker.ps1"), mode, str(RES), str(PF)]
        else:
            cmd = ["/bin/bash", str(RES / "worker.sh"), mode, str(RES), str(PF)]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)
        seen, result = 0, None
        while True:
            lines = PF.read_text(encoding="utf-8-sig").splitlines() if PF.exists() else []
            last_p = None
            for ln in lines[seen:]:
                f = ln.split("|")
                if f[0] == "P":
                    last_p = f
                elif f[0] in ("D", "E"):
                    result = f
            seen = len(lines)
            if last_p:
                self._js("progress", int(last_p[1]), last_p[2], "|".join(last_p[3:]))
            if result:
                break
            if self._proc.poll() is not None:
                time.sleep(0.4)
                if PF.exists() and len(PF.read_text(encoding="utf-8-sig").splitlines()) > seen:
                    continue
                break
            time.sleep(0.25)
        if not result:
            self._js("error", "Встановлення зупинилось неочікувано.", log_tail())
        elif result[0] == "D":
            self._js("done", vlabel(result[1]), result[2])
        elif result[1] == "nopython":
            self._js("needPython")
        else:
            self._js("error", "|".join(result[2:]), log_tail())


def polish():
    if sys.platform != "darwin":
        return
    try:
        from AppKit import NSApplication, NSImage, NSAppearance
        from PyObjCTools import AppHelper

        def apply():
            app = NSApplication.sharedApplication()
            try:   # готовий Python не є «додатком» macOS — явно робимо вікно звичайною програмою з фокусом
                app.setActivationPolicy_(0)   # NSApplicationActivationPolicyRegular
            except Exception:
                pass
            icon = RES / "icon.png"
            if icon.exists():
                app.setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(icon)))
            app.setAppearance_(NSAppearance.appearanceNamed_("NSAppearanceNameDarkAqua"))
            app.activateIgnoringOtherApps_(True)
        AppHelper.callAfter(apply)
    except Exception:
        pass


def main():
    if IS_WIN:
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SadSvit.SvitEditor.Installer")
        except Exception:
            pass
    try:
        from Foundation import NSBundle
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = "Svit Editor"
    except Exception:
        pass
    import webview
    api = Api()
    win = webview.create_window("Svit Editor", url=str(RES / "installer.html"), js_api=api,
                                width=640, height=600, resizable=True, min_size=(600, 560), background_color="#111114")
    api._window = win
    webview.start(polish)


if __name__ == "__main__":
    main()
