"""Субтитри під склейки автора.

13.12 автор перерізав розмову сам (камера + окремий мікрофон), а субтитри DaVinci після кожної правки звуку
роз'їжджались — він 4 рази вручну зсував ~80 титрів. Тут Svit бере відкритий таймлайн як є (кліпи на звуковій
доріжці з позицією в джерелі), знаходить, з якого монтажу ці файли й де в них які слова (уже розпізнані й
вирівняні — нічого не слухаємо заново), і ставить короткі титри рівно під те, що звучить. Паразити («е-е», «м-м»,
«ну», «типу») у титри не йдуть. Безкоштовно, без Claude."""
import json
import re
from pathlib import Path

import engine
import svlog

HES = re.compile(r"^(и+|е+|е+м+|м+|а{2,}|а+м+|хм+|uh+|um+|hm+|eh+)$")


def _norm(p):
    return str(p or "").replace("\\", "/").lower().strip()


def _jobs(limit=20):
    out = []
    for jp in sorted((engine.HOME / "jobs").glob("*/job.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]:
        dp = jp.parent / "data.json"
        if not dp.exists():
            continue
        try:
            out.append((json.loads(jp.read_text(encoding="utf-8")), dp))
        except Exception:       # noqa: BLE001
            continue
    return out


def index(jobs):
    """шлях файлу → [(номер монтажу, id джерела, «cam»/«mic», зсув мікрофона, використана частина з, тривалість)]"""
    idx = {}
    for ji, (job, _) in enumerate(jobs):
        mic = job.get("mic") or {}
        for src in job.get("sources") or []:
            sid, off0 = src.get("id"), float(src.get("offset") or 0)
            idx.setdefault(_norm(src.get("path")), []).append((ji, sid, "cam", 0.0, off0, float(src.get("duration") or 0)))
            m = (mic.get("map") or {}).get(str(src.get("path")))
            if m:
                idx.setdefault(_norm(mic.get("path")), []).append((ji, sid, "mic", float(m["off"]), off0,
                                                                    float(m.get("dur") or src.get("duration") or 0)))
    return idx


def segments(now, jobs):
    """Кліпи відкритого таймлайну → шматки «джерело, звідки, докуди» у часі монтажу. → (номер монтажу, [(t0, seg)])"""
    fps = float(now.get("fps") or 25)
    t_start = int(now.get("start") or 0)
    idx = index(jobs)
    best = None
    for kind in ("audio", "video"):
        tracks = {}
        for tr, name, path, a, b, lo in now.get(kind) or []:
            if lo is None:
                continue
            hits = idx.get(_norm(path)) or []
            if not hits:
                continue
            tracks.setdefault(tr, []).append((a, b, lo, hits))
        for tr, items in tracks.items():
            by_job = {}
            for a, b, lo, hits in items:
                f = lo / fps                   # LeftOffset — у кадрах таймлайну (див. edits.py)
                dur = (b - a) / fps
                for ji, sid, typ, moff, off0, sdur in hits:
                    cam_t = f - moff if typ == "mic" else f
                    if typ == "mic" and not (-0.5 <= cam_t <= sdur + 0.5):
                        continue
                    by_job.setdefault(ji, []).append(((a - t_start) / fps,
                                                      {"source": sid, "start": cam_t - off0, "end": cam_t - off0 + dur}))
                    break
            for ji, segs in by_job.items():
                score = (len(segs), kind == "audio")
                if best is None or score > best[0]:
                    best = (score, ji, sorted(segs, key=lambda x: x[0]))
    if not best:
        return None, []
    return best[1], best[2]


def build_items(now, st, out_dir, n_words=3):
    """→ (items для DaVinci, звіт) або (None, причина)."""
    jobs = _jobs()
    if not jobs:
        return None, "Немає жодного монтажу Svit з розпізнаними словами — спершу змонтуй розмову в Svit."
    ji, segs = segments(now, jobs)
    if not segs:
        return None, ("На відкритому таймлайні «%s» не знайшов файлів із монтажів Svit. Субтитри під склейки працюють, "
                      "коли звук на таймлайні — з тих самих відео чи мікрофона, що їх розпізнав Svit." % now.get("name", ""))
    job, dp = jobs[ji]
    data = {int(k) if str(k).isdigit() else k: v for k, v in json.loads(dp.read_text(encoding="utf-8")).items()}
    for d in data.values():
        for w in d.get("words") or []:
            if HES.match(engine._norm_word(w.get("word", "")).replace("-", "")):
                w["filler"] = True
    lines = []
    for t0, sg in segs:
        if sg["source"] not in data:
            continue
        for c in engine.caption_chunks([sg], data, t0, n=n_words):
            lines.append({"start": c[0]["start"], "end": c[-1]["end"], "text": " ".join(w["word"] for w in c)})
    lines.sort(key=lambda x: x["start"])
    for i in range(len(lines) - 1):                       # титри не налазять один на одного
        lines[i]["end"] = min(lines[i]["end"], lines[i + 1]["start"])
    lines = [x for x in lines if x["end"] - x["start"] > 0.05]
    if not lines:
        return None, "Слова для цих кліпів не знайшлись (можливо, монтаж без розпізнавання мови)."
    import textfx
    s = job.get("settings") or {}
    style = dict(st.get("text_style") or s.get("text_style") or {})
    style["as_image"] = (st.get("text_mode") or s.get("text_mode")) == "img"
    res = next((x.get("resolution", "") for x in job.get("sources", []) if x.get("resolution")), "")
    fmt = st.get("format") or s.get("format", "9:16")
    W, H = textfx.canvas_size(fmt, res)
    if (st.get("res") or s.get("res")) == "4k" and fmt in textfx.SIZES:
        W, H = W * 2, H * 2
    items = textfx.render_items(lines, style, W, H, Path(out_dir))
    rep = "кліпів %d, титрів %d (по %d слова), монтаж %s" % (len(segs), len(lines), n_words,
                                                         Path(dp).parent.name)
    svlog.log("Субтитри під склейки: " + rep)
    return items, rep
