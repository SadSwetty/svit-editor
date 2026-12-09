"""
Svit Editor — стильний текст (слова пісні й субтитри) картинками з прозорим фоном.

Кожен рядок малюється у PNG розміром з кадр (Pillow): шрифт, колір, обведення, тінь, світіння, halation,
позиція за шаблоном. Ті самі функції малюють попередній перегляд у вікні, тож що бачиш у Svit — те й буде в DaVinci.
Анімацію (поява, підйом, поп, розмиття) робить DaVinci через Fusion.
"""
import base64
import io
import json
import os
import shutil
import sys
from pathlib import Path

import plat

HOME = Path.home() / ".svit-editor"
USER_FONTS = HOME / "fonts"
FONT_DIRS = [USER_FONTS] + plat.font_dirs()
FONT_EXT = {".ttf", ".otf", ".ttc"}
DEFAULT_FONTS = plat.default_fonts()

SIZES = {"9:16": (1080, 1920), "4:5": (1080, 1350), "1:1": (1080, 1080), "4:3": (1440, 1080),
         "16:9": (1920, 1080)}

DEFAULT_STYLE = {"font": "", "size": 50, "color": "#FFFFFF", "outline": 0, "shadow": 40, "glow": 0,
                 "halation": 0, "pos": "bottom", "anim": "fade", "anim_strength": 50, "anim_smooth": 50,
                 "upper": False, "rap": 0, "accent": "#E0352B"}


def canvas_size(fmt, resolution=""):
    if fmt in SIZES:
        return SIZES[fmt]
    try:
        w, h = [int(x) for x in str(resolution).lower().replace("×", "x").split("x")[:2]]
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    return 1920, 1080


# ------------------------------------------------------------------ шрифти
_FONTS = {"list": None}


def _face_name(path):
    from PIL import ImageFont
    try:
        f = ImageFont.truetype(str(path), 20)
        fam, sty = f.getname()
        return (fam + ("" if not sty or sty.lower() in ("regular", "normal", "roman") else " " + sty)).strip()
    except Exception:
        return None


# ---- які букви вміє шрифт: читаємо таблицю cmap прямо з файлу (без сторонніх бібліотек)
UK_CHARS = "АБВГҐДЕЄЖЗИІЇЙКЛМНОПРСТУФХЦЧШЩЬЮЯабвгґдеєжзиіїйклмнопрстуфхцчшщьюя"
LAT_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
CYR_BASE = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЬЮЯабвгдежзийклмнопрстуфхцчшщьюя"   # кирилиця без і, ї, є, ґ
# укр. літера, якої немає в шрифті → схожа латинська (чи російська) з того ж шрифту
APOS = "ʼ’‘'`"
UK_SUBST = {"і": "i", "І": "I", "ї": "ï", "Ї": "Ï", "ґ": "г", "Ґ": "Г"}
_FIX = {}


def fix_uk(text, path):
    """У шрифті без «і», «ї», «ґ» ставимо латинські i, ï (або ґ → г), щоб текст не розсипався на квадратики."""
    if not path or not text:
        return text
    have = _FIX.get(path)
    if have is None:
        have = _cmap_has(path, "".join(UK_SUBST) + "".join(UK_SUBST.values()) + "iI" + APOS)
        _FIX[path] = have if have is not None else False
    if not have:
        return text
    out = []
    for ch in text:
        if ch in APOS and ord(ch) not in have:      # апостроф (ʼ ’ ' …): беремо той, що є у шрифті
            out.append(next((a for a in "’ʼ'" if ord(a) in have), ch))
            continue
        if ch in UK_SUBST and ord(ch) not in have:
            sub = UK_SUBST[ch]
            if ord(sub) not in have and ch in "їЇ":
                sub = "i" if ch == "ї" else "I"
            out.append(sub if ord(sub[0]) in have else ch)
        else:
            out.append(ch)
    return "".join(out)


