#!/usr/bin/env python3
"""Svit Film: CUDA-ядра для Windows (NVIDIA) → src/cuda_ptx.inc (PTX як C++ raw string).

gpu_shared.h + cuda_kernels.cu компілюються clang'ом у PTX — без CUDA SDK і без nvcc: потрібен лише clang
з бекендом NVPTX (є в звичайному clang на Linux). Драйвер NVIDIA на ПК сам докомпільовує PTX під свою
відеокарту (JIT) при першому запуску плагіна.
  python3 gen_cuda_src.py [clang]
"""
import os
import re
import subprocess
import sys
import tempfile

here = os.path.dirname(os.path.abspath(__file__))
clang = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("CLANG", "clang++")
shared = open(os.path.join(here, "src", "gpu_shared.h"), encoding="utf-8").read()
kern = open(os.path.join(here, "src", "cuda_kernels.cu"), encoding="utf-8").read()

# кожна функція з gpu_shared.h має бути __device__ (на відеокарті); у ньому всі функції починаються з «inline»
shared_dev = re.sub(r"(?m)^(\s*)inline ", r"\1__attribute__((device)) inline ", shared)
prelude = """// згенеровано gen_cuda_src.py — не редагувати
#define SVIT_CUDA_DEVICE 1
#define __global__ __attribute__((global))
#define __device__ __attribute__((device))
"""
text = prelude + shared_dev + "\n" + kern

with tempfile.TemporaryDirectory() as td:
    cu = os.path.join(td, "svit_film.cu")
    ptx = os.path.join(td, "svit_film.ptx")
    open(cu, "w", encoding="utf-8").write(text)
    # sm_61 (Pascal і новіші, вкл. RTX 20/30/40): PTX сумісний уперед — драйвер JIT-компілює під будь-яку новішу
    cmd = [clang, "-x", "cuda", "--cuda-device-only", "--cuda-gpu-arch=sm_61", "-nocudainc", "-nocudalib",
           "-O3", "-std=c++17", "-ffp-contract=fast", "-S", "-o", ptx, cu]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        sys.stderr.write(r.stderr)
        sys.exit("gen_cuda_src: clang не скомпілював CUDA-ядра")
    out = open(ptx, encoding="utf-8").read()

need = ["k_stage1", "k_final", "k_blurH", "k_blurV", "k_down", "k_down2", "k_zero", "k_accum", "k_halApply",
        "k_bloomMix", "k_lensMix"]
missing = [k for k in need if (".entry " + k) not in out]
if missing:
    sys.exit("gen_cuda_src: у PTX немає ядер %s" % missing)
ext = re.findall(r"\.extern \.func[^\n]*", out)
if ext:
    sys.exit("gen_cuda_src: PTX посилається на зовнішні функції (драйвер не зможе їх знайти): %s" % ext[:5])
assert ")SVITPTX" not in out
# MSVC має ліміт на довжину рядкового літерала; clang/zig — ні, але ріжемо на шматки про всяк випадок
chunks = [out[i:i + 60000] for i in range(0, len(out), 60000)]
inc = "\n".join('R"SVITPTX(' + c + ')SVITPTX"' for c in chunks) + "\n"
open(os.path.join(here, "src", "cuda_ptx.inc"), "w", encoding="utf-8").write(inc)
print("cuda_ptx.inc: %d chars PTX, %d kernels" % (len(out), len(need)))
