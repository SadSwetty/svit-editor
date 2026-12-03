"""Svit Editor — встановлення оновлення на Windows без PowerShell.

Запуск:  python winupdate.py <папка installer з пакета оновлення> <файл прогресу>
Пише у файл прогресу ті самі рядки, що й worker.ps1:  P|відсоток|крок|повідомлення   E|код|текст   D|версія|update

Навіщо окремо від worker.ps1: Windows Defender іноді помилково вважає великий PowerShell-скрипт інсталятора
загрозою і не дає його навіть розпакувати («Operation did not complete successfully because the file contains
a virus»). Для оновлення PowerShell не потрібен: лише скопіювати файли програми, а середовище — лише якщо
змінився його номер. Тільки стандартна бібліотека Python.
"""
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

HOME = Path.home() / ".svit-editor"
REPO = "SadSwetty/svit-editor"
NO_WINDOW = 0x08000000
LOG = HOME / "install.log"


def log(m):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(str(m) + "\r\n")
    except Exception:
        pass


class Prog:
    def __init__(self, pf):
        self.pf = Path(pf)
        self.pf.write_text("", encoding="utf-8")

    def _w(self, line):
        with open(self.pf, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def p(self, pct, step, msg):
        self._w("P|%d|%s|%s" % (int(pct), step, msg))

    def err(self, step, msg):
        log("ПОМИЛКА: " + msg)
        self._w("E|%s|%s" % (step, msg))

    def done(self, ver):
        self._w("D|%s|update" % ver)


def read(p, default=""):
    try:
        return Path(p).read_text(encoding="utf-8-sig").strip()
    except Exception:
        return default


def scripts_dir():
    ad = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(ad) / "Blackmagic Design" / "DaVinci Resolve" / "Support" / "Fusion" / "Scripts" / "Utility"


def runtime_check(py):
    try:
        r = subprocess.run([str(py), "-c", "import webview, faster_whisper, anthropic, av, numpy, PIL"],
                           capture_output=True, text=True, timeout=300, creationflags=NO_WINDOW)
        if r.returncode == 0:
            return True
        log("середовище: перевірка (код %s): %s" % (r.returncode, (r.stderr or "")[-3000:]))
    except Exception as e:
        log("середовище: перевірка не запустилась: %r" % e)
    return False


def ensure_runtime(want, pr):
    """Номер середовища в пакеті змінився — завантажуємо нове в окрему папку (старе зайняте програмою)."""
    root = HOME / "runtime"
    cur = read(root / "current")
    if not want or (cur and read(root / cur / "python" / "SVIT_RUNTIME") == want):
        return True
    # можливо, вже розпаковане раніше
    for d in sorted(root.glob("*")) if root.exists() else []:
        if d.is_dir() and read(d / "python" / "SVIT_RUNTIME") == want and runtime_check(d / "python" / "python.exe"):
            (root / "current").write_text(d.name, encoding="utf-8")
            return True
    url = "https://github.com/%s/releases/download/runtime-%s/svit-runtime-%s-win64.zip" % (REPO, want, want)
    log("середовище: завантажую " + url)
    root.mkdir(parents=True, exist_ok=True)
    tmp = HOME / "runtime-download.zip"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "SvitEditor"})
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            got, last = 0, 0.0
            while True:
                ch = r.read(1024 * 1024)
                if not ch:
                    break
                f.write(ch)
                got += len(ch)
                if time.time() - last > 0.4:
                    last = time.time()
                    pct = 10 + int(50 * got / total) if total else 10
                    pr.p(pct, "env", "Завантажую нове середовище · %d з %d МБ" % (got >> 20, max(1, total >> 20)))
        name = "%s-%s" % (want, time.strftime("%m%d%H%M%S"))
        pr.p(62, "env", "Розпаковую середовище")
        with zipfile.ZipFile(tmp) as z:
            z.extractall(root / name)
        pr.p(70, "env", "Перевіряю середовище")
        if not runtime_check(root / name / "python" / "python.exe"):
            shutil.rmtree(root / name, ignore_errors=True)
            return False
        (root / "current").write_text(name, encoding="utf-8")
        log("середовище %s (папка %s): OK" % (want, name))
        return True
    except Exception as e:
        log("середовище: %r" % e)
        return False
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass


def copy_app(src, dst):
    """Нова папка app поруч, потім заміна; якщо стару не вдалось прибрати — копіюємо поверх."""
    new = dst.with_name(dst.name + "-new")
    shutil.rmtree(new, ignore_errors=True)
    shutil.copytree(src, new)
    old = dst.with_name(dst.name + "-old")
    shutil.rmtree(old, ignore_errors=True)
    try:
        if dst.exists():
            os.replace(dst, old)
        os.replace(new, dst)
        shutil.rmtree(old, ignore_errors=True)
    except Exception as e:
        log("app: заміна папки не вдалась (%r) — копіюю поверх" % e)
        if not dst.exists() and old.exists():
            os.replace(old, dst)
        shutil.copytree(new, dst, dirs_exist_ok=True)
        shutil.rmtree(new, ignore_errors=True)


def main():
    res, pf = Path(sys.argv[1]), sys.argv[2]
    pr = Prog(pf)
    pay = res / "payload"
    ver = read(pay / "VERSION", "?")
    log("=== %s winupdate %s (Windows)" % (time.strftime("%d.%m.%Y %H:%M:%S"), ver))
    pr.p(5, "check", "Перевіряю оновлення")
    if not (pay / "app").is_dir():
        pr.err("files", "Файл оновлення пошкоджений.")
        return 1
    if not ensure_runtime(read(pay / "RUNTIME"), pr):
        pr.err("env", "Не вдалося оновити середовище Svit Editor. Скачай повний інсталятор з GitHub і встанови поверх.")
        return 1
    pr.p(85, "files", "Оновлюю файли програми")
    try:
        app = HOME / "app"
        copy_app(pay / "app", app)
        shutil.copyfile(pay / "VERSION", app / "VERSION")
        shutil.copyfile(pay / "VERSION", HOME / "VERSION")
    except Exception as e:
        log("файли: %r" % e)
        pr.err("files", "Не вдалося скопіювати файли програми.")
        return 1
    pr.p(95, "files", "Оновлюю скрипти в DaVinci")
    sd = scripts_dir()
    try:
        sd.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(pay / "resolve" / "Svit Editor.py", sd / "Svit Editor.py")
    except Exception as e:
        log("скрипт DaVinci: %r" % e)
        pr.err("files", "Не вдалося оновити скрипт у DaVinci. Закрий DaVinci і спробуй ще раз.")
        return 1
    try:
        shutil.copyfile(pay / "resolve" / "Svit Subs.py", sd / "Svit Subs.py")
    except Exception as e:
        log("Svit Subs: %r" % e)
    try:
        (sd / "TikTok Editor.py").unlink()
    except Exception:
        pass
    pr.p(100, "done", "Готово")
    pr.done(ver)
    log("оновлення %s: OK" % ver)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        log("winupdate: %r" % e)
        try:
            with open(sys.argv[2], "a", encoding="utf-8") as f:
                f.write("E|files|Оновлення не встановилось: %s\n" % e)
        except Exception:
            pass
        sys.exit(1)
