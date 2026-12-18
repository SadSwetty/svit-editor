"""
Svit Editor — рушій монтажу.

Аналізує матеріал (слова, енергія звуку, кадри), рахує ціну, просить Claude скласти
план монтажу і повертає готовий план для DaVinci. Прогрес і скасування — через callback.
"""
import base64
import io
import json
import math
import os
import re
import sys
import time
from pathlib import Path

try:
    import svlog
    _log = svlog.log
    _tblock = svlog.trace_block
except Exception:   # pragma: no cover
    _log = print
    _tblock = lambda *a, **k: None

HOME = Path.home() / ".svit-editor"
CONFIG = HOME / "config.json"

MAX_FRAMES = 400             # кадрів на весь матеріал (йдуть листами по 4)
FRAME_STEP_SEC = 2.0        # мінімальний крок між кадрами
FRAME_SIZE = 384
MAX_REF_SIZE = 1568
CONTEXT_LIMIT = 180_000   # з запасом від вікна моделі

# Внутрішня валюта Svit Editor: скільки токенів показуємо за $1 реальних витрат на Claude.
# Продаж 1000 токенів за $5 = націнка ×5. Щоб змінити курс — поміняй це число.
TOKENS_PER_USD = 1000

# ціна за 1 млн токенів, USD: (вхід, вихід); для Haiku — дві ціни залежно від довжини запиту
PRICES = {
    "claude-sonnet-5-5": {"in": 2.0, "out": 10.0},
    "claude-opus-5-5": {"in": 4.0, "out": 20.0},
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50, "in_long": 0.50, "out_long": 2.50,
                         "long_from": 100_000},
}

# швидкість розпізнавання слів: секунд роботи на 1 секунду відео (CPU Mac, приблизно)
WHISPER_SPEED = {"small": 0.10, "medium": 0.22, "large-v3": 0.50, "large-v3-turbo": 0.20, "parakeet": 0.45}
# на відеокарті NVIDIA (CUDA, Windows) розпізнавання в рази швидше
WHISPER_SPEED_GPU = {"small": 0.015, "medium": 0.03, "large-v3": 0.05, "large-v3-turbo": 0.025, "parakeet": 0.30}
# «crisper» — це не модель faster-whisper: для пісень і всього іншого, де потрібен Whisper, беремо large-v3
FW_ALIAS = {"crisper": "large-v3", "parakeet": "large-v3"}


def whisper_speed(model_name):
    table = WHISPER_SPEED_GPU if cuda_ok() else WHISPER_SPEED
    return table.get(model_name or "medium", table["medium"])


PACE_TEXT = {
    "fast": "ШВИДКА (TikTok/Reels): шматки здебільшого 1–2.5 с, склейки на біт і акценти, мінімум пауз; "
            "для мовлення став tighten: true.",
    "normal": "НОРМАЛЬНА: шматки 3–6 с, ритм тримається; паузи довші за секунду прибирай (tighten: true для мовлення).",
    "slow": "ПОВІЛЬНА (YouTube/влог): довгі плани 6–20 с, зберігай природні паузи й дихання розмови; "
            "tighten лише для дуже довгих пауз; без хаотичних склейок.",
}
SEG_LEN = {"fast": 1.8, "normal": 4.5, "slow": 12.0}


def motion_max(strength):
    """Наскільки сильним буде плавний рух при динамічному зумі (0.02…0.15 = 2…15%)."""
    return 0.02 + max(0, min(100, float(strength))) / 100.0 * 0.13


def zoom_text(s):
    crop = s.get("zoom_crop", True)
    dyn = s.get("zoom_dynamic", True)
    out = []
    if crop:
        out.append("КАДРУВАННЯ увімкнене: для кожного шматка можна задати статичний zoom (1.0–1.6) і pan_x/pan_y, "
                   "щоб тримати в кадрі головне (людину, сцену). Це просто кадр, не ефект.")
    else:
        out.append("КАДРУВАННЯ вимкнене: zoom 1.0, pan_x і pan_y 0.")
    if dyn:
        d = motion_max(s.get("zoom_strength", 35))
        out.append(f"ДИНАМІЧНИЙ ЗУМ увімкнений: на КОЖНОМУ шматку задай ЛЕГКИЙ плавний рух — "
                   f"zoom_end відрізняється від zoom на 0.02–{d:.2f} (повільний наїзд або від'їзд), щоб картинка жила. "
                   f"Рух має бути ледь помітним. НЕ ріж один план на шматки заради зуму.")
    else:
        out.append("ДИНАМІЧНИЙ ЗУМ вимкнений: zoom_end не використовуй.")
    return " ".join(out)


VIDEO_GAP = 3.5   # пауза між роликами на спільному таймлайні, с

FX_INFO = {
    "shake": "легкий поштовх кадру (без обертання) — на ударах, дропах, криках залу",
    "flash": "спалах (різке висвітлення, що згасає) на початку шматка — сильні долі, різкі зміни, кульмінації",
    "fade_in": "проявлення з темряви — початок ролика, нова частина, тиша перед дропом",
    "blur_in": "вхід з розмиття — початок ролика або нової частини, мрійливі моменти",
    "rgb": "RGB-розшарування (глітч) на початку шматка — різкі склейки, біт, тривога, цифрова естетика",
    "glow": "світіння — сцена, світло, прожектори, вечірні кадри",
    "bw": "чорно-біле — драматичні, ностальгічні, контрастні моменти",
    "grain": "плівкове зерно — атмосфера, документальність",
}

TRANS_INFO = {
    "zoom": "наїзд-перехід: кінець плану різко наближається з розмиттям, новий виїжджає з наближення — енергійно, на біт",
    "whip": "свайп (whip pan): кадр різко «змахується» вбік з розмиттям руху — динаміка, зміна місця",
    "dip": "затемнення: через чорне — зміна частини, пауза, lost wave, драма",
    "white": "через біле (спалах-перехід) — кульмінація, дроп, яскраві зміни",
    "glitch": "глітч: кольори розшаровуються і смикаються — цифрова естетика, агресивний біт",
    "blur": "через розмиття — м'яко, мрійливо, спогад",
}


def tr_text(s):
    allowed = [f for f in (s.get("tr_allowed") or []) if f in TRANS_INFO]
    if not s.get("tr_on") or not allowed:
        return "ВИМКНЕНІ: поле tr не використовуй (усі склейки прямі)."
    lines = "; ".join(f"{f} — {TRANS_INFO[f]}" for f in allowed)
    return (f"УВІМКНЕНІ. Дозволені: {lines}. Поле tr у шматку — перехід З ПОПЕРЕДНЬОГО шматка в цей. "
            f"Більшість склейок — прямі (без tr); перехід став приблизно на кожну 3–5-ту склейку: на сильних "
            f"долях, зміні частини пісні, зміні місця чи настрою. Не став tr на першому шматку відео.")


LOOKS = {
    "vhs": ("Касета VHS", "розмиті кольори, що «з'їжджають», смуга трекінгу, тремтіння, шум; монтаж як домашній архів або кліп 90-х"),
    "camcorder": ("Камкордер 90-х", "Hi8/MiniDV: трохи м'яко, теплі кольори, легке розшарування; аматорська зйомка, бекстейдж, тусовка"),
    "film8": ("Плівка 8 мм", "сімейна хроніка: тепло, сильне зерно, віньєтка, мерехтіння і хитання кадру"),
    "film16": ("Плівка 16 мм", "інді-кіно, документалістика: м'яке зерно, теплі кольори, легке мерехтіння"),
    "crt": ("Старий телевізор", "рядки розгортки, сильна віньєтка, світіння екрана, холодний відтінок"),
    "lostwave": ("Lost wave", "вицвілі, розмиті, «знайдені» кадри: підняті чорні, м'який фокус, світіння, тривожна ностальгія"),
    "bwfilm": ("Старе ч/б кіно", "чорно-біле, контрастно, сильне мерехтіння і зерно, віньєтка"),
    "dream": ("Vaporwave / мрія", "рожево-бузковий відтінок, сильне світіння, м'якість; dreamcore, vaporwave"),
}


def look_text(s):
    lk = s.get("look") or "none"
    opts = "; ".join(f"{k} — {v[0]}: {v[1]}" for k, v in LOOKS.items())
    if lk in LOOKS:
        return (f"ЗАДАНИЙ АВТОРОМ: {lk} ({LOOKS[lk][0]}) — накладається на весь ролик автоматично. "
                f"Монтуй у дусі цієї фактури: {LOOKS[lk][1]}. Поле look не потрібне.")
    if lk == "auto":
        return (f"ОБИРАЄШ ТИ: для кожного відео постав поле look — одне з: {opts}; або \"none\", якщо вінтаж "
                f"не пасує. Орієнтуйся на запит, референси й настрій матеріалу.")
    return (f"ВИМКНЕНО. Став поле look у відео ТІЛЬКИ якщо автор прямо просить таку фактуру в запиті "
            f"(можливі: {opts}).")


def fx_text(s):
    allowed = [f for f in (s.get("fx_allowed") or []) if f in FX_INFO]
    if not s.get("fx_on") or not allowed:
        return "ВИМКНЕНІ: поле fx не використовуй."
    lines = "; ".join(f"{f} — {FX_INFO[f]}" for f in allowed)
    return (f"УВІМКНЕНІ. Дозволені: {lines}. Додавай їх полем fx (список, максимум 2 на шматок) там, де вони "
            f"підсилюють момент і ритм; не на кожному шматку — приблизно на кожному 3–4-му. "
            f"Якщо є референси — повторюй їхню манеру.")


def cinematic_text(s):
    if not s.get("cinematic"):
        return "вимкнено."
    c = max(0, min(100, int(_f(s.get("cinematic_level", 60), 60))))
    lvl = ("легкий" if c <= 35 else "виразний" if c <= 70 else "повний — як у кіно")
    return (f"УВІМКНЕНО ({c}/100, {lvl}). Монтуй як кліп / кіно, а не як TikTok-нарізку: "
            "довші мотивовані плани, що «дихають»; повільні плавні наїзди замість різких зумів; композиція "
            "(правило третин, повітря в кадрі); загальний → середній → крупний на емоції; склейки на дії, на "
            "фразах і рядках пісні, а не на кожному ударі; найкращі крупні плани — на ключові рядки й приспів; "
            "B-roll і деталі (руки, світло, силует) між куплетами; переходи — рідко, м'які (dip, blur); жодних "
            "різких трясок. Якщо матеріал — кілька дублів однієї пісні (кліп, лірик-відео), обирай для кожного "
            "рядка найкращий дубль і найкращий ракурс, чергуй дублі, щоб кожна склейка давала новий кадр.")


def abstract_text(a):
    a = max(0, min(100, int(_f(a, 25))))
    if a <= 15:
        lvl = ("КЛАСИКА: чиста, логічна розповідь; хронологія і зрозумілість; жодних експериментів, "
               "правила монтажу — суворо.")
    elif a <= 40:
        lvl = ("ТРОХИ ТВОРЧОСТІ: основа класична, але додавай 1–2 знахідки на ролик — склейку за формою "
               "(match cut), контраст «тиша → вибух», несподіваний перший кадр.")
    elif a <= 65:
        lvl = ("ТВОРЧО: асоціативний монтаж — поєднуй кадри за формою, кольором, рухом, змістом; можна "
               "нелінійно (фінал на початку, флешбеки); контрапункт між звуком і картинкою; варіюй ритм "
               "сміливо (довгий план → серія мікрошматків). Кожен ролик має мати ідею, яку можна назвати.")
    elif a <= 85:
        lvl = ("ЕКСПЕРИМЕНТ: кліпове й артхаусне мислення — монтаж атракціонів (Ейзенштейн), ефект Кулешова, "
               "свідомі jump cut'и, ритмічні «заїкання» склейок на біт, різкі контрасти масштабу, "
               "розірвана хронологія, візуальні рими. Правила монтажу можна ламати, але кожне порушення — "
               "навмисне і з ідеєю.")
    else:
        lvl = ("АБСТРАКЦІЯ: максимальна свобода — монтаж як сон, пам'ять або знайдена плівка; lost wave, "
               "dreamcore, глітч, ліричні «порожні» кадри (деталі, світло, руки, натовп у розфокусі), "
               "тягучі плани поруч із кадрами на 1 удар, повторювані мотиви (різні моменти з однаковою формою). "
               "Сенс — у настрої та ритмі, не в сюжеті. Але все одно без повторів тих самих моментів.")
    return f"{a}/100 — {lvl}"


class Cancelled(Exception):
    pass


def price_of(model, tin, tout):
    p = PRICES.get(model, PRICES["claude-sonnet-5-5"])
    if "long_from" in p and tin > p["long_from"]:
        return tin / 1e6 * p["in_long"] + tout / 1e6 * p["out_long"]
    return tin / 1e6 * p["in"] + tout / 1e6 * p["out"]


def load_cfg():
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_cfg(cfg):
    HOME.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        CONFIG.chmod(0o600)
    except Exception:
        pass


def add_spend(usd):
    cfg = load_cfg()
    month = time.strftime("%Y-%m")
    spend = cfg.get("spend", {})
    spend[month] = round(spend.get(month, 0.0) + usd, 4)
    cfg["spend"] = spend
    save_cfg(cfg)
    return spend[month]


def hms(t):
    t = int(t)
    return f"{t // 3600:01}:{t % 3600 // 60:02}:{t % 60:02}"


# ======================================================================= аналіз

def has_vad():
    """Фільтр тиші faster-whisper потребує onnxruntime — на старих / Intel-Маках його може не бути."""
    try:
        import onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


WHISPER_BYTES = {"tiny": 75_000_000, "base": 145_000_000, "small": 484_000_000, "medium": 1_530_000_000,
                 "large-v3": 3_090_000_000, "large-v3-turbo": 1_620_000_000}


def _model_dir(name):
    name = FW_ALIAS.get(name, name)
    repo = "Systran/faster-whisper-" + name
    try:
        from faster_whisper.utils import _MODELS
        repo = _MODELS.get(name, repo)
    except Exception:
        pass
    return Path.home() / ".cache" / "huggingface" / "hub" / ("models--" + repo.replace("/", "--"))


def model_ready(name):
    d = _model_dir(name)
    return any(d.glob("snapshots/*/model.bin")) and not any(d.glob("blobs/*.incomplete"))


def ensure_model(name, on_progress, check=lambda: None):
    """Модель розпізнавання мови не ставиться наперед — завантажуємо її, коли вона вперше потрібна.
    on_progress(частка, повідомлення)."""
    name = FW_ALIAS.get(name, name)
    if model_ready(name):
        return
    import threading
    err = []

    def dl():
        try:
            from faster_whisper.utils import download_model
            download_model(name)
        except Exception as e:      # noqa: BLE001
            err.append(e)
    th = threading.Thread(target=dl, daemon=True)
    th.start()
    total = WHISPER_BYTES.get(name, 1_500_000_000)
    d = _model_dir(name)
    _log(f"Завантажую модель мови «{name}» (вперше)")
    while th.is_alive():
        check()
        got = sum(f.stat().st_size for f in d.rglob("*") if f.is_file()) if d.exists() else 0
        on_progress(min(0.99, got / total),
                    f"Завантажую модель мови · {got // 1048576} з {total // 1048576} МБ (лише перший раз)")
        time.sleep(0.5)
    if err:
        raise RuntimeError("Не вдалося завантажити модель розпізнавання мови. Перевір інтернет і спробуй ще раз.") \
            from err[0]


# ---------------------------------------------------------------- вільні моделі для розмовного відео
# Parakeet TDT 0.6B v3 — NVIDIA, CC BY 4.0. «Лінійка» w2v-bert-2.0-uk — Yehor Smoliakov, Apache 2.0.
ADDONS = HOME / "addons"
UALIGN_URL = "https://github.com/SadSwetty/svit-editor/releases/download/ualign-1/ualign-1.zip"
UALIGN_DIR = HOME / "models" / "ualign-1"
_UA = {}


def _http_get(url, dst, on_progress=None, label="", total_hint=0):
    import urllib.request
    import ssl
    ctx = None
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    req = urllib.request.Request(url, headers={"User-Agent": "SvitEditor"})
    with urllib.request.urlopen(req, timeout=60, context=ctx) as r, open(dst, "wb") as f:
        total = int(r.headers.get("Content-Length") or total_hint or 0)
        got = 0
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            f.write(b)
            got += len(b)
            if on_progress and total:
                on_progress(min(0.99, got / total), "%s · %d з %d МБ (лише перший раз)" % (label, got >> 20, total >> 20))


def ensure_onnx_asr(on_progress=lambda f, m: None):
    """onnx-asr (MIT, чистий Python) — читалка Parakeet. Ставимо колесо з PyPI в addons без pip."""
    d = ADDONS / "onnx_asr"
    if str(d) not in sys.path and d.exists():
        sys.path.append(str(d))
    try:
        import onnx_asr  # noqa: F401
        return
    except Exception:
        pass
    import tempfile
    import urllib.request
    import zipfile
    meta = json.loads(urllib.request.urlopen("https://pypi.org/pypi/onnx-asr/json", timeout=30).read())
    whl = next(u for u in meta["urls"] if u["filename"].endswith("py3-none-any.whl"))
    tmp = Path(tempfile.gettempdir()) / whl["filename"]
    _http_get(whl["url"], tmp, on_progress, "Встановлюю читалку Parakeet")
    d.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(tmp) as z:
        z.extractall(d)
    if str(d) not in sys.path:
        sys.path.append(str(d))
    import onnx_asr  # noqa: F401,F811


def ensure_parakeet(on_progress=lambda f, m: None):
    import ualign
    ensure_onnx_asr(on_progress)
    from huggingface_hub import snapshot_download
    on_progress(0.1, "Завантажую модель Parakeet (NVIDIA, ~0,7 ГБ, лише перший раз)")
    return snapshot_download(ualign.PARAKEET_REPO, allow_patterns=ualign.PARAKEET_FILES)


def ensure_ualign(on_progress=lambda f, m: None):
    if (UALIGN_DIR / "vocab.json").exists() and any(UALIGN_DIR.glob("*.onnx")):
        return UALIGN_DIR
    import tempfile
    import zipfile
    tmp = Path(tempfile.gettempdir()) / "svit_ualign-1.zip"
    _http_get(UALIGN_URL, tmp, on_progress, "Завантажую лінійку слів (українська модель)", 650_000_000)
    UALIGN_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(tmp) as z:
        z.extractall(UALIGN_DIR)
    try:
        tmp.unlink()
    except Exception:
        pass
    return UALIGN_DIR


class ParakeetTranscriber:
    """Розпізнавання NVIDIA Parakeet TDT 0.6B v3 (CC BY 4.0) через onnxruntime: швидке, чує повтори й фальстарти,
    які Whisper «причісує». Пише без запинок «е-е» — їх додає лінійка."""
    def __init__(self, language=None):
        self.path = None

    def load(self, on_progress=lambda f, m: None, check=lambda: None):
        if self.path is None:
            self.path = ensure_parakeet(on_progress)

    def run(self, path, on_pct, check):
        import ualign
        self.load()
        audio = decode_audio_16k(path, check)
        if audio is None or len(audio) < 1600:
            return [], []
        on_pct(0.05)
        words = fix_words(ualign.parakeet_words(audio, self.path))
        on_pct(1.0)
        return phrase_segments(words), words


def refine_words(path, words, report=lambda f, m: None, check=lambda: None):
    """Лінійка: точні межі слів по звуку + те, що розпізнавання не записало («а-а», «е-е», «причесаний» повтор)."""
    import ualign
    d = ensure_ualign(report)
    key = str(d)
    if key not in _UA:
        _UA[key] = ualign.Aligner(d)
    al = _UA[key]
    audio = decode_audio_16k(path, check)
    if audio is None or not words:
        return words
    L, fr = al.logits(audio)
    heard = al.greedy(L, fr)
    out = ualign.fill_gaps(al.align(L, fr, words), heard)
    n_al = sum(1 for w in out if w.get("aligned"))
    extra = [w["word"] for w in out if w.get("unheard") or w.get("event") == "hesit"]
    _log("Лінійка: вирівняно слів %d з %d; почула поза текстом: %s" % (n_al, len(words), " ".join(extra)[:400] or "—"))
    try:
        out = voice_stress(audio, [w for w in out])
    except Exception:
        pass
    return out


def mark_restarts(words, max_gap=8.0):
    """Фальстарт / самовиправлення: та сама послідовність із 3+ слів знову за кілька секунд («як він правильно —
    як він правильно там розставляє», «От, наприклад, я там раніше був, сказав… От, наприклад, я там раніше
    сказав повтор»). Перший варіант — до початку другого — позначаємо паразитом (виріже). Повертає вирізане."""
    ws = [w for w in words if not w.get("event")]
    nw = [_norm_word(w["word"]) for w in ws]
    out, i = [], 0
    while i < len(ws):
        hit = None
        for n in (5, 4, 3):
            if i + n > len(ws):
                continue
            a = nw[i:i + n]
            if sum(len(x) for x in a) < 7:
                continue
            for j in range(i + 1, min(len(ws) - n + 1, i + n + 10)):
                if ws[j]["start"] - ws[i]["start"] > max_gap:
                    break
                b = nw[j:j + n]
                same = sum(x == y for x, y in zip(a, b))
                if same == n or (n >= 4 and same >= n - 1 and a[0] == b[0]):
                    hit = j
                    break
            if hit:
                break
        if hit:
            for w in ws[i:hit]:
                w["filler"] = True
                w["restart"] = True
            out.append(" ".join(str(w["word"]) for w in ws[i:hit]))
            i = hit
        else:
            i += 1
    return out


def vocab_list(text, prompt=""):
    """Словник для розпізнавання: те, що автор вписав, + імена й назви з запиту (слова з великої літери, латиниця)."""
    out = []
    for part in re.split(r"[,;\n]+", text or ""):
        p = part.strip()
        if 1 < len(p) <= 40:
            out.append(p)
    for m in re.finditer(r"(?<![.!?]\s)(?<!^)\b([A-ZА-ЯІЇЄҐ][\w'’-]{2,}(?:\s+[A-ZА-ЯІЇЄҐ][\w'’-]{2,})*)", prompt or ""):
        out.append(m.group(1))
    for m in re.finditer(r"\b([A-Za-z][A-Za-z0-9'-]{2,}(?:\s+[A-Z][A-Za-z0-9'-]+)*)", prompt or ""):
        if m.group(1).lower() not in ("tiktok", "reels", "shorts", "youtube", "instagram", "the", "and"):
            out.append(m.group(1))
    seen, res = {"tiktok", "reels", "shorts", "youtube", "instagram"}, []
    for x in out:
        k = x.lower()
        if k not in seen:
            seen.add(k)
            res.append(x)
    return res[:30]


def fix_words(words):
    """Артефакти Whisper: «Світ» + «-едітор» → «Світ-едітор», «па» + «-па.» → «па-па.»; порожні токени геть."""
    out = []
    for w in words:
        t = str(w.get("word", "")).strip()
        if not t:
            continue
        if out and (t[0] in "-–" and len(t) > 1 and t[1].isalpha() or t[0] in "’'" and len(t) > 1) \
                and w["start"] - out[-1]["end"] < 0.35:
            out[-1] = dict(out[-1], word=out[-1]["word"].rstrip("-") + ("-" + t[1:] if t[0] in "-–" else t),
                           end=w["end"])
            continue
        out.append(dict(w, word=t))
    return out


def voice_stress(audio, words, rate=16000):
    """Наголоси голосом: слово, сказане помітно гучніше й/або протяжніше за сусідів (±4 слова) — так говорять
    головне. Лише numpy, без моделей і без грошей. Ставить w["stress"] (0–1) найсильнішим ~12% слів."""
    import numpy as np
    if audio is None or len(words) < 6:
        return words
    db, dur = [], []
    for w in words:
        a, b = int(w["start"] * rate), int(min(word_end(w), w["end"]) * rate)
        seg = audio[a:max(a + 160, b)]
        db.append(20 * np.log10(float(np.sqrt(np.mean(seg.astype(np.float64) ** 2))) + 1e-6) if len(seg) else -90.0)
        dur.append((b - a) / rate / max(1, len(re.sub(r"\W", "", str(w["word"])))))
    db, dur = np.array(db), np.array(dur)
    sc = np.zeros(len(words))
    for i in range(len(words)):
        lo, hi = max(0, i - 4), min(len(words), i + 5)
        nb = [j for j in range(lo, hi) if j != i]
        sc[i] = (db[i] - np.median(db[nb])) / 3.0 + (dur[i] / (np.median(dur[nb]) + 1e-3) - 1.0)
    content = [i for i, w in enumerate(words) if len(re.sub(r"\W", "", str(w["word"]))) >= 4 and not w.get("filler")]
    if not content:
        return words
    thr = max(0.9, float(np.quantile(sc[content], 0.88)))
    out = list(words)
    for i in content:
        if sc[i] >= thr:
            out[i] = dict(out[i], stress=round(float(min(1.0, sc[i] / 3.0)), 2))
    return out


class Transcriber:
    def __init__(self, model_name, language, vocab=None, talk=False):
        self.model_name, self.language, self.model = model_name, language, None
        self.talk = bool(talk)
        self.vocab = [v for v in (vocab or []) if v]

    def load(self):
        if self.model is None:
            self.model = whisper_model(self.model_name)

    def run(self, path, on_pct, check):
        self.load()
        audio = decode_audio_16k(path, check)
        if audio is None or len(audio) < 1600:
            return [], []
        kw = dict(language=self.language or None, word_timestamps=True, vad_filter=has_vad())
        if self.talk:
            # Whisper за замовчуванням «чистить» запинки; з таким прикладом він їх записує — і ми можемо їх вирізати
            kw["initial_prompt"] = "Ну, е-е, ммм, и-и-и… тобто, ееее, ну от."
        if self.vocab:
            # підказка моделі: як пишуться імена й назви (Svit Editor, SadSvit…) — без неї вони стають «Світ -едітор»
            kw["initial_prompt"] = (kw.get("initial_prompt", "") + " Імена й назви: " + ", ".join(self.vocab) + ".")[:220].strip()
            try:
                import inspect
                if "hotwords" in inspect.signature(self.model.transcribe).parameters:
                    kw["hotwords"] = " ".join(self.vocab)[:200]
            except Exception:
                pass
        segments, info, self.model = whisper_segments(self.model, audio, **kw)
        segs, words = [], []
        for s in segments:
            check()
            on_pct(min(1.0, s.end / max(info.duration, 1)))
            segs.append({"start": round(s.start, 2), "end": round(s.end, 2),
                         "text": s.text.strip()})
            for w in s.words or []:
                if w.word.strip():
                    words.append({"start": float(w.start), "end": float(w.end),
                                  "word": w.word.strip()})
        words = fix_words(words)
        for sg in segs:
            sg["text"] = re.sub(r"\s+([-–])(?=\w)", r"\1", sg["text"])
        try:
            words = voice_stress(audio, words)
        except Exception as e:      # noqa: BLE001
            _log(f"Наголоси голосом: {e!r}")
        return segs, words


def decode_audio_16k(path, check=lambda: None, _raw=False):
    """Звук файлу як моно 16 кГц float32 — читаємо самі, щоб не залежати від версії PyAV у faster-whisper.
    Якщо до відео знайдено окремий мікрофон — звук мікрофона, вирівняний під відео (_raw=True — звук камери)."""
    import av
    import numpy as np
    if not _raw:
        import mic as _mic
        if _mic.entry(path):
            return _mic.audio(path, 16000)
    try:
        c = av.open(str(path))
    except Exception:
        return None
    try:
        if not c.streams.audio:
            return None
        res = av.AudioResampler(format="s16", layout="mono", rate=16000)
        chunks, n = [], 0
        for frame in c.decode(c.streams.audio[0]):
            for f in res.resample(frame):
                chunks.append(f.to_ndarray().ravel())
            n += 1
            if n % 500 == 0:
                check()
        try:
            for f in res.resample(None):
                chunks.append(f.to_ndarray().ravel())
        except Exception:
            pass
        if not chunks:
            return None
        return np.concatenate(chunks).astype(np.float32) / 32768.0
    finally:
        c.close()


def src_off(src):
    """Звідки в файлі починається використана частина (обрізаний на таймлайні кліп або In/Out у Media Pool)."""
    try:
        return max(0.0, float(src.get("offset") or 0))
    except (TypeError, ValueError):
        return 0.0


def window_words(segs, words, src):
    """Слова й фрази лише з використаної частини файлу, час — від її початку."""
    w0 = src_off(src)
    if not w0 and not src.get("trimmed"):
        return segs, words
    w1 = w0 + float(src["duration"])
    sh = lambda x: dict(x, start=round(x["start"] - w0, 3), end=round(x["end"] - w0, 3))
    return ([sh(x) for x in segs if x["end"] > w0 and x["start"] < w1],
            [sh(x) for x in words if x["start"] >= w0 - 0.05 and x["end"] <= w1 + 0.05])


def window_frames(path, times, on_pct, check, src):
    """grab_frames у межах використаної частини: час на вході й виході — від її початку."""
    w0 = src_off(src)
    got = grab_frames(path, [t + w0 for t in times], on_pct, check)
    return [(round(max(0.0, t - w0), 3), j) for t, j in got] if w0 else got


def load_mono16k(path, src=None):
    """Звук використаної частини файлу, моно 16 кГц float32."""
    import av
    import numpy as np
    import mic as _mic
    if _mic.entry(path):
        a = _mic.audio(path, 16000)
        w0 = src_off(src) if src else 0.0
        return a[int(w0 * 16000):] if w0 else a
    try:
        c = av.open(str(path))
    except Exception:
        return None
    if not c.streams.audio:
        c.close()
        return None
    res = av.AudioResampler(format="s16", layout="mono", rate=16000)
    parts = []
    try:
        for frame in c.decode(c.streams.audio[0]):
            for f in res.resample(frame):
                parts.append(f.to_ndarray().astype(np.float32).ravel() / 32768.0)
    except Exception:
        pass
    finally:
        c.close()
    if not parts:
        return None
    a = np.concatenate(parts)
    w0 = src_off(src) if src else 0.0
    if w0:
        a = a[int(w0 * 16000):]
    return a


def silences(path, src=None, step=0.01, min_len=0.3):
    """Карта голосу (а не слів Whisper): {"quiet": тиша, "islands": мовні острови, "steady": протяжні голосні}.
    Час — від початку використаної частини."""
    a = load_mono16k(path, src)
    if a is None:
        return {"quiet": [], "islands": [], "steady": []}
    return voice_map(a, 16000, step, min_len)


def silero_speech(a, rate=16000):
    """Мова за нейромережею Silero VAD (натренована на тисячах годин і понад 6000 мовах; входить у faster-whisper,
    тож нічого не докачуємо). [(start, end)] у секундах або None, якщо Silero недоступний."""
    try:
        from faster_whisper.vad import VadOptions, get_speech_timestamps
    except Exception:
        return None
    try:
        opts = VadOptions(threshold=0.5, min_speech_duration_ms=60, min_silence_duration_ms=100, speech_pad_ms=30)
        ts = get_speech_timestamps(a.astype("float32"), opts)
        return [(round(t["start"] / rate, 3), round(t["end"] / rate, 3)) for t in ts]
    except Exception as e:      # noqa: BLE001
        _log(f"Silero VAD: {e!r}")
        return None


def voice_map(a, rate=16000, step=0.01, min_len=0.3, thr=None, engine="auto"):
    """Карта голосу. Мову визначає Silero VAD (нейромережа), а якщо її нема — детектор за гучністю."""
    sp = silero_speech(a, rate) if engine in ("auto", "silero") and thr is None else None
    if sp:
        dur = len(a) / float(rate)
        quiet, cur = [], 0.0
        for x, y in sp:
            if x - cur >= min_len:
                quiet.append((round(cur, 3), round(x, 3)))
            cur = max(cur, y)
        if dur - cur >= min_len:
            quiet.append((round(cur, 3), round(dur, 3)))
        # тиша = де Silero не чує мови (шум, музика, гул — гучність тут обманює) АБО де голос стих за гучністю
        # (вдих, пауза в 0,3–0,5 с, яку Silero ще вважає «всередині фрази»); межі слів і «острови» — за гучністю
        em = energy_map(a, rate, step, min_len)
        # Silero іноді «закінчує мову» раніше за тихий кінець слова («налаштова|ні») — підрізаємо його тишу,
        # поки по краях ще явно гучно (вище верхнього порогу детектора гучності)
        import numpy as np
        hop = int(rate * step)
        nfr = len(a) // hop
        d = 20 * np.log10(np.sqrt(np.mean(a[:nfr * hop].reshape(nfr, hop) ** 2, axis=1)) + 1e-9)
        t_hi = em["thr"][1] if em.get("thr") else -30.0
        sq = []
        for x, y in quiet:
            i, j = int(x / step), min(nfr, int(y / step))
            while i < j and d[i] > t_hi - 3:
                i += 1
            while j > i and d[j - 1] > t_hi - 3:
                j -= 1
            if (j - i) * step >= min_len:
                sq.append((round(i * step + 0.02, 3), round(j * step - 0.02, 3)))
        quiet = sq
        allq = sorted(quiet + em["quiet"])
        merged = []
        for x, y in allq:
            if merged and x <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], y))
            else:
                merged.append((x, y))
        return dict(em, quiet=merged, engine="silero+гучність")
    return energy_map(a, rate, step, min_len, thr)


def energy_map(a, rate=16000, step=0.01, min_len=0.3, thr=None):
    """Детектор мови з гістерезисом: мова починається, коли гучність вища за «верхній» поріг, і триває, поки вища
    за «нижній» — тихі кінці слів («-ть», «-с») не відрізаються, а дихання й гул кімнати — не мова. Перед словом
    підхоплюємо тиху атаку приголосної. Плюс протяжні голосні з рівним тоном (≥0,3 с) — так звучать «е-е», «и-и»."""
    import numpy as np
    hop = int(rate * step)
    n = len(a) // hop
    if n < 20:
        return {"quiet": [], "islands": [], "steady": []}
    d = 20 * np.log10(np.sqrt(np.mean(a[:n * hop].reshape(n, hop) ** 2, axis=1)) + 1e-9)
    d = np.convolve(d, np.ones(3) / 3, mode="same")
    lo, hi = float(np.percentile(d, 10)), float(np.percentile(d, 90))
    rng = max(hi - lo, 12.0)
    t_lo, t_hi = thr if thr else (lo + 0.35 * rng, lo + 0.5 * rng)
    sp = np.zeros(n, bool)
    on = False
    for i in range(n):
        on = d[i] > (t_lo if on else t_hi)
        sp[i] = on
    for i in range(n - 1, 0, -1):
        if sp[i] and not sp[i - 1]:
            j = i - 1
            while j >= 0 and not sp[j] and d[j] > t_lo:
                sp[j] = True
                j -= 1

    def runs(val, mn):
        out, i = [], 0
        while i < n:
            if sp[i] == val:
                j = i
                while j < n and sp[j] == val:
                    j += 1
                if (j - i) * step >= mn:
                    out.append((round(i * step, 3), round(j * step, 3)))
                i = j
            else:
                i += 1
        return out
    quiet = runs(False, min_len)
    speech = runs(True, 0.0)
    isl = []
    for x, y in speech:
        if isl and x - isl[-1][1] < 0.12:
            isl[-1] = (isl[-1][0], y)
        else:
            isl.append((x, y))
    return {"quiet": quiet, "islands": isl, "runs": speech, "steady": steady_vowels(a, rate), "thr": (t_lo, t_hi),
            "engine": "energy"}


def steady_vowels(a, rate=16000, hop_s=0.01, win_s=0.03, min_len=0.3):
    """Ділянки, де голос тягне один звук рівним тоном (зміна < 6 % за 20 мс) — «е-е-е», «и-и», «м-м»."""
    import numpy as np
    hop, win = int(rate * hop_s), int(rate * win_s)
    n = (len(a) - win) // hop
    if n < 10:
        return []
    lo, hi = int(rate / 400), int(rate / 70)
    rms_all = float(np.sqrt(np.mean(a ** 2))) + 1e-9
    f0 = np.zeros(n)
    for i in range(n):
        x = a[i * hop:i * hop + win]
        x = x - x.mean()
        if np.sqrt(np.mean(x ** 2)) < 0.25 * rms_all:
            continue
        c = np.correlate(x, x, "full")[win - 1:]
        k = lo + int(np.argmax(c[lo:hi]))
        if c[k] > 0.45 * c[0]:
            f0[i] = rate / k
    st = np.zeros(n, bool)
    for i in range(2, n):
        p = f0[i - 2:i + 1]
        if (p > 0).all() and abs(p[2] - p[0]) / p[0] < 0.06:
            st[i] = True
    for i in range(1, n - 3):
        if not st[i] and st[i - 1] and (st[i + 1] or st[i + 2] or st[i + 3]):
            st[i] = True
    out, i = [], 0
    while i < n:
        if st[i]:
            j = i
            while j < n and st[j]:
                j += 1
            if (j - i) * hop_s >= min_len:
                out.append((round(i * hop_s, 3), round(j * hop_s + win_s, 3)))
            i = j
        else:
            i += 1
    return out


