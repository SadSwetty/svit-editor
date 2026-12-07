"""AI-помічник усередині Svit Editor: відповідає на питання про програму й дивиться журнал.

Знає програму з самого інтерфейсу (усі підписи й підказки index.html — тож довідка ніколи не відстає від
версії), зі «Що нового» і з короткої FAQ нижче. Бачить хвіст журналу цього запуску й останній звіт про збій.
Якщо бачить помилку в коді, а не в налаштуваннях, — радить надіслати журнал розробнику (кнопка в чаті).
Ключ API ніколи не йде в контекст: журнали й налаштування чистяться від sk-ant-…"""
import html.parser
import json
import platform
import re
import time
from pathlib import Path

import engine
import svlog

MODEL = "claude-haiku-5-5"          # швидко й копійки: ~$0.005 за питання
WEB = Path(__file__).resolve().parent / "web"
LOG_MARK = "[[ЖУРНАЛ]]"

FAQ = """
ЧАСТІ ПИТАННЯ (довідка розробника)
• Запуск: Svit Editor відкривається з DaVinci Resolve Studio: Workspace → Scripts → Svit Editor. Якщо відкрити
  інакше — «Svit Editor відкритий не з DaVinci», монтаж не зібрати. Безкоштовний DaVinci (не Studio) скрипти
  зовні не пускає — потрібна Studio.
• Ключ Claude: створюється на platform.claude.com → API Keys → Create Key, починається з sk-ant-. Гроші — на
  балансі Anthropic (Billing). Помилка «credit balance is too low» — поповнити баланс. 401 / invalid x-api-key —
  ключ скопійовано не повністю або видалено.
• Скільки коштує: кошторис видно перед монтажем; витрати за місяць — у налаштуваннях. Найдешевше — модель Haiku,
  без «ретельніше думати», без розпізнавання голосу.
• Відео не видно: у кроці 2 обери відео з Media Pool, з таймлайну або з папки. Якщо Media Pool порожній —
  імпортуй файли в DaVinci.
• Текст / субтитри без стилю, на окремій доріжці «Subtitle»: у Media Pool проєкту немає титру Text+. Перетягни
  Effects → Titles → Text+ у Media Pool. Без нього Svit малює текст картинками в тому ж стилі.
• Текст після монтажу: на екрані результату панель «Текст наживо» — шрифт, колір, розмір, обведення, місце;
  правки одразу йдуть на таймлайн.
• «Розмова» — для інтерв'ю й говорячої голови: ріже паузи, «е-е», повтори, ставить субтитри. Під трек чи
  закадровий голос не вмикається (монтаж іде під трек).
• Монтаж під трек / закадровий голос: блок «Музика» → обери файл, встав текст пісні чи голосу в поле тексту.
• Повільно: перший монтаж довший — завантажуються моделі розпізнавання (одноразово). Розпізнавання голосу
  довге на слабких ПК — вибери меншу модель або вимкни розпізнавання, якщо голос не потрібен.
• Чорні смуги у вертикальному відео: увімкни «Кадрування / зум на весь кадр» у налаштуваннях формату.
• Оновлення приходять самі — жовта смуга вгорі «Доступна нова версія» → «Оновити».
• Журнал: внизу «Журнал роботи», «Надіслати розробнику» — архів журналів іде розробнику (ключ не потрапляє).
• «↺ Скинути все» (двічі) вимикає все додаткове — щоб нічого не витратити випадково.
"""

