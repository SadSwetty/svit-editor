"""
Svit Editor — журнал роботи і звіти про збої.

Усе, що відбувається у вікні, пишеться в ~/.svit-editor/logs/ui_<час>.log.
DaVinci-частина пише свій журнал davinci_<час>.log у ту ж папку.
Коли щось ламається — збираємо звіт «Svit Editor звіт <час>.txt» з усіх журналів
і відкриваємо його в TextEdit / Блокноті, щоб його можна було одразу скопіювати й надіслати.
"""
import os
import platform
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

import plat

HOME = Path.home() / ".svit-editor"
LOG_DIR = HOME / "logs"
KEEP = 40                      # скільки останніх файлів журналу тримати

_lock = threading.Lock()
_file = None
path = None


class _Tee:
    """Дублює stdout/stderr у журнал."""
    def __init__(self, orig):
        self.orig = orig

    def write(self, s):
        try:
            if self.orig:
                self.orig.write(s)
        except Exception:
            pass
        _write_raw(s)

    def flush(self):
        try:
            if self.orig:
                self.orig.flush()
        except Exception:
            pass

    def isatty(self):
        return False


def _write_raw(s):
    if _file is None or not s:
        return
    with _lock:
        try:
            _file.write(s)
            _file.flush()
        except Exception:
            pass


def _prune():
    try:
        files = sorted(LOG_DIR.glob("*"), key=lambda p: p.stat().st_mtime)
        for p in files[:-KEEP]:
            p.unlink()
    except Exception:
        pass


