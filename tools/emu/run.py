"""Прогін монтажу Svit Editor без DaVinci і без Claude:
  python3 tools/emu/run.py --log <розпакований лог> --video IMG_1940.mp4 [--video ...] --out /tmp/emu
Бере з журналу налаштування, слова Whisper і відповідь Claude, проганяє той самий код engine (склейки, паузи,
субтитри) і DaVinci-частину на фейковому DaVinci, а потім збирає прев'ю mp4 і перевіряє результат."""
import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(Path(__file__).parent))
import numpy as np        # noqa: E402
import fake_resolve as fr  # noqa: E402
import engine             # noqa: E402

LOGS = []
engine._log = lambda m, *a, **k: LOGS.append(str(m))


def mono16k(path, src=None):
    import mic as _mic
    if _mic.entry(path):                           # окремий мікрофон — як у справжньому engine
        a = _mic.audio(path, 16000)
        w0 = engine.src_off(src) if src else 0.0
        return a[int(w0 * 16000):] if w0 else a
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                         capture_output=True).stdout
    a = np.frombuffer(raw, dtype=np.float32).copy()
    w0 = engine.src_off(src) if src else 0.0
    return a[int(w0 * 16000):] if w0 else a


engine.load_mono16k = mono16k


def blocks(text):
    out = {}
    for m in re.finditer(r"===== (.+?) \(\d+ символів\) =====\n(.*?)\n===== кінець: ", text, re.S):
        out.setdefault(m.group(1).strip(), m.group(2))
    return out


