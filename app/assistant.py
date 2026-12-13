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
• Тип монтажу (рядок «Тип» у блоці 1): Svit сам слухає матеріал і пише «розпізнав сам: …» — розмова, ліпсінк /
  кліп під трек, концерт, влог, нарізка. «Змінити» — вибрати вручну (або «Тренд»), «Авто» — повернути. Під тип
  Svit сам вмикає потрібне, а в «Розширених налаштуваннях» показує лише те, що стосується цього відео.
• Розширені налаштування — 6 вкладок: «Картинка» (формат, fps, якість, колір, кольорова група, Adjustment Clip),
  «Ефекти» (зум, ефекти, дрімі, halation, переходи, вінтаж), «Звук» (ліпсінк і трек у відео; для розмови — «Звук з
  мікрофона», «Музика під голос», м'які склейки, мат), «Текст» (слова пісні, субтитри, «Слів у титрі», стиль),
  «Монтаж» (темп, cinematic, історія за змістом; для розмови — стиснути думку, паузи, дублі, перебивки; розпізнавання,
  модель Claude), «Результат» (кількість, розміщення, експорт).
• Окремий мікрофон: «Звук» → «Звук з мікрофона» (або просто трек — Svit сам впізнає, що це голос).
  «Мій таймлайн» → «Субтитри під мої склейки» ставить титри під те, як людина сама перерізала розмову ($0).
• Колір: «Картинка» → «Кольорова група на монтаж» і «Adjustment Clip на кожну склейку» (потрібен Adjustment Clip у Media Pool).
• Як користуватись: кнопка «?» вгорі — покрокова інструкція.
• Замінити / оновити текст без нового монтажу (у т.ч. після оновлення чи перезапуску програми): відкрий у DaVinci
  таймлайн монтажу → «Мій таймлайн» → «Оновити текст на цьому таймлайні» ($0). Або просто скажи помічнику
  «онови текст на цьому таймлайні» — він зробить сам (дія run_action retext).
• Svit вчиться з правок автора: перед кожним монтажем порівнює свої попередні таймлайни з тим, що людина змінила
  в DaVinci (видалені, вкорочені, додані кліпи, переписаний текст), і передає це Claude як правила. Безкоштовно.
• Текст після монтажу: на екрані результату панель «Текст наживо» — шрифт, колір, розмір, обведення, місце;
  правки одразу йдуть на таймлайн.
• Розмова — для інтерв'ю й говорячої голови: ріже паузи, «е-е», повтори, ставить субтитри. Якщо трек — це запис
  мікрофона, Svit бере голос з нього; якщо пісня — монтує під трек.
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
Ти можеш сам міняти налаштування програми інструментом change_settings — це безкоштовно і одразу видно в
програмі (а якщо монтаж уже зібрано — текст на таймлайні оновиться сам). Коли людина просить щось змінити
(«текст вище», «зроби жовтим», «3 відео по 15 секунд», «увімкни текст-зачіпку»), — не пояснюй, де це клацнути,
а зміни сам і коротко скажи, що зробив. Платні дії (сам монтаж, аналіз, розпізнавання) не запускай — запропонуй
людині натиснути кнопку. Якщо не впевнений, що саме змінити, — перепитай. Коли людина просить оновити /
замінити / виправити текст на вже готовому таймлайні — не пояснюй кроки, а виклич run_action з action=retext.
Не переказуй журнал цілком, не показуй шляхи файлів без потреби, ніколи не показуй ключі. Технічні подробиці
(назви функцій, рядки коду) — лише якщо людина сама питає.

ОПИС ІНТЕРФЕЙСУ (усі підписи й підказки програми, версія {version}):
{ui}

{faq}
ЩО НОВОГО В ОСТАННІХ ВЕРСІЯХ:
{news}"""



# ---------------------------------------------------------------- дії: помічник сам міняє налаштування
SETTABLE = {
    "text_style.y": ("int", 0, 100, "висота тексту: 0 верх … 100 низ (центр блоку)"),
    "text_style.pos": ("enum", ["top", "center", "bottom"], "пресет місця тексту (скидає висоту)"),
    "text_style.size": ("int", 0, 100, "розмір тексту"),
    "text_style.color": ("color", "колір тексту #RRGGBB"),
    "text_style.accent": ("color", "колір ключових слів #RRGGBB"),
    "text_style.outline": ("int", 0, 100, "обведення"),
    "text_style.shadow": ("int", 0, 100, "тінь"),
    "text_style.glow": ("int", 0, 100, "світіння"),
    "text_style.rap": ("int", 0, 100, "реперський стиль тексту"),
    "text_style.font": ("str", "шрифт — назва, як у списку шрифтів (напр. «Georgia»)"),
    "text_style.anim": ("enum", ["none", "fade", "rise", "drop", "slide_l", "slide_r", "pop", "zoom_in", "blur", "spin", "bounce", "flicker", "stretch", "float", "sway", "drift", "pulse", "breathe", "push", "shake", "wave", "glitch", "heartbeat", "neon", "tilt", "rise_float", "fall_out", "w_pop", "w_rise", "w_drop", "w_fade", "w_blur", "w_zoom", "w_spin", "w_bounce", "w_type", "w_karaoke"], "анімація тексту"),
    "lyrics_upper": ("bool", "текст ВЕЛИКИМИ літерами"),
    "subtitles": ("bool", "субтитри / текст на відео"),
    "text_mode": ("enum", ["svit", "img", "srt"], "як ставити текст: Text+ / картинкою / субтитри DaVinci"),
    "format": ("enum", ["9:16", "4:5", "1:1", "4:3", "16:9", "src"], "формат кадру"),
    "res": ("enum", ["src", "hd", "4k"], "роздільність"),
    "num": ("int", 1, 20, "скільки відео зробити"),
    "dur_mode": ("enum", ["auto", "custom"], "тривалість: авто / вручну"),
    "dur_custom": ("int", 5, 180, "тривалість кожного відео, с (разом з dur_mode=custom)"),
    "layout": ("enum", ["one", "separate"], "усе на одному таймлайні / кожне окремо"),
    "pace": ("enum", ["slow", "normal", "fast"], "темп монтажу"),
    "music_vol": ("int", 0, 100, "гучність треку"),
    "zoom_crop": ("bool", "кадрування під формат"),
    "zoom_dynamic": ("bool", "динамічний зум"),
    "zoom_strength": ("int", 0, 100, "сила зуму"),
    "fx_on": ("bool", "ефекти"), "tr_on": ("bool", "переходи"),
    "tr_speed": ("int", 0, 100, "швидкість переходів"),
    "hook_text": ("bool", "текст-зачіпка на перші 2–3 с"),
    "hook_variants": ("enum", [0, 2, 3], "варіанти зачіпки: 0 — одна версія"),
    "insights_on": ("bool", "враховувати правила з «Аналізу»"),
    "kind": ("enum", ["auto", "talk", "promo", "concert", "vlog", "trend", "plain"],
             "тип монтажу: auto — Svit розпізнає сам; talk розмова, promo ліпсінк/кліп під трек, concert, vlog, trend, plain нарізка"),
    "transcribe": ("bool", "розпізнавати голос у відео"),
    "think_deep": ("bool", "Claude думає ретельніше (дорожче)"),
}

COLORS = {"біл": "#FFFFFF", "жовт": "#FFD23F", "салат": "#E2F55C", "лайм": "#E2F55C", "черв": "#E0352B",
          "помаран": "#FF8A3D", "оранж": "#FF8A3D", "рожев": "#F27BB8", "фіолет": "#A78BFA", "бузк": "#A78BFA",
          "син": "#2B4BE0", "блакит": "#4FD1D9", "зелен": "#6FD27A", "чорн": "#111111", "кремов": "#EDE3CC",
          "беж": "#EDE3CC", "золот": "#F2C94C", "сір": "#9A9A9A"}


def clean_changes(ch):
    """Лише відомі ключі, правильні типи й межі — помічник не зламає налаштування."""
    out = {}
    for k, v in (ch or {}).items():
        spec = SETTABLE.get(k)
        if not spec:
            continue
        t = spec[0]
        try:
            if t == "int":
                out[k] = int(max(spec[1], min(spec[2], round(float(v)))))
            elif t == "bool":
                out[k] = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "так", "on", "yes")
            elif t == "enum":
                vv = int(v) if isinstance(spec[1][0], int) else str(v)
                if vv in spec[1]:
                    out[k] = vv
            elif t == "color":
                m = re.fullmatch(r"#?([0-9a-fA-F]{6})", str(v).strip())
                if m:
                    out[k] = "#" + m.group(1).upper()
            else:
                out[k] = str(v)[:80]
        except (TypeError, ValueError):
            continue
    if out.get("text_style.pos"):
        out.setdefault("text_style.y", None)
    if "dur_custom" in out:
        out["dur_mode"] = "custom"
    return out


def _cur_y(ts):
    y = (ts or {}).get("y")
    if y not in (None, ""):
        return float(y)
    return {"top": 12, "center": 50, "bottom": 80}.get((ts or {}).get("pos") or "bottom", 80)


QWORDS = re.compile(r"\b(чому|як |де |що |навіщо|скільки|можна|можеш|поясни|розкажи|допоможи|не працю|помилк)", re.I)


OTHER = re.compile(r"(шрифт|анімац|ефект|перехід|переход|зум|музик|трек|гучн|лук|обвед|тін|світін|стил|агент|темп|"
                   r"ключов|акцент|шрифт|монтаж|змонтуй|рендер|експорт|аналіз|розпізна|мов[аиу]\b|font|anim)", re.I)


RETEXT = re.compile(r"(онови|оновити|заміни|замінити|перестав|переклади|постав заново|виправ|пофікс|зроби це)"
                    r".{0,40}(текс|титр|субтитр|слова)|(текс|титр|субтитр).{0,40}(на (цьому |моєму |відкритому )?таймлайн|"
                    r"без (нового )?монтаж)|(на цьому|з тим самим).{0,30}(таймлайн|текст)", re.I)


def quick(q, settings):
    """Прості команди без Claude — безкоштовно. → (changes, відповідь) або None."""
    t = " " + q.lower().replace("ʼ", "'").strip() + " "
    if len(t) < 110 and re.search(r"(субтитр|титр|текст).{0,40}(під|по) (мо[їя]|ці|цих|нов)\w* (склейк|нарізк|монтаж)|"
                                  r"(склейк|нарізк).{0,30}(субтитр|титр)", t) and not re.search(r"\b(чому|навіщо)\b", t):
        return {}, "Ставлю субтитри під склейки відкритого таймлайну — без Claude.", "subs_here"
    if len(t) < 110 and RETEXT.search(t) and not re.search(r"\b(чому|навіщо|скільки)\b", t):
        return {}, "Оновлюю текст на відкритому таймлайні — без нового монтажу і без Claude.", "retext"
    if len(t) > 90 or QWORDS.search(t) or OTHER.search(t):
        return None
    ts = (settings or {}).get("text_style") or {}
    ch, said = {}, []
    num = lambda: [float(x.replace(",", ".")) for x in re.findall(r"\d+(?:[.,]\d+)?", t)]
    if "текст" in t or "титр" in t or "субтитр" in t or "напис" in t or re.search(r"\b(вище|нижче)\b", t):
        if re.search(r"\b(вище|піднім|підійм|вгору)", t):
            ch["text_style.y"] = max(0, _cur_y(ts) - (num()[0] if num() else 10))
            said.append("підняв текст")
        elif re.search(r"\b(нижче|опуст|вниз\b)", t):
            ch["text_style.y"] = min(100, _cur_y(ts) + (num()[0] if num() else 10))
            said.append("опустив текст")
        elif re.search(r"висот", t) and num():
            ch["text_style.y"] = num()[0]
            said.append("висота тексту %d" % num()[0])
        elif re.search(r"по центру|в центр|посередині", t):
            ch["text_style.pos"] = "center"
            said.append("текст по центру")
        elif re.search(r"зверху|вгорі|нагорі|наверх", t):
            ch["text_style.pos"] = "top"
            said.append("текст зверху")
        elif re.search(r"знизу|внизу|донизу", t):
            ch["text_style.pos"] = "bottom"
            said.append("текст знизу")
        if re.search(r"\b(більш|збільш|крупніш|великий)", t) and "літер" not in t:
            ch["text_style.size"] = min(100, float(ts.get("size", 50)) + 10)
            said.append("збільшив текст")
        elif re.search(r"\b(менш|зменш|дрібніш|маленьк)", t):
            ch["text_style.size"] = max(0, float(ts.get("size", 50)) - 10)
            said.append("зменшив текст")
        elif re.search(r"розмір", t) and num():
            ch["text_style.size"] = num()[0]
            said.append("розмір %d" % num()[0])
        for stem, hx in COLORS.items():
            if re.search(r"\b" + stem + r"(?!ьш)", t) and not re.search(r"(ключов|акцент)", t):
                ch["text_style.color"] = hx
                said.append("змінив колір")
                break
        if re.search(r"великими літерами|капс|caps", t):
            ch["lyrics_upper"] = not re.search(r"\b(не|без|прибери|вимкни)\b", t)
            said.append("великі літери" if ch["lyrics_upper"] else "звичайні літери")
    m = re.search(r"\b(9[:/]16|16[:/]9|1[:/]1|4[:/]5|4[:/]3)\b", t)
    if m:
        ch["format"] = m.group(1).replace("/", ":")
        said.append("формат " + ch["format"])
    elif re.search(r"\bвертикальн", t):
        ch["format"] = "9:16"
        said.append("формат 9:16")
    elif re.search(r"\bгоризонтальн", t):
        ch["format"] = "16:9"
        said.append("формат 16:9")
    elif re.search(r"\bквадрат", t):
        ch["format"] = "1:1"
        said.append("формат 1:1")
    m = re.search(r"\b(\d{1,2})\s*(відео|ролик|версі|штук)", t)
    if m and not re.search(r"варіант", t):
        ch["num"] = int(m.group(1))
        said.append("%s відео" % m.group(1))
    m = re.search(r"\b(?:по|на|тривалість|довжин\w*)\s*(\d{1,3})\s*(?:с\b|сек)", t)
    if m:
        ch["dur_custom"] = int(m.group(1))
        said.append("по %s с" % m.group(1))
    on = not re.search(r"\b(вимкни|вимкн|прибери|без|не треба|відключи)\b", t)
    if re.search(r"текст[- ]зачіпк", t):
        ch["hook_text"] = on
        said.append("текст-зачіпка " + ("увімкнена" if on else "вимкнена"))
    elif re.search(r"субтитр", t) and re.search(r"(увімкни|вимкни|прибери|додай|без)", t) and not said:
        ch["subtitles"] = on
        said.append("субтитри " + ("увімкнені" if on else "вимкнені"))
    m = re.search(r"\b([23])\s*варіант", t)
    if m:
        ch["hook_variants"] = int(m.group(1))
        said.append("%s варіанти зачіпки" % m.group(1))
    ch = clean_changes(ch)
    if not ch:
        return None
    return ch, "Готово: " + ", ".join(said) + "."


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
    q = quick(question, settings)
    if q:
        act = q[2] if len(q) > 2 else ""
        svlog.log("Помічник (безкоштовно, без Claude): «%s» → %s %s" % (question[:80], json.dumps(q[0], ensure_ascii=False), act))
        return {"ok": True, "text": q[1], "send_log": False, "cost": 0, "changes": q[0], "free": True, "action": act}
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
    tool = {"name": "change_settings",
            "description": "Змінити налаштування Svit Editor (безкоштовно, одразу). Ключі й значення:\n" +
                           "\n".join("%s — %s%s" % (k, v[-1], (" " + str(v[1])) if v[0] == "enum" else
                                                    (" (%d–%d)" % (v[1], v[2]) if v[0] == "int" else ""))
                                      for k, v in SETTABLE.items()),
            "input_schema": {"type": "object", "properties": {
                "changes": {"type": "object", "description": "ключ → нове значення"}},
                "required": ["changes"]}}
    tool2 = {"name": "run_action",
             "description": "Виконати безкоштовну дію в програмі. retext — «Оновити текст»: заново поставити слова пісні / "
                            "субтитри з поточним стилем на таймлайн монтажу, відкритий зараз у DaVinci (без Claude, $0, "
                            "працює і для монтажів, зроблених до перезапуску чи оновлення програми). subs_here — «Субтитри під мої "
                            "склейки»: людина сама перерізала розмову, і титри треба поставити під нові склейки відкритого "
                            "таймлайну ($0).",
             "input_schema": {"type": "object", "properties": {"action": {"type": "string", "enum": ["retext", "subs_here"]}},
                              "required": ["action"]}}
    try:
        r = client.messages.create(model=MODEL, max_tokens=900,
                                   system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
                                   tools=[tool, tool2], messages=msgs)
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
    text = "".join(getattr(b, "text", "") or "" for b in r.content if getattr(b, "type", "text") == "text").strip()
    changes = {}
    for b in r.content:
        if getattr(b, "type", "") == "tool_use" and getattr(b, "name", "") == "change_settings":
            changes.update(clean_changes((getattr(b, "input", None) or {}).get("changes")))
    action = ""
    for b in r.content:
        if getattr(b, "type", "") == "tool_use" and getattr(b, "name", "") == "run_action":
            a_ = (getattr(b, "input", None) or {}).get("action")
            action = a_ if a_ in ("retext", "subs_here") else action
    if action and not text:
        text = "Оновлюю текст на відкритому таймлайні."
    if changes and not text:
        text = "Готово — змінив: " + ", ".join(SETTABLE[k][-1].split(" —")[0].split(":")[0] for k in changes if k in SETTABLE) + "."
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
    svlog.log("Помічник: «%s» → %d симв.%s, $%.4f" % (
        clean(question)[:160], len(text), " · радить надіслати журнал" if send_log else "", cost))
    if changes:
        svlog.log("Помічник змінив: %s" % json.dumps(changes, ensure_ascii=False))
    return {"ok": True, "text": text, "send_log": send_log, "cost": round(cost, 4), "changes": changes,
            "action": action}
