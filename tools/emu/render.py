"""Прев'ю mp4 з фейкового таймлайну + автоматичні перевірки (паузи, обрізані слова на склейках, субтитри)."""
import json
import subprocess
from pathlib import Path

import numpy as np
import engine
import textfx


def _segs_flat(result):
    return [sg for v in result["videos"] for sg in v["segments"]]


def report(tl, result, job, data, out, do_render=True):
    out = Path(out)
    fps = tl.fps()
    t0 = tl.GetStartFrame()
    vis = tl.GetItemListInTrack("video", 1)
    aud = tl.GetItemListInTrack("audio", 1)
    s = job["settings"]
    W, H = textfx.SIZES.get(s.get("format_label") and job["settings"].get("format", "9:16") or "9:16", (1080, 1920))
    segs = _segs_flat(result) if len(_segs_flat(result)) == len(vis) else None
    total = (tl.GetEndFrame() - t0) / fps
    gaps = [(round((a.GetEnd() - t0) / fps, 2), b.GetStart() - a.GetEnd()) for a, b in zip(vis, vis[1:])
            if b.GetStart() != a.GetEnd() and b.GetStart() - a.GetEnd() < fps * 2]
    lines = ["ТАЙМЛАЙН «%s»: %.1f с, відео-кліпів %d, аудіо %d, маркерів %d, проміжків між кліпами %d %s" % (
        tl.name, total, len(vis), len(aud), len(tl.markers), len(gaps), gaps[:5])]
    for f, m in sorted(tl.markers.items()):
        lines.append("  маркер %.2f с [%s] %s" % (f / fps, m["color"], m["name"]))
    # --- перевірка склейок і пауз за джерелом
    issues = []
    cache = {}
    pieces = []
    for ti in vis:
        src = ti.mpi.path
        if src not in cache:
            cache[src] = engine.load_mono16k(src)
        sfps = ti.mpi.info["fps"]
        a, b = ti.sf / sfps, ti.ef / sfps
        pieces.append((src, a, b, (ti.GetStart() - t0) / fps))
    vms = {p: engine.voice_map(au) for p, au in cache.items() if au is not None}
    for k, (src, a, b, at) in enumerate(pieces):
        au = cache[src]
        if au is None:
            continue
        cutname = str(((segs or [{}] * len(pieces))[k].get("cut") or {}).get("name", ""))
        nextcut = str(((segs or [{}] * len(pieces))[k + 1].get("cut") or {}).get("name", "")) \
            if segs and k + 1 < len(pieces) else ""
        for qa, qb in vms[src]["quiet"]:          # та сама карта голосу, що й у монтажі (весь файл)
            x, y = max(a, qa), min(b, qb)
            if y - x >= 0.3:
                issues.append("пауза %.2f с у кліпі на %.2f с таймлайну" % (y - x, at + x - a))
        for t, side in ((a, "початок"), (b, "кінець")):
            x = au[max(0, int((t - 0.06) * 16000)):int(t * 16000)] if side == "початок" else \
                au[int(t * 16000):int((t + 0.06) * 16000)]
            if side == "початок" and "«" in cutname or side == "кінець" and "«" in nextcut:
                continue        # поруч вирізане слово-паразит / фальстарт — його голос там і має бути        # перед кліпом — вирізане слово-паразит, його голос там і має бути
            if len(x):
                db = 20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9)
                if db > -24:
                    issues.append("%s кліпу на %.2f с: за межею звучить голос (%.0f dB) — можливо, обрізано склад"
                                  % (side, at if side == "початок" else at + (b - a), db))
    # --- слова, які склейка з'їла (не паразити і не вирізані Claude фрази)
    if segs:
        for sid, d in data.items():
            ws = [w for w in d["words"] if not w.get("filler") and not w.get("event")]
            mine = [(k, sg) for k, sg in enumerate(segs) if sg["source"] == sid]
            for w in ws:
                ws_, we_ = float(w.get("cstart", w["start"])), float(w.get("cend", w["end"]))
                dur = max(0.05, we_ - ws_)
                cv = lambda x, y: sum(max(0.0, min(y, sg["end"]) - max(x, sg["start"])) for _, sg in mine)
                if dur > 0.1 * len(engine._norm_word(w["word"])) + 0.35:     # слово «на паузі» — перевіряємо краї
                    cov = (cv(ws_, ws_ + 0.25) + cv(we_ - 0.25, we_)) / 0.5 * dur
                else:
                    cov = cv(ws_, we_)
                if cov >= dur - 0.06:
                    continue
                # де саме: між двома шматками з паузою/паразитом (наш різ) чи на межі вирізаної Claude фрази
                near = [(k, sg) for k, sg in mine if sg["start"] - 0.6 < we_ and sg["end"] + 0.6 > ws_]
                kinds = {str((sg.get("cut") or {}).get("kind")) for k, sg in near}
                if not near:
                    continue
                part = cov > 0.02
                if kinds & {"phrase", "move"} and not part:
                    continue
                issues.append("%s слово «%s» (%.2f–%.2f с джерела, покрито %.0f%%)" % (
                    "обрізано" if part else "з'їдено", w["word"], ws_, we_, 100 * cov / dur))
    # --- субтитри: чи всі слова з кліпів є в титрах
    titles = []
    for v in result["videos"]:
        for it in v.get("text") or []:
            titles.append(it)
    for it in result.get("text_all") or []:
        titles.append(it)
    tw = " ".join(t.get("text", "") for t in titles).lower()
    miss = []
    for sid, d in data.items():
        for w in d["words"]:
            if w.get("filler") or w.get("event"):
                continue
            inside = any(Path(src).name == next((x["name"] for x in job["sources"] if x["id"] == sid), "") and
                         a - 0.05 <= w["start"] < b - 0.08 for src, a, b, _ in pieces)
            k = engine._wkey(w["word"])
            if inside and k and k not in engine._wkey(tw.replace(" ", "")) and k not in tw:
                miss.append(w["word"])
    # те саме значуще слово двічі за ≤4 с готового ролику — на слух як повтор
    tw_ = []
    for t in titles:
        ws_ = t.get("text", "").split()
        for j, x in enumerate(ws_):
            tw_.append((t["start"] + (t["end"] - t["start"]) * j / max(1, len(ws_)), x))
    for i, (ta, xa) in enumerate(tw_):
        ka = engine._norm_word(xa)
        if len(ka) < 5:
            continue
        for tb, xb in tw_[i + 1:]:
            if tb - ta > 4.0:
                break
            if engine._norm_word(xb)[:5] == ka[:5]:
                issues.append("повтор слова на слух: «%s» (%.1f с) → «%s» (%.1f с)" % (xa, ta, xb, tb))
                break
    lines.append("СКЛЕЙКИ: %d; ПРОБЛЕМ: %d" % (len(vis), len(issues)))
    lines += ["  - " + x for x in issues[:40]]
    lines.append("СУБТИТРІВ: %d; слів зі звуку, яких немає в титрах: %s" % (len(titles), miss[:20] or "немає"))
    rep = "\n".join(lines)
    print(rep)
    name = "".join(c if c.isalnum() else "_" for c in tl.name)[:40]
    (out / ("report_%s.txt" % name)).write_text(rep, encoding="utf-8")
    if do_render and vis:
        thr = next(iter(vms.values()))["thr"] if vms else None
        render(tl, vis, aud, segs, titles, job, out / ("preview_%s.mp4" % name), W, H, thr=thr)
    return issues


