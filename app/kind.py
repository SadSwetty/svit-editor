"""Що це за відео — безкоштовно, без Claude, за кілька секунд.

Слухаємо по шматку (до 30 с) з кожного відео й трек, якщо він є:
  - скільки там мови (Silero VAD, той самий, що в розпізнаванні);
  - чи це музика (рівний ритм ударів, гучно, мало тиші);
  - чи звучить у відео саме цей трек (той самий пошук, що для ліпсінку).
З цього — тип монтажу: розмова / ліпсінк під трек / концерт / влог / нарізка.
Помилитись може, тому у вікні це один рядок «Розпізнав: …» з кнопкою «змінити»."""
import hashlib
import json
import time
from pathlib import Path

import numpy as np

KINDS = {
    "talk": "розмовне відео",
    "promo": "ліпсінк / кліп під трек",
    "concert": "концерт",
    "vlog": "влог",
    "trend": "тренд",
    "plain": "нарізка",
}
MAX_CLIPS = 12
SAMPLE = 12.0     # с з кожного відео: 4K з повільного диска читається ~6 с на файл, а не хвилину
_CACHE = {}


def _sample(path, sr, secs=SAMPLE, dur=None, start=None):
    """Шматок звуку з середини файлу (моно, float32). None — звуку нема."""
    import av
    try:
        c = av.open(str(path))
    except Exception:
        return None
    try:
        if not c.streams.audio:
            return None
        st = c.streams.audio[0]
        if dur is None:
            dur = float(c.duration or 0) / 1e6 if c.duration else 0.0
        if start is None:
            start = max(0.0, (dur - secs) / 2.0) if dur else 0.0
        if start > 1.0:
            try:
                c.seek(int(start * 1e6), any_frame=False, backward=True)
            except Exception:
                start = 0.0
        res = av.AudioResampler(format="s16", layout="mono", rate=sr)
        out, got, t0 = [], 0, None
        need = int(secs * sr)
        for fr in c.decode(st):
            if fr.time is not None and fr.time < start - 0.05:
                continue
            if t0 is None:
                t0 = fr.time
            for f in res.resample(fr):
                a = f.to_ndarray().ravel()
                out.append(a)
                got += len(a)
            if got >= need:
                break
        if not out:
            return None
        return (np.concatenate(out)[:need].astype(np.float32) / 32768.0)
    except Exception:
        return None
    finally:
        c.close()


def _levels(y, sr):
    """Гучність кожні 50 мс, дБ."""
    n = int(sr * 0.05)
    k = len(y) // n
    if k < 4:
        return np.array([-90.0])
    r = np.sqrt((y[:k * n].reshape(k, n) ** 2).mean(axis=1)) + 1e-6
    return 20 * np.log10(r)


def _musicness(y, sr):
    """Наскільки це музика: рівний ритм ударів (автокореляція огинаючої на темпах 60–180 BPM)
    і стійка гармонія. Мова дає 0.1–0.3, пісня з барабанами — 0.5+."""
    import music
    if len(y) < sr * 6:
        return 0.0
    yy = y if sr == music.SR else np.interp(np.arange(0, len(y), sr / music.SR), np.arange(len(y)), y).astype(np.float32)
    env = music.onset_envelope(yy).astype(np.float64)
    fps = music.SR / music.HOP
    env = env - env.mean()
    if not env.any():
        return 0.0
    ac = np.correlate(env, env, mode="full")[len(env) - 1:]
    ac = ac / (ac[0] or 1.0)
    lo, hi = int(fps * 60 / 180), int(fps * 60 / 60)
    seg = ac[lo:hi + 1]
    if not len(seg):
        return 0.0
    i = int(np.argmax(seg)) + lo
    beat = float(ac[i])
    # підтвердження: на подвійному періоді теж пік (такт), а не випадковий збіг
    j = min(len(ac) - 1, 2 * i)
    beat2 = float(ac[max(0, j - 2):j + 3].max())
    ch = music.chroma(yy)
    # стійкість гармонії: сусідні кадри схожі (тримається акорд), у мові нота стрибає
    if len(ch) > 20:
        a, b = ch[:-4], ch[4:]
        num = (a * b).sum(axis=1)
        den = np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1) + 1e-6
        tonal = float(np.median(num / den))
    else:
        tonal = 0.0
    return round(max(0.0, 0.55 * beat + 0.25 * beat2 + 0.35 * max(0.0, tonal)), 3)


def _speech(y16):
    """Частка мови. Silero (як у розпізнаванні); якщо його нема (старі Intel-Маки без onnxruntime) —
    за гучністю: острови звуку з паузами між ними."""
    import engine
    n = len(y16) / 16000.0 or 1.0
    sp = engine.silero_speech(y16)
    if sp is not None:
        return sum(b - a for a, b in sp) / n
    try:
        em = engine.energy_map(y16)
        return 0.9 * sum(b - a for a, b in em.get("islands", [])) / n
    except Exception:       # noqa: BLE001
        return 0.0


