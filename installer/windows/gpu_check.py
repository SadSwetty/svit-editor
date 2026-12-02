"""
Svit Editor — перевірка відеокарти NVIDIA для розпізнавання мови (Windows).
gpu_check.py <папка app>

Перевіряємо в окремому процесі (якщо бібліотек CUDA бракує, процес може впасти цілком):
ctranslate2 бачить відеокарту і бібліотеки cuBLAS / cuDNN завантажуються.
Вихід 0 — працює ("gpu": true у налаштуваннях), 1 — ні ("gpu": false, розпізнавання на процесорі).
"""
import subprocess
import sys

APP = sys.argv[1]
sys.path.insert(0, APP)

if len(sys.argv) > 2 and sys.argv[2] == "--child":
    import ctypes
    import engine
    engine._cuda_dll_setup()
    import ctranslate2
    n = ctranslate2.get_cuda_device_count()
    print("CUDA devices:", n)
    if n < 1:
        sys.exit(3)
    for dll in ("cublas64_12.dll", "cublasLt64_12.dll", "cudnn64_9.dll"):
        ctypes.WinDLL(dll)
        print("OK", dll)
    print("compute types:", ctranslate2.get_supported_compute_types("cuda"))
    sys.exit(0)

import engine  # noqa: E402

cfg = engine.load_cfg()
cfg.pop("gpu", None)          # перевіряємо наново, навіть якщо раніше не вийшло
engine.save_cfg(cfg)
try:
    r = subprocess.run([sys.executable, __file__, APP, "--child"], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, timeout=300, creationflags=0x08000000)
    code, out = r.returncode, r.stdout.decode("utf-8", "ignore")
except Exception as e:
    code, out = 1, repr(e)
print(out[-3000:])
cfg = engine.load_cfg()
cfg["gpu"] = code == 0
engine.save_cfg(cfg)
print("Відеокарта працює" if code == 0 else "Відеокарта не запрацювала (код %s) — розпізнавання на процесорі" % code)
sys.exit(0 if code == 0 else 1)