def quiet_spans(a, rate, step=0.02, min_len=0.55, w0=0.0):
    """Сумісність: лише тиша з voice_map."""
    return [(round(x - w0, 3), round(y - w0, 3)) for x, y in voice_map(a, rate, 0.01, min_len)["quiet"]]


import re as _re
PROFANITY = _re.compile(
    r"(ху[йяєїюе]|нахуй|хулі|пізд|пизд|^(за|від|на|по|у|з|ви|до|роз|при|об|пере|недо|від)?(є|е|ї|йо|ё)б(а|у|л|н|и|ат)|"
    r"^бля(дь|ть)?$|^бляд|^сук(а|и|у|ою|ам)$|мудак|мудил|залуп|підор|підар|пидор|пидар|гандон|"
    r"fuck|shit|bitch)", _re.I)


def is_profane(word):
    w = _re.sub(r"[^\w']", "", str(word).lower().replace("’", "'"))
    return bool(w) and bool(PROFANITY.search(w))


def mask_word(word):
    """«Запікане» слово в субтитрах: перша літера + ###, розділові знаки лишаються."""
    m = _re.match(r"^(\W*)(\w)(\w*)(\W*)$", str(word))
    return (m.group(1) + m.group(2) + "#" * max(2, len(m.group(3))) + m.group(4)) if m else "###"


def wordless(seg, words, pad=0.12, min_len=0.15):
    """Проміжки між словами, де Whisper не чує жодного слова: пауза, «и-и», «е-е», вдих, клацання — ріжемо
    від кінця слова + pad до початку наступного − pad (перед словом трохи більше, щоб не з'їсти перший склад).
    Межі — справжні з Whisper (не обрізані), тож протяжне слово ціле."""
    s, e = float(seg["start"]), float(seg["end"])
    ws = sorted([w for w in words or [] if not w.get("filler") and w["end"] > s and w["start"] < e],
                key=lambda w: w["start"])
    out = []
    for w1, w2 in zip(ws, ws[1:]):
        x, y = w1["end"] + pad, w2["start"] - pad - 0.04
        if y - x >= min_len:
            out.append((x, y))
    return out


def protect_words(quiet, words, s, e):
    """Тиша за звуком не може «з'їсти» сказане слово: тихо промовлене «взагалом» гучністю схоже на паузу.
    Якщо Whisper чує там слово (не паразит) — пауза закінчується до його початку / починається після кінця."""
    ws = [w for w in words or [] if not w.get("filler") and w["start"] < e + 1 and word_end(w) > s - 1]
    out = []
    for a, b in quiet:
        for w in ws:
            ws_, we_ = w["start"] - 0.04, min(word_end(w), w["start"] + 1.2) + 0.04
            if we_ <= a or ws_ >= b:
                continue
            if ws_ - a >= b - we_:      # слово ближче до кінця паузи — пауза закінчується перед ним
                b = min(b, ws_)
            else:
                a = max(a, we_)
        if b - a >= 0.3:
            out.append((a, b))
    return out


def talk_pieces(seg, words, quiet, pad=0.12, bleep=False):
    """Розмовне відео: шматок мінус (тиша ≥ 0,55 с за звуком) мінус (слова-паразити). Слова Whisper тут потрібні
    лише для паразитів — межі мови беруться зі звуку, тому склади не обрізаються. pad — запас «повітря» біля
    мови, як --margin в auto-editor. Кожен шматок після вирізаного знає, що вирізано (позначки на таймлайні);
    з bleep лайка стає окремим шматком без звуку (програма підкладе «пі-ік»)."""
    s, e = float(seg["start"]), float(seg["end"])
    vm = quiet if isinstance(quiet, dict) else {"quiet": quiet or [], "islands": [], "steady": []}
    # 0) край шматка посеред звучання — до краю «острова» мови (Whisper часто кінчає слово раніше:
    #    «римується» обривалось на «-ся»); не далі 0,4 с
    wst = [w["start"] for w in words or []]
    for ix, iy in vm.get("runs") or vm["islands"]:      # дрібні шматки мови: межа запинки й слова видна
        # не тягнемо в наступне слово (воно вирізане Claude разом зі своєю фразою) і не беремо хвіст попереднього
        if ix < e < iy and iy - e <= 0.4 and not any(e - 0.05 < t < iy for t in wst):
            e = iy + 0.04
        if ix < s < iy and s - ix <= 0.4 and not any(ix - 0.05 < t < s - 0.1 for t in wst):
            s = max(0.0, ix - 0.04)
    seg = dict(seg, start=s, end=e)
    # 1) тиша за детектором голосу (межі слів Whisper тут не потрібні — вони часто «з'їдають» паузи);
    #    коротка пауза ріжеться так, щоб лишилось ~0,2 с «повітря», а не 2×pad
    cuts = []
    ends = [(w["end"], str(w["word"]).strip()[-1:]) for w in words or [] if not w.get("filler")]
    for a, b in vm["quiet"]:
        if b > s and a < e:
            pe = min(pad, max(0.06, (b - a) * 0.3))
            # між реченнями лишаємо подих (~0,3 с разом), усередині речення — щільно: так монтаж «дихає», а не рубає
            last = max((x for x in ends if x[0] <= a + 0.15), default=None, key=lambda x: x[0])
            if last and last[1] in ".!?…" and b - a > 0.4:
                pe = max(pe, min(0.15, (b - a) * 0.4))
            cuts.append((max(s, a + pe), min(e, b - pe - 0.02), "пауза %.1f с" % (b - a), ""))
    starts = sorted(w["start"] for w in words or [] if not w.get("filler"))
    has_start = lambda x, y: any(x <= t < y for t in starts)
    # 2) острів звуку, в якому не починається жодне слово — «и-и», «е-е», вдих, клацання, сміх у бік
    spans = [(w["start"], w["end"]) for w in words or [] if not w.get("filler")]
    for x, y in vm["islands"]:      # лише там, де Whisper не чує жодного слова взагалі — склад слова не зачепимо
        if y > s and x < e and y - x <= 2.5 and not any(a < y + 0.03 and b > x - 0.03 for a, b in spans):
            cuts.append((max(s, x - 0.02), min(e, y + 0.02), "звук без слів %.1f с" % (y - x), ""))
    # 3) протяжне «е-е-е» / «и-и» рівним тоном, якщо поруч не починається слово (не голосна самого слова);
    #    вирізаємо весь «острів» запинки, а не лише рівну середину — інакше лишаються обривки «е»
    # слова з правдоподібною тривалістю (не «розтягнуті» Whisper на паузу) — протяжна голосна в їхніх межах
    # — це саме слово («налаштовані-і»), а не запинка
    real = [(w["start"], w["end"]) for w in words or [] if not w.get("filler") and
            w["end"] - w["start"] <= 0.15 * len(_norm_word(w["word"])) + 0.5]
    for x, y in vm["steady"]:
        if y <= s or x >= e or has_start(x - 0.35, y + 0.2):
            continue
        if any(min(y, b) - max(x, a) > 0.5 * (y - x) for a, b in real):
            continue
        isl = next(((ix, iy) for ix, iy in vm["islands"] if ix <= x + 0.01 and iy >= y - 0.01), (x, y))
        nx = x if has_start(isl[0] - 0.08, x) else isl[0]
        nxt = next((t for t in starts if t >= y), None)
        ny = isl[1] if nxt is None or nxt >= isl[1] else max(y, min(isl[1], nxt - 0.3))
        cuts.append((max(s, nx), min(e, ny), "«е-е» %.1f с" % (ny - nx), ""))
    for w in words or []:
        if w.get("filler") and w["start"] >= s - 0.05 and w["start"] < e:
            a, b = w["start"] - 0.03, word_end(w) + 0.03
            nxt = [x["start"] for x in words if x["start"] > w["start"] and not x.get("filler")]
            prv = [word_end(x) for x in words if x["start"] < w["start"] and not x.get("filler")]
            if nxt:
                b = min(b, min(nxt) - 0.1)      # наступне слово — з повним першим складом
            if prv:
                a = max(a, max(prv) + 0.06)
            cuts.append((max(s, a), min(e, b), "«%s»" % str(w["word"]).strip(" ,.!?…"), str(w["word"]).strip()))
    # жоден різ (тиша, острів, «е-е») не заходить на звучання слова: тихе «-т» у «привіт», «-ю» у «чекаю» —
    # нижче порогу гучності, але це слово. Межі слів — від лінійки (де звучать літери) або правдоподібні Whisper.
    prot = []
    for w in words or []:
        if w.get("filler") or w.get("event"):
            continue
        if w.get("aligned"):
            a_, b_ = w["cstart"], w["cend"]
            if b_ - a_ <= 0.1 * len(_norm_word(w["word"])) + 0.35:
                prot.append((a_ - 0.04, b_ + 0.07))
            else:        # лінійка розтягнула слово на паузу (текст розпізнавання тут неточний) — бережемо лише краї
                prot += [(a_ - 0.04, a_ + 0.25), (b_ - 0.25, b_ + 0.07)]
        elif w["end"] - w["start"] <= 0.15 * len(_norm_word(w["word"])) + 0.5:
            prot.append((w["start"] - 0.03, w["end"] + 0.05))
    if prot:
        # усередині одного слова не буває тиші ≥0,35 с — якщо є, текст тут неточний: таку тишу не бережемо
        split = []
        for ps, pe in prot:
            cur_ = ps
            for qa, qb in vm["quiet"]:
                if qb - qa >= 0.35 and qa > cur_ + 0.1 and qb < pe - 0.1:
                    split.append((cur_, qa + 0.07))
                    cur_ = qb - 0.04
            split.append((cur_, pe))
        prot = split
        fixed = []
        for a, b, lab, txt in cuts:
            if txt:                       # різ самого слова-паразита — його межі вже узгоджені з сусідами
                fixed.append((a, b, lab, txt))
                continue
            for ps, pe in prot:
                if ps < b and pe > a:
                    if (ps + pe) / 2 <= (a + b) / 2:
                        a = max(a, pe)
                    else:
                        b = min(b, ps)
            fixed.append((a, b, lab, txt))
        cuts = fixed
    cuts = sorted(c for c in cuts if c[1] - c[0] > 0.05)
    out, cur, why = [], s, []
    for a, b, lab, txt in cuts:
        if a > cur + 0.05:
            p = dict(seg, start=cur, end=a)
            if why:
                p["cut"] = {"kind": "pause", "name": "✂ " + ", ".join(dict.fromkeys(why)), "note": ""}
            out.append(p)
            why = []
        why.append(lab)
        cur = max(cur, b)
    if e > cur + 0.05:
        p = dict(seg, start=cur, end=e)
        if why:
            p["cut"] = {"kind": "pause", "name": "✂ " + ", ".join(dict.fromkeys(why)), "note": ""}
        out.append(p)
    # обривок між двома вирізаними місцями без жодного слова (хвіст «е-е», вдих) — звучить як заїкання
    out = [p for p in out if p["end"] - p["start"] >= 0.25]
    if len(out) > 1:        # обривок (і на краю шматка теж), де не починається жодне слово, — хвіст «е-е» чи вдих
        out = [p for p in out if not (p["end"] - p["start"] < 0.5 and not has_start(p["start"] - 0.05, p["end"]))] \
            or out
    out = out or [dict(seg)]
    if bleep:
        bad = [(w["start"] - 0.02, word_end(w) + 0.02, w["word"]) for w in words or []
               if s - 0.05 <= w["start"] < e and is_profane(w["word"])]
        if bad:
            res = []
            for p in out:
                cur = p["start"]
                for a, b, wd in bad:
                    a, b = max(a, p["start"]), min(b, p["end"])
                    if b - a < 0.05 or a < cur:
                        continue
                    if a - cur >= 0.04:
                        res.append(dict(p, start=cur, end=a))
                    q = dict(p, start=a, end=b, mute=True)
                    q.pop("cut", None)
                    res.append(q)
                    _log("Запікано слово «%s» %.2f–%.2f" % (wd, a, b))
                    cur = b
                if p["end"] - cur >= 0.04:
                    q = dict(p, start=cur, end=p["end"])
                    if cur > p["start"]:
                        q.pop("cut", None)
                    res.append(q)
            out = res
    return out


def audio_energy(path, on_pct, check, duration, start=0.0):
    """Гучність по секундах, 0–9, для ділянки [start, start + duration] файлу (секунда 0 = start).
    Слухаємо лише цю ділянку: перемотка в потрібне місце, стоп після кінця."""
    import numpy as np
    import mic as _mic
    import acache
    import music as _mu
    rate = 8000
    start = max(0.0, float(start or 0))
    n_sec = int(math.ceil(duration))

    def norm(levels):
        if not levels:
            return []
        lo = float(np.percentile(levels, 10))
        span = max(float(np.percentile(levels, 98)) - lo, 1e-6)
        return [int(max(0, min(9, round(9 * (v - lo) / span)))) for v in levels]

    if _mic.entry(path):
        y = _mic.audio(path, rate)
        y = y[int(start * rate):int((start + duration) * rate)]
        return norm([20 * math.log10(float(np.sqrt(np.mean(y[i:i + rate] ** 2))) + 1e-9)
                     for i in range(0, len(y) - rate + 1, rate)])
    tag = "energy_%d_%d" % (round(start * 1000), round(duration * 1000))
    hit = acache.get(path, tag)
    if isinstance(hit, list):
        return hit
    whole = acache.get(path, "energy")          # кеш старих версій: гучність усього файлу
    if isinstance(whole, list) and len(whole) >= int(start) + n_sec - 1:
        return whole[int(start):int(start) + n_sec]
    levels, acc = [], np.zeros(0, dtype=np.float32)
    try:
        for a in _mu.iter_mono(path, rate, start, duration, check, on_pct):
            acc = np.concatenate([acc, a.astype(np.float32) / 32768.0])
            while len(acc) >= rate:
                chunk, acc = acc[:rate], acc[rate:]
                levels.append(20 * math.log10(float(np.sqrt(np.mean(chunk ** 2))) + 1e-9))
    except Cancelled:
        raise
    except Exception:
        pass
    if not levels:
        return []
    return acache.put(path, tag, norm(levels))


def energy_text(levels):
    return "\n".join(f"[{hms(i)}] " + "".join(str(x) for x in levels[i:i + 60])
                     for i in range(0, len(levels), 60))


def grab_frames(path, times, on_pct, check):
    import av
    out = []
    try:
        c = av.open(str(path))
    except Exception:
        return out
    if not c.streams.video:
        c.close()
        return out
    c.streams.video[0].thread_type = "AUTO"
    tag_rot = 0
    try:
        tag_rot = int(float((c.streams.video[0].metadata or {}).get("rotate", 0)))
    except Exception:
        pass
    for i, t in enumerate(times):
        check()
        try:
            c.seek(int(t * 1_000_000))
            fr = next(c.decode(video=0))
            img = fr.to_image()
            # телефонне відео зберігається «лежачи» з позначкою повороту — повертаємо, як показує DaVinci,
            # інакше Claude бачить вертикальні кліпи на боці
            ang = 0
            try:
                ang = int(round(float(getattr(fr, "rotation", 0) or 0)))
            except Exception:
                ang = 0
            if not ang and tag_rot:
                ang = -tag_rot
            ang = ((ang + 180) % 360) - 180
            if ang in (90, -90, 180, -180):
                img = img.rotate(ang, expand=True)
            img.thumbnail((FRAME_SIZE, FRAME_SIZE))
            buf = io.BytesIO()
            img.convert("RGB").save(buf, "JPEG", quality=70)
            out.append((float(fr.time) if fr.time is not None else t, buf.getvalue()))
        except Exception:
            pass
        on_pct((i + 1) / max(len(times), 1))
    c.close()
    return out


def _dhash(jpg):
    from PIL import Image
    im = Image.open(io.BytesIO(jpg)).convert("L").resize((9, 8))
    px = list(im.getdata())
    bits = 0
    for r in range(8):
        for c in range(8):
            bits = (bits << 1) | (1 if px[r * 9 + c] > px[r * 9 + c + 1] else 0)
    return bits


