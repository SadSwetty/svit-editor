"""
Svit Subs — вікно субтитрів (запускається з DaVinci: Workspace → Scripts → Svit Subs).

Кидаєш довгі доріжки → Svit слухає їх на Маці, ділить текст на субтитри, показує перегляд під звук,
а DaVinci збирає таймлайн: звук, порожня V1 (чорний кадр) і доріжка субтитрів у Svit-стилі.
"""
import argparse
import json
import sys
import threading
import time
import traceback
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
import subs  # noqa: E402
import ui as editor_ui  # noqa: E402   (міст із DaVinci, тексти помилок, тека інтерфейсу)

HOME = engine.HOME
PROJECT = subs.CACHE / "project.json"
OUT_DIR = plat.videos_dir() / "Svit Subs"
PORT = 42011                  # інший порт, ніж у Svit Editor — обидва вікна можуть бути відкриті разом
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".mxf", ".mts", ".m2ts", ".webm", ".3gp", ".mpg", ".mpeg"}
MEDIA_EXT = music.AUDIO_EXT | VIDEO_EXT

DEFAULTS = {"format": "9:16", "fps": 30, "mode": "svit", "density": "line", "lang": "uk", "whisper": "medium",
            "kind": "speech", "source": "auto", "upper": False, "punct": "keep", "polish": False, "res": "hd",
            "model": "claude-sonnet-5-5", "follow": True}


