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
import time
import traceback
from pathlib import Path

HOME = Path.home() / ".svit-editor"
PY = HOME / "venv" / "bin" / "python3"
UI = HOME / "app" / "subs_ui.py"
LOG_DIR = HOME / "logs"
SCRIPTS = (Path.home() / "Library" / "Application Support" / "Blackmagic Design" / "DaVinci Resolve" /
           "Fusion" / "Scripts" / "Utility")
SCRIPT_PATH = SCRIPTS / "Svit Subs.py"
LIB_PATH = SCRIPTS / "Svit Editor.py"
LOG_PATH = LOG_DIR / ("subs_davinci_%s.log" % time.strftime("%Y%m%d_%H%M%S"))
SUBS_REV = 1          # версія протоколу; вікно перевіряє, чи DaVinci-частина свіжа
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
        tmp.rename(self.dir / "status.json")

    def respond(self, cid, data):
        tmp = self.dir / "resp" / (".%s.tmp" % cid)
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.rename(self.dir / "resp" / ("%s.json" % cid))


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


def place_titles(lib, sess, mp, tl, items, anim, tpl, p0, p1, label):
    """Титри Text+ з Media Pool на окрему доріжку «Svit Subs», з прогресом (довгі доріжки — сотні рядків)."""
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
        sess.status(p0, "%s · створюю таймлайн" % label)
        tl = mp.CreateEmptyTimeline(("Svit Subs · %s" % label)[:80])
        if not tl:
            tl = mp.CreateEmptyTimeline(("Svit Subs · %s %s" % (label, time.strftime("%H%M%S")))[:80])
        if not tl:
            raise RuntimeError("DaVinci не зміг створити таймлайн.")
        project.SetCurrentTimeline(tl)
        lib["setup_timeline"](tl, size, fps)
        t0 = tl.GetStartFrame()
        lib["place_song"](sess, mp, tl, {"path": tr["path"], "start": 0.0, "end": float(tr["duration"]), "track": 1}, t0)
        try:
            tl.SetTrackName("video", 1, "Відео сюди")
        except Exception:
            pass
        items = tr.get("items") or []
        if mode == "svit" and tpl is not None and items and items[0].get("tp"):
            place_titles(lib, sess, mp, tl, items, anim, tpl, p0 + 0.05 * (p1 - p0), p1, label)
        elif mode == "img" and items:
            sess.status(p0 + 0.3 * (p1 - p0), "%s · ставлю субтитри картинками" % label)
            lib["place_text"](sess, mp, tl, items, anim, None)
        else:
            sess.status(p0 + 0.5 * (p1 - p0), "%s · доріжка субтитрів" % label)
            lib["add_subs"](mp, tr.get("srt"), tl)
        try:
            tl.AddMarker(0, "Blue", "Svit Subs", "V1 порожня (чорний кадр) — став сюди відео під субтитри", 1)
        except Exception:
            pass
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
    env = dict(os.environ)
    for k in ("PYTHONHOME", "PYTHONPATH", "PYTHONEXECUTABLE", "__PYVENV_LAUNCHER__"):
        env.pop(k, None)
    log = open(str(sess.dir / "ui.log"), "w")
    proc = subprocess.Popen([str(PY), str(UI), "--session", str(sess.dir)], stdout=log, stderr=subprocess.STDOUT,
                            env=env)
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
