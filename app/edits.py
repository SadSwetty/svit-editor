"""«Мої правки»: Svit порівнює свої таймлайни з тим, що автор з ними зробив у DaVinci, і вчиться.

Перед кожним монтажем (і при «Надіслати розробнику») беремо зі сховища зроблені монтажі, просимо DaVinci віддати,
що зараз стоїть на їхніх таймлайнах, і порівнюємо з планом: які шматки автор видалив (якої крупності, з ліпсінком
чи ні, на старті чи в кінці), на скільки вкоротив/подовжив, які кліпи додав сам, як змінив довжину роликів і текст.
Із цього — короткі правила для Claude. Нічого платного: лише порівняння."""
import json
import time
from pathlib import Path

import engine
import svlog

STORE = engine.HOME / "edits.json"


VER = 3          # 1.7.72 рахував позицію в джерелі неправильно — його висновки викидаємо


def load():
    try:
        d = json.loads(STORE.read_text(encoding="utf-8"))
        if d.get("v") != VER:
            return {"timelines": {}, "rules": "", "updated": 0, "v": VER}
        return d
    except Exception:       # noqa: BLE001
        return {"timelines": {}, "rules": "", "updated": 0, "v": VER}


def save(d):
    d["v"] = VER
    STORE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STORE)


def rules_text():
    return (load().get("rules") or "").strip()


def _plan_segments(build):
    """План монтажу: шматки з назвою файлу й моментом у джерелі (з урахуванням обрізаних кліпів)."""
    job_dir = Path(build.get("job") or "")
    try:
        job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
    except Exception:       # noqa: BLE001
        return None
    srcs = {int(s["id"]): s for s in job.get("sources", []) if "id" in s}
    hooks = job.get("hooks") or {}
    out = []
    for vi, v in enumerate((build.get("plan") or {}).get("videos") or []):
        segs = v.get("segments") or []
        for k, sg in enumerate(segs):
            src = srcs.get(int(sg.get("source", 0) or 0))
            if not src:
                continue
            off = float(src.get("offset") or 0)
            h = None
            try:
                import hook as _hk
                h = _hk.at([tuple(x) for x in hooks.get(str(src["id"])) or []], float(sg["start"]), float(sg["start"]) + 1.0)
            except Exception:       # noqa: BLE001
                h = None
            out.append({"v": vi, "k": k, "n": len(segs), "name": src.get("name", ""), "a": float(sg["start"]) + off,
                        "b": float(sg["end"]) + off, "shot": sg.get("shot") or "", "sync": bool(sg.get("sync")),
                        "hook": h[1] if h else None, "title": v.get("title", ""), "vdur": float(v.get("duration") or 0)})
    texts = []
    pl = build.get("plan") or {}
    for it in (pl.get("text_all") or []) or [t for v in pl.get("videos") or [] for t in (v.get("text") or [])]:
        texts.append({"start": float(it["start"]), "end": float(it["end"]), "text": str(it.get("text", ""))})
    return {"segs": out, "texts": texts, "layout": build.get("layout", "one")}


