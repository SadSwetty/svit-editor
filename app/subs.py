"""
Svit Subs — рушій субтитрів для довгих доріжок.

Слухає трек (мову або спів) на Маці, розбиває слова на субтитри за змістом і паузами, рахує, коли кожен
з'являється і зникає, і готує рядки для DaVinci тим самим Svit-стилем, що й Svit Editor (textfx).
Свій текст пісні прив'язується до звуку. За бажанням Claude виправляє помилки розпізнавання й ділить
текст за змістом (це платно, решта — безкоштовно й локально).
"""
import base64
import io
import json
import re
import time
from pathlib import Path

import engine
import textfx

try:
    import svlog
    _log = svlog.log
except Exception:   # pragma: no cover
    _log = print

HOME = engine.HOME
CACHE = HOME / "subs"

# скільки тексту на екрані: макс. символів, макс. слів, макс. секунд, бажана довжина (частка від макс.)
DENSITY = {
    "words": {"chars": 16, "words": 3, "dur": 2.4, "target": 0.62, "cue": 0.4, "label": "1–3 слова"},
    "short": {"chars": 24, "words": 6, "dur": 3.6, "target": 0.7, "cue": 0.8, "label": "коротко"},
    "line": {"chars": 36, "words": 9, "dur": 5.0, "target": 0.72, "cue": 1.0, "label": "рядок"},
    "two": {"chars": 64, "words": 16, "dur": 7.0, "target": 0.75, "cue": 1.2, "label": "два рядки"},
}

# службові слова: на них рядок не закінчуємо («я йду до | хати» — погано)
FUNC = set("""
і й та а але або чи що щоб як коли де куди звідки бо адже якщо хоч хоча ніж мов наче ніби немов поки доки
в у з із зі зо до на по під над за про для від без через при між перед біля коло крізь серед після понад
не ні ж же б би то це цей ця ці той та ті мій моя мої твій твоя наш ваш їх його її свій своя які який яка
я ти він вона воно ми ви вони мене тебе мені тобі нас вас нам вам себе собі
и а но или что чтобы как когда где если хотя в во с со к ко на по под над за про для от без через при между
перед после не ни же бы ли то это этот эта мой моя твой наш ваш свой я ты он она мы вы они
the a an and or but nor so yet of to in on at for with from by as that than if into onto over under
about after before my your his her its our their i you he she we they is are was were be been am
""".split())
# слова, що тягнуться до попереднього («зроби ж», «прийшов би»)
CLITIC = {"ж", "же", "б", "би", "бы", "ли", "то"}

HALLU_STRONG = re.compile(r"dimatorzok|amara\.org|субтитр\w*\s+(зроб|створ|підгот|робив|делал|сделал)|"
                          r"редактор\s+субтитр|корректор\s+|продолжение\s+следует", re.I)
HALLU_WEAK = re.compile(r"дякую\s+за\s+перегляд|спасибо\s+за\s+просмотр|thanks?\s+(you\s+)?for\s+watching|"
                        r"підписуйтесь|подписывайтесь|subscribe", re.I)

LANGS = {"uk": "українська", "en": "англійська", "ru": "російська", "pl": "польська", "": "сама визначить"}
MODELS = {"small": "швидко", "medium": "збалансовано", "large-v3": "найточніше"}


# ======================================================================= звук

_AUDIO = {}


def audio16k(path, check=lambda: None):
    """Моно 16 кГц для розпізнавання і хвилі; останній трек тримаємо в пам'яті."""
    key = str(path)
    if _AUDIO.get("key") == key:
        return _AUDIO["y"]
    y = engine.decode_audio_16k(path, check)
    if y is None:
        raise RuntimeError("У файлі «%s» немає звуку, або його не вдалося прочитати." % Path(path).name)
    _AUDIO.clear()
    _AUDIO.update(key=key, y=y)
    return y


