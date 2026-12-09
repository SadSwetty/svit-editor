"""Детектор зачіпки: наскільки кадр годиться на першу секунду ролика.

Глядач у стрічці вирішує за пів секунди. Чіпляє один чіткий герой (обличчя крупно, силует, людина з дією)
на контрастному тлі; «гарний пейзаж з маленькою фігурою» — гортають. Claude бачить кадри, але «найсильніший»
часто розуміє як «найкрасивіший», тож даємо йому об'єктивні цифри:
  • обличчя — UltraFace RFB-320 (MIT), 1 МБ;
  • люди й предмети — SSD MobileNet v1 (Apache 2.0, ONNX Model Zoo), 29 МБ;
  • контраст, чіткість, насиченість, «порожнеча» кадру — numpy.
Моделі вантажаться один раз (~27 МБ) з релізу hook-1; без них рахуємо лише картинку (гірше, але працює)."""
import io
import zipfile
from pathlib import Path

import numpy as np

HOOK_URL = "https://github.com/SadSwetty/svit-editor/releases/download/hook-1/hook-1.zip"
HOOK_DIR = Path.home() / ".svit-editor" / "models" / "hook-1"
_S = {}


def ensure(on_progress=lambda f, m: None):
    if (HOOK_DIR / "face-rfb320.onnx").exists() and (HOOK_DIR / "objects-ssd-mobilenet-v1.onnx").exists():
        return HOOK_DIR
    import tempfile
    import engine
    tmp = Path(tempfile.gettempdir()) / "svit_hook-1.zip"
    engine._http_get(HOOK_URL, tmp, on_progress, "Завантажую детектор зачіпки", 27_000_000)
    HOOK_DIR.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(tmp) as z:
        for n in z.namelist():
            if not n.endswith(".zip"):
                z.extract(n, HOOK_DIR)
    try:
        tmp.unlink()
    except OSError:
        pass
    return HOOK_DIR


def _sessions():
    if "face" in _S:
        return _S["face"], _S["obj"]
    _S["face"] = _S["obj"] = None
    try:
        import onnxruntime as ort
        ensure()
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2
        so.log_severity_level = 3
        prov = ["CPUExecutionProvider"]         # кадри маленькі — відеокарта тут лише заважає
        _S["face"] = ort.InferenceSession(str(HOOK_DIR / "face-rfb320.onnx"), so, providers=prov)
        _S["obj"] = ort.InferenceSession(str(HOOK_DIR / "objects-ssd-mobilenet-v1.onnx"), so, providers=prov)
    except Exception as e:      # noqa: BLE001
        _S["err"] = repr(e)
    return _S["face"], _S["obj"]


def available():
    f, o = _sessions()
    return f is not None


def _nms(boxes, scores, thr=0.3):
    keep = []
    order = scores.argsort()[::-1]
    while order.size:
        i = order[0]
        keep.append(i)
        xx1 = np.maximum(boxes[i, 0], boxes[order[1:], 0])
        yy1 = np.maximum(boxes[i, 1], boxes[order[1:], 1])
        xx2 = np.minimum(boxes[i, 2], boxes[order[1:], 2])
        yy2 = np.minimum(boxes[i, 3], boxes[order[1:], 3])
        inter = np.clip(xx2 - xx1, 0, None) * np.clip(yy2 - yy1, 0, None)
        a = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1])
        b = (boxes[order[1:], 2] - boxes[order[1:], 0]) * (boxes[order[1:], 3] - boxes[order[1:], 1])
        order = order[1:][inter / np.maximum(a + b - inter, 1e-6) < thr]
    return keep


def faces(img):
    """→ [(частка площі кадру, x-центр 0..1, y-центр 0..1, впевненість)] від найбільшого."""
    f, _ = _sessions()
    if f is None:
        return []
    x = np.asarray(img.convert("RGB").resize((320, 240)), np.float32)
    x = ((x - 127.0) / 128.0).transpose(2, 0, 1)[None]
    sc, bx = f.run(None, {f.get_inputs()[0].name: x})
    sc, bx = sc[0, :, 1], bx[0]
    m = sc > 0.75
    if not m.any():
        return []
    sc, bx = sc[m], np.clip(bx[m], 0, 1)
    out = []
    for i in _nms(bx, sc):
        b = bx[i]
        out.append((float((b[2] - b[0]) * (b[3] - b[1])), float((b[0] + b[2]) / 2), float((b[1] + b[3]) / 2),
                    float(sc[i])))
    return sorted(out, reverse=True)


