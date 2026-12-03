// Svit Film — CUDA-ядра (Windows, NVIDIA). Ті самі тонкі обгортки, що й metal_kernels.metal, над функціями
// з gpu_shared.h. Перед цим файлом gen_cuda_src.py вставляє визначення CUDA і gpu_shared.h (з __device__).
// Великі структури параметрів (KParams ~1 КБ, LensP) — вказівником на пам'ять відеокарти: передані за значенням,
// вони копіювались би кожним потоком у локальну пам'ять (≈8 ГБ записів на кадр 4K). Малі — за значенням.

#ifndef SVK   // тест (cuda_mock_test) підставляє свої визначення і виконує ядра на процесорі
#define SVK extern "C" __global__ void
#endif
#ifndef GID_XY
#define GID_XY                                                                          \
    int x = (int)(__nvvm_read_ptx_sreg_ctaid_x() * __nvvm_read_ptx_sreg_ntid_x() +     \
                  __nvvm_read_ptx_sreg_tid_x());                                        \
    int y = (int)(__nvvm_read_ptx_sreg_ctaid_y() * __nvvm_read_ptx_sreg_ntid_y() +     \
                  __nvvm_read_ptx_sreg_tid_y());
#endif

SVK k_stage1(const float* src, float* lin, const float* T, const KParams* kp) {
    const KParams& k = *kp;
    GID_XY
    if (x >= k.w || y >= k.h) return;
    float o[3];
    stage1G(src, T, k, x, y, o);
    int q = (y * k.w + x) * 3;
    lin[q] = o[0]; lin[q + 1] = o[1]; lin[q + 2] = o[2];
}

SVK k_final(const float* src, float* dst, const float* lin, const float* T, const KParams* kp, const float* halo) {
    const KParams& k = *kp;
    GID_XY
    if (x >= k.w || y >= k.h) return;
    float L[3], hp[3], res[4];
    hp[0] = 0.0f; hp[1] = 0.0f; hp[2] = 0.0f;
    int q = (y * k.w + x) * 3;
    if (k.needFrame != 0) { L[0] = lin[q]; L[1] = lin[q + 1]; L[2] = lin[q + 2]; }
    else stage1G(src, T, k, x, y, L);
    if (k.maskOn != 0) { hp[0] = halo[q]; hp[1] = halo[q + 1]; hp[2] = halo[q + 2]; }
    finalG(src, T, k, x, y, L, hp, res);
    int d = y * k.dstRow + x * 4;
    dst[d] = res[0]; dst[d + 1] = res[1]; dst[d + 2] = res[2]; dst[d + 3] = res[3];
}

SVK k_blurH(const float* inb, float* outb, const float* wts, BlurP p) {
    GID_XY
    if (x >= p.w || y >= p.h) return;
    blurHG(inb, outb, wts, p, x, y);
}

SVK k_blurV(const float* inb, float* outb, const float* wts, BlurP p) {
    GID_XY
    if (x >= p.w || y >= p.h) return;
    blurVG(inb, outb, wts, p, x, y);
}

SVK k_down(const float* lin, float* outb, DownP p) {
    GID_XY
    if (x >= p.ow || y >= p.oh) return;
    downG(lin, outb, p, x, y);
}

SVK k_down2(const float* inb, float* outb, Down2P p) {
    GID_XY
    if (x >= p.ow || y >= p.oh) return;
    down2G(inb, outb, p, x, y);
}

SVK k_zero(float* b, Down2P p) {
    GID_XY
    if (x >= p.ow || y >= p.oh) return;
    int q = (y * p.ow + x) * 3;
    b[q] = 0.0f; b[q + 1] = 0.0f; b[q + 2] = 0.0f;
}

SVK k_accum(const float* b, float* acc, AccP p) {
    GID_XY
    if (x >= p.aw || y >= p.ah) return;
    accumG(b, acc, p, x, y);
}

SVK k_halApply(float* lin, const float* acc, float* halo, const KParams* kp) {
    const KParams& k = *kp;
    GID_XY
    if (x >= k.w || y >= k.h) return;
    halApplyG(lin, acc, halo, k, x, y);
}

SVK k_bloomMix(float* lin, const float* b, const KParams* kp) {
    const KParams& k = *kp;
    GID_XY
    if (x >= k.w || y >= k.h) return;
    bloomMixG(lin, b, k, x, y);
}

SVK k_lensMix(float* lin, const float* b1, const float* b2, const float* b3, const LensP* pp) {
    const LensP& p = *pp;
    GID_XY
    if (x >= p.w || y >= p.h) return;
    lensMixG(lin, b1, b2, b3, p, x, y);
}
