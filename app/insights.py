"""«Аналіз»: статистика відео автора → правила для наступних монтажів.

Автор кидає скріни статистики з TikTok Studio / Instagram (огляд, утримання, джерела трафіку). Claude витягує з
них цифри, зіставляє з монтажами Svit (що стояло на першій секунді, текст-зачіпка, довжина, темп) і пише короткі
правила саме для цього автора. Правила зберігаються локально (~/.svit-editor/insights.json) і, якщо увімкнено,
додаються в кожен монтаж. Код під автора не змінюється — змінюються лише дані."""
import base64
import json
import re
import time
from pathlib import Path

import engine
import svlog

STORE = engine.HOME / "insights.json"
MAX_VIDEOS = 60

EXTRACT = """Це скріни статистики відео автора з TikTok Studio та/або Instagram (огляд, графік утримання, джерела
трафіку, список відео з переглядами). Витягни все, що реально видно — нічого не вигадуй і не оцінюй «на око».
Один ролик може бути на кількох скрінах — злий в один запис (за назвою/описом/датою/обкладинкою).

Відповідай ТІЛЬКИ JSON:
{"videos": [
  {"platform": "tiktok|instagram|?", "title": "опис / перші слова підпису", "posted": "дата як на скріні або ''",
   "duration_s": null, "views": null, "likes": null, "comments": null, "shares": null, "saves": null,
   "avg_watch_s": null, "full_watch_pct": null, "skip_3s_pct": null, "followers_gained": null,
   "retention": "як падає утримання словами, з секундами (напр. «до 2 с лишилось 60%, рівно до 9 с, обрив на 10 с»)",
   "traffic": "звідки перегляди (Для тебе / профіль / пошук…) коротко",
   "cover": "що на обкладинці / першому кадрі, якщо видно (обличчя крупно, пейзаж, текст на екрані…)",
   "on_screen_text": "текст на екрані, якщо видно"}
], "notes": "що ще корисного видно (загальне по акаунту)"}
Числа — числами (12,3 тис → 12300). Чого не видно — null або ''."""

SUMMARY = """Ти — аналітик коротких відео автора й працюєш у парі з AI-монтажером Svit Editor. Нижче — статистика
його останніх відео (з TikTok/Instagram) і що Svit поставив у монтажах (перший кадр, текст-зачіпка, довжина, темп).

Зроби висновки ТІЛЬКИ з цих даних — не загальні поради з інтернету. Порівнюй ролики між собою: що мають спільного
ті, що тримають (більше переглядів, довший середній перегляд, менше гортань на 1–3 с), і чим відрізняються слабкі.
Дивись на: тип першого кадру (обличчя / силует / пейзаж / дія), текст на екрані (особистий / рядок пісні / без),
довжину, темп, де падає утримання, звідки перегляди. Якщо даних мало (менше 4 роликів) чи різниця не видна —
так і скажи і пиши обережні гіпотези, а не правила.

Відповідай ТІЛЬКИ JSON:
{"rules": "6–12 коротких правил для монтажера — що робити в наступних роликах цього автора, кожне з новою рядка,
   з посиланням на цифри (напр. «- старт з обличчя крупно: середній перегляд 7,1 с проти 3,2 с у пейзажних»)",
 "report": "звіт для автора людською мовою, 5–12 речень: що працює, що ні, де втрачаєш глядача, що спробувати далі",
 "next_tests": ["2–4 конкретні ідеї для A/B тесту зачіпки"]}"""


def load():
    try:
        return json.loads(STORE.read_text(encoding="utf-8"))
    except Exception:       # noqa: BLE001
        return {"videos": [], "rules": "", "report": "", "next_tests": [], "updated": 0}


def save(d):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STORE)


def rules_text():
    d = load()
    return (d.get("rules") or "").strip()


def _img_block(data_url):
    m = re.match(r"data:(image/[a-z+]+);base64,(.*)", data_url or "", re.S)
    if not m:
        return None
    raw = base64.b64decode(m.group(2))
    try:                                         # великі скріни — до 1600 px, щоб не платити за пікселі
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(raw))
        if max(im.size) > 1600:
            im.thumbnail((1600, 1600))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=88)
            raw, mt = buf.getvalue(), "image/jpeg"
        else:
            mt = m.group(1)
    except Exception:       # noqa: BLE001
        mt = m.group(1)
    return {"type": "image", "source": {"type": "base64", "media_type": mt, "data": base64.b64encode(raw).decode()}}


def _json(text):
    t = (text or "").strip()
    t = re.sub(r"^```(json)?|```$", "", t, flags=re.M).strip()
    i, j = t.find("{"), t.rfind("}")
    return json.loads(t[i:j + 1]) if i >= 0 and j > i else {}


