"""
Svit Editor — різниця між Mac і Windows в одному місці (відкрити файл, показати в папці, буфер обміну,
шрифти, папка для готових відео). Решта програми про систему не знає.
"""
import os
import platform
import subprocess
import sys
from pathlib import Path

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
NO_WINDOW = 0x08000000 if IS_WIN else 0      # CREATE_NO_WINDOW: без чорного вікна консолі на Windows
# файли, які програма ніколи не запускає — лише показує в папці
if IS_WIN:
    # кеш моделей на Windows без symlinks працює (трохи більше місця) — не засмічуємо журнал попередженням
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
EXECUTABLE = {".app", ".command", ".sh", ".py", ".pkg", ".tool", ".exe", ".bat", ".cmd", ".ps1", ".msi", ".lnk",
              ".vbs", ".js"}


def videos_dir():
    """~/Movies на Mac, ~/Videos («Відео») на Windows."""
    return Path.home() / ("Videos" if IS_WIN else "Movies")


def os_name():
    """«macOS 15.1» / «Windows 11 (10.0.26100)» — для журналів і звітів."""
    if IS_MAC:
        return "macOS %s" % (platform.mac_ver()[0] or "?")
    if IS_WIN:
        ver = platform.version()
        try:
            build = int(ver.split(".")[-1])
            return "Windows %s (%s)" % ("11" if build >= 22000 else platform.release(), ver)
        except Exception:
            return "Windows %s" % platform.release()
    return platform.platform()


def open_path(p, text=False):
    """Відкрити файл або папку програмою за замовчуванням (на Mac текст — у TextEdit)."""
    p = str(p)
    try:
        if IS_WIN:
            os.startfile(p)          # noqa — є лише на Windows
        elif IS_MAC:
            subprocess.Popen(["open", "-e", p] if text else ["open", p])
        else:
            subprocess.Popen(["xdg-open", p])
        return True
    except Exception:
        if IS_MAC and text:
            try:
                subprocess.Popen(["open", p])
                return True
            except Exception:
                pass
        return False


def reveal(p):
    """Показати файл у Finder / Провіднику (виділеним)."""
    p = str(p)
    try:
        if IS_WIN:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
        elif IS_MAC:
            subprocess.run(["open", "-R", p])
        else:
            subprocess.Popen(["xdg-open", str(Path(p).parent)])
        return True
    except Exception:
        return False


def copy_text(text):
    """У буфер обміну (вбудоване вікно не має до нього доступу). Помилка — виняток."""
    text = str(text or "")
    if IS_MAC:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=5)
        return
    if not IS_WIN:
        subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode("utf-8"), check=True, timeout=5)
        return
    import ctypes
    from ctypes import wintypes
    k32, u32 = ctypes.windll.kernel32, ctypes.windll.user32
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    data = (text + "\0").encode("utf-16-le")
    h = k32.GlobalAlloc(0x0002, len(data))          # GMEM_MOVEABLE
    if not h:
        raise OSError("GlobalAlloc")
    ptr = k32.GlobalLock(h)
    ctypes.memmove(ptr, data, len(data))
    k32.GlobalUnlock(h)
    for _ in range(10):                             # буфер може бути зайнятий іншою програмою
        if u32.OpenClipboard(None):
            break
        import time
        time.sleep(0.05)
    else:
        k32.GlobalFree(h)
        raise OSError("OpenClipboard")
    try:
        u32.EmptyClipboard()
        if not u32.SetClipboardData(13, h):         # CF_UNICODETEXT; далі пам'ять належить системі
            k32.GlobalFree(h)
            raise OSError("SetClipboardData")
    finally:
        u32.CloseClipboard()


def font_dirs():
    """Системні папки шрифтів (власні шрифти Svit додає окремо)."""
    if IS_WIN:
        win = Path(os.environ.get("WINDIR") or "C:/Windows")
        local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return [win / "Fonts", local / "Microsoft" / "Windows" / "Fonts"]
    return [Path.home() / "Library" / "Fonts", Path("/Library/Fonts"), Path("/System/Library/Fonts"),
            Path("/System/Library/Fonts/Supplemental"), Path("/usr/share/fonts")]


def default_fonts():
    """Запасні шрифти для титрів (жирний з кирилицею), якщо вибраного немає."""
    if IS_WIN:
        f = Path(os.environ.get("WINDIR") or "C:/Windows") / "Fonts"
        return [str(f / n) for n in ("arialbd.ttf", "segoeuib.ttf", "arial.ttf", "segoeui.ttf")]
    return ["/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/System/Library/Fonts/Helvetica.ttc",
            "/Library/Fonts/Arial Unicode.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]


def app_id(name="SadSvit.SvitEditor"):
    """Windows: власна іконка на панелі задач, а не іконка Python."""
    if not IS_WIN:
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(name)
    except Exception:
        pass


def webview_storage(version, name="webview"):
    """Окрема тека даних вбудованого браузера (WebView2 на Windows). Інтерфейс завжди відкривається
    за тією самою адресою (http://127.0.0.1:порт/...), і WebView2 віддавав сторінку з кешу — після оновлення
    вікно показувало старий інтерфейс. Коли версія змінилась, кеш браузера видаляємо (налаштування Svit лежать
    окремо, в ~/.svit-editor/config.json, і не зачіпаються)."""
    import shutil
    root = Path.home() / ".svit-editor" / name
    mark = root / ".version"
    try:
        old = mark.read_text(encoding="utf-8").strip() if mark.exists() else ""
        if old != str(version):
            shutil.rmtree(root, ignore_errors=True)
        root.mkdir(parents=True, exist_ok=True)
        mark.write_text(str(version), encoding="utf-8")
    except Exception:
        pass
    return str(root)