class Api:
    def __init__(self, bridge):
        self.bridge = bridge
        self._window = None
        self.root = None
        self.cancel_event = threading.Event()
        self.busy = False
        self._rcache = {}
        self.proj = subs.load_project(PROJECT) or {"tracks": []}
        self.proj["tracks"] = [t for t in self.proj.get("tracks", []) if Path(t.get("path", "")).exists()]
        self._lock = threading.Lock()

    # ---- службове
    def _js(self, fn, *args):
        try:
            self._window.evaluate_js("SV.%s(%s)" % (fn, ",".join(json.dumps(a, ensure_ascii=False) for a in args)))
        except Exception:
            pass

    def _save(self):
        with self._lock:
            try:
                subs.save_project(PROJECT, self.proj)
            except Exception as e:
                svlog.log("subs: не зберіг проект: %r" % (e,))

    def _track(self, tid):
        for t in self.proj["tracks"]:
            if t["id"] == tid:
                return t
        raise RuntimeError("Доріжку не знайдено — додай її ще раз.")

    @staticmethod
    def _public(t):
        return {k: t.get(k) for k in ("id", "path", "name", "duration", "peaks", "cues", "lyrics", "ratio",
                                      "has_words", "audio", "polished", "update_tl", "no_audio")}

    # ---- стан
    def init(self):
        cfg = engine.load_cfg()
        st = dict(DEFAULTS, **(cfg.get("subs_settings") or {}))
        if not isinstance(st.get("text_style"), dict):
            # перший запуск: дизайн субтитрів беремо з налаштувань Svit Editor
            ed = (cfg.get("settings") or {}).get("text_style")
            st["text_style"] = dict(textfx.DEFAULT_STYLE, **(ed if isinstance(ed, dict) else {}))
        for t in self.proj["tracks"]:
            t["has_words"] = bool(t.get("words"))
        return {"settings": st, "has_key": bool(cfg.get("api_key")), "version": editor_ui.vlabel(editor_ui.VERSION),
                "bridge": self.bridge.ok, "tracks": [self._public(t) for t in self.proj["tracks"]],
                "rate": engine.TOKENS_PER_USD, "langs": subs.LANGS, "models": subs.MODELS,
                "ready": {m: engine.model_ready(m) for m in subs.MODELS}}

    def save_settings(self, st):
        cfg = engine.load_cfg()
        cfg["subs_settings"] = st
        engine.save_cfg(cfg)
        return True

    def list_fonts(self):
        try:
            return textfx.list_fonts()
        except Exception as e:
            svlog.log("Шрифти: %r" % (e,))
            return []

    def import_font(self):
        import webview
        files = self._window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False,
                                               file_types=("Шрифти (*.ttf;*.otf;*.ttc)", "Усі файли (*.*)"))
        if not files:
            return None
        try:
            return {"path": textfx.import_font(files[0]), "fonts": textfx.list_fonts()}
        except Exception as e:
            return {"error": editor_ui.friendly_error(e)}

    # ---- доріжки
    def pick_files(self):
        import webview
        exts = ";".join("*" + e for e in sorted(MEDIA_EXT))
        files = self._window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=True,
                                               file_types=("Звук і відео (%s)" % exts, "Усі файли (*.*)"))
        if files:
            self._add_async(list(files))
        return bool(files)

    def from_media_pool(self):
        try:
            r = self.bridge.send("media_audio", {}, timeout=20) or {}
        except Exception as e:
            return {"error": editor_ui.friendly_error(e)}
        paths = [x["path"] for x in r.get("items", [])]
        if not paths:
            return {"error": "У Media Pool не виділено жодного кліпу зі звуком. Виділи трек і натисни ще раз."}
        self._add_async(paths)
        return {"ok": True, "n": len(paths)}

    def on_drop(self, e):
        try:
            files = (e.get("dataTransfer") or {}).get("files") or []
            paths = []
            for f in files:
                p = f.get("pywebviewFullPath")
                if not p:
                    continue
                pp = Path(p)
                if pp.is_dir():
                    paths += [str(x) for x in sorted(pp.rglob("*")) if x.suffix.lower() in MEDIA_EXT
                              and not x.name.startswith(".")]
                elif pp.suffix.lower() in MEDIA_EXT:
                    paths.append(str(pp))
            if paths:
                self._add_async(paths)
            else:
                self._js("toast", "Це не звук і не відео")
        except Exception as ex:
            self._js("toast", editor_ui.friendly_error(ex))

    def _add_async(self, paths):
        threading.Thread(target=self._add, args=(paths,), daemon=True).start()

    def _add(self, paths):
        have = {t["path"] for t in self.proj["tracks"]}
        for p in paths:
            if p in have:
                continue
            tid = "t%d" % int(time.time() * 1000)
            self._js("trackLoading", tid, Path(p).name)
            try:
                info = subs.track_info(p)
                t = dict(info, id=tid, cues=[], words=[], lyrics="", ratio=None, polished=False)
                t["audio"] = subs.preview_audio(p, self.root / "cache") if self.root else None
                t["has_words"] = False
                self.proj["tracks"].append(t)
                have.add(p)
                self._save()
                self._js("trackAdded", self._public(t))
            except Exception as e:
                svlog.log("subs: не додав %s: %s" % (p, traceback.format_exc()))
                self._js("trackFail", tid, editor_ui.friendly_error(e))

    def remove_track(self, tid):
        self.proj["tracks"] = [t for t in self.proj["tracks"] if t["id"] != tid]
        self._save()
        return True

    def audio_url(self, tid, wav=False):
        """Копія звуку для програвача (після оновлення тека інтерфейсу нова — перекодовуємо).
        wav=True — програвач не зміг відкрити AAC, даємо WAV."""
        t = self._track(tid)
        try:
            if wav or not t.get("audio") or not (self.root / "cache" / t["audio"]).exists():
                t["audio"] = subs.preview_audio(t["path"], self.root / "cache", wav=wav)
                self._save()
            return "cache/" + t["audio"]
        except Exception as e:
            svlog.log("subs: звук для перегляду: %r" % (e,))
            return None

    # ---- субтитри, які вже є на таймлайні (інший комп, інший проект)
    def scan_timeline(self):
        if not self.bridge.ok:
            return {"found": False}
        try:
            r = self.bridge.send("scan", {}, timeout=60) or {}
        except Exception as e:
            return {"found": False, "error": editor_ui.friendly_error(e)}
        if r.get("found"):
            r["already"] = any(t.get("update_tl") == r.get("timeline") for t in self.proj["tracks"])
            self._scan = r
            r = {k: v for k, v in r.items() if k not in ("passport",)}
            r["n"] = len(r.pop("cues", []) or [])
        return r

    @staticmethod
    def _font_path(name):
        """Шрифт за назвою («Zvin Serif Bold»), як його бачить цей Мак; None — такого немає."""
        if not name:
            return None
        n = " ".join(str(name).split()).lower()
        fonts = textfx.list_fonts()
        for f in fonts:
            if f["name"].lower() == n:
                return f["path"]
        for f in fonts:
            if f["name"].lower().startswith(n) or n.startswith(f["name"].lower()):
                return f["path"]
        return None

    def adopt(self):
        """Продовжити з субтитрами з таймлайну: ті самі рядки, стиль і налаштування; збірка оновить цей таймлайн."""
        r = getattr(self, "_scan", None)
        if not r or not r.get("found"):
            return {"error": "На таймлайні не знайшов субтитрів. Відкрий потрібний таймлайн у DaVinci і натисни ще раз."}
        cfg = engine.load_cfg()
        st = dict(DEFAULTS, **(cfg.get("subs_settings") or {}))
        ts = dict(textfx.DEFAULT_STYLE, **(st.get("text_style") or {}))
        notes = []
        pp = r.get("passport") or {}
        cues = [{"start": float(c[0]), "end": float(c[1]), "text": str(c[2])} if isinstance(c, list) else
                {"start": float(c["start"]), "end": float(c["end"]), "text": str(c["text"])} for c in r.get("cues") or []]
        if pp:
            for k, v in (pp.get("settings") or {}).items():
                if k in DEFAULTS:
                    st[k] = v
            ts.update({k: v for k, v in (pp.get("text_style") or {}).items() if k in textfx.DEFAULT_STYLE and k != "font"})
            want = (pp.get("text_style") or {}).get("font_name")
        else:
            sty = r.get("style") or {}
            ts.update({k: v for k, v in sty.items() if k in textfx.DEFAULT_STYLE})
            want = sty.get("font_name")
            W, H = r.get("size") or [1080, 1920]
            ratio = W / float(H or 1)
            st["format"] = min(textfx.SIZES, key=lambda f: abs(textfx.SIZES[f][0] / float(textfx.SIZES[f][1]) - ratio))
            try:
                st["fps"] = int(round(float(r.get("fps") or 30)))
            except Exception:
                pass
            st["mode"] = "srt" if r.get("source") == "subtitles" else "svit"
            if r.get("source") == "subtitles":
                notes.append("Це звичайна доріжка субтитрів DaVinci — стилю в ній немає, тож вигляд узято з твоїх налаштувань.")
        if want:
            fp = self._font_path(want)
            ts["font"] = fp or ""
            if not fp:
                notes.append("Шрифту «%s» на цьому Маці немає — постав його (або імпортуй у «Вигляд тексту»), "
                             "поки що стоїть стандартний." % want.strip())
        st["text_style"] = ts
        cfg["subs_settings"] = st
        engine.save_cfg(cfg)
        # звук: шлях з таймлайну (після relink на цьому компі), або з паспорта, якщо файл є
        au = r.get("audio") or {}
        path = au.get("path") if au.get("exists") else ""
        if not path and pp.get("audio_path") and Path(pp["audio_path"]).exists():
            path = pp["audio_path"]
        name = pp.get("name") or au.get("name") or r.get("timeline") or "Субтитри"
        dur = max([c["end"] for c in cues] + [float(au.get("duration") or 0), float(pp.get("duration") or 0)])
        tid = "t%d" % int(time.time() * 1000)
        t = {"id": tid, "path": path, "name": name, "duration": dur, "peaks": [], "cues": cues, "words": [],
             "lyrics": pp.get("lyrics") or "", "ratio": None, "polished": bool(pp.get("polished")),
             "update_tl": r.get("timeline"), "no_audio": not path, "has_words": False}
        if path:
            try:
                info = subs.track_info(path)
                t.update(duration=max(dur, info["duration"]), peaks=info["peaks"])
                t["audio"] = subs.preview_audio(path, self.root / "cache")
            except Exception as e:
                svlog.log("subs: adopt звук: %r" % (e,))
        else:
            notes.append("Звукового файлу на цьому компі не знайшов — рядки й стиль правити можна, а щоб слухати "
                         "і розпізнавати заново, зроби Relink звуку в DaVinci й натисни «Взяти з таймлайну» ще раз.")
        self.proj["tracks"] = [x for x in self.proj["tracks"] if x.get("update_tl") != t["update_tl"]]
        self.proj["tracks"].insert(0, t)
        self._save()
        src = {"passport": "паспорт Svit Subs", "titles": "титри Text+", "subtitles": "доріжка субтитрів"}.get(r.get("source"))
        svlog.log("subs: продовжую з таймлайну «%s» (%s), субтитрів %d" % (r.get("timeline"), src, len(cues)))
        return {"track": self._public(t), "settings": st, "notes": notes, "source": src}

    # ---- текст
    def set_lyrics(self, tid, text):
        self._track(tid)["lyrics"] = str(text or "")[:60000]
        self._save()
        return True

    def recognize(self, tids, st):
        if self.busy:
            return {"error": "Зачекай — попередня робота ще йде."}
        self.busy = True
        self.cancel_event.clear()
        threading.Thread(target=self._recognize, args=(list(tids), dict(st)), daemon=True).start()
        return {"ok": True}

    def _check(self):
        if self.cancel_event.is_set():
            raise engine.Cancelled()

    def _recognize(self, tids, st):
        try:
            for tid in tids:
                t = self._track(tid)
                lyr = (t.get("lyrics") or "").strip() if st.get("source") == "lyrics" else ""
                kind = "song" if (lyr or st.get("kind") == "song") else "speech"

                def prog(f, m, _tid=tid):
                    self._js("recProgress", _tid, round(f, 3), m)
                prompt = " ".join(subs.lyric_lines(lyr))[:220] if lyr else ""
                words = subs.transcribe(t["path"], st.get("whisper", "medium"), st.get("lang") or None, kind, prompt,
                                        prog, self._check)
                t["words"] = words
                t["has_words"] = bool(words)
                t["polished"] = False
                self._make_cues(t, st)
                if st.get("polish") and not lyr and t["cues"]:
                    try:
                        cues, spent = subs.polish(words, t["cues"], st.get("density", "line"), st.get("format", "9:16"),
                                                  st.get("model", "claude-sonnet-5-5"),
                                                  lambda f, m, _tid=tid: self._js("recProgress", _tid, 0.98, m),
                                                  self._check)
                        if cues:
                            t["cues"], t["polished"] = cues, True
                    except engine.Cancelled:
                        raise
                    except Exception as e:
                        self._js("toast", "Claude не підправив текст: " + editor_ui.friendly_error(e))
                self._save()
                self._js("recDone", self._public(t))
        except engine.Cancelled:
            self._js("recCancelled")
        except Exception as e:
            svlog.log("subs: розпізнавання: " + traceback.format_exc())
            self._js("recFail", editor_ui.friendly_error(e))
        finally:
            self.busy = False

    def _make_cues(self, t, st):
        words = t.get("words") or []
        lyr = (t.get("lyrics") or "").strip() if st.get("source") == "lyrics" else ""
        if lyr:
            cues, ratio = subs.from_lyrics(lyr, words, t["duration"], st.get("density", "line"), st.get("format", "9:16"))
            t["ratio"] = round(ratio, 3)
        else:
            cues = subs.split_words(words, st.get("density", "line"), st.get("format", "9:16"))
            t["ratio"] = None
        t["cues"] = [{"start": c["start"], "end": c["end"], "text": c["text"], **({"w0": c["w0"], "w1": c["w1"]}
                                                                                   if "w0" in c else {})} for c in cues]

    def resplit(self, tid, st):
        """Нова щільність / свій текст — перебудувати субтитри з уже розпізнаних слів (миттєво, без токенів)."""
        t = self._track(tid)
        if not t.get("words"):
            return {"error": "Спершу розпізнай доріжку."}
        self._make_cues(t, st)
        t["polished"] = False
        self._save()
        return self._public(t)

    def polish_estimate(self, tid, model):
        try:
            t = self._track(tid)
            words = t.get("words") or []
            if not words:   # оцінка «наосліп»: ~2.3 слова на секунду мови
                words = [{"word": "слово"}] * int(t.get("duration", 0) * 2.3)
            return subs.polish_estimate(words, model or "claude-sonnet-5-5")
        except Exception:
            return {"usd": 0, "tokens": 0}

    def polish_now(self, tid, st):
        if self.busy:
            return {"error": "Зачекай — попередня робота ще йде."}
        t = self._track(tid)
        if not t.get("words"):
            return {"error": "Спершу розпізнай доріжку."}
        self.busy = True
        self.cancel_event.clear()

        def run():
            try:
                base = [c for c in t["cues"] if "w0" in c] or subs.split_words(t["words"], st.get("density", "line"),
                                                                             st.get("format", "9:16"))
                cues, spent = subs.polish(t["words"], base, st.get("density", "line"), st.get("format", "9:16"),
                                          st.get("model", "claude-sonnet-5-5"),
                                          lambda f, m: self._js("recProgress", tid, f, m), self._check)
                if cues:
                    t["cues"], t["polished"] = cues, True
                    self._save()
                self._js("recDone", self._public(t))
            except engine.Cancelled:
                self._js("recCancelled")
            except Exception as e:
                svlog.log("subs: Claude: " + traceback.format_exc())
                self._js("recFail", editor_ui.friendly_error(e))
            finally:
                self.busy = False
        threading.Thread(target=run, daemon=True).start()
        return {"ok": True}

    def save_cues(self, tid, cues):
        t = self._track(tid)
        clean = []
        for c in cues or []:
            try:
                s, e = float(c["start"]), float(c["end"])
            except Exception:
                continue
            txt = str(c.get("text") or "").strip()
            if txt and e > s:
                clean.append({"start": round(max(0.0, s), 3), "end": round(e, 3), "text": txt})
        t["cues"] = sorted(clean, key=lambda c: c["start"])
        self._save()
        return True

    def cancel(self):
        self.cancel_event.set()
        return True

    # ---- перегляд
    def render(self, text, style, fmt, height=520):
        key = json.dumps([text, style, fmt, int(height)], ensure_ascii=False, sort_keys=True)
        if key in self._rcache:
            return self._rcache[key]
        try:
            url = subs.render_cue(text, style or {}, fmt or "9:16", int(height))
        except Exception:
            svlog.log("subs: перегляд: " + traceback.format_exc())
            return None
        if len(self._rcache) > 400:
            self._rcache.clear()
        self._rcache[key] = url
        return url

    # ---- вихід
    def export_srt(self, tids, st):
        try:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            got = []
            for tid in tids:
                t = self._track(tid)
                if t.get("cues"):
                    p = OUT_DIR / ("%s.srt" % t["name"])
                    got.append(subs.write_srt(t["cues"], p, st.get("upper"), st.get("punct", "keep")))
            if not got:
                return {"error": "Ще немає субтитрів — спершу зроби їх."}
            plat.reveal(got[-1])
            return {"ok": True, "files": got}
        except Exception as e:
            return {"error": editor_ui.friendly_error(e)}

    def textplus_status(self):
        try:
            return self.bridge.send("textplus_status", {}, timeout=20)
        except Exception as e:
            return {"ok": False, "error": editor_ui.friendly_error(e)}

    def build(self, tids, st):
        if self.busy:
            return {"error": "Зачекай — попередня робота ще йде."}
        if not self.bridge.ok:
            return {"error": "Svit Subs відкритий не з DaVinci. Запусти його: Workspace → Scripts → Svit Subs."}
        self.busy = True
        threading.Thread(target=self._build, args=(list(tids), dict(st)), daemon=True).start()
        return {"ok": True}

    def _build(self, tids, st):
        try:
            mode = st.get("mode", "svit")
            fmt = st.get("format", "9:16")
            style = dict(textfx.DEFAULT_STYLE, **(st.get("text_style") or {}))
            stamp = time.strftime("%Y%m%d_%H%M%S")
            tracks = []
            for k, tid in enumerate(tids):
                t = self._track(tid)
                if not t.get("cues"):
                    continue
                self._js("buildProgress", 0.02 + 0.08 * k / max(1, len(tids)), "Готую субтитри · %s" % t["name"])
                out = subs.CACHE / "build" / stamp / tid
                items = subs.build_items(t["cues"], style, fmt, mode, out, st.get("upper"), st.get("punct", "keep"),
                                         st.get("res", "hd"))
                srt = subs.write_srt(t["cues"], out / ("%s.srt" % t["name"]), st.get("upper"), st.get("punct", "keep"))
                ts = dict(style)
                try:
                    ts["font_name"] = textfx._face_name(ts["font"]) if ts.get("font") else ""
                except Exception:
                    ts["font_name"] = ""
                passport = {"v": 1, "app": editor_ui.VERSION, "name": t["name"], "duration": t["duration"],
                            "audio_path": t.get("path") or "", "lyrics": t.get("lyrics") or "",
                            "polished": bool(t.get("polished")),
                            "settings": {k: st.get(k, DEFAULTS[k]) for k in DEFAULTS},
                            "text_style": ts,
                            "cues": [[round(c["start"], 3), round(c["end"], 3), c["text"]] for c in t["cues"]]}
                tracks.append({"path": t.get("path") or "", "name": t["name"], "duration": t["duration"], "items": items,
                               "srt": srt, "update_tl": t.get("update_tl"), "passport": passport, "_tid": tid})
            if not tracks:
                raise RuntimeError("Ще немає субтитрів — спершу зроби їх.")
            anim = {k: style.get(k, d) for k, d in (("anim", "fade"), ("anim_strength", 50), ("anim_smooth", 50))}
            payload = {"tracks": [{k: v for k, v in tr.items() if k != "_tid"} for tr in tracks], "format": fmt, "fps": st.get("fps", 30), "mode": mode, "anim": anim,
                       "res": st.get("res", "hd")}
            r = self.bridge.send("build", payload, timeout=4 * 3600,
                                 on_status=lambda s: self._js("buildProgress", 0.1 + 0.9 * float(s.get("pct", 0)),
                                                              s.get("msg", "")))
            if not r or not r.get("ok"):
                raise RuntimeError((r or {}).get("error") or "DaVinci не зібрав таймлайн.")
            # наступна збірка оновлює ці самі таймлайни, а не плодить нові
            for tr, name in zip(tracks, r.get("timelines") or []):
                try:
                    self._track(tr["_tid"])["update_tl"] = name
                except Exception:
                    pass
            self._save()
            r["tracks"] = [self._public(self._track(tr["_tid"])) for tr in tracks]
            self._js("buildDone", r)
        except Exception as e:
            svlog.log("subs: збірка: " + traceback.format_exc())
            self._js("buildFail", editor_ui.friendly_error(e))
        finally:
            self.busy = False
            try:
                (self.bridge.dir / "status.json").unlink()
            except Exception:
                pass

    def open_log(self):
        rp = svlog.report("Журнал Svit Subs на прохання користувача", "", "", None)
        return str(rp) if rp else None

    def open_out(self):
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        plat.open_path(OUT_DIR)

    def quit(self):
        try:
            self._window.destroy()
        except Exception:
            pass