def compare(build, dump):
    """Один монтаж: план проти того, що зараз на таймлайні(ах). → dict із фактами або None, якщо даних нема."""
    plan = _plan_segments(build)
    if not plan or not dump:
        return None
    def collect(scale):
        out = []
        for tname, d in dump.items():
            fps = float(d.get("fps") or 25)
            for nm, a, b, lo, sfps in d.get("video") or []:
                if lo is None:
                    continue
                # DaVinci віддає LeftOffset у кадрах таймлайну (журнал 12.12: Sony 23.976 у таймлайні 25 — з поділом
                # на частоту джерела позиція «пливла» на 4%, і майже всі шматки виглядали видаленими й доданими).
                # Пробуємо обидва прочитання й беремо те, з яким план збігається краще.
                s0 = lo / float(fps if scale == "tl" else (sfps or fps))
                out.append({"tl": tname, "name": nm, "a": s0, "b": s0 + (b - a) / fps, "t0": a / fps,
                            "dur": (b - a) / fps})
        return out

    def match(items):
        used, matched, cursor = set(), {}, {}
        for j, sg in enumerate(plan["segs"]):
            cands = []
            for i, it in enumerate(items):
                if i in used or it["name"] != sg["name"]:
                    continue
                ov = min(it["b"], sg["b"]) - max(it["a"], sg["a"])
                if ov > 0.3 * (sg["b"] - sg["a"]):
                    cands.append((it["tl"], it["t0"], -ov, i))
            if not cands:
                continue
            # той самий момент джерела може стояти в плані двічі — беремо найближчий наступний по таймлайну
            after = [c for c in cands if c[1] >= cursor.get(c[0], -1e9) - 0.05]
            c = min(after or cands, key=lambda c: (c[1], c[2]))
            used.add(c[3])
            matched[j] = c[3]
            cursor[c[0]] = c[1]
        return used, matched

    best = None
    for scale in ("tl", "src"):
        items_ = collect(scale)
        used_, matched_ = match(items_)
        if best is None or len(matched_) > len(best[2]):
            best = (items_, used_, matched_)
    items, used, matched = best
    if not items:
        return None
    if len(matched) < 0.3 * max(1, len(plan["segs"])):
        return None                                     # таймлайн перебудовано повністю — не порівнюємо
    deleted = [plan["segs"][j] for j in range(len(plan["segs"])) if j not in matched]
    # розрізи бритвою (журнал 16.12: автор різав кліпи під межі своїх Adjustment Clip — «C3156 24:02–24:03»)
    # не є новими кліпами: шматок того самого файлу впритул по таймлайну й без розриву в джерелі — частина
    # того ж шматка плану. Межі шматка рахуємо по всіх його частинах.
    ext = {j: dict(items[i]) for j, i in matched.items()}
    grew = True
    while grew:
        grew = False
        for i, it in enumerate(items):
            if i in used:
                continue
            for j, e in ext.items():
                if e["tl"] != it["tl"] or e["name"] != it["name"]:
                    continue
                after = abs(it["t0"] - (e["t0"] + e["dur"])) < 0.05 and abs(it["a"] - e["b"]) < 0.09
                before = abs(e["t0"] - (it["t0"] + it["dur"])) < 0.05 and abs(e["a"] - it["b"]) < 0.09
                if after or before:
                    e["a"], e["b"] = min(e["a"], it["a"]), max(e["b"], it["b"])
                    e["t0"] = min(e["t0"], it["t0"]); e["dur"] += it["dur"]
                    used.add(i); grew = True
                    break
    trims = []
    for j in matched:
        sg, it = plan["segs"][j], ext[j]
        trims.append((it["a"] - sg["a"], (it["b"] - sg["b"]), (it["dur"]) - (sg["b"] - sg["a"]), sg))
    added = [it for i, it in enumerate(items) if i not in used]
    gone_names = {d["name"] for d in deleted}
    twin = [a_ for a_ in added if a_["name"] in gone_names]
    if len(twin) >= 3 and len(twin) >= 0.5 * len(added) and len(deleted) >= 0.1 * len(plan["segs"]):
        # «видалив шматок з C3116 і додав шматок з C3116» масово — майже напевно не впізнали, а не правки
        return {"unsure": True, "plan_n": len(plan["segs"]), "kept": len(matched), "deleted": deleted, "added": added}
    order = [plan["segs"][j]["v"] * 1000 + plan["segs"][j]["k"] for j, i in sorted(matched.items(), key=lambda x: (items[x[1]]["tl"], items[x[1]]["t0"]))]
    inv = sum(1 for x, y in zip(order, order[1:]) if y < x)
    # тексти. Порівнюємо як набори рядків, а не «по номеру»: після видалених титрів пари зсувались, і новий
    # титр автора (DaVinci називає його «Custom Title») виглядав як «переписав «Поміж трав» → «Custom Title»».
    t_now = [t for d in dump.values() for t in d.get("text") or []]
    tfps = float(next(iter(dump.values())).get("fps") or 25)
    t0 = float(next(iter(dump.values())).get("start") or 0)
    norm = lambda x: " ".join(str(x or "").replace("*", "").replace(" / ", " ").lower().split())
    DEFAULT = ("custom title", "text+", "fusion title", "basic title", "title", "")
    plan_set = {norm(t["text"]) for t in plan["texts"]}
    now_txt = [norm(t[2]) for t in t_now if not str(t[2] or "").startswith(("Text+", "svit_line"))]
    own = [n for n in now_txt if n not in plan_set and n not in DEFAULT]
    own_default = sum(1 for n in now_txt if n in DEFAULT)
    edited = []                                          # «переписав» — лише коли видно і зниклий, і новий рядок
    gone = [t["text"] for t in plan["texts"] if norm(t["text"]) not in set(now_txt)]
    if own and gone and len(own) <= len(gone):
        edited = list(zip(gone, own))[:8]
    moved = []
    if t_now and plan["texts"] and len(t_now) == len(plan["texts"]):
        for t, p in zip(sorted(t_now), plan["texts"]):
            moved.append((t[0] - t0) / tfps - p["start"])
    # Adjustment Clip, які автор ставить сам: скільки їхніх меж стоїть рівно на склейках V1 (±1 кадр) і чи вони
    # над текстом (тоді ефект — напр. Analog Damage — псує й титри)
    adj_n = adj_on_cuts = adj_over_text = 0
    for d in dump.values():
        cuts = sorted({v[1] for v in d.get("video") or []} | {v[2] for v in d.get("video") or []})
        tt = d.get("text_tracks") or []
        for a_, b_, tr_ in d.get("adj") or []:
            adj_n += 1
            near = lambda f: any(abs(f - c) <= 1 for c in cuts)
            adj_on_cuts += 1 if (near(a_) and near(b_)) else 0
            adj_over_text += 1 if (tt and tr_ > min(tt)) else 0
    return {"adj_n": adj_n, "adj_on_cuts": adj_on_cuts, "adj_over_text": adj_over_text,
            "plan_n": len(plan["segs"]), "kept": len(matched), "deleted": deleted, "trims": trims, "added": added,
            "reorder": inv, "text_plan": len(plan["texts"]), "text_now": len(t_now) - own_default, "text_edited": edited[:8],
            "text_own_default": own_default,
            "text_shift": (sum(moved) / len(moved)) if moved else 0.0}