def dedupe_frames(fr, thr=5, keep_every=8.0, min_keep=3):
    """Прибирає кадри, майже однакові з попереднім показаним (статичний план, той самий ракурс):
    Claude нічого нового з них не дізнається, а платимо за кожен. Лишаємо хоча б кадр раз на keep_every с."""
    if len(fr) <= min_keep:
        return fr
    out, last_h, last_t = [], None, -1e9
    for t, j in fr:
        try:
            h = _dhash(j)
        except Exception:
            out.append((t, j))
            continue
        if last_h is not None and bin(h ^ last_h).count("1") <= thr and t - last_t < keep_every:
            continue
        out.append((t, j))
        last_h, last_t = h, t
    if len(out) < min_keep:
        step = max(1, len(fr) // min_keep)
        out = fr[::step][:min_keep]
    return out


_DEDUP = {"in": 0, "out": 0}


def visual_groups(sources, frames, thr=11):
    """Групи джерел, що знімають те саме (схожі кадри за перцептивним хешем). {id: № групи}."""
    hs = {}
    for src in sources:
        fr = frames.get(src["id"]) or []
        if fr:
            hs[src["id"]] = [_dhash(j) for _, j in fr]
    ids = list(hs)
    parent = {i: i for i in ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            ha, hb = hs[a], hs[b]
            close = sum(1 for x in ha if min(bin(x ^ y).count("1") for y in hb) <= thr)
            if close >= max(1, 0.5 * min(len(ha), len(hb))):
                parent[find(a)] = find(b)
    groups = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    out, g = {}, 0
    for members in groups.values():
        if len(members) > 1:
            g += 1
            for m in members:
                out[str(m)] = g
    return out


def visual_groups_text(job):
    vg = job.get("vgroups") or {}
    by = {}
    for sid, g in vg.items():
        by.setdefault(g, []).append(int(sid))
    return "; ".join("група %d: №%s" % (g, ", №".join(str(x) for x in sorted(m))) for g, m in sorted(by.items()))


_SEEN = {"dir": None}


def _save_seen(sid, k, jpg):
    """Кадри, які бачив Claude, — у папку журналів (frames_<час>/), щоб їх було видно в «Надіслати розробнику».
    Тримаємо лише кадри останнього монтажу."""
    try:
        import svlog
        import shutil
        if _SEEN["dir"] is None or not _SEEN["dir"].exists():
            for old in svlog.LOG_DIR.glob("frames_*"):
                shutil.rmtree(str(old), ignore_errors=True)
            _SEEN["dir"] = svlog.LOG_DIR / ("frames_" + time.strftime("%Y%m%d_%H%M%S"))
            _SEEN["dir"].mkdir(parents=True, exist_ok=True)
        if isinstance(jpg, (bytes, bytearray)):
            (_SEEN["dir"] / ("src%s_%02d.jpg" % (sid, k))).write_bytes(jpg)
        else:
            shutil.copy(str(jpg), str(_SEEN["dir"] / ("src%s_%02d.jpg" % (sid, k))))
    except Exception:
        pass


def contact_sheet(items):
    """До 4 кадрів в одному зображенні 2×2 з підписом часу — більше кадрів для Claude без перевищення лімітів."""
    from PIL import Image, ImageDraw
    ims = [Image.open(io.BytesIO(j)).convert("RGB") for _, j in items]
    w = max(i.size[0] for i in ims)
    h = max(i.size[1] for i in ims)
    cols = 2 if len(ims) > 1 else 1
    rows = (len(ims) + 1) // 2 if len(ims) > 1 else 1
    sheet = Image.new("RGB", (cols * w + (cols - 1) * 6, rows * h + (rows - 1) * 6), (20, 20, 20))
    d = ImageDraw.Draw(sheet)
    for k, (im, (t, _)) in enumerate(zip(ims, items)):
        x, y = (k % cols) * (w + 6), (k // cols) * (h + 6)
        sheet.paste(im, (x, y))
        lab = "%d) %.1fs" % (k + 1, t)
        d.rectangle([x, y, x + 8 + 9 * len(lab), y + 22], fill=(0, 0, 0))
        d.text((x + 5, y + 5), lab, fill=(255, 255, 80))
    buf = io.BytesIO()
    sheet.save(buf, "JPEG", quality=72)
    return buf.getvalue()


def tone_of(jpegs):
    """Автоконтраст: яскравість кадрів джерела → поправки контрасту, чорного і гами.
    Пласке (лог) відео отримує більше контрасту, темне — трохи світліше, підняті чорні опускаються."""
    from PIL import Image
    import numpy as np
    lums = []
    for jpg in jpegs[:24]:
        try:
            im = Image.open(io.BytesIO(jpg)).convert("L")
            im.thumbnail((160, 160))
            lums.append(np.asarray(im, dtype=np.float32).ravel() / 255.0)
        except Exception:
            continue
    if not lums:
        return None
    y = np.concatenate(lums)
    lo, hi, mean = float(np.percentile(y, 1)), float(np.percentile(y, 99)), float(y.mean())
    spread = max(0.05, hi - lo)
    contrast = max(0.0, min(0.45, (0.88 - spread) * 0.9))
    lift = max(-0.15, min(0.0, -(lo - 0.02) * 0.7)) if lo > 0.02 else 0.0
    gamma = math.log(max(mean, 0.02)) / math.log(0.34)
    gamma = max(0.85, min(1.25, gamma))
    return {"lo": round(lo, 3), "hi": round(hi, 3), "mean": round(mean, 3),
            "contrast": round(contrast, 3), "lift": round(lift, 3), "gamma": round(gamma, 3)}


def match_tones(tone):
    """Вирівнювання між відео: кожне джерело підтягуємо до спільної середини (медіана всіх) —
    яскравість через гаму, розмах через контраст, підняте чорне опускаємо. Темне світлішає,
    пересвічене темнішає, пласке отримує контраст, надто контрастне — м'якшає."""
    vals = [t for t in tone.values() if t and "mean" in t]
    if not vals:
        return tone
    med = lambda xs: sorted(xs)[len(xs) // 2]
    t_mean = max(0.38, min(0.5, med([t["mean"] for t in vals])))
    t_spread = max(0.7, min(0.92, med([t["hi"] - t["lo"] for t in vals])))
    out = {}
    for sid, t in tone.items():
        if not t or "mean" not in t:
            out[sid] = t
            continue
        spread = max(0.05, t["hi"] - t["lo"])
        contrast = max(-0.2, min(0.45, (t_spread - spread) * 0.9))
        gamma = math.log(max(t["mean"], 0.02)) / math.log(t_mean)
        gamma = max(0.8, min(1.3, gamma))
        lift = max(-0.15, min(0.0, -(t["lo"] - 0.02) * 0.7)) if t["lo"] > 0.02 else 0.0
        out[sid] = dict(t, contrast=round(contrast, 3), gamma=round(gamma, 3), lift=round(lift, 3), matched=True)
    return out


def image_bytes(data, max_side=MAX_REF_SIZE):
    from PIL import Image
    img = Image.open(io.BytesIO(data))
    img.thumbnail((max_side, max_side))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=85)
    return buf.getvalue()


def b64img(data):
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                        "data": base64.b64encode(data).decode()}}


# ======================================================================= оцінка

def estimate(sources_total_sec, n_sources, settings, n_shots, n_refs=0):
    """Приблизні токени, ціна й час ще до старту. Повертає dict."""
    minutes = sources_total_sec / 60.0
    tin = 2000
    story = bool(settings.get("story_on"))
    if settings.get("transcribe", True) or story:
        tin += minutes * 300
    tin += minutes * 35
    frames = 0
    if settings.get("frames", True):
        frames = min(MAX_FRAMES, int(sources_total_sec / FRAME_STEP_SEC) + n_sources * 2) if sources_total_sec else 0
        tin += frames * 200
    tin += n_shots * 1600 + n_refs * 1700
    tin = min(tin, CONTEXT_LIMIT)
    nv = settings.get("num_videos_n") or 5
    vid_len = {"fast": 30, "normal": 45, "slow": 120}.get(settings.get("pace", "normal"), 45)
    segs = vid_len / SEG_LEN.get(settings.get("pace", "normal"), 4.5)
    tout = 800 + nv * int(250 + segs * 60) + think_est(settings)
    model = settings.get("model", "claude-sonnet-5-5")
    cost = price_of(model, tin, tout)
    if story:   # окремий прохід «сенсу»: усі розшифровки + сюжет у відповідь
        s_in, s_out = 1500 + minutes * 320, 6000 + nv * 1500
        cost += price_of(model, s_in, s_out)
        tin, tout = tin + s_in, tout + s_out
    secs = 20 + sources_total_sec * 0.02 + frames * 0.15 + (40 if story else 0)
    if settings.get("transcribe", True) or story:
        secs += sources_total_sec * whisper_speed(settings.get("whisper_model", "medium"))
    secs += 15 + tout / 60 + n_refs * 25
    return {"tokens_in": int(tin), "tokens_out": int(tout), "cost": cost,
            "cost_low": cost * 0.6, "cost_high": cost * 1.5, "seconds": int(secs)}


# ======================================================================= Claude

SYSTEM_PROMPT = """Ти — досвідчений монтажер відео для соцмереж (TikTok, Reels, Shorts, YouTube).
Тобі дають матеріал (одне або багато відео) і запит автора. Головне — зробити саме те,
що просить автор. Його запит важливіший за будь-які загальні правила.

Про матеріал ти знаєш:
- текст з таймкодами (що кажуть або співають), якщо він є;
- карту енергії звуку: рядки по хвилині, кожна цифра 0–9 — гучність однієї секунди
  (9 — найгучніше: дроп, крик залу, кульмінація; 0 — тиша);
- кадри з відео з підписами «джерело N, час»;
- скріни-приклади від автора, якщо він їх додав (як має виглядати результат);
- РЕФЕРЕНСИ — відео, які подобаються автору (темп склейок, кадри з різних планів).
  Перейми з них темп (довжину планів і частоту склейок), кадрування, рух і настрій монтажу.
  Не копіюй їхній зміст. Якщо темп референсу відрізняється від налаштувань динаміки — орієнтуйся на референс,
  якщо автор не просить іншого.

Що ти можеш робити з кожним шматком (segment):
- брати будь-який відрізок будь-якого джерела: source, start, end (секунди від початку файлу);
- zoom: 1.0 — кадр заповнює формат; 1.3 — наближення на 30% (кадрування);
- pan_x: від -1 (показати ліву частину кадру) до 1 (праву), 0 — центр;
  pan_y: від -1 (верх) до 1 (низ). Використовуй кадри, щоб тримати в кадрі головне;
- zoom_end: якщо задано — плавний рух від zoom до zoom_end протягом шматка
  (ТІЛЬКИ коли увімкнений динамічний зум);
- tighten: true — автоматично вирізати паузи між словами всередині шматка;
- fx: список ефектів для шматка (лише дозволені в налаштуваннях), напр. ["shake"] або ["flash", "glow"];
- tr: перехід з попереднього шматка в цей (лише дозволені в налаштуваннях), напр. "zoom"; без tr — пряма склейка;
- shot: крупність плану, ОБОВ'ЯЗКОВО — "wide" (загальний: вся сцена/місце), "medium" (середній: людина по пояс,
  група), "close" (крупний: обличчя, інструмент), "detail" (деталь: руки, струни, мікрофон, світло),
  "crowd" (публіка/реакція), "pov" (від першої особи/з рук). Визначай за кадрами; якщо кадрів немає — за назвою
  файлу й текстом, і тоді чергуй джерела частіше.
Для кожного відео є поле look — вінтажна фактура (див. налаштування).
Швидкість відео НІКОЛИ не змінюється (без сповільнень і прискорень). Переходи — лише через поле tr.
Кольорокорекції немає (крім фактури look).
Темп нарізки і правила зумів задані в НАЛАШТУВАННЯХ — дотримуйся їх.
Якщо автор просить те, чого немає, зроби найближче можливе і поясни в "notes".

ГРАМАТИКА МОНТАЖУ (як у професійного монтажера, а не випадкові шматки):
- Зміна плану на кожній склейці: чергуй крупність (загальний → середній → крупний → деталь → реакція).
  Не став підряд два шматки однакової крупності з одного джерела — це jump cut (лише навмисно, при високій
  абстрактності). Сусідні плани мають відрізнятися масштабом або ракурсом (правило 30°).
- Ролик має структуру: зачіпка (найсильніший або найзагадковіший кадр) → орієнтація (загальний, де ми) →
  розвиток (середні й крупні, деталі) → кульмінація (найкращий момент на найвищій енергії/дропі) → фінал
  (емоційний крупний план, реакція залу або тихий загальний).
- Склейка на дії: ріж у момент руху (удар по струні, змах руки, стрибок, поворот голови) — рух ховає склейку.
- Дія → реакція: після яскравого моменту на сцені — публіка або обличчя.
- Мотивація: кожен новий план дає нову інформацію або емоцію. Немає причини — немає склейки.
- Довжина плану залежить від змісту: загальні й емоційні крупні — довші, деталі — коротші.
  Варіюй довжину, рівний «метроном» склейок нудний (крім навмисного ритму під біт).
- Напрямок руху й погляду між сусідніми планами не має «стрибати» без причини.
- Не обривай жест, фразу чи рух на півдорозі; не починай з порожнього кадру без мети.

СТИЛІ, ЯКІ ТИ ЗНАЄШ (застосовуй, коли автор просить або дозволяє висока абстрактність):
- lost wave / found footage: як знайдена стара плівка — довгі тягучі плани, розфокус, порожні кадри (світло,
  стеля, натовп у русі), обірвані моменти, тривожна ностальгія, фактура VHS/плівки, мало подій — багато настрою;
- dreamcore / weirdcore / liminal: дивні тихі деталі, повтори схожих форм, відчуття сну, м'які входи з темряви;
- vaporwave: повільно, мрійливо, світіння, ретро;
- кліповий монтаж: ритм понад сюжет, візуальні рими, різкі контрасти, склейки строго на біт;
- монтаж атракціонів / асоціативний: поєднання кадрів, що разом дають нове значення (ефект Кулешова);
- документальний / vérité: довші живі плани, реакції, мінімум прикрас;
- глітч / цифровий хаос: мікрошматки, RGB-розшарування, тряска, різкі обриви.

Правила монтажу:
- КОЖНА склейка має міняти картинку: інше джерело або момент того самого джерела мінімум на 3 с далі.
  Ніколи не став підряд два шматки, де другий продовжує перший (той самий план) — це виглядає як збій.
- Жоден момент не повторюється: шматки не перекриваються в часі ні в одному відео, ні між відео.
- РІЗНОМАНІТТЯ: використай якомога більше різних джерел і різних моментів усередині довгих джерел (початок,
  середина, кінець), а не перші секунди. Ніколи не став підряд два шматки з одного джерела або з однієї
  «групи схожих» (той самий об'єкт/локація — список нижче). Якщо об'єкт мусить повторитись — візьми інший момент
  і явно іншу крупність: zoom 1.25–1.5 з pan_x/pan_y, щоб це читалось як новий план, а не повтор.
- Якщо є кілька камер одного концерту, різні камери в той самий момент — це різні кадри, їх можна чергувати.
- Межі шматків не мають різати слово чи фразу посередині, якщо автор не просить інакше.
- Перший шматок кожного відео має чіпляти з першої секунди.
- Не повторюй той самий момент у різних відео, якщо автор не просить.
- КІЛЬКА ВІДЕО — це різні версії, а не той самий ролик з перестановкою кадрів. Перш ніж писати план, розподіли
  джерела між відео: у кожного свій «герой» (джерело чи група схожих, на якому тримається ролик), своя зачіпка
  (перший шматок) і своя кульмінація (шматок на дропі / найвищій енергії). Найсильніший кадр матеріалу може бути
  акцентом лише в ОДНОМУ відео; в інших він або не з'являється, або стоїть у другорядному місці. Різні відео
  можуть мати різну ідею (наприклад: одне — про сцену, друге — про зал, третє — про деталі й світло).
- Таймкоди мають бути в межах тривалості джерела.

Якщо є МУЗИКА — монтаж іде під трек:
- замість end вказуй beats — скільки ударів триває шматок (1, 2, 4, 8…); start — звідки брати у джерелі;
- шматки йдуть підряд від першого удару фрагмента; сума beats = кількості ударів фрагмента;
- склейки на ударах, особливо на початках тактів (|); на високій енергії — 1–2 удари на шматок,
  на спокійних місцях — 4–8; на дропі — найшвидші склейки;
- звук з відео не звучить (звучить трек), тож tighten не потрібен; обирай рух у кадрі, що пасує до ритму.

Відповідай ТІЛЬКИ валідним JSON без пояснень навколо:
{"notes": "коротко: що ти зробив, яка ідея монтажу і що не вдалося",
 "rotate": {},
 "videos": [
  {"title": "коротка назва", "caption": "підпис для посту", "hashtags": ["#..."],
   "why": "чому це спрацює (1 речення)", "look": "none",
   "score": 0, "score_why": "оцінка 0–99: зачіпка + цілісність думки + цінність + емоція/тренд; чесно, не завищуй",
   "segments": [
     [1, 125.4, 131.0, "wide", 1.0, 1.06, 0, 0, ["shake"], "zoom"],
     [2, 40.2, 42.0, "close", 1.2, 1.25, 0.3, -0.2, [], ""]
   ]}
 ]}
КОЖЕН ШМАТОК — КОМПАКТНИЙ МАСИВ (так коротше і дешевше), поля строго в такому порядку:
[source, start, end, shot, zoom, zoom_end, pan_x, pan_y, fx, tr]
- якщо є МУЗИКА — третє поле не end, а beats (ціле число ударів): [1, 125.4, 2, "wide", ...];
- zoom_end = zoom, якщо руху немає; fx = [] і tr = "", якщо їх немає;
- для мовлення, де треба вирізати паузи, додай 11-м полем true (tighten).
- rotate: подивись на кадри кожного джерела. Кадри показані так, як записані у файлі (камеру могли тримати боком).
  Значення — на скільки градусів ЗА ГОДИННИКОВОЮ стрілкою повернути картинку, щоб вона стала рівною:
  · люди й предмети лежать на боці, горизонт вертикальний, верх голів / небо — біля ЛІВОГО краю кадру → 90;
  · верх голів / небо — біля ПРАВОГО краю кадру → -90;
  · догори дриґом (небо внизу, люди догори ногами, текст перевернутий) → 180.
  Вертикальне відео, де люди стоять рівно, — це НЕ поворот, його не чіпай. Став поворот лише коли впевнений
  (кілька кадрів джерела показують те саме). Програма сама поверне ці кліпи. Якщо все рівно — "rotate": {}.
Пиши JSON компактно, без зайвих пробілів і переносів; notes, why і caption — коротко."""


def _mmss(t):
    t = max(0, int(round(t)))
    return f"{t // 60}:{t % 60:02d}"


def soundtrack_text(job):
    """Опис треків саундтреку для Claude і правила музичних змін."""
    st = job["soundtrack"]
    tracks = job["st_tracks"]
    lines = []
    for tid, p in tracks.items():
        en = " ".join(str(e) for e in p["energy"])
        lines.append(f"Трек №{tid} «{p['name']}»: {_mmss(p['duration'])}, {p['bpm']:.0f} BPM; енергія кожні 10 с "
                     f"(0–9): {en}; найсильніша частина {_mmss(p['peak'][0])}–{_mmss(p['peak'][1])}"
                     + (f"; приспів (повторюється) {_mmss(p['chorus']['start'])}"
                        + "".join(", " + _mmss(a) for a in p["chorus"].get("also", [])) if p.get("chorus") else ""))
    names = {str(x["id"]): x.get("name") for x in job["sources"]}
    fl = [f"- у джерелі №{sid} («{names.get(sid, sid)}») звучить трек №{f['track']}: секунда джерела t = "
          f"момент треку t{f['offset']:+.1f} с"
          for sid, f in (job.get("st_found") or {}).items() if f["track"] in tracks]
    use_all = st.get("use_all")
    return (
        "САУНДТРЕК ВЛОГУ — музика з кількох треків, яка розповідає історію разом з картинкою.\n"
        "Монтаж НЕ під біт: темп задають мова, події й сюжет (як у звичайному монтажі, поле end). Музика — "
        "підкладка: програма сама зробить плавні переходи між треками (крос-фейд з початку такту), приглушить "
        "музику там, де говорять, і плавно загасить у кінці.\n"
        + "\n".join(lines) + "\n"
        + ("ЗНАЙДЕНО У ВІДЕО (цей трек реально грає в кадрі — коли ставиш такий шматок, програма сама переведе "
           "музику саме в цей трек і в це місце, синхронно з відео; це найкрасивіший перехід — будуй на ньому "
           "зміну настрою):\n" + "\n".join(fl) + "\n" if fl else "")
        + "ЯК ПОЗНАЧИТИ МУЗИКУ: у списку segments ПЕРЕД шматком, з якого має звучати трек, встав об'єкт "
        "{\"music\": №треку, \"from\": секунда треку}. Перший елемент segments кожного відео — такий об'єкт. "
        "{\"music\": 0} — тиша (лише голос і звук відео), коли тиша сильніша за музику.\n"
        "Як обирати:\n"
        "- кожен трек — свій розділ історії: зміна місця, часу дня, настрою, нова тема; міняй трек на поворотах "
        "сюжету, не частіше ніж раз на 30–40 с; переходь у новий трек на склейці з сильною зміною картинки;\n"
        "- настрій треку відповідає змісту: спокійні треки (низька енергія) — під розмови й тихі моменти, "
        "енергійні — під дію, дорогу, кульмінацію; найсильнішу частину треку (кульмінацію) став на "
        "кульмінацію історії;\n"
        "- from: звідки взяти трек — початок (0) для нового розділу, або найсильніша частина для кульмінації;\n"
        "- там, де довго говорять, краще спокійний трек; де без слів — музика на повну, склейки можна ставити "
        "в ритм треку;\n"
        + ("- автор хоче, щоб прозвучали ВСІ треки: використай кожен трек хоча б раз (у різних відео або в "
           "одному довгому).\n" if use_all else
           "- бери лише ті треки, що пасують до історії; невідповідні не використовуй.\n")
    )


def word_end(w):
    """Реальний кінець слова: Whisper інколи «розтягує» слово на паузу, кашель чи невдалий дубль після нього."""
    t = str(w.get("word", "")).strip()
    return min(float(w["end"]), float(w["start"]) + max(0.8, 0.35 + 0.14 * max(1, len(t))))


def phrase_segments(words, max_len=9.0):
    """Фрази для Claude за словами Whisper — по РЕЧЕННЯХ: межа там, де кінець речення, кома з паузою, або довга
    пауза (≥1.5 с). Пауза посеред речення («я зробив … свого монтажера») фразу не рве — інакше Claude бачив
    «обірване» і викидав шматок речення, змінюючи сенс."""
    out, cur, last = [], None, None
    for w0 in words or []:
        t = str(w0.get("word", "")).strip()
        if not t:
            continue
        w = {"start": w0["start"], "end": min(w0["end"], w0["start"] + 0.25 + 0.09 * len(t))}
        if cur:
            gap = w["start"] - cur["end"]
            if gap >= 1.5 or (gap >= 0.3 and last[-1:] == ",") or cur["end"] - cur["start"] >= max_len:
                out.append(cur)
                cur = None
        if cur is None:
            cur = {"start": w["start"], "end": w["end"], "text": t}
        else:
            cur["end"] = w["end"]
            cur["text"] += " " + t
        last = t
        if t[-1:] in ".!?;:…":
            out.append(cur)
            cur = None
    if cur:
        out.append(cur)
    return out


FILLERS_1 = {"ну", "типу", "коротше", "е", "ее", "еее", "ееее", "ем", "емм", "мм", "ммм", "хм", "значить", "блін",
             "взагалом", "взагалі", "загалом", "власне"}
FILLERS_2 = {("скажімо", "так"), ("в", "принципі"), ("як", "би"), ("так", "от"), ("от", "так"), ("ну", "от"),
             ("ну", "типу"), ("так", "сказати")}


HESIT = re.compile(r"^(и+|е+|е+м+|мм+|а{2,}|а+м+|хм+|uh+|um+|hm+|eh+)$")   # «а», «м» поодинці — не чіпаємо


def repeat_hints(words, window=6.0):
    """Одне й те саме значуще слово двічі за кілька секунд («видаляє повтори… сказав повтор», «цікаво… цікаво»):
    у стиснутому монтажі звучить як помилка. Повертає рядки-підказки для Claude."""
    ws = [w for w in words or [] if not w.get("filler")]
    stem = lambda t: _norm_word(t)[:5]
    out, seen = [], set()
    for i, w in enumerate(ws):
        k = stem(w["word"])
        if len(_norm_word(w["word"])) < 5 or k in seen:
            continue
        crossed = False
        for w2 in ws[i + 1:]:
            if w2["start"] - w["start"] > window:
                break
            if stem(w2["word"]) == k and crossed:
                seen.add(k)
                out.append("«%s» (%.1f с) і «%s» (%.1f с)" % (str(w["word"]).strip(" ,.!?…"), w["start"],
                                                         str(w2["word"]).strip(" ,.!?…"), w2["start"]))
                break
            if str(w2["word"]).strip()[-1:] in ".!?…":
                crossed = True          # повтор у межах одного речення («робити субтитри, робити текст») — це не помилка
    return out


def mark_fillers(words):
    """Слова-паразити («ну», «типу», «скажімо так», «в принципі», «коротше», «еее»): позначаємо, щоб розмовне
    відео їх вирізало. Лише там, де вони відокремлені (комою, паузою чи стоять на початку фрази) — «такого типу»
    чи «ну а що» в середині думки не чіпаємо. Повертає вирізані."""
    ws = [w for w in words if str(w.get("word", "")).strip()]
    nw = [_norm_word(w["word"]) for w in ws]
    raw = [str(w["word"]).strip() for w in ws]
    out = []

    def isolated(i, j):          # слова ws[i..j]
        before = i == 0 or raw[i - 1][-1:] in ",.!?…;:" or ws[i]["start"] - word_end(ws[i - 1]) > 0.25
        after = j == len(ws) - 1 or raw[j][-1:] in ",.!?…;:" or ws[j + 1]["start"] - word_end(ws[j]) > 0.25
        return before and after or (before and raw[j][-1:] == ",")
    i = 0
    while i < len(ws):
        if i + 1 < len(ws) and (nw[i], nw[i + 1]) in FILLERS_2 and isolated(i, i + 1):
            ws[i]["filler"] = ws[i + 1]["filler"] = True
            out.append(raw[i] + " " + raw[i + 1])
            i += 2
            continue
        if HESIT.match(nw[i].replace("-", "")) or (nw[i] in FILLERS_1 and isolated(i, i)):
            ws[i]["filler"] = True          # «и-и», «еее», «ммм» — завжди паразит, де б не стояв
            out.append(raw[i])
        i += 1
    return out


def talk_sentences(segs, words):
    """Розмовне відео: межа шматка — на межі тієї самої фрази, яку бачив Claude (phrase_segments), а не посеред неї.
    Раніше межі тягнулися до найближчої крапки (до 6 с) — у мові «через коми» це повертало назад вирізаний
    Claude фальстарт чи повтор («мені потрібно трошечки розвивати… мені треба трошечки розвивати»)."""
    if not words:
        return segs
    ph = phrase_segments(words)
    out = []
    for x in segs:
        st, en = float(x["start"]), float(x["end"])
        nst, nen = st, en
        for p in ph:
            if p["start"] + 0.25 < st < p["end"] - 0.25:      # почали посеред фрази — з її початку
                nst = min(nst, p["start"] - 0.05)
            if p["start"] + 0.25 < en < p["end"] - 0.25:      # закінчили посеред фрази — до її кінця
                nen = max(nen, p["end"] + 0.05)
        if st - nst > 0.3 or nen - en > 0.3:
            _log("Розмовне відео: шматок %.1f–%.1f → %.1f–%.1f — до меж фрази" % (st, en, nst, nen))
        x = dict(x, start=round(max(0.0, nst), 3), end=round(nen, 3))
        if out and out[-1]["source"] == x["source"] and x["start"] < out[-1]["end"] + 0.05 \
                and x["end"] > out[-1]["start"]:
            out[-1]["end"] = max(out[-1]["end"], x["end"])
            out[-1]["start"] = min(out[-1]["start"], x["start"])
            continue
        out.append(x)
    return out


def snap_words(st, en, words, sdur):
    """Межі шматка — не посеред слова: слово, яке перетинає межу, лишається там, де його більша частина."""
    for w in words or []:
        a, b = w["start"], word_end(w)        # розтягнуте Whisper слово не «відрізає» кінець фрази
        if a < st < b:
            st = a - 0.12 if (b - st) > (st - a) else b
        if a < en < b:
            en = b + 0.08 if (en - a) >= (b - en) else a - 0.02
    return max(0.0, st), min(sdur, en)


def compress_segments(segs, window):
    """Склеює фрази у вікна по window секунд, щоб вмістити дуже довгий матеріал."""
    out, cur = [], None
    for s in segs:
        if cur and s["start"] - cur["start"] < window:
            cur["end"] = s["end"]
            cur["text"] += " " + s["text"]
        else:
            if cur:
                out.append(cur)
            cur = dict(s)
    if cur:
        out.append(cur)
    for c in out:
        if len(c["text"]) > 220:
            c["text"] = c["text"][:220] + "…"
    return out


# ======================================================================= сюжет за змістом мови

STORY_ARCS = {
    "auto": "обери структуру сам, як найсильніше розкриється зміст",
    "hook": "гачок → контекст → розвиток → кульмінація → фінальна думка",
    "chrono": "хронологічно: як усе відбувалось, від початку до кінця",
    "themes": "тематично: блоки за темами, кожен з власною думкою, з переходами між ними",
    "qa": "питання → відповідь: як інтерв'ю, кожна відповідь розкриває одне питання",
}

STORY_SYSTEM = """Ти — сценарист-документаліст і монтажер. Тобі дають розшифровки всього відзнятого матеріалу
(з таймкодами фраз). Твоє завдання — зрозуміти СЕНС: про що люди насправді говорять, яка тут історія,
де емоція, де жарт, де головна думка — і скласти з цього логічний сюжет для короткого відео.

Правила:
- бери лише те, що справді сказано; не вигадуй цитат і не змінюй слова;
- межі цитат — по фразах: start = початок першого слова, end = кінець останнього; ніколи не різати посеред думки;
- прибирай повтори, «ееее», фальстарти, обірвані речення, технічні розмови («пишемо?», «ще раз»);
- історія має працювати й без контексту: глядач, що бачить ролик уперше, має зрозуміти, про що він;
- сильний початок (гачок у перші 2–3 секунди) і фінал, що закриває думку;
- загальна довжина цитат має вміщатися в задану тривалість, лишаючи місце на перебивки.

Відповідь — ТІЛЬКИ JSON:
{"logline": "одне речення: про що історія",
 "videos": [{"title": "...",
             "arc": [{"beat": "Гачок", "goal": "навіщо ця частина",
                      "quotes": [{"source": 3, "start": 12.4, "end": 18.9, "text": "дослівно", "why": "чому саме це"}],
                      "broll": "що показати як перебивку на цій частині"}]}],
 "skip": [{"source": 2, "start": 40.0, "end": 55.0, "why": "повтор / шум / не по темі"}]}"""


def story_input(job, data, max_chars=140000):
    """Повні розшифровки всіх джерел для проходу «сенсу»."""
    s = job["settings"]
    head = [f"ЗАПИТ АВТОРА: {job['prompt'].strip() or '(порожній)'}",
            f"ГОЛОВНА ДУМКА ВІД АВТОРА: {s.get('story_idea') or '(не задана — знайди сам)'}",
            f"СТРУКТУРА: {STORY_ARCS.get(s.get('story_arc', 'auto'), STORY_ARCS['auto'])}",
            f"СКІЛЬКИ ВІДЕО: {s['num_videos']}", f"ДОВЖИНА КОЖНОГО: {s['video_length']}",
            "", "МАТЕРІАЛ:"]
    body = []
    for src in job["sources"]:
        segs = data.get(src["id"], {}).get("segs") or []
        body.append(f"\n===== ДЖЕРЕЛО {src['id']}: «{src['name']}», {hms(src['duration'])} =====")
        if segs:
            body += [f"[{x['start']:.1f}–{x['end']:.1f}] {x['text']}" for x in segs]
            if s.get("cut_bad", True):
                body += retake_text(segs)
        else:
            body.append("(мови немає — лише картинка, годиться для перебивок)")
    txt = "\n".join(head + body)
    if len(txt) > max_chars:      # дуже багато мови — зливаємо фрази у вікна
        body = []
        for src in job["sources"]:
            segs = compress_segments(data.get(src["id"], {}).get("segs") or [], 15)
            body.append(f"\n===== ДЖЕРЕЛО {src['id']}: «{src['name']}», {hms(src['duration'])} =====")
            body += [f"[{x['start']:.1f}–{x['end']:.1f}] {x['text']}" for x in segs] or ["(мови немає)"]
        txt = "\n".join(head + body)[:max_chars]
    return txt


def story_pass(client, model, job, data, check, on_progress):
    """Claude читає всі розшифровки й складає сюжет. Повертає (сюжет або None, usage)."""
    import threading
    res = {}

    def call():
        try:
            r = client.messages.create(model=model, max_tokens=20000, system=STORY_SYSTEM,
                                       messages=[{"role": "user", "content": story_input(job, data)}],
                                       extra_body={"output_config": {"effort": _EFFORT[0]}})
            res["r"] = r
        except Exception as e:      # noqa: BLE001
            res["e"] = e
    th = threading.Thread(target=call, daemon=True)
    th.start()
    t0 = time.time()
    while th.is_alive():
        check()
        on_progress(min(0.95, 1 - math.exp(-(time.time() - t0) / 25.0)))
        time.sleep(0.4)
    if "e" in res:
        _log(f"Сюжет: помилка {res['e']!r}")
        if "Authentication" in type(res["e"]).__name__:
            raise res["e"]
        return None, None
    r = res["r"]
    text = "".join(getattr(b, "text", "") for b in r.content if getattr(b, "type", "") == "text")
    story = try_parse(text, need="videos")
    _log(f"Сюжет: {len(text)} символів, usage={getattr(r, 'usage', None)}")
    if not story:
        _log("Сюжет не розібрано — монтую без нього")
        return None, r.usage
    # прибираємо цитати з неіснуючих джерел і неправильними межами
    ids = {x["id"]: x["duration"] for x in job["sources"]}
    for v in story.get("videos") or []:
        for b in v.get("arc") or []:
            ok = []
            for q in b.get("quotes") or []:
                try:
                    sid, a, e = int(q.get("source")), float(q.get("start")), float(q.get("end"))
                except (TypeError, ValueError):
                    continue
                if sid in ids and 0 <= a < e <= ids[sid] + 0.5:
                    ok.append(dict(q, source=sid, start=round(a, 2), end=round(min(e, ids[sid]), 2)))
            b["quotes"] = ok
    _log("Сюжет: " + str(story.get("logline", ""))[:200] + " | біти: " + "; ".join(
        f"{b.get('beat')}({len(b.get('quotes') or [])})" for v in story.get("videos") or [] for b in v.get("arc") or []))
    return story, r.usage


def story_text(job):
    """Блок «СЮЖЕТ» для основного запиту на монтаж."""
    st = job.get("story")
    s = job["settings"]
    if not st:
        return ""
    w = int(s.get("story_weight", 70))
    prio = ("сенс понад усе: цитати цілі, темп підлаштовуй під мову" if w >= 75 else
            "баланс: історія зрозуміла, але ритм живий — довгі цитати можна розбити перебивками" if w >= 40 else
            "динаміка понад усе: лише найсильніші короткі фрази, швидкий ритм")
    lines = ["СЮЖЕТ (з аналізу змісту мови — ДОТРИМУЙСЯ ЙОГО):", f"Логлайн: {st.get('logline', '')}", f"Пріоритет: {prio}."]
    for i, v in enumerate(st.get("videos") or [], 1):
        lines.append(f"\nВідео {i}: «{v.get('title', '')}»")
        for b in v.get("arc") or []:
            lines.append(f"• {b.get('beat', '')} — {b.get('goal', '')}")
            for q in b.get("quotes") or []:
                lines.append(f"    цитата: джерело {q['source']}, {q['start']:.1f}–{q['end']:.1f} с: «{q.get('text', '')}»")
            if b.get("broll"):
                lines.append(f"    перебивки: {b['broll']}")
    if st.get("skip"):
        lines.append("\nНЕ БРАТИ: " + "; ".join(
            f"джерело {x.get('source')}, {x.get('start')}–{x.get('end')} с ({x.get('why', '')})" for x in st["skip"][:30]))
    lines.append(
        "\nЯК МОНТУВАТИ ЗА СЮЖЕТОМ:\n"
        "- іди за бітами сюжету по черзі; цитати бери з тими межами, що вказані (можна розбити довгу на 2–3 шматки "
        "з перебивкою між ними, але кожен шматок — ціла фраза);\n"
        "- поки людина говорить, у кадрі вона сама — її звук іде разом із її відео; перебивки ставлять між фразами;\n"
        "- не ріж фразу посеред слова і не переставляй слова так, щоб змінився сенс;\n"
        "- перший шматок — гачок, останній — фраза, що закриває думку.")
    return "\n".join(lines)


def speech_spans(data, sid):
    return [(float(x["start"]), float(x["end"])) for x in (data.get(sid, {}).get("segs") or [])]


def speech_frac(st, en, spans):
    if en <= st:
        return 0.0
    ov = sum(max(0.0, min(en, b) - max(st, a)) for a, b in spans)
    return ov / (en - st)


def snap_phrase(st, en, spans, sdur, slack=1.2, end_slack=10.0):
    """Межі шматка — по фразах: початок не посеред фрази, кінець — коли фраза договорена."""
    for a, b in spans:
        if a < st < b and st - a <= slack:
            st = max(0.0, a - 0.1)
            break
    for a, b in spans:
        if a < en < b and b - en <= end_slack:
            en = min(sdur, b + 0.15)
            break
    return st, en


# ---- невдалі дублі: підказки з розшифровки (самі рішення — за Claude, він ще й бачить кадри)
RETAKE_CUES = ("ще раз", "ще разок", "заново", "спочатку давай", "стоп", "дубль", "давай ще", "не те",
               "перезапиш", "запиши ще", "one more time", "let me start", "start over", "take two", "redo")
AGENTS = {
    "promo": ("Промо пісні", """- мета: людина дослухала й захотіла знайти трек; ролик — реклама пісні, а не концерту;
- перша 1 с — найсильніший рядок / приспів / найемоційніший кадр (зачіпка), жодних повільних вступів;
- склейки рівно в біт, на сильних долях; на ключових словах пісні — крупний план обличчя;
- 15–25 с, якщо автор не сказав інакше; кінець — на рядку, що лишає бажання слухати далі (не на тиші);
- у підписі — заклик послухати трек; хештеги про музику й жанр."""),
    "concert": ("Концерт", """- бери піки енергії: дропи, момент, коли зал співає чи стрибає, крик, руки вгору, світло й дим;
- чергуй сцену й зал: артист — реакція людей — загальний план; не бери шматки, де нічого не відбувається;
- темп росте до кульмінації; склейки в біт; ролик закінчується на піку, а не на затуханні;
- живий звук концерту лишай, якщо окремий трек не накладено."""),
    "live": ("Лайв під трек — уся пісня з кількох камер", """- це не промо-нарізка, а лайв-відео цілої пісні: глядач має відчути, що він на концерті; звук — трек автора
  (живий звук з концерту), картинку монтуєш під нього як режисер концертного фільму;
- ПЕРШІ 3 СЕКУНДИ — АРТИСТ: ролик відкривається співаком (крупний чи середній план зі сцени), а не дроном чи залом;
  вступ далі — максимум 1–2 загальні плани чи дрон (разом ≤ 5 с), потім знову сцена й люди на ній;
- ДРОНИ Й ДУЖЕ ЗАГАЛЬНІ ПЛАНИ ЗАЛУ — ПРИПРАВА, НЕ ОСНОВА: разом не більше 15% ролику, ніколи два такі шматки
  поспіль; основа лайву — камери на сцені (артист, музиканти);
- ЙДИ ЗА БУДОВОЮ ПІСНІ (див. «ВОКАЛ» і «МУЗИКА»): вступ — сцена, світло, один проліт дрона;
  куплет — спокійніше: артист середнім і крупним планом, ОДИН РЯДОК = ОДИН ПЛАН, склейка на початку чи в кінці
  рядка, не посеред слова; приспів і кульмінація — темп росте: зал, руки, загальні плани, дрон на піку;
  проігрaш / без вокалу — музиканти (барабани, гітара), зал, дрони; фінал — загальний план або дрон, останній акорд тримай;
- НЕ ЧЕРГУЙ ДЖЕРЕЛА ПО КОЛУ. Кожен план обирай під момент пісні: хто зараз головний (голос, соло, зал);
- коли співають — щонайменше 2/3 часу видно співака (ліпсінк-джерела); перебивки на зал чи музикантів — між рядками;
- джерела без звуку (дрони, прольоти над залом) — на вступ, проігрaші, переходи між частинами, кульмінацію й фінал;
  у куплеті посеред рядка дрон не став; не частіше ніж раз на 15–20 с, якщо це не проігрaш;
- довжина ролика — увесь вибраний шматок треку; темп склейок — з налаштування «динаміка», але в куплетах плани
  довші, у приспівах коротші: різниця між частинами має відчуватись;
- у підписі — що це лайв і де він був, якщо це видно з матеріалу."""),
    "vlog": ("Влог", """- історія дня по порядку: зав'язка (куди/навіщо) → події → підсумок чи панчлайн;
- де людина говорить у камеру — сенс важливіший за картинку: не обривай фрази, бери цілі думки;
- між розмовами — короткі (1–2 с) живі кадри місця й людей, щоб тримати темп;
- прибирай очікування, дорогу без подій, повтори; лишай емоції й смішні моменти."""),
    "trend": ("Тренд", """- 7–15 с, якщо автор не сказав інакше; одна ідея — один ролик;
- зачіпка в першу 0,5 с, панчлайн / розв'язка — в останні 1–2 с;
- кінець має склеюватися з початком (луп), щоб ролик передивлялись;
- темп швидкий: шматки 0,5–2 с; жодних пояснень і вступів."""),
}
HOOK_RULES = """ЗАЧІПКА — ПЕРША СЕКУНДА (від цього залежить, чи людина взагалі подивиться ролик):
- у стрічці глядач вирішує за пів секунди; чіпляє ОДИН чіткий герой: обличчя крупно, людина великим планом,
  силует на контрасті, дія чи жест — а не «гарний пейзаж з маленькою фігурою» чи загальний план без героя;
- біля кожного джерела є «Зачіпка джерела N» — оцінки детектора (обличчя/люди/контраст) для моментів. ПЕРШИЙ
  шматок кожного ролика бери з моменту з найвищою оцінкою (бажано ≥ 60); на старт ніколи не став момент з
  оцінкою < 35 — пейзажі й загальні плани лишай для середини (орієнтація, подих);
- перший шматок короткий (0,6–1,5 с) і вже «в дії»: людина співає / дивиться в камеру / рухається, а не готується;
- у різних роликах — різні зачіпки (різні моменти, не той самий кадр)."""
HOOK_TEXT_RULES = """ТЕКСТ-ЗАЧІПКА: для кожного ролика додай поле "hook_text" — 1 короткий рядок (3–9 слів), який висить
великим шрифтом перші 2–3 секунди. Пиши від імені автора, по-людськи і чесно, як думку чи зізнання, що хочеться
дочитати й дослухати («я написав це, коли…», «пісня для тих, хто…», конкретна деталь, легка зухвалість). Не рядок
пісні, не назва треку, не «дивись до кінця», без хештегів і без емодзі. Мова — як у запиті автора."""
HOOK_VARIANTS_RULES = """ВАРІАНТИ ЗАЧІПКИ ДЛЯ ТЕСТУ: роби ролики групами по %(n)d версії. У межах групи все однакове
(ті самі шматки, порядок, довжина), крім ПОЧАТКУ — перших 1–2 шматків: у кожної версії свій тип зачіпки (напр.
обличчя крупно / силует чи дія / найсильніший рядок з першої секунди / загадковий кадр). Різні hook_text теж.
"title" кожної версії починай з «Хук <тип> · », щоб автор порівняв статистику. Загальна кількість роликів =
кількість груп × %(n)d (кількість груп = «скільки відео зробити», округлено вниз, мінімум 1)."""
GREET = ("привіт", "привітик", "вітаю", "всім", "друзі", "hello", "hi", "hey")
TALK_RULES = """РОЗМОВНЕ ВІДЕО (головне правило цього монтажу — сенс сказаного, а не картинка):
- кожен ролик — ЗАКІНЧЕНА думка: має початок і кінець, глядач розуміє, про що мова, без контексту;
- шматки йдуть У ТОМУ ПОРЯДКУ, у якому автор це сказав (програма сама відсортує); лише ПЕРШИМ шматком можна
  поставити найсильнішу закінчену фразу з будь-якого місця як зачіпку — і далі думка з початку;
- привітання й представлення на початку («Привіт!», «Мене звати…») — це не фальстарт, лишай їх;
- ріж тільки на межах фраз зі списку; не обривай речення; не склеюй шматки так, що змінюється сенс;
- НІКОЛИ не викидай частину речення: підмет, присудок, заперечення («не»), «я зробив», «тому що» — без них
  сенс змінюється. Пауза чи запинка посеред речення — не привід його різати: tighten сам прибере паузу;
- прибирай повтори, фальстарти, «ееее», довгі паузи (tighten: true на кожному шматку);
- одне значуще слово двічі за кілька секунд («видаляє повтори… сказав повтор», «цікаво… мені дуже цікаво») після
  стискання пауз звучить як помилка монтажу: лиши одне — прибери менш потрібну фразу чи вставку цілком;
- ремарки не для глядача (про попередні дублі, «я там раніше сказав…», «цей кадр») — прибирай цілими
  фразами, якщо без них думка лишається зрозумілою;
- НЕ вирізай тему ролику й фразу, на яку посилається наступна («за цим», «це», «тому», «так»): якщо після вирізки
  слово «цим/це» вказує в нікуди — сенс зламано, лиши обидві. Перелік чи паралель («робити субтитри, робити текст»,
  «в такому виді, в такому стані») — це стиль мови, а не повтор;
- якщо роликів більше, ніж закінчених думок у матеріалі, — зроби менше роликів, а не повтори тих самих фраз;
- жодних переходів, ефектів, «кліпового» нелінійного монтажу; кадрування — середній / крупний план на обличчі
  (програма сама змінює крупність на склейках, щоб сховати стрибок);
- шматок — це ЦІЛІ речення (зазвичай 3–25 с): починай з початку речення, закінчуй на його кінці. Запинки, «е-е» й
  паузи всередині програма виріже сама — тож не дроби речення на дрібні шматки заради них;
- довжина ролику — ЯК ПРОСИТЬ АВТОР (запит і «тривалість» вище важливіші за повноту): відбирай найсильніше, поки не
  влізе. Якщо сенс справді не вміщується — зроби найближче до потрібної довжини і в "notes" чесно скажи, скільки
  вийшло і чому (не віддавай мовчки 3 хвилини замість хвилини)."""

TALK_BED_RULE = """МУЗИКА ПІД ГОЛОС: під розмову йде тиха музика. Для кожного ролику додай поле "music_drop": номер шматка
(з 1, не перший), ПЕРЕД яким музику на ~1 с прибрати в тишу — перед найсильнішою, найемоційнішою фразою (так тиша
підкреслить слова). Якщо такої фрази немає — не додавай поле."""

BROLL_RULE = """ПЕРЕБИВКИ (B-roll): нижче — список файлів автора з коротким описом, що в них. Коли автор говорить про те, що
є на перебивці (людина, місце, подія, альбом, фото), — постав її поверх його обличчя, поки він це каже. Для кожного
ролику — поле "broll": [{"file": "назва файлу зі списку", "at": секунда ролику, "dur": 2–6, "from": секунда у файлі
(для відео; для фото — 0)}]. Не більше однієї перебивки на 6–8 с, не на самому початку (зачіпка — обличчя), не
перекривай найемоційніші фрази. Немає доречних — порожній список."""


BAD_TAKES_RULES = """НЕВДАЛІ ДУБЛІ Й НЕЦІКАВЕ (увімкнено — прибирай суворо):
- якщо фразу сказано кілька разів (фальстарт, перезапис) — бери ЛИШЕ останній повний і чистий варіант, попередні не бери;
- не бери: обірвані речення, запинки й «ееее», «ще раз», «стоп», «пишемо?», сміх після помилки, технічні розмови;
- не бери кадри, де людина дивиться в телефон чи копирсається в ньому, поправляє камеру, відходить або виходить з кадру,
  чекає мовчки; камера дивиться в підлогу чи небо, трясеться при ввімкненні, розфокус, закритий об'єктив, рука в кадрі;
- перші й останні 1–2 секунди запису зазвичай — увімкнення/вимкнення камери: не бери їх, якщо там нічого важливого;
- довгі порожні паузи без дії — пропускай; але природні реакції, емоції й живі моменти лишай — нецікаве ≠ тихе."""


def retake_hints(segs, window=150.0):
    """Ймовірні невдалі дублі в одному джерелі: фраза повторюється далі (майже ті самі слова) або містить
    «ще раз», «стоп»… Повертає [(start, end, чому)]."""
    import difflib
    import re
    norm = lambda t: re.sub(r"[^\w\s']", " ", (t or "").lower()).split()
    toks = [norm(x.get("text")) for x in segs]
    out = []
    for i, x in enumerate(segs):
        why = None
        low = " " + " ".join(toks[i]) + " "
        cue = next((c for c in RETAKE_CUES if " " + c + " " in low or low.strip().startswith(c)), None)
        if cue and len(toks[i]) > 5:
            # «І ще раз привіт…», «хотів ще раз зробити тест…» — звичайна мова, а не перезапис:
            # репліка-перезапис коротка або стоїть у самому кінці фрази
            k = low.find(" " + cue + " ")
            after = low[k + len(cue) + 2:].split() if k >= 0 else []
            if (after and after[0] in GREET) or len(after) > 2:
                cue = None
        if cue:
            why = "у фразі «%s» — схоже на технічну репліку/перезапис" % cue
        if len(toks[i]) >= 3:
            a = " ".join(toks[i])
            for j in range(i + 1, len(segs)):
                if segs[j]["start"] - x["end"] > window:
                    break
                if len(toks[j]) < 3:
                    continue
                b = " ".join(toks[j])
                # той самий початок фрази або майже той самий текст — перший варіант, імовірно, невдалий
                head = min(len(toks[i]), len(toks[j]), 5)
                same_head = toks[i][:head] == toks[j][:head] and head >= 3
                if same_head or difflib.SequenceMatcher(None, a, b).ratio() >= 0.72:
                    why = "фразу повторено далі о %.1f с — це, мабуть, невдалий дубль" % segs[j]["start"]
                    break
        if why:
            out.append((float(x["start"]), float(x["end"]), why))
    return out


def retake_text(segs):
    h = retake_hints(segs or [])
    if not h:
        return []
    return (["Ймовірні невдалі дублі (підказка Svit за текстом — перевір по кадрах, але зазвичай не бери їх):"]
            + ["[%.1f–%.1f] %s" % hh for hh in h[:60]])


def live_take(job):
    """Лайв цілої пісні з кількох камер під трек автора: ≥2 джерела синхронізовані з треком і шматок треку ≥ 60 с.
    Тоді замість «Промо пісні» (15–25 с реклама) працює агент «Лайв» — монтаж за будовою пісні."""
    s = job.get("settings") or {}
    if s.get("talk_mode") or s.get("agent") not in ("promo", "concert", "live"):
        return False
    if s.get("agent") == "live":
        return True
    mi = job.get("music_info") or {}
    return len(job.get("sync") or {}) >= 2 and float(mi.get("length") or 0) >= 60


def vocal_text(job):
    """Де в треку співають, а де проігрaш — з почутих слів (час від початку ролика)."""
    heard = job.get("lyrics_heard") or job.get("vocal_heard") or []
    mi = job.get("music_info") or {}
    if not heard or not mi:
        return ""
    ms0, ln = float(mi.get("start", 0)), float(mi.get("length") or 0)
    ws = sorted((float(w["start"]) - ms0, float(w["end"]) - ms0, str(w.get("word", "")).strip())
                for w in heard if isinstance(w, dict) and w.get("start") is not None)
    ws = [w for w in ws if w[1] > 0 and w[0] < ln]
    if not ws:
        return ""
    ph, cur = [], [ws[0]]
    for w in ws[1:]:
        if w[0] - cur[-1][1] > 1.2 or w[0] - cur[0][0] > 9:
            ph.append(cur)
            cur = [w]
        else:
            cur.append(w)
    ph.append(cur)
    out, t = [], 0.0
    for p in ph:
        a, b = max(0.0, p[0][0]), min(ln, p[-1][1])
        if a - t >= 3:
            out.append("%.1f–%.1f с: без вокалу" % (t, a))
        out.append("%.1f–%.1f с: співають «%s»" % (a, b, " ".join(x[2] for x in p)[:70]))
        t = b
    if ln - t >= 3:
        out.append("%.1f–%.1f с: без вокалу" % (t, ln))
    return ("ВОКАЛ (з розпізнавання треку; слова можуть бути з помилками, важливі межі): де співають і де проігрaш. "
            "Склейки став між фразами, не посеред; «без вокалу» — місце для залу, музикантів і дронів:\n"
            + "\n".join(out[:120]))


def build_content(job, data, frames, refs, seg_window=0, frame_step=1, ref_videos=None):
    s = job["settings"]
    _DEDUP.update({"in": 0, "out": 0})
    head = [
        f"ЗАПИТ АВТОРА:\n{job['prompt'].strip() or '(порожній — зроби найкращі короткі відео)'}",
        "",
        "НАЛАШТУВАННЯ:",
        f"- скільки відео зробити: {s['num_videos']}",
        f"- довжина кожного відео: {s['video_length']}",
        f"- формат кадру: {s['format_label']}",
        f"- розміщення: {s['layout_label']}",
        f"- динаміка (темп нарізки): {PACE_TEXT.get(s.get('pace', 'normal'), PACE_TEXT['normal'])}",
        f"- зуми: {zoom_text(s)}",
        f"- абстрактність ідей: {abstract_text(s.get('abstract', 25))}",
        f"- cinematic: {cinematic_text(s)}",
        ("- МОВА ТЕКСТІВ: усі title, caption, hashtags, why і notes пиши АНГЛІЙСЬКОЮ (автор користується англійським інтерфейсом)."
         if s.get("ui_lang") == "en" else "- мова текстів (title, caption, why, notes): українська."),
        f"- ефекти: {fx_text(s)}",
        f"- переходи: {tr_text(s)}",
        f"- вінтаж / фактура (look): {look_text(s)}",
    ]
    if s.get("frames"):
        head += ["", "Додай у JSON верхнього рівня поле \"seen\": {\"<номер джерела>\": \"1–2 речення: що в кадрі — "
                 "хто/що, де, план, світло, що відбувається\"} — для журналу автора, коротко."]
    ag_ = "live" if live_take(job) else s.get("agent")
    if ag_ in AGENTS and not s.get("talk_mode"):
        head += ["", "АГЕНТ «%s» — ти зараз саме такий монтажер:\n%s" % AGENTS[ag_]]
    if s.get("talk_mode"):
        head += ["", TALK_RULES + ("" if s.get("talk_hook", True) else
                                   "\n- зачіпку з середини не став: ролик іде від початку думки.")]
    if s.get("talk_mode") and s.get("talk_bed"):
        head += ["", TALK_BED_RULE]
    if job.get("broll"):
        head += ["", BROLL_RULE]
        if s.get("subtitles") and s.get("talk_accent", True):
            head += ["АКЦЕНТИ: додай у JSON верхнього рівня поле \"talk_accents\": 3–8 ключових слів зі сказаного — "
                     "на яких тримається думка (нове, важливе, емоційне; не службові «і», «я», «так», «що»). Пиши "
                     "точно в тій формі, як у розпізнаному тексті. Програма виділить ці слова в субтитрах."
                     + (" Де емодзі справді доречне (не більше 3 на ролик), пиши елемент як пару [\"слово\", \"😮\"], "
                        "інакше просто рядком." if s.get("talk_emoji", True) else "")]
        cd = int(s.get("talk_condense", 30) or 0)
        if cd >= 15:
            head += ["СТИСНУТИ ДУМКУ (%d/100): спершу для себе визнач план думки автора (про що, що хоче, чому, як). "
                     "Якщо одну й ту саму думку сказано кількома формулюваннями — бери ОДНЕ найкраще, решту пропускай "
                     "цілими фразами. %s Сенс, факти й особисті деталі не змінюй і не втрачай; не склеюй так, щоб "
                     "з'явилась думка, якої автор не казав." % (cd, "Прибирай лише явні повтори." if cd < 45 else
                     "Прибирай повтори, відступи від теми й «воду» — лишай суть." if cd < 75 else
                     "Зроби коротку вижимку: лише ключові тези, найсильніші формулювання.")]
    if s.get("cut_bad", True):
        head += ["", BAD_TAKES_RULES]
    if job.get("hooks") and not s.get("talk_mode"):
        head += ["", HOOK_RULES]
    if s.get("hook_text") and not s.get("talk_mode"):
        head += ["", HOOK_TEXT_RULES]
    nv = int(_f(s.get("hook_variants"), 0))
    if nv >= 2:
        head += ["", HOOK_VARIANTS_RULES % {"n": nv}]
    if s.get("insights"):
        head += ["", "АНАЛІТИКА АВТОРА — що реально спрацювало в його попередніх відео (за статистикою переглядів і "
                 "утримання). Це важливіше за загальні поради: спирайся на це, коли вибираєш зачіпку, довжину, текст "
                 "і темп:\n" + str(s["insights"])[:3000]]
    if s.get("edit_rules"):
        head += ["", "ЯК АВТОР ПРАВИВ ТВОЇ ПОПЕРЕДНІ МОНТАЖІ (порівняння твоїх таймлайнів з тим, що він залишив у DaVinci). "
                 "Це його живі рішення — вони важливіші за загальні правила вище; не повторюй того, що він виправляв:\n"
                 + str(s["edit_rules"])[:2500]]
    head += ["", "МАТЕРІАЛ:"]
    for src in job["sources"]:
        head.append(f"- джерело {src['id']}: «{src['name']}», {hms(src['duration'])}")
    content = [{"type": "text", "text": "\n".join(head)}]
    for src in job["sources"]:
        d = data[src["id"]]
        parts = [f"\n===== ДЖЕРЕЛО {src['id']}: «{src['name']}» ====="]
        segs = compress_segments(d["segs"], seg_window) if seg_window else d["segs"]
        if not seg_window and d.get("words") and len(d["words"]) < 4000:
            segs = phrase_segments(d["words"]) or segs
        if segs:
            parts.append("Текст (фрази з точним часом — ріж ЛИШЕ на межах фраз: початок шматка = початок фрази, "
                         "кінець = кінець фрази; ніколи посеред фрази чи слова):" if not seg_window else "Текст:")
            parts += [f"[{x['start']:.1f}–{x['end']:.1f}] {x['text']}" for x in segs]
            if s.get("cut_bad", True):
                parts += retake_text(d["segs"])
            if s.get("talk_mode"):
                rh = repeat_hints(d.get("words"))
                if rh:
                    parts.append("Те саме слово двічі поруч (у стиснутому ролику звучить як повтор — лиши одне, прибери "
                                 "менш потрібну фразу чи вставку цілком): " + "; ".join(rh[:15]))
            st_ = [w for w in d.get("words") or [] if w.get("stress")]
            if st_:
                parts.append("Наголоси голосом (автор сказав ці слова помітно гучніше/протяжніше — це те, що для нього "
                             "головне; добрі кандидати на акценти, зачіпку й крупний план): " +
                             ", ".join("%s (%.1f)" % (str(w["word"]).strip(" ,.!?…"), w["start"]) for w in st_[:40]))
        elif s.get("transcribe"):
            parts.append("Текст: слів не знайдено.")
        if d["energy"]:
            parts.append("Енергія звуку (цифра = 1 секунда):")
            parts.append(energy_text(d["energy"]))
        content.append({"type": "text", "text": "\n".join(parts)})
        fr0 = frames.get(src["id"], [])
        if not s.get("talk_mode") and len(fr0) >= 3:
            try:
                mt = motion_text(fr0)
                if mt:
                    content.append({"type": "text", "text": mt})
            except Exception as e:      # noqa: BLE001
                _log(f"Рух у кадрі: {e!r}")
        hk = (job.get("hooks") or {}).get(str(src["id"]))
        if hk:
            import hook as _hk
            content.append({"type": "text", "text": _hk.hook_text(src["id"], hk)})
        fr = dedupe_frames(fr0)[::frame_step]
        _DEDUP["in"] += len(fr0)
        _DEDUP["out"] += len(fr)
        for i0 in range(0, len(fr), 4):
            chunk = fr[i0:i0 + 4]
            content.append({"type": "text", "text": f"Кадри джерела {src['id']} (зліва направо, згори вниз): "
                            + ", ".join(f"{k + 1}) {t:.1f} с" for k, (t, _) in enumerate(chunk))})
            try:
                sheet = contact_sheet(chunk) if len(chunk) > 1 else chunk[0][1]
                content.append(b64img(sheet))
                _save_seen(src["id"], i0 // 4, sheet)
            except Exception:
                for _, jpg in chunk:
                    content.append(b64img(jpg))
    for i, jpg in enumerate(refs, 1):
        content.append({"type": "text", "text": f"Скрін-приклад від автора №{i}:"})
        content.append(b64img(jpg))
    import refs as _r
    for i, rv in enumerate(ref_videos or [], 1):
        content.append({"type": "text", "text": _r.ref_text(i, rv)})
        for t, jpg in rv["frames"][::frame_step]:
            content.append({"type": "text", "text": f"Кадр референсу №{i}, {t:.1f} с"})
            content.append(b64img(jpg))
    if job.get("story"):
        content.append({"type": "text", "text": story_text(job)})
    if job.get("vgroups"):
        content.append({"type": "text", "text": "ГРУПИ СХОЖИХ ДЖЕРЕЛ (знімають той самий об'єкт чи локацію — "
                        "не став їх поруч, з кожної групи бери кілька найкращих моментів, а не все підряд): "
                        + visual_groups_text(job)})
    if job.get("soundtrack") and job.get("st_tracks"):
        content.append({"type": "text", "text": soundtrack_text(job)})
    if job.get("music_info"):
        import music as _m
        content.append({"type": "text", "text": _m.music_text(job["music_info"])})
        vt = vocal_text(job)
        if vt:
            content.append({"type": "text", "text": vt})
        if job.get("lyrics_timing"):
            ms0 = float(job["music_info"].get("start", 0))
            ll = [f"{max(0, ln['start'] - ms0):.1f}–{ln['end'] - ms0:.1f} с: {ln['text']}"
                  for ln in job["lyrics_timing"] if ln["end"] > ms0][:80]
            if ll:
                content.append({"type": "text", "text": "РЯДКИ ПІСНІ (час від початку ролика; субтитри з ними додасть "
                                "програма — сам їх не пиши). Став склейки на початках рядків і фраз, крупні плани "
                                "на ключових словах:\n" + "\n".join(ll) +
                                "\n\nДодай у JSON верхнього рівня поле \"lyric_accents\": 2–5 найсильніших слів або "
                                "коротких фраз (1–2 слова) з цього тексту — емоційних, образних, кульмінаційних, на "
                                "яких тримається сенс (не службових: «і», «я», «так», «що»). Пиши точно як у тексті. "
                                "Програма покаже рядки з ними по одному слову й виділить ці слова."})
        if job.get("sync"):
            ms = job["music_info"]["start"]
            lines = []
            for sid, sy in sorted(job["sync"].items(), key=lambda x: int(x[0])):
                lines.append(f"№{sid}{' (ЛІПСІНК — автор співає в кадр)' if sy.get('lip') else ''}: секунда джерела t "
                             f"звучить як момент пісні t+{sy['offset']:.2f} с; "
                             f"дубль покриває фрагмент від {max(0, sy['from'] - ms):.1f} до {sy['to'] - ms:.1f} с")
            content.append({"type": "text", "text":
                            "ДУБЛІ, СИНХРОНІЗОВАНІ З ПІСНЕЮ (lip-sync). Для цих джерел start можеш ставити будь-який — "
                            "програма сама вирівняє кожен шматок так, щоб спів і рухи збігались із треком. Твоя задача — "
                            "вибрати, ЯКИЙ дубль/ракурс показати на кожному відрізку (секунди — від початку фрагмента):\n"
                            + "\n".join(lines)
                            + ("\n\nЛІПСІНК: автор позначив відео, де він співає під трек. Чергуй ліпсінк з вайбовими "
                               "кадрами з решти матеріалу: ліпсінк — на ключових рядках, приспіві й сильних долях "
                               "(30–60% часу ролика), вайбові шматки — між ними, на паузах і інструменталі. Шматки "
                               "ліпсінку завжди ставлять у синхроні з піснею."
                               if any(sy.get("lip") for sy in job["sync"].values()) else "")})
    if job.get("broll"):
        content.append({"type": "text", "text": "ПЕРЕБИВКИ АВТОРА (файли для поля broll):"})
        for b in job["broll"][:24]:
            content.append({"type": "text", "text": "«%s» — %s" % (
                b["name"], ("відео %.1f с" % b["dur"]) if b["kind"] == "video" else "фото")})
            if b.get("thumb"):
                content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                            "data": b["thumb"]}})
    content.append({"type": "text", "text": "Склади план монтажу у форматі JSON."})
    return content


