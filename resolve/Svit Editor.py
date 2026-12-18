"""
Svit Editor — запуск з DaVinci Resolve (Workspace → Scripts → Svit Editor).

Цей скрипт працює всередині DaVinci (Python 3.6+). Він відкриває вікно Svit Editor
і виконує його команди: показує, які кліпи вибрані, і збирає готовий таймлайн.
"""
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

HOME = Path.home() / ".svit-editor"

# ---- Mac / Windows
IS_WIN = sys.platform == "win32"
NO_WINDOW = 0x08000000 if IS_WIN else 0     # CREATE_NO_WINDOW: без вікна консолі
if IS_WIN:
    # готове середовище Svit: ~/.svit-editor/runtime/<номер>/python, номер — у runtime/current
    try:
        _RT = (HOME / "runtime" / "current").read_text().strip()
    except Exception:
        _RT = ""
    PY = HOME / "runtime" / (_RT or "0") / "python" / "python.exe"
    RESOLVE_SUPPORT = Path(os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")) / \
        "Blackmagic Design" / "DaVinci Resolve" / "Support"
    SCRIPTS_DIR = RESOLVE_SUPPORT / "Fusion" / "Scripts" / "Utility"
else:
    PY = HOME / "venv" / "bin" / "python3"
    SCRIPTS_DIR = (Path.home() / "Library" / "Application Support" / "Blackmagic Design" / "DaVinci Resolve" /
                   "Fusion" / "Scripts" / "Utility")


def open_text(p):
    """Текстовий файл: TextEdit на Mac, програма за замовчуванням (Блокнот) на Windows."""
    try:
        if IS_WIN:
            os.startfile(str(p))   # noqa
        else:
            subprocess.Popen(["open", "-e", str(p)])
    except Exception:
        pass


def child_env():
    """Оточення для вікна програми: без змінних Python самого DaVinci, текст — UTF-8."""
    env = dict(os.environ)
    for k in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__"):
        env.pop(k, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


UI = HOME / "app" / "ui.py"
EXPORT_DIR = Path.home() / ("Videos" if IS_WIN else "Movies") / "Svit Editor"
LOG_DIR = HOME / "logs"
try:
    BRIDGE_VERSION = (HOME / "VERSION").read_text().strip()
except Exception:
    BRIDGE_VERSION = "?"
BRIDGE_REV = 52      # версія протоколу DaVinci-частини; вікно перевіряє, чи вона свіжа
SCRIPT_PATH = SCRIPTS_DIR / "Svit Editor.py"
LOG_PATH = LOG_DIR / ("davinci_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
SIZES = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "4:3": (1440, 1080),
         "16:9": (1920, 1080),
         "src": None}


TRACE_PATH = LOG_DIR / ("davtrace_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
_TRF = [None]
_TSZ = [0]


def T(msg):
    """Детальний журнал DaVinci-частини (davtrace_<час>.log): команди з вікна, виклики функцій скрипта
    з аргументами й часом, виклики API DaVinci. Пише сам скрипт — нічого не домислюється."""
    try:
        if _TRF[0] is None:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            _TRF[0] = open(str(TRACE_PATH), "a", encoding="utf-8")
        t = time.time()
        line = "[%s.%03d] %s\n" % (time.strftime("%H:%M:%S", time.localtime(t)), int(t * 1000) % 1000, msg)
        _TRF[0].write(line)
        _TRF[0].flush()
        _TSZ[0] += len(line) * 2
        if _TSZ[0] > 30 * 1024 * 1024:        # понад 30 МБ — попередня частина одна, стара видаляється
            _TRF[0].close()
            part = TRACE_PATH.with_name(TRACE_PATH.stem + "_part1.log")
            try:
                os.replace(str(TRACE_PATH), str(part))
            except Exception:
                pass
            _TRF[0] = open(str(TRACE_PATH), "a", encoding="utf-8")
            _TSZ[0] = 0
    except Exception:
        pass


_RP = [None]


def short(v):
    if _RP[0] is None:
        import reprlib
        r = reprlib.Repr()
        r.maxlevel, r.maxlist, r.maxtuple, r.maxdict, r.maxstring, r.maxother = 3, 8, 8, 10, 160, 100
        _RP[0] = r
    try:
        if isinstance(v, str) and v.startswith("data:"):
            return "<data %d байт>" % len(v)
        if not isinstance(v, (str, int, float, list, tuple, dict, set, type(None), bool)) and hasattr(v, "GetName"):
            try:
                return "<%s «%s»>" % (type(v).__name__, v.GetName())
            except Exception:
                pass
        out = _RP[0].repr(v)
        if isinstance(v, (list, tuple, dict)) and len(v) > 8:
            out += " (усього %d)" % len(v)
        return out
    except Exception as e:
        return "<%s: %s>" % (type(v).__name__, e)


_TCAP = {"n": {}, "cap": 40}
_TSKIP = {"L", "T", "short", "_set", "_nm", "_next_pos", "<lambda>", "<genexpr>", "<listcomp>", "<dictcomp>",
          "<setcomp>", "_num", "_try", "tc_to_sec", "clamp_t", "_sin_unit", "same_path"}


def trace_reset():
    _TCAP["n"] = {}


_TQ = [False]          # стеження за діями в DaVinci — без детального журналу викликів (інакше він потоне)


def _tc(f, fps):
    try:
        f = int(round(f))
        fp = max(1, int(round(fps)))
        return "%02d:%02d:%02d:%02d" % (f // (3600 * fp), f // (60 * fp) % 60, f // fp % 60, f % fp)
    except Exception:
        return str(f)


class Watch:
    """Що людина робить у DaVinci (поки Svit нічого не робить): сторінка, таймлайн, доріжки й кліпи на них
    (додано / видалено / переміщено чи обрізано), властивості вибраного кліпу, курсор і відтворення, рендер.
    Пишеться в журнал DaVinci рядками «DaVinci ·» — лише те, що повернув API, без здогадок."""

    def __init__(self):
        self.prev = None
        self.txt = {}             # текст титрів Text+ за id кліпу — щоб бачити, що людина пише/ріже вручну
        self.next_t = 0.0
        self.every = 2.0
        self.moving = 0
        self.play_from = None

    def snap(self, resolve, light=False):
        if light and self.prev:         # іде відтворення — лише курсор, щоб не смикати DaVinci
            d = dict(self.prev)
            d.pop("txt_edit", None)
            try:
                tl = resolve.GetProjectManager().GetCurrentProject().GetCurrentTimeline()
                d["tc"] = tl.GetCurrentTimecode() if tl else None
            except Exception:
                pass
            return d
        d = {}
        pm = resolve.GetProjectManager()
        pr = pm.GetCurrentProject() if pm else None
        d["page"] = _try(resolve, "GetCurrentPage") or "fusion/інша (API не каже)"
        d["project"] = pr.GetName() if pr else None
        tl = pr.GetCurrentTimeline() if pr else None
        d["timeline"] = tl.GetName() if tl else None
        d["timelines"] = pr.GetTimelineCount() if pr else 0
        try:
            d["render"] = bool(pr.IsRenderingInProgress()) if pr else False
        except Exception:
            d["render"] = None
        try:
            fld = pr.GetMediaPool().GetCurrentFolder()
            d["mp"] = "%s: %d" % (fld.GetName(), len(fld.GetClipList() or []))
        except Exception:
            d["mp"] = None
        d["tracks"] = {}
        d["fps"] = 25.0
        if tl:
            try:
                d["fps"] = float(tl.GetSetting("timelineFrameRate") or 25)
            except Exception:
                pass
            for typ in ("video", "audio", "subtitle"):
                for i in range(1, (tl.GetTrackCount(typ) or 0) + 1):
                    key = "%s%d" % (typ[0].upper(), i)
                    nm = tl.GetTrackName(typ, i)
                    its = tl.GetItemListInTrack(typ, i) or []
                    if len(its) <= 250:
                        lst = []
                        reads = 0
                        for it in its:
                            try:
                                nm_ = it.GetName()
                                if typ == "video" and nm_ == "Text+":
                                    uid = _try(it, "GetUniqueId") or id(it)
                                    if uid not in self.txt and reads < 40:
                                        reads += 1
                                        self.txt[uid] = self._text_of(it)
                                    if self.txt.get(uid):
                                        nm_ = "Text+ «%s»" % self.txt[uid]
                                lst.append((nm_, int(it.GetStart()), int(it.GetEnd())))
                            except Exception:
                                pass
                    else:
                        lst = None
                    d["tracks"][key] = (nm, len(its), lst)
            try:
                d["tc"] = tl.GetCurrentTimecode()
            except Exception:
                d["tc"] = None
            try:
                cur = tl.GetCurrentVideoItem()
                d["cur"] = (cur.GetName(), int(cur.GetStart())) if cur else None
                if cur and cur.GetName() == "Text+":       # текст вибраного титру — щоб бачити правки в Inspector
                    uid = _try(cur, "GetUniqueId") or id(cur)
                    t_ = self._text_of(cur)
                    if uid in self.txt and t_ is not None and t_ != self.txt[uid]:
                        d["txt_edit"] = (self.txt[uid], t_)
                    if t_ is not None:
                        self.txt[uid] = t_
                props = cur.GetProperty() if cur else None
                d["props"] = {k: v for k, v in (props or {}).items() if not isinstance(v, (dict, list))}
            except Exception:
                d["cur"], d["props"] = None, {}
        return d

    @staticmethod
    def _text_of(it):
        try:
            comp = it.GetFusionCompByIndex(1)
            tools = list((comp.GetToolList(False, "TextPlus") or {}).values()) if comp else []
            if tools:
                return str(tools[0].GetInput("StyledText") or "").replace("\n", " / ")[:60]
        except Exception:
            pass
        return None

    def diff(self, a, b):
        out = []
        if b.get("txt_edit"):
            out.append("текст титру змінено: «%s» → «%s»" % b["txt_edit"])
        for k, lbl in (("project", "проєкт"), ("page", "сторінка"), ("timeline", "таймлайн"), ("timelines", "таймлайнів у проєкті"),
                       ("mp", "Media Pool (папка: кліпів)"), ("render", "рендер іде")):
            if a.get(k) != b.get(k):
                out.append("%s: %s → %s" % (lbl, a.get(k), b.get(k)))
        if a.get("timeline") != b.get("timeline"):
            return out
        fps = b.get("fps") or 25.0
        ta, tb = a.get("tracks") or {}, b.get("tracks") or {}
        for key in sorted(set(ta) | set(tb)):
            if key not in ta:
                out.append("доріжка %s «%s» додана" % (key, tb[key][0]))
                continue
            if key not in tb:
                out.append("доріжка %s «%s» видалена" % (key, ta[key][0]))
                continue
            (na, ca, la), (nb, cb, lb) = ta[key], tb[key]
            if na != nb:
                out.append("доріжка %s: назва «%s» → «%s»" % (key, na, nb))
            if la is None or lb is None:
                if ca != cb:
                    out.append("доріжка %s «%s»: кліпів %d → %d" % (key, nb, ca, cb))
                continue
            sa, sb = list(la), list(lb)
            gone = [x for x in sa if x not in sb]
            new = [x for x in sb if x not in sa]
            used = set()
            for g in gone:
                m = next((j for j, x in enumerate(new) if j not in used and x[0] == g[0]), None)
                if m is not None:
                    used.add(m)
                    x = new[m]
                    what = "переміщено" if x[2] - x[1] == g[2] - g[1] else "обрізано/подовжено"
                    out.append("доріжка %s: %s «%s» %s–%s → %s–%s" % (key, what, g[0], _tc(g[1], fps), _tc(g[2], fps),
                                                                    _tc(x[1], fps), _tc(x[2], fps)))
                else:
                    out.append("доріжка %s: видалено «%s» %s–%s" % (key, g[0], _tc(g[1], fps), _tc(g[2], fps)))
            for j, x in enumerate(new):
                if j not in used:
                    out.append("доріжка %s: додано «%s» %s–%s" % (key, x[0], _tc(x[1], fps), _tc(x[2], fps)))
        if a.get("cur") != b.get("cur"):
            c = b.get("cur")
            out.append("вибраний кліп: %s" % (("«%s» з %s" % (c[0], _tc(c[1], fps))) if c else "немає"))
        elif b.get("cur") and a.get("props") and b.get("props"):
            pa, pb = a.get("props") or {}, b.get("props") or {}
            ch = ["%s %s → %s" % (k, pa.get(k), pb.get(k)) for k in sorted(set(pa) & set(pb)) if pa.get(k) != pb.get(k)]
            if ch:
                out.append("властивості «%s» (Inspector): %s" % (b["cur"][0], "; ".join(ch[:12])))
        if a.get("tc") != b.get("tc"):
            self.moving += 1
            if self.moving == 2:
                self.play_from = a.get("tc")
                out.append("відтворення/прокрутка від %s" % a.get("tc"))
        else:
            if self.moving >= 2:
                out.append("зупинено на %s" % b.get("tc"))
            elif self.moving == 1:
                out.append("курсор: %s" % b.get("tc"))
            self.moving = 0
        return out

    def tick(self, resolve, quiet=False):
        now = time.time()
        if now < self.next_t:
            return
        _TQ[0] = True
        try:
            t0 = time.time()
            d = self.snap(resolve, light=self.moving >= 1 and not quiet)
            took = time.time() - t0
            self.every = 3.0 if took < 0.15 else min(15.0, 3.0 + took * 20)
            if took > 0.3:
                T("стеження за DaVinci: знімок %.0f мс — наступний через %.0f с" % (took * 1000, self.every))
            if self.prev is not None and not quiet:
                lines = self.diff(self.prev, d)
                txt = [ln for ln in lines if "«Text+" in ln or "«svit_line" in ln]
                main = [ln for ln in lines if ln not in txt]
                by_tr = {}
                for ln in main:
                    m = re.match(r"доріжка (\S+?):", ln)
                    by_tr.setdefault(m.group(1) if m else "", []).append(ln)
                for tr, lns in sorted(by_tr.items(), key=lambda kv: (not kv[0].startswith("V"), kv[0])):
                    # V1 (монтаж) — найважливіше: підсумок по доріжці + перші рядки, щоб склейки не губились
                    lim = 40 if tr.startswith("V") else 12
                    if len(lns) > lim:
                        kinds = {}
                        for ln in lns:
                            k = ln.split(":", 1)[1].split("«")[0].strip()
                            kinds[k] = kinds.get(k, 0) + 1
                        L("DaVinci · доріжка %s: %s" % (tr, ", ".join("%s %d" % kv for kv in kinds.items())))
                    for ln in lns[:lim]:
                        L("DaVinci · " + ln)
                    if len(lns) > lim:
                        L("DaVinci · доріжка %s: … ще %d" % (tr, len(lns) - lim))
                if txt:
                    kinds = {}
                    for ln in txt:
                        k = ln.split(":", 1)[1].split("«")[0].strip() if ":" in ln else "змінено"
                        kinds[k] = kinds.get(k, 0) + 1
                    L("DaVinci · титри: " + ", ".join("%s %d" % kv for kv in kinds.items()) +
                      ("" if len(txt) > 6 else " — " + " | ".join(t.split(": ", 1)[-1] for t in txt)))
            elif self.prev is None:
                L("DaVinci · стежу за діями: сторінка %s, таймлайн «%s», доріжок %d" % (d.get("page"), d.get("timeline"),
                                                                                  len(d.get("tracks") or {})))
            self.prev = d
        except Exception as e:
            self.every = 10.0
            T("стеження за DaVinci: %s" % e)
        finally:
            _TQ[0] = False
            self.next_t = time.time() + self.every


def start_tracer():
    """Стежимо за функціями цього скрипта (і викликами API DaVinci з них): аргументи, результат, час."""
    me = start_tracer.__code__.co_filename
    st = {"d": 0, "t": {}, "c": []}

    def prof(frame, event, arg):
        if _TQ[0]:
            return
        try:
            if event == "call" or event == "return":
                co = frame.f_code
                if co.co_filename != me or co.co_name in _TSKIP:
                    return
                if event == "call":
                    n = _TCAP["n"].get(co.co_name, 0) + 1
                    _TCAP["n"][co.co_name] = n
                    if n > _TCAP["cap"]:
                        if n == _TCAP["cap"] + 1 or n % 500 == 0:
                            T("… %s: уже %d викликів у цій команді — далі не пишу кожен" % (co.co_name, n))
                        return
                    names = co.co_varnames[:co.co_argcount + co.co_kwonlyargcount]
                    loc = frame.f_locals
                    T("%s→ %s(%s)" % ("  " * min(st["d"], 10), co.co_name,
                                      ", ".join("%s=%s" % (a, short(loc.get(a))) for a in names if a != "self")))
                    st["t"][id(frame)] = time.perf_counter()
                    st["d"] += 1
                else:
                    t0 = st["t"].pop(id(frame), None)
                    if t0 is None:
                        return
                    st["d"] = max(0, st["d"] - 1)
                    T("%s← %s %.0f мс → %s" % ("  " * min(st["d"], 10), co.co_name, (time.perf_counter() - t0) * 1000,
                                               short(arg)))
            elif event == "c_call":
                nm = getattr(arg, "__name__", "") or ""
                if nm[:1].isupper() and frame.f_code.co_filename == me:      # API DaVinci: GetTimeline, AddTool…
                    key = "api:" + nm
                    n = _TCAP["n"].get(key, 0) + 1
                    _TCAP["n"][key] = n
                    if n <= 80:
                        st["c"].append((nm, time.perf_counter()))
                    elif n == 81:
                        T("… API %s: понад 80 викликів у цій команді — далі не пишу кожен" % nm)
            elif event in ("c_return", "c_exception"):
                nm = getattr(arg, "__name__", "") or ""
                if st["c"] and st["c"][-1][0] == nm:
                    _n, t0 = st["c"].pop()
                    T("%s· API %s %.0f мс%s" % ("  " * min(st["d"], 10), nm, (time.perf_counter() - t0) * 1000,
                                                " ПОМИЛКА" if event == "c_exception" else ""))
        except Exception:
            pass
    try:
        sys.setprofile(prof)
        T("Детальний журнал DaVinci-частини: стежу за функціями скрипта і викликами API DaVinci")
    except Exception as e:
        L("Детальний журнал не запустився: %s" % e)


def L(msg):
    """Журнал DaVinci-частини: ~/.svit-editor/logs/davinci_<час>.log (+ консоль DaVinci)."""
    T("ЖУРНАЛ: %s" % msg)
    line = "[%s] %s" % (time.strftime("%H:%M:%S"), msg)
    try:
        print(line)
    except Exception:
        pass
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(str(LOG_PATH), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


_CMD_T0 = {}
WATCH = None


def crash_report(title, details):
    """Текстовий звіт про збій + відкрити його в текстовому редакторі."""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        rp = LOG_DIR / ("Svit Editor звіт %s.txt" % time.strftime("%Y-%m-%d %H-%M-%S"))
        parts = ["SVIT EDITOR — ЗВІТ ПРО ЗБІЙ", "Скопіюй увесь цей текст і надішли в чат з Claude.", "",
                 "Що сталося: " + title, "Час: " + time.strftime("%Y-%m-%d %H:%M:%S")]
        v = HOME / "VERSION"
        if v.exists():
            parts.append("Версія: " + v.read_text().strip())
        parts += ["", "--- ДЕТАЛІ ---", str(details)]
        for prefix in ("ui", "davinci"):
            files = sorted(LOG_DIR.glob(prefix + "_*.log"), key=lambda p: p.stat().st_mtime)
            if files:
                tail = files[-1].read_text(encoding="utf-8", errors="ignore").splitlines()[-300:]
                parts += ["", "--- ЖУРНАЛ %s (%s) ---" % (prefix.upper(), files[-1].name)] + tail
        rp.write_text("\n".join(parts) + "\n", encoding="utf-8")
        open_text(rp)
        return rp
    except Exception as e:
        print("Не вдалося записати звіт: %s" % e)


def same_path(p):
    """Шлях для порівняння кліпів: на Windows без різниці у великих/малих літерах і скісних рисках."""
    return os.path.normcase(os.path.realpath(p))


def osa(script):
    return subprocess.run(["osascript", "-e", script], stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True)


def alert(text, title="Svit Editor"):
    if IS_WIN:
        try:
            import ctypes
            # MB_OK | MB_ICONWARNING | MB_TOPMOST | MB_SETFOREGROUND
            ctypes.windll.user32.MessageBoxW(None, str(text), str(title), 0x30 | 0x40000 | 0x10000)
        except Exception:
            print(text)
        return
    t = text.replace('"', "'")
    osa('display alert "{}" message "{}"'.format(title, t))


def _resolve_candidates():
    r = globals().get("resolve")
    if r:
        yield r
    try:
        yield bmd.scriptapp("Resolve")  # noqa: F821
    except Exception:
        pass
    try:
        yield fusion.GetResolve()  # noqa: F821
    except Exception:
        pass
    try:
        yield app.GetResolve()  # noqa: F821
    except Exception:
        pass
    try:
        import DaVinciResolveScript as dvr
        yield dvr.scriptapp("Resolve")
    except Exception:
        pass


def _live(r):
    """Справжнє підключення до DaVinci, а не «мертвий» об'єкт: у нього GetProjectManager — None, коли DaVinci
    ще вантажиться, щойно перезапустив скриптовий рушій або скрипт запущено з іншого вікна."""
    try:
        f = getattr(r, "GetProjectManager", None)
        return r if callable(f) and f() else None
    except Exception:
        return None


def get_resolve(wait=6.0):
    t0 = time.time()
    first = None
    while True:
        for r in _resolve_candidates():
            first = first or r
            if _live(r):
                return r
        if time.time() - t0 >= wait:
            return None
        time.sleep(0.5)


# ------------------------------------------------------------------ кліпи

def tc_to_sec(tc, fps):
    try:
        h, m, s, f = [int(x) for x in str(tc).replace(";", ":").split(":")]
        return h * 3600 + m * 60 + s + f / max(fps, 1)
    except Exception:
        return 0.0


def clip_info(item):
    try:
        path = item.GetClipProperty("File Path")
    except Exception:
        return None
    if not path:
        return None
    ctype = str(item.GetClipProperty("Type") or "")
    if ctype and "Video" not in ctype:
        return None
    try:
        fps = float(str(item.GetClipProperty("FPS")).split()[0])
    except Exception:
        fps = 25.0
    return {"uid": item.GetUniqueId(), "name": item.GetName(), "path": path, "fps": fps,
            "duration": tc_to_sec(item.GetClipProperty("Duration"), fps),
            "resolution": str(item.GetClipProperty("Resolution") or "")}


def _try(obj, name, *a):
    try:
        f = getattr(obj, name, None)
        return f(*a) if f else None
    except Exception:
        return None


def _num(x):
    try:
        return float(x)
    except Exception:
        return None


def timeline_window(ti, info, tl_fps):
    """Яку частину файлу використовує кліп на таймлайні: (початок, тривалість) у секундах.
    Пробуємо кілька способів API (залежать від версії DaVinci) і беремо перший правдоподібний."""
    fps = info["fps"] or 25.0
    full = info["duration"]
    # найточніше — кадри початку й кінця в самому файлі (DaVinci 18.5+): не залежить від fps таймлайну і швидкості
    sf0, ef0 = _num(_try(ti, "GetSourceStartFrame")), _num(_try(ti, "GetSourceEndFrame"))
    if sf0 is not None and ef0 is not None and ef0 > sf0 and sf0 >= 0 and sf0 / fps < full:
        st0 = sf0 / fps
        return st0, max(0.1, min((ef0 - sf0 + 1) / fps, full - st0))
    length = None
    d = _num(_try(ti, "GetDuration"))
    if d:
        length = d / (tl_fps or fps)
    cands = []
    sf = _num(_try(ti, "GetSourceStartFrame"))
    if sf is not None:
        cands.append(sf / fps)
    st = _num(_try(ti, "GetSourceStartTime"))
    if st is not None:
        cands.append(st)
    lo = _num(_try(ti, "GetLeftOffset"))
    if lo is not None:
        cands += [lo / fps, lo / (tl_fps or fps)]
    if length is None:
        ef = _num(_try(ti, "GetSourceEndFrame"))
        if sf is not None and ef is not None and ef > sf:
            length = (ef - sf) / fps
    if not length or length <= 0:
        return None
    for c in cands:
        if c is not None and c >= -0.01 and c + length <= full + 0.15:
            return max(0.0, c), min(length, full - max(0.0, c))
    # жоден спосіб не зійшовся точно (інший fps, змінена швидкість) — краще приблизна обрізка, ніж увесь файл
    for c in cands:
        if c is not None and -0.01 <= c < full - 0.2:
            return max(0.0, c), max(0.2, min(length, full - max(0.0, c)))
    return None


def mark_window(item, info):
    """In/Out, позначені на кліпі в Media Pool (клавіші I та O)."""
    m = _try(item, "GetMarkInOut") or {}
    v = m.get("video") or m.get("audio") or {}
    a, b = _num(v.get("in")), _num(v.get("out"))
    if a is None or b is None or b <= a:
        return None
    fps = info["fps"] or 25.0
    st, ln = a / fps, (b - a + 1) / fps
    if st < 0 or st + ln > info["duration"] + 0.15:
        return None
    return st, min(ln, info["duration"] - st)


def with_window(info, win, uid_suffix=""):
    if not win:
        return info
    st, ln = win
    if st < 0.04 and abs(ln - info["duration"]) < 0.08:
        return info                       # не обрізано — весь файл
    out = dict(info, offset=round(st, 3), duration=round(ln, 3), trimmed=True)
    if uid_suffix:
        out["uid"] = info["uid"] + uid_suffix
    return out


class Session:
    def __init__(self, resolve):
        self.resolve = resolve
        self.items = {}
        self.dropped = []   # кліпи, перетягнуті у вікно Svit Editor
        stamp = time.strftime("%Y%m%d_%H%M%S")
        self.dir = HOME / "session" / stamp
        (self.dir / "cmd").mkdir(parents=True, exist_ok=True)
        (self.dir / "resp").mkdir(parents=True, exist_ok=True)

    @property
    def project(self):
        # DaVinci міг закрити проєкт / перезапустити скриптовий рушій — тоді старий об'єкт «мертвий»
        if not _live(self.resolve):
            r = get_resolve(wait=3.0)
            if not r:
                raise RuntimeError("Зв'язок з DaVinci втрачено (проєкт закрили або DaVinci перезапустився). "
                                   "Відкрий проєкт і запусти Svit Editor знову: Workspace → Scripts → Svit Editor.")
            self.resolve = r
            L("DaVinci · підключився заново")
        p = self.resolve.GetProjectManager().GetCurrentProject()
        if not p:
            raise RuntimeError("У DaVinci не відкрито проєкт — відкрий його і натисни «Оновити».")
        return p

    def collect(self, mode):
        project = self.project
        mp = project.GetMediaPool()
        items = []
        if mode == "selected":
            try:
                sel = mp.GetSelectedClips() or []
                items = list(sel.values()) if isinstance(sel, dict) else list(sel)
            except Exception:
                items = []
        elif mode == "folder":
            folder = mp.GetCurrentFolder()
            fname = str(folder.GetName() if folder else "")
            # відкрита службова папка Svit (таймлайн + пісня) — беремо папку, з якої монтували минулого разу
            if (fname.startswith("Svit Editor") or fname.startswith("Svit Text")) and SRC_FOLDER[0] is not None:
                folder = SRC_FOLDER[0]
                try:
                    mp.SetCurrentFolder(folder)
                except Exception:
                    pass
            items = (folder.GetClipList() or []) if folder else []
            if folder is not None and not (fname.startswith("Svit Editor") or fname.startswith("Svit Text")):
                SRC_FOLDER[0] = folder
        elif mode == "dropped":
            items = list(self.dropped)
        else:
            # з таймлайну: кожен кліп — лише та частина файлу, що лишилась після обрізки
            tl = project.GetCurrentTimeline()
            out, seen = [], set()
            if tl and is_svit_timeline(tl) and SRC_TL[0] is not None:
                # після монтажу DaVinci відкриває новий таймлайн Svit — матеріал беремо з таймлайну автора
                try:
                    SRC_TL[0].GetName()
                    tl = SRC_TL[0]
                except Exception:
                    SRC_TL[0] = None
            elif tl and not is_svit_timeline(tl):
                SRC_TL[0] = tl
            if tl:
                tfps = timeline_fps(tl)
                tis = []
                for idx in range(1, (tl.GetTrackCount("video") or 1) + 1):
                    tis += tl.GetItemListInTrack("video", idx) or []
                tis.sort(key=lambda t: (_num(_try(t, "GetStart")) or 0))
                nowin = []
                for ti in tis:
                    if _try(ti, "GetClipEnabled") is False:      # вимкнений кліп (клавіша D) — не брати
                        continue
                    mpi = _try(ti, "GetMediaPoolItem")
                    info = clip_info(mpi) if mpi else None
                    if not info:
                        continue
                    win = timeline_window(ti, info, tfps)
                    if win is None:
                        nowin.append(info["name"])
                    key = (info["uid"], round(win[0], 2) if win else None, round(win[1], 2) if win else None)
                    if key in seen:
                        continue
                    seen.add(key)
                    info = with_window(info, win, "@%d" % int(round((win or (0,))[0] * 1000)))
                    info["tl"] = tl.GetName()
                    self.items[info["uid"]] = mpi
                    out.append(info)
                key = (tl.GetName(), tuple(nowin))
                if nowin and LAST_NOWIN[0] != key:
                    LAST_NOWIN[0] = key
                    L("З таймлайну «%s»: не вдалося визначити обрізку для %d кліпів — беру файл цілком: %s"
                      % (tl.GetName(), len(nowin), ", ".join(nowin[:8])))
            return out
        out = []
        for it in items:
            info = clip_info(it)
            if info:
                info = with_window(info, mark_window(it, info))
                self.items[info["uid"]] = it
                out.append(info)
        return out

    def resolve_paths(self, paths, append=True):
        """Знаходить перетягнуті файли в Media Pool; яких немає — імпортує в поточну папку."""
        mp = self.project.GetMediaPool()
        want = []
        for p in paths:
            rp = same_path(p)
            if rp not in want:
                want.append(rp)
        found = {}

        def walk(folder):
            for c in folder.GetClipList() or []:
                try:
                    fp = c.GetClipProperty("File Path")
                except Exception:
                    fp = None
                if fp and same_path(fp) in want and same_path(fp) not in found:
                    found[same_path(fp)] = c
            for sub in folder.GetSubFolderList() or []:
                walk(sub)
        walk(mp.GetRootFolder())
        missing = [p for p in want if p not in found]
        if missing:
            for c in mp.ImportMedia(missing) or []:
                try:
                    found[same_path(c.GetClipProperty("File Path"))] = c
                except Exception:
                    pass
        items = [found[p] for p in want if p in found]
        if append:
            have = set(i.GetUniqueId() for i in self.dropped)
            self.dropped += [i for i in items if i.GetUniqueId() not in have]
        else:
            self.dropped = items
        return self.collect("dropped")

    def write_sources(self):
        data = {m: self.collect(m) for m in ("selected", "folder", "timeline", "dropped")}
        (self.dir / "sources.json").write_text(json.dumps(data, ensure_ascii=False),
                                               encoding="utf-8")

    def status(self, pct, msg):
        tmp = self.dir / ".status.tmp"
        tmp.write_text(json.dumps({"pct": pct, "msg": msg}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.dir / "status.json")

    def respond(self, cid, data):
        t0 = _CMD_T0.pop(cid, None)
        T("ВІДПОВІДЬ на %s%s: %s" % (cid, (" за %.0f мс" % ((time.time() - t0) * 1000)) if t0 else "", short(data)))
        tmp = self.dir / "resp" / (".%s.tmp" % cid)
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.dir / "resp" / ("%s.json" % cid))


# ------------------------------------------------------------------ монтаж

def frame_math(resolution, out_w, out_h, zoom, pan_x, pan_y):
    try:
        sw, sh = [int(x) for x in resolution.lower().split("x")]
    except Exception:
        return zoom, 0.0, 0.0
    fit = min(out_w / sw, out_h / sh)
    fill = max(out_w / sw, out_h / sh)
    total = fill / fit * zoom
    shown_w, shown_h = sw * fit * total, sh * fit * total
    max_x, max_y = max(0.0, (shown_w - out_w) / 2), max(0.0, (shown_h - out_h) / 2)
    return round(total, 3), round(-pan_x * max_x, 1), round(pan_y * max_y, 1)


def frame_math_rot(resolution, out_w, out_h, zoom):
    """Зум для кліпу, повернутого на ±90° на сторінці Edit. DaVinci спершу вписує НЕповернуте джерело
    в кадр (Scale to fit), а поворот робить після — тож заповнювати кадр треба за поверненими розмірами."""
    try:
        sw, sh = [int(x) for x in resolution.lower().split("x")]
    except Exception:
        return zoom
    fit = min(out_w / float(sw), out_h / float(sh))
    rw, rh = sh * fit, sw * fit          # розмір вписаної картинки після повороту
    return round(max(out_w / rw, out_h / rh) * zoom, 3)


def product_name():
    try:
        return str(get_resolve().GetProductName() or "DaVinci Resolve")
    except Exception:
        return "DaVinci Resolve"


def is_studio():
    """Super Scale, шумодав та інші функції Studio в безкоштовному DaVinci дають водяний знак на картинці."""
    return "studio" in product_name().lower()


def reset_super_scale(by_id):
    """Прибираємо Super Scale з кліпів (безкоштовний DaVinci ставить через нього водяний знак Studio)."""
    n = 0
    for s in by_id.values():
        try:
            cur = str(s["item"].GetClipProperty("Super Scale") or "")
            if cur and cur.strip().lower() not in ("1", "none", "auto", "0", "no scaling"):
                if s["item"].SetClipProperty("Super Scale", 1):
                    n += 1
        except Exception:
            pass
    if n:
        L("Super Scale прибрано з %d кліпів" % n)
    return n


def super_scale(by_id, size):
    """AI-апскейл DaVinci (Super Scale) для кліпів, менших за вихід: 2×/3×/4× за потребою.
    Ставиться на кліп у Media Pool (Clip Attributes → Video), тож діє скрізь, де цей кліп є в проекті."""
    done, kept = [], 0
    for s in by_id.values():
        try:
            w, h = [int(x) for x in str(s.get("resolution") or "").lower().split("x")[:2]]
        except Exception:
            continue
        if w <= 0 or h <= 0:
            continue
        need = max(size[0] / float(w), size[1] / float(h))     # кадр заповнює формат
        if need <= 1.05:
            kept += 1
            continue
        k = 2 if need <= 2.0 else (3 if need <= 3.0 else 4)
        ok = False
        for args in ((k,), (str(k),)):
            try:
                if s["item"].SetClipProperty("Super Scale", *args):
                    ok = True
                    break
            except Exception:
                pass
        done.append("%s %s×%s" % (s.get("name", "?"), k, "" if ok else " (не вдалось)"))
    L("Super Scale: %s; без апскейлу (достатня роздільність): %d" % (", ".join(done) or "не потрібен", kept))


def setup_timeline(tl, size, fps=None):
    if not size and not fps:
        return
    tl.SetSetting("useCustomSettings", "1")
    if fps:
        for k in ("timelineFrameRate", "timelinePlaybackFrameRate"):
            try:
                tl.SetSetting(k, str(fps))
            except Exception:
                pass
    if size:
        for k in ("timelineResolutionWidth", "timelineOutputResolutionWidth"):
            tl.SetSetting(k, str(size[0]))
        for k in ("timelineResolutionHeight", "timelineOutputResolutionHeight"):
            tl.SetSetting(k, str(size[1]))


_POS = [0]


def _next_pos():
    """Координати нового вузла: рядок над MediaIn/MediaOut, кожен наступний правіше."""
    _POS[0] += 1
    return 110 * _POS[0], -66


def _tool(comp, kind):
    x, y = _next_pos()
    t = comp.AddTool(kind, x, y)
    if not t:
        raise RuntimeError("Fusion не створив вузол %s" % kind)
    return t


# ------------------------------------------------------------------ вінтажні фактури
# Параметри: sat — насиченість (1 = як є), tint — множники R,G,B, lift — підняті чорні, con — контраст,
# vig — віньєтка, scan — рядки розгортки, shift — розшарування кольорів (пікселі), flick — мерехтіння,
# band — смуга трекінгу VHS, blur — розмиття (hblur — тільки по горизонталі), glow, grain, weave — хитання кадру.
LOOKS = {
    "vhs":       dict(sat=0.80, tint=(1.04, 0.98, 1.03), lift=0.02, con=1.14, vig=0.30, shift=2.0, flick=0.012,
                      hblur=0.8, grain=True),
    "camcorder": dict(sat=0.88, tint=(1.03, 1.0, 0.95), lift=0.015, con=1.10, vig=0.15, flick=0.006, grain=True),
    "film8":     dict(sat=0.80, tint=(1.10, 1.0, 0.85), lift=0.03, con=1.18, vig=0.50, flick=0.04, grain=True),
    "film16":    dict(sat=0.90, tint=(1.04, 1.0, 0.93), lift=0.02, con=1.12, vig=0.30, flick=0.015, grain=True),
    "crt":       dict(sat=0.90, tint=(0.96, 1.03, 1.06), lift=0.01, con=1.18, vig=0.55, flick=0.025, glow=0.4),
    "lostwave":  dict(sat=0.60, tint=(1.0, 1.02, 1.05), lift=0.05, con=1.02, vig=0.45, flick=0.015, blur=1.0,
                      glow=0.5, grain=True),
    "bwfilm":    dict(sat=0.0, tint=(1.0, 1.0, 1.0), lift=0.02, con=1.28, vig=0.55, flick=0.05, grain=True),
    "dream":     dict(sat=1.10, tint=(1.08, 0.94, 1.10), lift=0.03, con=1.05, vig=0.30, blur=0.6, glow=0.9),
}


def _scale(v, neutral, m):
    return neutral + (v - neutral) * m


def look_expr(p, m):
    """Вирази для Custom Tool: колір, розшарування, віньєтка, розгортка, мерехтіння, смуга трекінгу."""
    sat = 0.0 if p.get("sat", 1.0) == 0 else max(0.0, _scale(p.get("sat", 1.0), 1.0, m))
    tr, tg, tb = [_scale(t, 1.0, m) for t in p.get("tint", (1, 1, 1))]
    lift = max(0.0, p.get("lift", 0.0) * m)
    con = max(0.3, _scale(p.get("con", 1.0), 1.0, m))
    vig = p.get("vig", 0.0) * m
    scan = min(0.8, p.get("scan", 0.0) * m)
    sh = p.get("shift", 0.0) * m
    fl = p.get("flick", 0.0) * m
    band = p.get("band", 0.0) * m
    R = "getr1b(x + %.5f/w, y)" % sh if sh else "r1"
    B = "getb1b(x - %.5f/w, y)" % sh if sh else "b1"
    G = "g1"
    L = "(%s*0.299 + %s*0.587 + %s*0.114)" % (R, G, B)
    fac = "(1 - %.4f*pow(((x-0.5)*(x-0.5) + (y-0.5)*(y-0.5))*2, 1.5))" % vig
    if scan:
        fac += "*(1 - %.4f*0.5*(1 + sin(y*h*3.14159/1.5)))" % scan
    if fl:
        fac += "*(1 + %.4f*sin(time*12.9898)*sin(time*4.1414 + 1.3))" % fl
    add = " + %.4f*pow(max(0, sin(y*6.2832 - time*0.21)), 60)" % band if band else ""

    def ch(C, t):
        v = "(%s*(1-%.4f) + %s*%.4f)*%.4f" % (L, sat, C, sat, t)
        v = "((%s - 0.5)*%.4f + 0.5)" % (v, con)
        v = "(%s*(1-%.4f) + %.4f)" % (v, lift, lift)
        return "%s*%s%s" % (v, fac, add)
    return ch(R, tr), ch(G, tg), ch(B, tb)


# ------------------------------------------------------------------ колір фактури через LUT (сторінка Color)
# DaVinci приймає LUT лише зі своєї папки LUT (або підпапок)
# на Mac головна папка LUT — системна /Library/…; запасна — у папці користувача
# на Windows — C:\\ProgramData\\Blackmagic Design\\…\\Support\\LUT; запасна — %APPDATA%\\…\\Support\\LUT
if IS_WIN:
    LUT_DIRS = [Path(os.environ.get("PROGRAMDATA") or "C:/ProgramData") / "Blackmagic Design" / "DaVinci Resolve" /
                "Support" / "LUT" / "Svit Editor",
                RESOLVE_SUPPORT / "LUT" / "Svit Editor"]
else:
    LUT_DIRS = [Path("/Library/Application Support/Blackmagic Design/DaVinci Resolve/LUT/Svit Editor"),
                Path.home() / "Library" / "Application Support" / "Blackmagic Design" / "DaVinci Resolve" / "LUT" /
                "Svit Editor"]
LUT_SUB = "Svit Editor\\" if IS_WIN else "Svit Editor/"     # шлях LUT відносно папки LUT DaVinci
LUT_DIR = LUT_DIRS[0]


def lut_dir():
    for d in LUT_DIRS:
        try:
            d.mkdir(parents=True, exist_ok=True)
            t = d / ".w"
            t.write_text("1")
            t.unlink()
            return d
        except Exception:
            continue
    return LUT_DIRS[-1]


def look_color(p, m, r, g, b):
    sat = 0.0 if p.get("sat", 1.0) == 0 else max(0.0, _scale(p.get("sat", 1.0), 1.0, m))
    tint = [_scale(t, 1.0, m) for t in p.get("tint", (1, 1, 1))]
    lift = max(0.0, p.get("lift", 0.0) * m)
    con = max(0.3, _scale(p.get("con", 1.0), 1.0, m))
    lum = r * 0.299 + g * 0.587 + b * 0.114
    out = []
    for c, t in zip((r, g, b), tint):
        v = (lum * (1 - sat) + c * sat) * t
        v = (v - 0.5) * con + 0.5
        v = v * (1 - lift) + lift
        out.append(min(1.0, max(0.0, v)))
    return out


def make_lut(name, m, size=17):
    d = lut_dir()
    path = d / ("svit_%s_%02d.cube" % (name, int(round(m * 10))))
    if path.exists():
        return path
    p = LOOKS[name]
    lines = ['TITLE "Svit %s"' % name, "LUT_3D_SIZE %d" % size, "DOMAIN_MIN 0 0 0", "DOMAIN_MAX 1 1 1"]
    n = float(size - 1)
    for bi in range(size):          # у .cube найшвидше змінюється червоний
        for gi in range(size):
            for ri in range(size):
                lines.append("%.6f %.6f %.6f" % tuple(look_color(p, m, ri / n, gi / n, bi / n)))
    path.write_text("\n".join(lines) + "\n")
    return path


def apply_conv_luts(sess, pairs, stats=None):
    """Один лог для всього: на кліпи «не того» профілю — LUT переведення в обраний лог (перша нода Color).
    pairs — [(timeline item, шлях до .cube)]. Кліпи, що вже в цьому лозі, сюди не потрапляють."""
    if not pairs:
        return
    import shutil
    d = lut_dir()
    rels = {}
    for _, src in pairs:
        if src in rels:
            continue
        try:
            dst = d / Path(src).name
            shutil.copyfile(src, str(dst))
            rels[src] = (LUT_SUB + dst.name, str(dst))
        except Exception as e:
            L("  LUT логу не скопіювався: %s" % e)
            rels[src] = (None, src)
    try:
        sess.project.RefreshLUTList()
    except Exception:
        pass
    ok, how = 0, {}
    for ti, src in pairs:
        rel, ab = rels[src]
        done = False
        tries = [("item-rel", lambda: rel and ti.SetLUT(1, rel)), ("item-abs", lambda: ti.SetLUT(1, ab)),
                 ("graph-rel", lambda: rel and ti.GetNodeGraph().SetLUT(1, rel)),
                 ("graph-abs", lambda: ti.GetNodeGraph().SetLUT(1, ab))]
        for name, fn in tries:
            try:
                if fn():
                    done = True
                    how[name] = how.get(name, 0) + 1
                    break
            except Exception as e:
                how["err:" + name] = str(e)[:80]
        ok += 1 if done else 0
    L("  Лог: LUT переведення на %d з %d шматків (%s)" % (ok, len(pairs), how))
    if stats is not None:
        stats["logconv"] = stats.get("logconv", 0) + ok
        stats["logconv_total"] = stats.get("logconv_total", 0) + len(pairs)


def apply_look_lut(sess, items, look, strength, stats=None):
    """Колір вінтажу на першу ноду сторінки Color — працює навіть без Fusion."""
    if look not in LOOKS:
        return False
    try:
        m = 0.4 + 0.9 * max(0.0, min(1.0, float(strength)))
        path = make_lut(look, m)
        try:
            sess.project.RefreshLUTList()
        except Exception:
            pass
        ok = 0
        rel = LUT_SUB + path.name
        how = {}
        for ti in items:
            done = False
            for name, fn in (("item-rel", lambda: ti.SetLUT(1, rel)),
                             ("item-abs", lambda: ti.SetLUT(1, str(path))),
                             ("graph-rel", lambda: ti.GetNodeGraph().SetLUT(1, rel)),
                             ("graph-abs", lambda: ti.GetNodeGraph().SetLUT(1, str(path)))):
                try:
                    if fn():
                        done = True
                        how[name] = how.get(name, 0) + 1
                        break
                except Exception as e:
                    how["err:" + name] = str(e)[:80]
            ok += 1 if done else 0
        L("  LUT спроби: %s · файл %s" % (how or "усі 4 способи повернули False", path))
        L("  LUT %s: застосовано на %d з %d шматків (%s)" % (look, ok, len(items), path.name))
        if stats is not None:
            stats["lut"] = stats.get("lut", 0) + ok
        return ok == len(items) and ok > 0
    except Exception as e:
        L("  LUT не вдався: %s" % e)
        return False


# ------------------------------------------------------------------ стокові ефекти DaVinci (Resolve FX) у Fusion
_OFX = {"ids": None}
OFX_WANT = {"analog": "analogdamage", "filmdamage": "filmdamage", "shake": "camerashake", "glow": "resolvefx.glow",
            "grain": "filmgrain", "scanlines": "scanlines", "vignette": "vignett", "aberration": "chromaticaberration",
            "flare": "lensflare", "prism": "prismblur", "halation": "halation"}


def ofx_ids(comp=None):
    """Шукає в реєстрі Fusion стокові Resolve FX. Результат кешується на сесію і пишеться в журнал."""
    if _OFX["ids"] is not None:
        return _OFX["ids"]
    found = {}
    ids = set()
    try:
        fu = get_resolve().Fusion()
        for n in range(0, 40):
            try:
                lst = fu.GetRegList(n)
            except Exception:
                continue
            vals = lst.values() if isinstance(lst, dict) else (lst or [])
            for r in vals:
                try:
                    i = (r.GetAttrs() or {}).get("REGS_ID")
                    if i and str(i).lower().startswith("ofx."):
                        ids.add(str(i))
                except Exception:
                    pass
            if len(ids) > 30:
                break
    except Exception as e:
        L("Реєстр Fusion недоступний: %s" % e)
    for key, sub in OFX_WANT.items():
        for i in sorted(ids):
            if sub in i.lower().replace(" ", ""):
                found[key] = i
                break
    # якщо реєстр не прочитався — пробуємо типові назви
    if not found and comp is not None:
        for key, guess in (("analog", "ofx.com.blackmagicdesign.resolvefx.AnalogDamage"),
                           ("filmdamage", "ofx.com.blackmagicdesign.resolvefx.FilmDamage"),
                           ("shake", "ofx.com.blackmagicdesign.resolvefx.CameraShake"),
                           ("glow", "ofx.com.blackmagicdesign.resolvefx.Glow"),
                           ("grain", "ofx.com.blackmagicdesign.resolvefx.FilmGrain"),
                           ("scanlines", "ofx.com.blackmagicdesign.resolvefx.Scanlines")):
            try:
                t = comp.AddTool(guess, -32768, -32768)
                if t:
                    found[key] = guess
                    t.Delete()
            except Exception:
                pass
    L("Стокові Resolve FX: у реєстрі ofx-інструментів %d; знайдено: %s" % (len(ids), found or "нічого"))
    _OFX["ids"] = found
    return found


_OFX_LOGGED = set()


OFX_PARAMS = {
    # тряска без обертання й зуму, лише легке зміщення
    "shake": {"RAmpl": 0.0, "ZAmpl": 0.0},
    # Analog Damage: без «телевізійної» розгортки й темних кутів кінескопа — це вони давали чорні рамки по краях
    "analog": {"scanIsEnabled": 0, "telecineVignetting": 0.0, "telecineShutterWeave": 0.0},
}


def ofx_node(comp, chain, cur, key, blend, params=None):
    """Додає стоковий ефект DaVinci; blend — сила (0…1). Повертає True, якщо вийшло."""
    ids = ofx_ids(comp)
    if key not in ids:
        return False
    try:
        x, y = _next_pos()
        t = comp.AddTool(ids[key], x, y)
        if not t:
            return False
        linked = False
        for inp in ("Source", "Input", "Background"):
            try:
                r = t.ConnectInput(inp, cur[0])
                try:
                    out = getattr(t, inp).GetConnectedOutput()
                except Exception:
                    out = None
                if r or out:
                    linked = True
                    break
            except Exception:
                pass
        if not linked:
            L("  стоковий %s: не знайшов вхід для картинки" % key)
            try:
                t.Delete()
            except Exception:
                pass
            return False
        try:
            t.SetInput("Blend", max(0.05, min(1.0, float(blend))))
        except Exception:
            pass
        for pk, pv in dict(OFX_PARAMS.get(key, {}), **(params or {})).items():
            try:
                t.SetInput(pk, pv)
            except Exception:
                pass
        if key not in _OFX_LOGGED:
            _OFX_LOGGED.add(key)
            try:
                names = [(i.GetAttrs() or {}).get("INPS_ID") for i in (t.GetInputList() or {}).values()]
                L("  входи %s: %s" % (ids[key], ", ".join(str(x) for x in names[:60])))
            except Exception:
                pass
        cur[0] = t
        return True
    except Exception as e:
        L("  стоковий %s не додався: %s" % (key, e))
        return False


def flicker_keys(a, b, depth, base=1.0, step=2.0):
    """Мерехтіння ключовими кадрами (без виразів): значення стрибають кожні step кадрів."""
    keys, f, i = [], a, 0
    pattern = (0.0, 0.7, -0.4, 1.0, -0.8, 0.3, -0.2, 0.9, -0.6, 0.5)
    while f <= b:
        keys.append((f, base + depth * pattern[i % len(pattern)]))
        f += step
        i += 1
    return keys


# глобальні множники вигляду (повзунки «Вигляд» після монтажу): фантоми і зерно
# ghost — множник фантомів; grain — кількість зерна 0…1 (None = як задумано фактурою); live — живе налаштування
STYLE = {"ghost": 1.0, "grain": None, "live": False}
QUALITY = {"denoise": 0.0}
SVIT_COMP = "Svit"            # композиція з монтажу Svit
LOOK_COMP = "Svit Look"       # композиція з вікна «Мій таймлайн»


def _nm(t, name):
    """Фіксована назва вузла, щоб потім знайти його і підкрутити значення без перебудови."""
    try:
        t.SetAttrs({"TOOLS_Name": name})
    except Exception:
        pass
    return t


def _pass(t, off):
    try:
        t.SetAttrs({"TOOLB_PassThrough": bool(off)})
    except Exception:
        pass


def look_mult(look_strength):
    return 0.4 + 0.9 * max(0.0, min(1.0, float(look_strength)))


def look_grain(look, m):
    return min(1.0, 0.35 + 0.5 * m) if look in LOOKS and LOOKS[look].get("grain") else 0.0


def ghost_blend(look, m):
    return min(1.0, (0.25 + 0.1 * LOOKS.get(look, {}).get("shift", 1.5) * m) * STYLE["ghost"])


def set_dreamy(bl, mg, d):
    # м'яке сяйво без «туману»: невеликий радіус, слабке накладання
    bl.SetInput("XBlurSize", round(3 + 9 * max(d, 0.01), 1))
    mg.SetInput("Blend", round(0.08 + 0.32 * d, 3) if d > 0 else 0.0)
    _pass(bl, d <= 0)
    _pass(mg, d <= 0)


def set_halation(t, h):
    rid = ""
    try:
        rid = (t.GetAttrs() or {}).get("TOOLS_RegID", "")
    except Exception:
        pass
    if "SoftGlow" in rid:
        # halation як на плівці: світяться лише найсвітліші місця, вузько, тепло-помаранчевим, а не весь кадр
        for inp, v in (("Threshold", 0.86 - 0.12 * h), ("Gain", 0.3 + 0.9 * h), ("XGlowSize", 2.5 + 7 * h),
                       ("RedScale", 1.0), ("GreenScale", 0.55), ("BlueScale", 0.3)):
            try:
                t.SetInput(inp, v)
            except Exception:
                pass
    else:
        try:
            t.SetInput("Blend", min(1.0, 0.12 + 0.5 * h))
        except Exception:
            pass
    _pass(t, h <= 0)


def set_tone(bc, tone):
    tone = tone or {}
    for inp, v in (("Contrast", tone.get("contrast", 0)), ("Lift", tone.get("lift", 0)),
                   ("Gamma", tone.get("gamma", 1.0))):
        try:
            bc.SetInput(inp, float(v))
        except Exception:
            pass
    _pass(bc, not tone)


# Автоконтраст і експозиція — дві окремі ноди Fusion у кожному кліпі, щоб будь-яку можна було просто видалити:
#   SvExposure     — яскравість (Gamma): темне світлішає, пересвічене темнішає;
#   SvAutoContrast — контраст і чорне (Contrast, Lift).
# Старі монтажі мають одну спільну ноду SvTone — її теж підкручуємо.


def set_expo(t, tone):
    tone = tone or {}
    g = float(tone.get("gamma", 1.0))
    try:
        t.SetInput("Gamma", g)
    except Exception:
        pass
    _pass(t, abs(g - 1.0) < 0.005)


def set_contrast(t, tone):
    tone = tone or {}
    c, lf = float(tone.get("contrast", 0)), float(tone.get("lift", 0))
    for inp, v in (("Contrast", c), ("Lift", lf)):
        try:
            t.SetInput(inp, v)
        except Exception:
            pass
    _pass(t, abs(c) < 0.005 and abs(lf) < 0.005)


def set_tone_nodes(comp, tone):
    """Підкручує ноди тону, які є в композиції (видалені користувачем не повертаємо). True — хоч одна є."""
    found = False
    for name, fn in (("SvExposure", set_expo), ("SvAutoContrast", set_contrast), ("SvTone", set_tone)):
        try:
            t = comp.FindTool(name)
        except Exception:
            t = None
        if t:
            fn(t, tone)
            found = True
    return found


def set_grain(t, amt):
    try:
        t.SetInput("Blend", max(0.0, min(1.0, float(amt))))
    except Exception:
        pass
    _pass(t, amt <= 0.02)


def add_overlay(comp, chain, cur, ov):
    """Ефекти «на весь ролик» (як Adjustment Clip): дрімі і halation. Вузли будуються завжди
    (на нулі — вимкнені), щоб потім їх можна було підкручувати повзунками без перебудови."""
    how = []
    blur = float(ov.get("blur") or 0)
    hal = float(ov.get("halation") or 0)
    # дрімі (Orton): розмита копія накладається на різкий кадр режимом Screen — м'яке сяйво, а не просто мило
    orig = cur[0]
    bl = _nm(_tool(comp, "Blur"), "SvDreamyBlur")
    bl.ConnectInput("Input", orig)
    mg = _nm(_tool(comp, "Merge"), "SvDreamy")
    mg.ConnectInput("Background", orig)
    mg.ConnectInput("Foreground", bl)
    try:
        mg.SetInput("ApplyMode", "Screen")
    except Exception:
        pass
    set_dreamy(bl, mg, blur)
    cur[0] = mg
    if blur > 0:
        how.append("dreamy %.0f%%" % (blur * 100))
    # halation: стоковий ефект або червоно-помаранчеве світіння SoftGlow навколо світлих місць
    if ofx_node(comp, chain, cur, "halation", min(1.0, 0.12 + 0.5 * hal)):
        g = _nm(cur[0], "SvHal")
    else:
        g = _nm(chain(_tool(comp, "SoftGlow")), "SvHal")
        cur[0] = g
    set_halation(g, hal)
    if hal > 0:
        how.append("halation %.0f%%" % (hal * 100))
    return "+".join(how)


def add_look(comp, chain, cur, name, m, lut_ok=False, a=0.0, b=100.0):
    """Ланцюжок вінтажу лише зі стандартних вузлів Fusion і стокових Resolve FX (без виразів і Custom Tool)."""
    p = dict(LOOKS[name])
    how = []
    blend = min(1.0, 0.35 + 0.5 * m)
    # без хитання/кручення кадру і без Prism Blur (він двоїть контур — «силует»)
    stock = {"vhs": ["analog", "prism", "vignette"], "lostwave": ["analog", "prism", "glow", "vignette"],
             "crt": ["scanlines", "glow", "vignette"], "film8": ["filmdamage", "grain", "vignette"],
             "film16": ["grain", "vignette"], "bwfilm": ["filmdamage", "grain", "vignette"],
             "dream": ["glow", "vignette"], "camcorder": ["prism", "vignette"]}.get(name, [])
    used = []
    for key in stock:
        bl = blend
        if key == "shake":
            bl = min(0.6, p["weave"] * 150 * m)          # ледь помітне хитання кадру
        elif key == "prism":
            bl = max(0.03, ghost_blend(name, m))       # фантоми (нерухомі); 0 — вимикаємо вузол
        elif key == "grain":
            continue                                   # зерно — окремим вузлом SvGrain
        elif key == "vignette":
            bl = min(0.55, p.get("vig", 0.3) * 0.8 * m)    # м'яка віньєтка, без чорної рамки
        if bl > 0.02 and ofx_node(comp, chain, cur, key, bl):
            used.append(key)
            if key == "prism":
                _nm(cur[0], "SvGhost")
                _pass(cur[0], ghost_blend(name, m) <= 0.02)
    if used:
        how.append("стокові:" + "+".join(used))
    if "analog" in used:
        p.pop("hblur", None)
    if "glow" in used:
        p.pop("glow", None)
    if p.get("hblur") or p.get("blur"):
        bl = chain(_tool(comp, "Blur"))
        if p.get("hblur"):
            bl.SetInput("LockXY", 0)
            bl.SetInput("XBlurSize", p["hblur"] * m)
            bl.SetInput("YBlurSize", 0.0)
        else:
            bl.SetInput("XBlurSize", p["blur"] * m)
        cur[0] = bl
        how.append("blur")
    # колір: LUT на сторінці Color; якщо LUT не став — простими вузлами
    if lut_ok:
        how.append("LUT")
    else:
        bc = chain(_tool(comp, "BrightnessContrast"))
        bc.SetInput("Saturation", 0.0 if p.get("sat", 1.0) == 0 else max(0.0, _scale(p.get("sat", 1.0), 1.0, m)))
        bc.SetInput("Contrast", max(-0.5, (_scale(p.get("con", 1.0), 1.0, m) - 1.0)))
        bc.SetInput("Lift", max(0.0, p.get("lift", 0.0) * m))
        cur[0] = bc
        tr_, tg_, tb_ = [_scale(t, 1.0, m) for t in p.get("tint", (1, 1, 1))]
        if max(abs(tr_ - 1), abs(tg_ - 1), abs(tb_ - 1)) > 0.005:
            cg = chain(_tool(comp, "ColorGain"))
            for inp, v in (("GainRed", tr_), ("GainGreen", tg_), ("GainBlue", tb_)):
                try:
                    cg.SetInput(inp, v)
                except Exception:
                    pass
            cur[0] = cg
        how.append("color")
    if p.get("flick"):
        fl = chain(_tool(comp, "BrightnessContrast"))
        cur[0] = fl
        keyframe(comp, fl, "Gain", flicker_keys(a, b, p["flick"] * m * 1.5), a, b)
        how.append("flicker")
    if p.get("glow"):
        gl = chain(_tool(comp, "SoftGlow"))
        gl.SetInput("Gain", 0.3 + 0.6 * p["glow"] * m)
        cur[0] = gl
        how.append("glow")
    return "+".join(how)


def layout_nodes(comp, mi, mo):
    """Розкладає вузли рядком MediaIn → … → MediaOut, щоб у Fusion їх було видно (а не купою)."""
    try:
        frame = getattr(comp, "CurrentFrame", None)
        flow = frame.FlowView if frame else None
        if not flow:
            return "позиції при створенні"
        x0, y0 = 0.0, 0.0
        try:
            pos = flow.GetPos(mi)
            if pos:
                vals = list(pos.values()) if isinstance(pos, dict) else list(pos)
                x0, y0 = float(vals[0]), float(vals[1])
        except Exception:
            pass
        order, t = [], mo
        for _ in range(60):
            try:
                o = t.Input.GetConnectedOutput() if t is mo else None
            except Exception:
                o = None
            nxt = None
            for inp in ("Input", "Source", "Background"):
                try:
                    o = getattr(t, inp).GetConnectedOutput()
                    if o:
                        nxt = o.GetTool()
                        break
                except Exception:
                    continue
            if nxt is None or nxt.Name == mi.Name:
                break
            order.append(nxt)
            t = nxt
        order.reverse()
        for i, tool in enumerate(order, 1):
            flow.SetPos(tool, x0 + i * 1.2, y0)
        flow.SetPos(mo, x0 + (len(order) + 1) * 1.2, y0)
        return len(order)
    except Exception as e:
        L("  розкладка вузлів не вдалась: %s" % e)
        return -1


def _animated(tool, inp, a, b):
    try:
        va, vb = tool.GetInput(inp, a), tool.GetInput(inp, b)
        if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
            return abs(va - vb) > 1e-4
    except Exception:
        pass
    return False


def piecewise(keys):
    """Вираз Fusion: лінійно між ключами, до першого і після останнього — тримає значення."""
    keys = sorted((float(f), float(v)) for f, v in keys)
    expr = "%f" % keys[-1][1]
    for (f0, v0), (f1, v1) in reversed(list(zip(keys[:-1], keys[1:]))):
        seg = "%f + (%f)*(time - %f)/%f" % (v0, v1 - v0, f0, max(1.0, f1 - f0))
        expr = "iif(time < %f, %s, %s)" % (f1, seg, expr)
    return "iif(time < %f, %f, %s)" % (keys[0][0], keys[0][1], expr)


def clamp_t(t0, n):
    return "max(0, min(1, (time - %f)/%f))" % (t0, max(1.0, n))


def add_transition(comp, chain, cur, kind, side, a, b, n, k):
    """Перехід на початку (side='in') або в кінці (side='out') шматка. Пара out+in на сусідніх шматках
    дає склейку-перехід: наїзд, свайп, затемнення, спалах, глітч, розмиття."""
    t0 = a if side == "in" else b - n
    if kind == "zoom":
        tr = chain(_tool(comp, "Transform"))
        cur[0] = tr
        peak = 1.35 + 0.35 * k
        keys = [(a, peak), (a + n, 1.0)] if side == "in" else [(b - n, 1.0), (b, peak)]
        how = keyframe(comp, tr, "Size", keys, a, b)
        bl = chain(_tool(comp, "Blur"))
        cur[0] = bl
        bk = [(a, 10 + 15 * k), (a + n, 0.0)] if side == "in" else [(b - n, 0.0), (b, 10 + 15 * k)]
        keyframe(comp, bl, "XBlurSize", bk, a, b)
        return how
    if kind == "whip":
        tr = chain(_tool(comp, "Transform"))
        cur[0] = tr
        keys = [(a, 1.25), (a + n, 1.0)] if side == "in" else [(b - n, 1.0), (b, 1.25)]
        keyframe(comp, tr, "Size", keys, a, b)
        bl = chain(_tool(comp, "Blur"))
        bl.SetInput("LockXY", 0)
        bl.SetInput("YBlurSize", 0.0)
        bk = [(a, 50 + 50 * k), (a + n, 0.0)] if side == "in" else [(b - n, 0.0), (b, 50 + 50 * k)]
        cur[0] = bl
        return keyframe(comp, bl, "XBlurSize", bk, a, b)
    if kind in ("dip", "white"):
        bc = chain(_tool(comp, "BrightnessContrast"))
        cur[0] = bc
        if kind == "dip":
            keys = [(a, 0.0), (a + n, 1.0)] if side == "in" else [(b - n, 1.0), (b, 0.0)]
            return keyframe(comp, bc, "Gain", keys, a, b)
        nw = max(1.0, min(n, round(n / 3.0)))   # спалах-перехід коротший за інші
        keys = [(a, 0.9), (a + nw, 0.0)] if side == "in" else [(b - nw, 0.0), (b, 0.9)]
        return keyframe(comp, bc, "Brightness", keys, a, b)
    if kind == "glitch":
        keys = [(a, 1.0), (a + n, 0.0)] if side == "in" else [(b - n, 0.0), (b, 1.0)]
        if ofx_node(comp, chain, cur, "prism", 1.0):
            keyframe(comp, cur[0], "Blend", keys, a, b)
        sh = chain(_tool(comp, "Transform"))
        cur[0] = sh
        t0 = a if side == "in" else b - n
        jit = [(t0 + i, (0.03 if i % 2 else -0.02) * (1 + k)) for i in range(int(n) + 1)]
        jit = [(f, 1.0 + v) for f, v in jit] + ([(a + n + 1, 1.0)] if side == "in" else [])
        if side == "out":
            jit = [(b - n - 1, 1.0)] + jit
        return keyframe(comp, sh, "Size", sorted(jit), a, b)
    if kind == "blur":
        bl = chain(_tool(comp, "Blur"))
        cur[0] = bl
        bk = [(a, 20 + 20 * k), (a + n, 0.0)] if side == "in" else [(b - n, 0.0), (b, 20 + 20 * k)]
        return keyframe(comp, bl, "XBlurSize", bk, a, b)
    raise RuntimeError("невідомий перехід %s" % kind)


TRANSITIONS = ("zoom", "whip", "dip", "white", "glitch", "blur")


def keyframe(comp, tool, inp, keys, a, b):
    """Ключові кадри на вході Fusion-вузла. keys — [(кадр, значення)].
    Пробує кілька способів API і перевіряє, що анімація справді є. Повертає назву способу."""
    errs = []
    # 1) BezierSpline-модифікатор + SetInput з часом
    try:
        tool.AddModifier(inp, "BezierSpline")
        for f, v in keys:
            tool.SetInput(inp, float(v), f)
        if _animated(tool, inp, keys[0][0], keys[-1][0]):
            return "keyframes"
    except Exception as e:
        errs.append("1: %s" % e)
    # 2) окремий сплайн + SetKeyFrames
    try:
        spl = comp.AddTool("BezierSpline", -32768, -32768)
        if spl:
            spl.SetKeyFrames(dict((float(f), {1: float(v)}) for f, v in keys), True)
            getattr(tool, inp).ConnectTo(spl)
            if _animated(tool, inp, keys[0][0], keys[-1][0]):
                return "spline"
    except Exception as e:
        errs.append("2: %s" % e)
    # 3) вираз: кусково-лінійна функція часу (працює завжди, але це не ключові кадри)
    try:
        try:
            getattr(tool, inp).ConnectTo(None)
        except Exception:
            pass
        getattr(tool, inp).SetExpression(piecewise(keys))
        return "expression" if _animated(tool, inp, keys[0][0], keys[-1][0]) else "expression?"
    except Exception as e:
        errs.append("3: %s" % e)
    raise RuntimeError("анімація %s не створилась (%s)" % (inp, "; ".join(errs) or "без помилок, але значення не змінюється"))


COMP_TMP = HOME / "comps"


def commit_comp(ti, comp, label, verbose=False, comp_name=SVIT_COMP):
    """DaVinci показує на сторінці Edit лише «збережені» композиції. Зібрану скриптом композицію
    експортуємо у файл і імпортуємо назад штатною функцією — як при ручному Import Fusion Composition —
    робимо її активною, а чернетку видаляємо."""
    try:
        COMP_TMP.mkdir(parents=True, exist_ok=True)
        before = list(ti.GetFusionCompNameList() or [])
        path = COMP_TMP / ("c_%d.comp" % int(time.time() * 1000))
        ok_exp = ti.ExportFusionComp(str(path), len(before) or 1)
        if not ok_exp or not path.exists():
            return "export=%s" % ok_exp
        new = ti.ImportFusionComp(str(path))
        after = list(ti.GetFusionCompNameList() or [])
        added = [n for n in after if n not in before]
        res = "export ok, import=%s, нові=%s" % (bool(new), added)
        if added:
            ti.LoadFusionCompByName(added[-1])
            for old in before:
                try:
                    ti.DeleteFusionCompByName(old)
                except Exception:
                    pass
            try:
                ti.RenameFusionCompByName(added[-1], comp_name)
            except Exception:
                pass
            res += ", активна=%s, лишились=%s" % (added[-1], ti.GetFusionCompNameList())
        elif before:
            # DaVinci 21 інколи не додає імпортовану копію — лишаємо зібрану композицію і даємо їй нашу назву,
            # щоб потім «Вигляд» і «Мій таймлайн» її впізнали
            try:
                ti.LoadFusionCompByName(before[-1])
                ok_rn = ti.RenameFusionCompByName(before[-1], comp_name)
                res += ", перейменовано %s→%s: %s" % (before[-1], comp_name, ok_rn)
            except Exception as e:
                res += ", перейменування: %s" % e
        try:
            path.unlink()
        except Exception:
            pass
        return res
    except Exception as e:
        return "помилка: %s" % e


_DN_LOGGED = [False]


def add_denoise(comp, chain, cur, amount):
    """Шумодав першим вузлом (до зумів і ефектів): вбудований у Fusion Remove Noise. Сила — через Blend."""
    t = _nm(chain(_tool(comp, "RemoveNoise")), "SvDenoise")
    if not _DN_LOGGED[0]:
        _DN_LOGGED[0] = True
        try:
            lst = t.GetInputList() or {}
            names = [(v.GetAttrs() or {}).get("INPS_ID") for v in (lst.values() if isinstance(lst, dict) else lst)]
            L("  Remove Noise: входи %s" % [n for n in names if n][:40])
        except Exception:
            pass
    try:
        t.SetInput("Blend", float(amount))
    except Exception:
        pass
    cur[0] = t
    return "%.0f%%" % (amount * 100)


def apply_fusion(ti, ratio=None, fx=(), strength=0.5, label="", look=None, look_strength=0.6,
                 tin=None, tout=None, lut_ok=False, verbose=False, overlay=None, tone=None, speed=0.6,
                 comp_name=SVIT_COMP, meta=None, tr_cap=None, denoise=0.0):
    """Плавний наїзд і ефекти через Fusion: MediaIn → [сповільнення] → [рух/тряска] → [розмиття] →
    [Ч/Б] → [світіння] → [зерно] → [спалах] → MediaOut. Повертає (зроблено, помилки)."""
    fx = set(fx or ()) - {"slowmo"}          # швидкість відео не змінюємо
    look = look if look in LOOKS else None
    tin = tin if tin in TRANSITIONS else None
    tout = tout if tout in TRANSITIONS else None
    overlay = overlay or {}
    has_ov = any(float(v or 0) > 0 for v in overlay.values())
    denoise = max(0.0, min(1.0, float(denoise or 0)))
    if not fx and not ratio and not look and not tin and not tout and not has_ov and not tone and not STYLE["live"] \
            and not denoise:
        return [], []
    done, errs = [], []
    comp = None
    _POS[0] = 0
    try:
        comp = ti.AddFusionComp()
        if not comp:
            return [], ["AddFusionComp повернув None"]
        # робимо нову композицію активною (саме вона йде в картинку)
        try:
            names = ti.GetFusionCompNameList() or []
            if names:
                ti.LoadFusionCompByName(names[-1])
        except Exception:
            pass
        mi = list((comp.GetToolList(False, "MediaIn") or {}).values())
        mo = list((comp.GetToolList(False, "MediaOut") or {}).values())
        # DaVinci 18 на Windows під навантаженням наповнює нову композицію не одразу —
        # чекаємо до ~3 с і перечитуємо її з кліпу
        tries = 0
        while (not mi or not mo) and tries < 12:
            tries += 1
            time.sleep(0.25)
            try:
                names = ti.GetFusionCompNameList() or []
                c2 = ti.GetFusionCompByName(names[-1]) if names else None
                if c2:
                    comp = c2
            except Exception:
                pass
            mi = list((comp.GetToolList(False, "MediaIn") or {}).values())
            mo = list((comp.GetToolList(False, "MediaOut") or {}).values())
        if tries and mi and mo:
            L("  композиція наповнилась після %.2f с очікування" % (tries * 0.25))
        if not mi or not mo:
            # порожня композиція без MediaOut на кліпі — зайва (і важка для DaVinci): прибираємо її
            try:
                names = ti.GetFusionCompNameList() or []
                if len(names) > 1:
                    ti.DeleteFusionCompByName(names[-1])
                    ti.LoadFusionCompByName(names[0])
            except Exception:
                pass
            return [], ["у композиції немає MediaIn/MediaOut"]
        comp.Lock()
        attrs = comp.GetAttrs() or {}
        a = attrs.get("COMPN_RenderStart")
        b = attrs.get("COMPN_RenderEnd")
        if a is None or b is None or b <= a:
            a, b = 0, max(1, int(ti.GetDuration() or 2) - 1)
        a, b = float(a), float(b)
        k = max(0.1, min(1.0, float(strength)))
        cur = [mi[0]]
        if meta is not None:          # що зроблено на шматку — щоб «Підлаштувати переходи» знало це після правок
            try:
                mi[0].SetInput("Comments", "svit:" + json.dumps(meta, ensure_ascii=False))
            except Exception:
                pass

        def chain(tool):
            tool.ConnectInput("Input", cur[0])
            return tool

        def step(name, fn):
            try:
                how = fn()
                done.append(name + ("(" + how + ")" if how else ""))
            except Exception as e:
                errs.append("%s: %s" % (name, e))

        if denoise:
            step("шумодав", lambda: add_denoise(comp, chain, cur, denoise))

        def f():
            ex = _nm(chain(_tool(comp, "BrightnessContrast")), "SvExposure")
            set_expo(ex, tone)
            cur[0] = ex
            return ("g%.2f" % (tone or {}).get("gamma", 1)) if tone else "вимк."
        step("експозиція", f)

        def f():
            ct = _nm(chain(_tool(comp, "BrightnessContrast")), "SvAutoContrast")
            set_contrast(ct, tone)
            cur[0] = ct
            return ("c%+.2f l%+.2f" % ((tone or {}).get("contrast", 0), (tone or {}).get("lift", 0))) if tone else "вимк."
        step("автоконтраст", f)
        fl_n = max(1.0, round(1 + (1 - float(speed)) * 5))      # спалах: 1…6 кадрів
        stock_shake = False
        if "shake" in fx and ofx_node(comp, chain, cur, "shake", 0.25 + 0.35 * k):
            stock_shake = True
            done.append("shake(стоковий)")
        if ratio or ("shake" in fx and not stock_shake):
            def f():
                tr = chain(_tool(comp, "Transform"))
                cur[0] = tr
                how = ""
                if ratio:
                    how = keyframe(comp, tr, "Size", [(a, 1.0), (b, float(ratio))], a, b)
                if "shake" in fx and not stock_shake:
                    sh = chain(_tool(comp, "Transform"))
                    cur[0] = sh
                    pk = 1.04 + 0.04 * k     # удар-«поштовх» замість кручення
                    keyframe(comp, sh, "Size", [(a, pk), (a + 2, 1.0), (a + 4, 1.0 + (pk - 1) / 2), (a + 7, 1.0)], a, b)
                return how
            step("zoom" if ratio else "shake", f)
        if look:
            def f():
                return add_look(comp, chain, cur, look, 0.4 + 0.9 * max(0.0, min(1.0, float(look_strength))), lut_ok,
                                a, b)
            step("look:" + look, f)
        step("на весь ролик", lambda: add_overlay(comp, chain, cur, overlay))
        # зерно: одним вузлом SvGrain (кількість з повзунка або як задумано фактурою)
        gr = STYLE["grain"]
        if gr is None:
            gr = look_grain(look, look_mult(look_strength))
            if "grain" in fx:
                gr = max(gr, min(1.0, 0.4 + 0.6 * k))
        fx = fx - {"grain"}

        def f():
            if ofx_node(comp, chain, cur, "grain", max(0.05, gr)):
                g = _nm(cur[0], "SvGrain")
            else:
                g = _nm(chain(_tool(comp, "FilmGrain")), "SvGrain")
                cur[0] = g
            set_grain(g, gr)
            return "%.0f%%" % (gr * 100) if gr > 0.02 else "вимк."
        if gr > 0.0 or STYLE["live"] or look:
            step("зерно", f)
        if "blur_in" in fx:
            def f():
                bl = chain(_tool(comp, "Blur"))
                cur[0] = bl
                return keyframe(comp, bl, "XBlurSize", [(a, 6.0 + 14.0 * k), (min(b, a + 8), 0.0)], a, b)
            step("blur_in", f)
        if "bw" in fx:
            def f():
                bc = chain(_tool(comp, "BrightnessContrast"))
                bc.SetInput("Saturation", 0.0)
                bc.SetInput("Contrast", 0.08 + 0.12 * k)
                cur[0] = bc
            step("bw", f)
        if "glow" in fx and ofx_node(comp, chain, cur, "glow", 0.3 + 0.6 * k):
            done.append("glow(стоковий)")
        elif "glow" in fx:
            def f():
                g = chain(_tool(comp, "SoftGlow"))
                g.SetInput("Gain", 0.4 + 0.8 * k)
                cur[0] = g
            step("glow", f)
        if "rgb" in fx:
            def f():
                if ofx_node(comp, chain, cur, "prism", 1.0):
                    return keyframe(comp, cur[0], "Blend", [(a, 0.6 + 0.4 * k), (min(b, a + 6), 0.0)], a, b)
                bl = chain(_tool(comp, "Blur"))
                bl.SetInput("LockXY", 0)
                bl.SetInput("YBlurSize", 0.0)
                cur[0] = bl
                return keyframe(comp, bl, "XBlurSize", [(a, 15 + 20 * k), (min(b, a + 6), 0.0)], a, b)
            step("rgb", f)
        if "fade_in" in fx:
            def f():
                fd = chain(_tool(comp, "BrightnessContrast"))
                cur[0] = fd
                return keyframe(comp, fd, "Gain", [(a, 0.0), (min(b, a + 10 + 8 * k), 1.0)], a, b)
            step("fade_in", f)
        if "flash" in fx:
            def f():
                fl = chain(_tool(comp, "BrightnessContrast"))
                cur[0] = fl
                return keyframe(comp, fl, "Brightness", [(a, 0.5 + 0.45 * k), (min(b, a + fl_n), 0.0)], a, b)
            step("flash", f)
        # тривалість переходу: швидко = 2 кадри, повільно = 12 (але не більше третини шматка)
        n_tr = max(2.0, min(round(2 + (1 - float(speed)) * 10), (b - a) / 3.0))
        cap_in, cap_out = tr_cap or (None, None)
        n_in = max(1.0, min(n_tr, cap_in)) if cap_in else n_tr
        n_out = max(1.0, min(n_tr, cap_out)) if cap_out else n_tr
        if tin:
            step("in:" + tin, lambda: add_transition(comp, chain, cur, tin, "in", a, b, n_in, k))
        if tout:
            step("out:" + tout, lambda: add_transition(comp, chain, cur, tout, "out", a, b, n_out, k))
        mo[0].ConnectInput("Input", cur[0])
        n_nodes = layout_nodes(comp, mi[0], mo[0])
        if verbose:
            L("  вузлів у ланцюжку: %s" % n_nodes)
            diag = {}
            try:
                diag["range"] = (a, b, attrs.get("COMPN_GlobalStart"), attrs.get("COMPN_GlobalEnd"))
            except Exception:
                pass
            try:
                diag["comps"] = ti.GetFusionCompNameList()
            except Exception:
                pass
            try:
                diag["tools"] = [t.Name for t in (comp.GetToolList(False) or {}).values()]
            except Exception:
                pass
            try:
                diag["mediaout<-"] = mo[0].Input.GetConnectedOutput().GetTool().Name
            except Exception as e:
                diag["mediaout<-"] = "? (%s)" % e
            L("  ДІАГНОСТИКА %s: %s" % (label, diag))
    except Exception as e:
        errs.append("fusion: %s" % e)
    finally:
        if comp is not None:
            try:
                comp.Unlock()
            except Exception:
                pass
    if comp is not None and done:
        cr = commit_comp(ti, comp, label, verbose, comp_name)
        if verbose or not cr.startswith("export ok"):
            L("  commit %s: %s" % (label, cr))
    L("  Fusion %s: %s%s" % (label, ", ".join(done) or "—", ("; ПОМИЛКИ: " + " | ".join(errs)) if errs else ""))
    return done, errs


def is_video(ti):
    try:
        return ti.GetTrackTypeAndIndex()[0] == "video"
    except Exception:
        return True


def find_or_import(sess, path):
    """Аудіофайл треку: шукаємо в Media Pool за шляхом, якщо немає — імпортуємо."""
    mp = sess.project.GetMediaPool()
    want = same_path(path)
    found = []

    def walk(folder):
        for c in folder.GetClipList() or []:
            try:
                fp = c.GetClipProperty("File Path")
            except Exception:
                fp = None
            if fp and same_path(fp) == want:
                found.append(c)
                return
        for sub in folder.GetSubFolderList() or []:
            if not found:
                walk(sub)
    walk(mp.GetRootFolder())
    if found:
        return found[0]
    imported = mp.ImportMedia([path]) or []
    return imported[0] if imported else None


def timeline_fps(tl):
    try:
        return float(tl.GetSetting("timelineFrameRate") or 25)
    except Exception:
        return 25.0


def place_song(sess, mp, tl, mus, start):
    song = find_or_import(sess, mus["path"])
    if song is None:
        L("Трек не знайдено: %s" % mus["path"])
        return
    try:
        sfps = float(str(song.GetClipProperty("FPS") or "").split()[0])
    except Exception:
        sfps = timeline_fps(tl)
    track = int(mus.get("track") or 1)       # 2 — коли на A1 звучить голос із відео
    if track > 1:
        add_audio_track(tl, track)
    try:
        if tl.GetTrackCount("audio") < track:
            L("Трек: не вдалось додати аудіодоріжку A%d — кладу на A1" % track)
            track = 1
    except Exception:
        track = 1
    info = {"mediaPoolItem": song, "mediaType": 2, "trackIndex": track,
            "startFrame": int(round(mus["start"] * sfps)), "endFrame": int(round(mus["end"] * sfps)),
            "recordFrame": start}
    got = mp.AppendToTimeline([info]) or []
    if not got:
        # A1 зайнятий голосом з відео (DaVinci не кладе поверх) — нова доріжка в кінці
        n = (tl.GetTrackCount("audio") or 1) + 1
        add_audio_track(tl, n)
        if tl.GetTrackCount("audio") >= n:
            got = mp.AppendToTimeline([dict(info, trackIndex=n)]) or []
            track = n
    L("Трек «%s»: %s (A%d, %.1f–%.1f с, кадр %d)" % (os.path.basename(mus["path"]),
                                                   "на таймлайні" if got else "НЕ ліг на таймлайн",
                                                   track, mus["start"], mus["end"], start))


def add_audio_track(tl, want):
    """Аудіодоріжки до номера want. У різних версіях DaVinci AddTrack приймає різні аргументи — пробуємо всі."""
    tries = (("audio", "stereo"), ("audio", {"audioType": "stereo"}), ("audio",))
    for _ in range(8):
        try:
            if (tl.GetTrackCount("audio") or 0) >= want:
                return True
        except Exception:
            return False
        ok = False
        for args in tries:
            try:
                if tl.AddTrack(*args):
                    ok = True
                    break
            except Exception:
                continue
        if not ok:
            return False
    return (tl.GetTrackCount("audio") or 0) >= want


CUT_COLORS = {"pause": "Yellow", "filler": "Yellow", "phrase": "Red", "move": "Purple"}


def cut_marks(tl, vi, metas):
    """Як у Gling: на кожній склейці — позначка, що саме вирізано (пауза, «ееее», фраза-дубль). Кліп має «ручки»
    у джерелі, тож повернути вирізане — просто потягнути його край."""
    n, t0 = 0, tl.GetStartFrame()
    for ti, (src, sg) in zip(vi, metas):
        c = sg.get("cut")
        if not c:
            continue
        try:
            if tl.AddMarker(int(ti.GetStart()) - t0, CUT_COLORS.get(c.get("kind"), "Yellow"),
                            str(c.get("name", "✂"))[:60], str(c.get("note", "")), 1):
                n += 1
        except Exception:
            pass
    if n:
        L("  позначок вирізаного: %d" % n)


def place_voice(sess, mp, tl, vi, metas):
    """Звук розмовного відео: кожен шматок — свій WAV з плавними краями (без клацань на склейках), рівно під своєю
    картинкою й рівно її довжини."""
    jobs = [(ti, sg) for ti, (src, sg) in zip(vi, metas) if sg.get("voice_wav")]
    if not jobs:
        return
    paths = [sg["voice_wav"] for _, sg in jobs]
    root = mp.GetRootFolder()
    folder = None
    try:
        folder = mp.AddSubFolder(root, "Svit Voice %s" % time.strftime("%H%M%S"))
        if folder:
            mp.SetCurrentFolder(folder)
    except Exception:
        folder = None
    by_path = {}
    for pth in paths:
        try:
            for c in mp.ImportMedia([pth]) or []:
                by_path[same_path(c.GetClipProperty("File Path"))] = c
        except Exception as e:
            L("  імпорт %s: %s" % (os.path.basename(pth), e))
    if folder:
        try:
            mp.SetCurrentFolder(root)
        except Exception:
            pass
    ok = 0
    for ti, sg in jobs:
        mpi = by_path.get(same_path(sg["voice_wav"]))
        if not mpi:
            continue
        n = max(1, int(ti.GetEnd()) - int(ti.GetStart()))
        # як і в кліпів відео: endFrame — «після останнього» (так шматки встик, без проміжків)
        res = mp.AppendToTimeline([{"mediaPoolItem": mpi, "mediaType": 2, "trackIndex": 1, "startFrame": 0,
                                    "endFrame": n, "recordFrame": int(ti.GetStart())}]) or []
        ok += 1 if res else 0
    L("  м'які склейки звуку: %d з %d шматків" % (ok, len(jobs)))


def place_bleeps(sess, mp, tl, vi, metas):
    jobs = [(ti, sg) for ti, (src, sg) in zip(vi, metas) if sg.get("mute") and sg.get("bleep_wav")
            and not sg.get("voice_wav")]
    if not jobs:
        return
    bl = find_or_import(sess, jobs[0][1]["bleep_wav"])
    if bl is None:
        L("  «пі-ік»: файл звуку не імпортувався")
        return
    try:
        bfps = float(str(bl.GetClipProperty("FPS") or "").split()[0])
    except Exception:
        bfps = timeline_fps(tl)
    ok = 0
    for ti, sg in jobs:
        n = max(1, int(ti.GetEnd()) - int(ti.GetStart()))
        k = bfps / timeline_fps(tl)
        res = mp.AppendToTimeline([{"mediaPoolItem": bl, "mediaType": 2, "trackIndex": 1, "startFrame": 0,
                                    "endFrame": max(1, int(round(n * k))) - 1, "recordFrame": int(ti.GetStart())}]) or []
        ok += 1 if res else 0
    L("  запікано слів: %d з %d" % (ok, len(jobs)))


def append_exact(mp, tl, infos, metas, start, tfps):
    """Шматки під трек — точно по сітці музики. DaVinci, коли частота кадрів джерела й таймлайну різна
    (23.976 у 25), обрізає кожен шматок до цілого кадру вниз: на 17 склейках ролик виходив на 6–10 кадрів
    коротшим за музику — склейки тікали з біту, ліпсінк роз'їжджався до кінця ролика, а текст наступних
    роликів запізнювався. Тут кожен шматок кладемо окремо й міряємо, де він насправді закінчився: наступний
    добирає/віддає кадр, тож похибка ніколи не більша за один кадр і не накопичується."""
    items, pos, T, hist = [], int(start), 0.0, []
    models = [(m, k) for k in (0, 1, -1) for m in ("floor", "round")]

    def pred(model, n, ratio):
        x = (n + model[1]) * ratio
        return max(1, int(x + 1e-9) if model[0] == "floor" else int(round(x)))

    for k, (info, (src, sg)) in enumerate(zip(infos, metas)):
        T += max(1.0 / tfps, float(sg["end"]) - float(sg["start"]))
        want_end = int(start) + int(round(T * tfps))
        need = max(1, want_end - pos)
        sfps = float(src.get("fps") or tfps) or tfps
        ratio = tfps / sfps
        # як саме цей DaVinci рахує довжину кліпу — вчимося на вже покладених шматках
        model = max(models, key=lambda m: sum(1 for n_, r_, got_ in hist if pred(m, n_, r_) == got_))
        base = int(round(need / ratio))
        n = min(range(max(1, base - 2), base + 3), key=lambda c: (abs(pred(model, c, ratio) - need), abs(c - base)))
        try:                                   # не вилазимо за кінець використаної частини файлу
            # duration — довжина обрізаного шматка, а startFrame рахується від початку файлу (з offset):
            # без offset кожен шматок з довгого запису обрізався до 1 кадру (18.12 — камери зникли з монтажу)
            total = int((float(src.get("offset") or 0) + float(src.get("duration") or 0)) * sfps)
            if total > 2:
                n = max(1, min(n, total - 1 - int(info["startFrame"])))
        except Exception:
            pass
        inf = dict(info, endFrame=int(info["startFrame"]) + n)
        if k == 0:
            inf["recordFrame"] = int(start)
        got = list(mp.AppendToTimeline([inf]) or [])
        items += got
        v = [t for t in got if is_video(t)]
        try:
            new_pos = int(v[-1].GetEnd()) if v else want_end
        except Exception:
            new_pos = want_end
        if v:
            hist.append((n, ratio, new_pos - pos))
        pos = new_pos
    return items


def video_ranges(tl, n_videos, fps):
    """Де на спільному таймлайні насправді стоять ролики: групи кліпів на V1, розділені паузою."""
    try:
        its = sorted(tl.GetItemListInTrack("video", 1) or [], key=lambda t: int(t.GetStart()))
    except Exception:
        return None
    groups = []
    for t in its:
        a, b = int(t.GetStart()), int(t.GetEnd())
        if groups and a - groups[-1][1] < fps * 1.0:
            groups[-1][1] = max(groups[-1][1], b)
        else:
            groups.append([a, b])
    return [g[0] for g in groups] if len(groups) == n_videos else None


def retimer(videos, starts, t0, fps, gap_s=3.5):
    """Час титрів Svit рахує від запланованих довжин роликів, а на таймлайні ролик може бути на кілька кадрів
    коротшим/довшим і пауза між роликами округлюється до кадру — до 6-го ролика текст запізнювався на секунду
    з гаком. Перераховуємо час кожного титру від справжнього початку його ролика."""
    offs, off = [], 0.0
    for v in videos or []:
        offs.append(off)
        off += float(v.get("duration") or 0) + gap_s
    ok = bool(starts) and len(starts) == len(offs)
    if ok:
        delta = [(st - t0) / float(fps) - o for st, o in zip(starts, offs)]
        worst = max(abs(d) for d in delta)
        if worst > 0.03:
            L("Текст: прив'язую до справжніх початків роликів (найбільший зсув %.2f с)" % worst)

    def fix(items):
        if not ok or not items:
            return items
        out = []
        for it in items:
            i = 0
            for k, o in enumerate(offs):
                if it["start"] >= o - 0.05:
                    i = k
            out.append(dict(it, start=it["start"] + delta[i], end=it["end"] + delta[i]))
        return out
    return fix


def append_video(mp, tl, video, by_id, size, sess=None, at=None, fx_strength=0.5, stats=None, look_strength=0.6,
                 defer_song=None, overlay=None, tone=None, speed=0.6):
    """Кладе шматки ролика встик: перший — у задану позицію, решта — один за одним у кінець таймлайну.
    Так немає мікропроміжків від округлення, коли частота кадрів джерела і таймлайну різна."""
    tfps = timeline_fps(tl)
    start = int(at) if at is not None else int(tl.GetEndFrame())
    mus = video.get("music")
    infos, metas = [], []
    for sg in video["segments"]:
        src = by_id[sg["source"]]
        off = float(src.get("offset") or 0)      # обрізаний кліп: час шматка — від початку використаної частини
        sf = int(round((sg["start"] + off) * src["fps"]))
        ef = max(sf + 1, int(round((sg["end"] + off) * src["fps"])))
        info = {"mediaPoolItem": src["item"], "startFrame": sf, "endFrame": ef, "trackIndex": 1}
        if mus and not sg.get("voice"):
            info["mediaType"] = 1   # тільки картинка — звучить трек (а де говорять — лишаємо їхній звук)
        if sg.get("mute") or sg.get("voice_wav"):
            info["mediaType"] = 1   # картинка без звуку: звук — окремим WAV з м'якими краями (або «пі-ік»)
        infos.append(info)
        metas.append((src, sg))
    if not infos:
        return start, start
    exact = bool(mus) and not any(sg.get("voice") or sg.get("voice_wav") or sg.get("mute") for _, sg in metas)
    if exact:
        items = append_exact(mp, tl, infos, metas, start, tfps)
    else:
        first = dict(infos[0], recordFrame=start)
        items = list(mp.AppendToTimeline([first]) or [])
        if len(infos) > 1:
            items += list(mp.AppendToTimeline(infos[1:]) or [])
    vi = [ti for ti in items if is_video(ti)]
    try:
        end_frame = int(max(ti.GetEnd() for ti in vi)) if vi else start
        gaps = sum(1 for x, y in zip(vi, vi[1:]) if int(y.GetStart()) != int(x.GetEnd()))
    except Exception:
        end_frame, gaps = start + int(round(sum(sg["end"] - sg["start"] for _, sg in metas) * tfps)), -1
    L("Ролик «%s»: шматків %d, на таймлайн лягло %d (відео %d), кадри %d–%d, проміжків між шматками: %s" %
      (video.get("title", ""), len(infos), len(items), len(vi), start, end_frame, gaps))
    if len(vi) < len(infos):
        L("  УВАГА: DaVinci додав менше шматків, ніж у плані")
    try:
        cut_marks(tl, vi, metas)
    except Exception as e:
        L("  позначки вирізаного: %s" % e)
    try:
        place_voice(sess, mp, tl, vi, metas)
    except Exception as e:
        L("  м'які склейки звуку: %s" % e)
    try:
        place_bleeps(sess, mp, tl, vi, metas)
    except Exception as e:
        L("  «пі-ік»: %s" % e)
    rotated = []
    for ti, (src, sg) in zip(vi, metas):
        r0 = sg.get("rot")
        rot = 180 if r0 in (180, -180) else (r0 if r0 in (90, -90) else None)   # кут за годинниковою
        if rot:
            # відео знято догори дриґом / камеру тримали боком — повертаємо кліп (кут у DaVinci — проти годинникової)
            ok_r = ti.SetProperty("RotationAngle", float(-rot if rot in (90, -90) else rot))
            rotated.append("%s %s°%s" % (src.get("name", "?"), rot, "" if ok_r else " (не вдалось)"))
        if rot in (90, -90) and size:
            # на боці: зум рахуємо за поверненими розмірами; зсув кадру (pan) вимикаємо — він задуманий
            # у неповернутих координатах і поїхав би не в той бік
            z = frame_math_rot(src["resolution"], size[0], size[1], sg["zoom"])
            ti.SetProperty("ZoomX", z)
            ti.SetProperty("ZoomY", z)
            continue
        if not size:
            if sg["zoom"] != 1.0:
                ti.SetProperty("ZoomX", sg["zoom"])
                ti.SetProperty("ZoomY", sg["zoom"])
            continue
        res = src["resolution"]
        if rot in (90, -90):               # на боці: ширина і висота міняються місцями
            try:
                w_, h_ = [int(x) for x in str(res).lower().split("x")[:2]]
                res = "%dx%d" % (h_, w_)
            except Exception:
                pass
        z, px, py = frame_math(res, size[0], size[1], sg["zoom"], sg["pan_x"], sg["pan_y"])
        ti.SetProperty("ZoomX", z)
        ti.SetProperty("ZoomY", z)
        if px:
            ti.SetProperty("Pan", px)
        if py:
            ti.SetProperty("Tilt", py)
    if rotated:
        L("  Повернуто: %s" % ", ".join(rotated))
    look = video.get("look")
    adj_on = ADJ["tpl"] is not None
    ov_all = overlay
    if adj_on:                        # творчі ефекти підуть на Adjustment Clip — на кліпах лише зуми, переходи, тон
        look, overlay = None, None
        grain_saved = STYLE["grain"]
        STYLE["grain"] = 0.0
    lut_ok = False
    if look:
        lut_ok = apply_look_lut(sess, vi, look, look_strength, stats)
    segs_all = [m[1] for m in metas]
    for n, (ti, (src, sg)) in enumerate(zip(vi, metas), 1):
        ze = sg.get("zoom_end")
        ratio = ze / max(sg["zoom"], 0.01) if ze and abs(ze - sg["zoom"]) > 0.005 else None
        tin = sg.get("tr") if n > 1 else None
        tout = segs_all[n].get("tr") if n < len(segs_all) else None
        if stats is not None:
            stats["total"] = stats.get("total", 0) + 1
        tn = (tone or {}).get(str(sg["source"]))
        dn = QUALITY["denoise"]
        if ratio or sg.get("fx") or look or tin or tout or overlay or tn or dn:
            done, errs = apply_fusion(ti, ratio, sg.get("fx") or (), fx_strength,
                                      "#%d %s %.1f–%.1f" % (n, src.get("name", ""), sg["start"], sg["end"]),
                                      look, look_strength, tin, tout, lut_ok=lut_ok, overlay=overlay, tone=tn, speed=speed,
                                      meta={"src": str(sg["source"]), "fx": list(sg.get("fx") or ()), "ratio": ratio,
                                            "tin": tin, "tout": tout, "look": video.get("look"), "tone": tn, "dn": dn},
                                      denoise=dn,
                                      verbose=(stats is not None and stats.get("total", 0) <= 2))
            if stats is not None:
                try:
                    stats["comps"] = stats.get("comps", 0) + (1 if (ti.GetFusionCompCount() or 0) > 0 else 0)
                except Exception:
                    pass
                stats["ok"] += 1 if (done and not errs) else 0
                stats["fail"] += 1 if errs else 0
                for e in errs:
                    if len(stats["errors"]) < 5:
                        stats["errors"].append(e)
    if mus and sess is not None:
        if defer_song is not None:
            defer_song.append((mus, start))
        else:
            place_song(sess, mp, tl, mus, start)
    if adj_on:
        STYLE["grain"] = grain_saved
        place_adjust(sess, mp, tl, start, end_frame, video.get("look"), look_strength, ov_all, fx_strength, speed, stats)
    if video.get("broll") and sess is not None:
        place_broll(sess, mp, tl, video["broll"], start, size)
    if COLOR.get("cuts"):
        place_adjust_cuts(mp, tl, vi)
    if COLOR.get("group"):
        color_group(sess, vi, COLOR["group"])
    return start, end_frame


COLOR = {"cuts": False, "group": "", "tpl": None, "track": {}, "groups": {}}


def color_group(sess, items, name):
    """Усі кліпи монтажу — в одну кольорову групу: на сторінці Color «Group Post-Clip» фарбує весь ролик разом,
    а кожен план — як завжди окремо (замість ручного Adjustment Clip на кожній склейці)."""
    try:
        project = sess.project
        g = COLOR["groups"].get(name)
        if g is None:
            for x in project.GetColorGroupsList() or []:
                if x.GetName() == name:
                    g = x
            g = g or project.AddColorGroup(name)
            COLOR["groups"][name] = g
        if not g:
            return False
        n = sum(1 for ti in items if ti.AssignToColorGroup(g))
        L("  Кольорова група «%s»: +%d кліпів" % (name, n))
        return True
    except Exception as e:
        L("  Кольорова група: %s" % e)
        return False


def place_adjust_cuts(mp, tl, items):
    """Adjustment Clip над кожним планом окремо (як автор різав вручну 12.12) — фарбувати план за планом."""
    tpl = COLOR.get("tpl")
    if tpl is None:
        return 0
    key = tl.GetName()
    track = COLOR["track"].get(key)
    if not track:
        tl.AddTrack("video")
        track = tl.GetTrackCount("video")
        try:
            tl.SetTrackName("video", track, "Svit Color")
        except Exception:
            pass
        COLOR["track"][key] = track
    n = 0
    for ti in items:
        try:
            a, b = int(ti.GetStart()), int(ti.GetEnd())
        except Exception:
            continue
        pos, guard = a, 0
        while pos < b and guard < 20:          # Adjustment Clip у Media Pool коротший за план — встик
            guard += 1
            res = mp.AppendToTimeline([{"mediaPoolItem": tpl, "startFrame": 0, "endFrame": b - pos - 1,
                                        "trackIndex": track, "recordFrame": pos}]) or []
            if not res:
                break
            d = int(res[0].GetDuration() or 0)
            if d <= 0:
                break
            pos += d
            n += 1
    return n


def place_broll(sess, mp, tl, items, start, size):
    """Перебивки поверх розмови (відео без звуку / фото) на доріжці «Svit B-roll», на весь кадр."""
    fps = timeline_fps(tl)
    track = None
    for idx in range(2, (tl.GetTrackCount("video") or 1) + 1):
        try:
            if tl.GetTrackName("video", idx) == "Svit B-roll":
                track = idx
        except Exception:
            pass
    if not track:
        tl.AddTrack("video")
        track = tl.GetTrackCount("video")
        try:
            tl.SetTrackName("video", track, "Svit B-roll")
        except Exception:
            pass
    placed = 0
    for it in items:
        try:
            p = it["path"]
            mpi = find_or_import(sess, p)
            if mpi is None:
                L("  Перебивка «%s»: не імпортувалась" % os.path.basename(p))
                continue
            n = max(1, int(round(float(it["dur"]) * fps)))
            info = {"mediaPoolItem": mpi, "trackIndex": track, "recordFrame": int(start + round(float(it["at"]) * fps)),
                    "mediaType": 1}
            if it.get("kind") == "video":
                sfps = float(str(mpi.GetClipProperty("FPS") or fps).split()[0] or fps)
                sf = int(round(float(it.get("from") or 0) * sfps))
                info.update(startFrame=sf, endFrame=sf + int(round(n * sfps / fps)) - 1)
            else:
                info.update(startFrame=0, endFrame=n - 1)
            res = mp.AppendToTimeline([info]) or []
            vi = [t for t in res if is_video(t)] or res
            for t in res:
                if not is_video(t):
                    try:
                        tl.DeleteClips([t], False)
                    except Exception:
                        pass
            if vi and size:
                try:                      # на весь кадр: DaVinci вписує, а нам треба заповнити
                    w, h = [int(x) for x in str(mpi.GetClipProperty("Resolution") or "0x0").split("x")[:2]]
                    if w and h:
                        W, H = size
                        z = max(W / float(w), H / float(h)) / min(W / float(w), H / float(h))
                        vi[0].SetProperty("ZoomX", round(z, 4))
                        vi[0].SetProperty("ZoomY", round(z, 4))
                except Exception:
                    pass
            placed += 1 if vi else 0
        except Exception as e:
            L("  Перебивка: %s" % e)
    L("  Перебивки: поставлено %d з %d" % (placed, len(items)))
    return placed


def timeline_now(sess, data):
    """Відкритий таймлайн як є: кліпи на аудіо- й відеодоріжках з позицією в джерелі (для субтитрів під склейки автора)."""
    tl = sess.project.GetCurrentTimeline()
    if not tl:
        return {"ok": False, "error": "У DaVinci не відкрито жодного таймлайну."}
    fps = timeline_fps(tl)
    out = {"ok": True, "name": tl.GetName(), "fps": fps, "start": int(tl.GetStartFrame()), "audio": [], "video": []}
    for kind in ("audio", "video"):
        for idx in range(1, (tl.GetTrackCount(kind) or 0) + 1):
            try:
                tname = tl.GetTrackName(kind, idx) or ""
                if kind == "video" and tname in ("Svit Text", "Svit B-roll", "Svit Color", "Svit Look"):
                    continue
                for ti in tl.GetItemListInTrack(kind, idx) or []:
                    mpi = ti.GetMediaPoolItem()
                    if not mpi:
                        continue
                    lo = ti.GetLeftOffset()
                    path = ""
                    try:
                        path = mpi.GetClipProperty("File Path") or ""
                    except Exception:
                        pass
                    out[kind].append([idx, ti.GetName() or "", path, int(ti.GetStart()), int(ti.GetEnd()),
                                      int(lo) if lo is not None else None])
            except Exception as e:
                L("timeline_now: %s" % e)
    return out


def text_here(sess, data):
    """Субтитри на відкритий таймлайн: прибрати старі «Svit Text» і доріжку субтитрів, поставити нові."""
    project = sess.project
    mp = project.GetMediaPool()
    tl = project.GetCurrentTimeline()
    if not tl:
        return {"ok": False, "error": "У DaVinci не відкрито жодного таймлайну."}
    TEXT_STATE["note"] = ""
    removed, keep = 0, []
    for idx in range((tl.GetTrackCount("video") or 1), 1, -1):
        try:
            if tl.GetTrackName("video", idx) != "Svit Text":
                continue
            its = tl.GetItemListInTrack("video", idx) or []
            if its:
                tl.DeleteClips(its, False)
                removed += len(its)
            keep.append(idx)
        except Exception:
            pass
    if data.get("clear_subs", True):
        try:
            for idx in range(1, (tl.GetTrackCount("subtitle") or 0) + 1):
                its = tl.GetItemListInTrack("subtitle", idx) or []
                if its:
                    tl.DeleteClips(its, False)
                    removed += len(its)
        except Exception:
            pass
    items = data.get("items") or []
    tpl = find_title_template(mp, verbose=False) if items and "tp" in items[0] else None
    place_text(sess, mp, tl, items, data.get("anim"), tpl, sorted(keep) or None)
    L("Субтитри під склейки: прибрано %d, поставлено %d на «%s»" % (removed, len(items), tl.GetName()))
    return {"ok": True, "removed": removed, "placed": len(items), "timeline": tl.GetName(), "text_note": TEXT_STATE["note"]}


def add_subs(mp, srt, tl=None):
    """Субтитри з файлу — від початку таймлайну. Пробуємо кілька способів і перевіряємо, де вони лягли."""
    if not srt:
        return
    try:
        subs = mp.ImportMedia([srt]) or []
    except Exception as e:
        L("Субтитри не імпортувались: %s" % e)
        return
    if not subs:
        L("Субтитри не імпортувались: %s" % os.path.basename(srt))
        return
    sub = subs[0]
    if tl is None:
        mp.AppendToTimeline([{"mediaPoolItem": sub}])
        return
    t0 = tl.GetStartFrame()

    def first_start():
        try:
            its = tl.GetItemListInTrack("subtitle", 1) or []
            return min(i.GetStart() for i in its) if its else None
        except Exception:
            return None
    variants = [{"mediaPoolItem": sub, "recordFrame": t0, "trackIndex": 1},
                {"mediaPoolItem": sub, "startFrame": 0, "recordFrame": t0, "trackIndex": 1, "mediaType": 1},
                {"mediaPoolItem": sub, "recordFrame": t0}]
    for k, v in enumerate(variants, 1):
        try:
            got = mp.AppendToTimeline([v]) or []
        except Exception as e:
            got = []
            L("  субтитри спосіб %d: %s" % (k, e))
        st = first_start()
        if got and st is not None and abs(st - t0) <= 1:
            L("Субтитри %s: з початку таймлайну (спосіб %d)" % (os.path.basename(srt), k))
            return
        if got:
            try:
                tl.DeleteClips(got)
            except Exception:
                L("Субтитри: лягли не на початок (%s), а прибрати не вдалось" % st)
                return
    L("Субтитри %s: не вдалося поставити з початку таймлайну" % os.path.basename(srt))


TEXT_COMP = "Svit Text"


ANIM_KINDS = ("none", "dim", "cut", "fade", "rise", "drop", "slide_l", "slide_r", "pop", "zoom_in", "blur", "spin", "bounce",
              "flicker", "stretch", "float", "sway", "drift", "pulse", "breathe", "push", "shake", "wave", "glitch",
              "heartbeat", "neon", "tilt", "rise_float", "fall_out")
_SIN = [None]          # множник для sin()/cos() у виразах Fusion: 1 — радіани, 57.3 — градуси


def _sin_unit(tool):
    """У виразах Fusion sin() може бути в градусах або радіанах — перевіряємо один раз на живому вузлі."""
    if tool is None:
        return _SIN[0] or 1.0
    if _SIN[0] is None:
        _SIN[0] = 1.0
        try:
            tool.Angle.SetExpression("sin(90)")
            v = float(tool.GetInput("Angle", 0) or 0)
            if abs(v - 1.0) < 0.02:
                _SIN[0] = 180.0 / math.pi
            tool.Angle.SetExpression(None)
        except Exception:
            pass
        try:
            tool.SetInput("Angle", 0.0)
        except Exception:
            pass
    return _SIN[0]


def anim_chain(comp, cur, anim, a, b):
    """Вузли анімації рядка (усі з іменами Sv…, щоб «Анімація тексту» після монтажу могла їх замінити):
    поява/зникнення прозорістю + рух, масштаб, поворот, розмиття, мерехтіння або «живі» петлі (плавання,
    гойдання, пульс…). Сила k — амплітуда. Повертає (вузол, опис)."""
    kind = (anim or {}).get("anim", "fade")
    if kind not in ANIM_KINDS:
        kind = "fade"
    if kind == "none":
        return cur, "без анімації"
    k = max(0.0, min(1.0, float((anim or {}).get("anim_strength", 50)) / 100.0))
    k = 0.12 + 0.88 * k ** 1.4          # плавна крива: «ледь» — легенько, але не нерухомо
    sm = max(0.0, min(1.0, float((anim or {}).get("anim_smooth", 50)) / 100.0))
    din = max(2.0, min(round(3 + 20 * sm), (b - a) / 2.5))        # тривалість появи (кадри)
    dout = max(2.0, min(round(din * 0.6), (b - a) / 3.0))
    L_ = max(1.0, b - a)
    how = [kind]
    P = "max(0, min(1, (time - %.2f)/%.2f))" % (a, din)                 # 0→1 під час появи
    INV = "((1-%s)*(1-%s)*(1-%s))" % (P, P, P)                          # 1→0 з плавним гальмуванням
    Q = "max(0, min(1, (time - %.2f)/%.2f))" % (b - dout, dout)         # 0→1 під час зникнення
    T = "((time - %.2f)/%.2f)" % (a, L_)                                # 0→1 за весь рядок
    env = "%s*max(0, min(1, (%.2f - time)/%.2f))" % (P, b, dout)        # прозорість: поява й зникнення
    g0 = float((anim or {}).get("gain_from") or 0)
    if g0 > 0:                   # караоке: слово вже видно приглушеним — «загоряється», а не з'являється з нуля
        env = "(%.3f + %.3f*%s)*max(0, min(1, (%.2f - time)/%.2f))" % (g0, 1 - g0, P, b, dout)
    if kind == "dim":            # караоке: ще не заспіване слово — приглушене, з'являється разом з рядком
        env = "0.35*%s" % P
    elif kind == "cut":          # друкарка: слово з'являється одразу, зникає разом з рядком
        env = "max(0, min(1, (%.2f - time)/%.2f))" % (b, dout)
    x = y = size = ang = blur = None
    gain = env
    aspect = None
    tr = None

    def S(f, ph=0.0):           # sin(частота·кадр + фаза), частота — у радіанах на кадр
        u = _sin_unit(tr)
        return "sin(%.5f*time + %.3f)" % (f * u, ph * u)
    need_tr = kind not in ("fade", "blur", "flicker", "neon", "dim", "cut")
    if need_tr:
        tr = _nm(_tool(comp, "Transform"), "SvTextMove")
        tr.ConnectInput("Input", cur)
        cur = tr
    w_slow, w_mid, w_fast = 2 * math.pi / 75.0, 2 * math.pi / 40.0, 2 * math.pi / 20.0
    if kind == "rise":
        y = "0.5 - %.4f*%s" % (0.01 + 0.07 * k, INV)
    elif kind == "drop":
        y = "0.5 + %.4f*%s" % (0.01 + 0.07 * k, INV)
    elif kind == "slide_l":
        x = "0.5 - %.4f*%s" % (0.05 + 0.25 * k, INV)
    elif kind == "slide_r":
        x = "0.5 + %.4f*%s" % (0.05 + 0.25 * k, INV)
    elif kind == "pop":
        size = "1 - %.4f*%s" % (0.08 + 0.32 * k, INV)
    elif kind == "zoom_in":
        size = "1 + %.4f*%s" % (0.2 + 0.8 * k, INV)
    elif kind == "spin":
        ang = "-%.3f*%s" % (10 + 50 * k, INV)
    elif kind == "bounce":
        size = "1 - %.4f*(1-%s)*(1-%s)*cos(%.5f*%s*%.3f)" % (0.15 + 0.35 * k, P, P, _sin_unit(tr), P, 3 * math.pi)
    elif kind == "stretch":
        aspect = "1 + %.4f*%s" % (0.5 + 1.5 * k, INV)
    elif kind == "float":
        y = "0.5 + %.4f*%s" % (0.004 + 0.02 * k, S(w_slow))
    elif kind == "sway":
        ang = "%.3f*%s" % (2 + 8 * k, S(w_slow))
    elif kind == "drift":
        x = "0.5 + %.4f*(%s - 0.5)" % (0.02 + 0.08 * k, T)
    elif kind == "pulse":
        size = "1 + %.4f*%s" % (0.02 + 0.08 * k, S(w_fast))
    elif kind == "breathe":
        size = "1 + %.4f*%s" % (0.03 + 0.12 * k, T)
    elif kind == "push":
        size = "1 + %.4f*(1 - %s)" % (0.03 + 0.12 * k, T)
    elif kind == "shake":
        A = 0.002 + 0.01 * k
        x = "0.5 + %.4f*(%s + %s)/2" % (A, S(1.9), S(3.7, 1.0))
        y = "0.5 + %.4f*(%s + %s)/2" % (A, S(2.3, 2.0), S(4.1, 0.5))
    elif kind == "wave":
        A = 0.004 + 0.02 * k
        x = "0.5 + %.4f*%s" % (A, S(w_slow))
        y = "0.5 + %.4f*%s" % (A / 2, S(2 * w_slow))
    elif kind == "glitch":
        A = 0.01 + 0.04 * k
        jump = "iif(%s*%s > 0.6, 1, 0)" % (S(0.9), S(2.3, 1.1))
        x = "0.5 + %.4f*%s*%s" % (A, jump, S(5.7))
        gain = "%s*(1 - 0.5*%s)" % (env, jump)
    elif kind == "heartbeat":
        beat = "max(0, %s)" % S(w_mid)
        size = "1 + %.4f*%s*%s*%s*%s" % (0.04 + 0.1 * k, beat, beat, beat, beat)
    elif kind == "tilt":
        ang = "%.3f*(%s - 0.5)" % (4 + 12 * k, T)
    elif kind == "rise_float":
        y = "0.5 - %.4f*%s + %.4f*%s" % (0.01 + 0.06 * k, INV, 0.003 + 0.015 * k, S(w_slow))
    elif kind == "fall_out":
        y = "0.5 - %.4f*%s*%s" % (0.03 + 0.12 * k, Q, Q)
    if kind == "flicker":
        gain = "%s*iif(time < %.2f, iif(%s > 0, 1, 0.15), 1)" % (env, a + din * 1.5, S(1.7))
    if kind == "neon":
        gain = "%s*(1 - %.3f*iif(%s*%s > 0.55, 1, 0))" % (env, 0.3 + 0.5 * k, S(1.3), S(2.9, 0.7))
    if kind == "blur":
        blur = "%.3f*%s" % (4 + 26 * k, INV)
    try:
        if tr is not None:
            if x is not None or y is not None:
                tr.Center.SetExpression("Point(%s, %s)" % (x or "0.5", y or "0.5"))
            if size is not None:
                tr.Size.SetExpression(size)
            if ang is not None:
                tr.Angle.SetExpression(ang)
            if aspect is not None:
                tr.Aspect.SetExpression(aspect)
        if blur is not None:
            bl = _nm(_tool(comp, "Blur"), "SvTextBlur")
            bl.ConnectInput("Input", cur)
            cur = bl
            bl.XBlurSize.SetExpression(blur)
        how.append("вирази")
    except Exception as e:
        how.append("рух не вдався (%s)" % e)
    fd = _nm(_tool(comp, "BrightnessContrast"), "SvTextFade")
    fd.ConnectInput("Input", cur)
    try:
        fd.SetInput("Alpha", 1)                 # прозорість теж, а не лише колір
    except Exception:
        pass
    try:
        fd.Gain.SetExpression(gain)
        how.append("fade:вираз")
    except Exception:
        how.append("fade:" + keyframe(comp, fd, "Gain", [(a, 0.0), (a + din, 1.0), (b - dout, 1.0), (b, 0.0)], a, b))
    return fd, ", ".join(how)


ANIM_NODES = ("SvTextMove", "SvTextBlur", "SvTextFade")
TEXT_FX = ("none", "neon", "glow", "rays", "rgb", "prism", "halation", "shake", "echo", "speed", "tv", "double", "dream")


def _fx_ofx(comp, cur, key, blend, name, fix_alpha=False):
    """Стоковий Resolve FX на титрі. У Fusion він віддає непрозорий кадр (чорний фон закривав відео — «темний
    екран»), тож прозорість збираємо заново: текст лишається непрозорим, світло навколо — прозорість за яскравістю."""
    src = cur
    c = [cur]
    if not ofx_node(comp, None, c, key, blend):
        return cur, False
    _nm(c[0], name)
    if not fix_alpha:             # ефекти, що зсувають картинку (RGB, призма, тремтіння), прозорість дають самі
        return c[0], True
    try:
        ct = _nm(_tool(comp, "CustomTool"), name + "Alpha")
        ct.ConnectInput("Image1", c[0])
        ct.ConnectInput("Image2", src)
        for ch, e in (("RedExpression", "r1"), ("GreenExpression", "g1"), ("BlueExpression", "b1"),
                      ("AlphaExpression", "max(a2, min(1, max(r1, max(g1, b1))))")):
            _set(ct, ch, e)
        return ct, True
    except Exception as e:
        L("  прозорість після %s: %s" % (key, e))
        return c[0], True


def fx_chain(comp, cur, anim, a, b):
    """«Ефект тексту» поверх анімації: стокові Resolve FX (DaVinci Studio) і вузли Fusion. Усі вузли — SvFx…,
    щоб «Анімація тексту» після монтажу могла їх замінити. Повертає (вузол, опис)."""
    kind = str((anim or {}).get("text_fx") or "none")
    if kind not in TEXT_FX or kind == "none":
        return cur, ""
    k = max(0.0, min(1.0, float((anim or {}).get("text_fx_k", 60)) / 100.0))
    c = 0.02 + 0.98 * k ** 1.6    # крива сили: внизу повзунка — легесенько й плавно, угорі — на повну

    def lp(lo, hi):               # однакова логіка для всіх ефектів: 0% → lo (ледь), 100% → hi
        return lo + (hi - lo) * c
    how = []
    u = _sin_unit(None)
    cx, cy = 0.5, 0.5             # центр тексту — для променів
    try:
        tx = list((comp.GetToolList(False, "TextPlus") or {}).values())
        cc = tx[0].GetInput("Center") if tx else None
        if isinstance(cc, dict):
            cx, cy = float(cc.get(1, 0.5)), float(cc.get(2, 0.5))
        elif isinstance(cc, (list, tuple)) and len(cc) >= 2:
            cx, cy = float(cc[0]), float(cc[1])
    except Exception:
        pass          # sin() у виразах Fusion: градуси чи радіани (перевірено в anim_chain)

    def X(e):                    # частоти у виразах — у радіанах на кадр; переводимо в одиниці Fusion
        import re as _re
        return _re.sub(r"(sin|cos)\(time\*([0-9.]+)(\+([0-9.]+))?\)",
                       lambda m: "%s(time*%.5f%s)" % (m.group(1), float(m.group(2)) * u,
                                                       ("+%.4f" % (float(m.group(4)) * u)) if m.group(4) else ""), e)

    def glow(c, nm, size, gain, rgb=(1.0, 1.0, 1.0)):
        g = _nm(_tool(comp, "SoftGlow"), nm)
        g.ConnectInput("Input", c)
        for inp, v in (("Threshold", 0.0), ("Gain", gain), ("XGlowSize", size),
                       ("RedScale", rgb[0]), ("GreenScale", rgb[1]), ("BlueScale", rgb[2])):
            _set(g, inp, v)
        return g
    try:
        if kind == "neon":                       # трубка неону: тугий ореол + широке сяйво, легке мерехтіння
            cur = glow(cur, "SvFxNeon1", lp(1.0, 4.0), lp(0.1, 0.9))
            g2 = glow(cur, "SvFxNeon2", lp(3.0, 16.0), lp(0.08, 1.0))
            try:
                g2.Gain.SetExpression(X("%.3f*(1 + 0.12*sin(time*1.70000)*sin(time*0.43000) - 0.35*iif(sin(time*0.90000)>0.985, 1, 0))"
                                      % lp(0.08, 1.0)))
            except Exception:
                pass
            cur = g2
            how.append("неон (Fusion)")
        elif kind == "glow":
            cur, ok = _fx_ofx(comp, cur, "glow", lp(0.08, 0.9), "SvFxGlow", True)
            if not ok:
                cur = glow(cur, "SvFxGlow", lp(2.0, 14.0), lp(0.1, 1.2))
            how.append("світіння (%s)" % ("Resolve FX" if ok else "Fusion"))
        elif kind == "rays":                     # промені світла: текст «розмазаний» від свого центру + світло поверх
            r = _nm(_tool(comp, "DirectionalBlur"), "SvFxRays")
            r.ConnectInput("Input", cur)
            _set(r, "Type", 3)                   # Zoom — промені розходяться від центру
            _set(r, "Center", {1: cx, 2: cy}, [cx, cy])
            _set(r, "Length", lp(0.03, 0.35))
            try:
                r.Length.SetExpression(X("%.4f*(0.85 + 0.15*sin(time*0.08000))" % lp(0.03, 0.35)))
            except Exception:
                pass
            gn = _nm(_tool(comp, "BrightnessContrast"), "SvFxRaysGain")
            gn.ConnectInput("Input", r)
            _set(gn, "Gain", lp(0.6, 2.4))
            m = _nm(_tool(comp, "Merge"), "SvFxRaysMerge")
            m.ConnectInput("Background", cur)
            m.ConnectInput("Foreground", gn)
            _set(m, "ApplyMode", "Screen")
            _set(m, "Blend", lp(0.15, 0.9))
            cur = m
            how.append("промені (Fusion)")
        elif kind in ("rgb", "prism", "halation", "shake"):
            if kind == "shake":          # тремтіння — вузлом Fusion: сила = амплітуда (Blend у Resolve FX давав двоїння)
                ok = False
                t = _nm(_tool(comp, "Transform"), "SvFxShake")
                t.ConnectInput("Input", cur)
                amp = lp(0.0008, 0.012)
                try:
                    t.Center.SetExpression(X("Point(0.5 + %.4f*sin(time*2.30000)*sin(time*0.71000), 0.5 + %.4f*sin(time*1.90000+1.0000))"
                                             % (amp, amp)))
                except Exception:
                    pass
                cur = t
                how.append("тремтіння (Fusion)")
                return cur, ", ".join(how)
            key = {"rgb": "aberration", "prism": "prism", "halation": "halation", "shake": "shake"}[kind]
            cur, ok = _fx_ofx(comp, cur, key, lp(0.08, 0.9), "SvFx" + kind.title(), kind == "halation")
            if not ok and kind == "halation":
                cur = glow(cur, "SvFxHalation", lp(3.0, 18.0), lp(0.1, 1.4), (1.0, 0.36, 0.16))
                ok = True
            if not ok and kind == "shake":
                t = _nm(_tool(comp, "Transform"), "SvFxShake")
                t.ConnectInput("Input", cur)
                amp = lp(0.001, 0.012)
                try:
                    t.Center.SetExpression(X("Point(0.5 + %.4f*sin(time*2.30000)*sin(time*0.71000), 0.5 + %.4f*sin(time*1.90000+1.0000))"
                                           % (amp, amp)))
                except Exception:
                    pass
                cur, ok = t, True
            how.append("%s (%s)" % (kind, "Resolve FX" if ok else "немає в цьому DaVinci"))
        elif kind == "echo":                     # шлейф: попередні кадри тягнуться за рухом тексту
            t = _nm(_tool(comp, "Trails"), "SvFxEcho")
            t.ConnectInput("Input", cur)
            _set(t, "Gain", lp(0.2, 0.85))
            _set(t, "BlurSize", lp(0.2, 2.5))
            cur = t
            how.append("шлейф (Fusion)")
        elif kind == "speed":                    # розмиття руху
            t = _nm(_tool(comp, "DirectionalBlur"), "SvFxSpeed")
            t.ConnectInput("Input", cur)
            _set(t, "Type", 0)
            _set(t, "Length", lp(0.0015, 0.018))
            try:
                t.Length.SetExpression(X("%.4f*(0.4 + 0.6*abs(sin(time*0.35000)))" % lp(0.0015, 0.018)))
            except Exception:
                pass
            cur = t
            how.append("швидкість (Fusion)")
        elif kind == "tv":                       # телевізор: рядки розгортки й легке «пливання»
            t = _nm(_tool(comp, "TV"), "SvFxTV")
            t.ConnectInput("Input", cur)
            _set(t, "Blend", lp(0.12, 0.9))
            cur = t
            cur = glow(cur, "SvFxTVGlow", lp(2.0, 8.0), lp(0.1, 0.9))
            how.append("телевізор (Fusion)")
        elif kind == "double":                   # двоїння: прозора копія зсунута й дихає
            t = _nm(_tool(comp, "Transform"), "SvFxDoubleMove")
            t.ConnectInput("Input", cur)
            sh = lp(0.002, 0.02)
            try:
                t.Center.SetExpression(X("Point(0.5 + %.4f*sin(time*0.21000), 0.5 - %.4f*0.5*cos(time*0.17000))" % (sh, sh)))
                t.Size.SetExpression(X("1 + %.4f*sin(time*0.13000)" % lp(0.005, 0.05)))
            except Exception:
                pass
            m = _nm(_tool(comp, "Merge"), "SvFxDouble")
            m.ConnectInput("Background", t)
            m.ConnectInput("Foreground", cur)
            _set(m, "Blend", 1.0)
            fd = _nm(_tool(comp, "BrightnessContrast"), "SvFxDoubleFade")
            fd.ConnectInput("Input", t)
            _set(fd, "Gain", lp(0.12, 0.6))
            m.ConnectInput("Background", fd)
            cur = m
            how.append("двоїння (Fusion)")
        elif kind == "dream":                    # сон: м'яке розмите сяйво + легкий шлейф
            cur = glow(cur, "SvFxDream", lp(5.0, 40.0), lp(0.1, 1.4), (1.0, 0.92, 1.05))
            t = _nm(_tool(comp, "Trails"), "SvFxDreamTrail")
            t.ConnectInput("Input", cur)
            _set(t, "Gain", lp(0.15, 0.65))
            cur = t
            how.append("сон (Fusion)")
    except Exception as e:
        how.append("ефект %s: %s" % (kind, e))
    return cur, ", ".join(how)


def drop_svfx(comp):
    """Прибирає старі вузли ефекту тексту (SvFx…), зокрема бічні гілки (промені, двоїння)."""
    try:
        for t in list((comp.GetToolList(False) or {}).values()):
            if str(t.GetAttrs().get("TOOLS_Name", "")).startswith("SvFx"):
                t.Delete()
    except Exception:
        pass


def retime_anim(ti, anim):
    """Замінює анімацію на вже поставленому титрі Text+ (шрифт, колір, ефекти не чіпає)."""
    comp = None
    try:
        comp = ti.GetFusionCompByIndex(1)
    except Exception:
        comp = None
    if not comp:
        return False, "немає Fusion"
    try:
        comp.Lock()
        mo = list((comp.GetToolList(False, "MediaOut") or {}).values())
        if not mo:
            return False, "немає MediaOut"
        mo = mo[0]
        # від MediaOut угору: пропускаємо старі вузли анімації, доходимо до основи (текст / світіння / тінь)
        base, olds, node = None, [], mo
        for _ in range(24):
            inp = node.FindMainInput(1)
            out = inp.GetConnectedOutput() if inp else None
            up = out.GetTool() if out else None
            if up is None:
                break
            nm = str(up.GetAttrs().get("TOOLS_Name", ""))
            if any(nm.startswith(x) for x in ANIM_NODES) or nm.startswith("SvFx"):
                olds.append(up)
                node = up
                continue
            base = up
            break
        if base is None:
            return False, "не знайшов текст у композиції"
        for t in olds:
            try:
                t.Delete()
            except Exception:
                pass
        attrs = comp.GetAttrs() or {}
        a = float(attrs.get("COMPN_RenderStart") or 0)
        b = float(attrs.get("COMPN_RenderEnd") or 1)
        if b <= a:
            a, b = 0.0, float(max(1, int(ti.GetDuration() or 2) - 1))
        drop_svfx(comp)
        cur, how = anim_chain(comp, base, anim, a, b)
        cur, h2 = fx_chain(comp, cur, anim, a, b)
        mo.ConnectInput("Input", cur)
        return True, how + ((", " + h2) if h2 else "")
    except Exception as e:
        return False, str(e)
    finally:
        try:
            comp.Unlock()
        except Exception:
            pass


def _newer_cmd(sess, cmd):
    """Чи чекає в черзі новіша така сама команда (людина вже клацнула інший варіант)."""
    try:
        for f in (sess.dir / "cmd").glob("*.json"):
            if ('"cmd": "%s"' % cmd) in f.read_text(encoding="utf-8")[:400]:
                return True
    except Exception:
        pass
    return False


def text_anim(sess, data, cid=None):
    """«Анімація тексту» після монтажу: нова анімація на всіх титрах доріжки «Svit Text» таймлайнів монтажу."""
    project = sess.project
    names = list(data.get("timelines") or [])
    if not names:
        tl = project.GetCurrentTimeline()
        names = [tl.GetName()] if tl else []
    by_name = {}
    for i in range(1, (project.GetTimelineCount() or 0) + 1):
        t = project.GetTimelineByIndex(i)
        if t:
            by_name[t.GetName()] = t
    anim = data.get("anim") or {}
    done = fail = 0
    err = ""
    for n in names:                 # текст «по словах» (кілька доріжок) міняємо через «Оновити текст»
        tl = by_name.get(n)
        if not tl:
            continue
        busy = [i for i in range(1, (tl.GetTrackCount("video") or 0) + 1)
                if tl.GetTrackName("video", i) == "Svit Text" and (tl.GetItemListInTrack("video", i) or [])]
        if len(busy) > 1:
            return {"ok": False, "need_retext": True}
    cur_tl = project.GetCurrentTimeline()
    cur_name = cur_tl.GetName() if cur_tl else None
    if cur_name in names:              # спершу таймлайн, який людина зараз дивиться
        names = [cur_name] + [x for x in names if x != cur_name]
    answered = False
    for ni, n in enumerate(names):
        tl = by_name.get(n)
        if not tl:
            continue
        if answered and _newer_cmd(sess, "text_anim"):
            L("Анімація тексту: уже вибрано інший варіант — решту таймлайнів не чіпаю, піде новий")
            break
        d0, f0 = done, fail
        for idx in range(1, (tl.GetTrackCount("video") or 0) + 1):
            if tl.GetTrackName("video", idx) != "Svit Text":
                continue
            for ti in tl.GetItemListInTrack("video", idx) or []:
                ok, how = retime_anim(ti, anim)
                if ok and ("ефект " in how and ":" in how.split("ефект ", 1)[1] or "немає в цьому DaVinci" in how):
                    err = err or how            # анімація стала, а ефект — ні: вікно має про це сказати
                if ok:
                    done += 1
                else:
                    fail += 1
                    err = err or how
        L("Анімація тексту «%s»: %s, ефект %s, титрів %d%s" % (n, anim.get("anim"), anim.get("text_fx", "none"), done - d0,
                                                    (" · не вдалось %d: %s" % (fail - f0, err)) if fail > f0 else ""))
        if cid and not answered and n == cur_name and done and len(names) > 1:
            # вікно чекає — відповідаємо, щойно готовий поточний таймлайн; решта ставиться далі
            sess.respond(cid, {"ok": True, "done": done, "fail": fail, "error": err, "rest": len(names) - 1})
            answered = True
    if answered:
        return None
    if not done and not fail:
        return {"ok": False, "error": "На таймлайнах монтажу немає титрів Text+ (доріжка «Svit Text»)."}
    return {"ok": True, "done": done, "fail": fail, "error": err}


_FONTS = {"list": None}


def fusion_fonts():
    """Шрифти, які бачить Fusion: {родина: [стилі]}."""
    if _FONTS["list"] is None:
        fl = {}
        try:
            fu = get_resolve().Fusion()
            raw = fu.FontManager.GetFontList() or {}
            for fam, styles in raw.items():
                # Fusion віддає {родина: {стиль: файл}} — беремо НАЗВИ стилів, а не шляхи до файлів
                if isinstance(styles, dict):
                    keys = [str(k) for k in styles.keys()]
                    vals = [str(v) for v in styles.values()]
                    sts = keys if any(not k.isdigit() for k in keys) else vals
                else:
                    sts = [str(x) for x in (styles or [])]
                fl[str(fam)] = [x for x in sts if "/" not in x and "\\" not in x]
        except Exception as e:
            L("Шрифти Fusion: не вдалося отримати список (%s)" % e)
        _FONTS["list"] = fl
        if fl:
            L("Шрифти Fusion: %d родин" % len(fl))
    return _FONTS["list"]


def pick_font(fam, style):
    """Шрифт для Text+: такий самий, якщо Fusion його знає, інакше найближчий / Arial Bold."""
    fl = fusion_fonts()
    fam = (fam or "").lstrip(".").strip()
    if not fl:
        return fam or "Arial", style or "Bold", "без перевірки"
    low = {k.lower(): k for k in fl}

    def best_style(f, want):
        sts = fl.get(f) or []
        for cand in (want, "Bold", "Black", "Heavy", "Semibold", "Regular"):
            for s_ in sts:
                if cand and s_.lower() == str(cand).lower():
                    return s_
        return sts[0] if sts else "Regular"
    if fam.lower() in low:
        f = low[fam.lower()]
        return f, best_style(f, style), "є"
    for k in low:                       # «SF Compact» → «SF Compact Display» тощо
        if fam and (k.startswith(fam.lower()) or fam.lower().startswith(k)):
            return low[k], best_style(low[k], style), "схожий"
    for f in ("Arial", "Helvetica Neue", "Helvetica", "Open Sans"):
        if f.lower() in low:
            return low[f.lower()], best_style(low[f.lower()], "Bold"), "замінено"
    f = sorted(fl)[0]
    return f, best_style(f, "Bold"), "замінено"


def _set(t, inp, *vals):
    for v in vals:
        try:
            if t.SetInput(inp, v) is not False:
                return True
        except Exception:
            continue
    return False


def build_text_comp(ti, anim, n, label, tp=None):
    """Fusion-композиція рядка. tp — редагований текст: Text+ (слова, шрифт, колір правляться у Fusion),
    навколо нього тінь, світіння й halation; без tp — анімуємо готову картинку рядка."""
    if not tp and (anim or {}).get("anim") == "none":
        return "картинка без анімації"
    _POS[0] = 0
    comp = ti.AddFusionComp()
    if not comp:
        return "AddFusionComp → None"
    how = []
    try:
        names = ti.GetFusionCompNameList() or []
        if names:
            ti.LoadFusionCompByName(names[-1])
        mi = list((comp.GetToolList(False, "MediaIn") or {}).values())
        mo = list((comp.GetToolList(False, "MediaOut") or {}).values())
        if not mi or not mo:
            return "немає MediaIn/MediaOut"
        comp.Lock()
        attrs = comp.GetAttrs() or {}
        a = float(attrs.get("COMPN_RenderStart") or 0)
        b = float(attrs.get("COMPN_RenderEnd") or (n - 1))
        if b <= a:
            a, b = 0.0, float(max(1, n - 1))
        cur = mi[0]
        if tp:
            tx = _nm(_tool(comp, "TextPlus"), "SvText")
            _set(tx, "StyledText", tp["text"])
            fam, sty, how_f = pick_font(tp["font"], tp["style"])
            _set(tx, "Font", fam)
            _set(tx, "Style", sty)
            _set(tx, "Size", float(tp["size"]))
            _set(tx, "Center", {1: float(tp["cx"]), 2: float(tp["cy"])}, [float(tp["cx"]), float(tp["cy"])])
            for i, c in enumerate(("Red1", "Green1", "Blue1")):
                _set(tx, c, float(tp["rgb"][i]))
            if tp.get("outline", 0) > 0.01:
                dark = sum(tp["rgb"]) > 1.5
                _set(tx, "Enabled2", 1)
                _set(tx, "Thickness2", 0.1 * tp["outline"])
                orgb = tp.get("orgb") or ([0.0] * 3 if dark else [1.0] * 3)
                for i2, c in enumerate(("Red2", "Green2", "Blue2")):
                    _set(tx, c, float(orgb[i2]))
            got = {}
            for k in ("StyledText", "Font", "Style", "Size", "Center"):
                try:
                    got[k] = tx.GetInput(k)
                except Exception as e:
                    got[k] = "? %s" % e
            how.append("Text+ шрифт %s %s (%s; хотіли %s %s) → у вузлі %s" % (fam, sty, how_f, tp["font"], tp["style"], got))
            txt = tx
            if tp.get("glow", 0) > 0.01:
                g = _nm(_tool(comp, "SoftGlow"), "SvTextGlow")
                g.ConnectInput("Input", txt)
                _set(g, "Threshold", 0.0)
                _set(g, "Gain", 0.4 + 2.2 * tp["glow"])
                _set(g, "XGlowSize", 4 + 30 * tp["glow"])
                txt = g
            if tp.get("halation", 0) > 0.01:
                h = _nm(_tool(comp, "SoftGlow"), "SvTextHal")
                h.ConnectInput("Input", txt)
                for inp, v in (("Threshold", 0.0), ("Gain", 0.5 + 2.0 * tp["halation"]),
                               ("XGlowSize", 2 + 10 * tp["halation"]), ("RedScale", 1.0), ("GreenScale", 0.36),
                               ("BlueScale", 0.16)):
                    _set(h, inp, v)
                txt = h
            base = mi[0]
            if tp.get("shadow", 0) > 0.01:
                sh = _nm(_tool(comp, "BrightnessContrast"), "SvTextShadowColor")
                sh.ConnectInput("Input", tx)
                _set(sh, "Gain", 0.0)
                sb = _nm(_tool(comp, "Blur"), "SvTextShadow")
                sb.ConnectInput("Input", sh)
                _set(sb, "XBlurSize", 2 + 14 * tp["shadow"])
                _set(sb, "Blend", min(1.0, 0.5 + 0.6 * tp["shadow"]))
                ms = _tool(comp, "Merge")
                ms.ConnectInput("Background", base)
                ms.ConnectInput("Foreground", sb)
                base = ms
            mg = _nm(_tool(comp, "Merge"), "SvTextOver")
            mg.ConnectInput("Background", base)
            mg.ConnectInput("Foreground", txt)
            cur = mg
        cur, h2 = anim_chain(comp, cur, anim, a, b)
        how.append(h2)
        cur, h3 = fx_chain(comp, cur, anim, a, b)
        if h3:
            how.append(h3)
        mo[0].ConnectInput("Input", cur)
        layout_nodes(comp, mi[0], mo[0])
    except Exception as e:
        how.append("помилка: %s" % e)
    finally:
        try:
            comp.Unlock()
        except Exception:
            pass
    commit_comp(ti, comp, label, False, TEXT_COMP)
    return ", ".join(how)


TEXT_STATE = {"note": ""}


def find_title_template(mp, verbose=True):
    """Титр Text+, який автор один раз перетягнув з Effects → Titles у Media Pool (у будь-яку папку)."""
    found, seen = [], []

    def walk(folder, path, depth=0):
        if depth > 8:
            return
        for c in folder.GetClipList() or []:
            try:
                typ = str(c.GetClipProperty("Type") or "")
                name = str(c.GetName() or "")
            except Exception:
                continue
            tl_ = typ.lower()
            if any(k in tl_ for k in ("video", "audio", "still", "image", "timeline", "subtitle", "compound")) \
                    and "title" not in tl_ and "fusion" not in tl_:
                continue
            seen.append("%s/%s [%s]" % (path, name, typ))
            nl = name.lower().replace(" ", "")
            is_title = any(k in tl_ for k in ("title", "fusion", "generator", "титр", "генератор"))
            if ("text+" in nl or "textplus" in nl or "svittext" in nl) or (is_title and "text" in nl):
                found.append((0 if "text+" in nl else 1, c))
        for sub in folder.GetSubFolderList() or []:
            try:
                walk(sub, path + "/" + str(sub.GetName()), depth + 1)
            except Exception:
                pass
    try:
        walk(mp.GetRootFolder(), "Master")
    except Exception as e:
        L("Пошук Text+ у Media Pool: %s" % e)
    if verbose:
        L("Пошук Text+: у Media Pool не-медіа елементів %d%s" % (len(seen), (": " + "; ".join(seen[:12])) if seen else ""))
    found.sort(key=lambda x: x[0])
    return found[0][1] if found else None


def textplus_status(sess):
    tpl = find_title_template(sess.project.GetMediaPool())
    return {"ok": True, "found": bool(tpl), "name": tpl.GetName() if tpl else ""}


def setup_title(ti, tp, anim, n, label):
    """Справжній титр Text+ на таймлайні: текст, шрифт, колір, позиція + світіння/halation/тінь/анімація."""
    comp = None
    try:
        comp = ti.GetFusionCompByIndex(1)
    except Exception:
        comp = None
    if not comp:
        return "у титрі немає Fusion-композиції"
    _POS[0] = 0
    how = []
    try:
        comp.Lock()
        tx = list((comp.GetToolList(False, "TextPlus") or {}).values())
        mo = list((comp.GetToolList(False, "MediaOut") or {}).values())
        if not tx or not mo:
            return "у титрі немає Text+ / MediaOut"
        tx = tx[0]
        fam, sty, how_f = pick_font(tp["font"], tp["style"])
        _set(tx, "StyledText", tp["text"])
        _set(tx, "Font", fam)
        _set(tx, "Style", sty)
        _set(tx, "Size", float(tp["size"]))
        _set(tx, "Center", {1: float(tp["cx"]), 2: float(tp["cy"])}, [float(tp["cx"]), float(tp["cy"])])
        for i, c in enumerate(("Red1", "Green1", "Blue1")):
            _set(tx, c, float(tp["rgb"][i]))
        if tp.get("outline", 0) > 0.01:
            dark = sum(tp["rgb"]) > 1.5
            _set(tx, "Enabled2", 1)
            _set(tx, "Thickness2", 0.1 * tp["outline"])          # як у перегляді: 5% — ледь помітне
            orgb = tp.get("orgb") or ([0.0] * 3 if dark else [1.0] * 3)
            for i2, c in enumerate(("Red2", "Green2", "Blue2")):
                _set(tx, c, float(orgb[i2]))
        how.append("шрифт %s %s (%s)" % (fam, sty, how_f))
        cur = tx
        if tp.get("glow", 0) > 0.01:
            g = _nm(_tool(comp, "SoftGlow"), "SvTextGlow")
            g.ConnectInput("Input", cur)
            _set(g, "Threshold", 0.0)
            _set(g, "Gain", 0.4 + 2.2 * tp["glow"])
            _set(g, "XGlowSize", 4 + 30 * tp["glow"])
            cur = g
        if tp.get("halation", 0) > 0.01:
            h = _nm(_tool(comp, "SoftGlow"), "SvTextHal")
            h.ConnectInput("Input", cur)
            for inp, v in (("Threshold", 0.0), ("Gain", 0.5 + 2.0 * tp["halation"]), ("XGlowSize", 2 + 10 * tp["halation"]),
                           ("RedScale", 1.0), ("GreenScale", 0.36), ("BlueScale", 0.16)):
                _set(h, inp, v)
            cur = h
        if tp.get("shadow", 0) > 0.01:
            sh = _nm(_tool(comp, "BrightnessContrast"), "SvTextShadowColor")
            sh.ConnectInput("Input", tx)
            _set(sh, "Gain", 0.0)
            sb = _nm(_tool(comp, "Blur"), "SvTextShadow")
            sb.ConnectInput("Input", sh)
            _set(sb, "XBlurSize", 2 + 14 * tp["shadow"])
            _set(sb, "Blend", min(1.0, 0.5 + 0.6 * tp["shadow"]))
            mg = _nm(_tool(comp, "Merge"), "SvTextOver")
            mg.ConnectInput("Background", sb)
            mg.ConnectInput("Foreground", cur)
            cur = mg
        attrs = comp.GetAttrs() or {}
        a = float(attrs.get("COMPN_RenderStart") or 0)
        b = float(attrs.get("COMPN_RenderEnd") or (n - 1))
        if b <= a:
            a, b = 0.0, float(max(1, n - 1))
        cur, h2 = anim_chain(comp, cur, anim, a, b)
        how.append(h2)
        cur, h3 = fx_chain(comp, cur, anim, a, b)
        if h3:
            how.append(h3)
        mo[0].ConnectInput("Input", cur)
        try:
            how.append("у вузлі: %s" % str(tx.GetInput("StyledText"))[:30])
        except Exception:
            pass
    except Exception as e:
        how.append("помилка: %s" % e)
    finally:
        try:
            comp.Unlock()
        except Exception:
            pass
    return ", ".join(how)


_RT = [1.0]        # кадрів таймлайну на кадр шаблону Text+ (шаблон може мати іншу частоту кадрів)


def new_timeline(project, mp, name):
    """Новий таймлайн. Якщо таймлайн з такою назвою вже є (минулий монтаж з тією ж назвою ролика) — DaVinci
    мовчки не створює новий, тож додаємо « 2», « 3»…"""
    try:
        have = set(project.GetTimelineByIndex(k).GetName() for k in range(1, (project.GetTimelineCount() or 0) + 1))
    except Exception:
        have = set()
    import re as _re
    orig = name
    # DaVinci мовчки не створює таймлайн із «:», «/», «\», «*», «?», «"», «<», «>», «|» у назві
    name = _re.sub(r'[:/\\*?"<>|]+', " ", str(name))
    name = _re.sub(r"\s+", " ", name).strip(" .-") or "Svit монтаж"
    cand = name
    for n in range(2, 60):
        if cand not in have:
            tl = mp.CreateEmptyTimeline(cand)
            if tl:
                if cand != orig:
                    L("Таймлайн «%s» названо «%s»" % (orig, cand))
                return tl
            if n > 4:
                break
        cand = "%s %d" % (name, n)
    cand = "Svit монтаж %s" % time.strftime("%H%M%S")
    tl = mp.CreateEmptyTimeline(cand)
    if tl:
        L("Таймлайн «%s» DaVinci не прийняв — названо «%s»" % (orig, cand))
    return tl


def place_titles(sess, mp, tl, items, anim, tpl, track=None):
    """Рядки — справжні титри Text+ (з шаблону в Media Pool) на окремій верхній доріжці.
    Анімація «по словах»: кожне слово — свій титр; слова одного рядка — на сусідніх доріжках «Svit Text»."""
    have = list(track) if isinstance(track, (list, tuple)) else ([track] if track else [])
    layers = sorted({int(it.get("layer", 0)) for it in items})
    tracks = {}
    for li, layer in enumerate(layers):
        if li < len(have):
            tracks[layer] = have[li]
        else:
            tl.AddTrack("video")
            tracks[layer] = tl.GetTrackCount("video")
        try:
            tl.SetTrackName("video", tracks[layer], "Svit Text")
        except Exception:
            pass
    fps = timeline_fps(tl)
    t0 = tl.GetStartFrame()
    ok, shown = 0, 0
    try:                    # частота шаблону Text+ — з Media Pool; точне співвідношення доміряємо на першому титрі
        tf = float(str(tpl.GetClipProperty("FPS") or "").split()[0])
        _RT[0] = fps / tf if tf > 1 else 1.0
    except Exception:
        _RT[0] = 1.0
    for layer in layers:
        lit = [it for it in items if int(it.get("layer", 0)) == layer]
        lit.sort(key=lambda it: it["start"])
        prev_end = -1
        for i, it in enumerate(lit):
            rec = max(t0 + int(round(it["start"] * fps)), prev_end)
            n = int(round(it["end"] * fps)) + t0 - rec
            if i + 1 < len(lit):
                n = min(n, t0 + int(round(lit[i + 1]["start"] * fps)) - rec)
            if n < 2:
                continue
            src = max(1, int(round(n / _RT[0])))
            res = mp.AppendToTimeline([{"mediaPoolItem": tpl, "startFrame": 0, "endFrame": src - 1,
                                        "trackIndex": tracks[layer], "recordFrame": rec}]) or []
            if not res:
                L("  титр «%s» не став на таймлайн" % it.get("text", "")[:20])
                continue
            try:
                got = int(res[0].GetEnd()) - int(res[0].GetStart())
            except Exception:
                got = n
            if got != n and got > 0:
                # частота кадрів шаблону Text+ у Media Pool ≠ частоті таймлайну (напр. 60 і 25): DaVinci рахує
                # endFrame у кадрах шаблону — міряємо співвідношення і ставимо заново
                _RT[0] = float(got) / src
                src2 = max(1, int(round(n / _RT[0])))
                L("  титр %d кадрів замість %d: шаблон Text+ має іншу частоту кадрів (×%.3f) — ставлю заново"
                  % (got, n, _RT[0]))
                try:
                    tl.DeleteClips(res, False)
                except Exception:
                    pass
                res = mp.AppendToTimeline([{"mediaPoolItem": tpl, "startFrame": 0, "endFrame": src2 - 1,
                                            "trackIndex": tracks[layer], "recordFrame": rec}]) or []
                if not res:
                    continue
                try:
                    got2 = int(res[0].GetEnd()) - int(res[0].GetStart())
                    if got2 != n:
                        L("  після підгонки: %d кадрів (треба %d)" % (got2, n))
                except Exception:
                    pass
            prev_end = rec + n
            ok += 1
            a = dict(anim or {})
            if it.get("anim"):
                a.update(it["anim"])
                if it["anim"].get("word"):
                    a["anim_smooth"] = min(float(a.get("anim_smooth", 50)), 25)    # слова — швидко
            how = setup_title(res[0], it["tp"], a, n, "title")
            if shown < 2 or "помилка" in how:
                shown += 1
                L("  титр «%s»: %s" % (it.get("text", "")[:20], how))
    L("Svit-текст: титрів Text+ %d з %d на доріжках %s (правляться в Inspector на Edit)"
      % (ok, len(items), ", ".join("V%d" % tracks[x] for x in layers)))
    return ok


def place_text(sess, mp, tl, items, anim, tpl=None, track=None):
    """Svit-текст на нову верхню відеодоріжку, кожен рядок у свій час, з анімацією.
    Редагований текст — справжні титри Text+ з Media Pool; якщо Text+ там немає — Text+ усередині прозорого кліпу."""
    if not items:
        return
    if items[0].get("tp"):
        if tpl:
            L("Текст: беру титр «%s» з Media Pool" % tpl.GetName())
            if place_titles(sess, mp, tl, items, anim, tpl, track):
                return
        if "Text+" not in TEXT_STATE["note"]:
            TEXT_STATE["note"] += ("Текст поставив звичайною доріжкою субтитрів. Щоб він був титрами Text+ з твоїм шрифтом, "
                                  "кольором і світінням — один раз перетягни Effects → Titles → Text+ у Media Pool і "
                                  "перемонтуй (або натисни «Правка» з тим самим запитом).")
        L("Текст: Text+ у Media Pool не знайдено — ставлю доріжку субтитрів")
        add_subs(mp, items[0].get("srt"), tl)
        return
    paths = sorted({it["png"] for it in items if Path(it["png"]).exists()})
    if not paths:
        L("Текст: картинок не знайдено")
        return
    root = mp.GetRootFolder()
    folder = None
    try:
        folder = mp.AddSubFolder(root, "Svit Text %s" % time.strftime("%H%M%S"))
        if folder:
            mp.SetCurrentFolder(folder)
    except Exception:
        folder = None
    imported = []
    for pth in paths:            # по одному файлу — щоб DaVinci не склеїв картинки в секвенцію
        try:
            imported += mp.ImportMedia([pth]) or []
        except Exception as e:
            L("  імпорт %s: %s" % (os.path.basename(pth), e))
    by_path, by_name = {}, {}
    for c in imported:
        try:
            by_path[same_path(c.GetClipProperty("File Path"))] = c
        except Exception:
            pass
        try:
            by_name[c.GetName()] = c
        except Exception:
            pass
    L("Текст: імпортовано %d з %d картинок" % (len(imported), len(paths)))
    if folder:
        try:
            mp.SetCurrentFolder(root)
        except Exception:
            pass
    if isinstance(track, (list, tuple)) and track:
        track = int(track[0])            # «Оновити текст» / субтитри під склейки — на ту саму доріжку
    elif not isinstance(track, int) or not track:
        tl.AddTrack("video")
        track = tl.GetTrackCount("video")
        try:
            tl.SetTrackName("video", track, "Svit Text")
        except Exception:
            pass
    fps = timeline_fps(tl)
    t0 = tl.GetStartFrame()
    ok, prev_end = 0, -1
    for i, it in enumerate(items):
        mpi = by_path.get(same_path(it["png"])) or by_name.get(os.path.basename(it["png"]))
        if not mpi:
            if i < 3:
                L("  текст #%d: картинку не знайдено в Media Pool (%s)" % (i + 1, os.path.basename(it["png"])))
            continue
        rec = t0 + int(round(it["start"] * fps))
        rec = max(rec, prev_end)
        n = int(round(it["end"] * fps)) + t0 - rec
        if i + 1 < len(items):
            n = min(n, t0 + int(round(items[i + 1]["start"] * fps)) - rec)
        if n < 2:
            continue
        res = mp.AppendToTimeline([{"mediaPoolItem": mpi, "startFrame": 0, "endFrame": n - 1,
                                    "trackIndex": track, "recordFrame": rec}]) or []
        if not res:
            L("  текст #%d не став на таймлайн" % (i + 1))
            continue
        prev_end = rec + n
        ok += 1
        try:
            got = int(res[0].GetDuration() or n)
            if got < n - 1:
                L("  текст #%d коротший, ніж треба: %d з %d кадрів (стандартна тривалість кадру в DaVinci?)" % (i + 1, got, n))
        except Exception:
            pass
        try:
            how = build_text_comp(res[0], anim, n, "txt#%d" % (i + 1), it.get("tp"))
            if i < 2:
                L("  текст #%d: %s" % (i + 1, how))
        except Exception as e:
            L("  текст #%d анімація: %s" % (i + 1, e))
    L("Svit-текст: рядків %d з %d на доріжці V%d%s" % (ok, len(items), track,
                                                      " (редагований Text+ — правиться у Fusion)" if items[0].get("tp") else ""))


def place_emoji(sess, mp, tl, items, anim):
    """Емодзі над словами-акцентами — окремою доріжкою картинок (поява «поп», без текст-ефектів)."""
    if not items:
        return
    try:
        a = dict(anim or {}, anim="pop" if (anim or {}).get("anim") not in (None, "none") else "fade", text_fx="none")
        place_text(sess, mp, tl, items, a)
    except Exception as e:
        L("Емодзі: %s" % e)


def place_hook(sess, mp, tl, items, anim):
    """Текст-зачіпка на перші 2–3 с — своєю доріжкою, картинкою (не залежить від Text+ у Media Pool)."""
    if not items:
        return
    try:
        a = dict(anim or {}, anim="pop", text_fx="none")
        place_text(sess, mp, tl, items, a)
        L("Текст-зачіпка: %d" % len(items))
    except Exception as e:
        L("Текст-зачіпка: %s" % e)


def style_params(data, plan):
    """Параметри вигляду з налаштувань (спільні для монтажу, «Вигляду» після монтажу і «Мого таймлайну»)."""
    fxs = float(data.get("fx_strength", 0.5))
    lks = float(data.get("look_strength", 0.6))
    ov = {k: float(v) for k, v in (data.get("overlay") or {}).items() if float(v or 0) > 0}
    spd = float(data.get("tr_speed", 0.6))
    ts = float(data.get("tone_strength", 0))
    STYLE["ghost"] = float(data.get("ghost", 1.0))
    g = data.get("grain")
    STYLE["grain"] = None if g is None else float(g)
    tone = {}
    if ts > 0:
        for sid, t in (plan.get("tone") or {}).items():
            tone[sid] = {"contrast": t.get("contrast", 0) * ts, "lift": t.get("lift", 0) * ts,
                         "gamma": 1 + (t.get("gamma", 1) - 1) * ts}
    return fxs, lks, ov, spd, ts, tone


def manual_tone(ts):
    """Контраст для власного таймлайну (без аналізу кадрів): помірна S-подібна добавка."""
    return {"contrast": 0.18 * ts, "lift": 0.0, "gamma": 1.0 - 0.06 * ts} if ts > 0 else {}


def current_frame(tl):
    try:
        fps = int(round(timeline_fps(tl)))
        return int(round(tc_to_sec(tl.GetCurrentTimecode(), fps) * fps))
    except Exception:
        return None


def playhead_first(tl, entries):
    """Спершу шматок під курсором, далі — ті, що ближче до нього (щоб зміни було видно одразу)."""
    f = current_frame(tl)
    if f is None:
        return entries

    def dist(e):
        try:
            a, b = e[0].GetStart(), e[0].GetEnd()
        except Exception:
            return 10 ** 9
        return 0 if a <= f < b else min(abs(a - f), abs(b - 1 - f))
    return sorted(entries, key=dist)


def has_sv(comp):
    try:
        return bool(comp and (comp.FindTool("SvTone") or comp.FindTool("SvExposure")
                              or comp.FindTool("SvAutoContrast") or comp.FindTool("SvHal")))
    except Exception:
        return False


def comp_of(ti, name):
    """Наша композиція: за назвою, а якщо DaVinci назву не дав — за нашими вузлами Sv*."""
    try:
        names = list(ti.GetFusionCompNameList() or [])
    except Exception:
        return None
    if name in names:
        try:
            return ti.GetFusionCompByName(name)
        except Exception:
            return None
    for nm in names:
        if nm in (SVIT_COMP, LOOK_COMP, TEXT_COMP):
            continue
        try:
            c = ti.GetFusionCompByName(nm)
        except Exception:
            c = None
        if has_sv(c):
            return c
    return None


def foreign_comp(ti, mine):
    """Чи має шматок свою (не нашу) Fusion-композицію з вузлами — таку не чіпаємо."""
    try:
        names = list(ti.GetFusionCompNameList() or [])
    except Exception:
        return False
    for nm in names:
        if nm == mine:
            continue
        if nm in (SVIT_COMP, LOOK_COMP):
            return True
        try:
            c = ti.GetFusionCompByName(nm)
            if has_sv(c):
                continue                                       # наша, просто без назви
            if c and len(c.GetToolList(False) or {}) > 2:     # не лише MediaIn → MediaOut
                return True
        except Exception:
            return True
    return False


ADJ_NAMES = ("adjustment", "коригувальн", "корректирующ", "einstellungsclip", "clip de ajuste", "clip d'ajustement")


def is_adjustment(ti):
    try:
        n = (ti.GetName() or "").lower()
    except Exception:
        return False
    if not any(k in n for k in ADJ_NAMES):
        return False
    try:
        mpi = ti.GetMediaPoolItem()
        if mpi:                           # Adjustment Clip, покладений з Media Pool, — не відео і не аудіо
            typ = str(mpi.GetClipProperty("Type") or "").lower()
            return not ("video" in typ or "audio" in typ)
    except Exception:
        pass
    return True


def adjustment_items(tl):
    out = []
    for idx in range(1, (tl.GetTrackCount("video") or 1) + 1):
        for ti in tl.GetItemListInTrack("video", idx) or []:
            if is_adjustment(ti):
                out.append(ti)
    return out


def style_targets(sess, data):
    """[(таймлайн, [(шматок, info), …]), …] і кількість пропущених шматків."""
    project = sess.project
    cur_tl = project.GetCurrentTimeline()
    skipped = 0
    if data.get("manual"):
        if not cur_tl:
            raise RuntimeError("У DaVinci не відкритий жоден таймлайн.")
        ents = []
        adj = adjustment_items(cur_tl) if data.get("mode") != "fit" else []
        if adj:
            # є Adjustment Clip — ефекти кладемо лише на нього, кліпи під ним не чіпаємо
            for ti in adj:
                if foreign_comp(ti, LOOK_COMP):
                    skipped += 1
                    continue
                ents.append((ti, {"look": data.get("look_override") or None, "src": None,
                                  "label": "adj#%d" % (len(ents) + 1)}))
            L("  Adjustment Clip на таймлайні: %d — ефекти на них" % len(adj))
            return [(cur_tl, ents)], skipped
        for idx in range(1, (cur_tl.GetTrackCount("video") or 1) + 1):
            try:
                if cur_tl.GetTrackName("video", idx) == "Svit Text":
                    continue                      # доріжку з текстом ефектами не чіпаємо
            except Exception:
                pass
            for ti in cur_tl.GetItemListInTrack("video", idx) or []:
                try:
                    mpi = ti.GetMediaPoolItem()
                except Exception:
                    mpi = None
                if not mpi:
                    continue                      # титри, генератори, adjustment clips
                names = []
                try:
                    names = list(ti.GetFusionCompNameList() or [])
                except Exception:
                    pass
                if TEXT_COMP in names:
                    continue
                unnamed_ours = LOOK_COMP not in names and SVIT_COMP not in names and comp_of(ti, SVIT_COMP) is not None
                if SVIT_COMP in names or unnamed_ours:
                    # шматок з монтажу Svit (план не знайдено) — можна лише підкрутити значення, не перебудувати
                    ents.append((ti, {"look": data.get("look_override") or None, "src": None, "svit_only": True,
                                      "label": "#%d" % (len(ents) + 1)}))
                    continue
                if foreign_comp(ti, LOOK_COMP):
                    skipped += 1
                    continue
                ents.append((ti, {"look": data.get("look_override") or None, "src": None,
                                  "label": "#%d" % (len(ents) + 1)}))
        return [(cur_tl, ents)], skipped
    plan = data["plan"]
    videos = plan.get("videos") or []
    if data.get("look_override") is not None:
        for v in videos:
            v["look"] = data["look_override"] or None
    names = list(data.get("timelines") or [])
    by_name = {}
    for i in range(1, (project.GetTimelineCount() or 0) + 1):
        t = project.GetTimelineByIndex(i)
        if t:
            by_name[t.GetName()] = t
    if data.get("layout") == "one":
        groups = [(by_name.get(names[0]), videos)] if names else []
    else:
        groups = [(by_name.get(n), [v]) for n, v in zip(names, videos)]
    groups = [g for g in groups if g[0] is not None]
    if data.get("only_timeline"):
        groups = [g for g in groups if g[0].GetName() == data["only_timeline"]]
    if not groups:
        raise RuntimeError("Не знайшов таймлайни цього монтажу в проекті DaVinci (можливо, їх перейменували або видалили).")
    out = []
    for tl, vids in groups:
        items = sorted(tl.GetItemListInTrack("video", 1) or [], key=lambda t: t.GetStart())
        adj_items = []
        for idx in range(2, (tl.GetTrackCount("video") or 1) + 1):
            try:
                if tl.GetTrackName("video", idx) == "Svit Look":
                    adj_items += sorted(tl.GetItemListInTrack("video", idx) or [], key=lambda t: t.GetStart())
            except Exception:
                pass
        flat = [(v, k, sg) for v in vids for k, sg in enumerate(v["segments"])]
        if len(items) != len(flat):
            L("  «%s»: на таймлайні %d шматків, у плані %d — оновлюю по порядку" % (tl.GetName(), len(items), len(flat)))
        ents = []
        for ti, (v, k, sg) in zip(items, flat):
            segs = v["segments"]
            ze = sg.get("zoom_end")
            ents.append((ti, {"look": v.get("look"), "src": str(sg["source"]), "label": "#%d" % (k + 1),
                              "ratio": ze / max(sg.get("zoom", 1.0), 0.01)
                              if ze and abs(ze - sg.get("zoom", 1.0)) > 0.005 else None,
                              "fx": sg.get("fx") or (), "tin": sg.get("tr") if k > 0 else None,
                              "tout": segs[k + 1].get("tr") if k + 1 < len(segs) else None,
                              "clip_only": bool(adj_items)}))
        if data.get("mode") == "fit" and len(items) > len(flat):   # розрізані після монтажу шматки
            for ti in items[len(flat):]:
                ents.append((ti, {"look": None, "src": None, "label": "#%d" % (len(ents) + 1), "fx": (),
                                  "clip_only": bool(adj_items)}))
        # монтаж з Adjustment Clip: фактура, halation, дрімі й зерно — на ньому
        for j, ti in enumerate(adj_items):
            v = vids[min(j, len(vids) - 1)] if len(adj_items) == len(vids) else vids[0]
            ents.append((ti, {"look": v.get("look"), "src": None, "label": "adj#%d" % (j + 1), "adj": True}))
        if adj_items:
            L("  «%s»: Adjustment Clip на «Svit Look»: %d — творчі ефекти на них" % (tl.GetName(), len(adj_items)))
        out.append((tl, ents))
    # спершу таймлайн, відкритий зараз
    if cur_tl is not None:
        cn = cur_tl.GetName()
        out.sort(key=lambda g: 0 if g[0].GetName() == cn else 1)
    return out, skipped


def tune_item(ti, info, P, comp_name):
    """Підкручує значення в уже зібраній композиції. False — потрібна перебудова."""
    comp = comp_of(ti, comp_name)
    if not comp:
        return False
    find = lambda n: comp.FindTool(n)
    bl, mg, hal, gr = (find("SvDreamyBlur"), find("SvDreamy"), find("SvHal"), find("SvGrain"))
    if not (bl and mg and hal and gr):          # ноди тону не обов'язкові: користувач міг їх видалити
        return False
    m = look_mult(P["lks"])
    look = info.get("look")
    try:
        comp.Lock()
    except Exception:
        pass
    try:
        set_dreamy(bl, mg, P["ov"].get("blur", 0))
        set_halation(hal, P["ov"].get("halation", 0))
        set_tone_nodes(comp, P["tone"](info))
        g = STYLE["grain"]
        if g is None:
            g = look_grain(look, m)
            if "grain" in (info.get("fx") or ()):
                g = max(g, min(1.0, 0.4 + 0.6 * P["fxs"]))
        set_grain(gr, g)
        gh = find("SvGhost")
        if gh:
            b = ghost_blend(look, m)
            try:
                gh.SetInput("Blend", max(0.0, b))
            except Exception:
                pass
            _pass(gh, b <= 0.02)
    finally:
        try:
            comp.Unlock()
        except Exception:
            pass
    return True


def _meta(info, tone=None):
    return {"src": info.get("src"), "fx": list(info.get("fx") or ()), "ratio": info.get("ratio"),
            "tin": info.get("tin"), "tout": info.get("tout"), "look": info.get("look"), "tone": tone,
            "dn": info.get("dn") or 0}


def read_meta(ti):
    """Що Svit поставив на шматок під час монтажу (зберігається в коментарі MediaIn)."""
    comp = comp_of(ti, SVIT_COMP)
    if not comp:
        return None
    try:
        for t in (comp.GetToolList(False, "MediaIn") or {}).values():
            c = t.GetInput("Comments")
            if c and str(c).startswith("svit:"):
                return json.loads(str(c)[5:])
    except Exception:
        return None
    return None


def fit_transitions(ents, speed, manual=False):
    """Після ручних правок: переходи лише між шматками, що стоять встик; пара out/in — однакова;
    довжина переходу — не більше третини коротшого з двох шматків. Шматки впорядковані за часом."""
    ents = [e for e in ents if not e[1].get("adj")]
    ents.sort(key=lambda e: e[0].GetStart())
    keep = []
    for ti, info in ents:
        m = read_meta(ti)
        if m:
            for k in ("src", "fx", "ratio", "tin", "tout"):
                info[k] = m.get(k)
            if not info.get("look"):
                info["look"] = m.get("look")
            if info.pop("svit_only", None) or manual:
                info["comp"] = SVIT_COMP          # власний таймлайн без плану: беремо все з самого шматка
                info["tone_m"] = m.get("tone")
        elif manual:
            continue                              # чужі кліпи «Підлаштувати переходи» не чіпає
        info["cap"] = [None, None]
        keep.append((ti, info))
    ents = keep
    fps_len = lambda ti: max(1, int(ti.GetEnd()) - int(ti.GetStart()))
    changed = 0
    for i, (ti, info) in enumerate(ents):
        nxt = ents[i + 1] if i + 1 < len(ents) else None
        if i == 0 and info.get("tin"):
            info["tin"] = None
            changed += 1
        if not nxt:
            if info.get("tout"):
                info["tout"] = None
                changed += 1
            continue
        t2, i2 = nxt
        touching = abs(int(t2.GetStart()) - int(ti.GetEnd())) <= 1
        kind = info.get("tout") or i2.get("tin")
        short = min(fps_len(ti), fps_len(t2))
        if not touching or short < 6:
            kind = None
        if kind != info.get("tout") or kind != i2.get("tin"):
            changed += 1
        info["tout"] = kind
        i2["tin"] = kind
        cap = max(1.0, short / 3.0)
        info["cap"][1] = cap
        i2["cap"][0] = cap
    L("  Переходи: шматків %d, змінено стиків %d" % (len(ents), changed))
    return ents


def restyle(sess, data):
    """«Вигляд»: змінює ефекти на готових таймлайнах без нового монтажу.
    mode: tune — лише підкрутити значення у вузлах (миттєво); rebuild — перебудувати композиції
    (нова фактура, сила вінтажу, ефектів, швидкість переходів); clear — прибрати ефекти «Мого таймлайну».
    Якщо поки йде оновлення прийшла нова зміна (style_gen), поточне перериваємо — далі піде новіше."""
    mode = data.get("mode", "rebuild")
    manual = bool(data.get("manual"))
    comp_name = LOOK_COMP if manual else SVIT_COMP
    gen = str(data.get("gen", ""))
    gen_file = sess.dir / "style_gen"
    fxs, lks, ov, spd, ts, tone = style_params(data, data.get("plan") or {})
    STYLE["live"] = True
    P = {"ov": ov, "lks": lks, "fxs": fxs,
         "tone": (lambda info: manual_tone(ts)) if manual else (lambda info: tone.get(info.get("src")))}
    groups, skipped = style_targets(sess, data)
    if mode == "fit":
        groups = [(tl, fit_transitions(ents, spd, manual)) for tl, ents in groups]
    total = sum(len(e) for _, e in groups) or 1
    if manual and not sum(len(e) for _, e in groups):
        raise RuntimeError("На відкритому таймлайні немає відеокліпів, які можна змінити."
                           + (" Пропущено шматків зі своїми Fusion-композиціями: %d." % skipped if skipped else ""))
    L("=== Вигляд (%s%s): шматків %d, вінтаж %.0f%%, ефекти %.0f%%, halation %s, дрімі %s, фантоми %.0f%%, "
      "зерно %s, контраст %.0f%%" % (mode, ", мій таймлайн" if manual else "", total, lks * 100, fxs * 100,
                                     ov.get("halation", 0), ov.get("blur", 0), STYLE["ghost"] * 100,
                                     "авто" if STYLE["grain"] is None else "%.0f%%" % (STYLE["grain"] * 100), ts * 100))
    project = sess.project
    orig_tl = project.GetCurrentTimeline()
    stats = {"ok": 0, "fail": 0, "tuned": 0, "rebuilt": 0}
    n = 0
    t0 = time.time()
    aborted = False
    try:
        for tl, ents in groups:
            switched = False
            if orig_tl is None or tl.GetName() != orig_tl.GetName():
                if mode != "tune":
                    project.SetCurrentTimeline(tl)
                    switched = True
            for ti, info in playhead_first(tl, ents):
                if gen and gen_file.exists() and gen_file.read_text().strip() != gen:
                    aborted = True
                    break
                errs = []
                if mode == "clear":
                    try:
                        for nm in (ti.GetFusionCompNameList() or []):
                            if nm == LOOK_COMP:
                                ti.DeleteFusionCompByName(nm)
                    except Exception as e:
                        errs.append(str(e))
                elif info.get("svit_only"):
                    if mode != "clear" and tune_item(ti, info, P, SVIT_COMP):
                        stats["tuned"] += 1
                        if mode == "rebuild":          # фактуру без плану монтажу не перебудувати
                            stats["old"] = stats.get("old", 0) + 1
                    else:
                        stats["old"] = stats.get("old", 0) + 1
                elif info.get("clip_only") and mode == "tune":
                    # під Adjustment Clip на кліпі лише тон (вирівнювання) — підкручуємо його, якщо він є
                    c = comp_of(ti, SVIT_COMP)
                    if c:
                        set_tone_nodes(c, P["tone"](info))
                    stats["tuned"] += 1
                elif info.get("adj") and mode == "tune" and tune_item(ti, info, P, LOOK_COMP):
                    stats["tuned"] += 1
                elif mode == "tune" and not info.get("adj") and tune_item(ti, info, P, comp_name):
                    stats["tuned"] += 1
                elif info.get("clip_only") or info.get("adj"):
                    try:
                        for nm in (ti.GetFusionCompNameList() or []):
                            ti.DeleteFusionCompByName(nm)
                    except Exception:
                        pass
                    if info.get("adj"):
                        _, errs = apply_fusion(ti, None, (), fxs, info["label"], info.get("look"), lks, None, None,
                                               overlay=ov, tone=None, speed=spd, comp_name=LOOK_COMP)
                    else:
                        g0, lv0 = STYLE["grain"], STYLE["live"]
                        STYLE["grain"], STYLE["live"] = 0.0, False
                        try:
                            _, errs = apply_fusion(ti, info.get("ratio"), info.get("fx") or (), fxs, info["label"],
                                                   None, lks, info.get("tin"), info.get("tout"), overlay=None,
                                                   tone=P["tone"](info), speed=spd, comp_name=SVIT_COMP,
                                                   meta=_meta(info, P["tone"](info)), tr_cap=info.get("cap"),
                                                   denoise=info.get("dn") or 0)
                        finally:
                            STYLE["grain"], STYLE["live"] = g0, lv0
                    stats["rebuilt"] += 1
                else:
                    try:
                        # чужі композиції вже відсіяні — стару нашу (і порожні) прибираємо
                        for nm in (ti.GetFusionCompNameList() or []):
                            ti.DeleteFusionCompByName(nm)
                    except Exception:
                        pass
                    tn_i = info["tone_m"] if "tone_m" in info else P["tone"](info)
                    _, errs = apply_fusion(ti, info.get("ratio"), info.get("fx") or (), fxs, info["label"],
                                           info.get("look"), lks, info.get("tin"), info.get("tout"),
                                           overlay=ov, tone=tn_i, speed=spd, comp_name=info.get("comp", comp_name),
                                           meta=_meta(info, tn_i) if (not manual or info.get("comp")) else None,
                                           tr_cap=info.get("cap"), denoise=info.get("dn") or 0)
                    stats["rebuilt"] += 1
                stats["fail" if errs else "ok"] += 1
                n += 1
                if n == 1 or n % 3 == 0 or n == total:
                    sess.status(n / float(total), "Оновлюю вигляд · %d з %d" % (n, total))
            if switched and orig_tl is not None:
                project.SetCurrentTimeline(orig_tl)
            if aborted:
                break
    finally:
        STYLE["live"] = False
    L("=== Вигляд %s за %.1f с: підкручено %d, перебудовано %d, з помилками %d, пропущено %d"
      % ("перервано новішою зміною" if aborted else "готово", time.time() - t0, stats["tuned"], stats["rebuilt"],
         stats["fail"], skipped))
    tl_name = groups[0][0].GetName() if groups else ""
    return {"ok": True, "count": n, "fail": stats["fail"], "aborted": aborted, "skipped": skipped,
            "old": stats.get("old", 0),
            "tuned": stats["tuned"], "rebuilt": stats["rebuilt"], "timeline": tl_name}


def timeline_info(sess):
    tl = sess.project.GetCurrentTimeline()
    if not tl:
        return {"ok": True, "timeline": "", "clips": 0, "adjust": 0}
    n = 0
    for idx in range(1, (tl.GetTrackCount("video") or 1) + 1):
        for ti in tl.GetItemListInTrack("video", idx) or []:
            try:
                if ti.GetMediaPoolItem():
                    n += 1
            except Exception:
                pass
    return {"ok": True, "timeline": tl.GetName(), "clips": n, "adjust": len(adjustment_items(tl))}


def timeline_dump(sess, data):
    """Що зараз стоїть на таймлайнах монтажів Svit — щоб порівняти з планом і зрозуміти правки автора."""
    project = sess.project
    by_name = {}
    for i in range(1, (project.GetTimelineCount() or 0) + 1):
        t = project.GetTimelineByIndex(i)
        if t:
            by_name[t.GetName()] = t
    fps_cache, out = {}, {}
    for name in data.get("timelines") or []:
        tl = by_name.get(name)
        if not tl:
            continue
        fps = timeline_fps(tl)
        vids, texts, adj = [], [], []
        text_tracks = []
        for idx in range(1, (tl.GetTrackCount("video") or 1) + 1):
            tname = ""
            try:
                tname = tl.GetTrackName("video", idx) or ""
            except Exception:
                pass
            for ti in tl.GetItemListInTrack("video", idx) or []:
                try:
                    a, b = int(ti.GetStart()), int(ti.GetEnd())
                    mpi = ti.GetMediaPoolItem()
                    nm = ti.GetName() or ""
                    if idx == 1 and mpi:
                        if nm not in fps_cache:
                            try:
                                fps_cache[nm] = float(str(mpi.GetClipProperty("FPS") or 0).split()[0] or 0) or fps
                            except Exception:
                                fps_cache[nm] = fps
                        lo = ti.GetLeftOffset()
                        vids.append([nm, a, b, int(lo) if lo is not None else None, fps_cache[nm]])
                    elif idx > 1 and nm == "Adjustment Clip" and tname != "Svit Color":
                        adj.append([a, b, idx])          # Adjustment Clip, які автор поставив сам
                    elif idx > 1 and ("Text" in tname or nm.startswith("Text+") or nm.startswith("svit_line")):
                        tx = WATCH._text_of(ti) if not nm.startswith("svit_line") else None
                        texts.append([a, b, tx if tx is not None else nm])
                except Exception:
                    continue
            if tname == "Svit Text":
                text_tracks.append(idx)
        out[name] = {"fps": fps, "start": int(tl.GetStartFrame()), "video": vids, "text": texts, "adj": adj,
                     "text_tracks": text_tracks}
    return {"ok": True, "timelines": out}


TPL = [None]
ADJ = {"tpl": None, "tracks": {}}     # Adjustment Clip з Media Pool: творчі ефекти — на ньому, а не на кожному кліпі


def find_adjust_template(mp):
    """Adjustment Clip, який автор один раз переніс у Media Pool (з таймлайну)."""
    found, seen = [], []

    def walk(folder, depth=0):
        if found or depth > 8:
            return
        for c in folder.GetClipList() or []:
            try:
                name = str(c.GetName() or "")
                typ = str(c.GetClipProperty("Type") or "")
            except Exception:
                continue
            if any(k in name.lower() for k in ADJ_NAMES) or "adjustment" in typ.lower():
                found.append(c)
                return
            if "video" not in typ.lower() and "audio" not in typ.lower():
                seen.append("%s [%s]" % (name, typ))
        for sub in folder.GetSubFolderList() or []:
            walk(sub, depth + 1)
    try:
        walk(mp.GetRootFolder())
    except Exception as e:
        L("Пошук Adjustment Clip: %s" % e)
    if not found:
        L("Adjustment Clip у Media Pool не знайдено; не-медіа елементи: %s" % ("; ".join(seen[:10]) or "—"))
    return found[0] if found else None


def place_adjust(sess, mp, tl, a, b, look, look_strength, overlay, fx_strength, speed, stats=None):
    """Adjustment Clip над роликом (кадри a…b) з фактурою, halation, дрімі й зерном."""
    tpl = ADJ["tpl"]
    key = tl.GetName()
    track = ADJ["tracks"].get(key)
    if not track:
        tl.AddTrack("video")
        track = tl.GetTrackCount("video")
        try:
            tl.SetTrackName("video", track, "Svit Look")
        except Exception:
            pass
        ADJ["tracks"][key] = track
    # Adjustment Clip у Media Pool має свою довжину (зазвичай 5 с) — якщо ролик довший, кладемо кілька встик
    placed, pos, guard = [], int(a), 0
    while pos < int(b) - 1 and guard < 40:
        guard += 1
        n = int(b) - pos
        res = mp.AppendToTimeline([{"mediaPoolItem": tpl, "startFrame": 0, "endFrame": n - 1,
                                    "trackIndex": track, "recordFrame": pos}]) or []
        if not res:
            break
        ti = res[0]
        try:
            d = int(ti.GetDuration() or 0)
        except Exception:
            d = n
        placed.append(ti)
        if d <= 0:
            break
        pos += d
    if not placed:
        L("  Adjustment Clip не став на таймлайн")
        return False
    for ti in placed:
        _adjust_fx(sess, ti, track, look, look_strength, overlay, fx_strength, speed, stats)
    return True


def _adjust_fx(sess, ti, track, look, look_strength, overlay, fx_strength, speed, stats):
    lut_ok = False
    if look:
        try:
            lut_ok = apply_look_lut(sess, [ti], look, look_strength, stats)
        except Exception:
            lut_ok = False
    STYLE["live"] = True             # усі регульовані вузли — одразу, щоб «Вигляд» міг їх підкручувати
    try:
        done, errs = apply_fusion(ti, None, (), fx_strength, "adjustment", look, look_strength, None, None,
                                  lut_ok=lut_ok, overlay=overlay, tone=None, speed=speed, comp_name=LOOK_COMP)
    finally:
        STYLE["live"] = False
    L("  Adjustment Clip V%d від %s: %s%s" % (track, ti.GetStart(), ", ".join(done), (" · помилки: %s" % errs) if errs else ""))


SRC_FOLDER = [None]       # папка Media Pool, з якої востаннє брали матеріал
SRC_TL = [None]           # таймлайн автора, з якого востаннє брали матеріал («З таймлайну»)
LAST_NOWIN = [None]
SVIT_TLS = set()          # таймлайни, які створив Svit (у цьому запуску)


def is_svit_timeline(tl):
    """Таймлайн зробив Svit: створений у цьому запуску або записаний у builds.json, або «Svit монтаж …»."""
    try:
        name = tl.GetName() or ""
    except Exception:
        return False
    if name in SVIT_TLS or name.startswith("Svit монтаж") or name.startswith("Svit Subs"):
        return True
    try:
        for b in json.loads((HOME / "builds.json").read_text(encoding="utf-8")):
            if name in (b.get("timelines") or []):
                return True
    except Exception:
        pass
    return False


def retext(sess, data):
    """«Оновити текст»: на готових таймлайнах монтажу прибирає старий текст (доріжка «Svit Text») і ставить новий.
    Відео, зуми й ефекти не чіпає. Спершу прибираємо на всіх таймлайнах (без перемикання), потім ставимо."""
    TEXT_STATE["note"] = ""
    project = sess.project
    mp = project.GetMediaPool()
    plan = data["plan"]
    names = list(data.get("timelines") or [])
    by_name = {}
    for i in range(1, (project.GetTimelineCount() or 0) + 1):
        t = project.GetTimelineByIndex(i)
        if t:
            by_name[t.GetName()] = t
    videos = plan.get("videos") or []
    if data.get("layout") == "one":
        jobs = [(by_name.get(names[0]), plan.get("text_all"))] if names else []
    else:
        jobs = [(by_name.get(n), v.get("text")) for n, v in zip(names, videos)]
    jobs = [j for j in jobs if j[0] is not None]
    if not jobs:
        raise RuntimeError("Не знайшов таймлайни цього монтажу в DaVinci (можливо, їх перейменували або видалили).")
    L("Оновити текст: таймлайнів %d" % len(jobs))
    tpl = None
    if any("tp" in (items or [{}])[0] for _, items in jobs if items):
        tpl = find_title_template(mp, verbose=False)
    tracks = {}
    for n, (tl, items) in enumerate(jobs, 1):
        sess.status(0.05 + 0.3 * (n - 1) / len(jobs), "Прибираю старий текст · %d з %d" % (n, len(jobs)))
        removed, keep = 0, None
        for idx in range((tl.GetTrackCount("video") or 1), 1, -1):
            try:
                if tl.GetTrackName("video", idx) != "Svit Text":
                    continue
                its = tl.GetItemListInTrack("video", idx) or []
                if its:
                    tl.DeleteClips(its, False)
                    removed += len(its)
                keep = (keep or []) + [idx]     # порожні доріжки лишаємо й ставимо текст туди ж
            except Exception as e:
                L("  «%s»: не вдалося прибрати старий текст: %s" % (tl.GetName(), e))
        try:                       # запасні субтитри DaVinci теж прибираємо, щоб не було двох текстів
            for idx in range(1, (tl.GetTrackCount("subtitle") or 0) + 1):
                its = tl.GetItemListInTrack("subtitle", idx) or []
                if its:
                    tl.DeleteClips(its, False)
                    removed += len(its)
        except Exception:
            pass
        tracks[tl.GetName()] = sorted(keep or [])
        L("  «%s»: прибрано старих титрів %d" % (tl.GetName(), removed))
    done = 0
    for n, (tl, items) in enumerate(jobs, 1):
        if not items:
            continue
        sess.status(0.35 + 0.6 * (n - 1) / len(jobs), "Ставлю текст · %d з %d" % (n, len(jobs)))
        project.SetCurrentTimeline(tl)
        if data.get("layout") == "one":
            fps_ = timeline_fps(tl)
            items = retimer(videos, video_ranges(tl, len(videos), fps_), tl.GetStartFrame(), fps_,
                            float(data.get("gap", 3.5)))(items)
        place_text(sess, mp, tl, items, plan.get("text_anim"), tpl, tracks.get(tl.GetName()))
        done += 1
    return {"ok": True, "timelines": done, "text_note": TEXT_STATE["note"]}


def build(sess, data):
    TEXT_STATE["note"] = ""
    project = sess.project
    mp = project.GetMediaPool()
    TPL[0] = None
    ADJ["tpl"], ADJ["tracks"] = None, {}
    COLOR.update(cuts=False, group="", tpl=None, track={}, groups={})
    if data.get("color_cuts"):
        COLOR["tpl"] = find_adjust_template(mp)
        COLOR["cuts"] = COLOR["tpl"] is not None
        if not COLOR["cuts"]:
            TEXT_STATE["note"] = (TEXT_STATE.get("note") or "") + (
                "Adjustment Clip на кожну склейку: у Media Pool його немає. Перетягни Effects → Toolbox → Effects → "
                "Adjustment Clip на будь-який таймлайн, а звідти — у Media Pool (один раз), і наступні монтажі "
                "будуть з ним. Поки що всі кліпи — в одній кольоровій групі. ")
    if data.get("color_group", True):
        COLOR["group"] = ("Svit %s" % data.get("stamp", ""))[:40].strip()
    if data.get("adjust_fx"):
        ADJ["tpl"] = find_adjust_template(mp)
        if ADJ["tpl"] is None:
            TEXT_STATE["note"] = ("Ефекти на Adjustment Clip: у Media Pool його немає, тож ефекти лягли на кожен кліп. "
                                  "Перетягни Effects → Toolbox → Effects → Adjustment Clip на таймлайн, а з таймлайну — "
                                  "у Media Pool, і перемонтуй. ")
    if any((it or {}).get("tp") for it in (data["plan"].get("text_all") or [])[:1]) or \
            any(((v.get("text") or [{}])[0] or {}).get("tp") for v in data["plan"].get("videos") or []):
        TPL[0] = find_title_template(mp)       # шукаємо до створення нових папок
    plan, stamp = data["plan"], data["stamp"]
    size = SIZES.get(data.get("format"), (1080, 1920))
    if size and data.get("res") == "4k":
        size = (size[0] * 2, size[1] * 2)           # 4K: 9:16 → 2160×3840, 16:9 → 3840×2160, 4:3 → 2880×2160
    QUALITY["denoise"] = {"low": 0.35, "mid": 0.6, "high": 0.9}.get(data.get("denoise"), 0.0)
    studio = is_studio()
    if not studio and (QUALITY["denoise"] or data.get("upscale")):
        QUALITY["denoise"] = 0.0
        data["upscale"] = False
        TEXT_STATE["note"] = (TEXT_STATE.get("note") or "") + (
            "Це безкоштовний DaVinci Resolve (не Studio): апскейл і шумодав пропущено, щоб на відео не було "
            "водяного знака «DaVinci Resolve Studio». ")
    L("Вихід: %s, апскейл %s, шумодав %s" % ("%dx%d" % size if size else "як у джерела",
                                            "так" if data.get("upscale") else "ні", data.get("denoise") or "ні"))
    fxs, lks, ov, spd, ts, tone = style_params(data, plan)
    L("Автоконтраст (сила %.0f%%): %s; швидкість переходів %.0f%%" % (ts * 100, tone, spd * 100))
    stats = {"ok": 0, "fail": 0, "errors": []}
    L("=== Збірка (DaVinci-частина %s): відео %d, формат %s, fps %s, розкладка %s, версія %s" %
      (BRIDGE_VERSION, len(data["plan"].get("videos", [])), data.get("format"), data.get("fps"), data.get("layout"), data.get("version")))
    fps = data.get("fps")
    fps = None if fps in (None, "", "src") else fps
    by_id = {}
    for s in data["sources"]:
        item = sess.items.get(s["uid"])
        if item is None:
            raise RuntimeError("Кліп «%s» більше не знайдено в Media Pool." % s["name"])
        by_id[s["id"]] = dict(s, item=item)
    if data.get("upscale") and size:
        super_scale(by_id, size)
    elif not studio:
        reset_super_scale(by_id)

    version = int(data.get("version") or 1)
    vtag = "" if version == 1 else " v%d" % version
    sess.status(0.1, "Створюю таймлайн" + (" (правка %d)" % version if version > 1 else ""))
    try:
        orig_folder = mp.GetCurrentFolder()
    except Exception:
        orig_folder = None
    fname = "Svit Editor %s" % stamp
    folder = None
    for f in (mp.GetRootFolder().GetSubFolderList() or []):
        if f.GetName() == fname:
            folder = f
            break
    if folder is None:
        folder = mp.AddSubFolder(mp.GetRootFolder(), fname)
    if folder:
        mp.SetCurrentFolder(folder)

    videos = plan["videos"]
    ranges = []
    if data.get("layout") == "one":
        tl = mp.CreateEmptyTimeline("Svit монтаж %s%s" % (stamp, vtag))
        if tl:
            SVIT_TLS.add(tl.GetName())
        if not tl:
            raise RuntimeError("DaVinci не зміг створити таймлайн.")
        project.SetCurrentTimeline(tl)
        setup_timeline(tl, size, fps)
        gap = int(round(float(data.get("gap", 3.5)) * timeline_fps(tl)))
        pos = tl.GetStartFrame()
        songs = []
        for i, v in enumerate(videos, 1):
            sess.status(0.1 + 0.8 * (i - 1) / len(videos), "Монтую ролик %d з %d" % (i, len(videos)))
            a, b = append_video(mp, tl, v, by_id, size, sess, at=pos, fx_strength=fxs, stats=stats, look_strength=lks,
                                defer_song=songs, overlay=ov, tone=tone, speed=spd)
            pos = b + gap
            name = ("%02d %s" % (i, v["title"]))[:60]
            try:
                tl.AddMarker(a - tl.GetStartFrame(), "Blue", (name + (" · %d/99" % v["score"] if "score" in v else ""))[:60],
                             v.get("why", "") + ("\nОцінка: " + v.get("score_why", "") if v.get("score_why") else ""), 1)
            except Exception:
                pass
            ranges.append((name, tl, a, b - 1))
        for mus, st in songs:          # треки — після всіх відео, щоб не зсували кінець таймлайну
            place_song(sess, mp, tl, mus, st)
        add_subs(mp, plan.get("srt_all"), tl)
        fix = retimer(videos, [r[2] for r in ranges], tl.GetStartFrame(), timeline_fps(tl), float(data.get("gap", 3.5)))
        place_text(sess, mp, tl, fix(plan.get("text_all")), plan.get("text_anim"), TPL[0])
        place_emoji(sess, mp, tl, fix(plan.get("emoji_all")), plan.get("text_anim"))
        place_hook(sess, mp, tl, fix(plan.get("hook_all")), plan.get("text_anim"))
    else:
        for i, v in enumerate(videos, 1):
            sess.status(0.1 + 0.8 * (i - 1) / len(videos), "Монтую ролик %d з %d" % (i, len(videos)))
            name = ("%02d %s" % (i, v["title"]))[:56] + vtag
            tl = new_timeline(project, mp, name)
            if not tl:
                L("Ролик «%s»: DaVinci не створив таймлайн — пропускаю" % name)
                continue
            name = tl.GetName()
            SVIT_TLS.add(tl.GetName())
            project.SetCurrentTimeline(tl)
            setup_timeline(tl, size, fps)
            a, b = append_video(mp, tl, v, by_id, size, sess, at=tl.GetStartFrame(), fx_strength=fxs, stats=stats,
                                look_strength=lks, overlay=ov, tone=tone, speed=spd)
            try:
                tl.AddMarker(0, "Blue", "Чому це спрацює" + (" · оцінка %d/99" % v["score"] if "score" in v else ""),
                             v.get("why", "") + ("\nОцінка: " + v.get("score_why", "") if v.get("score_why") else ""), 1)
            except Exception:
                pass
            add_subs(mp, v.get("srt"), tl)
            place_text(sess, mp, tl, v.get("text"), plan.get("text_anim"), TPL[0])
            place_emoji(sess, mp, tl, v.get("emoji"), plan.get("text_anim"))
            place_hook(sess, mp, tl, v.get("hook"), plan.get("text_anim"))
            ranges.append((name, tl, a, b - 1))

    if data.get("auto_render") and ranges:
        sess.status(0.92, "Ставлю ролики на експорт")
        if not EXPORT_DIR.exists():
            EXPORT_DIR.mkdir(parents=True)
        try:
            project.SetCurrentRenderFormatAndCodec("mp4", "H264")
        except Exception:
            pass
        for name, tl, a, b in ranges:
            project.SetCurrentTimeline(tl)
            settings = {"TargetDir": str(EXPORT_DIR), "CustomName": name, "MarkIn": a, "MarkOut": b}
            if size:
                settings.update({"FormatWidth": size[0], "FormatHeight": size[1]})
            project.SetRenderSettings(settings)
            project.AddRenderJob()
        project.StartRendering()
    if ranges:
        project.SetCurrentTimeline(ranges[0][1])
    sess.status(1.0, "Готово")
    L("=== Готово: таймлайнів %d, шматків %d, з Fusion-композицією %d, Fusion успішно %d, з помилками %d, LUT %d" %
      (len(ranges), stats.get("total", 0), stats.get("comps", 0), stats["ok"], stats["fail"], stats.get("lut", 0)))
    tl_names = []
    for r in ranges:
        try:
            n = r[1].GetName()
        except Exception:
            n = r[0]
        if n not in tl_names:
            tl_names.append(n)
    if orig_folder is not None:          # повертаємо Media Pool у папку з матеріалом — для наступного монтажу
        try:
            mp.SetCurrentFolder(orig_folder)
        except Exception:
            pass
    return {"ok": True, "folder": fname, "count": len(ranges), "version": version, "fusion": stats, "timelines": tl_names,
            "text_note": TEXT_STATE["note"], "adjust_used": ADJ["tpl"] is not None,
            "log": str(LOG_PATH)}


# ------------------------------------------------------------------ головний цикл

def main():
    if not PY.exists() or not UI.exists():
        alert("Svit Editor не встановлений повністю. Запусти Svit Editor Installer ще раз.")
        return
    resolve = get_resolve()
    if not resolve:
        L("Старт: DaVinci не дав робочого підключення для скриптів (GetProjectManager порожній)")
        alert("DaVinci ще не готовий до скриптів. Зачекай кілька секунд, поки відкриється проєкт, і запусти "
              "Svit Editor ще раз (Workspace → Scripts → Svit Editor). Якщо повторюється — перезапусти DaVinci.")
        return
    try:
        proj = resolve.GetProjectManager().GetCurrentProject()
    except Exception:
        proj = None
    if not proj:
        alert("Відкрий проект у DaVinci і запусти Svit Editor ще раз.")
        return

    sess = Session(resolve)
    L("Старт. %s %s, проект «%s»" % (product_name(), resolve.GetVersionString() if hasattr(resolve, "GetVersionString") else "?",
                                         sess.project.GetName()))
    start_tracer()
    global WATCH
    WATCH = Watch()
    sess.write_sources()
    try:
        (sess.dir / "bridge.json").write_text(json.dumps({"version": BRIDGE_VERSION, "rev": BRIDGE_REV}),
                                              encoding="utf-8")
    except Exception:
        pass

    env = child_env()
    log = open(str(sess.dir / "ui.log"), "w", encoding="utf-8")

    def launch():
        return subprocess.Popen([str(PY), str(UI), "--session", str(sess.dir)],
                                stdout=log, stderr=subprocess.STDOUT, env=env, creationflags=NO_WINDOW)
    proc = launch()

    try:
        while True:
            if proc.poll() is not None:
                if proc.returncode == 75:   # оновлення: перезапускаємо і саму DaVinci-частину з нового файлу
                    L("Оновлення — перезавантажую DaVinci-частину")
                    return "reload"
                break
            did = False
            for f in sorted((sess.dir / "cmd").glob("*.json")):
                try:
                    msg = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                f.unlink()
                cid, cmd, data = msg["id"], msg["cmd"], msg.get("data") or {}
                _CMD_T0[cid] = time.time()
                trace_reset()
                try:
                    waited = time.time() * 1000 - int(str(cid).split("_")[0])
                except Exception:
                    waited = -1
                T("КОМАНДА %s (id %s, чекала в черзі %.0f мс): %s" % (cmd, cid, waited, short(data)))
                if cmd == "quit":
                    return
                try:
                    if cmd == "refresh":
                        sess.respond(cid, {"sources": sess.collect(data.get("mode", "selected"))})
                    elif cmd == "add_paths":
                        sess.respond(cid, {"sources": sess.resolve_paths(data.get("paths", []))})
                    elif cmd == "clear_dropped":
                        sess.dropped = []
                        sess.respond(cid, {"sources": []})
                    elif cmd == "build":
                        sess.respond(cid, build(sess, data))
                    elif cmd == "restyle":
                        sess.respond(cid, restyle(sess, data))
                    elif cmd == "retext":
                        sess.respond(cid, retext(sess, data))
                    elif cmd == "text_anim":
                        r_ = text_anim(sess, data, cid)
                        if r_ is not None:
                            sess.respond(cid, r_)
                    elif cmd == "textplus_status":
                        sess.respond(cid, textplus_status(sess))
                    elif cmd == "timeline_info":
                        sess.respond(cid, timeline_info(sess))
                    elif cmd == "timeline_dump":
                        sess.respond(cid, timeline_dump(sess, data))
                    elif cmd == "timeline_now":
                        sess.respond(cid, timeline_now(sess, data))
                    elif cmd == "text_here":
                        sess.respond(cid, text_here(sess, data))
                except Exception as e:
                    tb = traceback.format_exc()
                    L("ПОМИЛКА в команді %s:\n%s" % (cmd, tb))
                    sess.respond(cid, {"ok": False, "error": str(e), "details": tb, "log": str(LOG_PATH)})
                if cmd in ("build", "restyle", "retext", "text_anim", "add_paths", "clear_dropped"):
                    did = True
            try:
                if did:          # зміни зробив сам Svit — не приписуємо їх людині
                    WATCH.next_t = 0
                    WATCH.tick(sess.resolve, quiet=True)
                    did = False
                else:
                    WATCH.tick(sess.resolve)
            except Exception:
                pass
            time.sleep(0.25)
        if proc.returncode not in (0, None):
            log.close()
            tail = (sess.dir / "ui.log").read_text(encoding="utf-8", errors="ignore")[-4000:]
            L("Вікно закрилось з кодом %s:\n%s" % (proc.returncode, tail))
            crash_report("Вікно Svit Editor закрилось з помилкою (код %s)" % proc.returncode, tail)
    finally:
        # вікно мало закритись саме; якщо зависло — прибираємо через 2 с, щоб не тримати DaVinci
        try:
            for _ in range(20):
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            if proc.poll() is None:
                L("Вікно не закрилось саме — завершую")
                proc.terminate()
        except Exception:
            pass
        try:
            log.close()
        except Exception:
            pass
        try:
            shutil.rmtree(str(sess.dir / "cmd"), ignore_errors=True)
        except Exception:
            pass


# Svit Subs підвантажує цей файл як бібліотеку (функції титрів Text+) — тоді вікно Svit Editor не запускаємо
if not globals().get("SVIT_AS_LIB"):
    try:
        if main() == "reload" and SCRIPT_PATH.exists():
            g = {"__name__": "__main__", "resolve": get_resolve()}
            if "bmd" in globals():
                g["bmd"] = globals()["bmd"]
            exec(compile(SCRIPT_PATH.read_text(encoding="utf-8"), str(SCRIPT_PATH), "exec"), g)
    except Exception as e:
        tb = traceback.format_exc()
        L("Не зміг запуститись:\n" + tb)
        crash_report("Svit Editor не зміг запуститись: %s" % e, tb)
        alert("Svit Editor не зміг запуститись: %s. Звіт відкрито — надішли його Claude." % e)