def suggest(facts):
    """Що автор робить руками після кожного монтажу і що Svit уміє сам → {налаштування: пояснення}."""
    facts = [f for f in facts if f and not f.get("unsure")]
    n = sum(f.get("adj_n", 0) for f in facts)
    on = sum(f.get("adj_on_cuts", 0) for f in facts)
    out = {}
    if n >= 4 and on >= 0.6 * n:
        out["color_cuts"] = ("ти сам ставиш Adjustment Clip на кожну склейку (%d з %d) — тепер Svit ставить їх сам "
                             "на доріжку «Svit Color» під текстом, ефекти на них не чіпають титри" % (on, n))
    return out


def summarize(facts):
    """Кілька монтажів → правила для Claude (і рядок у журнал)."""
    unsure = [f for f in facts if f and f.get("unsure")]
    facts = [f for f in facts if f and not f.get("unsure")]
    if not facts:
        return "", ("не впізнав %d монтаж(і) — висновків не роблю" % len(unsure)) if unsure else ""
    P = sum(f["plan_n"] for f in facts)
    dels = [d for f in facts for d in f["deleted"]]
    trims = [t for f in facts for t in f["trims"]]
    added = [a for f in facts for a in f["added"]]
    rules, log = [], []
    changed = len(dels) + len(added) + sum(1 for t in trims if abs(t[2]) > 0.12)
    log.append("монтажів %d, шматків у плані %d: видалив %d, додав своїх %d, змінив довжину %d" % (
        len(facts), P, len(dels), len(added), sum(1 for t in trims if abs(t[2]) > 0.12)))
    if changed == 0:
        rules.append("- Автор лишав попередні монтажі як є — продовжуй у тому ж стилі.")
        return "\n".join(rules), "; ".join(log)
    if dels:
        by = {}
        for d in dels:
            k = d["shot"] or "?"
            by[k] = by.get(k, 0) + 1
        tot = {}
        for f in facts:
            pass
        share = len(dels) / float(P)
        top = sorted(by.items(), key=lambda x: -x[1])
        log.append("видалені за крупністю: " + ", ".join("%s %d" % kv for kv in top))
        if share >= 0.08:
            rules.append("- Автор видаляє %d%% твоїх шматків — бери менше й сильніше: кожен шматок має бути потрібним." % round(100 * share))
        for shot, n in top[:2]:
            if n >= 3 and shot in ("wide", "detail", "medium", "close"):
                nm = {"wide": "загальні плани", "detail": "деталі", "medium": "середні плани", "close": "крупні плани"}[shot]
                rules.append("- Найчастіше видаляє %s (%d разів) — став їх рідше й коротше." % (nm, n))
        first = [d for d in dels if d["k"] == 0]
        if first:
            rules.append("- Перший шматок ролика видалено %d раз(и) — старт слабкий: починай одразу з героя в дії." % len(first))
        last = [d for d in dels if d["k"] == d["n"] - 1]
        if len(last) >= 2:
            rules.append("- Останні шматки видаляє (%d) — кінець затягнутий, закінчуй раніше, на сильному моменті." % len(last))
        ns = [d for d in dels if not d["sync"]]
        if len(ns) >= 3 and len(ns) > 0.75 * len(dels):
            rules.append("- Видаляє переважно перебивки без ліпсінку (%d з %d) — більше кадрів, де співає в камеру." % (len(ns), len(dels)))
        lowh = [d for d in dels if d["hook"] is not None and d["hook"] < 40]
        if len(lowh) >= 3:
            rules.append("- Видалені шматки здебільшого без героя в кадрі (оцінка зачіпки < 40) — уникай порожніх кадрів.")
    if trims:
        import statistics
        head = [t[0] for t in trims if abs(t[0]) > 0.04]
        dd = [t[2] for t in trims if abs(t[2]) > 0.12]
        if len(head) >= 3:
            m = statistics.median(head)
            log.append("зсув початку шматків: медіана %+.2f с (%d)" % (m, len(head)))
            if m > 0.08:
                rules.append("- Початки шматків автор зрізає в середньому на %.2f с — заходь у дію пізніше, без «розгону»." % m)
            elif m < -0.08:
                rules.append("- Початки шматків автор відкриває раніше на %.2f с — не ріж дію зарано." % -m)
        if len(dd) >= 3:
            m = statistics.median(dd)
            log.append("зміна довжини шматків: медіана %+.2f с (%d)" % (m, len(dd)))
            if m < -0.1:
                rules.append("- Шматки вкорочує (медіана %.2f с) — темп швидший, коротші склейки." % m)
            elif m > 0.1:
                rules.append("- Шматки подовжує (медіана +%.2f с) — давай кадрам подихати, менше дрібних склейок." % m)
    if added:
        names = {}
        for a in added:
            names[a["name"]] = names.get(a["name"], 0) + 1
        log.append("додав свої кліпи: " + ", ".join("%s×%d" % kv for kv in list(names.items())[:6]))
        top_add = sorted(names.items(), key=lambda x: -x[1])[:3]
        rules.append("- Автор сам додає кліпи, яких ти не брав: %s — частіше бери ці джерела." % ", ".join(n for n, _ in top_add))
    if any(f["reorder"] >= max(3, 0.08 * f["kept"]) for f in facts):
        rules.append("- Автор переставляв шматки місцями — продумуй порядок: наростання до кульмінації.")
    te = [e for f in facts for e in f["text_edited"]]
    tdrop = sum(max(0, f["text_plan"] - f["text_now"]) for f in facts if f["text_now"])
    if te:
        log.append("переписав титри: " + " | ".join("«%s»→«%s»" % e for e in te[:4]))
        rules.append("- Автор переписував текст титрів (напр. «%s» → «%s») — пиши так, як він." % te[0])
    # зовсім мало змін (лише розрізи під свої ефекти) — нічого не «вчимо»
    tplan = sum(f["text_plan"] for f in facts if f["text_now"])
    if tdrop >= 3:
        log.append("видалив титрів %d з %d" % (tdrop, tplan))
        if tplan and tdrop >= 0.3 * tplan:
            rules.append("- Автор прибирає багато титрів (%d з %d) — став текст рідше, лише на найсильніших рядках." % (tdrop, tplan))
    if sum(f.get("text_own_default", 0) for f in facts):
        log.append("додав свої титри Text+: %d" % sum(f.get("text_own_default", 0) for f in facts))
    sh = [f["text_shift"] for f in facts if abs(f["text_shift"]) > 0.08]
    if sh:
        log.append("зсунув текст у часі в середньому на %+.2f с" % (sum(sh) / len(sh)))
    return "\n".join(rules), "; ".join(log)