COCO_LIVE = {1}                                   # людина
COCO_THING = {2, 3, 4, 6, 7, 8, 16, 17, 18, 19, 20, 21, 27, 31, 33, 37, 41, 43, 44, 47, 62, 64, 77, 84}


def objects(img):
    """→ (людина: частка площі найбільшої, предмет: частка площі найбільшого помітного предмета, к-сть людей)."""
    _, o = _sessions()
    if o is None:
        return 0.0, 0.0, 0
    w, h = img.size
    k = 320 / max(w, h)
    x = np.asarray(img.convert("RGB").resize((max(8, int(w * k)), max(8, int(h * k)))), np.uint8)[None]
    boxes, cls, sc, n = o.run(None, {o.get_inputs()[0].name: x})
    person, thing, npers, pbox = 0.0, 0.0, 0, None
    for b, c, s in zip(boxes[0], cls[0], sc[0]):
        if s < 0.45:
            continue
        a = float(max(0, b[2] - b[0]) * max(0, b[3] - b[1]))
        if int(c) in COCO_LIVE:
            npers += 1
            if a > person:
                person, pbox = a, [float(v) for v in b]          # ymin, xmin, ymax, xmax
        elif int(c) in COCO_THING:
            thing = max(thing, a)
    _S["pbox"] = pbox
    return person, thing, npers