# ======================================================================= запуск

def main():
    plat.app_id("SadSvit.SvitSubs")
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default=None)
    args = ap.parse_args()
    try:
        from Foundation import NSBundle
        info = NSBundle.mainBundle().localizedInfoDictionary() or NSBundle.mainBundle().infoDictionary()
        info["CFBundleName"] = "Svit Subs"
    except Exception:
        pass
    import webview
    api = Api(editor_ui.Bridge(args.session))
    editor_ui.wait_port_free(PORT, 6.0)
    root = editor_ui.web_root()
    if not (root / "subs.html").exists():          # тека інтерфейсу з попередньої версії — без Svit Subs
        root = HERE / "web"
    api.root = root
    (root / "cache").mkdir(exist_ok=True)
    win = webview.create_window("Svit Subs", url=str(root / "subs.html"), js_api=api, width=1060, height=920,
                                min_size=(760, 640), background_color="#ECEAE3", text_select=True,
                                on_top=False)
    api._window = win

    def on_closed():
        svlog.log("Svit Subs: вікно закрито")
        try:
            api.cancel_event.set()
            api.bridge.send("quit", timeout=0)
        except Exception:
            pass
        editor_ui.hard_exit(1.0)
    win.events.closed += on_closed

    def ready(w):
        try:
            from webview.dom import DOMEventHandler
            w.dom.document.events.dragover += DOMEventHandler(lambda e: None, True, False)
            w.dom.document.events.drop += DOMEventHandler(api.on_drop, True, False)
        except Exception as e:
            svlog.log("Перетягування недоступне: %r" % (e,))
        try:
            from AppKit import NSApplication, NSImage
            from PyObjCTools import AppHelper

            def apply():
                app = NSApplication.sharedApplication()
                try:
                    app.setActivationPolicy_(0)
                except Exception:
                    pass
                icon = HERE / "web" / "icon.png"
                if icon.exists():
                    app.setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(icon)))
                app.activateIgnoringOtherApps_(True)
            AppHelper.callAfter(apply)
        except Exception:
            pass
    kw = {}
    try:
        import plat
        if plat.IS_WIN:
            ver = (HERE / "VERSION").read_text().strip() if (HERE / "VERSION").exists() else "dev"
            kw["storage_path"] = plat.webview_storage(ver, "webview-subs")
    except Exception:
        kw = {}
    webview.start(ready, (win,), private_mode=False, http_server=True, http_port=PORT, **kw)
    import os
    os._exit(0)


if __name__ == "__main__":
    main()