def _cmap_has(path, chars):
    """Множина символів із chars, для яких у шрифті є гліф. None — файл не прочитався.
    Читає з файлу лише заголовок і таблицю cmap (шрифти бувають по 20+ МБ), символи шукає двійковим пошуком."""
    import bisect
    import struct
    try:
        with open(path, "rb") as fh:
            def rd(off, n):
                fh.seek(off)
                return fh.read(n)
            base = 0
            if rd(0, 4) == b"ttcf":                   # колекція — беремо перший шрифт
                base = struct.unpack(">I", rd(12, 4))[0]
            num = struct.unpack(">H", rd(base + 4, 2))[0]
            dirs = rd(base + 12, num * 16)
            cmap = clen = None
            for i in range(num):
                if dirs[i * 16:i * 16 + 4] == b"cmap":
                    cmap, clen = struct.unpack(">II", dirs[i * 16 + 8:i * 16 + 16])
                    break
            if cmap is None or not clen or clen > 64 * 1024 * 1024:
                return None
            data = rd(cmap, clen)
        want = sorted({ord(c) for c in chars})
        found = set()
        n = struct.unpack(">H", data[2:4])[0]
        for i in range(n):
            plat_id, enc, t = struct.unpack(">HHI", data[4 + i * 8:12 + i * 8])
            if not (plat_id == 0 or (plat_id == 3 and enc in (1, 10))):
                continue
            fmt = struct.unpack(">H", data[t:t + 2])[0]
            if fmt == 4:
                seg = struct.unpack(">H", data[t + 6:t + 8])[0] // 2
                ends = struct.unpack(">%dH" % seg, data[t + 14:t + 14 + seg * 2])
                st0 = t + 16 + seg * 2
                starts = struct.unpack(">%dH" % seg, data[st0:st0 + seg * 2])
                deltas = struct.unpack(">%dh" % seg, data[st0 + seg * 2:st0 + seg * 4])
                ro_at = st0 + seg * 4
                ros = struct.unpack(">%dH" % seg, data[ro_at:ro_at + seg * 2])
                for c in want:
                    if c in found or c > 0xFFFF:
                        continue
                    k = bisect.bisect_left(ends, c)
                    if k >= seg or c < starts[k]:
                        continue
                    if ros[k] == 0:
                        g = (c + deltas[k]) & 0xFFFF
                    else:
                        ga = ro_at + k * 2 + ros[k] + (c - starts[k]) * 2
                        g = struct.unpack(">H", data[ga:ga + 2])[0]
                        if g:
                            g = (g + deltas[k]) & 0xFFFF
                    if g:
                        found.add(c)
            elif fmt == 12:
                ng = struct.unpack(">I", data[t + 12:t + 16])[0]
                grp = struct.unpack(">%dI" % (ng * 3), data[t + 16:t + 16 + ng * 12])
                gend = grp[1::3]
                for c in want:
                    k = bisect.bisect_left(gend, c)
                    if k < ng and grp[k * 3] <= c:
                        found.add(c)
            if len(found) == len(want):
                break
        return found
    except Exception:
        return None


_SCRIPT_CACHE = {"data": None, "dirty": False}


def _script_cache():
    if _SCRIPT_CACHE["data"] is None:
        try:
            _SCRIPT_CACHE["data"] = json.loads((HOME / "font-scripts.json").read_text(encoding="utf-8"))
        except Exception:
            _SCRIPT_CACHE["data"] = {}
    return _SCRIPT_CACHE["data"]


def _script_cache_save():
    if not _SCRIPT_CACHE["dirty"]:
        return
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        (HOME / "font-scripts.json").write_text(json.dumps(_SCRIPT_CACHE["data"]), encoding="utf-8")
        _SCRIPT_CACHE["dirty"] = False
    except Exception:
        pass


def font_scripts(path):
    """{"uk": усі українські букви, "lat": латиниця}. Якщо файл не прочитався — вважаємо, що вміє все.
    Результат запам'ятовується на диску (шлях + розмір + час зміни), тож наступні запуски — миттєві."""
    p = Path(path)
    try:
        stt = p.stat()
        key = "%s|%d|%d" % (p, stt.st_size, int(stt.st_mtime))
    except Exception:
        key = None
    cache = _script_cache()
    if key and key in cache and "cyr" in cache[key]:
        return dict(cache[key])
    have = _cmap_has(path, UK_CHARS + LAT_CHARS)
    if have is None:
        r = {"uk": True, "lat": True, "cyr": True}
    else:
        r = {"uk": all(ord(c) in have for c in UK_CHARS), "lat": all(ord(c) in have for c in LAT_CHARS),
             "cyr": all(ord(c) in have for c in CYR_BASE)}
    if key:
        cache[key] = r
        _SCRIPT_CACHE["dirty"] = True
    return dict(r)


def list_fonts(refresh=False):
    if _FONTS["list"] is not None and not refresh:
        return _FONTS["list"]
    seen, out = set(), []
    for d in FONT_DIRS:
        if not d.exists():
            continue
        for p in sorted(d.rglob("*")):
            if p.suffix.lower() not in FONT_EXT or p.name.startswith("."):
                continue
            name = _face_name(p)
            if not name or name.startswith(".") or name.lower() in seen:     # «.SF …» — приховані шрифти macOS
                continue
            seen.add(name.lower())
            out.append(dict({"path": str(p), "name": name, "user": d == USER_FONTS}, **font_scripts(p)))
    out.sort(key=lambda f: (not f["user"], f["name"].lower()))
    _script_cache_save()
    _FONTS["list"] = out
    return out