def clip_features(path, dur=None, track=None, offset=0.0):
    """Шматок SAMPLE с з відео — один раз прочитаний; ознаки кешуються на диску (повторно — миттєво)."""
    import acache
    import engine
    import music
    dur = float(dur or 0)
    start = float(offset or 0) + (max(0.0, (dur - SAMPLE) * 0.4) if dur else 0.0)
    tag = "kind_%d" % int(start * 10)
    f = acache.get(path, tag)
    env = acache.get(path, tag + "_env")
    ch = acache.get(path, tag + "_ch")
    if not isinstance(f, dict) or (track is not None and (env is None or ch is None) and f.get("audio")):
        y = _sample(path, music.SR, secs=SAMPLE, dur=dur or None, start=start)
        if y is None or len(y) < music.SR * 2:
            return acache.put(path, tag, {"audio": False})
        y16 = np.interp(np.arange(0, len(y), music.SR / 16000.0), np.arange(len(y)), y).astype(np.float32)
        speech = _speech(y16)
        lv = _levels(y16, 16000)
        f = acache.put(path, tag, {"audio": True, "speech": round(speech, 3), "loud": round(float(np.median(lv)), 1),
                                   "quiet": round(float((lv < -45).mean()), 3), "music": _musicness(y, music.SR),
                                   "sec": round(len(y) / music.SR, 1)})
        env = acache.put(path, tag + "_env", music.onset_envelope(y).astype(np.float32))
        ch = acache.put(path, tag + "_ch", music.chroma(y).astype(np.float32))
    f = dict(f)
    if track is not None and f.get("audio") and env is not None and ch is not None:
        m = music.find_track([track], {"env": env, "chroma": ch}, min_conf=1.6)
        f["match"] = round(m[2], 2) if m else 0.0
    return f


def clip_class(f, has_track):
    if not f.get("audio"):
        return "silent"
    if has_track and f.get("match", 0) >= 1.6:
        return "song"
    if f["speech"] < 0.7 and ((f["music"] >= 0.45 and f["loud"] > -30) or
                              (f["music"] >= 0.2 and f["loud"] > -22 and f["quiet"] < 0.05)):
        return "music"      # рівний ритм — або просто гучно й без пауз (зал, стиснутий звук концерту)
    if f["speech"] >= 0.4:
        return "speech"
    return "ambient"


_SONG_WORDS = ("плейбек", "playback", "мінус", "minus", "instrumental", "інструментал", "master", "мастер",
               "пісня", "сингл", "single")


def _songish_name(path):
    """Назва файлу чи папки прямо каже, що це пісня/фонограма."""
    low = str(path).lower().replace("\\", "/")
    return any(w in low for w in _SONG_WORDS)


def _duration(path):
    import av
    try:
        with av.open(str(path)) as c:
            return float(c.duration or 0) / 1e6
    except Exception:
        return 0.0


def track_features(path):
    """Трек: це пісня чи запис голосу (мікрофон)?"""
    import engine
    import music
    y = _sample(path, 16000, secs=60)
    if y is None:
        return None
    speech = _speech(y)
    mus = _musicness(y, 16000)
    if speech >= 0.45 and mus < 0.45:
        # співаний вокал з тихим акомпанементом VAD теж бере за мову — перевіряю ще інші місця треку
        try:
            dur = _duration(path)
            for frac in (0.25, 0.75):
                if dur and dur > 40:
                    y2 = _sample(path, 16000, secs=20, dur=dur, start=max(0.0, dur * frac - 10))
                    if y2 is not None:
                        mus = max(mus, _musicness(y2, 16000))
        except Exception:
            pass
    t = {"speech": round(speech, 3), "music": round(float(mus), 3)}
    t["voice"] = bool(t["speech"] >= 0.45 and t["music"] < 0.45 and not _songish_name(path))
    try:
        t["feats"] = None if t["voice"] else music.song_features(path)
    except Exception:
        t["feats"] = None
    return t


def _key(sources, track):
    h = hashlib.sha1()
    for s in sources:
        p = s.get("path") or ""
        try:
            stt = Path(p).stat()
            h.update(f"{p}|{stt.st_size}|{int(stt.st_mtime)}|{s.get('offset', 0)}|{s.get('duration', 0)}".encode())
        except OSError:
            h.update(p.encode())
    if track:
        h.update(("T" + str(track)).encode())
    return h.hexdigest()