def read_log(d):
    d = Path(d)
    rep = (d / "00_zvit.txt").read_text(encoding="utf-8", errors="replace")
    b = blocks(rep)
    for f in sorted((d / "logs").glob("trace_*.log")):
        b.update({k: v for k, v in blocks(f.read_text(encoding="utf-8", errors="replace")).items() if k not in b})
    st = None
    if "НАЛАШТУВАННЯ МОНТАЖУ" in b:
        try:
            st = json.loads(b["НАЛАШТУВАННЯ МОНТАЖУ"])
        except Exception:
            st = None
    if st is None:
        st = json.loads((d / "settings_bez_kliucha.json").read_text(encoding="utf-8")).get("settings", {})
    words = {}
    for k, v in b.items():
        m = re.match(r"СЛОВА WHISPER · джерело (\d+)", k)
        if m:
            ws = []
            for ln in v.splitlines():
                p = ln.split("\t")
                if len(p) >= 3:
                    ws.append({"start": float(p[0]), "end": float(p[1]), "word": p[2]})
            words[int(m.group(1))] = ws
    ans = next((v for k, v in b.items() if k.startswith("ВІДПОВІДЬ CLAUDE")), None)
    return st, words, ans


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True)
    ap.add_argument("--video", action="append", required=True)
    ap.add_argument("--out", default="/tmp/svit_emu")
    ap.add_argument("--set", action="append", default=[], help="налаштування поверх журналу: key=json")
    ap.add_argument("--no-render", action="store_true")
    ap.add_argument("--asr", default="", help="parakeet=<тека> | whisper=<тека> | crisper=<тека> (еталон)")
    ap.add_argument("--align", default="", help="тека «лінійки» (w2v-bert-uk)")
    ap.add_argument("--plan-whole", action="store_true", help="без плану Claude: усе відео одним шматком")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    st, words, ans = read_log(a.log)
    for kv in a.set:
        k, v = kv.split("=", 1)
        try:
            st[k] = json.loads(v)
        except Exception:
            st[k] = v
    if not ans and not a.plan_whole:
        sys.exit("У журналі немає відповіді Claude (ВІДПОВІДЬ CLAUDE)")
    res = fr.Resolve(25.0)
    mp = res.project.mp
    mpis = mp.ImportMedia([str(Path(v).resolve()) for v in a.video])
    tpl = fr.MediaPoolItem(None, name="Text+", kind="title")
    mp.root.clips.append(tpl)
    sources = []
    for i, it in enumerate(mpis, 1):
        inf = it.info
        sources.append({"id": i, "uid": it.uid, "name": it.name, "path": it.path, "duration": inf["dur"],
                        "fps": inf["fps"], "resolution": "%dx%d" % (inf["w"], inf["h"]), "offset": 0.0,
                        "trimmed": False})
    import ui
    api = ui.Api.__new__(ui.Api)
    st = api._apply_kind(st, sources)       # «Тип»: Авто — як у вікні (налаштування до 1.7.75 — з talk_mode/agent)
    job = api.make_job(st, sources)
    if job.get("mic_path") or job.get("mic_try"):
        class _J:
            pass
        J = _J()
        J.job, J.warnings = job, []
        J.report = lambda *x, **k: None
        J.check = lambda: None
        engine.Job.resolve_mic(J)
        for w in J.warnings:
            LOGS.append("ПОПЕРЕДЖЕННЯ: " + w)
    s = job["settings"]
    data = {}
    if a.asr.startswith("parakeet="):
        d_ = a.asr.split("=", 1)[1]
        engine.ensure_parakeet = lambda *x, **k: d_
        tr = engine.ParakeetTranscriber()
        for src in sources:
            segs_, ws_ = tr.run(src["path"], lambda f: None, lambda: None)
            words[src["id"]] = ws_
    elif a.asr.startswith("crisper="):          # лише еталон для порівняння (некомерційна ліцензія)
        from crisperwhisper import CrisperWhisperModel
        cm = CrisperWhisperModel(a.asr.split("=", 1)[1], backend="transformers", device="cpu", compute_type="float32")
        for src in sources:
            r = cm.transcribe(engine.decode_audio_16k(src["path"]), sr=16000, language="uk", mode="verbatim",
                              word_timestamps=True)
            ws_ = []
            for w in r.words or []:
                t = str(w.word).strip()
                if not t or w.start is None:
                    continue
                if t.startswith("["):
                    ws_.append({"start": w.start, "end": w.end, "word": "е-е", "filler": True, "event": t})
                else:
                    ws_.append({"start": w.start, "end": w.end, "word": t})
            words[src["id"]] = ws_
    elif a.asr.startswith("whisper="):
        import faster_whisper
        wm = faster_whisper.WhisperModel(a.asr.split("=", 1)[1], device="cpu", compute_type="int8")
        for src in sources:
            seg_, _ = wm.transcribe(engine.decode_audio_16k(src["path"]), language="uk", word_timestamps=True,
                                    vad_filter=True, initial_prompt="Ну, е-е, ммм, и-и-и… тобто, ееее, ну от.")
            words[src["id"]] = [{"start": w.start, "end": w.end, "word": w.word.strip()} for sg in seg_ for w in sg.words]
        del wm
        import gc
        gc.collect()
    if a.align:
        engine.ensure_ualign = lambda *x, **k: a.align
        for src in sources:
            if words.get(src["id"]):
                words[src["id"]] = engine.refine_words(src["path"], engine.fix_words(words[src["id"]]))
    if a.plan_whole:
        ans = json.dumps({"notes": "тест: усе відео одним шматком", "videos": [{"title": "Тест", "why": "", "segments": [
            [src["id"], 0.0, round(src["duration"], 2), "medium", 1.0, 1.06, 0, 0, [], "", True] for src in sources]}]})
    for src in sources:
        ws = words.get(src["id"], [])
        if ws and not a.align:
            ws = engine.fix_words(ws)
            try:
                ws = engine.voice_stress(mono16k(src["path"]), ws)
            except Exception as e:
                LOGS.append("voice_stress: %r" % e)
        data[src["id"]] = {"segs": engine.phrase_segments(ws) if ws else [], "words": ws, "energy": []}
    t0 = time.time()
    engine.save_state(out, json.loads(json.dumps(data, default=str)), [])      # як Job.run — для «Оновити текст»
    result = engine.finalize(job, data, ans, out, 1)
    LOGS.append("engine: %.1f с" % (time.time() - t0))
    stamp = time.strftime("%Y%m%d_%H%M%S")
    payload = api.build_payload(result, sources, st, stamp)
    g = {"__name__": "svit_emu", "SVIT_AS_LIB": True, "resolve": res}
    script = ROOT / "resolve" / "Svit Editor.py"
    exec(compile(script.read_text(encoding="utf-8"), str(script), "exec"), g)
    g["L"] = lambda m: LOGS.append("DaVinci: " + str(m))

    class Sess:
        project = res.project
        items = {it.uid: it for it in mpis}
        dir = out

        def status(self, pct, msg):
            pass
    resp = g["build"](Sess(), payload)
    (out / "plan.json").write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    (out / "emu_log.txt").write_text("\n".join(LOGS), encoding="utf-8")
    print("DaVinci-частина:", {k: v for k, v in (resp or {}).items() if k in ("ok", "count", "timelines")})
    import render
    import gc
    engine._UA.clear()
    gc.collect()
    for tl in res.project.timelines:
        render.report(tl, result, job, data, out, do_render=not a.no_render)


if __name__ == "__main__":
    main()