def render(tl, vis, aud, segs, titles, job, dst, W, H, scale=0.5, thr=None):
    fps = tl.fps()
    t0 = tl.GetStartFrame()
    w, h = int(W * scale) // 2 * 2, int(H * scale) // 2 * 2
    inputs, fc, vlabels = [], [], []
    srcs = {}

    def inp(path):
        if path not in srcs:
            srcs[path] = len(inputs) // 2
            inputs.extend(["-i", path])
        return srcs[path]
    for k, ti in enumerate(vis):
        i = inp(ti.mpi.path)
        sfps = ti.mpi.info["fps"]
        a, b = ti.sf / sfps, ti.ef / sfps
        sg = segs[k] if segs else {}
        z0, z1 = float(sg.get("zoom", 1.0) or 1.0), float(sg.get("zoom_end", sg.get("zoom", 1.0)) or 1.0)
        d = max(0.04, b - a)
        z = "(%g+(%g)*t/%g)" % (z0, z1 - z0, d)
        fc.append("[%d:v]trim=%g:%g,setpts=PTS-STARTPTS,fps=%g,scale=%d:%d:force_original_aspect_ratio=increase,"
                  "crop=%d:%d,scale=w='trunc(%d*%s/2)*2':h='trunc(%d*%s/2)*2':eval=frame,crop=%d:%d,setsar=1[v%d]"
                  % (i, a, b, fps, w, h, w, h, w, z, h, z, w, h, k))
        vlabels.append("[v%d]" % k)
    fc.append("".join(vlabels) + "concat=n=%d:v=1:a=0[vc]" % len(vlabels))
    last = "vc"
    style = dict(job["settings"].get("text_style") or {})
    tmp = dst.parent / "titles"
    tmp.mkdir(exist_ok=True)
    for j, t in enumerate(titles):
        p = tmp / ("t%03d.png" % j)
        textfx.render(t["text"], style, w, h).save(p)
        k = inp(str(p))
        fc.append("[%s][%d:v]overlay=0:0:enable='between(t,%g,%g)'[o%d]" % (last, k, t["start"], t["end"], j))
        last = "o%d" % j
    alabels = []
    for k, ti in enumerate(aud):
        i = inp(ti.mpi.path)
        if ti.mpi.kind == "audio":
            a, b = 0.0, ti.dur / fps
        else:
            sfps = ti.mpi.info["fps"]
            a, b = ti.sf / sfps, ti.ef / sfps
        at = int(round((ti.GetStart() - t0) / fps * 1000))
        fc.append("[%d:a]atrim=%g:%g,asetpts=PTS-STARTPTS,adelay=%d|%d[a%d]" % (i, a, b, at, at, k))
        alabels.append("[a%d]" % k)
    amap = []
    if alabels:
        fc.append("".join(alabels) + "amix=inputs=%d:normalize=0:dropout_transition=0[ac]" % len(alabels))
        amap = ["-map", "[ac]"]
    cmd = ["ffmpeg", "-v", "error", "-y"] + inputs + ["-filter_complex", ";".join(fc), "-map", "[%s]" % last] + amap + \
          ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-c:a", "aac", "-b:a", "128k", "-shortest", str(dst)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    print("ПРЕВ'Ю:", dst if r.returncode == 0 else ("помилка ffmpeg: " + r.stderr[:1500]))
    if r.returncode == 0:      # готове відео ще раз через детектор голосу: чи лишились паузи
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(dst), "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                             capture_output=True).stdout
        au = np.frombuffer(raw, dtype=np.float32)
        q = [(round(a, 2), round(b - a, 2)) for a, b in engine.voice_map(au, thr=thr)["quiet"] if b - a >= 0.3]
        cuts = [round((ti.GetStart() - t0) / fps, 2) for ti in vis[1:]]
        q = [(x, d, "на склейці" if any(x - 0.05 <= c <= x + d + 0.05 for c in cuts) else "всередині") for x, d in q]
        print("ГОТОВЕ ВІДЕО: %.1f с, пауз ≥0,3 с: %d %s" % (len(au) / 16000, len(q), q[:10]))
