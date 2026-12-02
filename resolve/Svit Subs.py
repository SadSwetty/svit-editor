"""
Svit Subs — субтитри для довгих доріжок (Workspace → Scripts → Svit Subs).

Скрипт працює всередині DaVinci (Python 3.6+). Відкриває вікно Svit Subs і за його командою збирає таймлайн:
звук на A1, порожня V1 (чорний кадр — сюди монтуєш відео), над нею доріжка з субтитрами у Svit-стилі.
Титри Text+ ставить той самий код, що й у Svit Editor (файл Svit Editor.py поруч, підвантажується як бібліотека).
"""
import json
import os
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


UI = HOME / "app" / "subs_ui.py"
LOG_DIR = HOME / "logs"
SCRIPTS = SCRIPTS_DIR
SCRIPT_PATH = SCRIPTS / "Svit Subs.py"
LIB_PATH = SCRIPTS / "Svit Editor.py"
LOG_PATH = LOG_DIR / ("subs_davinci_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
SUBS_REV = 2          # версія протоколу; вікно перевіряє, чи DaVinci-частина свіжа
SIZES = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "4:3": (1440, 1080), "16:9": (1920, 1080)}


def L(msg):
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


def osa(script):
    return subprocess.run(["osascript", "-e", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True)


def alert(text, title="Svit Subs"):
    if IS_WIN:
        try:
            import ctypes
            # MB_OK | MB_ICONWARNING | MB_TOPMOST | MB_SETFOREGROUND
            ctypes.windll.user32.MessageBoxW(None, str(text), str(title), 0x30 | 0x40000 | 0x10000)
        except Exception:
            print(text)
        return
    osa('display alert "{}" message "{}"'.format(title, text.replace('"', "'")))


def get_resolve():
    r = globals().get("resolve")
    if r:
        return r
    try:
        return bmd.scriptapp("Resolve")  # noqa: F821
    except Exception:
        pass
    try:
        import DaVinciResolveScript as dvr
        return dvr.scriptapp("Resolve")
    except Exception:
        return None


def load_lib(resolve):
    """Функції Svit Editor (Text+, шрифти Fusion, анімація, звук на таймлайн) — без запуску його вікна."""
    if not LIB_PATH.exists():
        raise RuntimeError("Не знайшов Svit Editor.py у скриптах DaVinci. Перевстанови Svit Editor.")
    g = {"__name__": "svit_lib", "SVIT_AS_LIB": True, "resolve": resolve}
    if "bmd" in globals():
        g["bmd"] = globals()["bmd"]
    exec(compile(LIB_PATH.read_text(encoding="utf-8"), str(LIB_PATH), "exec"), g)
    g["LOG_PATH"] = LOG_PATH            # журнал бібліотеки — у наш файл
    return g


class Session:
    def __init__(self, resolve):
        self.resolve = resolve
        self.items = {}
        self.dir = HOME / "session" / ("subs_" + time.strftime("%Y%m%d_%H%M%S"))
        (self.dir / "cmd").mkdir(parents=True, exist_ok=True)
        (self.dir / "resp").mkdir(parents=True, exist_ok=True)

    @property
    def project(self):
        return self.resolve.GetProjectManager().GetCurrentProject()

    def status(self, pct, msg):
        tmp = self.dir / ".status.tmp"
        tmp.write_text(json.dumps({"pct": pct, "msg": msg}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.dir / "status.json")

    def respond(self, cid, data):
        tmp = self.dir / "resp" / (".%s.tmp" % cid)
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.dir / "resp" / ("%s.json" % cid))


# ------------------------------------------------------------------ команди

def media_audio(sess):
    """Виділені в Media Pool кліпи, в яких є звук (аудіо або відео зі звуком)."""
    mp = sess.project.GetMediaPool()
    try:
        sel = mp.GetSelectedClips() or []
        items = list(sel.values()) if isinstance(sel, dict) else list(sel)
    except Exception:
        items = []
    out = []
    for it in items:
        try:
            path = it.GetClipProperty("File Path")
            typ = str(it.GetClipProperty("Type") or "")
        except Exception:
            continue
        if not path or not os.path.exists(path):
            continue
        if typ and not any(k in typ for k in ("Audio", "Video", "Аудіо", "Відео")):
            continue
        out.append({"path": path, "name": str(it.GetName() or os.path.basename(path))})
    return {"ok": True, "items": out}


def place_titles(lib, sess, mp, tl, items, anim, tpl, p0, p1, label, track=None):
    """Титри Text+ з Media Pool на окрему доріжку «Svit Subs», з прогресом (довгі доріжки — сотні рядків)."""
    if not track:
        tl.AddTrack("video")
        track = tl.GetTrackCount("video")
    try:
        tl.SetTrackName("video", track, "Svit Subs")
    except Exception:
        pass
    fps = lib["timeline_fps"](tl)
    t0 = tl.GetStartFrame()
    ok, prev_end, n_all = 0, -1, len(items)
    for i, it in enumerate(items):
        if i % 4 == 0:
            sess.status(p0 + (p1 - p0) * i / float(max(1, n_all)), "%s · субтитр %d з %d" % (label, i + 1, n_all))
        rec = max(t0 + int(round(it["start"] * fps)), prev_end)
        n = int(round(it["end"] * fps)) + t0 - rec
        if i + 1 < n_all:
            n = min(n, t0 + int(round(items[i + 1]["start"] * fps)) - rec)
        if n < 2:
            continue
        res = mp.AppendToTimeline([{"mediaPoolItem": tpl, "startFrame": 0, "endFrame": n - 1,
                                    "trackIndex": track, "recordFrame": rec}]) or []
        if not res:
            L("  титр #%d не став на таймлайн" % (i + 1))
            continue
        prev_end = rec + n
        ok += 1
        how = lib["setup_title"](res[0], it["tp"], anim, n, "subs#%d" % (i + 1))
        if i < 2 or "помилка" in how:
            L("  титр #%d: %s" % (i + 1, how))
    L("Svit Subs: титрів Text+ %d з %d на доріжці V%d" % (ok, n_all, track))
    return ok


# ------------------------------------------------------------------ паспорт субтитрів у таймлайні
# Усе, що треба, щоб продовжити роботу на іншому компі: рядки, стиль, налаштування. Лежить у маркері на кадрі 0
# (customData), тож переїжджає разом із проектом DaVinci (.drp) без жодних файлів Svit.
PASS_TAG = "svs1:"
MARK_NAME = "Svit Subs"


def pack(obj):
    import base64
    import zlib
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return PASS_TAG + base64.b64encode(zlib.compress(raw, 9)).decode("ascii")


def unpack(txt):
    import base64
    import zlib
    if not txt or not str(txt).startswith(PASS_TAG):
        return None
    try:
        return json.loads(zlib.decompress(base64.b64decode(str(txt)[len(PASS_TAG):])).decode("utf-8"))
    except Exception as e:
        L("Паспорт не прочитався: %s" % e)
        return None


def write_passport(tl, passport):
    try:
        for fr, m in (tl.GetMarkers() or {}).items():
            if (m or {}).get("name") == MARK_NAME:
                tl.DeleteMarkerAtFrame(fr)
    except Exception:
        pass
    data = pack(passport)
    ok = False
    try:
        ok = tl.AddMarker(0, "Blue", MARK_NAME, "V1 порожня (чорний кадр) — став сюди відео під субтитри. "
                                                "Svit Subs зберіг тут рядки й стиль, щоб продовжити на іншому компі.", 1, data)
    except Exception as e:
        L("Паспорт: AddMarker з даними не вдався (%s)" % e)
    if ok:
        try:
            back = (tl.GetMarkers() or {}).get(0, {}).get("customData")
            if back != data:
                L("Паспорт: DaVinci обрізав дані маркера (%d з %d символів)" % (len(back or ""), len(data)))
                ok = False
        except Exception:
            pass
    if not ok:
        try:
            tl.AddMarker(0, "Blue", MARK_NAME, "V1 порожня (чорний кадр) — став сюди відео під субтитри", 1)
        except Exception:
            pass
    L("Паспорт субтитрів у таймлайні: %s (%d символів)" % ("так" if ok else "ні", len(data)))
    return ok


SUB_TRACK_NAMES = ("svit subs", "svit text")


def _rgb_hex(r, g, b):
    try:
        return "#%02X%02X%02X" % tuple(int(round(max(0.0, min(1.0, float(v))) * 255)) for v in (r, g, b))
    except Exception:
        return "#FFFFFF"


def _inp(tool, name):
    try:
        v = tool.GetInput(name)
        return v
    except Exception:
        return None


def title_info(ti):
    """Текст і стиль титру Text+ з його Fusion-композиції."""
    try:
        comp = ti.GetFusionCompByIndex(1)
    except Exception:
        comp = None
    if not comp:
        return None
    tx = list((comp.GetToolList(False, "TextPlus") or {}).values())
    if not tx:
        return None
    tx = tx[0]
    text = _inp(tx, "StyledText")
    if not isinstance(text, str) or not text.strip():
        return None
    st = {"font": _inp(tx, "Font"), "fstyle": _inp(tx, "Style"), "size": _inp(tx, "Size"),
          "center": _inp(tx, "Center"), "rgb": [_inp(tx, c) for c in ("Red1", "Green1", "Blue1")]}
    try:
        if _inp(tx, "Enabled2"):
            st["thick"] = _inp(tx, "Thickness2")
    except Exception:
        pass
    for kind, key in (("SoftGlow", "glow"), ("Blur", "blur"), ("Transform", "move")):
        for t in (comp.GetToolList(False, kind) or {}).values():
            try:
                nm = str(t.GetAttrs().get("TOOLS_Name") or "")
            except Exception:
                nm = ""
            if kind == "SoftGlow":
                g = _inp(t, "Gain")
                if "Hal" in nm or (_inp(t, "GreenScale") or 1) < 0.6:
                    st["hal_gain"] = g
                else:
                    st["glow_gain"] = g
            elif kind == "Blur":
                if "Shadow" in nm:
                    st["shadow_blur"] = _inp(t, "XBlurSize")
                else:
                    st["anim"] = "blur"
            elif kind == "Transform" and "Move" in nm:
                st["anim"] = st.get("anim") or "move"
    if "anim" not in st:
        st["anim"] = "fade" if (comp.GetToolList(False, "BrightnessContrast") or {}) else "none"
    return text.replace("\r", "\n").replace("\n", " ").strip(), st


def style_from_title(st, W, H):
    """Параметри Text+ → налаштування Svit (зворотно до textfx.textplus_params)."""
    out = {}
    try:
        base = float(min(W, H))
        px = float(st["size"]) * W
        out["size"] = int(round(max(0, min(100, ((px / base) - 0.035) / 0.075 * 100)) / 5.0) * 5)
    except Exception:
        pass
    if st.get("font"):
        out["font_name"] = "%s %s" % (st["font"], st.get("fstyle") or "")
    if all(isinstance(v, (int, float)) for v in st.get("rgb") or []):
        out["color"] = _rgb_hex(*st["rgb"])
    try:
        c = st.get("center") or {}
        cy = float(c.get(2) if isinstance(c, dict) else c[1])
        out["pos"] = "top" if cy > 0.62 else ("bottom" if cy < 0.38 else "center")
    except Exception:
        pass
    if st.get("thick") is not None:
        out["outline"] = int(max(0, min(100, (float(st["thick"]) - 0.02) / 0.08 * 100)))
    if st.get("glow_gain") is not None:
        out["glow"] = int(max(0, min(100, (float(st["glow_gain"]) - 0.4) / 2.2 * 100)))
    if st.get("hal_gain") is not None:
        out["halation"] = int(max(0, min(100, (float(st["hal_gain"]) - 0.5) / 2.0 * 100)))
    out["shadow"] = int(max(0, min(100, (float(st["shadow_blur"]) - 2) / 14.0 * 100))) if st.get("shadow_blur") else 0
    a = st.get("anim")
    if a in ("fade", "blur", "none"):
        out["anim"] = a
    elif a == "move":
        out["anim"] = "rise"
    return out


def scan(lib, sess):
    """Що вже є на відкритому таймлайні: паспорт Svit Subs, титри Text+ або доріжка субтитрів."""
    tl = sess.project.GetCurrentTimeline()
    if not tl:
        return {"ok": True, "found": False}
    name = tl.GetName()
    fps = lib["timeline_fps"](tl)
    t0 = tl.GetStartFrame()
    try:
        W = int(tl.GetSetting("timelineResolutionWidth") or 1080)
        H = int(tl.GetSetting("timelineResolutionHeight") or 1920)
    except Exception:
        W, H = 1080, 1920
    # звук: перший кліп на A1 (шлях — як на цьому компі, після relink)
    audio = None
    try:
        its = tl.GetItemListInTrack("audio", 1) or []
        if its:
            mpi = its[0].GetMediaPoolItem()
            p = mpi.GetClipProperty("File Path") if mpi else ""
            audio = {"path": p or "", "exists": bool(p and os.path.exists(p)),
                     "name": os.path.splitext(os.path.basename(p or str(its[0].GetName())))[0],
                     "duration": round((its[0].GetEnd() - its[0].GetStart()) / fps, 3)}
    except Exception as e:
        L("scan: звук: %s" % e)
    res = {"ok": True, "found": False, "timeline": name, "audio": audio, "fps": fps, "size": [W, H]}
    # 1) паспорт
    try:
        for fr, m in sorted((tl.GetMarkers() or {}).items()):
            data = unpack((m or {}).get("customData"))
            if data:
                res.update(found=True, source="passport", passport=data, cues=data.get("cues") or [])
                L("scan: паспорт у «%s», субтитрів %d" % (name, len(res["cues"])))
                return res
    except Exception as e:
        L("scan: маркери: %s" % e)
    # 2) титри Text+ на доріжці Svit (або будь-якій доріжці, де є Text+)
    cues, style = [], None
    tracks = range(1, (tl.GetTrackCount("video") or 0) + 1)
    order = sorted(tracks, key=lambda i: 0 if str(_try_name(tl, i)).lower() in SUB_TRACK_NAMES else 1)
    for idx in order:
        got = []
        for ti in tl.GetItemListInTrack("video", idx) or []:
            info = title_info(ti)
            if not info:
                continue
            got.append({"start": round((ti.GetStart() - t0) / fps, 3), "end": round((ti.GetEnd() - t0) / fps, 3),
                        "text": info[0]})
            if style is None:
                style = info[1]
        if len(got) >= 2 or (got and str(_try_name(tl, idx)).lower() in SUB_TRACK_NAMES):
            cues = got
            res["track_index"] = idx
            break
    if cues:
        res.update(found=True, source="titles", cues=cues, style=style_from_title(style or {}, W, H))
        L("scan: титрів Text+ %d на V%d, стиль %s" % (len(cues), res["track_index"], res["style"]))
        return res
    # 3) звичайна доріжка субтитрів DaVinci
    try:
        for idx in range(1, (tl.GetTrackCount("subtitle") or 0) + 1):
            for it in tl.GetItemListInTrack("subtitle", idx) or []:
                txt = str(it.GetName() or "").strip()
                if txt:
                    cues.append({"start": round((it.GetStart() - t0) / fps, 3), "end": round((it.GetEnd() - t0) / fps, 3),
                                 "text": txt.replace("\n", " ")})
            if cues:
                break
    except Exception as e:
        L("scan: субтитри: %s" % e)
    if cues:
        res.update(found=True, source="subtitles", cues=cues)
        L("scan: субтитрів DaVinci %d" % len(cues))
    return res


def _try_name(tl, idx):
    try:
        return tl.GetTrackName("video", idx) or ""
    except Exception:
        return ""


def find_timeline(project, name):
    try:
        for i in range(1, (project.GetTimelineCount() or 0) + 1):
            t = project.GetTimelineByIndex(i)
            if t and t.GetName() == name:
                return t
    except Exception:
        pass
    return None


def clear_subs(tl):
    """Оновлення на місці: прибираємо старі субтитри Svit (доріжка «Svit Subs»/«Svit Text» і доріжка субтитрів).
    Повертає номер звільненої відеодоріжки, щоб покласти нові туди ж."""
    free = None
    for idx in range(1, (tl.GetTrackCount("video") or 0) + 1):
        if str(_try_name(tl, idx)).lower() in SUB_TRACK_NAMES:
            its = tl.GetItemListInTrack("video", idx) or []
            if its:
                try:
                    tl.DeleteClips(its)
                except Exception as e:
                    L("Оновлення: не прибрав старі титри з V%d: %s" % (idx, e))
                    continue
            free = free or idx
    try:
        for idx in range(1, (tl.GetTrackCount("subtitle") or 0) + 1):
            its = tl.GetItemListInTrack("subtitle", idx) or []
            if its:
                tl.DeleteClips(its)
    except Exception:
        pass
    return free


def build(lib, sess, data):
    project = sess.project
    mp = project.GetMediaPool()
    mode = data.get("mode") or "svit"
    tracks = data.get("tracks") or []
    if not tracks:
        raise RuntimeError("Немає доріжок для збірки.")
    anim = data.get("anim") or {"anim": "fade", "anim_strength": 50, "anim_smooth": 50}
    size = SIZES.get(data.get("format"), (1080, 1920))
    if data.get("res") == "4k":
        size = (size[0] * 2, size[1] * 2)
    fps = data.get("fps") or 30
    tpl = lib["find_title_template"](mp) if mode == "svit" else None
    note = ""
    if mode == "svit" and tpl is None:
        note = ("Text+ у Media Pool немає, тому текст ліг звичайною доріжкою субтитрів. Щоб були титри Text+ з твоїм "
                "шрифтом, кольором і світінням: Effects → Toolbox → Titles → перетягни Text+ у Media Pool і збери ще раз.")
    try:
        orig = mp.GetCurrentFolder()
    except Exception:
        orig = None
    stamp = time.strftime("%Y-%m-%d %H%M")
    folder = mp.AddSubFolder(mp.GetRootFolder(), "Svit Subs %s" % stamp)
    if folder:
        mp.SetCurrentFolder(folder)
    names, first = [], None
    nt = len(tracks)
    for k, tr in enumerate(tracks):
        p0, p1 = 0.05 + 0.9 * k / nt, 0.05 + 0.9 * (k + 1) / nt
        label = tr.get("name") or os.path.basename(tr["path"])
        tl = find_timeline(project, tr["update_tl"]) if tr.get("update_tl") else None
        free = None
        if tl:
            sess.status(p0, "%s · оновлюю таймлайн «%s»" % (label, tl.GetName()))
            project.SetCurrentTimeline(tl)
            free = clear_subs(tl)
            L("Оновлюю таймлайн «%s» на місці (доріжка субтитрів V%s)" % (tl.GetName(), free or "нова"))
        else:
            sess.status(p0, "%s · створюю таймлайн" % label)
            tl = mp.CreateEmptyTimeline(("Svit Subs · %s" % label)[:80])
            if not tl:
                tl = mp.CreateEmptyTimeline(("Svit Subs · %s %s" % (label, time.strftime("%H%M%S")))[:80])
            if not tl:
                raise RuntimeError("DaVinci не зміг створити таймлайн.")
            project.SetCurrentTimeline(tl)
            lib["setup_timeline"](tl, size, fps)
            if tr.get("path") and os.path.exists(tr["path"]):
                lib["place_song"](sess, mp, tl, {"path": tr["path"], "start": 0.0, "end": float(tr["duration"]),
                                                 "track": 1}, tl.GetStartFrame())
            try:
                tl.SetTrackName("video", 1, "Відео сюди")
            except Exception:
                pass
        items = tr.get("items") or []
        if mode == "svit" and tpl is not None and items and items[0].get("tp"):
            place_titles(lib, sess, mp, tl, items, anim, tpl, p0 + 0.05 * (p1 - p0), p1, label, free)
        elif mode == "img" and items:
            sess.status(p0 + 0.3 * (p1 - p0), "%s · ставлю субтитри картинками" % label)
            lib["place_text"](sess, mp, tl, items, anim, None)
        else:
            sess.status(p0 + 0.5 * (p1 - p0), "%s · доріжка субтитрів" % label)
            lib["add_subs"](mp, tr.get("srt"), tl)
        if tr.get("passport"):
            write_passport(tl, tr["passport"])
        names.append(tl.GetName())
        first = first or tl
    if first:
        project.SetCurrentTimeline(first)
    if orig is not None:
        try:
            mp.SetCurrentFolder(orig)
        except Exception:
            pass
    sess.status(1.0, "Готово")
    return {"ok": True, "timelines": names, "note": note, "log": str(LOG_PATH)}


# ------------------------------------------------------------------ головний цикл

def main():
    if not PY.exists() or not UI.exists():
        alert("Svit Subs не встановлений повністю. Онови Svit Editor (кнопка «Оновитись») або запусти інсталятор ще раз.")
        return
    resolve = get_resolve()
    if not resolve or not resolve.GetProjectManager().GetCurrentProject():
        alert("Відкрий проект у DaVinci і запусти Svit Subs ще раз.")
        return
    lib = load_lib(resolve)
    sess = Session(resolve)
    L("Старт Svit Subs. Проект «%s»" % sess.project.GetName())
    (sess.dir / "bridge.json").write_text(json.dumps({"subs_rev": SUBS_REV, "rev": 999}), encoding="utf-8")
    (sess.dir / "sources.json").write_text("{}", encoding="utf-8")
    env = child_env()
    log = open(str(sess.dir / "ui.log"), "w", encoding="utf-8")
    proc = subprocess.Popen([str(PY), str(UI), "--session", str(sess.dir)], stdout=log, stderr=subprocess.STDOUT,
                            env=env, creationflags=NO_WINDOW)
    try:
        while True:
            if proc.poll() is not None:
                if proc.returncode == 75:
                    return "reload"
                break
            for f in sorted((sess.dir / "cmd").glob("*.json")):
                try:
                    msg = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                f.unlink()
                cid, cmd, data = msg["id"], msg["cmd"], msg.get("data") or {}
                if cmd == "quit":
                    return
                try:
                    if cmd == "media_audio":
                        sess.respond(cid, media_audio(sess))
                    elif cmd == "textplus_status":
                        sess.respond(cid, lib["textplus_status"](sess))
                    elif cmd == "scan":
                        sess.respond(cid, scan(lib, sess))
                    elif cmd == "build":
                        sess.respond(cid, build(lib, sess, data))
                    else:
                        sess.respond(cid, {"ok": False, "error": "невідома команда %s" % cmd})
                except Exception as e:
                    tb = traceback.format_exc()
                    L("ПОМИЛКА в команді %s:\n%s" % (cmd, tb))
                    sess.respond(cid, {"ok": False, "error": str(e), "details": tb, "log": str(LOG_PATH)})
            time.sleep(0.25)
        if proc.returncode not in (0, None):
            log.close()
            tail = (sess.dir / "ui.log").read_text(encoding="utf-8", errors="ignore")[-4000:]
            L("Вікно закрилось з кодом %s:\n%s" % (proc.returncode, tail))
            alert("Вікно Svit Subs закрилось з помилкою. Журнал: %s" % LOG_PATH)
    finally:
        try:
            for _ in range(20):
                if proc.poll() is not None:
                    break
                time.sleep(0.1)
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
        try:
            log.close()
        except Exception:
            pass
        shutil.rmtree(str(sess.dir / "cmd"), ignore_errors=True)


try:
    if main() == "reload" and SCRIPT_PATH.exists():
        g = {"__name__": "__main__", "resolve": get_resolve()}
        if "bmd" in globals():
            g["bmd"] = globals()["bmd"]
        exec(compile(SCRIPT_PATH.read_text(encoding="utf-8"), str(SCRIPT_PATH), "exec"), g)
except Exception as e:
    L("Не зміг запуститись:\n" + traceback.format_exc())
    alert("Svit Subs не зміг запуститись: %s. Журнал: %s" % (e, LOG_PATH))
