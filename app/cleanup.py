"""Прибирання після оновлення: старі середовища Python, залишки встановлення, моделі й доповнення, якими Svit
більше не користується. Запускається один раз на кожну нову версію (у фоні, після старту вікна).

Щоб у майбутньому щось застаріле прибиралось само — додай шлях у OBSOLETE (відносно ~/.svit-editor або
~/.cache/huggingface/hub) з коротким поясненням.
"""
import os
import shutil
import sys
import time
from pathlib import Path

HOME = Path.home() / ".svit-editor"
HF = Path.home() / ".cache" / "huggingface" / "hub"

# (де, шаблон, чому) — більше не потрібне жодній версії Svit
OBSOLETE = [
    (HOME, "addons/crisper", "CrisperWhisper — прибрано в 1.7.58 (некомерційна ліцензія)"),
    (HF, "models--nyralabs--CrisperWhisper*", "модель CrisperWhisper — прибрано в 1.7.58"),
    (HOME, "updates/*", "розпаковані файли вже встановлених оновлень"),
    (HOME, "runtime-download.zip", "недокачане середовище"),
    (HOME, "app-old", "стара копія програми після оновлення"),
    (HOME, "app-new", "недокопійована програма"),
    (HOME, "venv-old", "старе середовище (Mac)"),
    (HOME, "runtime-old", "старе середовище (Mac)"),
    (HOME, "runtime-new", "недорозпаковане середовище (Mac)"),
]


def _size(p):
    try:
        if p.is_file() or p.is_symlink():
            return p.stat().st_size
        return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
    except Exception:
        return 0


def _remove(p, why, log, out):
    n = _size(p)
    try:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
    except Exception as e:      # noqa: BLE001 — зайнятий файл не страшний, спробуємо наступного разу
        log("Прибирання: не вдалось %s (%r)" % (p, e))
        return
    out.append((str(p), n, why))


def _in_use(p):
    """Чи це папка, з якої зараз запущено Python Svit."""
    try:
        exe = Path(sys.executable).resolve()
        return p.resolve() in exe.parents
    except Exception:
        return False


def run(version, log=lambda m: None, current_ualign="ualign-1"):
    out = []
    for base, pat, why in OBSOLETE:
        for p in list(base.glob(pat)) if base.exists() else []:
            if not _in_use(p):
                _remove(p, why, log, out)
    # старі середовища Python (Windows): усе, крім поточного й того, з якого запущено
    root = HOME / "runtime"
    try:
        cur = (root / "current").read_text(encoding="utf-8").strip() if (root / "current").exists() else ""
    except Exception:
        cur = ""
    if cur and root.exists():
        for d in root.iterdir():
            if d.is_dir() and d.name != cur and not _in_use(d):
                _remove(d, "старе середовище Python (зараз %s)" % cur, log, out)
    # старі версії «лінійки»
    mdir = HOME / "models"
    for d in mdir.glob("ualign-*") if mdir.exists() else []:
        if d.name != current_ualign:
            _remove(d, "стара версія лінійки", log, out)
    # недокачані моделі (обірване завантаження) старші за добу
    now = time.time()
    for f in HF.glob("models--*/blobs/*.incomplete") if HF.exists() else []:
        try:
            if now - f.stat().st_mtime > 86400:
                _remove(f, "недокачаний шматок моделі", log, out)
        except Exception:
            pass
    # службові папки зв'язку з DaVinci від минулих запусків
    sess = HOME / "session"
    for d in sess.iterdir() if sess.exists() else []:
        try:
            if d.is_dir() and now - d.stat().st_mtime > 2 * 86400:
                _remove(d, "службові файли минулих запусків", log, out)
        except Exception:
            pass
    total = sum(n for _, n, _ in out)
    if out:
        log("Прибирання після оновлення до %s: звільнено %.0f МБ — %s" % (
            version, total / 1048576, "; ".join("%s (%s, %.0f МБ)" % (Path(p).name, why, n / 1048576)
                                                 for p, n, why in out)[:1500]))
    else:
        log("Прибирання після оновлення до %s: нічого зайвого" % version)
    return total, out


def models_report():
    """Що скільки займає (для майбутньої кнопки «Прибрати непотрібні моделі»)."""
    rows = []
    for d in sorted(HF.glob("models--*")) if HF.exists() else []:
        rows.append((d.name.replace("models--", "").replace("--", "/"), _size(d)))
    for d in sorted((HOME / "models").glob("*")) if (HOME / "models").exists() else []:
        rows.append(("svit/" + d.name, _size(d)))
    for d in sorted((HOME / "addons").glob("*")) if (HOME / "addons").exists() else []:
        rows.append(("addon/" + d.name, _size(d)))
    return rows
