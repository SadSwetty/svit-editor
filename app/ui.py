"""
Svit Editor — вікно програми.

Запускається з DaVinci (Workspace → Scripts → Svit Editor) з параметром --session <папка>.
Через цю папку вікно обмінюється командами з DaVinci: оновити список кліпів, зібрати таймлайн.
"""
import argparse
import base64
import io
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import plat  # noqa: E402
import svlog  # noqa: E402
svlog.setup((HERE / "VERSION").read_text().strip() if (HERE / "VERSION").exists() else "dev")
svlog.ssl_fix()
import engine  # noqa: E402
import textfx  # noqa: E402
import music  # noqa: E402
# куди «Надіслати журнал розробнику» кладе архіви: скрипт Google Apps Script розробника → папка на його Диску.
# Посилання вміє лише прийняти файл у ту папку; читати чужі файли через нього не можна.
LOG_SINK_URL = ("https://script.google.com/macros/s/"
                "AKfycbyAe5TTVZMf3HV-H5vdI_-O-7BwBgazSeR-Oxb9iSU9OAQmZ9sxTrhNWfzG27cL367A/exec")
LOG_SINK_SECRET = "tOrLb6mc6XTasRuBLqR4f--B"


def _post_follow(url, data, timeout=180):
    """POST у Google Apps Script так, як це робить браузер: сам POST, потім GET за переадресацією
    (script.googleusercontent.com) — зі звичайним User-Agent. Помилку пишемо з адресою й початком відповіді."""
    import urllib.error
    import urllib.request
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) SvitEditor"

    class NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    op = urllib.request.build_opener(NoRedir)
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "text/plain;charset=utf-8", "User-Agent": ua})
    for hop in range(6):
        try:
            with op.open(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
            if loc:
                svlog.trace("Надіслати журнал: %s → %d → %s" % (req.full_url[:80], e.code, loc[:120]))
                req = urllib.request.Request(loc, method="GET", headers={"User-Agent": ua})
                continue
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            import re as _re
            title = _re.search(r"<title>(.*?)</title>", body, _re.S)
            msg = "HTTP %d від %s%s" % (e.code, req.full_url.split("/")[2],
                                       (": " + title.group(1).strip()[:120]) if title else "")
            svlog.log("Надіслати журнал: %s; відповідь: %s" % (msg, _re.sub(r"\s+", " ", body)[:600]))
            raise RuntimeError(msg)
    raise RuntimeError("забагато переадресацій")


def _code_file(m):
    for v in vars(m).values():
        if callable(v) and getattr(v, "__module__", None) == m.__name__ and hasattr(v, "__code__"):
            return v.__code__.co_filename
    return m.__file__


try:                                    # детальний журнал: виклики функцій Svit з аргументами й результатами
    _TR = {_code_file(engine): "engine", _code_file(textfx): "textfx", _code_file(music): "music",
           _code_file(plat): "plat", _code_file(sys.modules[__name__]): "ui"}
    svlog.start_tracer(_TR, {_code_file(sys.modules[__name__]): 400})
except Exception as _e:
    svlog.log("Детальний журнал не запустився: %r" % _e)

HOME = engine.HOME
SHOTS = HOME / "shots"
VERSION = (HERE / "VERSION").read_text().strip() if (HERE / "VERSION").exists() else "dev"


def clear_webkit_cache():
    """Після оновлення чистимо кеш вбудованого браузера macOS (лише кеш сторінок Python-вікон;
    налаштування Svit лежать у ~/.svit-editor і не зачіпаються)."""
    import shutil
    lib = Path.home() / "Library"
    for base in (lib / "Caches", lib / "WebKit"):
        try:
            for d in base.iterdir():
                n = d.name.lower()
                if d.is_dir() and ("python" in n or n.startswith("org.python")):
                    shutil.rmtree(d, ignore_errors=True)
                    svlog.log(f"webui: очищено кеш {d}")
        except Exception:
            pass


def soundtrack_list(st):
    """Треки саундтреку з налаштувань вікна: основний + додаткові. Режим вмикається, коли є кілька треків
    (або увімкнено «Саундтрек влогу» з одним треком)."""
    mu = st.get("music") or {}
    items = ([mu] if mu.get("path") else []) + [x for x in (st.get("music_more") or []) if isinstance(x, dict)]
    out, seen = [], set()
    for x in items:
        p = str(x.get("path") or "")
        if not p or p in seen or not Path(p).exists():
            continue
        seen.add(p)
        out.append({"id": len(out) + 1, "path": p, "name": x.get("name") or Path(p).name})
    if len(out) >= 2 or (out and st.get("music_multi")):
        return out[:12]
    return []


def web_root():
    """Інтерфейс відкриваємо з окремої теки для кожної версії: вбудований браузер macOS кешує сторінку
    за адресою, і після оновлення інакше показував би старий інтерфейс (без нових вкладок)."""
    import shutil
    src = HERE / "web"
    if VERSION == "dev":
        return src
    dst = HOME / "webui" / VERSION
    try:
        if not (dst / "index.html").exists():
            # старі версії прибираємо, але попередню лишаємо: під час оновлення старе вікно ще може її віддавати
            olds = sorted([d for d in (HOME / "webui").glob("*") if d.is_dir()], key=lambda d: d.stat().st_mtime)
            for d in olds[:-1]:
                shutil.rmtree(d, ignore_errors=True)
            shutil.copytree(src, dst)
            clear_webkit_cache()
        return dst
    except Exception as e:
        svlog.log(f"webui: {e!r} — відкриваю інтерфейс напряму")
        return src
UPDATE_REPO = "SadSwetty/svit-editor"   # GitHub: власник/репозиторій, звідки брати оновлення
RESTART_CODE = 75
BRIDGE_REV = 52        # має збігатися з BRIDGE_REV у resolve/Svit Editor.py
URLS = {"keys": "https://platform.claude.com/settings/keys",
        "billing": "https://platform.claude.com/settings/billing",
        "usage": "https://platform.claude.com/usage"}
FORMAT_LABELS = {"9:16": "9:16 — вертикальне (TikTok, Reels, Shorts)", "4:5": "4:5 — пост Instagram",
                 "1:1": "1:1 — квадрат", "4:3": "4:3 — класичне", "16:9": "16:9 — горизонтальне (YouTube)",
                 "src": "як у джерела"}
LAYOUT_LABELS = {"one": "усе на одному таймлайні, ролики підряд",
                 "separate": "кожне відео на окремому таймлайні"}
LENGTHS = ["на твій розсуд, з урахуванням запиту", "до 15 секунд", "15–30 секунд",
           "30–60 секунд", "1–3 хвилини", "3–10 хвилин"]


# ======================================================================= міст з DaVinci

class Bridge:
    def __init__(self, session):
        self.dir = Path(session) if session else None
        self.n = 0

    @property
    def ok(self):
        return bool(self.dir and (self.dir / "sources.json").exists())

    def stale(self):
        """DaVinci-частина стара (запущена до оновлення) — у ній немає нових ефектів."""
        if not self.dir:
            return False
        try:
            info = json.loads((self.dir / "bridge.json").read_text(encoding="utf-8"))
            return int(info.get("rev", 0)) < BRIDGE_REV
        except Exception:
            return True

    def sources(self):
        try:
            return json.loads((self.dir / "sources.json").read_text(encoding="utf-8"))
        except Exception:
            return {}

    def send(self, cmd, payload=None, timeout=30, on_status=None, cancel=None):
        if not self.dir:
            raise RuntimeError("Svit Editor відкритий не з DaVinci.")
        self.n += 1
        cid = f"{int(time.time() * 1000)}_{self.n}"
        (self.dir / "cmd").mkdir(exist_ok=True)
        (self.dir / "resp").mkdir(exist_ok=True)
        tmp = self.dir / "cmd" / f".{cid}.tmp"
        tmp.write_text(json.dumps({"id": cid, "cmd": cmd, "data": payload}, ensure_ascii=False),
                       encoding="utf-8")
        tmp.replace(self.dir / "cmd" / f"{cid}.json")
        if timeout == 0:
            return None
        resp = self.dir / "resp" / f"{cid}.json"
        status = self.dir / "status.json"
        t0, last = time.time(), None
        while time.time() - t0 < timeout:
            if resp.exists():
                time.sleep(0.05)
                return json.loads(resp.read_text(encoding="utf-8"))
            if on_status and status.exists():
                try:
                    st = status.read_text(encoding="utf-8")
                    if st != last:
                        last = st
                        on_status(json.loads(st))
                except Exception:
                    pass
            time.sleep(0.2)
        raise RuntimeError("DaVinci не відповідає. Перевір, що DaVinci відкритий, і спробуй ще раз.")


# ======================================================================= API для сторінки

def thumb_of(path):
    from PIL import Image
    img = Image.open(path)
    img.thumbnail((140, 140))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def vlabel(v):
    """Номер, який бачить людина. Технічна нумерація (для оновлень) пішла з 3.0, а для людей
    це перший реліз — 1.0: 3.0 → 1.0, 3.0.1 → 1.0.1, 3.1 → 1.1. Старі 2.x показуються як є."""
    import re
    v = str(v)
    m = re.match(r"^(\d+)(.*)$", v)
    if m and int(m.group(1)) >= 3:
        return f"{int(m.group(1)) - 2}{m.group(2)}"
    return v


def vtuple(v):
    """'2.4-alpha1' < '2.4-alpha2' < '2.4' < '2.4.1': тестові версії йдуть перед релізом з тим самим номером,
    а між собою — за номером alpha/beta/rc."""
    import re
    v = str(v).lower().lstrip("v")
    m = re.search(r"(alpha|beta|rc)\s*(\d*)", v)
    core = v.split("-")[0].split(" ")[0]
    out = []
    for part in core.split("."):
        num = "".join(ch for ch in part if ch.isdigit())
        out.append(int(num) if num else 0)
    while len(out) < 3:
        out.append(0)
    if m:
        stage = {"alpha": 0, "beta": 1, "rc": 2}[m.group(1)]
        return tuple(out[:3]) + (0, stage, int(m.group(2) or 0))
    return tuple(out[:3]) + (1, 0, 0)


def friendly_error(e):
    svlog.log(f"помилка: {e!r}")
    name, text = type(e).__name__, str(e)
    if "Authentication" in name or "401" in text:
        return "Ключ Claude не підходить. Зміни його в налаштуваннях (шестерня вгорі)."
    if "credit balance" in text.lower() or "billing" in text.lower():
        return "На балансі Claude закінчились кошти. Поповни баланс і спробуй ще раз."
    if "RateLimit" in name or "429" in text:
        return "Забагато запитів до Claude. Зачекай хвилину і спробуй ще раз."
    if "Overloaded" in name or "529" in text:
        return "Claude зараз перевантажений. Спробуй за кілька хвилин."
    if "Connection" in name or "timed out" in text.lower():
        return "Немає з'єднання з інтернетом."
    if getattr(e, "errno", None) == 13 or "Permission denied" in text or "PermissionError" in name:
        fn = getattr(e, "filename", None) or getattr(e, "path", None) or ""
        import ntpath
        nm = ntpath.basename(str(fn)) if fn else "відео"
        dv = ntpath.splitdrive(str(fn))[0] if fn else ""
        drv = dv + " " if dv else ""
        return ("Windows не дає прочитати «%s» на диску %s— файл зайнятий іншою програмою, ще не скачався "
                "з хмари або диск відключився. Перевір, що диск підключений і файл відкривається, "
                "або скопіюй папку на диск C: і спробуй ще раз." % (nm, drv))
    return text or name


class Api:
    def __init__(self, bridge):
        self.bridge = bridge
        self._window = None
        self.cancel_event = threading.Event()
        self._style_lock = threading.Lock()
        self._style_gen = 0
        self._style_pending = None
        self._style_need = {}
        self._style_thread = None
        self.worker = None
        self._last_push = 0.0
        self.restart_requested = False
        self.last = None   # (папка роботи, кліпи, налаштування) — для правок

    # ---- стан
    def _cleanup_after_update(self):
        """Один раз на кожну нову версію: прибрати старі середовища, залишки оновлень і непотрібні моделі."""
        try:
            import acache
            acache.prune()
        except Exception:       # noqa: BLE001
            pass
        try:
            cfg = engine.load_cfg()
            if cfg.get("cleaned_version") == VERSION:
                return
            import cleanup
            total, items = cleanup.run(vlabel(VERSION), svlog.log, engine.UALIGN_DIR.name)
            cfg = engine.load_cfg()
            cfg["cleaned_version"] = VERSION
            engine.save_cfg(cfg)
            if total > 20 * 1048576:
                time.sleep(3)
                self._js("toast", "Прибрав старі файли попередніх версій: звільнено %.1f ГБ" % (total / 1073741824)
                         if total > 1073741824 else "Прибрав старі файли попередніх версій: звільнено %d МБ"
                         % (total // 1048576))
        except Exception as e:      # noqa: BLE001
            svlog.log("Прибирання після оновлення: %r" % (e,))

    def init(self):
        if not getattr(self, "_cleanup_started", False):
            self._cleanup_started = True
            threading.Thread(target=self._cleanup_after_update, daemon=True).start()
        cfg = engine.load_cfg()
        key = cfg.get("api_key", "")
        shots = []
        for p in cfg.get("shots", []):
            try:
                if Path(p).exists():
                    shots.append({"path": p, "thumb": thumb_of(p)})
            except Exception:
                pass
        return {"settings": cfg.get("settings", {}), "has_key": bool(key), "key_tail": key[-4:] if key else "",
                "spend": cfg.get("spend", {}).get(time.strftime("%Y-%m"), 0.0), "version": vlabel(VERSION),
                "bridge": self.bridge.ok, "sources": self.bridge.sources() if self.bridge.ok else {},
                "shots": shots, "on_top": cfg.get("on_top", True), "rate": engine.TOKENS_PER_USD,
                "refs": self.list_refs(), "whatsnew": self._whatsnew(cfg)}

    @staticmethod
    def _dur_sec(st):
        m = str(st.get("dur_mode") or "auto")
        return int(st.get("dur_custom") or 20) if m == "custom" else (int(m) if m in ("15", "30", "60") else 0)

    @staticmethod
    def _dur_text(st):
        m = str(st.get("dur_mode") or "auto")
        n = int(st.get("dur_custom") or 20) if m == "custom" else (int(m) if m in ("15", "30", "60") else 0)
        if n:
            return f"рівно {n} секунд кожне (допуск ±1 с) — це жорстка вимога автора"
        return LENGTHS[int(st.get("len") or 0)]

    @staticmethod
    def _whatsnew(cfg):
        """Перший запуск нової версії — показуємо, що змінилось (текст лежить поруч із програмою)."""
        seen = cfg.get("seen_version")
        if seen == VERSION:
            return None
        cfg["seen_version"] = VERSION
        engine.save_cfg(cfg)
        if not seen:                  # найперший запуск — для цього є вітальне вікно
            return None
        try:
            return (Path(__file__).parent / "whatsnew.md").read_text(encoding="utf-8").strip()[:4000] or None
        except Exception:
            return None

    def save_settings(self, st):
        cfg = engine.load_cfg()
        cfg["settings"] = st
        engine.save_cfg(cfg)
        return True

    def estimate(self, st, total_sec, n_sources, n_shots, n_refs=0):
        s = dict(st)
        s["num_videos_n"] = int(st.get("num") or 0) or None
        return engine.estimate(float(total_sec or 0), int(n_sources or 0), s, int(n_shots or 0), int(n_refs or 0))

    def refresh_sources(self, mode):
        try:
            r = self.bridge.send("refresh", {"mode": mode}, timeout=20)
            items = r.get("sources", []) if r else []
            if items:
                mem = getattr(self, "_mem_items", {})
                mem[mode] = items
                self._mem_items = mem
            return items
        except Exception:
            return None

    # ---- скріни
    def _store_shot(self, data, name):
        SHOTS.mkdir(parents=True, exist_ok=True)
        dst = SHOTS / f"{int(time.time() * 1000)}_{Path(name).stem[:40]}.jpg"
        dst.write_bytes(engine.image_bytes(data))
        cfg = engine.load_cfg()
        cfg["shots"] = cfg.get("shots", []) + [str(dst)]
        engine.save_cfg(cfg)
        return {"path": str(dst), "thumb": thumb_of(dst)}

    def pick_screenshots(self):
        import webview
        files = self._window.create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=True,
            file_types=("Зображення (*.png;*.jpg;*.jpeg;*.webp)", "Усі файли (*.*)"))
        out = []
        for f in files or []:
            try:
                out.append(self._store_shot(Path(f).read_bytes(), Path(f).name))
            except Exception:
                pass
        return out

    def add_dropped(self, name, data_url):
        try:
            data = base64.b64decode(data_url.split(",", 1)[1])
            return self._store_shot(data, name)
        except Exception:
            return None

    def set_shots(self, paths):
        cfg = engine.load_cfg()
        cfg["shots"] = list(paths)
        engine.save_cfg(cfg)
        return True

    # ---- ключ
    def check_key(self, key):
        try:
            import anthropic
            anthropic.Anthropic(api_key=key).models.list(limit=1)
        except Exception as e:
            return {"ok": False, "msg": friendly_error(e)}
        cfg = engine.load_cfg()
        cfg["api_key"] = key
        engine.save_cfg(cfg)
        return {"ok": True}

    # ---- перетягування кліпів
    VIDEO_EXT = {".mov", ".mp4", ".m4v", ".mxf", ".avi", ".mkv", ".mts", ".m2ts", ".webm", ".3gp"}

    def on_drop(self, e):
        """Подія drop від pywebview: тут є повні шляхи файлів (з DaVinci або Finder)."""
        try:
            files = (e.get("dataTransfer") or {}).get("files") or []
            try:
                target = self._window.evaluate_js("SV.takeDropTarget()") or "material"
            except Exception:
                target = "material"
            paths, audio = [], []
            for f in files:
                p = f.get("pywebviewFullPath")
                if not p:
                    continue
                pp = Path(p)
                if target == "refs" and pp.suffix.lower() in self.VIDEO_EXT:
                    self._js("refAdded", self.add_ref_path(str(pp)))
                    continue
                if pp.suffix.lower() in music.AUDIO_EXT:
                    audio.append(str(pp))
                    continue
                if pp.is_dir():
                    paths += [str(x) for x in sorted(pp.rglob("*"))
                              if x.suffix.lower() in self.VIDEO_EXT and not x.name.startswith(".")]
                elif pp.suffix.lower() in self.VIDEO_EXT:
                    paths.append(str(pp))
            if audio:
                # треки читаємо у фоні: обробник перетягування має повернутись одразу, інакше вікно завмирає
                threading.Thread(target=self._drop_audio, args=(audio,), daemon=True).start()
            if not paths:
                return
            self._js("droppedStart", len(paths))
            r = self.bridge.send("add_paths", {"paths": paths}, timeout=120)
            self._js("dropped", (r or {}).get("sources", []))
        except Exception as ex:
            self._js("droppedFail", friendly_error(ex))

    def _drop_audio(self, audio):
        try:
            # перший трек — основний (якщо його ще немає), решта — у саундтрек
            try:
                has = bool(self._window.evaluate_js("SV.hasMusic()"))
            except Exception:
                has = False
            if not has:
                first = audio.pop(0)
                self._js("musicLoading", Path(first).name)
                self._js("musicSet", self.set_music(first))
            more = [r for r in (self.track_info(p) for p in audio) if r]
            if more:
                self._js("musicMore", more)
        except Exception as ex:
            svlog.log("Перетягнутий трек: " + repr(ex))

    # ---- референси
    def _refs(self):
        return engine.load_cfg().get("refs", [])

    def _save_refs(self, lst):
        cfg = engine.load_cfg()
        cfg["refs"] = lst
        engine.save_cfg(cfg)

    def ref_card(self, r):
        out = dict(r)
        if r.get("path"):
            try:
                fr = engine.grab_frames(r["path"], [1.0], lambda f: None, lambda: None)
                if fr:
                    out["thumb"] = "data:image/jpeg;base64," + base64.b64encode(fr[0][1]).decode()
            except Exception:
                pass
        return out

    def list_refs(self):
        return [self.ref_card(r) for r in self._refs()]

    def add_ref_link(self, text):
        import refs as _r
        urls = _r.URL_RE.findall(text or "")
        if not urls:
            return {"error": "Встав посилання на TikTok, Reels, Shorts або YouTube."}
        lst, added = self._refs(), []
        for u in urls:
            u = u.rstrip(").,;»\"'")
            if any(x.get("url") == u for x in lst):
                continue
            item = {"url": u, "label": _r.platform(u)}
            lst.append(item)
            added.append(item)
        self._save_refs(lst)
        return {"added": added}

    def add_ref_path(self, path):
        lst = self._refs()
        if not any(x.get("path") == path for x in lst):
            item = {"path": path, "label": Path(path).name}
            lst.append(item)
            self._save_refs(lst)
            return self.ref_card(item)
        return None

    def pick_ref_videos(self):
        import webview
        files = self._window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=True,
                                               file_types=("Відео (*.mp4;*.mov;*.m4v;*.webm;*.mkv)", "Усі файли (*.*)"))
        return [c for c in (self.add_ref_path(f) for f in (files or [])) if c]

    def remove_ref(self, i):
        lst = self._refs()
        if 0 <= int(i) < len(lst):
            lst.pop(int(i))
            self._save_refs(lst)
        return True

    # ---- музика
    def pick_path(self, kind="audio"):
        """Файл мікрофона / музики під голос або папка з перебивками для «Розмови»."""
        import webview
        if kind == "folder":
            fk = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
            res = self._window.create_file_dialog(fk)
        else:
            fk = getattr(getattr(webview, "FileDialog", None), "OPEN", None) or webview.OPEN_DIALOG
            res = self._window.create_file_dialog(
                fk, allow_multiple=False,
                file_types=("Аудіо й відео (" + ";".join("*" + e for e in sorted(set(music.AUDIO_EXT) | {".mp4", ".mov"}))
                            + ")", "Усі файли (*.*)"))
        self.silence()
        if not res:
            return None
        p = res[0] if isinstance(res, (list, tuple)) else res
        return {"path": str(p), "name": Path(p).name}

    def pick_music(self):
        import webview
        files = self._window.create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=False,
            file_types=("Аудіо (" + ";".join("*" + e for e in sorted(music.AUDIO_EXT)) + ")", "Усі файли (*.*)"))
        self.silence()
        if not files:
            return None
        self._js("musicLoading", Path(files[0]).name)
        return self.set_music(files[0])

    # ---- текст: шрифти й попередній перегляд (локально, без Claude)
    def list_fonts(self):
        try:
            return textfx.list_fonts()
        except Exception as e:
            svlog.log(f"Шрифти: {e!r}")
            return []

    def import_font(self):
        import webview
        files = self._window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                               file_types=("Шрифти (*.ttf;*.otf;*.ttc)", "Усі файли (*.*)"))
        if not files:
            return None
        try:
            path = textfx.import_font(files[0])
            return {"path": path, "fonts": textfx.list_fonts()}
        except Exception as e:
            return {"error": friendly_error(e)}

    def text_preview(self, style, fmt, sample="", bg_path=None, resolution=""):
        try:
            return textfx.preview(style or {}, sample, fmt or "9:16", resolution or "", bg_path)
        except Exception as e:
            svlog.log("Перегляд тексту: " + traceback.format_exc())
            return {"error": friendly_error(e)}

    def silence(self):
        """Закриває Quick Look, який macOS міг увімкнути у вікні вибору файлу (пробіл на пісні) —
        він грає весь трек і лишається жити в процесі Svit після закриття діалогу."""
        if sys.platform != "darwin":
            return None             # Quick Look є лише на Mac
        def _close():
            try:
                try:
                    from Quartz import QLPreviewPanel
                except Exception:
                    from QuickLookUI import QLPreviewPanel      # noqa
                if QLPreviewPanel.sharedPreviewPanelExists():
                    pn = QLPreviewPanel.sharedPreviewPanel()
                    try:
                        pn.setDataSource_(None)
                    except Exception:
                        pass
                    pn.orderOut_(None)
                    pn.close()
                    svlog.log("Quick Look закрито (грав трек після вибору файлу)")
            except Exception as e:
                svlog.log(f"silence: {e!r}")
        try:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(_close)
        except Exception:
            _close()
        return True

    def pick_music_more(self):
        """Додати ще треки до саундтреку (можна кілька файлів одразу)."""
        import webview
        files = self._window.create_file_dialog(
            webview.OPEN_DIALOG, allow_multiple=True,
            file_types=("Аудіо (" + ";".join("*" + e for e in sorted(music.AUDIO_EXT)) + ")", "Усі файли (*.*)"))
        self.silence()
        out = []
        for f in files or []:
            r = self.track_info(f)
            if r:
                out.append(r)
        return out

    def track_info(self, path):
        try:
            import av
            c = av.open(str(path))
            try:
                if not c.streams.audio:
                    return None
                d = float(c.duration or 0) / 1e6
            finally:
                c.close()
        except Exception:
            return None
        return {"path": str(path), "name": Path(path).name, "duration": round(d, 2)}

    def set_music(self, path):
        try:
            ov = music.overview(path)
        except Exception as e:
            return {"error": friendly_error(e)}
        return {"path": str(path), "name": Path(path).name, "duration": ov["duration"], "peaks": ov["peaks"]}

    def music_preview(self, path, start, end):
        try:
            return music.preview_wav(path, float(start), float(end))
        except Exception:
            return None

    def estimate_edit(self, span, full):
        if not self.last:
            return {"cost": 0}
        return engine.estimate_edit(self.last[0], float(span or 0), bool(full))

    def clear_dropped(self):
        try:
            self.bridge.send("clear_dropped", timeout=20)
        except Exception:
            pass
        return True

    def set_on_top(self, on):
        try:
            self._window.on_top = bool(on)
        except Exception:
            pass
        cfg = engine.load_cfg()
        cfg["on_top"] = bool(on)
        engine.save_cfg(cfg)
        return bool(on)

    # ---- різне
    def open_url(self, which):
        url = URLS.get(which, which)
        if isinstance(url, str) and url.startswith("https://"):
            webbrowser.open(url)

    def open_path(self, p):
        """Відкриває лише папки/файли самої програми і готові ролики — не довільні шляхи."""
        import subprocess
        if not p:
            return
        try:
            target = Path(p).expanduser().resolve()
            allowed = [HOME.resolve(), (plat.videos_dir() / "Svit Editor").resolve()]
            if not any(target == a or a in target.parents for a in allowed):
                svlog.log(f"open_path: відмовлено {target}")
                return
            if target.is_file() and target.suffix.lower() in plat.EXECUTABLE:
                target = target.parent          # виконувані файли не запускаємо — показуємо папку
            plat.open_path(target)
        except Exception as e:
            svlog.log(f"open_path: {e!r}")

    # ---- оновлення
    def check_update(self, beta=False):
        """Перевірка при запуску і за кнопкою в налаштуваннях. beta — показувати й тестові версії (alpha/beta)."""
        import urllib.request
        repo = engine.load_cfg().get("update_repo") or UPDATE_REPO
        try:
            req = urllib.request.Request(f"https://api.github.com/repos/{repo}/releases?per_page=15",
                                         headers={"User-Agent": "SvitEditor", "Accept": "application/vnd.github+json"})
            with urllib.request.urlopen(req, timeout=10) as r:
                rels = json.loads(r.read().decode("utf-8"))
        except Exception as e:
            if getattr(e, "code", None) == 404:
                return {"available": False, "current": vlabel(VERSION)}
            return {"available": False, "error": "Не вдалося перевірити оновлення. Перевір інтернет."}
        best = None
        for rel in rels if isinstance(rels, list) else []:
            if rel.get("draft") or (rel.get("prerelease") and not beta):
                continue
            tag = str(rel.get("tag_name", ""))
            if not tag[:1] in ("v", "V"):
                continue                      # напр. runtime-1 — це готове середовище, а не версія програми
            ver = tag.lstrip("vV")
            asset = pick_update_asset(rel.get("assets", []))
            if not ver or not asset:
                continue
            url = asset.get("browser_download_url", "")
            if not url.startswith(f"https://github.com/{repo}/releases/download/"):
                svlog.log(f"Оновлення: підозріле посилання на файл, ігнорую: {url}")
                continue
            if best is None or vtuple(ver) > vtuple(best[0]):
                best = (ver, rel, asset)
        if not best:
            return {"available": False, "current": vlabel(VERSION)}
        latest, rel, asset = best
        self._upd_offer = {"url": asset["browser_download_url"], "version": latest}
        return {"available": vtuple(latest) > vtuple(VERSION), "version": vlabel(latest), "current": vlabel(VERSION),
                "prerelease": bool(rel.get("prerelease")),
                "notes": (rel.get("body") or "").strip()[:2500], "url": asset["browser_download_url"],
                "size": asset.get("size", 0)}

    def install_update(self, url=None, version=None):
        """Встановлюємо лише те, що сама програма щойно знайшла на GitHub (посилання від сторінки ігнорується)."""
        offer = getattr(self, "_upd_offer", None)
        if not offer:
            return False
        threading.Thread(target=self._update, args=(offer["url"], offer["version"]), daemon=True).start()
        return True

    def _update(self, url, version):
        import subprocess
        import urllib.request
        import zipfile
        try:
            # щоразу нова папка: залишки минулої спроби (напр. файл, який тримає антивірус) не заважають
            import shutil
            base = HOME / "updates"
            for old in (base.glob("*") if base.exists() else []):
                shutil.rmtree(old, ignore_errors=True)
            upd = base / time.strftime("%Y%m%d-%H%M%S")
            upd.mkdir(parents=True, exist_ok=True)
            zpath = upd / "update.zip"
            req = urllib.request.Request(url, headers={"User-Agent": "SvitEditor"})
            with urllib.request.urlopen(req, timeout=30) as r, open(zpath, "wb") as f:
                total = int(r.headers.get("Content-Length") or 0)
                got = 0
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if total:
                        self._js("updProgress", 0.6 * got / total,
                                 f"Завантажую оновлення · {got // 1048576} з {max(1, total // 1048576)} МБ")
            self._js("updProgress", 0.62, "Розпаковую")
            with zipfile.ZipFile(zpath) as z:
                if plat.IS_WIN:
                    # .ps1 не розпаковуємо: Windows Defender іноді помилково блокує скрипти інсталятора,
                    # а для оновлення вони не потрібні — його ставить winupdate.py (чистий Python)
                    z.extractall(upd, [n for n in z.namelist() if not n.lower().endswith(".ps1")])
                else:
                    z.extractall(upd)
            pf = upd / "progress.txt"
            if plat.IS_WIN:
                w = next(upd.rglob("payload/app/winupdate.py"), None)
                if not w:
                    raise RuntimeError("Файл оновлення пошкоджений.")
                res = w.parent.parent.parent              # …/installer (у ній payload)
                cmd = [sys.executable, str(w), str(res), str(pf)]
            else:
                res = next(upd.glob("*.app/Contents/Resources"), None)
                if not res or not (res / "worker.sh").exists():
                    raise RuntimeError("Файл оновлення пошкоджений.")
                # підпис не обов'язковий: оновлення беруться лише з релізів SadSwetty/svit-editor на GitHub
                try:
                    import sigcheck
                    ok, why = sigcheck.check_app(res.parent.parent, version)
                    svlog.log(f"Підпис оновлення {version}: {'OK' if ok else why} (не обов'язковий)")
                except Exception:
                    pass
                cmd = ["/bin/bash", str(res / "worker.sh"), "install", str(res), str(pf)]
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=plat.NO_WINDOW)
            seen, result = 0, None
            while True:
                lines = pf.read_text(encoding="utf-8-sig").splitlines() if pf.exists() else []
                for ln in lines[seen:]:
                    f = ln.split("|")
                    if f[0] == "P":
                        self._js("updProgress", 0.62 + 0.38 * int(f[1]) / 100, "|".join(f[3:]))
                    elif f[0] in ("D", "E"):
                        result = f
                seen = len(lines)
                if proc.poll() is not None and result is None:
                    time.sleep(0.3)
                    if seen == len(pf.read_text(encoding="utf-8-sig").splitlines()):
                        break
                if result:
                    break
                time.sleep(0.3)
            if not result or result[0] == "E":
                raise RuntimeError(result[2] if result and len(result) > 2 else "Оновлення не встановилось.")
            self._js("updDone", vlabel(version))
        except Exception as e:
            self._js("updFail", friendly_error(e))

    def restart(self):
        self.restart_requested = True
        hard_exit(1.5, RESTART_CODE)
        try:
            self._window.destroy()
        except Exception:
            pass

    def quit(self):
        """Кнопка «Закрити»: повідомляємо DaVinci і гарантовано завершуємо процес
        (destroy() з потоку сторінки на macOS іноді підвисає, а фонові потоки тримають процес)."""
        svlog.log("Закриття вікна (кнопка)")
        self.cancel_event.set()
        try:
            self.bridge.send("quit", timeout=0)
        except Exception:
            pass
        hard_exit(0.6)
        try:
            self._window.destroy()
        except Exception:
            pass

    # ---- монтаж
    def ui_trace(self, lines):
        """Дії у вікні (кліки, зміни налаштувань, помилки сторінки) — у детальний журнал."""
        for ln in (lines or [])[:500]:
            svlog.trace("ВІКНО: %s" % str(ln)[:2000])
        return True

    def start(self, st):
        svlog.trace_reset()
        svlog.trace_block("НАЛАШТУВАННЯ МОНТАЖУ", json.dumps(st, ensure_ascii=False, indent=1, default=str), 40000)
        if self.worker and self.worker.is_alive():
            return {"ok": False}
        if getattr(self, "_text_busy", False):
            return {"ok": False, "error": "Зачекай кілька секунд — Svit ще оновлює текст у DaVinci. Потім натисни «Змонтувати» ще раз."}
        self.cancel_event.clear()
        self.worker = threading.Thread(target=self._run, args=(dict(st),), daemon=True)
        self.worker.start()
        return {"ok": True}

    def cancel(self):
        self.cancel_event.set()

    def _js(self, fn, *args):
        try:
            self._window.evaluate_js(f"SV.{fn}(" + ",".join(json.dumps(a, ensure_ascii=False) for a in args) + ")")
        except Exception:
            pass

    def _progress(self, stage, pct, msg, extra):
        now = time.time()
        if now - self._last_push < 0.15 and stage == getattr(self, "_last_stage", None):
            return
        self._last_push, self._last_stage = now, stage
        self._js("progress", stage, pct, msg, extra or {})

    def build_payload(self, result, sources, st, stamp):
        """Що йде в DaVinci-частину на збірку (окремо — для емулятора)."""
        return {"plan": result, "sources": sources, "format": st.get("format", "9:16"),
                                          "layout": st.get("layout", "one"),
                                          "auto_render": bool(st.get("auto_render")),
                                          "fps": st.get("fps", "src"), "stamp": stamp,
                                          "res": "4k" if st.get("res") == "4k" else "hd",
                                          "upscale": bool(st.get("upscale")),
                                          "denoise": st.get("denoise") if st.get("denoise") in ("low", "mid", "high") else "",
                                          "gap": engine.VIDEO_GAP,
                                          "fx_strength": float(st.get("fx_strength", 50)) / 100.0,
                                          "look_strength": float(st.get("look_strength", 60)) / 100.0,
                                          "tr_speed": float(st.get("tr_speed", 60)) / 100.0,
                                          "tone_strength": self._tone_strength(st),
                                          "adjust_fx": bool(st.get("adjust_fx")),
                                          "color_cuts": bool(st.get("color_cuts")),
                                          "color_group": bool(st.get("color_group", True)),
                                          "overlay": {
                                              "blur": (float(st.get("ov_blur_strength", 30)) / 100.0) if st.get("ov_blur") else 0,
                                              "halation": (float(st.get("ov_hal_strength", 40)) / 100.0) if st.get("ov_hal") else 0},
                                          "ghost": float(st.get("style_ghost", 100)) / 100.0,
                                          "grain": (float(st["style_grain"]) / 100.0)
                                          if st.get("style_grain") is not None else None,
                                          "version": result.get("version", 1)}

    def _build(self, result, report):
        out, sources, st, stamp = self.last
        report("build", 0.05, "Збираю таймлайн у DaVinci")

        def on_status(s):
            report("build", s.get("pct", 0.5), s.get("msg", "Збираю таймлайн у DaVinci"))
        resp = self.bridge.send("build", self.build_payload(result, sources, st, stamp),
                                timeout=900, on_status=on_status)
        if not resp or not resp.get("ok"):
            if resp and resp.get("details"):
                svlog.log("DaVinci повернув помилку:\n" + resp["details"])
            raise RuntimeError((resp or {}).get("error", "DaVinci не зміг зібрати таймлайн."))
        result["folder"] = resp.get("folder", "")
        if resp.get("text_note"):
            result["notes"] = (resp["text_note"] + " " + (result.get("notes") or "")).strip()
        result["timelines"] = resp.get("timelines") or []
        self._last_build = {"plan": result, "layout": st.get("layout", "one"), "timelines": result["timelines"],
                            "job": str(out),
                            "orig_looks": [v.get("look") for v in result.get("videos", [])]}
        self._save_build(self._last_build)
        result["style"] = self._style_from_settings(st, result)
        fu = resp.get("fusion") or {}
        n_fx = sum(1 for v in result.get("videos", []) for sg in v.get("segments", [])
                   if sg.get("fx") or sg.get("tr") or sg.get("zoom_end") or v.get("look"))
        result["fusion_line"] = (f"У DaVinci: шматків {fu.get('total', '?')}, з Fusion {fu.get('comps', fu.get('ok', 0))} "
                                 f"(за планом мало бути {n_fx}).")
        svlog.log(f"Збірка в DaVinci: Fusion успішно {fu.get('ok', 0)}, з помилками {fu.get('fail', 0)} "
                  f"{fu.get('errors') or ''}")
        if fu.get("fail"):
            note = (f"Увага: на {fu['fail']} шматках зуми/ефекти Fusion не вдалося зробити повністю "
                    f"(«{(fu.get('errors') or ['?'])[0][:90]}»). Натисни «Журнал» і надішли його Claude.")
            result["notes"] = (note + " " + (result.get("notes") or "")).strip()
            result["has_issue"] = True

    @staticmethod
    def _tone_strength(st):
        """Сила тону: повзунок автоконтрасту; вирівнювання експозиції без автоконтрасту — повністю."""
        if st.get("auto_tone", True):
            return float(st.get("auto_tone_strength", 70)) / 100.0
        return 1.0 if st.get("match_exposure") else 0

    # ---- «Вигляд» після монтажу: повзунки ефектів без нового монтажу
    @staticmethod
    def _style_from_settings(st, result):
        looks = sorted({v.get("look") for v in result.get("videos", []) if v.get("look")})
        look = int(st.get("look_strength", 60))
        grain = st.get("style_grain")
        if grain is None:            # як задумано фактурою — показуємо, скільки зерна вийшло
            m = 0.4 + 0.9 * look / 100.0
            grain_looks = ("vhs", "camcorder", "film8", "film16", "bwfilm", "lostwave")   # фактури із зерном
            grain = round(100 * min(1.0, 0.35 + 0.5 * m)) if any(l in grain_looks for l in looks) else 0
        return {"look": look, "fx": int(st.get("fx_strength", 50)),
                "speed": int(st.get("tr_speed", 60)),
                "tone": int(round(100 * (float(st.get("auto_tone_strength", 70)) / 100.0 if st.get("auto_tone", True)
                                         else (1.0 if st.get("match_exposure") else 0)))),
                "halation": int(st.get("ov_hal_strength", 40)) if st.get("ov_hal") else 0,
                "dreamy": int(st.get("ov_blur_strength", 30)) if st.get("ov_blur") else 0,
                "ghost": int(st.get("style_ghost", 100)), "grain": int(grain),
                "grain_auto": st.get("style_grain") is None, "looks": looks, "look_type": ""}

    # Зроблені монтажі пам'ятаємо на диску: «Мій таймлайн» на таймлайні Svit перебудовує його з зумами й переходами
    BUILDS = HOME / "builds.json"

    def _builds(self):
        try:
            return json.loads(self.BUILDS.read_text(encoding="utf-8"))
        except Exception:
            return []

    def _save_build(self, b):
        try:
            keep = [x for x in self._builds() if not set(x.get("timelines", [])) & set(b.get("timelines", []))]
            keep.append({k: b[k] for k in ("plan", "layout", "timelines", "orig_looks", "job") if k in b})
            self.BUILDS.write_text(json.dumps(keep[-12:], ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            svlog.log(f"builds.json: {e!r}")

    def _build_for(self, tl_name):
        for b in reversed(self._builds()):
            if tl_name in (b.get("timelines") or []):
                return b
        return None

    def retext(self, st):
        """«Оновити текст»: слова пісні й стиль — заново на готовий монтаж, без Claude (безкоштовно)."""
        try:
            if self.worker and self.worker.is_alive():
                return {"error": "Зачекай, поки закінчиться монтаж."}
            if not self.bridge.ok:
                return {"error": "Немає зв'язку з DaVinci — відкрий Svit Editor з DaVinci (Workspace → Scripts)."}
            if self.bridge.stale():
                return {"error": "Svit Editor оновився — закрий вікно і знову відкрий його з DaVinci (Workspace → Scripts)."}
            b = None
            info = self.bridge.send("timeline_info", {}, timeout=90) or {}
            if info.get("timeline"):
                b = self._build_for(info["timeline"])
            b = b or getattr(self, "_last_build", None)
            if not b:
                return {"error": "Спершу змонтуй відео — тоді текст можна міняти безкоштовно."}
            job_dir = b.get("job")
            if not job_dir and b is getattr(self, "_last_build", None) and self.last:
                job_dir = str(self.last[0])
            if not job_dir and (b.get("plan") or {}).get("captions"):
                job_dir = str(Path(b["plan"]["captions"]).parent)     # монтажі до 1.7.19: папка роботи — там, де підписи
            if not job_dir or not (Path(job_dir) / "job.json").exists():
                return {"error": "Цей монтаж зроблено старою версією — текст для нього оновити не вийде. "
                                 "Наступні монтажі вже можна буде оновлювати."}
            stx = dict(st or {})
            if stx.get("lyrics_upper") is not None:
                stx["lyrics_upper"] = bool(stx["lyrics_upper"])
            stx["lyrics_half"] = bool(stx.get("lyrics_half", True))
            stx["lyrics_punch"] = bool(stx.get("lyrics_punch", True))
            stx["text_dyn_color"] = bool(stx.get("text_dyn_color", False))
            res = engine.retext(job_dir, stx)
            self._text_busy = True
            try:
                resp = self.bridge.send("retext", {"plan": res, "layout": b.get("layout", "one"),
                                                   "timelines": b.get("timelines") or []}, timeout=300)
            finally:
                self._text_busy = False
            if not resp or not resp.get("ok"):
                return {"error": (resp or {}).get("error", "DaVinci не зміг оновити текст.")}
            return {"ok": True, "found": res.get("lyrics_found", 0), "timelines": resp.get("timelines", 0),
                    "note": resp.get("text_note", "")}
        except Exception as e:      # noqa: BLE001
            svlog.log(f"Оновити текст: {e!r}")
            return {"error": str(e)}

    def text_anim(self, p):
        """«Анімація тексту» після монтажу: нова анімація на титрах Text+ монтажу (без Claude)."""
        try:
            if not self.bridge.ok:
                return {"error": "Немає зв'язку з DaVinci — відкрий Svit Editor з DaVinci (Workspace → Scripts)."}
            if self.bridge.stale():
                return {"error": "Svit Editor оновився — закрий вікно і знову відкрий його з DaVinci (Workspace → Scripts)."}
            b = None
            info = self.bridge.send("timeline_info", {}, timeout=90) or {}
            if info.get("timeline"):
                b = self._build_for(info["timeline"])
            b = b or getattr(self, "_last_build", None)
            names = (b or {}).get("timelines") or ([info["timeline"]] if info.get("timeline") else [])
            anim = {"anim": str(p.get("anim") or "fade"), "anim_strength": float(p.get("anim_strength", 50)),
                    "anim_smooth": float(p.get("anim_smooth", 50)), "text_fx": str(p.get("text_fx") or "none"),
                    "text_fx_k": float(p.get("text_fx_k", 60))}
            self._text_busy = True
            try:
                resp = self.bridge.send("text_anim", {"timelines": names, "anim": anim}, timeout=300)
            finally:
                self._text_busy = False
            if not resp or not resp.get("ok"):
                return {"error": (resp or {}).get("error", "DaVinci не зміг змінити анімацію.")}
            return {"ok": True, "done": resp.get("done", 0), "fail": resp.get("fail", 0), "rest": resp.get("rest", 0),
                    "warn": resp.get("error", "")}
        except Exception as e:      # noqa: BLE001
            svlog.log(f"Анімація тексту: {e!r}")
            return {"error": str(e)}

    # Живе налаштування: кожна зміна повзунка ставиться в чергу; якщо DaVinci ще оновлює попередню —
    # її перериваємо (style_gen) і одразу беремо найсвіжішу. «Перебудова» не губиться, поки не завершиться.
    def restyle(self, p):
        p = dict(p or {})
        if self.worker and self.worker.is_alive():
            return {"ok": False}
        if not p.get("manual") and not getattr(self, "_last_build", None):
            return {"ok": False}
        with self._style_lock:
            self._style_gen += 1
            p["gen"] = "%d_%d" % (os.getpid(), self._style_gen)
            if p.get("mode") != "tune":
                self._style_need[bool(p.get("manual"))] = p.get("mode") or "rebuild"
            self._style_pending = p
            try:
                if self.bridge.dir:
                    (self.bridge.dir / "style_gen").write_text(p["gen"])
            except Exception:
                pass
            if not (self._style_thread and self._style_thread.is_alive()):
                self._style_thread = threading.Thread(target=self._style_loop, daemon=True)
                self._style_thread.start()
        return {"ok": True}

    def _style_loop(self):
        while True:
            with self._style_lock:
                p = self._style_pending
                self._style_pending = None
                if p is None:
                    return
                need = self._style_need.get(bool(p.get("manual")))
                if need:
                    p["mode"] = need
            resp = self._restyle(p)
            if resp and not resp.get("aborted"):
                with self._style_lock:
                    if self._style_need.get(bool(p.get("manual"))) == p["mode"]:
                        self._style_need.pop(bool(p.get("manual")), None)
                with self._style_lock:
                    last = self._style_pending is None
                if last:
                    self._js("restyleDone", resp)

    def _restyle(self, p):
        try:
            g = lambda k, d: max(0.0, float(p.get(k, d) if p.get(k) is not None else d)) / 100.0
            data = {"look_strength": max(0.1, g("look", 60)), "fx_strength": g("fx", 50),
                    "tr_speed": g("speed", 60), "tone_strength": g("tone", 0 if p.get("manual") else 70),
                    "overlay": {"blur": g("dreamy", 0), "halation": g("halation", 0)},
                    "ghost": g("ghost", 100), "grain": None if p.get("grain_auto") else g("grain", 0),
                    "mode": p.get("mode", "rebuild"), "gen": p.get("gen", "")}
            lt = p.get("look_type", "")
            lb = None
            if p.get("manual") and p.get("mode") != "clear":
                info = self.bridge.send("timeline_info", {}, timeout=15) or {}
                lb = self._build_for(info.get("timeline", "")) if info.get("timeline") else None
                if lb and (not info.get("adjust") or p.get("mode") == "fit"):
                    svlog.log(f"Мій таймлайн «{info['timeline']}» — це монтаж Svit: перебудовую з його планом")
                    data["only_timeline"] = info["timeline"]
                    data["grain"] = None if p.get("grain_auto", True) and p.get("grain", 0) == 0 else data["grain"]
                else:
                    lb = None
            if p.get("manual") and not lb:
                data["manual"] = True
                data["look_override"] = lt if lt in engine.LOOKS and float(p.get("look", 60)) > 0 else ""
            else:
                lb = lb or self._last_build
                data.update({"plan": lb["plan"], "layout": lb["layout"], "timelines": lb["timelines"]})
                if lt == "none" or float(p.get("look", 60)) <= 0:
                    data["look_override"] = ""
                elif lt in engine.LOOKS:
                    data["look_override"] = lt
                else:                       # «як у монтажі» — повертаємо фактури, які обрав Claude
                    for v, ol in zip(lb["plan"].get("videos", []), lb.get("orig_looks", [])):
                        v["look"] = ol
            svlog.log("Вигляд: " + json.dumps({k: v for k, v in data.items() if k != "plan"}, ensure_ascii=False))

            def on_status(s):
                self._js("restyleProgress", s.get("pct", 0.5), s.get("msg", ""))
            resp = self.bridge.send("restyle", data, timeout=900, on_status=on_status)
            if not resp or not resp.get("ok"):
                raise RuntimeError((resp or {}).get("error", "DaVinci не зміг оновити вигляд."))
            resp["manual"] = bool(p.get("manual"))
            if resp.get("aborted"):
                return resp
            # наступні правки словами збиратимуться вже з цим виглядом
            if self.last and not p.get("manual"):
                st = self.last[2]
                st.update({"look_strength": p.get("look"), "fx_strength": p.get("fx"), "tr_speed": p.get("speed"),
                           "auto_tone": float(p.get("tone", 0)) > 0, "auto_tone_strength": p.get("tone") or 70,
                           "ov_hal": float(p.get("halation", 0)) > 0, "ov_hal_strength": p.get("halation") or 40,
                           "ov_blur": float(p.get("dreamy", 0)) > 0, "ov_blur_strength": p.get("dreamy") or 30,
                           "style_ghost": p.get("ghost"),
                           "style_grain": None if p.get("grain_auto") else p.get("grain")})
            return resp
        except Exception as e:
            svlog.log("Вигляд: помилка " + traceback.format_exc())
            with self._style_lock:
                self._style_pending = None
                self._style_need.pop(bool(p.get("manual")), None)
            self._js("restyleFail", friendly_error(e))
            return None

    def copy_text(self, text):
        """Копіювання в буфер обміну системи (вбудоване вікно не має доступу до буфера)."""
        try:
            plat.copy_text(text)
            return True
        except Exception as e:
            svlog.log(f"copy_text: {e!r}")
            return False

    def copy_log(self):
        """Повний журнал (вікно + DaVinci) у буфер обміну."""
        try:
            rp = svlog.report("Журнал на прохання користувача", open_it=False)
            text = Path(rp).read_text(encoding="utf-8") if rp else ""
        except Exception as e:
            text = f"Журнал не зібрався: {e!r}"
        return self.copy_text(text)

    def textplus_status(self):
        try:
            return self.bridge.send("textplus_status", {}, timeout=20) or {"ok": False}
        except Exception as e:
            return {"ok": False, "error": friendly_error(e)}

    def timeline_info(self):
        try:
            r = self.bridge.send("timeline_info", {}, timeout=15) or {}
            r["svit"] = bool(r.get("timeline") and self._build_for(r["timeline"]))
            return r
        except Exception as e:
            return {"ok": False, "error": friendly_error(e)}

    def revise(self, text, rng=None):
        if not self.last or (self.worker and self.worker.is_alive()):
            return {"ok": False}
        self.cancel_event.clear()
        self.worker = threading.Thread(target=self._revise, args=(text, rng), daemon=True)
        self.worker.start()
        return {"ok": True}

    def _revise(self, text, rng=None):
        try:
            out = self.last[0]

            def report(stage, frac, msg, **extra):
                base = {"plan": 0.0, "build": 0.85}.get(stage, 0)
                span = {"plan": 0.85, "build": 0.15}.get(stage, 0.1)
                self._progress(stage, min(0.99, base + span * frac), msg, extra)
            result = engine.revise(out, text, lambda st, f, m, ex: report(st, f, m, **(ex or {})),
                                   self.cancel_event, rng)
            self._build(result, report)
            self._js("done", result)
        except engine.Cancelled:
            self._js("fail", "cancelled", "")
        except Exception as e:
            self._fail(e, "Правка монтажу", {"правка": text, "ділянка": rng})

    def _fail(self, e, what, extra=None):
        details = traceback.format_exc()
        svlog.log(f"ПОМИЛКА ({what}):\n{details}")
        ctx = {"дія": what}
        ctx.update(extra or {})
        rp = svlog.report(f"{what}: {friendly_error(e)}", str(e), details, ctx)
        self.last_report = str(rp) if rp else None
        self._js("fail", friendly_error(e), details)

    def open_log(self):
        """Кнопка «Журнал»: свіжий звіт з усіма журналами в текстовому редакторі."""
        rp = svlog.report("Журнал на прохання користувача", "", "", None)
        return str(rp) if rp else None

    def _logs_zip(self, dst, recent_only=False):
        """Архів журналів: звіт, журнали вікна й DaVinci (звичайні й детальні), налаштування без ключа API."""
        import zipfile
        rp = svlog.report("Журнал на прохання користувача", "", "", None, open_it=False)
        day = time.time() - 36 * 3600
        files = []
        for pat in ("ui_*.log*", "trace_*.log*", "davinci_*.log*", "davtrace_*.log*", "subs_*.log*"):
            fs = sorted(svlog.LOG_DIR.glob(pat), key=lambda q: q.stat().st_mtime)
            files += fs[-1:] if recent_only else ([f for f in fs[-6:] if f.stat().st_mtime >= day] or fs[-1:])
        with zipfile.ZipFile(str(dst), "w", zipfile.ZIP_DEFLATED) as z:
            # усе текстове — через redact: старі журнали на диску могли містити ключ API
            def put(path, arc):
                import gzip
                raw = Path(path).read_bytes()
                gz = str(path).endswith(".gz")
                txt = (gzip.decompress(raw) if gz else raw).decode("utf-8", "ignore")
                data = svlog.redact(txt).encode("utf-8")
                z.writestr(arc, gzip.compress(data) if gz else data)
            if rp:
                put(rp, "00_zvit.txt")
            for f in files:
                try:
                    put(f, "logs/" + f.name)
                except Exception:       # noqa: BLE001
                    pass
            fr = sorted(svlog.LOG_DIR.glob("frames_*"), key=lambda q: q.stat().st_mtime)
            if fr:                                  # кадри, які бачив Claude в останньому монтажі
                for f in sorted(fr[-1].glob("*.jpg"))[:60]:
                    z.write(str(f), "frames/" + f.name)
            try:
                st = json.loads((HOME / "config.json").read_text(encoding="utf-8"))
                for k in list(st):
                    if "key" in k.lower() or "token" in k.lower():
                        st.pop(k)
                z.writestr("settings_bez_kliucha.json", json.dumps(st, ensure_ascii=False, indent=1))
            except Exception:
                pass
        return len(files) + 1

    def save_logs(self):
        """«Завантажити журнал»: архів з усіма журналами — людина сама вибирає, куди зберегти."""
        import webview
        try:
            name = "Svit Editor журнал %s.zip" % time.strftime("%Y-%m-%d %H-%M")
            try:
                start = str(Path.home() / "Desktop")
                if not Path(start).exists():
                    start = str(Path.home())
                kind = getattr(getattr(webview, "FileDialog", None), "SAVE", None) or webview.SAVE_DIALOG
                res = self._window.create_file_dialog(kind, directory=start, save_filename=name,
                                                      file_types=("Архів (*.zip)",))
            except TypeError:
                res = self._window.create_file_dialog(webview.SAVE_DIALOG, save_filename=name)
            if not res:
                return {"cancel": True}
            dst = Path(res if isinstance(res, str) else res[0])
            if dst.suffix.lower() != ".zip":
                dst = dst.with_suffix(".zip")
            n = self._logs_zip(dst)
            svlog.log("Журнал збережено архівом: %s (%d файлів, %.1f МБ)" % (dst, n, dst.stat().st_size / 1e6))
            plat.reveal(dst)
            return {"ok": True, "path": str(dst)}
        except Exception as e:
            svlog.log("Архів журналу не зберігся: %r" % e)
            return {"error": str(e)}

    # ---------- «Аналіз»: статистика відео → правила для монтажу
    def _insights_text(self):
        try:
            import insights
            return insights.rules_text()
        except Exception:       # noqa: BLE001
            return ""

    def insights_get(self, p=None):
        import insights
        d = insights.load()
        return {"videos": d.get("videos", [])[-25:], "rules": d.get("rules", ""), "report": d.get("report", ""),
                "next_tests": d.get("next_tests", []), "updated": d.get("updated", 0), "count": len(d.get("videos", []))}

    def insights_run(self, p):
        import insights
        p = p or {}
        try:
            d = insights.analyze(p.get("images") or [], str(p.get("note") or "")[:1000],
                                 lambda m: self._js("insightsStatus", m))
            return {"ok": True, "videos": d.get("videos", [])[-25:], "rules": d.get("rules", ""),
                    "report": d.get("report", ""), "next_tests": d.get("next_tests", []), "cost": d.get("cost", 0),
                    "count": len(d.get("videos", []))}
        except Exception as e:      # noqa: BLE001
            svlog.log("Аналіз: %r" % (e,))
            m = str(e)
            if "credit balance" in m:
                m = "На балансі Claude закінчились гроші — поповни на platform.claude.com → Billing."
            return {"ok": False, "error": m[:400]}

    def insights_save(self, p):
        import insights
        d = insights.load()
        d["rules"] = str((p or {}).get("rules") or "")[:3000]
        insights.save(d)
        svlog.log("Аналіз: правила відредаговано вручну (%d симв.)" % len(d["rules"]))
        return True

    def insights_clear(self, p=None):
        import insights
        try:
            insights.STORE.unlink()
        except OSError:
            pass
        svlog.log("Аналіз: базу очищено")
        return True

    def subs_here(self, st=None):
        """«Субтитри під мої склейки»: відкритий таймлайн → короткі титри рівно під те, що звучить. $0."""
        import resub
        st = st or engine.load_cfg().get("settings") or {}
        try:
            now = self.bridge.send("timeline_now", {}, timeout=60) or {}
            if not now.get("ok"):
                return {"error": now.get("error") or "DaVinci не відповів"}
            out = HOME / "jobs" / ("resub_" + time.strftime("%Y%m%d_%H%M%S"))
            out.mkdir(parents=True, exist_ok=True)
            n = int(st.get("subs_words") or 3)
            items, rep = resub.build_items(now, st, out, n_words=max(1, min(6, n)))
            if not items:
                return {"error": rep}
            anim = {k: (st.get("text_style") or {}).get(k, d) for k, d in
                    (("anim", "fade"), ("anim_strength", 50), ("anim_smooth", 50), ("text_fx", "none"), ("text_fx_k", 60))}
            r = self.bridge.send("text_here", {"items": items, "anim": anim}, timeout=900) or {}
            if not r.get("ok"):
                return {"error": r.get("error") or "Не вдалося поставити титри"}
            return {"ok": True, "placed": r.get("placed"), "timeline": r.get("timeline"), "report": rep,
                    "note": r.get("text_note", "")}
        except Exception as e:      # noqa: BLE001
            svlog.log("Субтитри під склейки: " + traceback.format_exc())
            return {"error": friendly_error(e)}

    def assistant_ask(self, p):
        """Чат «AI-помічник»: питання про програму + хвіст журналу → коротка відповідь Claude."""
        import assistant
        p = p or {}
        try:
            st = (engine.load_cfg().get("settings") or {})
            return assistant.ask(p.get("history") or [], p.get("q") or "", st, vlabel(VERSION))
        except Exception as e:      # noqa: BLE001
            svlog.log("Помічник впав: %r" % (e,))
            return {"ok": False, "text": "Помічник зараз не відповідає. Якщо повториться — надішли журнал розробнику.",
                    "send_log": True}

    def send_logs(self, p):
        try:                            # у журнал — як автор правив монтажі (щоб розробник бачив)
            if self.bridge.ok:
                import edits
                # DaVinci може бути зайнятий (програє важкий таймлайн) — журнал не чекає на нього довше 6 с
                edits.learn(self.bridge, self._builds(), timeout=6)
        except Exception as e:      # noqa: BLE001
            svlog.log("Мої правки: %r" % (e,))
        return self._send_logs(p)

    def _send_logs(self, p):
        """«Надіслати журнал розробнику»: архів журналів — у папку «Svit Editor журнали» на Google Диску розробника
        (через його скрипт Google Apps Script). Ключ API в архів не потрапляє."""
        import base64
        import tempfile
        import urllib.request
        p = p or {}
        import re
        who = re.sub(r"[^\w .\-']+", "", str(p.get("who") or "").strip())[:40] or "без імені"
        note = str(p.get("note") or "").strip()[:4000]
        shots = []
        for u in (p.get("shots") or [])[:6]:       # скріншоти з Ctrl+V: «data:image/png;base64,…»
            try:
                head, b64 = str(u).split(",", 1)
                ext = "jpg" if "jpeg" in head else "png"
                shots.append((ext, base64.b64decode(b64)))
            except Exception:
                continue
        try:
            tmp = Path(tempfile.gettempdir()) / ("svit_send_%d.zip" % os.getpid())
            n = self._logs_zip(tmp)
            if shots:
                import zipfile
                with zipfile.ZipFile(tmp, "a", zipfile.ZIP_STORED) as z:
                    for i, (ext, raw_) in enumerate(shots, 1):
                        z.writestr("screenshots/skrin_%02d.%s" % (i, ext), raw_)
            if tmp.stat().st_size > 24 * 1024 * 1024:          # скрипт Google приймає до ~50 МБ (у base64 — більше)
                n = self._logs_zip(tmp, recent_only=True)
            raw = tmp.read_bytes()
            try:
                tmp.unlink()
            except Exception:
                pass
            name = "%s · %s · %s · %s.zip" % (who, time.strftime("%Y-%m-%d %H-%M"), plat.os_name().split()[0],
                                              vlabel(VERSION))
            body = json.dumps({"secret": LOG_SINK_SECRET, "name": name, "data": base64.b64encode(raw).decode("ascii"),
                               "note": "Від: %s\nВерсія: %s · %s\n\n%s" % (who, vlabel(VERSION), plat.os_name(), note)})
            t0 = time.time()
            ans = _post_follow(LOG_SINK_URL, body.encode("utf-8"))
            try:
                res = json.loads(ans)
            except Exception:
                res = {"ok": False, "error": "Google відповів не так, як чекали: " + ans[:200]}
            svlog.log("Надіслати журнал розробнику: %d файлів, %.1f МБ, %.0f с → %s" % (
                n, len(raw) / 1e6, time.time() - t0, res))
            if res.get("ok"):
                for i, (ext, raw_) in enumerate(shots, 1):     # і окремими картинками — видно одразу на Диску
                    try:
                        b2 = json.dumps({"secret": LOG_SINK_SECRET, "name": name[:-4] + " · скрін %d.%s" % (i, ext),
                                         "mime": "image/jpeg" if ext == "jpg" else "image/png",
                                         "data": base64.b64encode(raw_).decode("ascii"),
                                         "note": "Скріншот %d до журналу «%s»\n\n%s" % (i, name, note)})
                        svlog.log("Скріншот %d → %s" % (i, _post_follow(LOG_SINK_URL, b2.encode("utf-8"))[:120]))
                    except Exception as e:
                        svlog.log("Скріншот %d не надіслався: %r" % (i, e))
                return {"ok": True}
            return {"error": str(res.get("error") or "невідома помилка")}
        except Exception as e:
            svlog.log("Надіслати журнал розробнику не вдалося: %r" % e)
            return {"error": "Не вдалося надіслати: %s. Можна «Завантажити журнал» і передати файл вручну." % e}

    def reveal_log(self):
        """Правий клік на «Журнал роботи» → «Розташування файлу»: свіжий звіт, виділений у Провіднику / Finder."""
        rp = svlog.report("Журнал на прохання користувача", "", "", None, open_it=False)
        if rp:
            plat.reveal(rp)
            return str(rp)
        return None

    def open_logs_folder(self):
        svlog.open_folder()

    def dictate(self, b64, lang="uk", model="medium"):
        """Голосовий ввід: запис з мікрофона (webm з вікна) → текст. Розпізнавання на цьому компі, безкоштовно."""
        import tempfile
        try:
            data = base64.b64decode(b64 or "")
        except Exception:
            return {"error": "Запис не прочитався — спробуй ще раз"}
        if len(data) < 1500:
            return {"error": "Запис занадто короткий — тримай кнопку довше або говори ближче до мікрофона"}
        if model not in ("small", "medium", "large-v3", "large-v3-turbo"):
            model = "medium"
        t0 = time.time()
        fd, p = tempfile.mkstemp(suffix=".webm")
        try:
            os.write(fd, data)
            os.close(fd)
            tr = getattr(self, "_dict_tr", None)
            if tr is None or tr.model_name != model:
                engine.ensure_model(model, lambda f, m: None)
                tr = engine.Transcriber(model, lang or None)
                self._dict_tr = tr
            tr.language = lang or None
            segs, _ = tr.run(p, lambda f: None, lambda: None)
            text = " ".join(x.get("text", "") for x in segs).strip()
            svlog.log("Диктування: %d КБ запису → %d символів за %.1f с" % (len(data) // 1024, len(text), time.time() - t0))
            return {"text": text}
        except Exception as e:      # noqa: BLE001
            svlog.log("Диктування не вдалося: %r" % (e,))
            return {"error": "Не вдалося розпізнати голос: %s" % (e,)}
        finally:
            try:
                os.unlink(p)
            except Exception:
                pass

    def detect_kind(self, sources, track=""):
        """Тип матеріалу для рядка «Розпізнав: …» — безкоштовно, без Claude."""
        try:
            import kind
            srcs = [{"path": x.get("path"), "name": x.get("name"), "duration": x.get("duration"),
                     "offset": x.get("offset", 0)} for x in (sources or []) if isinstance(x, dict)]
            return kind.detect(srcs, track or None, log=svlog.log)
        except Exception as e:      # noqa: BLE001
            svlog.log("Тип матеріалу: %r" % (e,))
            return None

    def _apply_kind(self, st, sources):
        """«Авто» — тип, який Svit розпізнав сам; інакше — вибраний. Під тип вмикається потрібне."""
        import kind
        k = st.get("kind") or "auto"
        if k == "auto" and "kind" not in st and (st.get("talk_mode") or st.get("agent")):
            k = "talk" if st.get("talk_mode") else st.get("agent")     # налаштування до 1.7.75
        if k == "auto":
            mu = st.get("music") or {}
            tr = mu.get("path") if st.get("music_on") and mu.get("path") else None
            r = kind.detect(sources, tr, log=svlog.log)
            k = r["kind"]
            svlog.log("Тип монтажу (Авто): %s — %s" % (r["label"], r["line"]))
        else:
            svlog.log("Тип монтажу (вручну): %s" % kind.KINDS.get(k, k))
        return kind.apply(k, st)

    def make_job(self, st, sources):
        """Завдання для engine.Job з налаштувань вікна (окремо — щоб емулятор DaVinci збирав той самий монтаж)."""
        cfg = engine.load_cfg()
        fmt = st.get("format", "9:16")
        layout = st.get("layout", "one")
        job = {
            "prompt": st.get("prompt", ""),
            "screenshots": [p for p in cfg.get("shots", []) if Path(p).exists()],
            "refs": [r for r in cfg.get("refs", []) if r.get("url") or Path(r.get("path", "")).exists()],
            "sources": sources,
            "settings": {
                "num_videos": st.get("num") or "скільки вважаєш за потрібне за запитом",
                "video_length": self._dur_text(st),
                "target_sec": self._dur_sec(st),
                "format_label": FORMAT_LABELS.get(fmt, fmt),
                "layout": layout, "layout_label": LAYOUT_LABELS[layout],
                "subtitles": bool(st.get("subtitles")),
                # сюжет за змістом мови потребує розпізнавання слів
                "transcribe": bool(st.get("transcribe")) or bool(st.get("story_on")) or bool(st.get("subtitles")),
                "story_on": bool(st.get("story_on")),
                "story_arc": st.get("story_arc") if st.get("story_arc") in ("auto", "hook", "chrono", "themes", "qa") else "auto",
                "story_idea": str(st.get("story_idea") or "")[:2000],
                "story_weight": int(st.get("story_weight", 70)),
                "story_whole": bool(st.get("story_whole", True)),
                "story_voice": bool(st.get("story_voice", True)),
                "frames": bool(st.get("frames")), "language": st.get("language") or None,
                "whisper_model": "parakeet" if st.get("whisper_model") == "crisper" else st.get("whisper_model", "medium"),
                "model": st.get("model", "claude-sonnet-5-5"),
                "think_deep": bool(st.get("think_deep")),
                "pace": st.get("pace", "normal"),
                "zoom_crop": bool(st.get("zoom_crop", True)),
                "zoom_dynamic": bool(st.get("zoom_dynamic", True)),
                "zoom_strength": st.get("zoom_strength", 35),
                "fx_on": bool(st.get("fx_on", True)),
                "fx_allowed": [f for f in (st.get("fx_allowed") or []) if f in engine.FX_INFO],
                "tr_on": bool(st.get("tr_on", True)),
                "tr_allowed": [f for f in (st.get("tr_allowed") or []) if f in engine.TRANS_INFO],
                "abstract": int(st.get("abstract", 25)),
                "cinematic": bool(st.get("cinematic", False)),
                "cinematic_level": int(st.get("cinematic_level", 60)),
                "take_sync": bool(st.get("take_sync", True)),
                "lyrics": str(st.get("lyrics") or "")[:20000] if st.get("music_on") else "",
                "lyrics_upper": bool(st.get("lyrics_upper", False)),
                "lyrics_half": bool(st.get("lyrics_half", True)),
                "lyrics_punch": bool(st.get("lyrics_punch", True)),
                "text_dyn_color": bool(st.get("text_dyn_color", False)),
                "song_sync": bool(st.get("song_sync", True)),
                "lipsync": [str(x) for x in (st.get("lipsync") or [])][:50] if st.get("music_on") else [],
                "lip_auto": bool(st.get("lip_auto")) and bool(st.get("music_on")),
                "text_mode": st.get("text_mode") if st.get("text_mode") in ("srt", "img") else "svit",
                "text_style": {k: st.get("text_style", {}).get(k, d) for k, d in textfx.DEFAULT_STYLE.items()}
                if isinstance(st.get("text_style"), dict) else dict(textfx.DEFAULT_STYLE),
                "format": fmt,
                "res": "4k" if st.get("res") == "4k" else "hd",
                "ui_lang": "en" if st.get("ui_lang") == "en" else "uk",
                "auto_tone": bool(st.get("auto_tone", True)),
                "match_exposure": bool(st.get("match_exposure")),
                "look": st.get("look") if (st.get("look") in engine.LOOKS or st.get("look") == "auto") else "none",
                "talk_mode": bool(st.get("talk_mode", False)),
                "talk_tight": bool(st.get("talk_tight", True)),
                "talk_hook": bool(st.get("talk_hook", True)),
                "talk_punch": bool(st.get("talk_punch", True)),
                "talk_condense": int(st.get("talk_condense", 30) or 0),
                "talk_accent": bool(st.get("talk_accent", True)),
                "talk_pace": int(st.get("talk_pace", 30) if st.get("talk_pace") is not None else 30),
                "vocab": str(st.get("vocab") or "")[:400],
                "talk_emoji": False,     # Богдан: «давай без емодзі»
                "talk_align": bool(st.get("talk_align", True)),
                "talk_smooth": bool(st.get("talk_smooth", True)),
                "agent": st.get("agent") if st.get("agent") in engine.AGENTS else "",
                "talk_bleep": bool(st.get("talk_bleep", False)),
                "talk_bed": str(st.get("talk_bed") or "") if st.get("talk_bed_on", True) else "",
                "talk_bed_vol": float(st.get("talk_bed_vol", 35) or 35),
                "talk_broll": str(st.get("talk_broll") or "") if st.get("talk_broll_on", True) else "",
                "hook_detect": bool(st.get("hook_detect", True)),
                "hook_text": bool(st.get("hook_text", False)),
                "hook_variants": int(st.get("hook_variants") or 0) if int(st.get("hook_variants") or 0) in (2, 3) else 0,
                "insights": self._insights_text() if st.get("insights_on", True) else "",
                "edit_rules": str(st.get("_edit_rules") or "")[:2500],
            },
        }
        if job["settings"]["talk_mode"]:
            mp_ = str(st.get("talk_mic") or "").strip()
            if mp_ and Path(mp_).exists():
                job["mic_path"] = mp_
            elif st.get("music_on") and (st.get("music") or {}).get("path"):
                # «Розмова» + трек: це може бути окремий мікрофон (як «Спіч.mp3» 13.12) або справжня пісня.
                # Вирішує монтаж: шукає відео на записі; не знайде — монтує під трек, як раніше.
                job["mic_try"] = st["music"]["path"]
                job["settings_orig"] = {k: job["settings"].get(k) for k in
                                        ("tr_on", "fx_on", "look", "cinematic", "abstract", "transcribe")}
                job["settings_orig"]["lyrics"] = st.get("lyrics", "")
                svlog.log("Розмовне відео + трек «%s»: перевірю, чи це запис мікрофона до цих відео" % st["music"].get("name", ""))
        if job["settings"]["talk_mode"]:      # розмовне відео: монтаж за змістом, без «кліпових» прийомів
            job["settings"].update(transcribe=True, cut_bad=True, cinematic=False, abstract=0, tr_on=False,
                                   fx_on=False, look="none")
            svlog.log("Розмовне відео: увімкнено (за змістом, по порядку думки; без переходів, ефектів і cinematic)")
            try:        # на відеокарті NVIDIA найточніша модель розпізнавання майже нічого не коштує в часі
                if job["settings"].get("whisper_model") in ("small", "medium", None) and engine.cuda_ok():
                    job["settings"]["whisper_model"] = "large-v3"
                    svlog.log("Розмовне відео: розпізнавання — «Максимально точно» (large-v3) на відеокарті")
            except Exception:
                pass
        ag = job["settings"].get("agent")
        if ag and not job["settings"]["talk_mode"]:
            if ag in ("vlog", "trend"):
                job["settings"]["transcribe"] = True
            svlog.log("Агент: %s" % engine.AGENTS[ag][0])
        mu = st.get("music") or {}
        tl = soundtrack_list(st)
        if st.get("music_on") and tl:
            # саундтрек влогу: кілька треків, музика за сюжетом, переходи і притишення під голос
            job["soundtrack"] = {"tracks": tl, "use_all": bool(st.get("music_all")),
                                 "detect": bool(st.get("music_detect", True))}
            job["settings"]["transcribe"] = True
            job["settings"]["lyrics"] = ""
            job["settings"]["lipsync"] = []
            job["settings"]["lip_auto"] = False
        elif st.get("music_on") and mu.get("path") and Path(mu["path"]).exists():
            job["music"] = {"path": mu["path"], "start": float(mu.get("start", 0)),
                            "end": float(mu.get("end", 30))}
            job["video_length_orig"] = job["settings"]["video_length"]
            job["settings"]["video_length"] = f"рівно довжина фрагмента пісні ({float(mu.get('end', 30)) - float(mu.get('start', 0)):.0f} с)"
        return job

    def _run(self, st):
        try:
            svlog.log("Старт монтажу: " + json.dumps({k: v for k, v in st.items() if k != "prompt"},
                                                      ensure_ascii=False)[:2000])
            svlog.log("Запит: " + str(st.get("prompt", ""))[:1000])
            if self.bridge.stale():
                raise RuntimeError("Частина Svit Editor усередині DaVinci ще стара (була запущена до оновлення), "
                                   "тому зуми, ефекти й переходи не спрацюють. Закрий це вікно і запусти Svit Editor "
                                   "знову: Workspace → Scripts → Svit Editor.")
            mode = st.get("source_mode", "selected")
            r = self.bridge.send("refresh", {"mode": mode}, timeout=20)
            items = (r or {}).get("sources", [])
            mem = getattr(self, "_mem_items", {})
            if items:
                mem[mode] = items
            elif mem.get(mode):
                # після монтажу DaVinci знімає виділення в Media Pool — беремо ті кліпи, що й показані у вікні
                items = mem[mode]
                svlog.log(f"Виділення в Media Pool порожнє — беру попередній список ({len(items)} відео)")
            self._mem_items = mem
            if not items:
                raise RuntimeError("Не знайшов відео. Виділи кліпи в Media Pool і натисни «Оновити».")
            sources = []
            for i, it in enumerate(items, 1):
                sources.append({"id": i, "uid": it["uid"], "name": it["name"], "path": it["path"],
                                "duration": float(it["duration"]), "fps": it.get("fps", 25),
                                "resolution": it.get("resolution", ""),
                                # обрізаний кліп: беремо лише цю частину файлу
                                "offset": float(it.get("offset") or 0), "trimmed": bool(it.get("trimmed"))})
            st = self._apply_kind(st, sources)
            if (st.get("subtitles") or (st.get("music_on") and str(st.get("lyrics") or "").strip())) \
                    and st.get("text_mode", "svit") not in ("srt", "img"):
                # у проєкті немає титру Text+ (новий проєкт) — малюємо текст картинками в тому ж стилі, а не
                # падаємо на голу доріжку субтитрів
                try:
                    tp = self.bridge.send("textplus_status", {}, timeout=20) or {}
                    if tp.get("ok") and not tp.get("found"):
                        st = dict(st, text_mode="img")
                        svlog.log("Текст: у Media Pool цього проєкту немає Text+ — малюю титри картинками (той самий стиль)")
                        self._js("toast", "У цьому проєкті немає Text+ — текст буде картинками в твоєму стилі. "
                                          "Щоб редагувати текст у DaVinci, перетягни Effects → Titles → Text+ у Media Pool")
                except Exception as e:      # noqa: BLE001
                    svlog.log("Перевірка Text+: %r" % (e,))
            if st.get("learn_edits", True):
                try:                    # як автор правив попередні монтажі — безкоштовно, до Claude
                    import edits
                    st = dict(st, _edit_rules=edits.learn(self.bridge, self._builds()))
                    sug = edits.load().get("suggest") or {}
                    if sug.get("color_cuts") and not st.get("color_cuts") and not st.get("color_cuts_declined"):
                        st["color_cuts"] = True         # те, що автор щоразу робить руками, Svit робить сам
                        svlog.log("Мої правки → налаштування: «Adjustment Clip на кожну склейку» увімкнено: " + sug["color_cuts"])
                        try:
                            cfg = engine.load_cfg(); cfg.setdefault("settings", {})["color_cuts"] = True; engine.save_cfg(cfg)
                        except Exception:       # noqa: BLE001
                            pass
                        self._js("learnedSetting", "color_cuts", True, "Увімкнув «Adjustment Clip на кожну склейку»: " + sug["color_cuts"])
                except Exception as e:      # noqa: BLE001
                    svlog.log("Мої правки: %r" % (e,))
            stamp = time.strftime("%Y%m%d_%H%M%S")
            out = HOME / "jobs" / stamp
            job = self.make_job(st, sources)
            out.mkdir(parents=True, exist_ok=True)
            (out / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")

            j = engine.Job(job, out, self._progress, self.cancel_event)
            result = j.run()
            self.last = (out, sources, st, stamp)
            self._build(result, j.report)
            self._js("done", result)
        except engine.Cancelled:
            self._js("fail", "cancelled", "")
        except Exception as e:
            safe = {k: v for k, v in st.items() if k not in ("api_key",)}
            self._fail(e, "Монтаж", {"налаштування": json.dumps(safe, ensure_ascii=False)[:3000]})


# ======================================================================= запуск

def pick_update_asset(assets):
    """Файл оновлення для цієї системи. Mac: легкий .zip з «update» у назві, інакше перший .zip
    (Windows-файли — .exe/.svpkg — старі Mac-версії не чіпають). Windows: .svpkg (теж zip)."""
    if plat.IS_WIN:
        return next((a for a in assets if a.get("name", "").lower().endswith(".svpkg")), None)
    zips = [a for a in assets if a.get("name", "").endswith(".zip") and "windows" not in a.get("name", "").lower()]
    return next((a for a in zips if "update" in a.get("name", "").lower()), zips[0] if zips else None)


def hard_exit(delay=0.6, code=0):
    """Завершити процес через delay секунд, навіть якщо щось тримає його."""
    import os
    t = threading.Timer(delay, lambda: os._exit(code))
    t.daemon = True
    t.start()


def bind_drop(window, api):
    try:
        from webview.dom import DOMEventHandler
        window.dom.document.events.dragover += DOMEventHandler(lambda e: None, True, False)
        window.dom.document.events.drop += DOMEventHandler(api.on_drop, True, False)
    except Exception as e:
        print("Перетягування недоступне:", e)


def wait_port_free(port=42001, limit=12.0):
    """Вбудований сервер інтерфейсу завжди на одному порту. Після оновлення старе вікно ще кілька секунд живе
    і тримає його — чекаємо, поки звільнить, інакше нове вікно відкриє сторінку зі старого процесу (404)."""
    import socket
    t0 = time.time()
    while time.time() - t0 < limit:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sk:
            sk.settimeout(0.3)
            busy = sk.connect_ex(("127.0.0.1", port)) == 0
        if not busy:
            if time.time() - t0 > 0.5:
                svlog.log(f"webui: порт {port} звільнився за {time.time() - t0:.1f} с")
            return
        time.sleep(0.4)
    svlog.log(f"webui: порт {port} досі зайнятий (відкрите інше вікно Svit?)")


def ensure_loaded(window, url):
    """Якщо сторінка не відкрилась (наприклад, під час оновлення ще жило старе вікно з тією самою адресою
    і віддало 404) — перевантажуємо інтерфейс, поки не з'явиться."""
    import threading

    def run():
        for k in range(8):
            time.sleep(2.0 if k else 3.0)
            try:
                ok = window.evaluate_js("(typeof SV !== 'undefined' && document.getElementById('tabs')) ? 1 : 0")
                if str(ok).strip() in ("1", "1.0", "True", "true"):
                    if k:
                        svlog.log(f"webui: інтерфейс відкрився (спроба {k + 1})")
                    return
            except Exception:
                pass
            svlog.log(f"webui: інтерфейс не відкрився, перевантажую ({k + 1})")
            try:
                if k % 2 == 0:
                    window.evaluate_js("location.reload()")
                elif url:
                    window.load_url(url)
            except Exception as e:
                svlog.log(f"webui: перевантаження не вдалось: {e!r}")
    threading.Thread(target=run, daemon=True).start()


def macos_polish(window, api=None):
    """Назва й іконка в Dock, темне оформлення, вікно поверх DaVinci."""
    if api is not None:
        bind_drop(window, api)
    ensure_loaded(window, getattr(window, "_svit_url", None) or "")
    try:
        from AppKit import NSApplication, NSImage, NSAppearance
        from PyObjCTools import AppHelper

        def apply():
            app = NSApplication.sharedApplication()
            try:   # готовий Python не є «додатком» macOS — явно робимо вікно звичайною програмою з фокусом
                app.setActivationPolicy_(0)   # NSApplicationActivationPolicyRegular
            except Exception:
                pass
            icon = HERE / "web" / "icon.png"
            if icon.exists():
                app.setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(icon)))
            app.setAppearance_(NSAppearance.appearanceNamed_("NSAppearanceNameDarkAqua"))
            app.activateIgnoringOtherApps_(True)
        AppHelper.callAfter(apply)
    except Exception:
        pass


def main():
    plat.app_id()
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default=None)
    args = ap.parse_args()

    try:
        from Foundation import NSBundle
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = "Svit Editor"
    except Exception:
        pass

    import webview
    api = Api(Bridge(args.session))
    wait_port_free()
    ui_url = str(web_root() / "index.html")
    win = webview.create_window("Svit Editor", url=ui_url, js_api=api,
                                width=780, height=920, min_size=(640, 640),
                                background_color="#111114", text_select=True,
                                on_top=bool(engine.load_cfg().get("on_top", True)))
    api._window = win
    try:
        win._svit_url = ui_url
    except Exception:
        pass

    def on_closed():
        if api.restart_requested:
            return
        svlog.log("Вікно закрито")
        try:
            api.cancel_event.set()
            api.bridge.send("quit", timeout=0)
        except Exception:
            pass
        hard_exit(1.0)
    win.events.closed += on_closed
    kw = {}
    if plat.IS_WIN:
        kw["storage_path"] = plat.webview_storage(VERSION)
    webview.start(macos_polish, (win, api), private_mode=False, **kw)
    if api.restart_requested:
        sys.exit(RESTART_CODE)
    import os
    os._exit(0)


if __name__ == "__main__":
    main()
