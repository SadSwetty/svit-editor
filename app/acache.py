"""Кеш аналізу звуку відео на диску: гучність, огинаюча ударів, гармонія.

12.12 30 відео 4K лежали на повільному диску (~25 МБ/с): щоб «послухати» звук, треба прочитати весь файл (~2 ГБ),
і кожен перезапуск монтажу читав їх знову — 1–1,5 хв на файл. Результат аналізу маленький (кілька КБ), тож
зберігаємо його за шляхом + розміром + часом зміни файлу: повторний монтаж з тими самими відео — миттєво."""
import hashlib
import json
from pathlib import Path

import numpy as np

DIR = Path.home() / ".svit-editor" / "cache" / "audio"


def _key(path, kind):
    try:
        st = Path(path).stat()
    except OSError:
        return None
    h = hashlib.sha1(("%s|%d|%d|%s" % (str(path), st.st_size, int(st.st_mtime), kind)).encode("utf-8")).hexdigest()[:20]
    return DIR / (h + "_" + kind)


def get(path, kind):
    k = _key(path, kind)
    if k is None:
        return None
    try:
        if k.with_suffix(".npy").exists():
            return np.load(str(k.with_suffix(".npy")), allow_pickle=False)
        if k.with_suffix(".json").exists():
            return json.loads(k.with_suffix(".json").read_text(encoding="utf-8"))
    except Exception:       # noqa: BLE001
        return None
    return None


def put(path, kind, value):
    k = _key(path, kind)
    if k is None or value is None:
        return value
    try:
        DIR.mkdir(parents=True, exist_ok=True)
        if isinstance(value, np.ndarray):
            np.save(str(k.with_suffix(".npy")), value, allow_pickle=False)
        else:
            k.with_suffix(".json").write_text(json.dumps(value), encoding="utf-8")
    except Exception:       # noqa: BLE001
        pass
    return value


def prune(max_mb=300):
    try:
        fs = sorted(DIR.glob("*"), key=lambda p: p.stat().st_mtime)
        tot = sum(p.stat().st_size for p in fs)
        while fs and tot > max_mb * 1e6:
            p = fs.pop(0)
            tot -= p.stat().st_size
            p.unlink()
    except OSError:
        pass
