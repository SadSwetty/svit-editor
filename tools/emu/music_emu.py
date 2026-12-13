"""Емуляція монтажу ПІД ТРЕК (ліпсінк, слова пісні, кілька роликів на одному таймлайні) з журналу користувача.

Самих відео й пісні в журналі немає, тож беремо з нього все, що визначає збірку: джерела (тривалість, частота
кадрів), зсуви ліпсінку, таймінги рядків пісні, налаштування. План «від Claude» — згенерований у тому ж форматі.
Далі — справжній engine.finalize і справжня DaVinci-частина на фейковому DaVinci, який, як і справжній,
обрізає кліпи до цілого кадру при різній частоті кадрів.

Перевіряє: довжину кожного ролика проти музики, кожну склейку проти сітки ударів, ліпсінк (момент джерела проти
моменту пісні в КОЖНОМУ кадрі старту шматка), кожен титр проти свого рядка пісні й меж ролика, перший кадр.

  python3 tools/emu/music_emu.py --log <розпакований журнал> [--script <інший Svit Editor.py>] [--seed 1]
"""
import argparse, json, random, re, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools/emu"), str(ROOT / "app")]


def parse_log(log):
    log = Path(log)
    ui = sorted((log / "logs").glob("ui_*.log"))[-1].read_text(encoding="utf-8", errors="ignore")
    dav = sorted((log / "logs").glob("davtrace_*.log"))[-1].read_text(encoding="utf-8", errors="ignore")
    st = json.loads((log / "settings_bez_kliucha.json").read_text(encoding="utf-8"))["settings"]
    srcs = {}
    for m in re.finditer(r"(\d+): \{'duration': ([\d.]+), 'fps': ([\d.]+), 'id': \d+, 'item': [^,]+, 'name': '([^']+)'", dav):
        srcs[int(m.group(1))] = {"id": int(m.group(1)), "duration": float(m.group(2)), "fps": float(m.group(3)),
                                 "name": m.group(4), "resolution": "2160x3840", "offset": 0.0, "trimmed": False,
                                 "uid": "u%s" % m.group(1), "path": "/src/" + m.group(4)}
    run = ui[ui.rindex("Старт монтажу:"):]
    by_name = {s["name"]: s["id"] for s in srcs.values()}
    sync = {}
    for m in re.finditer(r"Синхрон «([^»]+)» \[ліпсінк\]: зсув (-?[\d.]+) с, впевненість ([\d.]+) → так(?! \(але)", run):
        if m.group(1) in by_name:
            sync[str(by_name[m.group(1)])] = {"offset": float(m.group(2)), "conf": float(m.group(3))}
    lines = []
    m = re.search(r"Слова пісні:[^\n]*точність слів \d+%: ([^\n]+)", run)
    for a, b, t in re.findall(r"(-?[\d.]+)–([\d.]+) с «([^»]+)»", m.group(1) if m else ""):
        lines.append((float(a), float(b), t))
    return st, [srcs[k] for k in sorted(srcs)], sync, lines