def picture(img):
    """Контраст, чіткість, насиченість, «зібраність» кадру (чи є одна помітна пляма, чи все рівне)."""
    g = np.asarray(img.convert("L").resize((160, 160)), np.float32)
    contrast = float(np.std(g) / 64.0)
    lap = g[1:-1, 1:-1] * 4 - g[:-2, 1:-1] - g[2:, 1:-1] - g[1:-1, :-2] - g[1:-1, 2:]
    sharp = float(min(1.0, np.var(lap) / 900.0))
    rgb = np.asarray(img.convert("RGB").resize((96, 96)), np.float32)
    rg = rgb[..., 0] - rgb[..., 1]
    yb = 0.5 * (rgb[..., 0] + rgb[..., 1]) - rgb[..., 2]
    color = float(min(1.0, (np.sqrt(rg.std() ** 2 + yb.std() ** 2) + 0.3 * np.sqrt(rg.mean() ** 2 + yb.mean() ** 2)) / 80))
    # спектральний залишок (Hou & Zhang) — де око зачепиться; «зібраність» = частка уваги в найсильніших 10% кадру
    sm = np.asarray(img.convert("L").resize((64, 64)), np.float32)
    F = np.fft.fft2(sm)
    la = np.log(np.abs(F) + 1e-6)
    k = np.ones((3, 3)) / 9.0
    pad = np.pad(la, 1, mode="edge")
    avg = sum(pad[i:i + 64, j:j + 64] * k[i, j] for i in range(3) for j in range(3))
    sal = np.abs(np.fft.ifft2(np.exp(la - avg + 1j * np.angle(F)))) ** 2
    sal = sal / (sal.sum() + 1e-9)
    top = np.sort(sal.ravel())[::-1]
    focus = float(top[: len(top) // 10].sum())
    return {"contrast": round(min(1.5, contrast), 3), "sharp": round(sharp, 3), "color": round(color, 3),
            "focus": round(focus, 3)}


def score(jpg_or_img):
    """→ {"score": 0–99, "kind": коротко що за старт, ...ознаки}."""
    from PIL import Image
    img = Image.open(io.BytesIO(jpg_or_img)) if isinstance(jpg_or_img, (bytes, bytearray)) else jpg_or_img
    img = img.convert("RGB")
    pic = picture(img)
    fc = faces(img)
    person, thing, npers = objects(img)
    face = fc[0][0] if fc else 0.0
    tiers = [(6, "без героя (пейзаж / фон)")]
    if face >= 0.05:
        tiers.append((52, "обличчя крупно"))
    elif face >= 0.015:
        tiers.append((40, "обличчя"))
    if person >= 0.3:
        tiers.append((46, "людина великим планом"))
    elif person >= 0.1:
        tiers.append((36, "людина / силует"))
    elif person >= 0.05:
        tiers.append((24, "людина середнім планом"))
    elif face > 0 or person > 0:
        tiers.append((8, "маленька фігура в кадрі"))
    if thing >= 0.15:
        tiers.append((24, "предмет великим планом"))
    s, kind = max(tiers)
    pb = _S.get("pbox")
    if pb and person >= 0.05:
        # силует: герой темний / світлий на контрастному тлі — читається миттєво навіть дрібним
        g = np.asarray(img.convert("L"), np.float32)
        H, W = g.shape
        y0, x0, y1, x1 = int(pb[0] * H), int(pb[1] * W), int(pb[2] * H), int(pb[3] * W)
        if y1 - y0 > 4 and x1 - x0 > 4:
            inside = g[y0:y1, x0:x1].mean()
            m = np.ones_like(g, bool)
            m[y0:y1, x0:x1] = False
            out_ = g[m].mean() if m.any() else inside
            sep = abs(out_ - inside) / 255.0
            if sep > 0.18:
                s += min(12, int(sep * 40))
                if "силует" not in kind and face < 0.015:
                    kind += ", силует на контрасті"
    if face and fc[0][1] and 0.2 < fc[0][1] < 0.8 and fc[0][2] < 0.7:
        s += 4                                     # обличчя в зоні уваги, не внизу під інтерфейсом
    k = 1.0 if s >= 20 else 0.45                   # без героя гарна картинка сама не чіпляє
    s += k * 16 * min(1.0, pic["contrast"] / 0.9)   # контраст читається на малому екрані
    s += k * 10 * pic["sharp"]
    s += k * 8 * min(1.0, pic["color"])
    s += k * 12 * max(0.0, min(1.0, (pic["focus"] - 0.25) / 0.35))   # одна пляма уваги, а не «все рівне»
    if npers >= 4 and face < 0.015:
        s -= 6                                     # натовп без героя
    return {"score": int(max(0, min(99, round(s)))), "kind": kind, "face": round(face, 3),
            "person": round(person, 3), **pic}


def score_frames(frames, check=lambda: None):
    """frames: [(t, jpg)] → [(t, score, kind)]"""
    out = []
    for t, jpg in frames:
        check()
        try:
            r = score(jpg)
            out.append((float(t), r["score"], r["kind"]))
        except Exception:       # noqa: BLE001
            continue
    return out


def hook_text(src_id, hooks, top=4):
    """Рядок для Claude: найкращі й найгірші моменти джерела для першої секунди."""
    if not hooks:
        return ""
    best = sorted(hooks, key=lambda x: -x[1])[:top]
    worst = [h for h in sorted(hooks, key=lambda x: x[1])[:2] if h[1] < 35 and h not in best]
    s = "Зачіпка джерела %s (оцінка першої секунди 0–99 від детектора обличчя/людей/контрасту): найкращі: %s" % (
        src_id, "; ".join("%.1f с — %d (%s)" % h for h in best))
    if worst:
        s += ". Слабкі для старту: " + "; ".join("%.1f с — %d (%s)" % h for h in worst)
    return s


def at(hooks, t0, t1, far=3.0):
    """Найкраща оцінка в проміжку [t0, t1]; кадри знято рідко, тож якщо всередині немає — найближчий до початку
    (не далі far секунд: для суцільного дубля кадр поруч показує те саме кадрування)."""
    if not hooks:
        return None
    inside = [h for h in hooks if t0 - 0.3 <= h[0] <= t1 + 0.3]
    if inside:
        return max(inside, key=lambda h: h[1])
    near = min(hooks, key=lambda h: abs(h[0] - (t0 + 0.5)))
    return near if abs(near[0] - (t0 + 0.5)) <= far else None