def recent_montages(n=30):
    """Що Svit змонтував останнім часом: назви, підписи, текст-зачіпка, перший кадр (оцінка детектора), довжина."""
    out = []
    jobs = sorted((engine.HOME / "jobs").glob("*/current_plan.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in jobs[:12]:
        try:
            plan = json.loads(p.read_text(encoding="utf-8"))
            job = {}
            jp = p.parent / "job.json"
            if jp.exists():
                job = json.loads(jp.read_text(encoding="utf-8"))
        except Exception:       # noqa: BLE001
            continue
        hooks = job.get("hooks") or {}
        when = time.strftime("%d.%m.%Y", time.localtime(p.stat().st_mtime))
        for v in plan.get("videos") or []:
            segs = v.get("segments") or []
            first = ""
            if segs:
                s0 = segs[0]
                sid = str(s0.get("source"))
                h = None
                try:
                    import hook as _hk
                    h = _hk.at([tuple(x) for x in hooks.get(sid) or []], float(s0.get("start", 0)),
                               float(s0.get("start", 0)) + 1.5)
                except Exception:       # noqa: BLE001
                    h = None
                first = ("перший кадр: %s, оцінка зачіпки %d" % (h[2], h[1])) if h else ""
            out.append("- %s · «%s» · %.0f с, шматків %d%s%s%s" % (
                when, v.get("title", ""), float(v.get("duration") or 0), len(segs),
                (" · підпис: " + str(v.get("caption", ""))[:120]) if v.get("caption") else "",
                (" · текст-зачіпка: «%s»" % v["hook_text"]) if v.get("hook_text") else "",
                (" · " + first) if first else ""))
            if len(out) >= n:
                return out
    return out


def analyze(images, note="", on_status=lambda m: None):
    """images: [data:image/...;base64] → оновлене сховище + висновки."""
    cfg = engine.load_cfg()
    if not cfg.get("api_key"):
        raise RuntimeError("Потрібен ключ Claude — встав його в налаштуваннях.")
    import anthropic
    client = anthropic.Anthropic(api_key=cfg["api_key"])
    model = "claude-sonnet-5-5"
    spent = 0.0
    d = load()
    if images:
        on_status("Читаю цифри зі скрінів")
        blocks = [b for b in (_img_block(x) for x in images[:40]) if b]
        content = []
        for i, b in enumerate(blocks, 1):
            content += [{"type": "text", "text": "Скрін %d:" % i}, b]
        content.append({"type": "text", "text": EXTRACT + ("\n\nКоментар автора: " + note if note else "")})
        r = client.messages.create(model=model, max_tokens=6000, messages=[{"role": "user", "content": content}])
        spent += engine.price_of(model, r.usage.input_tokens, r.usage.output_tokens)
        got = _json("".join(getattr(x, "text", "") for x in r.content))
        new = [v for v in got.get("videos") or [] if isinstance(v, dict)]
        stamp = time.strftime("%Y-%m-%d")
        for v in new:
            v["added"] = stamp
            key = (str(v.get("title", ""))[:40].lower(), str(v.get("posted", "")))
            d["videos"] = [x for x in d["videos"] if (str(x.get("title", ""))[:40].lower(), str(x.get("posted", ""))) != key]
            d["videos"].append(v)
        d["videos"] = d["videos"][-MAX_VIDEOS:]
        if got.get("notes"):
            d["account_notes"] = str(got["notes"])[:1500]
        svlog.log("Аналіз: зі скрінів %d прочитано відео %d" % (len(blocks), len(new)))
    if not d["videos"]:
        raise RuntimeError("На скрінах не знайшов статистики відео. Кинь скріни з TikTok Studio / Instagram: "
                           "огляд відео, утримання, джерела трафіку.")
    on_status("Шукаю, що спрацювало")
    vids = d["videos"][-25:]
    mont = recent_montages()
    txt = ("СТАТИСТИКА ВІДЕО (%d):\n%s\n\n%sМОНТАЖІ SVIT (останні; зіставляй за підписом, датою, довжиною — "
           "якщо збіг очевидний):\n%s%s") % (
        len(vids), json.dumps(vids, ensure_ascii=False, indent=0)[:30000],
        ("ЗАГАЛЬНЕ ПО АКАУНТУ: " + d.get("account_notes", "") + "\n\n") if d.get("account_notes") else "",
        "\n".join(mont) or "(немає)", ("\n\nКоментар автора: " + note) if note else "")
    r = client.messages.create(model=model, max_tokens=3000, system=SUMMARY,
                               messages=[{"role": "user", "content": txt}])
    spent += engine.price_of(model, r.usage.input_tokens, r.usage.output_tokens)
    got = _json("".join(getattr(x, "text", "") for x in r.content))
    d["rules"] = str(got.get("rules") or "").strip()[:3000]
    d["report"] = str(got.get("report") or "").strip()[:4000]
    d["next_tests"] = [str(x)[:300] for x in (got.get("next_tests") or [])][:4]
    d["updated"] = time.time()
    save(d)
    try:
        engine.add_spend(spent)
    except Exception:       # noqa: BLE001
        pass
    svlog.log("Аналіз: відео в базі %d, правил %d рядків, $%.3f" % (len(d["videos"]), d["rules"].count("\n") + 1, spent))
    return dict(d, cost=round(spent, 3))