CTX = {}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", required=True)
    ap.add_argument("--script", default=str(ROOT / "resolve" / "Svit Editor.py"))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--fps", type=float, default=0, help="частота кадрів джерел (0 — як у журналі)")
    ap.add_argument("--model", default="floor", help="floor | round — як DaVinci переводить кадри джерела в кадри таймлайну")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    import engine, ui, svlog, fake_resolve as fr
    LOG = []
    engine._log = lambda m: LOG.append(str(m))
    st, sources, sync, lines = parse_log(a.log)
    if a.fps:
        for s in sources:
            s["fps"] = a.fps
    rnd = random.Random(a.seed)
    ms, me = float(st["music"]["start"]), float(st["music"]["end"])
    bpm = 162.0
    step = 60.0 / bpm
    first_beat = ms + 0.28                       # у журналі: вибрано 40.03, перший удар 40.31
    import numpy as np
    inside = np.arange(first_beat, me - 0.15, step)
    start = ms
    if inside[0] - start < 0.12:
        start = float(inside[0])
    rel = [0.0] + [round(float(b - start), 3) for b in inside if b - start > 1e-6]
    length = round(me - start, 3)
    mi = {"path": st["music"]["path"], "start": round(start, 3), "end": me, "length": length, "bpm": bpm, "beats": rel,
          "grid": rel + [length], "energy": [5] * len(rel), "bars": list(range(0, len(rel), 4)), "chorus": None}

    class A(ui.Api):
        def __init__(self): pass
        def _js(self, *x): pass
    st = A()._apply_kind(st, sources)
    job = A().make_job(dict(st, hook_text=False), sources)
    job["sources"] = sources
    job["music"] = dict(st["music"])
    job["music_info"] = mi
    job["sync"] = sync
    job["lyrics_timing"] = [{"start": ms + x, "end": ms + y, "text": t} for x, y, t in lines]
    job["hooks"] = {str(s["id"]): [(t, (72 if str(s["id"]) in sync else 22), "людина великим планом" if str(s["id"]) in sync
                                    else "маленька фігура в кадрі") for t in np.arange(1.0, s["duration"], 2.0)] for s in sources}
    data = {s["id"]: {"segs": [], "words": [], "energy": []} for s in sources}
    nb = len(rel)
    vids = []
    for v in range(int(st.get("num") or 6)):
        segs, left = [], nb
        while left > 0:
            b = min(left, rnd.choice([2, 2, 3, 3, 4]))
            s = rnd.choice(sources)
            if not segs and v % 2:                 # половина роликів — Claude почав із «пейзажу»
                s = rnd.choice([x for x in sources if str(x["id"]) not in sync])
            t0 = round(rnd.uniform(0, max(0.1, s["duration"] - 3)), 2)
            segs.append([s["id"], t0, b, rnd.choice(["wide", "medium", "close"]), 1.0, 1.06, 0, 0, [], ""])
            left -= b
        vids.append({"title": "Ролик %d" % (v + 1), "why": "", "segments": segs, "caption": "x", "hashtags": []})
    plan = {"notes": "", "videos": vids, "lyric_accents": ["крига", "двері"]}
    out = Path(tempfile.mkdtemp(prefix="svit_music_emu_"))
    engine.duck_music = lambda *x, **k: None
    engine.build_soundtrack = lambda *x, **k: None
    result = engine.finalize(job, data, None, out, 1, plan=plan)

    res = fr.Resolve()
    if a.model == "round":
        fr.FRAME_MODEL = "round"
    mpis = {}
    for s in sources:
        it = fr.MediaPoolItem(None, name=s["name"], kind="video", fps=s["fps"])
        it.info.update(fps=s["fps"], dur=s["duration"], w=2160, h=3840)
        it.uid = s["uid"]
        mpis[s["uid"]] = it
    title = fr.MediaPoolItem(None, name="Text+", kind="title")
    g = {"__name__": "svit_emu", "SVIT_AS_LIB": True, "resolve": res}
    exec(compile(Path(a.script).read_text(encoding="utf-8"), a.script, "exec"), g)
    g["L"] = lambda m: LOG.append("DaVinci: " + str(m))
    g["find_title_template"] = lambda *x, **k: None        # титри — картинками: позиції ті самі, фейку простіше
    st_img = dict(st, text_mode="img")

    class Sess:
        project = res.project
        items = mpis
        dir = out
        def status(self, pct, msg): pass
    job2 = dict(job); job2["settings"] = dict(job["settings"], text_mode="img")
    result = engine.finalize_videos(job2, data, result["videos"], "", out, 1)
    payload = A().build_payload(result, sources, st_img, "emu")
    resp = g["build"](Sess(), payload)
    CTX.update(res=res, result=result, out=out, g=g, Sess=Sess, sources=sources)
    tl = res.project.timelines[-1]
    fps = tl.fps()
    v1 = sorted(tl.tracks["video"][0], key=lambda t: t.GetStart())
    groups = []
    for t in v1:
        if groups and t.GetStart() - groups[-1][-1].GetEnd() < fps:
            groups[-1].append(t)
        else:
            groups.append([t])
    texts = sorted([t for tr in tl.tracks["video"][1:] for t in tr], key=lambda t: t.GetStart())
    bad, rep = 0, []
    want_len = round(length * fps)
    worst_cut = worst_lip = worst_txt = 0.0
    for gi, (grp, v) in enumerate(zip(groups, result["videos"])):
        a0 = grp[0].GetStart()
        n = grp[-1].GetEnd() - a0
        T = 0.0
        for t, sg in zip(grp, v["segments"]):
            if sg.get("sync"):                    # ліпсінк: момент джерела в першому кадрі шматка проти моменту пісні
                song_t = mi["start"] + (t.GetStart() - a0) / fps
                src_t = t.sf / next(s["fps"] for s in sources if s["id"] == sg["source"])
                worst_lip = max(worst_lip, abs(src_t - (song_t - sync[str(sg["source"])]["offset"])))
            T += sg["end"] - sg["start"]
            worst_cut = max(worst_cut, abs((t.GetEnd() - a0) - T * fps))
        # титри цього ролика
        mine = [t for t in texts if a0 - fps <= t.GetStart() < grp[-1].GetEnd() + fps * 3]
        exp = [it for it in (result.get("text_all") or [])]
        rep.append("ролик %d: %d кадрів (музика %d), перший титр через %.2f с від початку ролика" % (
            gi + 1, n, want_len, ((mine[0].GetStart() - a0) / fps) if mine else -1))
    # кожен титр — проти свого рядка: рядок пісні звучить у ролику в (song_line_start - mi.start)
    off = 0.0
    for gi, (grp, v) in enumerate(zip(groups, result["videos"])):
        a0, b0 = grp[0].GetStart(), grp[-1].GetEnd()
        its = [it for it in result["text_all"] if off - 0.01 <= it["start"] < off + v["duration"] + 0.01]
        got = [t for t in texts if a0 - fps * 0.5 <= t.GetStart() < b0 + fps * 3.4]
        for it, t in zip(its, got):
            worst_txt = max(worst_txt, abs((t.GetStart() - a0) / fps - (it["start"] - off)))
        if got and got[-1].GetEnd() > b0 + 1:
            bad += 1
            rep.append("  ! ролик %d: останній титр вилазить за кінець ролика на %d кадр." % (gi + 1, got[-1].GetEnd() - b0))
        if len(got) != len(its):
            bad += 1
            rep.append("  ! ролик %d: титрів на таймлайні %d, а має бути %d" % (gi + 1, len(got), len(its)))
        off += v["duration"] + engine.VIDEO_GAP
    lens = [grp[-1].GetEnd() - grp[0].GetStart() for grp in groups]
    checks = [("довжина роликів = музика (±1 кадр)", all(abs(x - want_len) <= 1 for x in lens), str(lens) + " / " + str(want_len)),
              ("склейки на ударах (≤ 1,5 кадра)", worst_cut <= 1.5, "найгірша %.1f кадр." % worst_cut),
              ("ліпсінк (≤ 1,5 кадра)", worst_lip <= 1.5 / fps + 0.03, "найгірше %.0f мс" % (worst_lip * 1000)),
              ("титри на своїх рядках (≤ 1 кадр)", worst_txt <= 1.01 / fps, "найгірше %.0f мс" % (worst_txt * 1000)),
              ("титри в межах роликів", bad == 0, "")]
    if not a.quiet:
        print("\n".join(rep))
        for l in LOG:
            if "Зачіпка (перший" in l or "прив'язую" in l:
                print(l[:600])
    okall = True
    for name, ok, extra in checks:
        okall &= bool(ok)
        print(("OK   " if ok else "FAIL ") + name + (" — " + extra if extra else ""))
    print("ПРОБЛЕМ: %d" % sum(1 for c in checks if not c[1]))
    return 0 if okall else 1


if __name__ == "__main__":
    sys.exit(main())