BROLL_EXT_V = {".mp4", ".mov", ".m4v", ".mkv", ".mxf", ".avi", ".mts"}
BROLL_EXT_I = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".tif", ".tiff", ".bmp"}


def broll_files(folder, check=lambda: None, limit=24):
    """Перебивки з папки: назва, тип, тривалість і маленький кадр для Claude (з середини відео)."""
    import base64
    import io
    from PIL import Image
    out = []
    try:
        files = sorted(p for p in Path(folder).iterdir() if p.is_file() and p.suffix.lower() in BROLL_EXT_V | BROLL_EXT_I)
    except OSError:
        return out
    for p in files[:limit]:
        check()
        kind = "video" if p.suffix.lower() in BROLL_EXT_V else "image"
        dur, img = 0.0, None
        try:
            if kind == "video":
                import av
                c = av.open(str(p))
                try:
                    st = c.streams.video[0]
                    dur = float(c.duration or 0) / 1e6 or float(st.duration * st.time_base if st.duration else 0)
                    c.seek(int(dur * 0.4 * 1e6))
                    for fr in c.decode(st):
                        img = fr.to_image()
                        break
                finally:
                    c.close()
            else:
                img = Image.open(str(p))
            thumb = None
            if img is not None:
                img = img.convert("RGB")
                img.thumbnail((320, 320))
                buf = io.BytesIO()
                img.save(buf, "JPEG", quality=70)
                thumb = base64.b64encode(buf.getvalue()).decode()
            out.append({"name": p.name, "path": str(p), "kind": kind, "dur": round(dur, 2), "thumb": thumb})
        except Exception as e:      # noqa: BLE001
            _log(f"Перебивка «{p.name}»: {e!r}")
    return out


def broll_items(job, v):
    """План Claude → перебивки для DaVinci: перевірені назви, межі ролику, не на першій секунді, не встик."""
    files = {b["name"]: b for b in job.get("broll") or []}
    out, last = [], -99.0
    for x in sorted(v.get("broll") or [], key=lambda x: _f(x.get("at"), 0)):
        if not isinstance(x, dict):
            continue
        b = files.get(str(x.get("file") or ""))
        if not b:
            continue
        at = max(1.5, _f(x.get("at"), 0))
        dur = max(1.0, min(6.0, _f(x.get("dur"), 3)))
        if at >= v["duration"] - 0.5 or at < last + 2.0:
            continue
        dur = min(dur, v["duration"] - at)
        fr = 0.0
        if b["kind"] == "video":
            fr = max(0.0, min(_f(x.get("from"), 0), max(0.0, b["dur"] - dur)))
            if b["dur"] and b["dur"] < dur:
                dur = b["dur"]
        out.append({"path": b["path"], "kind": b["kind"], "at": round(at, 3), "dur": round(dur, 3), "from": round(fr, 3),
                    "name": b["name"]})
        last = at + dur
    return out


# ======================================================================= нарізка

def tighten(seg, words, max_gap=0.45, pad=0.08, lead=0.18):
    s, e = seg["start"], seg["end"]
    allw = [w for w in words if w["start"] >= s - 0.2 and w["start"] < e - 0.05]
    inside = [w for w in allw if not w.get("filler")]
    if not inside:
        return [seg] if not allw else []
    if len(inside) < len(allw):
        # вирізані слова-паразити — примусова склейка: група рветься там, де стояло зайве слово
        cut = [(w["start"], word_end(w)) for w in allw if w.get("filler")]
        res = []
        grp = []
        for w in inside:
            if grp and any(word_end(grp[-1]) <= a + 0.01 and b <= w["start"] + 0.01 for a, b in cut):
                res.append(grp)
                grp = []
            grp.append(w)
        if grp:
            res.append(grp)
        if len(res) > 1:
            out = []
            for g in res:
                a0 = max(s - lead, g[0]["start"] - lead, 0.0)
                f_before = [b for a, b in cut if b <= g[0]["start"] + 0.01]
                if f_before:
                    a0 = max(a0, max(f_before) + 0.02)
                sub = dict(seg, start=a0, end=min(e, word_end(g[-1]) + pad))
                out += tighten(sub, g, max_gap, pad, lead=min(lead, g[0]["start"] - a0))
            return out
    # кінець слова — реальний (не розтягнутий Whisper на кашель/повтор), інакше паузи й «сміття» лишались
    groups, cur = [], [inside[0]["start"], word_end(inside[0])]
    for w in inside[1:]:
        if w["start"] - cur[1] > max_gap:
            groups.append(cur)
            cur = [w["start"], word_end(w)]
        else:
            cur[1] = max(cur[1], word_end(w))
    groups.append(cur)
    out, last_end = [], -1.0
    for a, b in groups:
        # Whisper ставить початок слова трохи пізно — запас перед словом більший, щоб не «з'їдало» «Привіт»
        a, b = max(s - lead, a - lead, 0.0), min(e, b + pad)
        if out and a <= last_end:
            out[-1]["end"] = b
        else:
            out.append(dict(seg, start=a, end=b))
        last_end = b
    return out


def trim_overlap(st, en, used):
    """Обрізає відрізок [st, en] так, щоб він не перекривав уже використані. Повертає (st, en) або None."""
    for a, b in sorted(used):
        if en <= a or st >= b:
            continue
        if st >= a and en <= b:
            return None
        if st < a < en <= b:
            en = a
        elif a <= st < b < en:
            st = b
        else:
            en = a
    return (st, en) if en - st >= 0.3 else None


GAP = 1.5   # мінімальна відстань між моментами одного джерела, с


def _f(x, d=0.0):
    try:
        return float(x)
    except Exception:
        return d


SHOTS = ("wide", "medium", "close", "detail", "crowd", "pov")
SHOT_UA = {"wide": "загальний", "medium": "середній", "close": "крупний", "detail": "деталь",
           "crowd": "публіка", "pov": "з рук"}


def seg_from_list(a, music=False):
    """Компактний шматок [source, start, end|beats, shot, zoom, zoom_end, pan_x, pan_y, fx, tr, tighten] → dict."""
    a = list(a) + [None] * 11
    d = {"source": a[0], "start": a[1], "shot": a[3], "zoom": a[4], "pan_x": a[6] or 0, "pan_y": a[7] or 0,
         "fx": a[8] if isinstance(a[8], list) else ([a[8]] if isinstance(a[8], str) and a[8] else []),
         "tr": a[9] or "", "tighten": bool(a[10])}
    if music:
        d["beats"] = a[2]
    else:
        d["end"] = a[2]
    if a[5] is not None and a[4] is not None and abs(_f(a[5]) - _f(a[4], 1.0)) > 0.004:
        d["zoom_end"] = a[5]
    return d


def plan_beats(v):
    """Скільки ударів музики покривають шматки ролика з плану Claude (до чистки)."""
    n = 0
    for x in v.get("segments") or []:
        d = seg_from_list(x, True) if isinstance(x, (list, tuple)) else (x if isinstance(x, dict) else {})
        n += max(1, int(round(_f(d.get("beats"), 2))))
    return n


def grammar_check(segs, title=""):
    """Журнал: скільки jump cut'ів (той самий план підряд) і яка різноманітність крупності."""
    jumps = sum(1 for a, b in zip(segs, segs[1:])
                if a["source"] == b["source"] and a.get("shot") and a.get("shot") == b.get("shot"))
    kinds = sorted(set(x.get("shot", "?") for x in segs))
    _log(f"Граматика «{title}»: шматків {len(segs)}, крупності {kinds}, jump cut'ів {jumps}")
    return jumps


def _vkey(job, sid):
    """Ключ «схожості»: група схожих джерел або саме джерело."""
    g = (job.get("vgroups") or {}).get(str(sid))
    return ("g", g) if g else ("s", sid)


def attach_cues(raw):
    """Музичні маркери саундтреку {"music": №, "from": с} прив'язуємо до наступного шматка (поле mcue)."""
    out, pend = [], None
    for x in raw:
        if isinstance(x, dict) and "music" in x and "source" not in x:
            try:
                tid = int(round(_f(x.get("music"), 0)))
            except Exception:
                tid = 0
            pend = {"track": str(tid) if tid > 0 else "0", "from": round(max(0.0, _f(x.get("from"), 0.0)), 2)}
            continue
        if pend is not None and isinstance(x, dict):
            x = dict(x, mcue=pend)
            pend = None
        out.append(x)
    return out


def spread_raw(raw, job):
    """Не ставимо підряд шматки з одного джерела чи групи схожих — переставляємо порядок.
    Синхронізовані з піснею (ліпсінк) можуть іти підряд — це безперервний спів."""
    sync = job.get("sync") or {}
    sid_of = lambda sg: int(_f(sg.get("source", 1), 1))
    pool, out = list(raw), []
    moved = 0
    while pool:
        if out:
            pk = _vkey(job, sid_of(out[-1]))
            c = pool[0]
            both_sync = str(sid_of(c)) in sync and str(sid_of(out[-1])) in sync
            if _vkey(job, sid_of(c)) == pk and not both_sync:
                j = next((k for k in range(1, len(pool)) if _vkey(job, sid_of(pool[k])) != pk), None)
                if j is not None:
                    out.append(pool.pop(j))
                    moved += 1
                    continue
        out.append(pool.pop(0))
    if moved:
        _log(f"Різноманіття: переставлено шматків {moved}, щоб схожі кадри не йшли підряд")
    return out


def free_start(spans, dur, want, sdur):
    """Найближчий до want вільний відрізок довжини dur у джерелі (поза вже взятими моментами)."""
    best, pos = None, 0.0
    gaps = []
    for a, b in sorted(spans):
        if a - GAP - pos >= dur:
            gaps.append((pos, a - GAP - dur))
        pos = max(pos, b + GAP)
    if sdur - pos >= dur:
        gaps.append((pos, sdur - dur))
    for lo, hi in gaps:
        st = min(max(want, lo), hi)
        if best is None or abs(st - want) < abs(best - want):
            best = st
    return best


def clean_segments(raw, job, data, used, beat_from=0, beat_to=None):
    """Чистить шматки одного відео: межі, повтори, склейки «план сам із собою», біти музики, тиша.
    used — {джерело: [(start, end)]} уже зайняті моменти (по всьому плану)."""
    durations = {src["id"]: src["duration"] for src in job["sources"]}
    s = job.get("settings", {})
    crop, dyn = s.get("zoom_crop", True), s.get("zoom_dynamic", True)
    mus = job.get("music_info")
    grid = mus["grid"] if mus else None
    if grid is not None and beat_to is None:
        beat_to = len(grid) - 1
    cursor = beat_from
    segs = []
    _auto_zoom = {}
    raw = [seg_from_list(x, grid is not None) if isinstance(x, (list, tuple)) else x for x in raw]
    raw = attach_cues(raw)
    raw = spread_raw([x for x in raw if isinstance(x, dict)], job)
    seen_key = {}            # що вже було в цьому ролику: ключ схожості → кадрування
    reframed = [0]
    story = bool(s.get("story_on"))
    whole = story and s.get("story_whole", True)
    voiced = story or bool(job.get("soundtrack"))     # де говорять — там музика притихає, звук відео лишається

    def reframe(item, reuse=False):
        """Повтор того самого об'єкта — інше кадрування, щоб читалось як новий план."""
        k = _vkey(job, item["source"])
        prev = seen_key.get(k)
        if crop and (prev is not None or reuse):
            pz = prev["zoom"] if prev else item["zoom"]
            if pz < 1.15:
                nz = 1.3
                side = -1 if (prev or {}).get("pan_x", 0) > 0 else 1
                item["zoom"], item["pan_x"], item["pan_y"] = nz, round(0.35 * side, 2), round(-0.15 * side, 2)
            else:
                item["zoom"], item["pan_x"], item["pan_y"] = 1.0, 0.0, 0.0
            if "zoom_end" in item:
                item["zoom_end"] = round(item["zoom"] + (0.06 if item["zoom"] < 1.2 else -0.06), 3)
            reframed[0] += 1
        seen_key[k] = {"zoom": item["zoom"], "pan_x": item.get("pan_x", 0)}
    for sg in raw:
        sid = int(_f(sg.get("source", 1), 1))
        if sid not in durations:
            continue
        sdur = durations[sid]
        st = max(0.0, _f(sg.get("start")))
        z = max(1.0, min(1.6, _f(sg.get("zoom"), 1.0) or 1.0)) if crop else 1.0
        allowed = set(f for f in (s.get("fx_allowed") or []) if f in FX_INFO) if s.get("fx_on") else set()
        fx = [f for f in (sg.get("fx") or []) if isinstance(f, str) and f in allowed][:2]
        item = {"source": sid, "zoom": round(z, 3),
                "pan_x": max(-1.0, min(1.0, _f(sg.get("pan_x")))) if crop else 0.0,
                "pan_y": max(-1.0, min(1.0, _f(sg.get("pan_y")))) if crop else 0.0}
        if fx:
            item["fx"] = fx
        tr_ok = set(f for f in (s.get("tr_allowed") or []) if f in TRANS_INFO) if s.get("tr_on") else set()
        trv = str(sg.get("tr") or "").lower().strip()
        if trv in tr_ok and segs:
            item["tr"] = trv
        shot = str(sg.get("shot") or "").lower().strip()
        if shot in SHOTS:
            item["shot"] = shot
        if dyn and sg.get("zoom_end"):
            ze = max(1.0, min(z + 0.2, _f(sg.get("zoom_end"), z)))
            if abs(ze - z) > 0.005:
                item["zoom_end"] = round(ze, 3)
        if dyn and "zoom_end" not in item:
            # Claude не задав рух — додаємо самі, щоб динамічний зум точно був (наїзд / від'їзд по черзі)
            amp = round(motion_max(s.get("zoom_strength", 35)) * (0.45 if s.get("cinematic") else 0.7), 3)
            _auto_zoom["n"] = _auto_zoom.get("n", 0) + 1
            if _auto_zoom["n"] % 2:
                item["zoom_end"] = round(z + amp, 3)
            else:
                item["zoom"], item["zoom_end"] = round(z + amp, 3), round(z, 3)
        if grid is not None:
            # монтаж під музику: тривалість = ціла кількість ударів
            if cursor >= beat_to:
                break
            nb = max(1, int(round(_f(sg.get("beats"), 2))))
            nxt = min(beat_to, cursor + nb)
            dur = grid[nxt] - grid[cursor]
            spans = speech_spans(data, sid) if story else []
            if whole and spans and not (job.get("sync") or {}).get(str(sid)):
                # фраза ціла: шматок починається з початку фрази і триває стільки ударів, щоб її договорити
                st2, en2 = snap_phrase(st, st + dur, spans, sdur)
                if speech_frac(st2, en2, spans) > 0.3:
                    st = st2
                    need = min(en2 - st, 14.0)
                    while nxt < beat_to and grid[nxt] - grid[cursor] < need - 0.05:
                        nxt += 1
                    dur = grid[nxt] - grid[cursor]
            sy = (job.get("sync") or {}).get(str(sid))
            synced = False
            if sy:
                # дубль синхронізований з піснею: беремо саме той момент, де звучить ця частина треку
                song_t = mus["start"] + grid[cursor]
                cand = song_t - sy["offset"]
                if cand >= 0 and cand + dur <= sdur:
                    st, synced = cand, True
            cursor = nxt
            reuse = False
            if not synced:
                if st + dur > sdur:
                    st = max(0.0, sdur - dur)
                if any(st < b + GAP and st + dur > a - GAP for a, b in used.get(sid, [])):
                    fs = free_start(used.get(sid, []), dur, st, sdur)
                    if fs is not None:
                        st = fs             # той самий момент уже був — беремо вільний відрізок цього джерела
                    else:
                        reuse = True        # вільного місця немає — хоча б інше кадрування
            else:
                item["sync"] = True
            reframe(item, reuse)
            item.update(start=round(st, 3), end=round(st + dur, 3), beat=cursor)
            if story and not synced and speech_frac(st, st + dur, spans) > 0.3:
                item["voice"] = True       # тут говорять — звук цього шматка має бути чутно
            used.setdefault(sid, []).append((st, st + dur))
            segs.append(item)
            continue
        en = min(sdur, _f(sg.get("end"), st))
        if data.get(sid, {}).get("words"):
            st, en = snap_words(st, en, data[sid]["words"], sdur)
        spans = speech_spans(data, sid) if voiced else []
        if whole and spans:
            st, en = snap_phrase(st, en, spans, sdur)
        if en - st < 0.3:
            continue
        # склейка «план сам із собою»: продовження попереднього шматка — зливаємо в один
        if segs and segs[-1]["source"] == sid and abs(segs[-1]["end"] - st) < 0.35:
            prev = segs[-1]
            prev["end"] = round(en, 3)
            if "zoom_end" in item:
                prev["zoom_end"] = item["zoom_end"]
            used[sid][-1] = (used[sid][-1][0], en)
            continue
        # «не бери той самий момент двічі» із запасом GAP — для концертів; у розмові сусідні речення йдуть
        # підряд, і запас з'їдав початок наступного речення («Ну, взагалом» після «…мов.»)
        g_ = 0.0 if s.get("talk_mode") else GAP
        padded = [(a - g_, b + g_) for a, b in used.get(sid, [])]
        cut = trim_overlap(st, en, padded)
        if not cut:
            continue
        st, en = cut
        reframe(item)
        item.update(start=round(st, 3), end=round(en, 3), tighten=bool(sg.get("tighten")))
        if sg.get("mcue"):
            item["mcue"] = sg["mcue"]
        if voiced and speech_frac(st, en, spans) > 0.3:
            item["voice"] = True
        used.setdefault(sid, []).append((st, en))
        segs.append(item)
    if reframed[0]:
        _log(f"Різноманіття: інше кадрування для повторних об'єктів — {reframed[0]} шматків")
    if grid is not None and segs and cursor < beat_to:
        extra = grid[beat_to] - grid[cursor]
        if extra > TAIL_STRETCH:
            # план закінчився раніше за пісню — не розтягуємо один кліп на півхвилини, а добиваємо
            # короткими шматками в темпі решти монтажу (спершу ліпсінк саме на цей момент пісні)
            cursor = autofill_tail(segs, job, used, durations, grid, cursor, beat_to, reframe)
        if cursor < beat_to:
            last = segs[-1]
            extra = grid[beat_to] - grid[cursor]
            last["end"] = round(min(durations[last["source"]], last["end"] + extra), 3)
    out = []
    for it in segs:
        if it.pop("tighten", False) and data[it["source"]]["words"]:
            talk = bool(job.get("settings", {}).get("talk_mode"))
            d_ = data[it["source"]]
            if talk and "quiet" not in d_:
                src_ = next((x for x in job.get("sources", []) if x["id"] == it["source"]), None)
                try:
                    d_["quiet"] = silences(src_["path"], src_) if src_ else {"quiet": [], "islands": [], "steady": []}
                except Exception as e:      # noqa: BLE001
                    d_["quiet"] = {"quiet": [], "islands": [], "steady": []}
                    _log(f"Тиша за звуком: {e!r}")
                vq = d_["quiet"]
                _log("Розмовне відео (джерело %s, детектор %s): пауз ≥0,3 с — %d, мовних островів — %d, протяжних «е-е» — %d"
                     % (it["source"], vq.get("engine", "?"), len(vq["quiet"]), len(vq["islands"]), len(vq["steady"])))
            if talk and d_.get("quiet") is not None and (d_["quiet"]["quiet"] or any(w.get("filler") for w in d_["words"])):
                ss_ = job.get("settings", {})
                pace = float(ss_.get("talk_pace", 30) if ss_.get("talk_pace") is not None else 30)
                raw_p = talk_pieces(it, d_["words"], d_["quiet"], pad=round(0.04 + 0.21 * (pace / 100.0) ** 2, 3),
                                    bleep=bool(ss_.get("talk_bleep")))
            else:
                raw_p = tighten(it, d_["words"], max_gap=0.45)
            pieces = [dict(p, start=round(p["start"], 3), end=round(p["end"], 3)) for p in raw_p
                      if p["end"] - p["start"] >= 0.2]
            if len(pieces) > 1 and it.get("zoom_end") is not None:
                # наїзд іде крізь усі мікросклейки одного шматка, а не починається заново на кожній («смикання»)
                z0, z1 = float(it.get("zoom", 1.0)), float(it["zoom_end"])
                tot = sum(p["end"] - p["start"] for p in pieces) or 1.0
                acc = 0.0
                for p in pieces:
                    d = p["end"] - p["start"]
                    p["zoom"] = round(z0 + (z1 - z0) * acc / tot, 4)
                    acc += d
                    p["zoom_end"] = round(z0 + (z1 - z0) * acc / tot, 4)
            for p in pieces[1:]:
                p.pop("tr", None)
                p.pop("fx", None)
                p.pop("mcue", None)
            out += pieces
        else:
            out.append(it)
    rot = job.get("rotate") or {}
    for it in out:
        if str(it["source"]) in rot:
            it["rot"] = rot[str(it["source"])]
    return out


TAIL_STRETCH = 4.0   # хвіст до стількох секунд просто дотягуємо останнім кліпом


def autofill_tail(segs, job, used, durations, grid, cursor, beat_to, reframe):
    """Заповнює удари від cursor до beat_to короткими шматками. Повертає новий cursor."""
    import statistics
    sync = job.get("sync") or {}
    mus = job.get("music_info") or {}
    beats_used = [x.get("beat", 0) for x in segs]
    steps = [b - a for a, b in zip([0] + beats_used, beats_used) if b - a > 0]
    nb = max(1, min(8, int(round(statistics.median(steps))) if steps else 2))
    tmpl = {k: segs[-1].get(k) for k in ("look",) if k in segs[-1]}
    sources = [sid for sid in durations if durations[sid] >= 1.0]
    if not sources:
        return cursor
    added, k = 0, 0
    prev_sid = segs[-1]["source"]
    while cursor < beat_to:
        nxt = min(beat_to, cursor + nb)
        dur = grid[nxt] - grid[cursor]
        song_t = mus.get("start", 0) + grid[cursor]
        pick = None
        # 1) ліпсінк-дубль, де саме зараз звучить ця частина пісні
        sync_items = list(sync.items())
        for j in range(len(sync_items)):
            sid_s, sy = sync_items[(added + j) % len(sync_items)]
            sid = int(sid_s)
            st = song_t - sy["offset"]
            if sid != prev_sid and sid in durations and st >= 0 and st + dur <= durations[sid]:
                pick, synced = (sid, st), True
                break
        # 2) інакше — по колу різні джерела, вільний момент
        if pick is None:
            synced = False
            for _ in range(len(sources)):
                sid = sources[k % len(sources)]
                k += 1
                if sid == prev_sid or dur > durations[sid]:
                    continue
                want = (durations[sid] - dur) * ((k * 0.37) % 1.0)
                st = free_start(used.get(sid, []), dur, want, durations[sid])
                if st is not None:
                    pick = (sid, st)
                    break
        if pick is None:
            break
        sid, st = pick
        item = {"source": sid, "start": round(st, 3), "end": round(st + dur, 3), "beat": nxt,
                "zoom": 1.0, "pan_x": 0, "pan_y": 0, "fx": [], "tr": "", "auto": True}
        item.update(tmpl)
        if synced:
            item["sync"] = True
        reframe(item)
        used.setdefault(sid, []).append((st, st + dur))
        segs.append(item)
        prev_sid, cursor = sid, nxt
        added += 1
    if added:
        _log(f"Автодобивка кінця: {added} шматків по ~{nb} ударів (план Claude закінчився раніше за пісню)")
    return cursor


def pick_look(want, s, prev=None):
    fixed = s.get("look") or "none"
    if fixed in LOOKS:
        return fixed
    want = str(want or "").lower().strip()
    if want in LOOKS:
        return want
    if want == "none":
        return None
    return prev


def plan_rotation(plan, job):
    """Перевернуті джерела від Claude → {id: кут}; зберігається в job для наступних правок."""
    rot = {k: v for k, v in (job.get("rotate") or {}).items() if v in (90, -90, 180)}
    raw = plan.get("rotate")
    if isinstance(raw, dict):
        ids = {str(x["id"]) for x in job.get("sources", [])}
        for k, v in raw.items():
            try:
                a = int(round(float(v)))
            except Exception:
                continue
            a = {270: -90, -270: 90, -180: 180}.get(a, a)
            if str(k) in ids:
                if a in (90, -90, 180):  # на боці (камеру тримали боком) або догори дриґом
                    rot[str(k)] = a
                elif a == 0:
                    rot.pop(str(k), None)
    if rot != (job.get("rotate") or {}):
        names = {str(x["id"]): x.get("name") for x in job.get("sources", [])}
        _log("Поворот джерел: " + ", ".join(f"«{names.get(k, k)}» {v}°" for k, v in rot.items()))
    job["rotate"] = rot
    return rot


