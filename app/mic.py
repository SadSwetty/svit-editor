"""Окремий мікрофон: звук пишеться на петличку / рекордер, а камера — лише картинка (і поганий звук).

1. find(): для кожного відео шукаємо, де воно лежить на записі мікрофона — крос-кореляція огинаючих гучності
   (10 мс) по всьому запису, потім уточнення до семпла по самому звуку. Достовірність — наскільки пік вищий за шум.
2. MAP: шлях відео → (файл мікрофона, зсув). Усі місця, де Svit читає звук відео (розпізнавання, «лінійка», карта
   пауз, гучність, м'які склейки), через audio() отримують звук мікрофона, вирівняний під час відео. Тож монтаж
   розмови, субтитри й звук на таймлайні — з мікрофона, а камера дає лише картинку."""
import numpy as np

MAP = {}
_DEC = {}


def _decode(path, sr, stereo=False):
    key = (str(path), sr, stereo)
    if key in _DEC:
        return _DEC[key]
    import av
    c = av.open(str(path))
    try:
        if not c.streams.audio:
            raise RuntimeError("У файлі мікрофона немає звуку")
        res = av.AudioResampler(format="s16", layout="stereo" if stereo else "mono", rate=sr)
        ch = []
        for fr in c.decode(c.streams.audio[0]):
            for f in res.resample(fr):
                ch.append(f.to_ndarray().reshape(-1, 2) if stereo else f.to_ndarray().ravel())
        try:
            for f in res.resample(None):
                ch.append(f.to_ndarray().reshape(-1, 2) if stereo else f.to_ndarray().ravel())
        except Exception:       # noqa: BLE001
            pass
    finally:
        c.close()
    y = (np.concatenate(ch).astype(np.float32) / 32768.0) if ch else np.zeros((0, 2) if stereo else 0, np.float32)
    if len(_DEC) > 6:
        _DEC.clear()
    _DEC[key] = y
    return y


def entry(path):
    return MAP.get(str(path))


def audio(path, sr=16000, stereo=False):
    """Звук мікрофона під час відео path (той самий таймінг, що й звук камери) або None, якщо мікрофона немає."""
    e = entry(path)
    if not e:
        return None
    y = _decode(e["mic"], sr, stereo)
    n = int(round(e["dur"] * sr))
    a = int(round(e["off"] * sr))
    out = np.zeros((n, 2) if stereo else n, np.float32)
    lo, hi = max(0, a), min(len(y), a + n)
    if hi > lo:
        out[lo - a:hi - a] = y[lo:hi]
    return out


def _env(y, sr, hop):
    n = len(y) // hop
    if n < 4:
        return np.zeros(1, np.float32)
    f = y[:n * hop].reshape(n, hop)
    e = np.log(np.sqrt((f * f).mean(1)) + 1e-4)
    d = np.maximum(0.0, np.diff(e, prepend=e[0]))           # початки звуків — однакові для будь-якого мікрофона
    d = d - d.mean()
    return (d / (d.std() + 1e-9)).astype(np.float32)


def _xcorr(a, b):
    """Крос-кореляція: r[k] — схожість, коли b починається з a[k] (k може бути від'ємним)."""
    n = 1
    while n < len(a) + len(b):
        n *= 2
    A = np.fft.rfft(a, n)
    B = np.fft.rfft(b, n)
    r = np.fft.irfft(A * np.conj(B), n)
    lags = np.concatenate([np.arange(0, len(a)), np.arange(-len(b) + 1, 0)])
    vals = np.concatenate([r[:len(a)], r[n - len(b) + 1:]])
    return lags, vals


def offset(mic_y, cam_y, sr=8000):
    """→ (зсув у секундах: час мікрофона = час камери + зсув, достовірність)."""
    hop = sr // 100
    em, ec = _env(mic_y, sr, hop), _env(cam_y, sr, hop)
    if len(ec) < 300 or len(em) < 300:
        return None, 0.0
    lags, vals = _xcorr(em, ec)
    k = int(np.argmax(vals))
    peak = vals[k]
    # достовірність: пік проти другого найкращого піку не ближче 1 с
    mask = np.abs(lags - lags[k]) > 100
    second = vals[mask].max() if mask.any() else 0.0
    conf = float(peak / (abs(second) + 1e-9))
    coarse = lags[k] * hop
    # уточнення по самому звуку на найгучнішій ділянці камери (до 20 с)
    win = min(len(cam_y), 20 * sr)
    best0 = 0
    if len(cam_y) > win:
        e = np.convolve(np.abs(cam_y[::80]), np.ones(win // 80), "valid")
        best0 = int(np.argmax(e)) * 80
    seg = cam_y[best0:best0 + win]
    a0 = coarse + best0 - 2 * hop
    lo = max(0, a0)
    ref = mic_y[lo:lo + win + 4 * hop]
    fine = coarse
    if len(ref) > len(seg) and len(seg) > sr:
        r = np.correlate(ref, seg, "valid")
        fine = lo + int(np.argmax(r)) - best0
    return fine / float(sr), conf


def find(mic_path, sources, check=lambda: None, log=print, min_conf=1.6):
    """Шукає кожне відео на записі мікрофона. Заповнює MAP. → [(назва, зсув, достовірність, так/ні)]"""
    import engine
    mic8 = _decode(mic_path, 8000)
    rep = []
    for src in sources:
        check()
        p = src.get("path")
        if not p:
            continue
        cam = engine.decode_audio_16k(p, check, _raw=True)
        if cam is None or len(cam) < 16000:
            rep.append((src.get("name", ""), None, 0.0, False))
            continue
        cam8 = cam[::2].astype(np.float32)
        off, conf = offset(mic8, cam8, 8000)
        ok = off is not None and conf >= min_conf
        if ok:
            MAP[str(p)] = {"mic": str(mic_path), "off": float(off), "dur": len(cam) / 16000.0, "conf": conf}
        rep.append((src.get("name", ""), off, conf, ok))
    return rep