def import_font(src):
    src = Path(src)
    if src.suffix.lower() not in FONT_EXT:
        raise RuntimeError("Це не файл шрифту (потрібен .ttf, .otf або .ttc).")
    if not _face_name(src):
        raise RuntimeError("Шрифт не читається — можливо, файл пошкоджений.")
    USER_FONTS.mkdir(parents=True, exist_ok=True)
    dst = USER_FONTS / src.name
    shutil.copy2(src, dst)
    list_fonts(refresh=True)
    return str(dst)


def _font(path, px):
    from PIL import ImageFont
    for p in [path] + DEFAULT_FONTS:
        if p and Path(p).exists():
            try:
                return ImageFont.truetype(str(p), int(px))
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=int(px))
    except Exception:
        return ImageFont.load_default()


def _rgb(hexs, default=(255, 255, 255)):
    try:
        h = str(hexs).lstrip("#")
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return default


# ------------------------------------------------------------------ малювання
def _wrap(draw, text, font, max_w, stroke):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if cur and draw.textlength(t, font=font) + stroke * 2 > max_w:
            lines.append(cur)
            cur = w
        else:
            cur = t
    if cur:
        lines.append(cur)
    return lines or [""]


def _fit_line(draw, text, st, px, max_w):
    """Рядок пісні — одним рядком на екрані: якщо не влазить, трохи зменшуємо шрифт (до 60%),
    і лише коли й тоді не влазить — переносимо. Повертає (шрифт, px, обведення, рядки)."""
    o = float(st["outline"]) / 100.0
    p = px
    while True:
        stroke = int(round(p * 0.09 * o))
        font = _font(st.get("font"), p)
        lines = _wrap(draw, text, font, max_w, stroke)
        if len(lines) <= 1 or p <= px * 0.6:
            break
        p = max(int(px * 0.6), int(p * 0.95))
    if len(lines) > 1:                       # не влазить і дрібнішим — переносимо, але повним розміром
        p = px
        stroke = int(round(p * 0.09 * o))
        font = _font(st.get("font"), p)
        lines = _wrap(draw, text, font, max_w, stroke)
    return font, p, stroke, lines


def outline_rgb(color):
    """Обведення — темне (як тінь), лише для майже чорного тексту — світле."""
    r, g, b = color
    return (255, 255, 255) if 0.2126 * r + 0.7152 * g + 0.0722 * b < 45 else (0, 0, 0)


def position_box(pos, W, H, block_h, y=None):
    """Верх блоку тексту. y — повзунок «Висота» 0 (верх) … 100 (низ), центр блоку; None — пресет pos."""
    if y is not None and y != "":
        try:
            c = H * (0.06 + 0.88 * max(0.0, min(100.0, float(y))) / 100.0)
            return int(max(0, min(H - block_h, c - block_h / 2.0)))
        except (TypeError, ValueError):
            pass
    vertical = H > W
    top_m, bot_m = (0.14, 0.21) if vertical else (0.08, 0.09)
    if pos == "top":
        return int(H * top_m)
    if pos == "center":
        return int((H - block_h) / 2)
    return int(H * (1 - bot_m) - block_h)


def _keywords(words, rnd, rap):
    """Ключові слова: позначені *зірочками*, інакше — найдовші/найвиразніші (більше при сильнішому стилі)."""
    marked = {i for i, w in enumerate(words) if "*" in w}
    if marked:
        return marked
    import re
    clean = [re.sub(r"[^\w']", "", w) for w in words]
    cand = sorted(range(len(words)), key=lambda i: (-(len(clean[i]) + (3 if words[i].endswith("!") else 0)), i))
    cand = [i for i in cand if len(clean[i]) >= 4]
    n = max(1, int(round(len(words) * (0.15 + 0.2 * rap))))
    return set(cand[:n])