def fit_length(segs, target, job, used, title=""):
    """Довжина ролика = заданій автором (±1 с), коли монтаж не під біт: Claude часто дає на кілька секунд
    менше чи більше. Зайве обрізаємо з кінця; бракує — подовжуємо останній шматок, а далі добиваємо
    короткими шматками з вільних моментів інших джерел."""
    if not segs or not target:
        return segs
    durations = {src["id"]: float(src["duration"]) for src in job["sources"]}
    total = sum(x["end"] - x["start"] for x in segs)
    before = total
    if total > target + 1.0:
        while len(segs) > 1 and total - (segs[-1]["end"] - segs[-1]["start"]) >= target - 0.5:
            total -= segs[-1]["end"] - segs[-1]["start"]
            segs.pop()
        over = total - target
        if over > 0.05:
            segs[-1]["end"] = round(max(segs[-1]["start"] + 0.5, segs[-1]["end"] - over), 3)
    elif total < target - 1.0:
        need = target - total
        last = segs[-1]
        sdur = durations.get(last["source"], last["end"])
        later = [a for a, b in used.get(last["source"], []) if a >= last["end"] - 1e-3]
        room = min(sdur, (min(later) - GAP) if later else sdur) - last["end"]
        add = max(0.0, min(need, room, 3.0))          # одним планом — не довше ніж на 3 с
        if add > 0.05:
            last["end"] = round(last["end"] + add, 3)
            need -= add
        lens = sorted(x["end"] - x["start"] for x in segs)
        chunk = max(1.5, min(4.0, lens[len(lens) // 2])) if lens else 2.5
        order = sorted(durations, key=lambda sid: sum(1 for x in segs if x["source"] == sid))
        k = 0
        while need > 0.3 and k < 60:
            sid = order[k % len(order)]
            k += 1
            if sid == segs[-1]["source"] or durations[sid] < 1.0:
                if len(order) > 1:
                    continue
            dur = min(chunk, need) if need - chunk > 0.8 else need
            st = free_start(used.get(sid, []), dur, durations[sid] * ((k * 0.37) % 1.0), durations[sid])
            if st is None:
                continue
            item = {"source": sid, "start": round(st, 3), "end": round(st + dur, 3), "zoom": 1.0,
                    "pan_x": 0.0, "pan_y": 0.0, "auto": True}
            if "zoom_end" in segs[-1]:
                item["zoom_end"] = 1.06
            used.setdefault(sid, []).append((st, st + dur))
            segs.append(item)
            need -= dur
    total = sum(x["end"] - x["start"] for x in segs)
    if abs(total - before) > 0.05:
        _log(f"Довжина «{title}»: від Claude {before:.1f} с → {total:.1f} с (задано {target:.0f} с)")
    return segs


_CONTENT_IDX = (0, 1, 3, 4, 5, 6, 7)     # що «з кадру» в компактному шматку: джерело, момент, крупність, зум, панорама


def _climax_beat(mus):
    """Удар найвищої енергії фрагмента (згладжено на такт) — там у кожному ролику акцент."""
    en = [float(e or 0) for e in (mus or {}).get("energy") or []]
    if len(en) < 4:
        return None
    sm = [sum(en[max(0, i - 2): i + 2]) for i in range(len(en))]
    return max(range(len(sm)), key=lambda i: sm[i])


def calm_long_cuts(plan, job):
    """Повний кліп на пісню (від хвилини) з темпом тіктоку виходив рваним: 12.12 — 146 склейок на 2:48 (кожні
    1,1 с), автор перемонтовував. Для довгих роликів найкоротші шматки зливаємо з попереднім (той самий план просто
    триває довше — ритм лишається на ударах), поки середній шматок не стане природним для такої довжини."""
    mi = job.get("music_info")
    if not mi:
        return 0
    L = float(mi.get("length") or 0)
    if L < 60:
        return 0
    pace = str(job.get("settings", {}).get("pace") or "normal")
    want = {"fast": 1.9, "normal": 2.6, "slow": 3.4}.get(pace, 2.6)
    beat = 60.0 / float(mi.get("bpm") or 120)
    merged = 0
    for v in plan.get("videos", []):
        segs = v.get("segments")
        if not isinstance(segs, list) or len(segs) < 4 or not all(isinstance(x, (list, tuple)) for x in segs):
            continue
        segs[:] = [list(x) for x in segs]
        total = sum(max(1, int(_f(x[2], 1))) for x in segs) * beat
        while len(segs) > 3 and total / len(segs) < want:
            k = min(range(1, len(segs)), key=lambda i: (int(_f(segs[i][2], 1)), -i))
            segs[k - 1][2] = int(_f(segs[k - 1][2], 1)) + int(_f(segs[k][2], 1))
            del segs[k]
            merged += 1
    if merged:
        _log("Темп для довгого кліпу (%.0f с): злив %d найкоротших шматків — у середньому ≥ %.1f с на план" % (L, merged, want))
    return merged


def enforce_hooks(plan, job):
    """Перший шматок ролика — найсильніший для першої секунди. Якщо Claude все ж поставив на старт слабкий кадр
    (пейзаж, маленька фігура), міняємо його: (1) на ліпсінк-дубль, де саме на початку шматка пісні герой великим
    планом; (2) або на сильніший шматок цього ж ролика (під музику міняється лише вміст, ритм лишається).
    У різних роликах стараємось не повторювати ту саму зачіпку."""
    hooks = job.get("hooks") or {}
    if not hooks:
        return 0
    import hook as _hk
    mus = job.get("music_info")
    music = mus is not None
    sync = job.get("sync") or {}
    durs = {str(x.get("id")): _f(x.get("duration"), 0) for x in job.get("sources", [])}
    song0 = _f((mus or {}).get("start"), 0)
    n_sw, report, used = 0, [], {}

    def as_d(x):
        return seg_from_list(x, music) if isinstance(x, (list, tuple)) else x

    def sync_start(sid):
        o = sync.get(sid) or {}
        return song0 - _f(o.get("offset"), 0) if "offset" in o else None

    for v in plan.get("videos", []):
        segs = v.get("segments")
        if not isinstance(segs, list):
            continue
        idx = [k for k, x in enumerate(segs) if isinstance(x, (list, tuple)) or (isinstance(x, dict) and "source" in x)]
        if not idx:
            continue

        def sc(k):
            d = as_d(segs[k])
            sid = str(int(_f(d.get("source"), 1)))
            t0 = _f(d.get("start"), 0)
            if k == idx[0] and music and sid in sync and sync_start(sid) is not None:
                t0 = sync_start(sid)             # ліпсінк: на старті ролика джерело стоїть там, де початок пісні
            t1 = t0 + (1.5 if music else max(0.5, min(2.0, _f(d.get("end"), t0 + 1.5) - t0)))
            h = _hk.at(hooks.get(sid) or [], t0, t1, far=8.0 if (music and sid in sync) else 3.0)
            return (h[1], h[2], sid) if h else (None, "", sid)

        first = idx[0]
        s0, k0, sid0 = sc(first)
        if s0 is None:
            continue
        line = "«%s»: %d (%s)" % (str(v.get("title", ""))[:30], s0, k0)
        need = s0 < 45 or (used.get(sid0, 0) and s0 < 70)
        if need:
            nxt_sid = str(int(_f(as_d(segs[idx[1]]).get("source"), 0))) if len(idx) > 1 else ""
            cands = []
            if music:
                for sid in sync:                 # (1) ліпсінк-дубль на початок пісні
                    st = sync_start(sid)
                    if st is None or st < 0 or st + 2.0 > durs.get(sid, 0) or sid == nxt_sid:
                        continue
                    h = _hk.at(hooks.get(sid) or [], st, st + 1.5, far=8.0)
                    if h:
                        cands.append((h[1] - 15 * used.get(sid, 0), "sync", sid, st, h))
            for k in idx[1:min(len(idx), 10)]:   # (2) сильніший шматок цього ж ролика (не ліпсінк — той прив'язаний до пісні)
                d = as_d(segs[k])
                sid = str(int(_f(d.get("source"), 1)))
                if music and (sid in sync or d.get("sync")):
                    continue
                sk = sc(k)
                if sk[0] is not None:
                    cands.append((sk[0] - 15 * used.get(sid, 0), "swap", sid, k, sk))
            cands = [c for c in cands if c[0] >= max(45, s0 + 15)]
            if cands:
                best = max(cands, key=lambda c: c[0])
                a = segs[first]
                if best[1] == "sync":
                    sid, st = best[2], best[3]
                    if isinstance(a, (list, tuple)):
                        a = list(a)
                        a[0], a[1] = int(sid), round(st, 3)
                        if len(a) > 3 and a[3] in ("wide", "detail"):
                            a[3] = "close"
                        segs[first] = a
                    else:
                        a["source"], a["start"] = int(sid), round(st, 3)
                        if not music and "end" in a:
                            a["end"] = round(st + 1.5, 3)
                    line += " → на старт ліпсінк-дубль %s з оцінкою %d (%s)" % (sid, best[4][1], best[4][2])
                    sid0 = sid
                else:
                    j = best[3]
                    b = segs[j]
                    if music and isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
                        a, b = list(a) + [None] * (11 - len(a)), list(b) + [None] * (11 - len(b))
                        for f in _CONTENT_IDX:
                            a[f], b[f] = b[f], a[f]
                        segs[first], segs[j] = a, b
                    elif music and isinstance(a, dict) and isinstance(b, dict):
                        for f in ("source", "start", "shot", "zoom", "zoom_end", "pan_x", "pan_y"):
                            a[f], b[f] = b.get(f), a.get(f)
                    else:
                        segs[first], segs[j] = b, a
                    line += " → на старт шматок %d з оцінкою %d (%s)" % (j + 1, best[4][0], best[4][1])
                    sid0 = best[2]
                n_sw += 1
            else:
                line += " — сильнішого кадру на цей момент пісні немає"
        used[sid0] = used.get(sid0, 0) + 1
        report.append(line)
    if report:
        _log("Зачіпка (перший кадр, 0–99): " + "; ".join(report))
    return n_sw


def diversify_videos(plan, job):
    """Кілька відео — різні версії: у кожного своя зачіпка (перший кадр) і своя кульмінація.
    Якщо Claude поставив той самий об'єкт (джерело чи групу схожих) на ці місця в кількох відео, міняємо
    його місцями з іншим кадром того ж ролика. Під музику міняємо лише вміст (джерело, момент, кадрування),
    а ритм — скільки ударів і де склейки — лишається як у Claude."""
    vids = [v for v in plan.get("videos", []) if isinstance(v.get("segments"), list)]
    if len(vids) < 2:
        return 0
    mus = job.get("music_info")
    music = mus is not None
    sync = job.get("sync") or {}
    climax = _climax_beat(mus) if music else None
    used_keys, n_swaps = set(), 0
    for v in vids:
        segs = v["segments"]
        idx = [k for k, x in enumerate(segs) if isinstance(x, (list, tuple)) or (isinstance(x, dict) and "source" in x)]
        if len(idx) < 3:
            continue

        def as_d(x):
            return seg_from_list(x, music) if isinstance(x, (list, tuple)) else x

        def key(k):
            return _vkey(job, int(_f(as_d(segs[k]).get("source"), 1)))

        def synced(k):
            return str(int(_f(as_d(segs[k]).get("source"), 1))) in sync
        keys_pos = [idx[0]]
        if climax is not None:
            pos = 0
            for k in idx:
                nb = max(1, int(round(_f(as_d(segs[k]).get("beats"), 2))))
                if pos <= climax < pos + nb:
                    if k not in keys_pos:
                        keys_pos.append(k)
                    break
                pos += nb
        mine = []
        for kp in keys_pos:
            if synced(kp) or key(kp) not in used_keys:
                mine.append(key(kp))
                continue
            nb = lambda k: {key(m) for m in (idx[idx.index(k) - 1] if idx.index(k) > 0 else None,
                                              idx[idx.index(k) + 1] if idx.index(k) + 1 < len(idx) else None)
                            if m is not None and m != kp}
            cands = [k for k in idx if k not in keys_pos and not synced(k) and key(k) not in used_keys
                     and key(k) not in nb(kp) and key(kp) not in nb(k)]
            if not cands:
                mine.append(key(kp))
                continue
            j = min(cands, key=lambda k: abs(k - kp))
            a, b = segs[kp], segs[j]
            if music and isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
                a, b = list(a) + [None] * (11 - len(a)), list(b) + [None] * (11 - len(b))
                for f in _CONTENT_IDX:
                    a[f], b[f] = b[f], a[f]
                segs[kp], segs[j] = a, b
            elif music and isinstance(a, dict) and isinstance(b, dict):
                for f in ("source", "start", "shot", "zoom", "zoom_end", "pan_x", "pan_y"):
                    a[f], b[f] = b.get(f), a.get(f)
            else:
                segs[kp], segs[j] = b, a
            n_swaps += 1
            mine.append(key(kp))
        used_keys.update(mine)
    if n_swaps:
        _log(f"Різні ролики: {n_swaps} разів той самий кадр стояв на зачіпці чи кульмінації в кількох відео — "
             f"переставив на інші кадри")
    return n_swaps


def talk_order(raw, s):
    """Розмовне відео: думка йде по порядку (як сказав автор), лише перший шматок може бути «зачіпкою» з будь-
    якого місця. Переходів немає; паузи й «ееее» всередині шматків вирізаються (tighten)."""
    segs = [seg_from_list(x, False) if isinstance(x, (list, tuple)) else dict(x) for x in raw if x]
    for x in segs:
        x["tr"] = ""
        x["fx"] = []
        if s.get("talk_tight", True):
            x["tighten"] = True
    if len(segs) < 2:
        return segs
    key = lambda x: (int(_f(x.get("source"), 1)), _f(x.get("start")))
    head = [segs[0]] if s.get("talk_hook", True) else []
    rest = sorted(segs[len(head):], key=key)
    if head and rest and key(head[0]) < key(rest[0]):     # зачіпка й так перша за часом — просто порядок
        rest = sorted(segs, key=key)
        head = []
    order = head + rest
    if [key(x) for x in order] != [key(x) for x in segs]:
        _log("Розмовне відео: шматки поставлено в порядку думки%s" % (" (перший — зачіпка)" if head else ""))
    return order


def write_bleep(path, sec=3.0, rate=48000, hz=1000.0):
    """Класичний «пі-ік» 1 кГц, −14 dBFS, з м'якими краями 5 мс (без клацань)."""
    import math
    import struct
    import wave
    n = int(sec * rate)
    amp = 32767 * 10 ** (-14 / 20.0)
    fade = int(0.005 * rate)
    fr = bytearray()
    for i in range(n):
        k = min(1.0, i / fade, (n - 1 - i) / fade)
        v = int(amp * k * math.sin(2 * math.pi * hz * i / rate))
        fr += struct.pack("<hh", v, v)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(fr))
    return path


def motion_text(frames, min_still=4.0):
    """Рух між сусідніми кадрами 0–9 (як «енергія звуку») + довгі нерухомі шматки — як --edit motion в auto-editor."""
    from PIL import Image, ImageChops, ImageStat
    if len(frames) < 3:
        return ""
    prev, lv = None, []
    for t, j in frames:
        try:
            im = Image.open(io.BytesIO(j)).convert("L").resize((48, 48))
        except Exception:
            continue
        if prev is not None:
            d = ImageStat.Stat(ImageChops.difference(im, prev[1])).mean[0]
            lv.append((prev[0], t, min(9, int(d / 4.0))))
        prev = (t, im)
    if not lv:
        return ""
    still, a = [], None
    for t0, t1, l in lv + [(lv[-1][1], lv[-1][1], 9)]:
        if l == 0 and a is None:
            a = t0
        elif l > 0 and a is not None:
            if t0 - a >= min_still:
                still.append("%.0f–%.0f с" % (a, t0))
            a = None
    out = "Рух у кадрі між сусідніми кадрами (0 — нерухомо, 9 — різкий рух/тряска): " + "".join(str(l) for _, _, l in lv)
    if still:
        out += ("\nНерухомо (камера стоїть, нічого не відбувається): " + ", ".join(still[:20]) +
                " — якщо там ще й тихо, не бери.")
    return out


def voice_pieces(job, videos, out, xfade=0.04, sr=48000):
    """Розмовне відео: звук ролика збирається одним суцільним треком з м'якими переходами (40 мс, рівна гучність:
    кінець одного шматка плавно перетікає в наступний, без «провалу» і без клацання), а потім ріжеться рівно по
    кадрах на шматки під кожну картинку — синхрон не з'їжджає. Запікане слово — «пі-ік» у цьому ж треку."""
    import wave
    import numpy as np
    import music as _m
    srcs = {x["id"]: x for x in job["sources"]}
    cache, n = {}, 0
    d = Path(out) / "voice"
    d.mkdir(parents=True, exist_ok=True)
    h = int(xfade * sr / 2)
    th = np.linspace(0, np.pi / 2, 2 * h).astype(np.float32)
    fin, fout = np.sin(th)[:, None], np.cos(th)[:, None]          # рівна потужність: sin² + cos² = 1
    for vi, v in enumerate(videos, 1):
        parts = []
        for sg in v["segments"]:
            src = srcs.get(sg["source"])
            if not src:
                parts.append(None)
                continue
            if src["path"] not in cache:
                try:
                    import mic as _mic
                    cache[src["path"]] = (_mic.audio(src["path"], sr, stereo=True) if _mic.entry(src["path"])
                                          else _m.decode_stereo(src["path"], 0, 1e9, sr))
                except Exception as e:      # noqa: BLE001
                    _log(f"М'які склейки звуку: {e!r}")
                    cache[src["path"]] = None
            fps = float(src.get("fps") or 25) or 25.0
            off = float(src.get("offset") or 0)
            sf = int(round((sg["start"] + off) * fps))
            ef = max(sf + 1, int(round((sg["end"] + off) * fps)))
            parts.append((src["path"], int(sf / fps * sr), int(ef / fps * sr), sg))
        if any(p is None or cache.get(p[0]) is None for p in parts):
            continue
        total = sum(b - a for _, a, b, _ in parts)
        track = np.zeros((total + 2 * h, 2), np.float32)
        t = h
        for k, (path, a, b, sg) in enumerate(parts):
            full = cache[path]
            lo, hi = a - h, b + h                       # трохи звуку за межами шматка — на перехід
            y = np.zeros((hi - lo, 2), np.float32)
            s0, s1 = max(0, lo), min(len(full), hi)
            if s1 > s0:
                y[s0 - lo:s1 - lo] = full[s0:s1]
            if sg.get("mute"):
                tt = np.arange(len(y)) / sr
                y = np.repeat((0.2 * np.sin(2 * np.pi * 1000 * tt)).astype(np.float32)[:, None], 2, axis=1)
            if len(y) > 4 * h:
                y[:2 * h] *= fin
                y[-2 * h:] *= fout
            track[t - h:t - h + len(y)] += y
            t += b - a
        track = track[h:h + total]
        t = 0
        for k, (path, a, b, sg) in enumerate(parts):
            L = b - a
            p = d / ("svit_voice_%s_%s.wav" % (_letters_id(vi), _letters_id(k + 1)))
            with wave.open(str(p), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(sr)
                w.writeframes((np.clip(track[t:t + L], -1, 1) * 32767).astype("<i2").tobytes())
            sg["voice_wav"] = str(p)
            t += L
            n += 1
    if n:
        _log("М'які склейки звуку: %d шматків, переходи %d мс" % (n, int(xfade * 1000)))
    return n


def _letters_id(i):
    """1 → «aa», без цифр: DaVinci не склеїть файли в «послідовність»."""
    s = ""
    i = int(i)
    for _ in range(3):
        s = chr(97 + i % 26) + s
        i //= 26
    return s


def annotate_cuts(segs, data):
    """Позначки для таймлайну: що вирізано між сусідніми шматками (фраза, дубль, перестановка)."""
    for a, b in zip(segs, segs[1:]):
        if b.get("cut") or b.get("mute"):
            continue
        if a["source"] != b["source"]:
            continue
        ws = (data.get(a["source"]) or {}).get("words") or []
        if b["start"] > a["end"] + 0.3:
            gone = [w for w in ws if a["end"] - 0.05 <= w["start"] < b["start"] - 0.05]
            txt = " ".join(str(w["word"]).strip() for w in gone)
            if not gone:
                continue
            fill = all(w.get("filler") for w in gone)
            b["cut"] = {"kind": "filler" if fill else "phrase",
                        "name": ("✂ «%s»" % txt[:40]) if fill or len(gone) <= 3 else "✂ вирізано %d слів (%.1f с)" % (
                            len(gone), b["start"] - a["end"]),
                        "note": "Вирізано: «%s» (%.1f–%.1f с джерела). Щоб повернути — потягни край кліпу." % (
                            txt[:400], a["end"], b["start"])}
        elif b["start"] < a["start"]:
            b["cut"] = {"kind": "move", "name": "↺ зачіпка / перестановка",
                        "note": "Цей шматок узято з іншого місця запису (%.1f с джерела)." % b["start"]}


def talk_punch(segs):
    """Склейка «план сам із собою» (jump cut) у розмовному відео ховається зміною крупності: 1.0 ↔ ~1.25.
    Лише між різними думками (стрибок у джерелі > 1.5 с); мікросклейки, де вирізано паузу, — без зміни крупності."""
    for a, b in zip(segs, segs[1:]):
        if a["source"] != b["source"] or float(b["start"]) - float(a["end"]) < 1.5:
            continue
        za, zb = float(a.get("zoom", 1.0)), float(b.get("zoom", 1.0))
        if abs(za - zb) < 0.12:
            nz = round(min(1.6, za + 0.25) if za < 1.3 else max(1.0, za - 0.25), 3)
            d = nz - zb
            b["zoom"] = nz
            if b.get("zoom_end"):
                b["zoom_end"] = round(max(1.0, min(1.6, float(b["zoom_end"]) + d)), 3)


def clean_plan(plan, job, data, prev_videos=None):
    videos, used = [], {}
    if isinstance(plan.get("talk_accents"), list):
        acc, emo = [], {}
        for x in plan["talk_accents"][:10]:
            if isinstance(x, (list, tuple)) and x:
                w = str(x[0]).strip()
                if len(x) > 1 and str(x[1]).strip():
                    emo[_wkey(w)] = str(x[1]).strip()[:8]
            else:
                w = str(x).strip()
            if w:
                acc.append(w)
        job["talk_accents"], job["talk_emoji"] = acc, emo
        _log("Акценти в розмові від Claude: " + ", ".join(acc) + (" · емодзі " + " ".join(emo.values()) if emo else ""))
    if isinstance(plan.get("lyric_accents"), list):
        job["lyric_accents"] = [str(x).strip() for x in plan["lyric_accents"] if str(x).strip()][:6]
        _log("Сильні слова від Claude: " + ", ".join(job["lyric_accents"]))
    s = job.get("settings", {})
    if isinstance(plan.get("seen"), dict):
        for k, v in list(plan["seen"].items())[:40]:
            _log("Claude бачить у джерелі %s: %s" % (k, str(v)[:300]))
    rot = plan_rotation(plan, job)
    try:
        diversify_videos(plan, job)
    except Exception as e:      # noqa: BLE001
        _log(f"Різні ролики: {e!r}")
    try:
        calm_long_cuts(plan, job)
    except Exception as e:      # noqa: BLE001
        _log(f"Темп: {e!r}")
    try:
        enforce_hooks(plan, job)
    except Exception as e:      # noqa: BLE001
        _log(f"Зачіпка: {e!r}")
    talk = bool(s.get("talk_mode")) and not job.get("music_info")
    if talk and s.get("talk_tight", True):
        for sid, d in (data or {}).items():
            if d.get("words") and not d.get("_fill"):
                d["_fill"] = True
                got = mark_fillers(d["words"])
                if got:
                    _log("Розмовне відео: слова-паразити до вирізання (джерело %s): %s" % (sid, ", ".join(got)[:400]))
                rs = mark_restarts(d["words"])
                if rs:
                    _log("Розмовне відео: фальстарти / самовиправлення до вирізання (джерело %s): %s"
                         % (sid, " | ".join(rs)[:600]))
    for n, v in enumerate(plan.get("videos", [])):
        if talk:
            v["segments"] = talk_order(v.get("segments", []), s)
            try:
                byw = {}
                for x in v["segments"]:
                    byw.setdefault(int(_f(x.get("source"), 1)), []).append(x)
                fixed = []
                for x in v["segments"]:          # порядок лишаємо; розширюємо кожен у межах свого джерела
                    sid = int(_f(x.get("source"), 1))
                    fixed += talk_sentences([dict(x, source=sid, start=_f(x.get("start")), end=_f(x.get("end")))],
                                            (data.get(sid) or {}).get("words"))
                merged = []
                for x in fixed:                  # сусідні шматки з одного джерела, що тепер стикуються, — один шматок
                    if merged and merged[-1]["source"] == x["source"] and x["start"] < merged[-1]["end"] + 0.05 \
                            and x["end"] > merged[-1]["start"]:
                        merged[-1]["end"] = max(merged[-1]["end"], x["end"])
                        continue
                    merged.append(x)
                v["segments"] = merged
            except Exception as e:      # noqa: BLE001
                _log(f"Розмовне відео: межі речень — {e!r}")
        segs = clean_segments(v.get("segments", []), job, data, used)
        if talk and segs and s.get("talk_punch", True):
            talk_punch(segs)
        if not job.get("music_info") and s.get("target_sec"):
            segs = fit_length(segs, float(s["target_sec"]), job, used, v.get("title", ""))
        for x in segs:
            if str(x["source"]) in rot:
                x["rot"] = rot[str(x["source"])]
        if segs:
            prev = (prev_videos[n].get("look") if prev_videos and n < len(prev_videos) else None)
            title = v.get("title", f"Відео {len(videos) + 1}")
            grammar_check(segs, title)
            videos.append({"title": title,
                           "caption": v.get("caption", ""), "hashtags": v.get("hashtags", []),
                           "why": v.get("why", ""), "segments": segs, "look": pick_look(v.get("look"), s, prev),
                           "hook_text": str(v.get("hook_text") or "").strip()[:90], "music_drop": v.get("music_drop"),
                           "broll": v.get("broll") or [],  # перетворюється нижче, коли відома довжина
                           "duration": round(sum(x["end"] - x["start"] for x in segs), 2)})
            if videos[-1]["broll"]:
                videos[-1]["broll"] = broll_items(job, videos[-1])
            try:
                sc = int(round(float(v.get("score"))))
                videos[-1]["score"] = max(0, min(99, sc))
                videos[-1]["score_why"] = str(v.get("score_why", ""))[:300]
            except (TypeError, ValueError):
                pass
            if s.get("talk_mode"):
                annotate_cuts(segs, data)
    if len(videos) > 1 and all("score" in v for v in videos):
        videos.sort(key=lambda v: -v["score"])      # найсильніший ролик — першим (як в OpusClip)
        _log("Оцінки роликів: " + ", ".join("%d «%s»" % (v["score"], v["title"][:30]) for v in videos))
    raw_n = len(plan.get("videos", []))
    _log(f"План: Claude дав відео {raw_n}, після чистки {len(videos)}; "
         f"шматків {[len(v['segments']) for v in videos]}; переходів "
         f"{sum(1 for v in videos for x in v['segments'] if x.get('tr'))}; ефектів "
         f"{sum(1 for v in videos for x in v['segments'] if x.get('fx'))}")
    if job.get("music_info"):
        for v in videos:
            v["music"] = {k: job["music_info"][k] for k in ("path", "start", "end")}
    return videos


def s_smooth(job):
    return bool(job.get("settings", {}).get("zoom_dynamic", True))


# ======================================================================= слова пісні → субтитри

def _norm_word(w):
    import re
    w = w.lower().replace("’", "'").replace("ʼ", "'").replace("`", "'")
    return re.sub(r"[^\w]+", "", w)


def lyric_lines(text):
    """Рядки тексту пісні: порожні рядки й позначки на кшталт [Приспів] пропускаємо, довгі рядки ділимо."""
    import re
    out = []
    tag = re.compile(r"^(приспів|куплет|бридж|програш|вступ|кода|аутро|інтро|chorus|verse|bridge|intro|outro|"
                     r"pre-?chorus|hook|приспев|куплет)\s*\d*\s*[:.\-]?\s*(\(?x?\d\)?)?$", re.I)
    for ln in (text or "").splitlines():
        ln = ln.strip()
        # службові позначки: «|» праворуч, «(2)», «x2», «×2»
        ln = re.sub(r"\s*\|+\s*", " ", ln)
        ln = re.sub(r"\s*(\(\s*[x×]?\s*\d+\s*\)|\b[x×]\s*\d+)\s*$", "", ln, flags=re.I).strip()
        if not ln or re.fullmatch(r"[\[(].*[\])]", ln) or tag.match(ln):
            continue
        words = ln.split()
        while len(" ".join(words)) > 42 and len(words) > 3:
            cut = len(words) // 2
            commas = [k + 1 for k, w in enumerate(words[:-1]) if w.endswith((",", ";", "—", "-", ":"))]
            if commas:
                cut = min(commas, key=lambda k: abs(k - len(words) / 2.0))
            out.append(" ".join(words[:cut]))
            words = words[cut:]
        out.append(" ".join(words))
    return out


def _wsim(x, y, cache={}):
    """Схожість двох слів 0…1 (Whisper часто чує слово трохи інакше)."""
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    k = (x, y)
    v = cache.get(k)
    if v is None:
        import difflib
        v = difflib.SequenceMatcher(None, x, y).ratio()
        if len(cache) < 200000:
            cache[k] = v
    return v


def _place_line(ws, b, j, tm=None):
    """Найкраще прикладання рядка (слова ws) до почутих слів, починаючи з b[j].
    Повертає (бал, кількість збігів, перший і останній індекс почутого слова, пари (k, t)) або None."""
    n = len(ws)
    win = b[j: j + n + 4]
    m = len(win)
    if not n or not m:
        return None
    NEG = -1e9
    GAP_L, GAP_H = -0.35, -0.45
    # D[k][t]: рядок до k-го слова, почуте до t-го; почуте слово j — обов'язково перше збіжне
    D = [[NEG] * (m + 1) for _ in range(n + 1)]
    P = [[None] * (m + 1) for _ in range(n + 1)]
    D[0][0] = 0.0
    for k in range(1, n + 1):                # пропущені слова на початку рядка (Whisper їх не почув)
        D[k][0] = D[k - 1][0] + GAP_L
        P[k][0] = "L"
    for k in range(n + 1):
        for t in range(1, m + 1):
            best, how = NEG, None
            if k and D[k - 1][t - 1] > NEG:
                sm = _wsim(ws[k - 1], win[t - 1])
                if sm >= 0.6 and D[k - 1][t - 1] + sm > best:
                    best, how = D[k - 1][t - 1] + sm, "M"
            if k and D[k - 1][t] > NEG and D[k - 1][t] + GAP_L > best:
                best, how = D[k - 1][t] + GAP_L, "L"
            if t > 1 and D[k][t - 1] > NEG and D[k][t - 1] + GAP_H > best:   # зайве почуте слово всередині
                best, how = D[k][t - 1] + GAP_H, "H"
            D[k][t], P[k][t] = best, how
    tb = max(range(1, m + 1), key=lambda t: D[n][t])
    if D[n][tb] <= 0:
        return None
    pairs, k, t = [], n, tb
    while k > 0 or t > 0:
        how = P[k][t]
        if how == "M":
            pairs.append((k - 1, j + t - 1))
            k, t = k - 1, t - 1
        elif how == "L":
            k -= 1
        elif how == "H":
            t -= 1
        else:
            break
    pairs.reverse()
    if not pairs or pairs[0][1] != j:
        return None
    if tm is not None:
        # рядок співається суцільно: пауза між сусідніми впізнаними словами > 2 с — це вже наступний рядок
        # (часто той самий рядок у повторі приспіву), тож далі не тягнемо
        for q in range(1, len(pairs)):
            if tm[pairs[q][1]][0] - tm[pairs[q - 1][1]][1] > 2.0:
                pairs = pairs[:q]
                break
        cap = 1.2 + 0.75 * len(ws)
        while len(pairs) > 1 and tm[pairs[-1][1]][1] - tm[pairs[0][1]][0] > cap:
            pairs = pairs[:-1]
    good = sum(1 for kk, tt in pairs if _wsim(ws[kk], b[tt]) >= 0.8)
    score = sum(_wsim(ws[kk], b[tt]) for kk, tt in pairs) - 0.35 * (n - len(pairs))
    need = 1 if n <= 2 else max(2, int(n * 0.4 + 0.5))
    if len(pairs) < need or (n <= 2 and not good):
        return None
    if score <= 0:
        return None
    return score, len(pairs), pairs[0][1], pairs[-1][1], pairs


def _cadence_repeat(lines, run, times, span_start, span_end, bar_len):
    """Повтор, з якого Whisper не почув жодного слова: ставимо його одразу після першого разу, у тому ж темпі
    рядків (і з початку такту, якщо відомі такти). Лише для повтору ПІСЛЯ знайденого блоку."""
    norm = lambda t: t.strip().lower()
    for d in [x for x in range(-len(lines) + 1, len(lines)) if x]:
        if not all(0 <= k - d < len(lines) and (k - d) in times and norm(lines[k - d]) == norm(lines[k]) for k in run):
            continue
        src = [k - d for k in run]
        starts = [times[k][0] for k in src]
        # частину повтору вже почуто (напр. перший рядок приспіву вдруге) — решту ставимо з тим самим зсувом,
        # що й у почутого сусіда, а не «після всього знайденого»
        nb = [k for k in (run[0] - 1, run[-1] + 1) if k in times and (k - d) in times and k - d != k
              and 0 <= k - d < len(lines) and norm(lines[k - d]) == norm(lines[k])]
        if nb:
            k = nb[0]
            o = times[k][0] - times[k - d][0]
            tw = times[k - d][1] - times[k - d][0]
            if times[k][1] - times[k][0] > tw:            # почуте розтягнулось — у повторі той самий темп
                times[k][1] = times[k][0] + tw
            new = {kk: [times[kk - d][0] + o, times[kk - d][1] + o] for kk in run}
            inside = {kk: v for kk, v in new.items() if v[0] < span_end - 0.8 and v[1] > span_start + 0.8}
            clash = any(not (ne[1] <= t[0] + 0.05 or ne[0] >= t[1] - 0.05) for ne in inside.values() for t in times.values())
            if inside and not clash and abs(o) > 0.5:
                _log(f"Слова пісні: повтор не почуто — ставлю {len(inside)} рядків із тим самим зсувом, що й почутий "
                     f"сусідній рядок повтору (+{o:.1f} с)")
                return (0, inside, o)
        if len(starts) >= 2:
            sp = sorted(b2 - a2 for a2, b2 in zip(starts, starts[1:]) if b2 > a2)
            step = sp[len(sp) // 2] if sp else 3.0
        else:
            step = max(1.5, times[src[0]][1] - times[src[0]][0] + 0.4)
        # повний блок, якому належить повтор (усі рядки-двійники першого разу), — від його першого рядка
        blk = [k for k in times if any(norm(lines[k]) == norm(lines[r]) for r in run)]
        first = min(times[k][0] for k in blk)
        last_end = max(times[k][1] for k in times)
        lo = starts[-1] - first + 0.8 * step              # раніше повтор почати не може
        raw = max(starts[-1] - first + step, last_end - first)
        period = max(raw, lo)
        if bar_len and bar_len > 0.3:
            # пісні складаються з фраз по 4 / 8 тактів: повтор приспіву починається через ціле число фраз,
            # а остання нота першого разу часто тягнеться до самого повтору (Whisper ставить її кінець пізно)
            nb = raw / bar_len
            k4 = max(4, int(round(nb / 4.0)) * 4)
            k = k4 if abs(k4 - nb) <= 1.5 else max(2, int(round(nb / 2.0)) * 2)
            while k * bar_len < lo:
                k += 2
            period = k * bar_len
        o = period
        new = {k: [times[k - d][0] + o, times[k - d][1] + o] for k in run}
        inside = {k: v for k, v in new.items() if v[0] < span_end - 0.8 and v[1] > span_start + 0.8}
        if not inside:
            continue
        ns = min(v[0] for v in inside.values())
        trim = {t: ns for t, v in times.items() if v[0] + 0.6 < ns < v[1]}   # тягнуту ноту обрізаємо на повторі
        tt = {t: [v[0], trim.get(t, v[1])] for t, v in times.items()}
        clash = any(not (ne[1] <= t[0] + 0.05 or ne[0] >= t[1] - 0.05) for ne in inside.values() for t in tt.values())
        if not clash:
            for t, e in trim.items():
                times[t][1] = e
            inside = {k: [times[k - d][0] + o, times[k - d][1] + o] for k in inside}    # той самий темп, що й після обрізки
            _log(f"Слова пісні: повтор не почуто — ставлю {len(inside)} рядків через {period:.2f} с після початку першого разу"
                 + (f" ({int(round(period / bar_len))} тактів по {bar_len:.3f} с)" if bar_len and bar_len > 0.3 else ""))
            return (0, inside, o)
    return None


def _project_repeats(lines, L, heard, b, used, times, span_start, span_end, bar_len=None):
    N = len(lines)
    placed = set(times)
    i = 0
    while i < N:
        if i in placed:
            i += 1
            continue
        j = i
        while j < N and j not in placed:
            j += 1
        run = list(range(i, j))                       # рядки, яких немає на екрані
        i = j
        best = None
        for d in range(-N + 1, N):                    # двійник рядка k — рядок k-d з тим самим текстом
            if d == 0:
                continue
            if not all(0 <= k - d < N and (k - d) in placed and lines[k - d].strip().lower() == lines[k].strip().lower()
                       for k in run):
                continue
            src = [k - d for k in run]
            p0, p1 = times[src[0]][0], times[src[-1]][1]
            pdur = max(1.0, p1 - p0)
            offs = []
            for jj, h in enumerate(heard):
                if jj in used or h["start"] < span_start - 1 or h["start"] > span_end + 1:
                    continue
                for k in run:
                    ws = L[k]
                    for q, w in enumerate(ws):
                        if len(w) >= 3 and _wsim(w, b[jj]) >= 0.75:
                            a, e = times[k - d]
                            offs.append(h["start"] - (a + (e - a) * q / max(1, len(ws))))
            offs = [o for o in offs if abs(o) >= 0.8 * pdur]
            if not offs:
                continue
            o = max(offs, key=lambda x: sum(1 for y in offs if abs(y - x) <= 0.8))
            sup = [y for y in offs if abs(y - o) <= 0.8]
            o = sum(sup) / len(sup)
            new = {k: [times[k - d][0] + o, times[k - d][1] + o] for k in run}
            clash = any(not (ne[1] <= t[0] + 0.05 or ne[0] >= t[1] - 0.05) for ne in new.values() for t in times.values())
            inside = [k for k in run if new[k][0] < span_end - 0.5 and new[k][1] > span_start + 0.8]
            if clash or not inside:
                continue
            if best is None or len(sup) > best[0]:
                best = (len(sup), {k: new[k] for k in inside}, o)
        if not best:
            best = _cadence_repeat(lines, run, times, span_start, span_end, bar_len)
        if best:
            orig = dict(times)
            times.update(best[1])
            o_best = best[2]
            # сусідні рядки того самого повтору, які окремо не знайшлись (напр. останній рядок приспіву)
            for k in range(N):
                if k in times:
                    continue
                for t, (a, e) in orig.items():
                    if t in best[1] or lines[t].strip().lower() != lines[k].strip().lower():
                        continue
                    ne = [a + o_best, e + o_best]
                    blk_lo = min(v[0] for v in best[1].values())
                    blk_hi = max(v[1] for v in best[1].values())
                    near = ne[0] - blk_hi <= 4.0 and blk_lo - ne[1] <= 4.0
                    clash = any(not (ne[1] <= v[0] + 0.05 or ne[0] >= v[1] - 0.05) for v in times.values())
                    if near and not clash and ne[0] < span_end - 0.5 and ne[1] > span_start + 0.8:
                        times[k] = ne
                        best[1][k] = ne
                        break
            _log(f"Слова пісні: повтор «{lines[run[0]][:24]}…» — {len(best[1])} рядків поставлено за темпом першого разу "
                 f"(почуто слів повтору: {best[0]})")


def bar_len(mi):
    """Тривалість такту треку, с (для повтору приспіву з початку такту)."""
    try:
        g, bars = mi["grid"], mi["bars"]
        d = sorted(g[b2] - g[b1] for b1, b2 in zip(bars, bars[1:]) if b2 < len(g))
        return d[len(d) // 2] if d else None
    except Exception:
        return None


def _hold_lines(res, span_end):
    """Текст без «дірок»: рядок тримається, доки не почнеться наступний (якщо пауза до 6 с);
    останній — ще трохи після слів."""
    for k in range(len(res) - 1):
        a, nxt = res[k], res[k + 1]["start"]
        if nxt <= a["start"]:
            continue
        a["end"] = nxt if nxt - a["end"] <= 6.0 else min(nxt, a["end"] + 1.5)
    if res:
        res[-1]["end"] = min(max(res[-1]["end"] + 1.5, res[-1]["start"] + 1.0), span_end + 0.5)
    return res


def _split_halves(res):
    """Довгий рядок — двома титрами по пів рядка (текст міняється вдвічі частіше), час — за довжиною слів."""
    out = []
    for r in res:
        ws = r["text"].split()
        if len(ws) < 4:
            out.append(r)
            continue
        mid = len(ws) / 2.0
        cands = [k for k in range(1, len(ws)) if ws[k - 1].endswith((",", ";", ":", "—", "-"))]
        cut = min(cands, key=lambda k: abs(k - mid)) if cands and min(abs(k - mid) for k in cands) <= 1 else int(round(mid))
        cut = max(1, min(len(ws) - 1, cut))
        t1, t2 = " ".join(ws[:cut]), " ".join(ws[cut:])
        dur = r["end"] - r["start"]
        frac = len(t1) / float(len(t1) + len(t2))
        m = r["start"] + max(0.4, min(dur - 0.4, dur * frac)) if dur > 0.8 else r["start"] + dur / 2
        out.append(dict(r, end=m, text=t1))
        out.append(dict(r, start=m, text=t2))
    return out


def align_lyrics_segment(lines, heard, span_start, span_end, bar_len=None, split=False):
    """Прив'язує рядки тексту до слів, які розпізнав Whisper у вибраному шматку треку (час — у секундах треку).
    Рядок за рядком шукаємо, де саме його проспівано (з урахуванням порядку): так рядки, яких немає у
    вибраному шматку, не потрапляють на екран, а повтори приспіву стають кожен на своє місце.
    Нерозпізнані рядки між знайденими розставляємо в паузі між ними.
    Повертає ([{start,end,text}], частка впізнаних слів)."""
    _tblock("СЛОВА ПІСНІ: вхід (шматок %.2f–%.2f с, такт %s, пів рядка %s)" % (span_start, span_end, bar_len, split),
            "РЯДКИ:\n" + "\n".join("%d: %s" % (i, x) for i, x in enumerate(lines)) +
            "\nПОЧУТО WHISPER (слово, початок, кінець — с треку):\n" +
            "\n".join("%s\t%.2f\t%.2f" % (h.get("word"), float(h.get("start", 0)), float(h.get("end", 0))) for h in heard))
    L = [[w for w in (_norm_word(x) for x in ln.split()) if w] for ln in lines]
    b = [_norm_word(h["word"]) for h in heard]
    tm = [(float(h["start"]), float(h["end"])) for h in heard]
    N, M = len(lines), len(b)
    if not N or not M:
        return [], 0.0
    place = {}
    for i in range(N):
        for j in range(M):
            if L[i] and _wsim(L[i][0], b[j]) >= 0.6 or (L[i] and any(_wsim(w, b[j]) >= 0.6 for w in L[i][:3])):
                pl = _place_line(L[i], b, j, tm)
                if pl:
                    place[(i, j)] = pl
    # F[i][j] — найкращий бал для рядків i… і почутих слів j… (рядок можна пропустити, слово — теж)
    F = [[0.0] * (M + 1) for _ in range(N + 1)]
    C = [[None] * (M + 1) for _ in range(N + 1)]
    for i in range(N - 1, -1, -1):
        for j in range(M - 1, -1, -1):
            best, ch = F[i + 1][j], ("skip_line",)
            if F[i][j + 1] > best:
                best, ch = F[i][j + 1], ("skip_word",)
            pl = place.get((i, j))
            if pl and pl[0] + F[i + 1][pl[3] + 1] > best:
                best, ch = pl[0] + F[i + 1][pl[3] + 1], ("place",)
            F[i][j], C[i][j] = best, ch
        F[i][M], C[i][M] = F[i + 1][M], ("skip_line",)
    placed = {}
    i, j = 0, 0
    while i < N and j <= M:
        ch = C[i][j]
        if not ch or ch[0] == "skip_line":
            i += 1
        elif ch[0] == "skip_word":
            j += 1
        else:
            pl = place[(i, j)]
            placed[i] = pl
            i, j = i + 1, pl[3] + 1
    if not placed:
        return [], 0.0
    rate = 0.32                              # с на слово, яке Whisper не почув
    times = {}
    used_hi = -1
    used = set()
    keys_prev_end = None
    for i in sorted(placed):
        sc, cnt, j0, j1, pairs = placed[i]
        used.update(range(j0, j1 + 1))
        k0, k1 = pairs[0][0], pairs[-1][0]
        r_ = rate
        if k1 > k0:                           # темп саме цього рядка — з його впізнаних слів
            r_ = max(0.2, min(0.8, (heard[j1]["start"] - heard[j0]["start"]) / float(k1 - k0)))
        st = heard[j0]["start"] - k0 * r_
        if keys_prev_end is not None:
            st = max(st, keys_prev_end)
        en = heard[j1]["end"] + (len(L[i]) - 1 - k1) * r_
        keys_prev_end = heard[j1]["end"]
        times[i] = [st, en]
        used_hi = max(used_hi, j1)
    keys = sorted(times)
    for a_, b_ in zip(keys, keys[1:]):       # не налазити один на одного
        if times[a_][1] > times[b_][0]:
            times[a_][1] = max(times[a_][0] + 0.3, times[b_][0])
    # нерозпізнані рядки між знайденими — у паузі між ними, якщо вона достатня
    for a_, b_ in zip(keys, keys[1:]):
        run = list(range(a_ + 1, b_))
        if not run:
            continue
        t0, t1 = times[a_][1], times[b_][0]
        if t1 - t0 < 0.45 * len(run):
            continue
        caps = [1.2 + 0.75 * max(1, len(L[k])) for k in run]
        if len(run) > 2 or t1 - t0 > 1.6 * sum(caps) + 1.5:
            continue          # довга діра — невідомо, що там звучить: краще без титру, ніж не той рядок
        # почуті, але не впізнані слова в паузі показують, коли рядок справді звучить
        gw = [h for jj, h in enumerate(heard) if jj not in used and h["start"] >= t0 - 0.05 and h["end"] <= t1 + 0.05]
        if gw:
            t0 = max(t0, gw[0]["start"])
            t1 = min(t1, max(gw[-1]["end"] + 0.6, t0 + 0.45 * len(run)))
        w = [max(1, len(L[k])) for k in run]
        tot, acc = float(sum(w)), 0.0
        for k, ww in zip(run, w):
            s0 = t0 + (t1 - t0) * acc / tot
            acc += ww
            times[k] = [s0, t0 + (t1 - t0) * acc / tot]
    # повтор (той самий приспів ще раз): Whisper часто чує з нього лише кілька слів. Якщо рядки повтору
    # не знайшлись, а їхні двійники вже стоять — переносимо весь блок з тим самим темпом туди, де чути
    # хоч одне-два слова повтору
    def _outside(t):
        return not (t[1] > span_start + 0.8 and t[0] < span_end - 0.5
                    and min(t[1], span_end) - max(t[0], span_start) >= 0.5 * (t[1] - t[0]))
    for k in [k for k, t in times.items() if _outside(t)]:
        del times[k]                    # проспівано до/після шматка — на екран не йде і не заважає повтору
    if not times:
        return [], 0.0
    _project_repeats(lines, L, heard, b, used, times, span_start, span_end, bar_len)
    # рядок одразу перед першим / після останнього знайденого (за часом) — лише якщо там справді щось проспівано
    first = min(times, key=lambda k: times[k][0])
    last = max(times, key=lambda k: times[k][1])
    first_j = placed[first][2] if first in placed else len(heard)
    if first > 0 and L[first - 1] and (first - 1) not in times:
        before = [h for h in heard[:first_j] if h["end"] <= times[first][0] + 0.05
                  and h["start"] >= times[first][0] - 6.0]
        if len(before) >= max(2, int(0.4 * len(L[first - 1]) + 0.5)):
            take = before[-min(len(before), len(L[first - 1])):]
            times[first - 1] = [take[0]["start"], min(take[-1]["end"], times[first][0])]
    if last + 1 < N and L[last + 1] and (last + 1) not in times:
        after = [h for h in heard[used_hi + 1:] if h["start"] >= times[last][1] - 0.05
                 and h["end"] <= times[last][1] + 6.0]
        if len(after) >= max(2, int(0.4 * len(L[last + 1]) + 0.5)):
            take = after[:min(len(after), len(L[last + 1]))]
            times[last + 1] = [max(take[0]["start"], times[last][1]), take[-1]["end"]]
    # рядки, що майже повністю звучать до або після вибраного шматка, на екран не ставимо
    res = [{"start": max(span_start - 3.0, times[i][0]), "end": times[i][1], "text": lines[i]}
           for i in sorted(times) if times[i][1] > times[i][0]
           and times[i][1] > span_start + 0.8 and times[i][0] < span_end - 0.5
           and min(times[i][1], span_end) - max(times[i][0], span_start) >= 0.5 * (times[i][1] - times[i][0])]
    res.sort(key=lambda r: r["start"])      # однакові рядки (повтори) могли стати не в порядку номерів
    if split:                 # спершу ділимо за часом самого співу, потім тримаємо текст до наступного титру
        res = _split_halves(res)
    res = _hold_lines(res, span_end)
    words_placed = sum(len(L[i]) for i in placed) or 1
    ratio = sum(placed[i][1] for i in placed) / float(words_placed)
    _tblock("СЛОВА ПІСНІ: результат",
            "знайдено за словами (рядок: почуті слова j0–j1, збігів, бал): " +
            "; ".join("%d: %d–%d, %d, %.2f" % (i, placed[i][2], placed[i][3], placed[i][1], placed[i][0]) for i in sorted(placed)) +
            "\nтитри:\n" + "\n".join("%.2f–%.2f\t%s" % (r["start"], r["end"], r["text"]) for r in res))
    return res, ratio


def align_lyrics(lines, heard, span_start, span_end):
    """Прив'язує рядки тексту до слів, які розпізнав Whisper у треку (час — у секундах треку).
    Збіги слів дають «якорі», решту слів розставляємо між якорями пропорційно довжині.
    Повертає ([{start,end,text}], частка впізнаних слів)."""
    import difflib
    lw = []                                  # (індекс рядка, слово)
    for i, ln in enumerate(lines):
        for w in ln.split():
            lw.append((i, w))
    if not lw:
        return [], 0.0
    a = [_norm_word(w) for _, w in lw]
    b = [_norm_word(h["word"]) for h in heard]
    times = [None] * len(lw)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    for blk in sm.get_matching_blocks():
        for k in range(blk.size):
            if a[blk.a + k]:
                h = heard[blk.b + k]
                times[blk.a + k] = (h["start"], h["end"])
    # нечіткі збіги для одиночних слів між якорями (Whisper часто чує слово трохи інакше)
    j = 0
    for i in range(len(a)):
        if times[i] is None and a[i]:
            lo = max((times[k][1] for k in range(i) if times[k]), default=span_start)
            for jj in range(len(b)):
                if heard[jj]["start"] >= lo - 0.01 and difflib.SequenceMatcher(None, a[i], b[jj]).ratio() >= 0.75:
                    nxt = next((times[k][0] for k in range(i + 1, len(a)) if times[k]), span_end)
                    if heard[jj]["end"] <= nxt + 0.01:
                        times[i] = (heard[jj]["start"], heard[jj]["end"])
                    break
    known = sum(1 for t in times if t)
    ratio = known / float(len(lw))
    if known == 0:
        return [], 0.0
    # інтерполяція між якорями за довжиною слів
    idx = [i for i, t in enumerate(times) if t]
    first, last = idx[0], idx[-1]
    rate = max(0.18, (times[last][1] - times[first][0]) / max(1, sum(len(a[i]) + 2 for i in range(first, last + 1))))
    for i in range(first - 1, -1, -1):
        d = (len(a[i]) + 2) * rate
        times[i] = (max(span_start, times[i + 1][0] - d), times[i + 1][0])
    for i in range(last + 1, len(times)):
        d = (len(a[i]) + 2) * rate
        times[i] = (times[i - 1][1], min(span_end + 30, times[i - 1][1] + d))
    for p, q in zip(idx, idx[1:]):
        if q - p > 1:
            t0, t1 = times[p][1], times[q][0]
            w = [len(a[i]) + 2 for i in range(p + 1, q)]
            tot, acc = float(sum(w)) or 1.0, 0.0
            for k, i in enumerate(range(p + 1, q)):
                s0 = t0 + (t1 - t0) * acc / tot
                acc += w[k]
                times[i] = (s0, t0 + (t1 - t0) * acc / tot)
    res = []
    for li, ln in enumerate(lines):
        ts = [times[k] for k, (i, _) in enumerate(lw) if i == li]
        if ts:
            res.append({"start": ts[0][0], "end": ts[-1][1], "text": ln})
    for k in range(len(res) - 1):            # рядок висить до наступного (але не довше +1.2 с після слів)
        res[k]["end"] = min(max(res[k]["end"], res[k]["start"] + 0.6), res[k + 1]["start"], res[k]["end"] + 1.2) \
            if res[k + 1]["start"] > res[k]["start"] else res[k]["end"]
    if res:
        res[-1]["end"] = max(res[-1]["end"], res[-1]["start"] + 0.8)
    return res, ratio


HALLU = re.compile(r"(редактор\s+субтитр|корректор|субтитр\w*\s+(сделал|створ|делал|подготов)|продолжение\s+следует|"
                   r"подписывайтесь|ставьте\s+лайк|dimatorzok|amara\.org|thanks\s+for\s+watching|чао(?![а-яіїєґ]))", re.I)


def drop_hallucinations(words):
    """Whisper на музиці без голосу «вигадує» титри кінця відео («Редактор субтитров О. Голубкина…», «Продолжение
    следует», «Чао»). Прибираємо такі слова — разом із сусідами в межах 4 с."""
    if not words:
        return words
    bad = set()
    for i in range(len(words)):
        win = " ".join(str(w["word"]) for w in words[i:i + 4]).lstrip(" .,!?…-")
        if HALLU.match(win):          # вигадка починається саме з цього слова
            t0 = words[i]["start"]
            for j in range(i, min(len(words), i + 12)):
                if words[j]["start"] - t0 <= 4.0:
                    bad.add(j)
    if bad:
        _log("Спів: прибрав вигадані Whisper слова: " + " ".join(str(words[j]["word"]) for j in sorted(bad))[:200])
    return [w for j, w in enumerate(words) if j not in bad]


def transcribe_song(path, start, end, model_name, language, prompt="", check=lambda: None):
    """Розпізнає спів у вибраному шматку треку (час слів — у секундах треку)."""
    audio = decode_audio_16k(path, check)
    if audio is None:
        return []
    a0 = max(0.0, float(start) - 3.0)
    seg = audio[int(a0 * 16000): int((float(end) + 3.0) * 16000)]
    if len(seg) < 1600:
        return []
    model = whisper_model(model_name)

    def run(chunk, base):
        segs, _, _ = whisper_segments(model, chunk, language=language or None, word_timestamps=True,
                                      vad_filter=False, initial_prompt=(prompt or "")[:220] or None,
                                      condition_on_previous_text=False)
        out = []
        for sg in segs:
            check()
            for w in sg.words or []:
                if w.word.strip():
                    out.append({"start": base + float(w.start), "end": base + float(w.end), "word": w.word.strip()})
        return out
    words = run(seg, a0)
    # Whisper у піснях часто «проковтує» повтор (той самий приспів ще раз) — довгі тихі для нього місця
    # слухаємо ще раз окремо: на короткому шматку він їх зазвичай чує
    s0, e0 = float(start), float(end)
    gaps, prev = [], s0
    for h in words + [{"start": e0, "end": e0}]:
        if h["start"] - prev > 6.0:
            gaps.append((max(0.0, prev - 0.5), min(e0 + 1.0, h["start"] + 0.5)))
        prev = max(prev, h["end"])
    extra = []
    for g0, g1 in sorted(gaps, key=lambda g: g[0] - g[1])[:8]:     # найдовші пропуски — першими
        ch = audio[int(g0 * 16000): int(g1 * 16000)]
        if len(ch) < 16000:
            continue
        try:
            got = [w for w in run(ch, g0) if g0 <= w["start"] <= g1]
        except Exception:
            got = []
        extra += got
    if extra:
        _log(f"Спів: дослухав {len(extra)} слів у {len(gaps)} місцях, які Whisper спершу пропустив")
        words = sorted(words + extra, key=lambda w: w["start"])
    return drop_hallucinations(words)


def _stanza_ends(lyrics):
    """Нормовані рядки, що закривають строфу (перед порожнім рядком або останні) — там зазвичай найсильніша думка."""
    ends, prev = set(), None
    for ln in (lyrics or "").splitlines() + [""]:
        if not ln.strip():
            if prev:
                ends.add(" ".join(_norm_word(w) for w in prev.split()))
            prev = None
        else:
            prev = ln.strip()
    return ends


def punch_timing(timing, heard, accents=None, lyrics=""):
    """«Сильні слова»: інколи рядок (пів рядка) розбивається на титри по одному слову — рівно тоді, коли слово
    співається (за словами Whisper), а сильне слово виділяється кольором акценту й більшим розміром.
    accents — сильні слова від Claude (за змістом); без них — рядки, що закривають строфу, і найдовше протягнуте слово.
    Не частіше ніж кожен третій титр, не підряд, лише короткі рядки (2–4 слова)."""
    if not timing:
        return timing
    acc = []
    for a in accents or []:
        ws = [_norm_word(w) for w in str(a).split() if _norm_word(w)]
        if ws:
            acc.append(ws)
    ends = _stanza_ends(lyrics)
    hw = [(_norm_word(h.get("word", "")), float(h.get("start", 0)), float(h.get("end", 0))) for h in heard or []]

    def wtimes(e, ws):
        """Час кожного слова титру: за почутими словами, інакше — пропорційно довжині слів."""
        win = [h for h in hw if e["start"] - 0.25 <= h[1] <= e["end"] + 0.1]
        out, k = [], 0
        for w in ws:
            nw = _norm_word(w)
            best = None
            for j in range(k, min(len(win), k + 4)):
                if _wsim(nw, win[j][0]) >= 0.6:
                    best = j
                    break
            if best is None:
                out.append(None)
            else:
                out.append((win[best][1], win[best][2]))
                k = best + 1
        if all(o is None for o in out):
            tot = float(sum(len(w) for w in ws)) or 1.0
            t, out2 = e["start"], []
            for w in ws:
                d = (e["end"] - e["start"]) * len(w) / tot
                out2.append((t, t + d))
                t += d
            return out2, False
        # пропуски — між сусідніми почутими
        for i, o in enumerate(out):
            if o is None:
                a = out[i - 1][1] if i and out[i - 1] else e["start"]
                b = next((x[0] for x in out[i + 1:] if x), e["end"])
                out[i] = (a, max(a + 0.15, b))
        return out, True

    def score(e):
        ws = e["text"].split()
        nws = [_norm_word(w) for w in ws]
        # 2 слова («серед доміно») не дробимо: автор 12.12 сам склеював їх назад в один титр
        if not 3 <= len(ws) <= 4 or e["end"] - e["start"] < 0.32 * len(ws):
            return 0, None
        hit = None
        for a in acc:
            for i in range(len(nws) - len(a) + 1):
                if all(_wsim(nws[i + q], a[q]) >= 0.8 for q in range(len(a))):
                    hit = (i, len(a))
        if hit:
            return 2, hit
        full = " ".join(nws)
        if not acc and any(x.endswith(full) for x in ends):
            return 1, None
        return 0, None

    sc = [score(e) for e in timing]
    cap = max(1, int(round(len(timing) / 4.0)))
    order = sorted([i for i in range(len(timing)) if sc[i][0] > 0], key=lambda i: (-sc[i][0], -timing[i]["start"]))
    chosen = []
    for i in order:
        if len(chosen) >= cap:
            break
        if all(abs(i - c) >= 3 for c in chosen):
            chosen.append(i)
    if not chosen:
        return timing
    out, log = [], []
    for i, e in enumerate(timing):
        if i not in chosen:
            out.append(e)
            continue
        ws = e["text"].split()
        tt, heard_ok = wtimes(e, ws)
        hit = sc[i][1]
        if hit:
            hi = set(range(hit[0], hit[0] + hit[1]))
        else:                                         # найдовше протягнуте слово
            durs = [b - a for a, b in tt]
            hi = {max(range(len(ws)), key=lambda q: (durs[q], len(ws[q])))}
        starts = [max(e["start"], tt[0][0])] + [max(tt[q][0], e["start"]) for q in range(1, len(ws))]
        starts[0] = e["start"]                        # перше слово — з початку титру, без дірки перед ним
        # звичайні слова підряд лишаються разом («що упадуть | [навіки]»), окремо — лише сильне слово
        groups = []
        for q in range(len(ws)):
            if groups and (q in hi) == (groups[-1][-1] in hi) and q not in hi:
                groups[-1].append(q)
            else:
                groups.append([q])
        for gi, g in enumerate(groups):
            a = starts[g[0]]
            b = starts[groups[gi + 1][0]] if gi + 1 < len(groups) else e["end"]
            if b - a < 0.12:
                b = a + 0.12
            out.append(dict(e, start=a, end=b, text=" ".join(ws[q] for q in g), punch=True, accent=g[0] in hi))
        log.append("«%s» → %s%s" % (e["text"], " | ".join(("[%s]" % ws[g[0]]) if g[0] in hi else " ".join(ws[q] for q in g)
                                                         for g in groups),
                                    "" if heard_ok else " (час слів — за довжиною)"))
    _log("Сильні слова (%s): %s" % ("від Claude: " + ", ".join(" ".join(a) for a in acc) if acc else "кінці строф",
                                     "; ".join(log)))
    return out


def _lum_hex(h):
    h = str(h or "#FFFFFF").lstrip("#")
    try:
        r, g, b = (int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
    except Exception:
        return 1.0
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def dyn_text_colors(job, v, chunks, offset, style, W, H, cache=None):
    """«Динамічний колір»: для кожного титру дивимось кадр під ним (те саме джерело, той самий момент, те саме
    кадрування), рахуємо яскравість смуги, де стоїть текст: світлий фон → темний шрифт, темний → світлий."""
    from PIL import Image
    cache = {} if cache is None else cache
    srcs = {src["id"]: src for src in job.get("sources", [])}
    segs, t = [], 0.0
    for sg in v.get("segments", []):
        d = float(sg.get("end", 0)) - float(sg.get("start", 0))
        if d > 0:
            segs.append((t, t + d, sg))
            t += d
    col = str(style.get("color") or "#FFFFFF")
    light = col if _lum_hex(col) >= 0.55 else "#FFFFFF"
    dark = col if _lum_hex(col) < 0.45 else str(style.get("dark_color") or "#141414")
    band = {"top": (0.12, 0.30), "center": (0.40, 0.60)}.get(style.get("pos", "bottom"), (0.68, 0.88))
    aspect = (W / float(H)) if W and H else 9 / 16.0
    log = []
    for c in chunks:
        tm = (c[0]["start"] + c[-1]["end"]) / 2.0 - offset
        hit = next((x for x in segs if x[0] <= tm < x[1]), segs[-1] if segs else None)
        if not hit:
            continue
        sg = hit[2]
        src = srcs.get(int(sg.get("source", 0)))
        if not src or not src.get("path"):
            continue
        st = float(sg["start"]) + (tm - hit[0])
        key = (src["id"], round(st * 2) / 2.0)
        if key not in cache:
            cache[key] = None
            try:
                got = window_frames(src["path"], [st], lambda f: None, lambda: None, src)
                if got:
                    cache[key] = Image.open(io.BytesIO(got[0][1])).convert("L")
            except Exception:
                pass
        im = cache[key]
        if im is None:
            continue
        w, h = im.size
        z = max(1.0, float(sg.get("zoom", 1.0) or 1.0))
        cw = min(w, h * aspect) / z
        ch = min(h, w / aspect) / z
        cx = w / 2.0 + float(sg.get("pan_x", 0) or 0) * (w - cw) / 2.0
        cy = h / 2.0 + float(sg.get("pan_y", 0) or 0) * (h - ch) / 2.0
        x0, x1 = cx - cw * 0.35, cx + cw * 0.35
        y0, y1 = cy - ch / 2.0 + ch * band[0], cy - ch / 2.0 + ch * band[1]
        try:
            px = list(im.crop((int(max(0, x0)), int(max(0, y0)), int(min(w, x1)), int(min(h, y1)))).getdata())
            lum = sum(px) / (255.0 * max(1, len(px)))
        except Exception:
            continue
        pick = dark if lum > 0.58 else light
        for wd in c:
            wd["color"] = pick
        log.append("%.1f с: фон %.2f → %s" % (tm, lum, "темний" if pick == dark else "світлий"))
    if log:
        _log("Динамічний колір тексту «%s»: %s" % (v.get("title", ""), "; ".join(log)))
    return chunks


def lyric_chunks(timing, mus_start, offset, length):
    """Рядки пісні для одного ролика: час треку → час ролика (+offset на спільному таймлайні)."""
    out = []
    for ln in timing or []:
        st, en = ln["start"] - mus_start, ln["end"] - mus_start
        if en <= 0.05 or st >= length - 0.05:
            continue
        w = {"start": offset + max(0.0, st), "end": offset + min(length, en), "word": ln["text"]}
        for k in ("punch", "accent"):
            if ln.get(k):
                w[k] = True
        out.append([w])
    return _merge_flashes(out)


def _merge_flashes(chunks, min_dur=0.7, max_chars=24):
    """Пів рядка, що мигне на 0,3 с («А я» на початку, якщо спів почався трохи раніше вибраного шматка), —
    приклеюємо до сусіда: «А я так хотів». Сильні слова (punch) не чіпаємо — їх розбито навмисно."""
    out = [list(c) for c in chunks]
    i = 0
    while i < len(out):
        c = out[i]
        w = c[0] if len(c) == 1 else None
        if w is None or w.get("punch"):
            i += 1
            continue
        short = (w["end"] - w["start"] < min_dur) or len(w["word"].replace("*", "")) <= 4
        if not short:
            i += 1
            continue
        for j in (i + 1, i - 1):
            if 0 <= j < len(out) and len(out[j]) == 1 and not out[j][0].get("punch"):
                o_ = out[j][0]
                a, b = (w, o_) if j > i else (o_, w)
                gap = b["start"] - a["end"]
                text = a["word"] + " " + b["word"]
                if gap <= 0.4 and len(text.replace("*", "")) <= max_chars:
                    m = dict(a, end=b["end"], word=text)
                    if b.get("accent"):
                        m["accent"] = True
                    k = min(i, j)
                    out[k:k + 2] = [[m]]
                    i = max(0, k - 1)
                    break
        else:
            i += 1
    for k, c in enumerate(out):                      # і все одно не коротше пів секунди, якщо є куди
        if len(c) == 1 and c[0]["end"] - c[0]["start"] < 0.5:
            nxt = out[k + 1][0]["start"] if k + 1 < len(out) else c[0]["start"] + 0.5
            c[0]["end"] = min(c[0]["start"] + 0.5, max(c[0]["end"], nxt))
    return out


def strip_marks(chunks):
    """Зірочки (*ключове слово*) потрібні лише Svit-тексту — зі звичайних субтитрів прибираємо."""
    out = []
    for ch in chunks:
        out.append([dict(w, word=w["word"].replace("*", "")) for w in ch])
    return out


def fmt_ts(t):
    ms = int(round(max(0.0, t) * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def _wkey(t):
    import re
    return re.sub(r"[^\w']", "", str(t).lower().replace("’", "'").replace("ʼ", "'"))


CAP_CHARS = 18      # вертикальне відео: до ~18 знаків у титрі, щоб читалось за пів секунди
GLUE = {"і", "й", "та", "а", "але", "в", "у", "з", "із", "зі", "до", "на", "по", "за", "від", "для", "про", "що",
        "як", "не", "ні", "чи", "бо", "то", "це", "ж", "же", "би", "б", "the", "a", "an", "to", "of", "and", "in"}


def caption_chunks(segs, data, offset, n=3, accents=None, emoji=None, mask=False):
    acc = {_wkey(w) for a in (accents or []) for w in str(a).split() if len(_wkey(w)) > 2}
    emoji, used_e = emoji or {}, set()
    mapped, pos, took = [], offset, set()
    for k, sg in enumerate(segs):
        prev_same = k > 0 and segs[k - 1]["source"] == sg["source"] and abs(segs[k - 1]["end"] - sg["start"]) < 3.0
        for wi, w in enumerate(data[sg["source"]]["words"]):
            if w.get("filler") or w.get("event") or (sg["source"], wi) in took:
                continue
            # Whisper часто ставить початок слова раніше, ніж воно звучить (пауза «прилипає» до слова) — тоді
            # склейка після паузи починається вже всередині його «часу». Беремо слово і за його кінцем.
            inside = sg["start"] - 0.05 <= w["start"] < sg["end"] - 0.08
            spill = (w["start"] < sg["start"] and w["end"] > sg["start"] + 0.08 and
                     (not prev_same or w["end"] - sg["start"] >= 0.5 * (w["end"] - w["start"])))
            if inside or spill:
                took.add((sg["source"], wi))
                mapped.append({"start": pos + max(0.0, w["start"] - sg["start"]),
                               "end": pos + min(word_end(w), sg["end"]) - sg["start"],
                               "word": mask_word(w["word"]) if mask and is_profane(w["word"]) else w["word"]})
                k_ = _wkey(w["word"])
                if acc and k_ in acc:
                    mapped[-1].update(punch=True, accent=True)
                    e_ = emoji.get(k_) or next((v for kk, v in emoji.items() if kk in acc and kk.startswith(k_[:4])
                                                and len(k_) > 3), None) if emoji else None
                    if e_ and e_ not in used_e:
                        mapped[-1]["emoji"] = e_
                        used_e.add(e_)
        pos += sg["end"] - sg["start"]
    chunks, cur = [], []
    clen = lambda c: sum(len(x["word"]) for x in c) + max(0, len(c) - 1)
    for i, w in enumerate(mapped):
        if cur:
            last = cur[-1]["word"]
            brk = (len(cur) >= n or clen(cur) + 1 + len(w["word"]) > CAP_CHARS
                   or w["start"] - cur[-1]["end"] > 0.6 or w.get("accent") or cur[-1].get("accent")
                   or last[-1:] in ".!?…"                              # кінець речення — завжди новий титр
                   or (last[-1:] in ",;:—" and len(cur) >= 2))         # після коми — якщо в титрі вже 2 слова
            if brk:
                # коротке службове слово («і», «в», «що», «не»…) не висне в кінці титру — переходить до свого слова
                if len(cur) >= 2 and _wkey(cur[-1]["word"]) in GLUE and cur[-1]["word"][-1:].isalpha() \
                        and not cur[-1].get("accent"):
                    nxt = [cur.pop()]
                    chunks.append(cur)
                    cur = nxt
                else:
                    chunks.append(cur)
                    cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    # титр не блимає: показуємо щонайменше 0,4 с (або до наступного титру), інакше коротке слово на межі склейки
    # зникало з субтитрів
    for i, c in enumerate(chunks):
        nxt = chunks[i + 1][0]["start"] if i + 1 < len(chunks) else None
        want = c[0]["start"] + 0.4
        if c[-1]["end"] < want:
            c[-1] = dict(c[-1], end=min(want, nxt) if nxt is not None else want)
    return chunks


def write_srt(path, chunk_lists, upper=True):
    chunks = [c for cl in chunk_lists for c in cl]
    lines = []
    for i, ch in enumerate(chunks):
        st = ch[0]["start"]
        en = max(ch[-1]["end"], st + 0.4)
        if i + 1 < len(chunks):
            en = min(en, chunks[i + 1][0]["start"])
        lines.append(f"{i + 1}\n{fmt_ts(st)} --> {fmt_ts(en)}\n"
                     + (lambda t: t.upper() if upper else t)(" ".join(w["word"] for w in ch)) + "\n")
    Path(path).write_text("\n".join(lines), encoding="utf-8")
    return bool(chunks)


# ======================================================================= запуск

class SourceUnreadable(OSError):
    def __init__(self, path, err):
        super().__init__(13, "Не читається файл", str(path))
        self.path, self.err = str(path), err


def file_read_error(path):
    """None, якщо файл читається від початку до кінця (перший і останній мегабайт); інакше — текст помилки."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.read(1 << 20)
            if size > (2 << 20):
                f.seek(size - (1 << 20))
                f.read(1 << 20)
        return None
    except OSError as e:
        return "%s: %s" % (type(e).__name__, e.strerror or e)
    except Exception as e:      # noqa: BLE001
        return repr(e)

class Job:
    """Один монтаж. progress(stage, overall 0..1, message, extra) викликається з цього потоку."""

    STAGES = ["prepare", "listen", "sound", "look", "refs", "plan", "build", "done"]

    def __init__(self, job, out_dir, progress, cancel_event):
        self.job, self.out = job, Path(out_dir)
        self.progress, self.cancel = progress, cancel_event
        self.s = job["settings"]
        self.cost = 0.0
        self.out.mkdir(parents=True, exist_ok=True)
        total = sum(src["duration"] for src in job["sources"]) or 1.0
        self.total = total
        w_listen = total * whisper_speed(self.s.get("whisper_model", "medium")) \
            if self.s.get("transcribe") else 0
        n_frames = min(MAX_FRAMES, int(total / FRAME_STEP_SEC)) if self.s.get("frames") else 0
        n_refs = len(job.get("refs") or [])
        self.weights = {"prepare": 3, "listen": w_listen, "sound": total * 0.02 + 2,
                        "look": n_frames * 0.15, "refs": n_refs * 12, "plan": 25 + 15, "build": 8}
        self.warnings = []
        self.wsum = sum(self.weights.values())

    def check(self):
        if self.cancel.is_set():
            raise Cancelled()

    def drop_unreadable(self):
        """Файл, який Windows/диск не дає дочитати (зайнятий іншою програмою, хмара не докачала,
        мережевий диск відпав), — не валить увесь монтаж: пробую ще раз, потім пропускаю з попередженням."""
        srcs = self.job.get("sources") or []
        bad = []
        for src in srcs:
            err = None
            for att in range(3):
                self.check()
                err = file_read_error(src.get("path"))
                if not err:
                    break
                _log("Не читається «%s» (спроба %d): %s" % (src.get("name"), att + 1, err))
                time.sleep(1.5)
            if err:
                bad.append((src, err))
        if not bad:
            return
        if len(bad) == len(srcs):
            src, err = bad[0]
            raise SourceUnreadable(src.get("path"), err)
        ids = {id(b[0]) for b in bad}
        self.job["sources"] = [x for x in srcs if id(x) not in ids]
        self.total = sum(x["duration"] for x in self.job["sources"]) or 1.0
        names = ", ".join(b[0].get("name", "?") for b in bad[:6]) + (" …" if len(bad) > 6 else "")
        self.warnings.append("Не вдалося прочитати: %s — Windows не дає доступу до файлу (зайнятий іншою "
                             "програмою, ще качається з хмари або диск відключився). Змонтовано без них." % names)
        _log("Пропустив нечитабельні: " + names)

    def report(self, stage, frac, msg, **extra):
        done = 0.0
        for st in self.STAGES:
            if st == stage:
                break
            done += self.weights.get(st, 0)
        overall = (done + self.weights.get(stage, 0) * max(0.0, min(1.0, frac))) / self.wsum
        if msg != getattr(self, "_last_msg", None):
            self._last_msg = msg
            _log(f"[{stage}] {msg}")
        self.progress(stage, min(0.99, overall), msg, extra)

    def _soundtrack_prep(self):
        """Саундтрек влогу: слухаємо кожен трек (темп, такти, енергія, кульмінація) і шукаємо,
        чи не звучить якийсь із треків у самих відео — туди можна зробити «живий» перехід."""
        import music as _m
        st = self.job["soundtrack"]
        tracks, feats = {}, []
        lst = st.get("tracks") or []
        for k, t in enumerate(lst, 1):
            self.check()
            self.report("sound", 0.05 + 0.4 * (k - 1) / max(1, len(lst)), f"Слухаю треки · {k} з {len(lst)}",
                        file=t.get("name"))
            try:
                prof = _m.track_profile(t["path"])
                prof["name"] = t.get("name") or Path(t["path"]).name
                tracks[str(t["id"])] = prof
                if st.get("detect", True):
                    feats.append((str(t["id"]), _m.song_features(t["path"])))
                _log(f"Трек №{t['id']} «{prof['name']}»: {prof['duration']:.0f} с, {prof['bpm']:.0f} BPM, "
                     f"кульмінація {prof['peak'][0]:.0f}–{prof['peak'][1]:.0f} с")
            except Cancelled:
                raise
            except Exception as e:
                _log(f"Трек «{t.get('name')}» не прочитався: {e!r}")
                self.warnings.append(f"Трек «{t.get('name')}» не вдалося прочитати — його пропущено.")
        self.job["st_tracks"] = tracks
        found = {}
        if feats:
            srcs = self.job["sources"]
            for k, src in enumerate(srcs, 1):
                self.check()
                self.report("sound", 0.45 + 0.55 * (k - 1) / max(1, len(srcs)),
                            f"Шукаю треки у відео · {k} з {len(srcs)}", file=src.get("name"))
                try:
                    vf = _m.video_features(src["path"], (src_off(src), src["duration"]), self.check)
                    hit = _m.find_track([f for _, f in feats], vf)
                except Cancelled:
                    raise
                except Exception as e:
                    _log(f"Пошук треку в «{src.get('name')}»: {e!r}")
                    continue
                if hit:
                    tid = feats[hit[0]][0]
                    off = round(hit[1], 3)      # video_features слухає вже з початку використаної ділянки
                    found[str(src["id"])] = {"track": tid, "offset": off, "conf": hit[2]}
                    _log(f"У «{src.get('name')}» звучить трек №{tid} «{tracks[tid]['name']}»: "
                         f"секунда відео t = {off:+.1f} с треку, впевненість {hit[2]}")
        self.job["st_found"] = found
        if not tracks:
            self.warnings.append("Жоден трек не прочитався — змонтовано без музики.")
            self.job.pop("soundtrack", None)
        try:
            (self.out / "job.json").write_text(json.dumps(self.job, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def _sync_takes(self, _m, song_path):
        """Lip-sync: для кожного джерела шукаємо, яке місце пісні в ньому звучить.
        Якщо автор позначив ліпсінк-відео — слухаємо лише їх і з м'якшим порогом."""
        out = {}
        try:
            env = _m.song_envelope(song_path)
        except Exception as e:
            _log(f"Синхрон дублів: трек не прочитався: {e!r}")
            return out
        marked = set(self.s.get("lipsync") or [])
        auto_lip = bool(self.s.get("lip_auto")) and not marked     # «у відео є ліпсінк» — шукаємо самі
        srcs = self.job["sources"]
        lips = [x for x in srcs if x.get("name") in marked]
        todo = lips or srcs
        mu = self.job.get("music") or {}
        win = (float(mu.get("start", 0)), float(mu.get("end", 30)))
        for k, src in enumerate(todo, 1):
            self.check()
            self.report("sound", (k - 1) / max(1, len(todo)), f"Синхронізую з піснею · {k} з {len(todo)}",
                        file=src.get("name"))
            lip = src.get("name") in marked
            try:
                off, conf = _m.sync_offset(song_path, src["path"], env,
                                           span=(src_off(src), src["duration"]), check=self.check)
                if off is not None:
                    off = round(off, 3)   # слухаємо лише використану частину — зсув уже відносно її початку
            except Cancelled:
                raise
            except Exception as e:
                _log(f"Синхрон «{src['name']}»: {e!r}")
                continue
            ok = off is not None and conf >= (0.7 if lip else 1.0 if auto_lip else 1.2)
            lip = lip or (auto_lip and ok)
            covers = off is not None and (off < win[1] and off + src["duration"] > win[0])
            _log(f"Синхрон «{src['name']}»{' [ліпсінк]' if lip else ''}: зсув {off} с, впевненість {conf} → "
                 f"{'так' if ok else 'ні'}{'' if covers or not ok else ' (але поза вибраним шматком пісні)'}")
            if ok:
                out[str(src["id"])] = {"offset": off, "conf": conf, "from": round(max(0.0, off), 2),
                                       "to": round(off + src["duration"], 2), "lip": lip}
                if lip and not covers:
                    self.warnings.append(f"Ліпсінк «{src['name']}» знято на інший шматок пісні "
                                         f"({off:.0f}–{off + src['duration']:.0f} с треку) — зсунь виділення треку туди.")
        for src in lips:
            if str(src["id"]) not in out:
                self.warnings.append(f"Ліпсінк «{src['name']}»: не вдалося почути в ньому трек — він піде як "
                                     f"звичайні кадри. Перевір, що в цьому відео чути пісню.")
        if auto_lip and not out:
            self.warnings.append("Ліпсінк: у жодному відео не вдалося почути трек. Познач ліпсінк-відео вручну "
                                 "(«Текст» → «Ліпсінк-відео») — для позначених Svit слухає уважніше.")
        elif auto_lip:
            _log(f"Ліпсінк знайдено автоматично: {len(out)} відео")
        if not lips and not auto_lip:
            if out and len(out) < len(srcs):
                self.warnings.append(f"Синхрон: з піснею вирівняно {len(out)} з {len(srcs)} відео "
                                     f"(в інших не чути треку — вони підуть як звичайні кадри).")
        return out

    def resolve_mic(self):
        """Окремий мікрофон. Звук голосу може бути окремим файлом (поле «Звук з мікрофона» або трек, поставлений при
        увімкненій «Розмові» — як «Спіч.mp3» 13.12). Шукаємо кожне відео на цьому записі; знайшли — монтаж розмови йде
        за мікрофоном, а трек не вважається піснею. Не знайшли — це справді пісня/закадровий голос: як раніше."""
        import mic as _mic
        job = self.job
        _mic.MAP.clear()
        cand = job.get("mic_path") or job.get("mic_try")
        if not cand:
            return
        self.report("prepare", 0.5, "Шукаю відео на записі мікрофона")
        try:
            rep = _mic.find(cand, job["sources"], self.check, _log)
        except Cancelled:
            raise
        except Exception as e:      # noqa: BLE001
            _log(f"Мікрофон: {e!r}")
            rep = []
        good = [r for r in rep if r[3]]
        _log("Мікрофон «%s»: %s" % (Path(cand).name, "; ".join(
            "%s → %s" % (n_, ("%.3f с (достовірність %.1f)" % (o_, c_)) if ok_ else "не знайдено")
            for n_, o_, c_, ok_ in rep) or "—"))
        if good:
            job["mic"] = {"path": str(cand), "found": len(good), "of": len(rep),
                          "map": {k: {"off": round(v["off"], 4), "dur": round(v["dur"], 3)} for k, v in _mic.MAP.items()}}
            if job.get("mic_try"):          # трек виявився голосом — не пісня, не підкладка
                job["music"] = None
                job["music_info"] = None
                job["settings"]["music_on"] = False
                job["settings"]["lyrics"] = ""
                if job.get("video_length_orig"):
                    job["settings"]["video_length"] = job["video_length_orig"]
            job["settings"]["talk_smooth"] = True        # звук на таймлайн — шматками з мікрофона
            if len(good) < len(rep):
                self.warnings.append("На записі мікрофона знайшов %d з %d відео — у решти звук з камери."
                                     % (len(good), len(rep)))
            return
        if job.get("mic_try"):
            # це не голос із цих відео — значить, справжній трек: монтаж під нього, як було до 1.7.74
            orig = job.get("settings_orig") or {}
            job["settings"]["talk_mode"] = False
            for k in ("tr_on", "fx_on", "look", "cinematic", "abstract", "transcribe"):
                if k in orig:
                    job["settings"][k] = orig[k]
            if str(orig.get("lyrics") or "").strip():
                job["settings"]["transcribe"] = False
            _log("Розмовне відео: вимкнено для цього монтажу — трек не є записом голосу з цих відео, монтую під нього")
        else:
            self.warnings.append("Не знайшов відео на записі мікрофона — звук узяв з камери.")

    def find_hooks(self, job, frames):
        """Детектор зачіпки: оцінка кожного знятого кадру для першої секунди ролика."""
        try:
            import hook as _hk
            if not _hk.available():
                self.report("look", 0.99, "Завантажую детектор зачіпки")
                _hk._S.clear()
                _hk.ensure(lambda f, m: self.report("look", 0.99, m))
            frames = {sid: dedupe_frames(fr) for sid, fr in frames.items()}   # майже однакові підряд — один раз
            total = sum(len(v) for v in frames.values()) or 1
            done, hooks = 0, {}
            t0 = time.time()
            for sid, fr in frames.items():
                self.check()
                self.report("look", 0.99, "Шукаю найсильніші кадри для зачіпки · %d%%" % (100 * done // total))
                hooks[str(sid)] = _hk.score_frames(fr, self.check)
                done += len(fr)
            job["hooks"] = hooks
            best = sorted(((h[1], sid, h[0], h[2]) for sid, hs in hooks.items() for h in hs), reverse=True)[:5]
            _log("Зачіпка: оцінено кадрів %d за %.1f с%s; найсильніші: %s" % (
                done, time.time() - t0, "" if _hk.available() else " (без детектора облич — лише картинка)",
                "; ".join("джерело %s %.1f с — %d (%s)" % (b[1], b[2], b[0], b[3]) for b in best)))
        except Cancelled:
            raise
        except Exception as e:      # noqa: BLE001
            _log(f"Детектор зачіпки не спрацював: {e!r}")

    def run(self):
        _SEEN["dir"] = None      # кадри цього монтажу — у нову папку журналів
        job, s = self.job, self.s
        cfg = load_cfg()
        _log(f"Глибина роздумів Claude: {set_effort(s)}")
        self.report("prepare", 0.5, "Готуюсь до аналізу")
        self.drop_unreadable()
        n = len(job["sources"])
        self.resolve_mic()
        s = self.s = job["settings"]
        if s.get("talk_mode") and s.get("talk_broll") and Path(s["talk_broll"]).is_dir():
            self.report("prepare", 0.5, "Дивлюсь перебивки")
            job["broll"] = broll_files(s["talk_broll"], self.check)
            _log("Перебивки: %d файлів у «%s»" % (len(job["broll"]), Path(s["talk_broll"]).name))

        tr = None
        if s.get("transcribe"):
            vocab = vocab_list(s.get("vocab", ""), job.get("prompt", ""))
            if vocab:
                _log("Словник для розпізнавання: " + ", ".join(vocab))
            tr = None
            if s.get("whisper_model") == "parakeet":
                try:
                    tr = ParakeetTranscriber(s.get("language"))
                    tr.load(lambda f, m: self.report("listen", f * 0.2, m), self.check)
                except Cancelled:
                    raise
                except Exception as e:      # noqa: BLE001
                    _log(f"Parakeet не запустився — беру Whisper large-v3: {e!r}")
                    self.warnings.append("Розпізнавання Parakeet не запустилось — розпізнав Whisper. Деталі — у журналі.")
                    tr = None
            if tr is None:
                tr = Transcriber(s.get("whisper_model", "medium"), s.get("language"), vocab, talk=s.get("talk_mode"))
                ensure_model(tr.model_name, lambda f, m: self.report("listen", 0, m), self.check)
                self.report("listen", 0, "Завантажую модель розпізнавання мови")
                tr.load()

        data, done_sec, raw_words = {}, 0.0, {}
        for k, src in enumerate(job["sources"], 1):
            segs, words = [], []
            if tr:
                def lp(f, base=done_sec, dur=src["duration"], k=k, name=src["name"]):
                    self.report("listen", (base + f * dur) / self.total,
                                f"Слухаю слова · відео {k} з {n}", file=name)
                segs, words = tr.run(src["path"], lp, self.check)
                raw_words[src["id"]] = (segs, words)
                segs, words = window_words(segs, words, src)
            data[src["id"]] = {"segs": segs, "words": words, "energy": []}
            if words:
                _tblock("СЛОВА WHISPER · джерело %s «%s»" % (src["id"], src["name"]),
                        "\n".join("%.2f\t%.2f\t%s%s" % (w["start"], w["end"], w["word"],
                                                       "\t[наголос %.2f]" % w["stress"] if w.get("stress") else "")
                                  for w in words), 200000)
                st_ = [w["word"] for w in words if w.get("stress")]
                if st_:
                    _log("Наголоси голосом (джерело %s): %s" % (src["id"], ", ".join(st_[:30])))
            done_sec += src["duration"]

        if tr and s.get("talk_mode") and s.get("talk_align", True) and any(w for _, w in raw_words.values()):
            # лінійка — після розпізнавання всіх відео: модель Whisper уже не тримаємо в пам'яті (старі компи)
            try:
                tr.model = None
                import ualign as _ua
                _ua._PK.clear()
                import gc
                gc.collect()
            except Exception:
                pass
            for k, src in enumerate(job["sources"], 1):
                segs, words = raw_words.get(src["id"], ([], []))
                if not words:
                    continue
                self.report("listen", 0.99, f"Лінійка: точні межі слів · відео {k} з {n}", file=src["name"])
                try:
                    words = refine_words(src["path"], words, lambda f, m: self.report("listen", 0.99, m), self.check)
                    segs, words = window_words(phrase_segments(words) or segs, words, src)
                    data[src["id"]].update(segs=segs, words=words)
                    _tblock("СЛОВА ПІСЛЯ ЛІНІЙКИ · джерело %s" % src["id"],
                            "\n".join("%.2f\t%.2f\t%s%s" % (w["start"], w["end"], w["word"],
                                       "\t[поза текстом]" if w.get("unheard") else "") for w in words), 200000)
                except Cancelled:
                    raise
                except Exception as e:      # noqa: BLE001
                    _log(f"Лінійка не спрацювала — межі слів від розпізнавання: {e!r}")

        done_sec = 0.0
        for k, src in enumerate(job["sources"], 1):
            def sp(f, base=done_sec, dur=src["duration"], k=k, name=src["name"]):
                self.report("sound", (base + f * dur) / self.total,
                            f"Шукаю найгучніші моменти · відео {k} з {n}", file=name)
            data[src["id"]]["energy"] = audio_energy(src["path"], sp, self.check, src["duration"], src_off(src))
            done_sec += src["duration"]

        frames = {}
        if s.get("frames"):
            interval = max(FRAME_STEP_SEC, self.total / MAX_FRAMES)
            done_n = 0
            all_times = {}
            for src in job["sources"]:
                d = src["duration"]
                times, t = [], interval / 2
                while t < d:
                    times.append(t)
                    t += interval
                if d >= 2.5 and len(times) < 3:      # навіть короткий кліп — початок, середина, кінець
                    times = [round(d * f, 2) for f in (0.12, 0.5, 0.88)]
                all_times[src["id"]] = times
            total_n = sum(len(v) for v in all_times.values()) or 1
            for k, src in enumerate(job["sources"], 1):
                times = all_times[src["id"]]

                def fp(f, base=done_n, cnt=len(times), k=k, name=src["name"]):
                    self.report("look", (base + f * cnt) / total_n,
                                f"Дивлюсь кадри · відео {k} з {n}", file=name)
                frames[src["id"]] = window_frames(src["path"], times, fp, self.check, src)
                done_n += len(times)
            if frames and s.get("hook_detect", True) and not s.get("talk_mode"):
                self.find_hooks(job, frames)

        # автоконтраст: тон кожного джерела (з уже знятих кадрів або з кількох швидких)
        tone = {}
        if s.get("auto_tone", True) or s.get("match_exposure"):
            for src in job["sources"]:
                self.check()
                try:
                    jp = [j for _, j in frames.get(src["id"], [])]
                    if not jp:
                        d = src["duration"]
                        jp = [j for _, j in window_frames(src["path"], [d * f for f in (0.15, 0.35, 0.55, 0.75, 0.9)],
                                                          lambda f: None, self.check, src)]
                    t = tone_of(jp)
                except Cancelled:
                    raise
                except Exception as e:
                    _log(f"Автоконтраст для «{src['name']}» не вдався: {e!r}")
                    t = None
                if t:
                    tone[str(src["id"])] = t
            if s.get("match_exposure") and len(tone) > 1:
                tone = match_tones(tone)
                _log("Вирівнювання експозиції: ціль — спільна середина всіх відео")
            job["tone"] = tone
        if frames:
            try:
                job["vgroups"] = visual_groups(job["sources"], frames)
                if job["vgroups"]:
                    _log("Схожі джерела (той самий об'єкт/локація): %s" % visual_groups_text(job))
            except Exception as e:
                _log(f"Схожість кадрів: {e!r}")
            _log(f"Автоконтраст: {tone}")
            try:
                (Path(self.out) / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass

        if job.get("music") and not job.get("music_info"):
            import music as _m
            self.report("sound", 0.95, "Слухаю музику: темп і удари")
            mu = job["music"]
            job["music_info"] = _m.analyze(mu["path"], mu.get("start", 0), mu.get("end", 30))
            lyr = (s.get("lyrics") or "").strip()
            if (s.get("cinematic") and s.get("take_sync", True)) or (lyr and s.get("song_sync", True)) \
                    or s.get("lipsync") or s.get("lip_auto"):
                job["sync"] = self._sync_takes(_m, mu["path"])
            if not lyr and live_take(job) and s.get("song_sync", True):
                self.report("sound", 0.96, "Слухаю спів: де куплети, а де проігрaші")
                try:
                    ensure_model(s.get("whisper_model", "medium"),
                                 lambda f, m: self.report("sound", 0.96, m), self.check)
                    job["vocal_heard"] = transcribe_song(mu["path"], mu.get("start", 0), mu.get("end", 30),
                                                         s.get("whisper_model", "medium"), s.get("language"), "",
                                                         self.check)
                except Cancelled:
                    raise
                except Exception as e:
                    _log(f"Вокал треку: не вдалося розпізнати: {e!r}")
            if live_take(job):
                _log("Агент: Лайв під трек (синхронних джерел %d, шматок треку %.0f с)"
                     % (len(job.get("sync") or {}), float((job.get("music_info") or {}).get("length") or 0)))
            if lyr:
                self.report("sound", 0.96, "Слухаю спів і прив'язую слова пісні")
                try:
                    lines = lyric_lines(lyr)
                    ensure_model(s.get("whisper_model", "medium"),
                                 lambda f, m: self.report("sound", 0.96, m), self.check)
                    heard = transcribe_song(mu["path"], mu.get("start", 0), mu.get("end", 30),
                                            s.get("whisper_model", "medium"), s.get("language"),
                                            " ".join(dict.fromkeys(lines)),
                                            self.check)
                    timing, ratio = align_lyrics_segment(lines, heard, float(mu.get("start", 0)),
                                                         float(mu.get("end", 30)), bar_len(job.get("music_info")),
                                                         bool(s.get("lyrics_half", True)))
                    job["lyrics_timing"] = timing
                    job["lyrics_ratio"] = round(ratio, 2)
                    job["lyrics_heard"] = heard          # для «Оновити текст» без нового монтажу
                    job["lyrics_heard_v"] = 2            # 2 — з дослуховуванням пропущених місць
                    ms0 = float(mu.get("start", 0))
                    _log(f"Слова пісні: рядків у тексті {len(lines)}, почуто слів {len(heard)}, у вибраному шматку "
                         f"знайдено рядків {len(timing)}, точність слів {ratio:.0%}: "
                         + "; ".join(f"{ln['start'] - ms0:.1f}–{ln['end'] - ms0:.1f} с «{ln['text']}»" for ln in timing)[:1500])
                except Exception as e:
                    _log(f"Слова пісні: не вдалося прив'язати: {e!r}")
            (self.out / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")

        if job.get("soundtrack") and not job.get("st_tracks"):
            self._soundtrack_prep()

        ref_videos = []
        rlist = job.get("refs") or []
        if rlist:
            import refs as _r
            dl = self.out / "refs_dl"
            for k, rf in enumerate(rlist, 1):
                self.check()
                label = rf.get("label") or rf.get("url") or Path(rf.get("path", "")).name
                self.report("refs", (k - 1) / len(rlist), f"Вивчаю референси · {k} з {len(rlist)}", file=label)
                try:
                    path = rf.get("path")
                    if rf.get("url"):
                        self.report("refs", (k - 0.7) / len(rlist), f"Завантажую референс · {k} з {len(rlist)}",
                                    file=label)
                        path, title = _r.fetch(rf["url"], dl, log=_log)
                        label = f"{_r.platform(rf['url'])}: {title}" if title else label
                    ref_videos.append(_r.analyze(path, label, check=self.check))
                except Cancelled:
                    raise
                except Exception as e:
                    _log(f"Референс «{label}» не взято: {e!r}")
                    if rf.get("url"):
                        self.warnings.append(f"Референс «{label}» не вдалося завантажити (сайт не віддав відео) — "
                                             f"скачай його й перетягни файлом у блок референсів. Деталі в журналі.")
                    else:
                        self.warnings.append(f"Референс «{label}» не вдалося прочитати. Деталі в журналі.")
            _r.cleanup(dl)

        refs = []
        for p in job.get("screenshots", []):
            try:
                refs.append(image_bytes(Path(p).read_bytes()))
            except Exception:
                pass

        # ---- план від Claude
        import anthropic
        client = anthropic.Anthropic(api_key=cfg.get("api_key", ""))
        model = s.get("model", "claude-sonnet-5-5")
        story_usage = None
        if s.get("story_on") and any(data.get(x["id"], {}).get("segs") for x in job["sources"]):
            self.report("plan", 0.01, "Розбираю сенс розмов і складаю сюжет")
            story, story_usage = story_pass(client, model, job, data, self.check,
                                            lambda f: self.report("plan", 0.01, "Розбираю сенс розмов і складаю сюжет"))
            if story:
                job["story"] = story
                try:
                    (self.out / "story.json").write_text(json.dumps(story, ensure_ascii=False, indent=1), encoding="utf-8")
                except Exception:
                    pass
            else:
                self.warnings.append("Сюжет за змістом не вдалося скласти — змонтовано звичайним способом.")
        elif s.get("story_on"):
            self.warnings.append("Сюжет: у матеріалі не знайдено мови — змонтовано звичайним способом.")
        self.report("plan", 0.02, "Рахую точну ціну")
        content, seg_window, frame_step = None, 0, 1
        for _ in range(6):
            self.check()
            content = build_content(job, data, frames, refs, seg_window, frame_step, ref_videos)
            try:
                tin = client.messages.count_tokens(
                    model=model, system=SYSTEM_PROMPT,
                    messages=[{"role": "user", "content": content}]).input_tokens
            except Exception:
                tin = None
                break
            if tin <= CONTEXT_LIMIT:
                break
            seg_window = 20 if not seg_window else seg_window * 2
            frame_step *= 2
        if _DEDUP["in"]:
            _log(f"Кадри для Claude: {_DEDUP['out']} з {_DEDUP['in']} (майже однакові підряд не надсилаю)")
        est_out = 800 + 900 * 5 + think_est(s)   # сам план + роздуми моделі
        if tin:
            self.report("plan", 0.05, "Монтую",
                        tokens_in=tin, cost_estimate=price_of(model, tin, est_out))
        messages = [{"role": "user", "content": with_cache(content)}]
        plan, text, usage = ask_plan(client, model, messages, self.check,
                                     lambda f, c, m: self.report("plan", f, m, cost_live=c),
                                     tin or 0, self.out)
        try:
            want = int(str(s.get("num_videos") or "").strip())
        except ValueError:
            want = 0
        have = len(plan.get("videos") or [])
        if want and have < want:
            # Claude зробив менше роликів, ніж просили — допрошуємо решту (матеріал у кеші, тож дешево)
            _log(f"Claude дав {have} відео з {want} — прошу решту")
            more_msgs = messages + [{"role": "assistant", "content": text},
                                    {"role": "user", "content":
                                     f"Потрібно рівно {want} відео, а ти зробив {have}. Зроби ще {want - have} "
                                     f"НОВИХ відео з іншими моментами (не повторюй уже взяті) за тими самими правилами. "
                                     f"Поверни ТІЛЬКИ JSON з новими відео: {{\"notes\": \"...\", \"videos\": [...]}}"}]
            try:
                extra, _t, u2 = ask_plan(client, model, more_msgs, self.check,
                                         lambda f, c, m: self.report("plan", 0.7 + 0.29 * f, f"Монтую ще {want - have} відео"),
                                         tin or 0, self.out, f"Монтую ще {want - have} відео")
                plan["videos"] = (plan.get("videos") or []) + (extra.get("videos") or [])[:want - have]
                usage = Usage(usage, u2)
            except Cancelled:
                raise
            except Exception as e:
                _log(f"Не вдалося дозамовити відео: {e!r}")
                self.warnings.append(f"Claude зробив {have} відео замість {want}.")
        mus_i = job.get("music_info")
        if mus_i and plan.get("videos"):
            total = len(mus_i["grid"]) - 1
            short = [(i, plan_beats(v)) for i, v in enumerate(plan["videos"])]
            short = [(i, got) for i, got in short if got < total * 0.92]
            if short:
                # Claude «втомився» і не дописав ролик до кінця пісні — просимо продовження (матеріал у кеші)
                spb = (mus_i["grid"][-1] - mus_i["grid"][0]) / max(1, total)
                lines = [f"- відео {i + 1} «{plan['videos'][i].get('title', '')}»: є {got} з {total} ударів, "
                         f"бракує {total - got} (≈{(total - got) * spb:.0f} с, від {got * spb:.0f} с пісні до кінця)"
                         for i, got in short]
                _log("План коротший за пісню: " + "; ".join(f"відео {i + 1}: {got}/{total}" for i, got in short))
                cont_msgs = messages + [{"role": "assistant", "content": text},
                                        {"role": "user", "content":
                                         "Ти не дописав ролики до кінця пісні:\n" + "\n".join(lines) +
                                         "\nДопиши ПРОДОВЖЕННЯ кожного з них — тільки нові шматки з того удару, де "
                                         "зупинився, до кінця пісні. Той самий темп і енергія, що й на початку "
                                         "(кінець пісні не менш важливий — фінальні приспіви й кульмінація), "
                                         "ліпсінк-дублі на свої рядки, нові моменти без повторів уже взятих. "
                                         "Сума beats у продовженні = кількості ударів, яких бракує. "
                                         "Поверни ТІЛЬКИ JSON: {\"videos\": [{\"index\": номер відео, "
                                         "\"segments\": [...]}]}"}]
                try:
                    cont, _t, u3 = ask_plan(client, model, cont_msgs, self.check,
                                            lambda f, c, m: self.report("plan", 0.8 + 0.19 * f, "Монтую кінець пісні"),
                                            tin or 0, self.out, "Монтую кінець пісні")
                    usage = Usage(usage, u3)
                    for cv in cont.get("videos") or []:
                        try:
                            idx = int(cv.get("index")) - 1
                        except (TypeError, ValueError):
                            continue
                        if 0 <= idx < len(plan["videos"]) and cv.get("segments"):
                            plan["videos"][idx]["segments"] = list(plan["videos"][idx].get("segments") or []) \
                                + list(cv["segments"])
                    _log("Після продовження: " + "; ".join(
                        f"відео {i + 1}: {plan_beats(v)}/{total}" for i, v in enumerate(plan["videos"])))
                    text = json.dumps(plan, ensure_ascii=False)
                except Cancelled:
                    raise
                except Exception as e:
                    _log(f"Не вдалося дописати кінець: {e!r} — добиваю автоматично")
        if story_usage is not None:
            usage = Usage(usage, story_usage)
        self.cost = usage_cost(model, usage)
        month_total = add_spend(self.cost)

        save_state(self.out, data, [{"role": "user", "content": content},
                                    {"role": "assistant", "content": text}])
        result = finalize(job, data, text, self.out, 1, plan)
        if self.warnings:
            result["notes"] = (" ".join(self.warnings) + " " + (result.get("notes") or "")).strip()
        result.update({"cost": round(self.cost, 4), "month_total": month_total,
                       "tokens_in": usage.input_tokens, "tokens_out": usage.output_tokens})
        (self.out / "plan.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                            encoding="utf-8")
        return result

# ======================================================================= спільне: запит, кеш, результат

EDIT_PROMPT = """ПРАВКИ ВІД АВТОРА:
{edit}

ПОТОЧНИЙ ПЛАН (час на таймлайні ролика → що взято з джерела):
{plan}

Внеси правки. Усе, про що автор не просив, залиш як було (включно з полем look кожного відео).
Поверни ПОВНИЙ оновлений план у тому самому JSON-форматі (усі відео й шматки)."""

RANGE_PROMPT = """ПРАВКА ДІЛЯНКИ ВІД АВТОРА:
{edit}

Відео №{vnum} «{title}». Автор виділив ділянку {t0:.1f}–{t1:.1f} с на таймлайні ролика
({span:.1f} с{beats_note}). Поточні шматки цього відео:
{plan}

Заміни ТІЛЬКИ цю ділянку новими шматками. Решта ролика не змінюється.
Не бери моменти, які вже є в ролику. Поверни ТІЛЬКИ JSON:
{{"segments": [[1, 0.0, {len_field}, "close", 1.0, 1.04, 0, 0, [], ""]], "notes": "що змінив"}}
(шматки — компактні масиви [source, start, {len_name}, shot, zoom, zoom_end, pan_x, pan_y, fx, tr])
Дотримуйся граматики монтажу: нова ділянка має стикуватися з сусідніми планами (інша крупність на стиках)."""


def plan_text(videos, only=None):
    lines = []
    for i, v in enumerate(videos):
        if only is not None and i != only:
            continue
        lines.append(f"Відео №{i + 1} «{v['title']}»" + (f" (look: {v['look']})" if v.get("look") else "") + ":")
        pos = 0.0
        for k, sg in enumerate(v["segments"], 1):
            d = sg["end"] - sg["start"]
            if sg.get("mcue"):
                c = sg["mcue"]
                lines.append(f"  ♪ {{\"music\": {c['track']}, \"from\": {c.get('from', 0)}}}")
            z = (f"перехід {sg['tr']}, " if sg.get("tr") else "") + (f"{sg['shot']}, " if sg.get("shot") else "") + f"zoom {sg.get('zoom', 1.0):.2f}" + (f"→{sg['zoom_end']:.2f}" if sg.get("zoom_end") else "") + \
                (f", fx {'+'.join(sg['fx'])}" if sg.get("fx") else "")
            lines.append(f"  #{k} [{pos:.1f}–{pos + d:.1f}] джерело {sg['source']}, {sg['start']:.1f}–{sg['end']:.1f} с, {z}")
            pos += d
    return "\n".join(lines)


def splice(video, t0, t1, new):
    """Вставляє нові шматки замість ділянки [t0, t1] таймлайну ролика."""
    out, pos, done = [], 0.0, False
    for sg in video["segments"]:
        d = sg["end"] - sg["start"]
        a, b = pos, pos + d
        if b <= t0 + 1e-6:
            out.append(sg)
        elif a >= t1 - 1e-6:
            if not done:
                out += new
                done = True
            out.append(sg)
        else:
            if a < t0:
                out.append(dict(sg, end=round(sg["start"] + (t0 - a), 3)))
            if not done:
                out += new
                done = True
            if b > t1:
                out.append(dict(sg, start=round(sg["start"] + (t1 - a), 3)))
        pos = b
    if not done:
        out += new
    out = [x for x in out if x["end"] - x["start"] >= 0.2]
    return dict(video, segments=out, duration=round(sum(x["end"] - x["start"] for x in out), 2))


def with_cache(content):
    """Позначаємо матеріал для кешу Claude: повторні запити (правки) коштують ~10% ціни."""
    out = [dict(b) for b in content]
    if out:
        out[-1] = dict(out[-1], cache_control={"type": "ephemeral"})
    return out


def usage_cost(model, u):
    p = PRICES.get(model, PRICES["claude-sonnet-5-5"])
    tin = getattr(u, "input_tokens", 0) or 0
    cw = getattr(u, "cache_creation_input_tokens", 0) or 0
    cr = getattr(u, "cache_read_input_tokens", 0) or 0
    tout = getattr(u, "output_tokens", 0) or 0
    total_in = tin + cw + cr
    if "long_from" in p and total_in > p["long_from"]:
        pin, pout = p["in_long"], p["out_long"]
    else:
        pin, pout = p["in"], p["out"]
    return (tin * pin + cw * pin * 1.25 + cr * pin * 0.1 + tout * pout) / 1e6


# Ліміт відповіді Claude (токени). Моделі 5.5 спершу «думають», і ці роздуми теж рахуються
# в ліміт — тому запас великий, а глибину роздумів тримаємо помірною через effort.
MAX_OUT = 64000
PLAN_EFFORT = "medium"   # «Ретельніше думати»: розумно, але без роздумів на всі 64K
RETRY_EFFORT = "low"     # повтор: майже без роздумів, одразу план
THINK_EST = 12000        # орієнтовні роздуми на effort=medium — для оцінки ціни
THINK_EST_LOW = 4000     # роздуми на effort=low (типовий режим — роздуми були ~половиною ціни монтажу)
_EFFORT = [PLAN_EFFORT]


def set_effort(settings):
    """Глибина роздумів Claude для цього запуску: типово low (дешевше), «Ретельніше думати» — medium."""
    _EFFORT[0] = "medium" if (settings or {}).get("think_deep") else "low"
    return _EFFORT[0]


def think_est(settings=None):
    return THINK_EST if (settings or {}).get("think_deep") else THINK_EST_LOW
PLAN_PHASES = ["переглядаю матеріал", "обираю найкращі моменти", "вибудовую ритм і структуру",
               "розставляю склейки"]


class Usage:
    """Сума витрат кількох запитів (основний + повторний)."""
    def __init__(self, *us):
        for k in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            setattr(self, k, sum((getattr(u, k, 0) or 0) for u in us if u is not None))


def ask_claude(client, model, messages, check, on_progress, tin_hint=0, label="Монтую", effort=None):
    """Потокова відповідь Claude. Прогрес рухається і за часом (поки Claude «думає» над великим
    матеріалом і ще нічого не пише), і за кількістю написаного. Повертає (текст, usage, stop_reason)."""
    import threading
    effort = effort or _EFFORT[0]
    state = {"text": "", "t0": time.time(), "done": False}
    # скільки чекати першого слова: залежить від розміру матеріалу
    wait = 6 + (tin_hint or 20000) / 9000.0

    def frac_now():
        el = time.time() - state["t0"]
        out_tokens = len(state["text"]) // 3
        f_time = 0.55 * (1 - math.exp(-el / max(8.0, wait * 1.6)))
        f_tok = 0.12 + 0.83 * (1 - math.exp(-out_tokens / 3500.0)) if out_tokens else 0
        return min(0.97, max(f_time, f_tok)), out_tokens

    def msg_now():
        n = len(re.findall(r'\[\s*\d+\s*,\s*-?[\d.]+\s*,', state["text"])) or state["text"].count('"source"')
        if n:
            return f"{label} · склейок: {n}"
        el = time.time() - state["t0"]
        return f"{label} · {PLAN_PHASES[min(len(PLAN_PHASES) - 1, int(el / max(4.0, wait / 2)))]}"

    def tick():
        while not state["done"]:
            f, ot = frac_now()
            try:
                on_progress(f, price_of(model, tin_hint, ot), msg_now())
            except Exception:
                pass
            time.sleep(0.7)
    th = threading.Thread(target=tick, daemon=True)
    th.start()
    try:                        # детальний журнал: що саме пішло до Claude (текст як є, картинки — лише кількість)
        parts = []
        for mi, m in enumerate(messages):
            cont = m.get("content")
            if isinstance(cont, str):
                parts.append("[%s] %s" % (m.get("role"), cont))
                continue
            imgs = 0
            for c in cont or []:
                if c.get("type") == "text":
                    parts.append("[%s] %s" % (m.get("role"), c.get("text", "")))
                elif c.get("type") == "image":
                    imgs += 1
            parts.append("[%s] картинок: %d" % (m.get("role"), imgs))
        _tblock("ЗАПИТ ДО CLAUDE · %s · effort=%s · %s" % (label, effort, model), "\n".join(parts), 120000)
    except Exception as e:
        _log("Журнал запиту не записався: %r" % e)
    try:
        # extra_body — щоб працювало з будь-якою версією бібліотеки anthropic
        with client.messages.stream(model=model, max_tokens=MAX_OUT, system=SYSTEM_PROMPT,
                                    messages=messages,
                                    extra_body={"output_config": {"effort": effort}}) as stream:
            for chunk in stream.text_stream:
                check()
                state["text"] += chunk
            final = stream.get_final_message()
    finally:
        state["done"] = True
    stop = getattr(final, "stop_reason", None)
    _tblock("ВІДПОВІДЬ CLAUDE · %s" % label, state["text"], 120000)
    _log(f"Claude відповів (effort={effort}): {len(state['text'])} символів, stop_reason={stop}, "
         f"usage={getattr(final, 'usage', None)}")
    return state["text"], final.usage, stop


def ask_plan(client, model, messages, check, on_progress, tin_hint=0, out_dir=None, label="Монтую",
             need="videos"):
    """ask_claude + надійний розбір JSON: обрізана відповідь лагодиться, порожня — один повторний запит.
    Повертає (dict, текст, usage)."""
    text, usage, stop = ask_claude(client, model, messages, check, on_progress, tin_hint, label)
    _save_raw(out_dir, text, 1)
    obj = try_parse(text, need)
    if obj is not None:
        if stop == "max_tokens":
            obj["notes"] = ("План вийшов задовгим і обрізався — частину останніх шматків прибрано. "
                            + str(obj.get("notes") or "")).strip()
        return obj, text, usage
    _log("JSON не розібрано — прошу Claude повторити тільки JSON, з меншими роздумами")
    hint = ("Поверни ТІЛЬКИ валідний JSON у потрібному форматі, без пояснень. Довго не обмірковуй — "
            "одразу пиши план. Будь лаконічним: короткі notes, why і caption, без зайвих пробілів.")
    if text.strip():
        retry = messages + [{"role": "assistant", "content": text.strip()},
                            {"role": "user", "content": "Твоя відповідь обірвалась або не містить коректного JSON. "
                             + hint}]
    else:
        # порожня відповідь (усе пішло на роздуми) — повторюємо той самий запит з підказкою
        retry = [dict(m) for m in messages]
        last = retry[-1]
        if isinstance(last.get("content"), str):
            last["content"] = last["content"] + "\n\n" + hint
        else:
            last["content"] = list(last["content"]) + [{"type": "text", "text": hint}]
    text2, usage2, stop2 = ask_claude(client, model, retry, check,
                                      lambda f, c, m: on_progress(0.6 + 0.37 * f, c, f"{label} · ще раз"),
                                      tin_hint, label, effort=RETRY_EFFORT)
    _save_raw(out_dir, text2, 2)
    usage = Usage(usage, usage2)
    obj = try_parse(text2, need)
    if obj is None:
        raise RuntimeError("Claude двічі не повернув план (відповідь порожня або обірвана). "
                           "Спробуй ще раз, зменш кількість відео або матеріалу. Деталі в журналі.")
    return obj, text2, usage


def _save_raw(out_dir, text, n):
    if out_dir:
        try:
            (Path(out_dir) / f"claude_raw_{int(time.time())}_{n}.txt").write_text(text, encoding="utf-8")
        except Exception:
            pass


def save_state(out, data, history):
    out = Path(out)
    (out / "data.json").write_text(json.dumps({str(k): v for k, v in data.items()}, ensure_ascii=False),
                                   encoding="utf-8")
    (out / "history.json").write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")


def load_state(out):
    out = Path(out)
    data = {int(k): v for k, v in json.loads((out / "data.json").read_text(encoding="utf-8")).items()}
    history = json.loads((out / "history.json").read_text(encoding="utf-8"))
    return data, history


def _strip_fences(text):
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```\s*$", "", t)
    return t


def repair_json(text):
    """Лагодить обрізаний JSON: відрізає незакінчений хвіст і закриває дужки.
    Пробує точки після кожного закритого об'єкта/масиву, від останньої до першої."""
    i = text.find("{")
    if i < 0:
        return None
    t = text[i:]
    stack, cuts, in_str, esc = [], [], False, False
    for k, ch in enumerate(t):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack:
                break
            stack.pop()
            cuts.append((k + 1, "".join(reversed(stack))))
            if not stack:
                break
    for pos, closers in reversed(cuts[-400:]):
        cand = t[:pos].rstrip().rstrip(",") + closers
        try:
            return json.loads(cand)
        except Exception:
            continue
    return None


def try_parse(text, need="videos"):
    t = _strip_fences(text or "")
    cands = []
    m = re.search(r"\{.*\}", t, re.S)
    if m:
        cands.append(m.group(0))
    for c in cands:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict) and need in obj:
                return obj
        except Exception:
            pass
    obj = repair_json(t)
    if isinstance(obj, dict) and obj.get(need):
        # прибираємо порожні/обрізані відео
        if need == "videos":
            obj["videos"] = [v for v in obj["videos"] if isinstance(v, dict) and v.get("segments")]
            if not obj["videos"]:
                return None
        _log("JSON був обрізаний — відновив частину плану")
        return obj
    return None


def parse_json(text, need="videos"):
    obj = try_parse(text, need)
    if obj is None:
        raise RuntimeError("Claude не повернув план. Спробуй ще раз або уточни запит.")
    return obj


def talk_bed(job, videos, out, version):
    """Музика під розмову (поле «Музика під голос»): тихо під словами, трохи голосніше в паузах, по колу, якщо
    коротка, і тиша ~1 с перед найсильнішою фразою (Claude позначає шматок полем music_drop). Трек — на A2."""
    s = job.get("settings", {})
    bed = str(s.get("talk_bed") or "")
    if not (s.get("talk_mode") and bed and Path(bed).exists()):
        return
    import music as _m
    vol = float(s.get("talk_bed_vol", 35) or 35)
    duck = -34.0 + 0.24 * vol             # 35 → −25.6 дБ під голосом; 100 → −10 дБ
    for i, v in enumerate(videos, 1):
        t, spans, starts = 0.0, [], []
        for x in v["segments"]:
            d = x["end"] - x["start"]
            starts.append(t)
            spans.append((t, t + d))
            t += d
        drops = []
        k = v.get("music_drop")
        try:
            k = int(k)
            if 2 <= k <= len(starts):
                drops.append((max(0.0, starts[k - 1] - 0.9), starts[k - 1]))
        except (TypeError, ValueError):
            pass
        try:
            p = Path(out) / f"talkbed_v{version}_{i}.wav"
            dur = _m.ducked_bed(bed, 0.0, t + 0.5, spans, p, bed_db=duck + 8, duck_db=duck, ramp=0.2,
                                drops=drops, loop_to=t + 0.5)
            v["music"] = {"path": str(p), "start": 0.0, "end": round(min(dur, t), 3), "track": 2}
            _log("Музика під голос: ролик %d, %.1f с, під словами %.0f дБ%s" % (
                i, min(dur, t), duck, (", тиша перед шматком %d" % k) if drops else ""))
        except Exception as e:      # noqa: BLE001
            _log(f"Музика під голос не вдалася: {e!r}")


def duck_music(job, videos, out, version):
    """Сюжет з голосом під музику: трек іде на другу аудіодоріжку і притихає там, де говорять."""
    s = job.get("settings", {})
    if not (job.get("music_info") and s.get("story_on") and s.get("story_voice", True)):
        return
    import music as _m
    for i, v in enumerate(videos, 1):
        mu = v.get("music")
        if not mu or not any(x.get("voice") for x in v["segments"]):
            continue
        t, spans = 0.0, []
        for x in v["segments"]:
            d = x["end"] - x["start"]
            if x.get("voice"):
                spans.append((t, t + d))
            t += d
        try:
            p = Path(out) / f"music_v{version}_{i}.wav"
            dur = _m.ducked_bed(mu["path"], mu["start"], mu["end"], spans, p)
            v["music"] = {"path": str(p), "start": 0.0, "end": round(dur, 3), "track": 2}
            v["voice"] = True
            _log(f"Голос під музикою: ролик {i}, ділянок голосу {len(spans)}, трек на A2 з приглушенням")
        except Exception as e:
            v["music"] = dict(mu, track=2)
            v["voice"] = True
            _log(f"Приглушення музики не вдалося ({e!r}) — трек на A2 без приглушення")


def _auto_cues(segs, tracks, use_all, total, shift=0):
    """Claude не позначив музику — розставляємо треки самі: рівні розділи, зміна на склейці без голосу."""
    import math
    import music as _m
    ids = list(tracks)
    if not ids or total <= 0:
        return []
    k = len(ids) if use_all else max(1, min(len(ids), math.ceil(total / 75.0)))
    k = max(1, min(k, int(total // 20) or 1))
    starts, t = [], 0.0
    for x in segs:
        starts.append((t, bool(x.get("voice"))))
        t += x["end"] - x["start"]
    cues = []
    for j in range(k):
        want = total * j / k
        if j == 0:
            at = 0.0
        else:
            near = [(abs(a - want) + (6.0 if v else 0.0), a) for a, v in starts if abs(a - want) < 15 and a > 5]
            at = min(near)[1] if near else min(starts, key=lambda z: abs(z[0] - want))[0]
        tid = ids[(j + shift) % len(ids)]
        cues.append({"at": at, "track": tid, "from": _m.snap_to_bar(0.0, tracks[tid])})
    return cues


def build_soundtrack(job, videos, out, version):
    """Саундтрек влогу: для кожного ролика збираємо одну музичну доріжку з кількох треків
    (маркери Claude + «живі» переходи, де трек звучить у самому відео) і кладемо її на A2."""
    st, tracks = job.get("soundtrack"), job.get("st_tracks")
    if not (st and tracks):
        return
    import music as _m
    found = job.get("st_found") or {}
    use_all = bool(st.get("use_all"))
    try:
        for i, v in enumerate(videos, 1):
            t, cues, spans, live = 0.0, [], [], 0
            for x in v["segments"]:
                d = x["end"] - x["start"]
                c = x.get("mcue")
                if c:
                    tid = str(c.get("track"))
                    if tid == "0":
                        cues.append({"at": t, "track": None, "src": "claude"})
                    elif tid in tracks:
                        cues.append({"at": t, "track": tid, "from": _m.snap_to_bar(_f(c.get("from")), tracks[tid]),
                                     "src": "claude"})
                f = found.get(str(x["source"]))
                if f and f["track"] in tracks and d >= 2.5:
                    song_t = x["start"] + f["offset"]
                    if 0 <= song_t <= tracks[f["track"]]["duration"] - 3:
                        last = cues[-1] if cues else None
                        cont = last and last.get("track") == f["track"] and last.get("live") and \
                            abs(last["from"] + (t - last["at"]) - song_t) < 0.3
                        if not cont:
                            cues = [q for q in cues if abs(q["at"] - t) > 0.01]
                            cues.append({"at": t, "track": f["track"], "from": round(song_t, 3), "xfade": 1.6,
                                         "live": True, "src": "live"})
                            live += 1
                if x.get("voice"):
                    spans.append((t, t + d))
                t += d
            total = t
            if not any(q["src"] == "claude" for q in cues):
                auto = _auto_cues(v["segments"], tracks, use_all, total, shift=i - 1)
                livets = [q["at"] for q in cues]
                cues += [q for q in auto if all(abs(q["at"] - lt) > 8 for lt in livets)]
                _log(f"Саундтрек, ролик {i}: Claude не позначив музику — розставив {len(auto)} трек(и) сам")
            cues.sort(key=lambda q: q["at"])
            p = Path(out) / f"soundtrack_v{version}_{i}.wav"
            played = _m.soundtrack_bed(tracks, cues, total, spans, p)
            if not played:
                v.pop("music", None)
                continue
            v["music"] = {"path": str(p), "start": 0.0, "end": round(total, 3), "track": 2}
            v["voice"] = True
            v["soundtrack"] = [{"at": a, "track": tid, "name": tracks[tid]["name"], "from": frm, "to": b}
                               for a, tid, frm, b in played]
            _log(f"Саундтрек, ролик {i} ({total:.0f} с): " + "; ".join(
                f"{_mmss(a)} №{tid} «{tracks[tid]['name']}» з {_mmss(frm)}" for a, tid, frm, b in played)
                + f"; живих переходів {live}; голос на {len(spans)} ділянках")
    finally:
        _m.clear_cache()


def finalize(job, data, text, out, version, plan=None):
    plan = plan if plan is not None else parse_json(text)
    videos = clean_plan(plan, job, data)
    duck_music(job, videos, out, version)
    talk_bed(job, videos, out, version)
    build_soundtrack(job, videos, out, version)
    if not videos:
        raise RuntimeError("Claude не зміг скласти план: " + str(plan.get("notes", "")))
    try:                     # поворот джерел пам'ятаємо для наступних правок
        (Path(out) / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return finalize_videos(job, data, videos, plan.get("notes", ""), out, version)


def retext(job_dir, st, check=lambda: None, report=lambda f, m: None):
    """«Оновити текст» без Claude і без нового монтажу: ще раз прив'язує слова пісні (з поточного поля «Слова
    пісні») до вже почутого співу і заново робить титри з поточним стилем. Повертає результат як після монтажу."""
    job_dir = Path(job_dir)
    job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    cur = json.loads((job_dir / "current_plan.json").read_text(encoding="utf-8"))
    try:
        data, _h = load_state(job_dir)
    except Exception:
        data = {}
    mu = job.get("music_info") or job.get("music")
    s = job["settings"]
    if not mu:
        # монтаж без пісні (розмова, субтитри): лише новий вигляд тексту — шрифт, колір, розмір, позиція, анімація
        for k in ("text_mode", "text_style", "text_dyn_color", "lyrics_upper", "talk_accent", "subtitles"):
            if k in st:
                s[k] = st[k]
        if not s.get("subtitles") and not s.get("text_style"):
            raise RuntimeError("У цьому монтажі немає тексту.")
        s["subtitles"] = True
        job["_no_voice"] = True                 # звук не перераховуємо — змінюється лише текст
        if s.get("talk_mode"):                  # ті самі паразити й фальстарти, що й у монтажі, — не в титри
            for d_ in data.values():
                if d_.get("words"):
                    mark_fillers(d_["words"])
                    mark_restarts(d_["words"])
        report(0.5, "Малюю текст з новим стилем")
        videos = cur["videos"]
        for v in videos:
            v.pop("text", None)
            v.pop("srt", None)
            v.pop("emoji", None)
            v.pop("hook", None)
        res = finalize_videos(job, data, videos, cur.get("notes", ""), job_dir, cur.get("version", 1))
        res["lyrics_found"] = sum(len(v.get("text") or []) for v in res.get("videos", [])) or len(res.get("text_all") or [])
        return res
    for k in ("lyrics", "lyrics_upper", "lyrics_half", "lyrics_punch", "text_dyn_color", "text_mode", "text_style", "language", "whisper_model"):
        if k in st:
            s[k] = st[k]
    lyr = (s.get("lyrics") or "").strip()
    if not lyr:
        raise RuntimeError("Поле «Слова пісні» порожнє.")
    lines = lyric_lines(lyr)
    heard = job.get("lyrics_heard") if job.get("lyrics_heard_v") == 2 else None
    if not heard:
        report(0.1, "Слухаю спів (на компі, безкоштовно)")
        ensure_model(s.get("whisper_model", "medium"), lambda f, m: report(0.1, m), check)
        heard = transcribe_song(mu["path"], mu.get("start", 0), mu.get("end", 30), s.get("whisper_model", "medium"),
                                s.get("language"), " ".join(dict.fromkeys(lines)), check)
        job["lyrics_heard"], job["lyrics_heard_v"] = heard, 2
    report(0.6, "Прив'язую рядки")
    ms0, me0 = float(mu.get("start", 0)), float(mu.get("end", 30))
    timing, ratio = align_lyrics_segment(lines, heard, ms0, me0, bar_len(job.get("music_info")),
                                         bool(s.get("lyrics_half", True)))
    job["lyrics_timing"], job["lyrics_ratio"] = timing, round(ratio, 2)
    _log(f"Оновити текст: рядків у тексті {len(lines)}, почуто слів {len(heard)}, знайдено рядків {len(timing)}: "
         + "; ".join(f"{ln['start'] - ms0:.1f}–{ln['end'] - ms0:.1f} с «{ln['text']}»" for ln in timing)[:1500])
    (job_dir / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    videos = cur["videos"]
    for v in videos:
        v.pop("text", None)
        v.pop("srt", None)
    res = finalize_videos(job, data, videos, cur.get("notes", ""), job_dir, cur.get("version", 1))
    res["lyrics_found"] = len(timing)
    return res


def finalize_videos(job, data, videos, notes, out, version):
    s = job["settings"]
    out = Path(out)
    tag = "" if version == 1 else f"_v{version}"
    srt_all = None
    text_all = None
    emoji_all = None
    if s.get("talk_mode") and s.get("talk_smooth", True) and not job.get("music_info") and not job.get("_no_voice"):
        try:
            voice_pieces(job, videos, out)
        except Exception as e:      # noqa: BLE001
            _log(f"М'які склейки звуку не вийшли — звук з кліпів: {e!r}")
    if any(sg.get("mute") for v in videos for sg in v["segments"]):
        bw = out / "svit_bleep.wav"
        try:
            write_bleep(bw)
            for v in videos:
                for sg in v["segments"]:
                    if sg.get("mute"):
                        sg["bleep_wav"] = str(bw)
        except Exception as e:      # noqa: BLE001
            _log(f"Звук «пі-ік» не створився: {e!r}")

    def _emoji_items(lines, style, W, H, d):
        try:
            import textfx
            r = textfx.render_emojis(lines, style, W, H, d)
            if r:
                _log("Емодзі в субтитрах: %d" % len(r))
            return r or None
        except Exception as e:      # noqa: BLE001
            _log(f"Емодзі не намалювались: {e!r}")
            return None
    lt = job.get("lyrics_timing")
    up = bool(s.get("lyrics_upper", False))
    # шматки тексту для кожного ролика: слова пісні (з музикою) або розпізнана мова (без музики)
    per_video = None
    if lt and job.get("music_info") and s.get("lyrics_punch", True):
        try:
            lt = punch_timing(lt, job.get("lyrics_heard"), job.get("lyric_accents"), s.get("lyrics", ""))
        except Exception as e:      # noqa: BLE001
            _log(f"Сильні слова: {e!r}")
    if lt and job.get("music_info"):
        ms = float(job["music_info"].get("start", 0))
        per_video = lambda v, off: lyric_chunks(lt, ms, off, v["duration"])
    elif s.get("subtitles") and s.get("transcribe") and not job.get("music_info"):
        _acc = job.get("talk_accents") if s.get("talk_mode") and s.get("talk_accent", True) else None
        if s.get("talk_mode") and s.get("talk_accent", True) and not _acc:
            _acc = [str(w["word"]).strip(" ,.!?…") for d_ in data.values() for w in d_.get("words") or []
                    if w.get("stress", 0) >= 0.3][:8] or None
            if _acc:
                _log("Акценти — за наголосами голосу: " + ", ".join(_acc))
        _emo = job.get("talk_emoji") if _acc and s.get("talk_emoji", True) else None
        _msk = bool(s.get("talk_mode") and s.get("talk_bleep"))
        per_video = lambda v, off: caption_chunks(v["segments"], data, off, accents=_acc, emoji=_emo, mask=_msk)
    if per_video:
        svit_text = s.get("text_mode", "svit") in ("svit", "img")
        style = dict(s.get("text_style") or {})
        style["as_image"] = s.get("text_mode") == "img"
        style["dyn_color"] = bool(s.get("text_dyn_color"))
        style["upper"] = up or bool(style.get("upper"))
        res = ""
        try:
            res = next((src.get("resolution", "") for src in job.get("sources", []) if src.get("resolution")), "")
        except Exception:
            pass
        W, H = (0, 0)
        if svit_text:
            import textfx
            W, H = textfx.canvas_size(s.get("format", "9:16"), res)
            if s.get("res") == "4k" and s.get("format") in textfx.SIZES:
                W, H = W * 2, H * 2

        def as_lines(chunks):
            return [dict({"start": c[0]["start"], "end": c[-1]["end"], "text": " ".join(w["word"] for w in c)},
                         **{k: True for k in ("punch", "accent") if c[0].get(k)},
                         **({"color": c[0]["color"]} if c[0].get("color") else {}),
                         **({"emoji": c[0]["emoji"]} if c[0].get("emoji") else {})) for c in chunks]
        if svit_text and style.get("dyn_color"):
            _pv, _dc = per_video, {}

            def per_video(v, off):
                ch = _pv(v, off)
                try:
                    return dyn_text_colors(job, v, ch, off, style, W, H, _dc)
                except Exception as e:      # noqa: BLE001
                    _log(f"Динамічний колір: {e!r}")
                    return ch
        if s["layout"] == "one":
            offset, lists = 0.0, []
            for v in videos:
                lists.append(per_video(v, offset))
                offset += v["duration"] + VIDEO_GAP
            if svit_text:
                try:
                    text_all = textfx.render_items([x for cl in lists for x in as_lines(cl)], style, W, H,
                                                   out / f"text{tag}")
                    emoji_all = _emoji_items([x for cl in lists for x in as_lines(cl)], style, W, H, out / f"emoji{tag}")
                    if text_all and text_all[0].get("tp"):   # запасні субтитри, якщо Text+ у Media Pool немає
                        p = out / f"subtitles_all{tag}.srt"
                        if write_srt(p, [strip_marks(c) for c in lists], style.get("upper", False)):
                            text_all[0]["srt"] = str(p)
                except Exception as e:
                    _log(f"Svit-текст не намалювався: {e!r} — ставлю звичайні субтитри")
                    svit_text = False
            if not svit_text:
                p = out / f"subtitles_all{tag}.srt"
                srt_all = str(p) if write_srt(p, [strip_marks(c) for c in lists], up or not lt) else None
        else:
            for i, v in enumerate(videos, 1):
                chunks = per_video(v, 0.0)
                done = False
                if svit_text:
                    try:
                        v["text"] = textfx.render_items(as_lines(chunks), style, W, H, out / f"text{tag}_{i:02}")
                        v["emoji"] = _emoji_items(as_lines(chunks), style, W, H, out / f"emoji{tag}_{i:02}")
                        if v["text"] and v["text"][0].get("tp"):
                            p = out / f"subtitles_{i:02}{tag}.srt"
                            if write_srt(p, [strip_marks(chunks)], style.get("upper", False)):
                                v["text"][0]["srt"] = str(p)
                        done = True
                    except Exception as e:
                        _log(f"Svit-текст не намалювався: {e!r}")
                if not done:
                    p = out / f"subtitles_{i:02}{tag}.srt"
                    v["srt"] = str(p) if write_srt(p, [strip_marks(chunks)], up or not lt) else None
    hook_all = None
    if s.get("hook_text") and any(v.get("hook_text") for v in videos):
        try:
            import textfx
            res_ = next((src.get("resolution", "") for src in job.get("sources", []) if src.get("resolution")), "")
            HW, HH = textfx.canvas_size(s.get("format", "9:16"), res_)
            if s.get("res") == "4k" and s.get("format") in textfx.SIZES:
                HW, HH = HW * 2, HH * 2
            hst = dict(s.get("text_style") or {})
            hst.update(as_image=True, pos="center", y=None, rap=0, upper=False,
                       size=max(62.0, float(hst.get("size", 50)) * 1.25), outline=max(4, float(hst.get("outline", 0) or 0)))
            off, acc, made = 0.0, [], 0
            for i, v in enumerate(videos, 1):
                ht = v.get("hook_text")
                if ht:
                    end = min(2.8, max(1.2, v["duration"] - 0.2))
                    if s["layout"] == "one":
                        acc.append({"start": off + 0.05, "end": off + end, "text": ht})
                    else:
                        v["hook"] = textfx.render_items([{"start": 0.05, "end": end, "text": ht}], hst, HW, HH,
                                                        out / f"hook{tag}_{i:02}")
                    made += 1
                off += v["duration"] + VIDEO_GAP
            if acc:
                hook_all = textfx.render_items(acc, hst, HW, HH, out / f"hook{tag}")
            _log("Текст-зачіпка: " + " | ".join("«%s»" % v["hook_text"] for v in videos if v.get("hook_text")))
        except Exception as e:      # noqa: BLE001
            _log(f"Текст-зачіпка не намалювалась: {e!r}")
    posts = [f"=== {i}. {v['title']} ({v['duration']:.0f} с)"
             + (f" · оцінка {v['score']}/99" if "score" in v else "") + f" ===\n{v.get('why', '')}\n"
             + (f"Оцінка: {v.get('score_why', '')}\n" if v.get("score_why") else "") + "\n"
             f"{v.get('caption', '')}\n{' '.join(v.get('hashtags', []))}\n" for i, v in enumerate(videos, 1)]
    if notes:
        posts.insert(0, f"Коментар монтажера: {notes}\n")
    cap = out / f"captions{tag}.txt"
    cap.write_text("\n".join(posts), encoding="utf-8")
    (out / "current_plan.json").write_text(json.dumps({"notes": notes, "videos": videos, "version": version},
                                                      ensure_ascii=False), encoding="utf-8")
    return {"notes": notes, "videos": videos, "srt_all": srt_all, "text_all": text_all, "emoji_all": emoji_all,
            "hook_all": hook_all,
            "text_anim": {k: (s.get("text_style") or {}).get(k, d) for k, d in
                          (("anim", "fade"), ("anim_strength", 50), ("anim_smooth", 50), ("text_fx", "none"),
                           ("text_fx_k", 60))},
            "captions": str(cap), "version": version,
            "tone": job.get("tone") or {}}


def estimate_edit(job_dir, span, full):
    """Скільки приблизно коштує правка (з урахуванням кешу матеріалу)."""
    job_dir = Path(job_dir)
    try:
        job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        res = json.loads((job_dir / "plan.json").read_text(encoding="utf-8"))
        cur = json.loads((job_dir / "current_plan.json").read_text(encoding="utf-8"))
    except Exception:
        return {"cost": 0}
    model = job["settings"].get("model", "claude-sonnet-5-5")
    p = PRICES.get(model, PRICES["claude-sonnet-5-5"])
    tin = res.get("tokens_in", 20000)
    nseg = sum(len(v["segments"]) for v in cur["videos"])
    plan_tok = 40 * nseg + 400
    tout = (300 + 70 * nseg) if full else (150 + int(span / SEG_LEN.get(job["settings"].get("pace", "normal"), 4.5) + 1) * 70)
    tout += think_est(job["settings"]) // 2   # правка — менше роздумів, ніж повний монтаж
    cached = (tin * p["in"] * 0.1 + plan_tok * p["in"] + tout * p["out"]) / 1e6
    fresh = (tin * p["in"] * 1.25 + plan_tok * p["in"] + tout * p["out"]) / 1e6
    return {"cost": cached, "cost_nocache": fresh}


def revise(job_dir, edit_text, progress, cancel_event, rng=None):
    """Правка готового монтажу. Матеріал іде з кешу (~10% ціни). rng = {"video", "start", "end"} — лише ділянка."""
    import anthropic
    job_dir = Path(job_dir)
    job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    data, history = load_state(job_dir)
    cur = json.loads((job_dir / "current_plan.json").read_text(encoding="utf-8"))
    videos = cur["videos"]
    cfg = load_cfg()
    model = job["settings"].get("model", "claude-sonnet-5-5")
    set_effort(job["settings"])
    client = anthropic.Anthropic(api_key=cfg.get("api_key", ""))

    def check():
        if cancel_event.is_set():
            raise Cancelled()
    version = int(cur.get("version", 1)) + 1
    mus = job.get("music_info")

    if rng:
        vi = max(0, min(len(videos) - 1, int(rng.get("video", 0))))
        v = videos[vi]
        t0, t1 = max(0.0, float(rng["start"])), min(v["duration"], float(rng["end"]))
        b0 = b1 = None
        if mus:
            g = mus["grid"]
            b0 = min(range(len(g)), key=lambda i: abs(g[i] - t0))
            b1 = min(range(len(g)), key=lambda i: abs(g[i] - t1))
            b1 = max(b1, b0 + 1)
            t0, t1 = g[b0], g[b1]
        prompt = RANGE_PROMPT.format(
            edit=edit_text.strip() or "Зроби цю ділянку цікавішою: інші моменти, кращий ритм.",
            vnum=vi + 1, title=v["title"], t0=t0, t1=t1, span=t1 - t0,
            beats_note=(f", рівно {b1 - b0} ударів музики — сума beats = {b1 - b0}" if mus else ""),
            plan=plan_text(videos, vi), len_field=('2' if mus else '0.0'), len_name=('beats' if mus else 'end'))
    else:
        prompt = EDIT_PROMPT.format(edit=edit_text.strip(), plan=plan_text(videos))

    progress("plan", 0.1, "Вношу правки", {})
    msgs = [{"role": "user", "content": with_cache(history[0]["content"]) + [{"type": "text", "text": prompt}]}]
    data_obj, text, usage = ask_plan(client, model, msgs, check,
                                     lambda f, c, m: progress("plan", 0.1 + f * 0.75, m, {"cost_live": c}),
                                     0, job_dir, "Вношу правки", need="segments" if rng else "videos")
    cost = usage_cost(model, usage)
    month_total = add_spend(cost)

    if rng:
        used = {}
        for i, other in enumerate(videos):
            pos = 0.0
            for sg in other["segments"]:
                d = sg["end"] - sg["start"]
                if not (i == vi and pos + d > t0 and pos < t1):
                    used.setdefault(sg["source"], []).append((sg["start"], sg["end"]))
                pos += d
        new = clean_segments(data_obj.get("segments", []), job, data, used,
                             beat_from=b0 or 0, beat_to=b1) if mus else \
            clean_segments(data_obj.get("segments", []), job, data, used)
        if not mus and new:
            # підганяємо тривалість під виділену ділянку
            total, span = sum(x["end"] - x["start"] for x in new), t1 - t0
            if total > span:
                over = total - span
                last = new[-1]
                last["end"] = round(max(last["start"] + 0.3, last["end"] - over), 3)
        if not new:
            raise RuntimeError("Claude не запропонував заміну для ділянки. Спробуй сформулювати інакше.")
        videos = [splice(x, t0, t1, new) if i == vi else x for i, x in enumerate(videos)]
        notes = data_obj.get("notes", "")
    else:
        videos = clean_plan(data_obj, job, data, prev_videos=videos)
        notes = data_obj.get("notes", "")
        try:
            (job_dir / "job.json").write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        if not videos:
            raise RuntimeError("Claude не зміг внести правки: " + str(notes))
    if mus:
        for x in videos:
            x["music"] = {k: mus[k] for k in ("path", "start", "end")}
        duck_music(job, videos, job_dir, version)
        talk_bed(job, videos, job_dir, version)
    build_soundtrack(job, videos, job_dir, version)
    result = finalize_videos(job, data, videos, notes, job_dir, version)
    result.update({"cost": round(cost, 4), "month_total": month_total,
                   "tokens_in": usage.input_tokens, "tokens_out": usage.output_tokens,
                   "range": rng})
    (job_dir / f"plan_v{version}.json").write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                                   encoding="utf-8")
    return result


# ======================================================================= відеокарта NVIDIA (Windows)
_CUDA = None


def _cuda_dll_setup():
    """Windows: бібліотеки CUDA (cuBLAS, cuDNN) стоять як pip-пакети nvidia-* — показуємо їх системі."""
    if sys.platform != "win32":
        return
    import site
    roots = []
    try:
        roots += site.getsitepackages()
    except Exception:
        pass
    roots.append(str(Path(sys.prefix) / "Lib" / "site-packages"))
    seen = set()
    for r in roots:
        for b in Path(r).glob("nvidia/*/bin"):
            b = str(b)
            if b in seen:
                continue
            seen.add(b)
            try:
                os.add_dll_directory(b)
            except Exception:
                pass
            os.environ["PATH"] = b + os.pathsep + os.environ.get("PATH", "")


def cuda_ok():
    """Чи рахувати розпізнавання мови на відеокарті NVIDIA. На Mac — ніколи.
    Інсталятор перевіряє відеокарту і пише в налаштування "gpu": true/false."""
    global _CUDA
    if _CUDA is None:
        _CUDA = False
        if sys.platform != "win32" or os.environ.get("SVIT_NO_GPU") or load_cfg().get("gpu") is False:
            return False
        try:
            _cuda_dll_setup()
            import ctranslate2
            _CUDA = ctranslate2.get_cuda_device_count() > 0
        except Exception as e:
            _log("CUDA недоступна: %r" % (e,))
        if _CUDA:
            _log("Розпізнавання мови — на відеокарті NVIDIA (CUDA)")
    return _CUDA


def _gpu_failed(err):
    """Відеокарта не впоралась — до кінця роботи і надалі рахуємо на процесорі."""
    global _CUDA
    _CUDA = False
    _log("Відеокарта не впоралась з розпізнаванням, далі — процесор: %r" % (err,))
    try:
        cfg = load_cfg()
        cfg["gpu"] = False
        save_cfg(cfg)
    except Exception:
        pass


def whisper_model(model_name):
    """Модель Whisper: на відеокарті NVIDIA, якщо вона працює, інакше на процесорі."""
    from faster_whisper import WhisperModel
    model_name = FW_ALIAS.get(model_name, model_name)
    if cuda_ok():
        try:
            m = WhisperModel(model_name, device="cuda", compute_type="float16")
            m._svit_gpu, m._svit_name = True, model_name
            return m
        except Exception as e:
            _gpu_failed(e)
    return WhisperModel(model_name, device="cpu", compute_type="int8")


def whisper_segments(model, audio, **kw):
    """Як model.transcribe, але якщо відеокарта падає на першому ж шматку (немає бібліотек CUDA) —
    тихо переходить на процесор. Повертає (сегменти, info, модель, якою рахували)."""
    import itertools
    segments, info = model.transcribe(audio, **kw)
    it = iter(segments)
    try:
        first = next(it)
    except StopIteration:
        return iter(()), info, model
    except Exception as e:
        if not getattr(model, "_svit_gpu", False) or isinstance(e, (KeyboardInterrupt,)):
            raise
        _gpu_failed(e)
        from faster_whisper import WhisperModel
        model = WhisperModel(model._svit_name, device="cpu", compute_type="int8")
        segments, info = model.transcribe(audio, **kw)
        return segments, info, model
    return itertools.chain([first], it), info, model