def learn(bridge, builds, log=svlog.log, timeout=60):
    """Порівняти останні монтажі з таймлайнами в DaVinci і оновити правила. Дешево: без Claude."""
    d = load()
    recent = [b for b in builds if b.get("timelines") and b.get("job")][-8:]
    if not recent:
        return d.get("rules", "")
    names = sorted({n for b in recent for n in b["timelines"]})
    try:
        dump = (bridge.send("timeline_dump", {"timelines": names}, timeout=timeout) or {}).get("timelines") or {}
    except Exception as e:      # noqa: BLE001
        log("Мої правки: DaVinci не віддав таймлайни: %r" % (e,))
        return d.get("rules", "")
    facts = []
    for b in recent:
        sub = {n: dump[n] for n in b["timelines"] if n in dump}
        if not sub:
            continue
        try:
            f = compare(b, sub)
        except Exception as e:      # noqa: BLE001
            log("Мої правки: порівняння «%s»: %r" % (b["timelines"][0], e))
            continue
        if f:
            d.setdefault("timelines", {})[b["timelines"][0]] = {
                "when": time.time(), "plan_n": f["plan_n"], "deleted": len(f["deleted"]), "added": len(f["added"])}
            facts.append(f)
    rules, line = summarize(facts)
    d["suggest"] = suggest(facts)
    if not rules and d.get("rules") and not any(f and not f.get("unsure") for f in facts):
        pass                                             # старі правила лишаються, нових фактів немає
    if line:
        log("Мої правки (як автор редагував монтажі Svit): " + line)
        if rules:
            log("Мої правки → правила: " + rules.replace("\n", " "))
    if rules:
        d["rules"], d["updated"] = rules, time.time()
    save(d)
    return d.get("rules", "")