def _tokens(text, st, px, rap, seed):
    """Слова (або букви) з власним розміром, кольором, нахилом і зсувом — «реперський» стиль."""
    import random
    rnd = random.Random(seed)
    words = text.split()
    keys = _keywords(words, rnd, rap)
    color, accent = _rgb(st["color"]), _rgb(st.get("accent") or "#E0352B")
    toks = []
    for i, w in enumerate(words):
        w = w.replace("*", "") or w
        key = i in keys
        sc = 1.0 + rap * rnd.uniform(-0.28, 0.32)
        if key:
            sc = 1.25 + 0.75 * rap + rnd.uniform(0, 0.15)
        col = accent if key else color
        rot = rnd.uniform(-1, 1) * 9 * rap * (1.3 if key else 1.0)
        dy = rnd.uniform(-1, 1) * 0.18 * rap
        split = rap > 0.45 and (key or rnd.random() < (rap - 0.45)) and len(w) > 2
        if split:
            letters = []
            for ch in w:
                letters.append({"t": ch, "sc": sc * (1 + rap * rnd.uniform(-0.3, 0.35)), "col": col,
                                "rot": rot + rnd.uniform(-1, 1) * 10 * rap, "dy": dy + rnd.uniform(-1, 1) * 0.12 * rap})
            toks.append({"letters": letters, "gap": 0.28})
        else:
            toks.append({"letters": [{"t": w, "sc": sc, "col": col, "rot": rot, "dy": dy}], "gap": 0.28})
    return toks


def _tile(t, font_path, px, stroke):
    """Одна буква/слово: (кольорова плитка, маска з обведенням)."""
    from PIL import Image, ImageDraw
    f = _font(font_path, max(8, int(px * t["sc"])))
    st_w = max(0, int(stroke * t["sc"]))
    d0 = ImageDraw.Draw(Image.new("L", (4, 4)))
    l, tp, r, bt = d0.textbbox((0, 0), t["t"], font=f, stroke_width=st_w)
    w, h = max(2, r - l + 4), max(2, bt - tp + 4)
    fill = Image.new("L", (w, h), 0)
    ImageDraw.Draw(fill).text((2 - l, 2 - tp), t["t"], font=f, fill=255)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).text((2 - l, 2 - tp), t["t"], font=f, fill=255, stroke_width=st_w, stroke_fill=255)
    col = Image.new("RGBA", (w, h), t["col"] + (0,))
    col.putalpha(fill)
    if abs(t["rot"]) > 0.3:
        col = col.rotate(t["rot"], resample=Image.BICUBIC, expand=True)
        mask = mask.rotate(t["rot"], resample=Image.BICUBIC, expand=True)
    asc = f.getmetrics()[0] if hasattr(f, "getmetrics") else int(px * t["sc"])
    return col, mask, asc


def _rap_layout(text, st, W, H, px, stroke, rap):
    """Розкладка «живого» тексту: слова різного розміру в рядках по центру; якщо не влазить — зменшуємо."""
    for _ in range(6):
        res = _rap_try(text, st, W, H, px, stroke, rap)
        if res:
            return res
        px = int(px * 0.85)
        stroke = int(stroke * 0.85)
    return _rap_try(text, st, W, H, px, stroke, rap, force=True)


def _rap_try(text, st, W, H, px, stroke, rap, force=False):
    from PIL import Image
    import zlib
    toks = _tokens(text, st, px, rap, zlib.crc32(text.encode("utf-8")))
    built = []
    for tk in toks:
        parts = [_tile(lt, st.get("font"), px, stroke) + (lt,) for lt in tk["letters"]]
        tw = sum(p[0].size[0] for p in parts) - max(0, len(parts) - 1) * int(px * 0.04 * (len(parts) > 1))
        th = max(p[0].size[1] for p in parts)
        built.append({"parts": parts, "w": tw, "h": th})
    max_w, space = W * 0.86, int(px * 0.3)
    lines, cur, cw = [], [], 0
    for b in built:
        if cur and cw + space + b["w"] > max_w:
            lines.append((cur, cw))
            cur, cw = [], 0
        cw += (space if cur else 0) + b["w"]
        cur.append(b)
    if cur:
        lines.append((cur, cw))
    heights = [max(b["h"] for b in ln) for ln, _ in lines]
    block_h = int(sum(heights) * 0.98)
    if not force and (max(lw for _, lw in lines) > W * 0.92 or block_h > H * 0.6):
        return None
    y = position_box(st.get("pos", "bottom"), W, H, block_h, st.get("y"))
    fill = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    mask = Image.new("L", (W, H), 0)
    for (ln, lw), lh in zip(lines, heights):
        x = int((W - lw) / 2)
        for b in ln:
            px_ = x
            for col, m, asc, lt in b["parts"]:
                yy = int(y + (lh - col.size[1]) * 0.75 + lt["dy"] * px)
                fill.alpha_composite(col, (max(0, px_), max(0, yy)))
                mask.paste(255, (max(0, px_), max(0, yy)), m)
                px_ += col.size[0] - (int(px * 0.04) if len(b["parts"]) > 1 else 0)
            x += b["w"] + space
        y += int(lh * 0.98)
    return fill, mask