SYSTEM = """Ти — вбудований помічник програми Svit Editor (AI-монтаж для DaVinci Resolve; автор — Богдан, SadSvit).
Твоя робота — допомогти людині розібратися з програмою: де яка функція, як щось увімкнути чи змінити, чому
вийшло не так. Відповідай мовою людини (за замовчуванням українською), коротко й по ділу: 1–6 речень або
короткий список кроків. Назви кнопок і розділів пиши так, як вони підписані в інтерфейсі (в «лапках»).
Не вигадуй функцій, яких немає в описі інтерфейсу нижче; якщо чогось немає — так і скажи і, якщо доречно,
запропонуй написати побажання розробнику через «Надіслати розробнику».

Ти бачиш хвіст журналу цього запуску. Користуйся ним, коли людина питає «чому не вийшло / що сталося».
• Якщо причина в налаштуваннях, ключі, балансі, DaVinci чи файлах — поясни, як виправити самому.
• Якщо в журналі збій програми (Traceback, «Звіт про збій», «впав», Exception у коді Svit), а не помилка людини —
  скажи простими словами, що бачиш помилку в самій програмі, що це виправить розробник, і в кінці відповіді
  окремим рядком постав рівно {mark} — у чаті з'явиться кнопка, яка надішле журнал розробнику.
Не переказуй журнал цілком, не показуй шляхи файлів без потреби, ніколи не показуй ключі. Технічні подробиці
(назви функцій, рядки коду) — лише якщо людина сама питає.

ОПИС ІНТЕРФЕЙСУ (усі підписи й підказки програми, версія {version}):
{ui}

{faq}
ЩО НОВОГО В ОСТАННІХ ВЕРСІЯХ:
{news}"""


class _UiText(html.parser.HTMLParser):
    SKIP = {"script", "style", "svg", "path"}

    def __init__(self):
        super().__init__()
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
            return
        a = dict(attrs)
        if tag in ("div", "section", "br", "p", "li", "header") and self.out and self.out[-1] != "\n":
            self.out.append("\n")
        if a.get("class") and "ttl" in a["class"].split():
            self.out.append("\n## ")
        for k in ("data-tip", "title", "placeholder"):
            if a.get(k) and len(a[k]) > 3:
                self.out.append(" (%s: %s) " % ("приклад" if k == "placeholder" else "підказка", a[k]))
        if tag == "button":
            self.out.append(" [кнопка ")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "button":
            self.out.append("] ")

    def handle_data(self, d):
        if not self.skip and d.strip():
            self.out.append(d.strip() + " ")


_UI = {}


def ui_text():
    p = WEB / "index.html"
    try:
        mt = p.stat().st_mtime
    except OSError:
        return ""
    if _UI.get("mt") != mt:
        src = p.read_text(encoding="utf-8")
        src = src.split("<script", 1)[0] if "<body" in src.split("<script", 1)[0] else src
        par = _UiText()
        par.feed(src)
        t = "".join(par.out)
        t = re.sub(r"\[кнопка\s*\]", "", t)
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n\s*\n+", "\n", t)
        _UI.update(mt=mt, text=t.strip()[:90000])
    return _UI["text"]


def _news():
    try:
        return (Path(__file__).resolve().parent / "whatsnew.md").read_text(encoding="utf-8")[:6000]
    except OSError:
        return ""


KEY = re.compile(r"sk-ant-[A-Za-z0-9_\-]{6,}")


def clean(s):
    return KEY.sub("sk-ant-…", s or "")


def log_context(settings=None):
    parts = ["Система: %s %s · Python %s" % (platform.system(), platform.release(), platform.python_version())]
    p = svlog.latest("ui")
    if p:
        noisy = ("Слухаю слова", "Наголоси голосом", "Claude бачить", "Fusion #", "[sound] Шукаю")
        lines = [l for l in svlog._tail(p, 1500).splitlines() if not any(n in l for n in noisy)][-260:]
        tail = "\n".join(l[:400] for l in lines)     # довгі рядки (налаштування, відповіді) — обрізати
        parts.append("ЖУРНАЛ ЦЬОГО ЗАПУСКУ (останні рядки):\n" + tail[-30000:])
    d = svlog.latest("davinci")
    if d:
        parts.append("ЖУРНАЛ DAVINCI (останні рядки):\n" + svlog._tail(d, 60)[-6000:])
    try:
        reps = sorted(svlog.LOG_DIR.glob("Svit Editor звіт*.txt"), key=lambda x: x.stat().st_mtime)
        if reps and time.time() - reps[-1].stat().st_mtime < 3 * 86400:
            parts.append("ОСТАННІЙ ЗВІТ ПРО ЗБІЙ (%s):\n%s" % (time.strftime(
                "%d.%m %H:%M", time.localtime(reps[-1].stat().st_mtime)), reps[-1].read_text(
                encoding="utf-8", errors="ignore")[:8000]))
    except OSError:
        pass
    if settings:
        s = {k: v for k, v in settings.items() if "key" not in k.lower() and k not in ("lyrics", "refs")}
        parts.append("ПОТОЧНІ НАЛАШТУВАННЯ: " + json.dumps(s, ensure_ascii=False, default=str)[:5000])
    return clean("\n\n".join(parts))