def setup(version="?"):
    global _file, path
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    _prune()
    path = LOG_DIR / ("ui_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
    _file = open(str(path), "a", encoding="utf-8")
    global _tfile, tpath
    tpath = LOG_DIR / ("trace_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
    try:
        _tfile = open(str(tpath), "a", encoding="utf-8")
    except Exception:
        _tfile = None
    sys.stdout = _Tee(sys.__stdout__)
    sys.stderr = _Tee(sys.__stderr__)

    def hook(et, ev, tb):
        log("НЕОБРОБЛЕНА ПОМИЛКА:\n" + "".join(traceback.format_exception(et, ev, tb)))
        try:
            sys.__excepthook__(et, ev, tb)
        except Exception:
            pass
    sys.excepthook = hook
    if hasattr(threading, "excepthook"):
        threading.excepthook = lambda a: hook(a.exc_type, a.exc_value, a.exc_traceback)
    log("Svit Editor %s · %s · %s · Python %s" % (version, plat.os_name(), platform.machine(),
                                                  sys.version.split()[0]))
    return path


def log(msg):
    _write_raw("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    trace("ЖУРНАЛ: %s" % msg)


# ------------------------------------------------------------------ детальний журнал (trace_<час>.log)
# Пише програма сама, без ШІ: кожна дія у вікні (клік, зміна налаштування), кожен виклик функцій Svit з
# аргументами, результатом і часом, кожна команда до DaVinci, повний текст запиту й відповіді Claude.
_tfile = None
tpath = None
_tlock = threading.Lock()


def trace(msg):
    if _tfile is None:
        return
    t = time.time()
    line = "[%s.%03d] %s\n" % (time.strftime("%H:%M:%S", time.localtime(t)), int(t * 1000) % 1000, msg)
    with _tlock:
        try:
            _tfile.write(line)
            _tfile.flush()
        except Exception:
            pass


def trace_block(title, text, limit=60000):
    """Великий шматок як є (запит/відповідь Claude, план, почуті слова) — з межами, щоб легко знайти."""
    text = "" if text is None else str(text)
    cut = len(text) > limit
    trace("===== %s (%d символів%s) =====\n%s\n===== кінець: %s =====" % (
        title, len(text), ", показано перші %d" % limit if cut else "", text[:limit], title))


_R = None


def short(v):
    """Коротко, але без вигадок: довгі рядки й списки обрізаються з позначкою, скільки ще."""
    global _R
    if _R is None:
        import reprlib
        _R = reprlib.Repr()
        _R.maxlevel, _R.maxlist, _R.maxtuple, _R.maxdict, _R.maxset = 3, 8, 8, 10, 8
        _R.maxstring, _R.maxother, _R.maxlong = 160, 120, 40
    try:
        if isinstance(v, str) and v.startswith("data:"):
            return "<data %d байт>" % len(v)
        if isinstance(v, (bytes, bytearray)):
            return "<bytes %d>" % len(v)
        r = _R.repr(v)
        if isinstance(v, (list, tuple, dict, set)) and len(v) > 8:
            r += " (усього %d)" % len(v)
        return r
    except Exception as e:
        return "<%s: %s>" % (type(v).__name__, e)


CAP = 60                           # скільки викликів однієї функції писати за один запуск (далі — лише лічильник)
SKIP = {"_wsim", "_norm_word", "<lambda>", "<genexpr>", "<listcomp>", "<dictcomp>", "<setcomp>", "_write_raw",
        "log", "trace", "trace_block", "short", "frac_now", "msg_now", "tick", "ui_trace", "save", "save_settings", "__init__",
        "__getattr__", "_set", "_nm", "_tool", "_next_pos", "write", "flush", "isatty"}
_calls = {}
_tl = threading.local()


def trace_reset():
    """Новий запуск (монтаж, оновлення тексту): лічильники викликів — з нуля."""
    _calls.clear()
    trace("---------- лічильники викликів скинуто ----------")


def _prof_for(files, caps):
    def prof(frame, event, arg):
        if event != "call" and event != "return":
            return
        co = frame.f_code
        fn = co.co_filename
        if fn not in files or co.co_name in SKIP:
            return
        if event == "call":
            key = (fn, co.co_name)
            n = _calls.get(key, 0) + 1
            _calls[key] = n
            cap = caps.get(fn, CAP)
            if n > cap:
                if n == cap + 1 or n % 1000 == 0:
                    trace("… %s.%s: уже %d викликів — далі не пишу кожен" % (files[fn], co.co_name, n))
                return
            try:
                names = co.co_varnames[:co.co_argcount + co.co_kwonlyargcount]
                loc = frame.f_locals
                args = ", ".join("%s=%s" % (a, short(loc.get(a))) for a in names if a != "self")
            except Exception:
                args = "?"
            d = getattr(_tl, "d", 0)
            _tl.d = d + 1
            st = getattr(_tl, "st", None)
            if st is None:
                st = _tl.st = {}
            st[id(frame)] = time.perf_counter()
            trace("%s→ %s.%s(%s)" % ("  " * min(d, 10), files[fn], co.co_name, args))
        else:
            st = getattr(_tl, "st", None)
            if not st:
                return
            t0 = st.pop(id(frame), None)
            if t0 is None:
                return
            d = max(0, getattr(_tl, "d", 1) - 1)
            _tl.d = d
            trace("%s← %s.%s %.0f мс → %s" % ("  " * min(d, 10), files[fn], co.co_name,
                                              (time.perf_counter() - t0) * 1000, short(arg)))
    return prof


def start_tracer(mods, caps=None):
    """mods: {шлях до файлу: коротка назва}. Пише виклики функцій цих файлів у trace-журнал."""
    files = {os.path.abspath(k): v for k, v in mods.items()}
    files.update({k: v for k, v in mods.items()})
    cp = {}
    for k, v in (caps or {}).items():
        cp[os.path.abspath(k)] = v
        cp[k] = v
    prof = _prof_for(files, cp)
    sys.setprofile(prof)
    threading.setprofile(prof)
    trace("Детальний журнал: стежу за %s" % ", ".join(sorted(set(files.values()))))


def _tail(p, n=400):
    try:
        lines = Path(p).read_text(encoding="utf-8", errors="ignore").splitlines()
        return "\n".join(lines[-n:])
    except Exception as e:
        return "(не вдалося прочитати: %s)" % e


def latest(prefix):
    try:
        files = sorted(LOG_DIR.glob(prefix + "_*.log"), key=lambda p: p.stat().st_mtime)
        return files[-1] if files else None
    except Exception:
        return None


def _last_blocks(p, titles, limit=20000):
    """Останні блоки «===== назва …» … «===== кінець: …» з детального журналу — щоб у звіт потрапили
    почуті слова пісні й відповідь Claude, навіть якщо вони давно вийшли за «хвіст» журналу."""
    try:
        lines = Path(p).read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return ""
    out = []
    for t in titles:
        st = None
        for i in range(len(lines) - 1, -1, -1):
            if ("===== " + t) in lines[i] and "кінець:" not in lines[i]:
                st = i
                break
        if st is None:
            continue
        en = st
        while en < len(lines) - 1 and "===== кінець:" not in lines[en]:
            en += 1
        out.append("\n".join(lines[st:en + 1])[:limit])
    return "\n\n".join(out)


def report(title, error="", details="", extra=None, open_it=True):
    """Збирає звіт про збій у текстовий файл і відкриває його. Повертає шлях."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    rp = LOG_DIR / ("Svit Editor звіт %s.txt" % time.strftime("%Y-%m-%d %H-%M-%S"))
    parts = ["SVIT EDITOR — ЗВІТ ПРО ЗБІЙ",
             "Скопіюй увесь цей текст і надішли в чат з Claude.",
             "",
             "Що сталося: %s" % title,
             "Повідомлення: %s" % (error or "—"),
             "Час: %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
             "%s · %s · Python %s" % (plat.os_name(), platform.machine(), sys.version.split()[0])]
    ver = HOME / "VERSION"
    if ver.exists():
        parts.append("Версія: " + ver.read_text().strip())
    if extra:
        parts += ["", "--- КОНТЕКСТ ---"]
        for k, v in extra.items():
            parts.append("%s: %s" % (k, v))
    if details:
        parts += ["", "--- ДЕТАЛІ ---", str(details).strip()]
    if path:
        parts += ["", "--- ЖУРНАЛ ВІКНА (%s) ---" % path.name, _tail(path)]
    dv = latest("davinci")
    if dv:
        parts += ["", "--- ЖУРНАЛ DAVINCI (%s) ---" % dv.name, _tail(dv, 700)]
    if tpath:
        bl = _last_blocks(tpath, ("СЛОВА ПІСНІ: вхід", "СЛОВА ПІСНІ: результат", "ВІДПОВІДЬ CLAUDE"))
        if bl:
            parts += ["", "--- ОСТАННІ СЛОВА ПІСНІ Й ВІДПОВІДЬ CLAUDE (з детального журналу) ---", bl]
        parts += ["", "--- ДЕТАЛЬНИЙ ЖУРНАЛ ВІКНА (%s, останні 1500 рядків; повний файл — у папці журналів) ---"
                  % tpath.name, _tail(tpath, 1500)]
    dt = latest("davtrace")
    if dt:
        parts += ["", "--- ДЕТАЛЬНИЙ ЖУРНАЛ DAVINCI (%s, останні 800 рядків) ---" % dt.name, _tail(dt, 800)]
    try:
        rp.write_text("\n".join(parts) + "\n", encoding="utf-8")
    except Exception:
        return None
    log("Звіт про збій: %s" % rp)
    if open_it:
        open_file(rp)
    return rp


def open_file(p):
    """Текстовий файл — у TextEdit (Mac) або Блокноті / програмі за замовчуванням (Windows)."""
    plat.open_path(p, text=True)


def open_folder():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    plat.open_path(LOG_DIR)


def ssl_fix():
    """Python з python.org не бачить сертифікатів macOS → SSL: CERTIFICATE_VERIFY_FAILED.
    Підставляємо набір сертифікатів certifi для всього процесу."""
    try:
        import certifi
        ca = certifi.where()
        os.environ.setdefault("SSL_CERT_FILE", ca)
        os.environ.setdefault("REQUESTS_CA_BUNDLE", ca)
        import ssl
        ssl._create_default_https_context = lambda *a, **k: ssl.create_default_context(cafile=k.get("cafile") or ca)
        return ca
    except Exception as e:
        log("certifi недоступний: %s" % e)
        return None