def track_info(path):
    """Назва, тривалість і хвиля (пікові рівні) для смуги перегляду."""
    import numpy as np
    y = audio16k(path)
    dur = len(y) / 16000.0
    n = 1400
    step = max(1, len(y) // n)
    m = y[: step * n].reshape(-1, step) if len(y) >= step * n else np.pad(y, (0, step * n - len(y))).reshape(-1, step)
    pk = np.abs(m).max(axis=1)
    top = float(np.percentile(pk, 99)) or 1.0
    peaks = [round(min(1.0, float(v) / top), 3) for v in pk]
    return {"path": str(path), "name": Path(path).stem, "duration": round(dur, 3), "peaks": peaks}


def preview_audio(path, out_dir, wav=False):
    """Легка копія звуку для програвача у вікні (AAC .m4a; якщо не вийде або wav=True — WAV). Повертає ім'я файлу."""
    import hashlib
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    st = Path(path).stat()
    h = hashlib.sha1(("%s|%s|%s" % (path, st.st_size, st.st_mtime)).encode("utf-8")).hexdigest()[:12]
    for ext in ((".wav",) if wav else (".m4a", ".wav")):
        p = out_dir / ("a_%s%s" % (h, ext))
        if p.exists() and p.stat().st_size > 1000:
            return p.name
    olds = sorted(out_dir.glob("a_*"), key=lambda x: x.stat().st_mtime)
    for old in olds[:-6]:                      # тримаємо кілька останніх доріжок, старі прибираємо
        try:
            old.unlink()
        except Exception:
            pass
    if not wav:
        p = out_dir / ("a_%s.m4a" % h)
        try:
            _encode_aac(path, p)
            if p.exists() and p.stat().st_size > 1000:
                return p.name
        except Exception as e:
            _log("subs: AAC для перегляду не вийшов (%r) — пишу WAV" % (e,))
        try:
            p.unlink()
        except Exception:
            pass
    p = out_dir / ("a_%s.wav" % h)
    _encode_wav(path, p)
    return p.name


def _encode_aac(src, dst):
    import av
    from fractions import Fraction
    inp = av.open(str(src))
    out = av.open(str(dst), "w", format="mp4")
    n = [0]

    def put(f):
        f.pts = n[0]
        f.time_base = Fraction(1, 44100)
        n[0] += f.samples
        for pkt in ost.encode(f):
            out.mux(pkt)
    try:
        ost = out.add_stream("aac", rate=44100)
        try:
            ost.layout = "mono"
        except Exception:
            pass
        try:
            ost.bit_rate = 96000
        except Exception:
            pass
        res = av.AudioResampler(format="fltp", layout="mono", rate=44100)
        for frame in inp.decode(inp.streams.audio[0]):
            frame.pts = None
            for f in res.resample(frame):
                put(f)
        try:
            for f in res.resample(None):
                put(f)
        except Exception:
            pass
        for pkt in ost.encode(None):
            out.mux(pkt)
    finally:
        out.close()
        inp.close()


def _encode_wav(src, dst):
    import wave
    import av
    c = av.open(str(src))
    try:
        res = av.AudioResampler(format="s16", layout="mono", rate=22050)
        with wave.open(str(dst), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(22050)
            for frame in c.decode(c.streams.audio[0]):
                for f in res.resample(frame):
                    w.writeframes(f.to_ndarray().tobytes())
    finally:
        c.close()


# ======================================================================= розпізнавання

def transcribe(path, model_name="medium", language="uk", kind="speech", prompt="", on_pct=lambda f, m: None,
               check=lambda: None):
    """Слова з часом: [{start,end,word}]. kind: speech (мова) або song (спів, без фільтра тиші)."""
    engine.ensure_model(model_name, lambda f, m: on_pct(0.02 + 0.1 * f, m), check)
    on_pct(0.12, "Читаю звук")
    y = audio16k(path, check)
    dur = len(y) / 16000.0
    from faster_whisper import WhisperModel
    on_pct(0.14, "Готую модель розпізнавання")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    song = kind == "song"
    kw = dict(language=language or None, word_timestamps=True, beam_size=5,
              vad_filter=(not song) and engine.has_vad(), condition_on_previous_text=not song)
    if prompt:
        kw["initial_prompt"] = prompt[:220]
    if song:
        kw["no_speech_threshold"] = 0.75
    segments, info = model.transcribe(y, **kw)
    words, prev = [], []
    t0 = time.time()
    for s in segments:
        check()
        txt = (s.text or "").strip()
        nsp = float(getattr(s, "no_speech_prob", 0) or 0)
        if HALLU_STRONG.search(txt) or (HALLU_WEAK.search(txt) and nsp > 0.35):
            _log("subs: пропускаю схоже на «галюцинацію» Whisper: %s" % txt[:80])
            continue
        if len(prev) >= 2 and all(p == txt for p in prev[-2:]) and \
                float(getattr(s, "compression_ratio", 0) or 0) > 2.2:
            continue                               # зациклився на одній фразі
        prev.append(txt)
        for w in s.words or []:
            t = (w.word or "").strip()
            if t:
                words.append({"start": float(w.start), "end": float(w.end), "word": t,
                              "p": round(float(getattr(w, "probability", 1) or 1), 3)})
        pct = min(1.0, s.end / max(dur, 1.0))
        el = time.time() - t0
        left = el / max(pct, 0.01) * (1 - pct) if pct > 0.03 else 0
        on_pct(0.15 + 0.83 * pct, "Слухаю · %s з %s%s" % (engine.hms(s.end), engine.hms(dur),
                                                         " · лишилось ~%s" % _mins(left) if left > 20 else ""))
    return clean_words(words, dur)


def _mins(sec):
    sec = int(sec)
    return "%d хв" % max(1, round(sec / 60.0)) if sec >= 90 else "%d с" % sec


def clean_words(words, dur=None):
    """Порядок, межі, надто довгі слова (Whisper любить «тягнути» слово через усю паузу)."""
    out = []
    for w in sorted(words, key=lambda x: x["start"]):
        st, en = float(w["start"]), float(w["end"])
        if out and st < out[-1]["start"]:
            st = out[-1]["start"]
        if en <= st:
            en = st + 0.12
        if en - st > 4.0:
            en = st + 4.0
        if dur:
            en = min(en, dur)
        out.append(dict(w, start=round(st, 3), end=round(en, 3)))
    return out


# ======================================================================= розбивка на субтитри

def _norm(w):
    return engine._norm_word(w)


def density_for(name, fmt):
    d = dict(DENSITY.get(name) or DENSITY["line"])
    W, H = textfx.canvas_size(fmt)
    if W > H:                                  # горизонтальний кадр — рядок довший
        d["chars"] = int(d["chars"] * (1.35 if name in ("line", "two") else 1.15))
    elif W == H:
        d["chars"] = int(d["chars"] * 1.1)
    return d


def split_words(words, density="line", fmt="9:16"):
    """Розумна розбивка слів на субтитри (динамічне програмування).
    Добре місце для межі: кінець речення, кома, пауза. Погане: після прийменника/сполучника, посеред швидкої
    фрази, надто довгий або надто короткий рядок. Повертає [{start,end,text,w0,w1}]."""
    n = len(words)
    if not n:
        return []
    d = density_for(density, fmt)
    maxc, maxw, maxd = d["chars"], d["words"], d["dur"]
    target = maxc * d["target"]
    lens = [len(w["word"]) for w in words]
    norm = [_norm(w["word"]) for w in words]
    INF = float("inf")
    best = [INF] * (n + 1)
    back = [0] * (n + 1)
    best[0] = 0.0
    for i in range(n):
        if best[i] == INF:
            continue
        chars, gmax = -1, 0.0
        for j in range(i + 1, min(n, i + maxw + 4) + 1):
            k = j - 1
            chars += lens[k] + 1
            if k > i:
                gmax = max(gmax, words[k]["start"] - words[k - 1]["end"])
            nw = j - i
            c = d["cue"]
            if chars > maxc:
                c += (0.6 if nw == 1 else 8.0) + (chars - maxc) * (0.2 if nw == 1 else 1.6)
            if nw > maxw:
                c += 6.0 * (nw - maxw)
            dev = (chars - target) / float(target)
            c += 2.2 * dev * dev
            dur = words[k]["end"] - words[i]["start"]
            if dur > maxd:
                c += (dur - maxd) * 3.0
            if gmax > 0.55:
                c += 6.0 + 10.0 * min(gmax, 3.0)        # усередині субтитру довга пауза — треба різати
            if j < n:
                last = words[k]["word"]
                gap = words[j]["start"] - words[k]["end"]
                if re.search(r"[.!?…]+[\"»”')]*$", last):
                    c -= 3.2
                elif re.search(r"[,;:—–-]+[\"»”')]*$", last):
                    c -= 1.6
                if gap >= 0.25:
                    c -= min(3.2, 0.8 + gap * 2.2)
                if norm[k] in FUNC and nw > 1:
                    c += 3.4
                elif norm[k] in FUNC:
                    c += 3.0
                if norm[j] in CLITIC:
                    c += 2.5
                if re.match(r"^\d", words[j]["word"]) and re.match(r"^\d", last):
                    c += 2.0
            if best[i] + c < best[j]:
                best[j] = best[i] + c
                back[j] = i
            if chars > maxc * 1.8 and nw > 1:
                break
    cuts, j = [], n
    while j > 0:
        cuts.append((back[j], j))
        j = back[j]
    cuts.reverse()
    cues = []
    for a, b in cuts:
        cues.append({"start": words[a]["start"], "end": words[b - 1]["end"],
                     "text": " ".join(w["word"] for w in words[a:b]), "w0": a, "w1": b})
    return finalize(cues)


def finalize(cues, lead=0.05, linger=0.4, min_dur=0.55, gap=0.03):
    """Час показу: трохи раніше слова, тримаємо ще мить після нього, без накладань, не коротше min_dur."""
    cues = sorted([dict(c) for c in cues if c.get("text", "").strip()], key=lambda c: c["start"])
    for i, c in enumerate(cues):
        prev_end = cues[i - 1]["end"] if i else 0.0
        c["start"] = round(max(prev_end + gap if i else 0.0, c["start"] - lead), 3)
        nxt = cues[i + 1]["start"] - lead if i + 1 < len(cues) else c["end"] + linger + 1
        en = min(c["end"] + linger, nxt - gap)
        if en - c["start"] < min_dur:
            en = min(c["start"] + min_dur, max(nxt - gap, c["end"]))
        c["end"] = round(max(en, c["start"] + 0.2), 3)
    return cues


def split_line_timed(cue, density, fmt):
    """Рядок пісні довший за вибрану щільність — ділимо тією самою розумною розбивкою; час слів усередині
    рядка — пропорційно їхній довжині."""
    d = density_for(density, fmt)
    words = cue["text"].split()
    if len(cue["text"]) <= d["chars"] * 1.15 and len(words) <= d["words"] + 1:
        return [cue]
    tot = float(sum(len(w) + 1 for w in words)) or 1.0
    st, en, acc, fake = cue["start"], cue["end"], 0.0, []
    for w in words:
        a = st + (en - st) * acc / tot
        acc += len(w) + 1
        fake.append({"start": a, "end": st + (en - st) * acc / tot - 0.001, "word": w})
    out = []
    for c in split_words(fake, density, fmt):
        out.append({"start": fake[c["w0"]]["start"], "end": fake[c["w1"] - 1]["end"], "text": c["text"]})
    return out


_TAG = re.compile(r"^(приспів|куплет|бридж|програш|вступ|кода|аутро|інтро|chorus|verse|bridge|intro|outro|"
                  r"pre-?chorus|hook|приспев)\s*\d*\s*[:.\-]?\s*(\(?x?\d\)?)?$", re.I)


def lyric_lines(text):
    """Рядки свого тексту: порожні й позначки [Приспів], «x2» пропускаємо; довгі рядки ділить split_line_timed."""
    out = []
    for ln in (text or "").splitlines():
        ln = re.sub(r"\s*\|+\s*", " ", ln.strip())
        ln = re.sub(r"\s*(\(\s*[x×]?\s*\d+\s*\)|\b[x×]\s*\d+)\s*$", "", ln, flags=re.I).strip()
        if ln and not re.fullmatch(r"[\[(].*[\])]", ln) and not _TAG.match(ln):
            out.append(ln)
    return out


def from_lyrics(lyrics, heard, duration, density, fmt):
    """Свій текст пісні: кожен рядок прив'язуємо до розпізнаних слів; повертає (cues, частка впізнаних слів)."""
    lines = lyric_lines(lyrics)
    if not lines:
        return [], 0.0
    res, ratio = engine.align_lyrics(lines, heard, 0.0, float(duration))
    res = [p for c in res for p in split_line_timed(c, density, fmt)]
    return finalize(res, linger=0.25), ratio


def style_text(text, upper=False, punct="keep"):
    """Як рядок піде на екран: великими, без ком/крапок (стиль TikTok) — питання й оклик лишаємо."""
    t = re.sub(r"\s+", " ", text or "").strip()
    if punct == "drop":
        t = re.sub(r"(?<!\d)[.,;:…]+(?!\d)", "", t)
        t = re.sub(r"\s+[—–-]\s+", " ", t)
        t = re.sub(r"\s+", " ", t).strip()
    if upper:
        t = t.upper()
    return t


# ======================================================================= Claude: виправити й поділити за змістом

POLISH_SYSTEM = """Ти — редактор субтитрів. Тобі дають сиру розшифровку з автоматичного розпізнавання (Whisper).
Твоє завдання — повернути той самий текст, поділений на субтитри, і виправити лише очевидні помилки розпізнавання.

Правила:
- НЕ переписуй і не скорочуй: зберігай слова й порядок мовця. Виправляй лише явно неправильно почуті слова,
  розділові знаки, великі літери, імена й назви (якщо зрозуміло з контексту).
- Слова-паразити («ееее», «ммм») можна прибрати; повтори-запинки («я я я піду») — скоротити до одного.
- Кожен субтитр — завершений шматок думки, який читається за один погляд. Не закінчуй субтитр прийменником,
  сполучником чи часткою («до», «і», «що», «не»).
- Довжина субтитру: {density}.
- Мова — як у розшифровці. Не перекладай.
Відповідай ЛИШЕ JSON: {{"lines": ["субтитр 1", "субтитр 2", ...]}}"""

DENSITY_TEXT = {
    "words": "1–3 слова, до ~16 символів (динамічний стиль TikTok)",
    "short": "коротко, до ~24 символів",
    "line": "один рядок, до ~36 символів (у горизонтальному кадрі до ~48)",
    "two": "до двох рядків, до ~64 символів",
}


def _chunks_for_claude(cues, words, max_words=900):
    """Шматки по межах субтитрів, щоб кожен запит був невеликим, а вирівнювання — точним."""
    out, cur = [], []
    for c in cues:
        cur.append(c)
        if sum(cc["w1"] - cc["w0"] for cc in cur) >= max_words:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return [(ch[0]["w0"], ch[-1]["w1"]) for ch in out]


def polish_estimate(words, model):
    chars = sum(len(w["word"]) + 1 for w in words)
    tin = int(chars / 2.6) + 700 * max(1, chars // 6000 + 1)
    tout = int(chars / 2.4) + 200
    usd = engine.price_of(model, tin, tout)
    return {"usd": round(usd, 4), "tokens": max(1, int(round(usd * engine.TOKENS_PER_USD))) if usd else 0}


def polish(words, cues, density, fmt, model="claude-sonnet-5-5", on_pct=lambda f, m: None, check=lambda: None):
    """Claude виправляє помилки й ділить текст за змістом; час беремо з розпізнаних слів (align)."""
    import anthropic
    key = engine.load_cfg().get("api_key", "")
    if not key:
        raise RuntimeError("Щоб Claude підправив текст, потрібен ключ Claude API — встав його у Svit Editor.")
    client = anthropic.Anthropic(api_key=key)
    spans = _chunks_for_claude(cues, words)
    system = POLISH_SYSTEM.format(density=DENSITY_TEXT.get(density, DENSITY_TEXT["line"]))
    out, spent = [], 0.0
    for k, (a, b) in enumerate(spans):
        check()
        on_pct(k / float(len(spans)), "Claude читає текст · частина %d з %d" % (k + 1, len(spans)))
        part = words[a:b]
        raw = " ".join(w["word"] for w in part)
        text = ""
        with client.messages.stream(model=model, max_tokens=16000, system=system,
                                    messages=[{"role": "user", "content": "Розшифровка:\n\n" + raw}],
                                    extra_body={"output_config": {"effort": "low"}}) as st:
            for t in st.text_stream:
                check()
                text += t
            final = st.get_final_message()
        try:
            u = final.usage
            spent += engine.price_of(model, int(u.input_tokens or 0), int(u.output_tokens or 0))
        except Exception:
            pass
        lines = _parse_lines(text)
        if not lines:
            _log("subs: Claude не повернув рядків для частини %d — лишаю як було" % (k + 1))
            out += [c for c in cues if c["w0"] >= a and c["w1"] <= b]
            continue
        st0 = part[0]["start"]
        en0 = part[-1]["end"]
        res, ratio = engine.align_lyrics(lines, part, st0, en0)
        _log("subs: Claude частина %d: рядків %d, збіг слів %.0f%%" % (k + 1, len(lines), ratio * 100))
        if ratio < 0.35:                         # Claude переписав надто сильно — не віримо
            out += [c for c in cues if c["w0"] >= a and c["w1"] <= b]
            continue
        out += [{"start": max(st0, r["start"]), "end": min(en0 + 0.5, r["end"]), "text": r["text"]} for r in res]
    if spent:
        engine.add_spend(spent)
    on_pct(1.0, "Готово")
    return finalize(out), spent


def _parse_lines(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    m = re.search(r"\{.*\}", t, re.S)
    if m:
        try:
            v = json.loads(m.group(0))
            return [str(x).strip() for x in v.get("lines", []) if str(x).strip()]
        except Exception:
            pass
    return [ln.strip(" -•") for ln in t.splitlines() if ln.strip(" -•") and not ln.strip().startswith(("{", "}"))]


# ======================================================================= вихід

def fmt_ts(t):
    return engine.fmt_ts(t)


def write_srt(cues, path, upper=False, punct="keep"):
    lines = []
    for i, c in enumerate(cues, 1):
        t = style_text(c["text"].replace("*", ""), upper, punct)
        lines.append("%d\n%s --> %s\n%s\n" % (i, fmt_ts(c["start"]), fmt_ts(c["end"]), t))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    return str(path)


def build_items(cues, style, fmt, mode, out_dir, upper=False, punct="keep", res="hd"):
    """Рядки для DaVinci: Text+ (параметри), картинки PNG або лише .srt."""
    W, H = textfx.canvas_size(fmt)
    if res == "4k":
        W, H = W * 2, H * 2
    st = dict(style or {})
    st["upper"] = False
    st["as_image"] = mode == "img"
    lines = [{"start": c["start"], "end": c["end"], "text": style_text(c["text"], upper, punct)} for c in cues]
    if mode == "srt":
        return []
    return textfx.render_items(lines, st, W, H, out_dir)


def render_cue(text, style, fmt, height=520):
    """Субтитр на прозорому тлі для перегляду (те саме малювання, що й у DaVinci)."""
    W, H = textfx.canvas_size(fmt)
    sc = height / float(H)
    pw, ph = max(2, int(W * sc)), int(height)
    k = max(1.0, H / 1100.0)
    rw, rh = int(W / k), int(H / k)
    img = textfx.render(text or " ", style, rw, rh).resize((pw, ph))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def save_project(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def load_project(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None