def render(text, style, W, H):
    """RGBA-картинка W×H з текстом за стилем."""
    from PIL import Image, ImageDraw, ImageFilter
    st = dict(DEFAULT_STYLE, **(style or {}))
    if st.get("upper"):
        text = text.upper()
    text = fix_uk(text, st.get("font"))
    base = min(W, H)
    px = max(10, int(base * (0.035 + 0.075 * float(st["size"]) / 100.0)))
    stroke = int(round(px * 0.09 * float(st["outline"]) / 100.0))
    color = _rgb(st["color"])
    rap = max(0.0, min(1.0, float(st.get("rap", 0)) / 100.0))
    if rap > 0.02:
        fill, mask = _rap_layout(text, st, W, H, px, stroke, rap)
    else:
        text = text.replace("*", "")
        probe = ImageDraw.Draw(Image.new("L", (8, 8)))
        font, px, stroke, lines = _fit_line(probe, text, st, px, W * 0.84)
        asc, desc = font.getmetrics() if hasattr(font, "getmetrics") else (px, px // 4)
        lh = int((asc + desc) * 1.12)
        y0 = position_box(st.get("pos", "bottom"), W, H, lh * len(lines), st.get("y"))
        mask = Image.new("L", (W, H), 0)
        fmask = Image.new("L", (W, H), 0)
        md, fd = ImageDraw.Draw(mask), ImageDraw.Draw(fmask)
        for i, ln in enumerate(lines):
            tw = md.textlength(ln, font=font)
            md.text(((W - tw) / 2, y0 + i * lh), ln, font=font, fill=255, stroke_width=stroke, stroke_fill=255)
            fd.text(((W - tw) / 2, y0 + i * lh), ln, font=font, fill=255)
        fill = Image.new("RGBA", (W, H), color + (0,))
        fill.putalpha(fmask)

    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))

    def layer(rgb, m, alpha_mul):
        a = m.point(lambda v: min(255, int(v * alpha_mul)))
        lay = Image.new("RGBA", (W, H), rgb + (0,))
        lay.putalpha(a)
        return lay

    def boost(img, mul):
        r, g, b, a = img.split()
        return Image.merge("RGBA", (r, g, b, a.point(lambda v: min(255, int(v * mul)))))

    sh = float(st["shadow"]) / 100.0
    if sh > 0:
        r = max(1, int(px * (0.04 + 0.12 * sh)))
        off = int(px * 0.05)
        sm = mask.filter(ImageFilter.GaussianBlur(r)).transform((W, H), Image.AFFINE, (1, 0, -off, 0, 1, -off))
        out = Image.alpha_composite(out, layer((0, 0, 0), sm, 0.55 + 0.6 * sh))
    hal = float(st["halation"]) / 100.0
    if hal > 0:
        # halation: тонке тепле світіння впритул до літер, як на плівці
        r = max(1, int(px * (0.05 + 0.18 * hal)))
        out = Image.alpha_composite(out, layer((255, 92, 40), mask.filter(ImageFilter.GaussianBlur(r)), 0.6 + 1.6 * hal))
    gl = float(st["glow"]) / 100.0
    if gl > 0:
        # світіння кольором самих літер (ключові слова світяться своїм кольором)
        r = max(1, int(px * (0.08 + 0.45 * gl)))
        out = Image.alpha_composite(out, boost(fill.filter(ImageFilter.GaussianBlur(r)), 0.6 + 1.6 * gl))
        out = Image.alpha_composite(out, boost(fill.filter(ImageFilter.GaussianBlur(max(1, int(px * 0.06)))), 0.5 * gl))
    if stroke:
        out = Image.alpha_composite(out, layer(outline_rgb(color), mask, 1.0))
    out = Image.alpha_composite(out, fill)
    return out