def ask(history, question, settings=None, version="?", client=None):
    """history: [{"role": "user"|"assistant", "text": …}] (без поточного питання). → {"ok", "text", "send_log", "cost"}"""
    question = (question or "").strip()
    if not question:
        return {"ok": False, "text": ""}
    cfg = engine.load_cfg()
    if client is None:
        if not cfg.get("api_key"):
            return {"ok": False, "text": "Щоб я міг відповідати, встав ключ Claude (той самий, що для монтажу) — "
                                         "вікно ключа відкривається з налаштувань."}
        import anthropic
        client = anthropic.Anthropic(api_key=cfg["api_key"])
    system = SYSTEM.format(mark=LOG_MARK, version=version, ui=ui_text(), faq=FAQ, news=_news())
    msgs = []
    for h in (history or [])[-12:]:
        r = "assistant" if h.get("role") == "assistant" else "user"
        t = clean(str(h.get("text") or ""))[:4000]
        if t and (not msgs or msgs[-1]["role"] != r):
            msgs.append({"role": r, "content": t})
        elif t:
            msgs[-1]["content"] += "\n" + t
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    ctx = log_context(settings)
    msgs.append({"role": "user", "content": [
        {"type": "text", "text": "<контекст програми, людина його не бачить>\n%s\n</контекст>" % ctx},
        {"type": "text", "text": clean(question)[:6000]}]})
    if len(msgs) > 1 and msgs[-2]["role"] == "user":       # два «user» поспіль — злити
        prev = msgs.pop(-2)
        msgs[-1]["content"].insert(0, {"type": "text", "text": prev["content"]})
    try:
        r = client.messages.create(model=MODEL, max_tokens=900,
                                   system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                                   messages=msgs)
    except Exception as e:      # noqa: BLE001
        m = str(e)
        if "credit balance" in m:
            t = "На балансі Claude закінчились гроші — поповни його на platform.claude.com → Billing."
        elif "401" in m or "api-key" in m or "authentication" in m.lower():
            t = "Ключ Claude не підходить — перевір його в налаштуваннях."
        elif "Connection" in m or "timed out" in m.lower():
            t = "Немає зв'язку з Claude — перевір інтернет і спробуй ще раз."
        else:
            t = "Не вдалося отримати відповідь: %s" % clean(m)[:200]
        svlog.log("Помічник: %s" % clean(m)[:300])
        return {"ok": False, "text": t}
    text = "".join(getattr(b, "text", "") for b in r.content).strip()
    send_log = LOG_MARK in text
    text = text.replace(LOG_MARK, "").strip()
    u = getattr(r, "usage", None)
    cost = 0.0
    if u:
        tin = (u.input_tokens or 0) + int(0.1 * (getattr(u, "cache_read_input_tokens", 0) or 0)) + \
            int(1.25 * (getattr(u, "cache_creation_input_tokens", 0) or 0))
        cost = engine.price_of(MODEL, tin, u.output_tokens or 0)
        try:
            engine.add_spend(cost)
        except Exception:       # noqa: BLE001
            pass
    svlog.log("Помічник: питання %d симв., відповідь %d симв.%s, $%.4f" % (
        len(question), len(text), " · радить надіслати журнал" if send_log else "", cost))
    return {"ok": True, "text": text, "send_log": send_log, "cost": round(cost, 4)}