def detect(sources, track=None, log=lambda m: None, check=lambda: None):
    """sources — [{path, duration, name}], track — шлях до треку або None.
    Повертає {kind, label, line, why, stats}."""
    srcs = [s for s in sources if s.get("path") and Path(s["path"]).exists()]
    if not srcs:
        return {"kind": "plain", "label": KINDS["plain"], "line": "немає відео, які можна послухати", "why": "", "stats": {}}
    key = _key(srcs, track)
    if key in _CACHE:
        return _CACHE[key]
    t0 = time.time()
    tf = track_features(track) if track and Path(track).exists() else None
    if len(srcs) > MAX_CLIPS:     # рівномірно по всьому матеріалу
        idx = np.linspace(0, len(srcs) - 1, MAX_CLIPS).round().astype(int)
        pick = [srcs[i] for i in sorted(set(idx))]
    else:
        pick = srcs
    feats = []
    for s in pick:
        check()
        f = clip_features(s["path"], s.get("duration"), track=(tf or {}).get("feats"), offset=s.get("offset") or 0)
        f["name"] = s.get("name") or Path(s["path"]).name
        f["dur"] = float(s.get("duration") or f.get("sec") or 0)
        f["cls"] = clip_class(f, bool(tf and tf.get("feats")))
        feats.append(f)
    n = len(feats) or 1
    cnt = {c: sum(1 for f in feats if f["cls"] == c) for c in ("song", "music", "speech", "ambient", "silent")}
    if tf and tf.get("voice") and (cnt["music"] + cnt["song"]) / n >= 0.4:
        # у відео переважно жива музика — тоді трек поруч майже напевно пісня, а не мікрофон розмови
        log(f"Трек схожий на голос (мова {tf['speech']}, музичність {tf['music']}), але у відео жива музика — вважаю його піснею")
        tf["voice"] = False
        try:
            import music
            tf["feats"] = music.song_features(track)
        except Exception:
            tf["feats"] = None
        if tf.get("feats"):
            for src, f in zip(pick, feats):
                check()
                g = clip_features(src["path"], src.get("duration"), track=tf["feats"], offset=src.get("offset") or 0)
                f.update({k: v for k, v in g.items() if k not in ("name", "dur")})
                f["cls"] = clip_class(f, True)
            cnt = {c: sum(1 for f in feats if f["cls"] == c) for c in ("song", "music", "speech", "ambient", "silent")}
    share = {c: cnt[c] / n for c in cnt}
    durs = sorted(f["dur"] for f in feats if f["cls"] == "speech")
    med_speech = durs[len(durs) // 2] if durs else 0.0
    tname = Path(track).stem if track else ""
    if tf and tf.get("voice"):
        kind, why = "talk", f"трек «{tname}» — це запис голосу, а не пісня: звук розмови візьму з нього"
    elif tf and share["song"] >= 0.3:
        kind, why = "promo", f"у {cnt['song']} з {n} відео звучить «{tname}» — ліпсінк під трек"
    elif share["music"] >= 0.5:
        kind, why = "concert", f"у {cnt['music']} з {n} відео гучна жива музика"
    elif share["speech"] >= 0.6 and med_speech >= 15:
        kind, why = "talk", f"у {cnt['speech']} з {n} відео говорять у камеру"
    elif share["speech"] >= 0.2:
        kind, why = "vlog", f"мова в {cnt['speech']} з {n} відео, решта — живі кадри"
    elif tf:
        kind, why = "promo", f"трек «{tname}», у відео його не чути — кліп під трек"
    else:
        kind, why = "plain", "у відео майже нема мови й музики — нарізка під настрій"
    res = {"kind": kind, "label": KINDS[kind], "line": why,
           "stats": {"n": n, "of": len(srcs), "counts": cnt, "track_voice": bool(tf and tf.get("voice")),
                     "sec": round(time.time() - t0, 1)},
           "clips": [{k: f.get(k) for k in ("name", "cls", "speech", "music", "loud", "match")} for f in feats]}
    log("Розпізнав тип: %s — %s (%s; %.1f с)" % (KINDS[kind], why,
        ", ".join(f"{c} {cnt[c]}" for c in cnt if cnt[c]), time.time() - t0))
    _CACHE[key] = res
    return res


def apply(kind, st):
    """Налаштування під тип (лише ті, що тип визначає; решту автор міняє сам)."""
    st = dict(st)
    st["talk_mode"] = kind == "talk"
    st["agent"] = kind if kind in ("promo", "concert", "vlog", "trend") else ""
    if kind == "talk":
        st.update(transcribe=True, cut_bad=True, frames=True, subtitles=True)
    elif kind in ("vlog", "trend"):
        st["transcribe"] = True
    if kind == "promo" and st.get("music_on"):
        st["lip_auto"] = True
    if kind not in ("vlog", "plain", "trend"):
        st["story_on"] = False      # «Історія за змістом» для цього типу схована у вікні — і не діє
    if kind == "talk":
        st["cinematic"] = False
    return st