def _letters(i):
    """1 → 'aa', 2 → 'ab' … — порядковий номер літерами."""
    a = "abcdefghijklmnopqrstuvwxyz"
    i -= 1
    return a[(i // 676) % 26] + a[(i // 26) % 26] + a[i % 26]


def textplus_params(text, style, W, H):
    """Параметри для редагованого тексту Text+ у DaVinci: ті самі рядки, розмір і місце, що й у перегляді."""
    from PIL import Image, ImageDraw
    st = dict(DEFAULT_STYLE, **(style or {}))
    text = text.replace("*", "")
    if st.get("upper"):
        text = text.upper()
    text = fix_uk(text, st.get("font"))
    base = min(W, H)
    px = max(10, int(base * (0.035 + 0.075 * float(st["size"]) / 100.0)))
    font, px, stroke, lines = _fit_line(ImageDraw.Draw(Image.new("L", (8, 8))), text, st, px, W * 0.84)
    asc, desc = font.getmetrics() if hasattr(font, "getmetrics") else (px, px // 4)
    lh = int((asc + desc) * 1.12)
    y0 = position_box(st.get("pos", "bottom"), W, H, lh * len(lines), st.get("y"))
    cy = (y0 + lh * len(lines) / 2.0) / float(H)            # центр блоку від верху кадру
    fam, sty = "Arial", "Bold"
    try:
        fam, sty = font.getname()
    except Exception:
        pass
    r, g, b = _rgb(st["color"])
    return {"text": "\n".join(lines), "font": fam, "style": sty or "Regular",
            "size": round(px * 1.0 / W, 4),                # Text+ Size — частка ширини кадру
            "cx": 0.5, "cy": round(1.0 - cy, 4),           # у Fusion (0,0) — лівий нижній кут
            "rgb": [round(r / 255.0, 4), round(g / 255.0, 4), round(b / 255.0, 4)],
            "orgb": [round(c / 255.0, 4) for c in outline_rgb((r, g, b))],
            "outline": float(st["outline"]) / 100.0, "shadow": float(st["shadow"]) / 100.0,
            "glow": float(st["glow"]) / 100.0, "halation": float(st["halation"]) / 100.0}


# анімації «по словах» (як у CapCut): кожне слово — окремий титр Text+ на своєму місці, слова з'являються по черзі
WORD_ANIMS = ("w_pop", "w_rise", "w_drop", "w_fade", "w_blur", "w_zoom", "w_spin", "w_bounce", "w_type", "w_karaoke")
WORD_ENTRY = {"w_pop": "pop", "w_rise": "rise", "w_drop": "drop", "w_fade": "fade", "w_blur": "blur",
              "w_zoom": "zoom_in", "w_spin": "spin", "w_bounce": "bounce", "w_type": "cut", "w_karaoke": "pop"}


def word_layout(text, style, W, H):
    """Місця слів рядка так, як їх ставить render/Text+: [{word, cx, cy (Fusion: 0..1, низ=0), box (0..1, верх=0)}]."""
    from PIL import Image, ImageDraw
    st = dict(DEFAULT_STYLE, **(style or {}))
    text = text.replace("*", "")
    if st.get("upper"):
        text = text.upper()
    text = fix_uk(text, st.get("font"))
    base = min(W, H)
    px = max(10, int(base * (0.035 + 0.075 * float(st["size"]) / 100.0)))
    draw = ImageDraw.Draw(Image.new("L", (8, 8)))
    font, px, stroke, lines = _fit_line(draw, text, st, px, W * 0.84)
    asc, desc = font.getmetrics() if hasattr(font, "getmetrics") else (px, px // 4)
    lh = int((asc + desc) * 1.12)
    y0 = position_box(st.get("pos", "bottom"), W, H, lh * len(lines), st.get("y"))
    out = []
    for i, ln in enumerate(lines):
        tw = draw.textlength(ln, font=font)
        x = (W - tw) / 2.0
        yc = y0 + i * lh + lh / 2.0
        pos = 0
        for w in ln.split(" "):
            if not w:
                pos += 1
                continue
            a = x + draw.textlength(ln[:pos], font=font)
            b = a + draw.textlength(w, font=font)
            out.append({"word": w, "cx": round((a + b) / 2.0 / W, 4), "cy": round(1.0 - yc / H, 4),
                        "box": [round(a / W, 4), round((yc - lh / 2.0) / H, 4), round(b / W, 4), round((yc + lh / 2.0) / H, 4)]})
            pos += len(w) + 1
    return out


def word_items(it, st, W, H, k=0.5):
    """Один рядок → титри-слова: слово з'являється у свій час і тримається до кінця рядка."""
    kind = st.get("anim")
    words = word_layout(it["text"], st, W, H)
    if not words:
        return [it]
    base = textplus_params(it["text"], st, W, H)
    dur = max(0.3, it["end"] - it["start"])
    step = min(0.35 + 0.25 * (1 - k), dur * 0.7 / max(1, len(words)))   # слова — швидко, але встигають до кінця
    out = []
    for j, w in enumerate(words):
        t0 = it["start"] + j * step
        tp = dict(base, text=w["word"], cx=w["cx"], cy=w["cy"])
        if kind == "w_karaoke" and j > 0:          # караоке: слово видно одразу, але приглушене, поки не заспівали
            out.append({"start": it["start"], "end": round(t0, 3), "text": w["word"], "tp": tp, "layer": j,
                        "anim": {"anim": "dim"}})
        an = {"anim": WORD_ENTRY.get(kind, "pop"), "word": True}
        if kind == "w_karaoke" and j > 0:
            an["gain_from"] = 0.35
        out.append({"start": round(t0, 3), "end": it["end"], "text": w["word"], "tp": tp, "layer": j, "anim": an})
    return out


def render_items(chunks, style, W, H, out_dir, upper=False):
    """[{start,end,text}] → рядки для таймлайну. Звичайний стиль — редагований Text+ (картинка лише прозора
    «основа» кліпу); реперський стиль — кожен рядок картинкою. Сусідні рядки не перекриваються."""
    out_dir = Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    st = dict(style or {})
    st["upper"] = bool(st.get("upper") or upper)
    editable = float(st.get("rap", 0) or 0) <= 2 and not st.get("as_image")
    blank = None
    todo = []
    items = sorted([c for c in chunks if c["text"].strip() and c["end"] - c["start"] > 0.15], key=lambda c: c["start"])
    res = []
    for i, c in enumerate(items, 1):
        end = c["end"]
        if i < len(items):
            end = min(end, items[i]["start"])
        if end - c["start"] < 0.15:
            continue
        it = {"start": round(c["start"], 3), "end": round(end, 3), "text": c["text"]}
        sti = st
        if c.get("color"):          # «динамічний колір»: темний шрифт на світлому кадрі й навпаки
            sti = dict(st, color=c["color"])
        if c.get("punch"):          # «сильне слово»: окремий титр, більший; саме сильне — кольором акценту
            sti = dict(sti, size=float(st.get("size", 50)) * (1.3 if c.get("accent") else 1.12))
            if c.get("accent"):
                sti["color"] = st.get("accent") or "#E0352B"
            it["punch"] = True
        if editable and st.get("anim") in WORD_ANIMS and not c.get("punch"):
            res += word_items(it, st, W, H, float(st.get("anim_strength", 50)) / 100.0)
            continue
        if editable:
            it["tp"] = textplus_params(c["text"], sti, W, H)     # жодних картинок — справжній Text+
        else:
            p = out_dir / ("svit_line_%s.png" % _letters(i))   # без цифр — інакше DaVinci склеїть їх у секвенцію
            todo.append((c["text"], sti, p))
            it["png"] = str(p)
        res.append(it)
    if todo:
        # сотні рядків у 4K (закадровий голос на 10 хв) — малюємо паралельно і зберігаємо швидким стисненням:
        # «optimize» робив PNG лише на кілька % меншим, а писав у 4–5 разів довше
        def one(job):
            render(job[0], job[1], W, H).save(job[2], compress_level=1)
        workers = max(1, min(8, (os.cpu_count() or 2) - 1))
        if workers > 1 and len(todo) > 4:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(workers) as ex:
                list(ex.map(one, todo))
        else:
            for job in todo:
                one(job)
    return res


# ------------------------------------------------------------------ попередній перегляд
_BG = {}


def _frame(path, W, H):
    """Кадр з відео (близько третини тривалості), обрізаний під формат."""
    from PIL import Image
    key = (path, W, H)
    if key in _BG:
        return _BG[key].copy()
    img = None
    if path and Path(path).exists():
        try:
            import av
            with av.open(str(path)) as c:
                vs = c.streams.video[0]
                dur = float(c.duration or 0) / 1e6 if c.duration else 0
                if dur > 2:
                    c.seek(int(dur * 0.33 * 1e6))
                for fr in c.decode(vs):
                    img = fr.to_image()
                    break
        except Exception:
            img = None
    if img is None:
        img = Image.new("RGB", (W, H), (60, 66, 74))
        # м'який градієнт, щоб видно було світіння
        from PIL import ImageDraw
        d = ImageDraw.Draw(img)
        for y in range(H):
            k = y / float(H)
            d.line([(0, y), (W, y)], fill=(int(70 + 90 * k), int(80 + 40 * k), int(110 - 40 * k)))
    sw, sh = img.size
    sc = max(W / float(sw), H / float(sh))
    img = img.resize((max(W, int(sw * sc)), max(H, int(sh * sc))))
    l, t = (img.size[0] - W) // 2, (img.size[1] - H) // 2
    img = img.crop((l, t, l + W, t + H)).convert("RGB")
    _BG.clear() if len(_BG) > 6 else None
    _BG[key] = img
    return img.copy()


def _url(img, fmt="PNG"):
    buf = io.BytesIO()
    img.save(buf, fmt, quality=82) if fmt == "JPEG" else img.save(buf, fmt)
    return "data:image/%s;base64," % fmt.lower() + base64.b64encode(buf.getvalue()).decode()


def preview(style, text, fmt, resolution="", bg_path=None, height=440):
    W, H = canvas_size(fmt, resolution)
    sc = height / float(H)
    pw, ph = max(2, int(W * sc)), int(height)
    # малюємо в половинному розмірі кадру (пропорції ті самі, що в DaVinci), потім зменшуємо
    k = max(1.0, H / 960.0)
    rw, rh = int(W / k), int(H / k)
    txt = render(text or "Приклад тексту на відео", style, rw, rh).resize((pw, ph))
    bg = _frame(bg_path, rw, rh).resize((pw, ph))
    words = []
    try:
        words = [w["box"] for w in word_layout(text or "Приклад тексту на відео", style, rw, rh)]
    except Exception:
        words = []
    return {"bg": _url(bg, "JPEG"), "text": _url(txt), "w": pw, "h": ph, "vertical": H > W, "words": words}


if __name__ == "__main__":
    st = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    render(sys.argv[2] if len(sys.argv) > 2 else "Привіт, світе", st, 1080, 1920).save("/tmp/t.png")


# ------------------------------------------------------------------ емодзі біля акцентів
EMOJI_FONTS = [("C:/Windows/Fonts/seguiemj.ttf", (109, 128, 96)),
               ("/System/Library/Fonts/Apple Color Emoji.ttc", (160, 96, 64)),
               ("/usr/share/fonts/truetype/noto/NotoColorEmoji.ttf", (109,)),
               ("/usr/share/fonts/noto/NotoColorEmoji.ttf", (109,))]


def emoji_image(ch):
    """Кольорове емодзі системним шрифтом (Windows — Segoe UI Emoji, Mac — Apple Color Emoji). None, якщо нема."""
    from PIL import Image, ImageDraw, ImageFont
    for path, sizes in EMOJI_FONTS:
        if not Path(path).exists():
            continue
        for sz in sizes:
            try:
                f = ImageFont.truetype(path, sz)
                box = ImageDraw.Draw(Image.new("RGBA", (4, 4))).textbbox((0, 0), ch, font=f, embedded_color=True)
                w, h = box[2] - box[0], box[3] - box[1]
                if w < 4 or h < 4:
                    continue
                im = Image.new("RGBA", (w + 8, h + 8), (0, 0, 0, 0))
                ImageDraw.Draw(im).text((4 - box[0], 4 - box[1]), ch, font=f, embedded_color=True)
                bb = im.getbbox()
                if not bb or (im.getextrema()[3][1] == 0):
                    continue
                return im.crop(bb)
            except Exception:
                continue
    return None


def render_emojis(lines, style, W, H, out_dir):
    """Емодзі над субтитром на час слова-акценту: прозора картинка на весь кадр (окрема доріжка)."""
    out_dir = Path(out_dir)
    st = dict(DEFAULT_STYLE, **(style or {}))
    base = min(W, H)
    px = max(10, int(base * (0.035 + 0.075 * float(st["size"]) / 100.0)))
    res = []
    for i, c in enumerate(lines, 1):
        e = c.get("emoji")
        if not e or c["end"] - c["start"] < 0.15:
            continue
        em = emoji_image(e)
        if em is None:
            continue
        from PIL import Image
        side = int(px * 1.6)
        sc = side / float(max(em.size))
        em = em.resize((max(1, int(em.size[0] * sc)), max(1, int(em.size[1] * sc))), Image.LANCZOS)
        y_text = position_box(st.get("pos", "bottom"), W, H, int(px * 1.5), st.get("y"))
        yv = st.get("y")
        top_like = (float(yv) < 30) if yv not in (None, "") else st.get("pos") == "top"
        y = y_text - em.size[1] - int(px * 0.35) if not top_like else y_text + int(px * 1.9)
        canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        canvas.alpha_composite(em, ((W - em.size[0]) // 2, max(0, y)))
        out_dir.mkdir(parents=True, exist_ok=True)
        p = out_dir / ("svit_emoji_%s.png" % _letters(i))
        canvas.save(p, optimize=True)
        res.append({"start": round(c["start"], 3), "end": round(c["end"], 3), "text": e, "png": str(p)})
    return res
