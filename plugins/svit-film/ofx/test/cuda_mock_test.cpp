// Перевіряє cuda_backend.h без NVIDIA: підроблений драйвер CUDA виконує ті самі ядра (cuda_kernels.cu,
// скомпільовані як C++) на процесорі. Порівнюємо з renderFull — як metal_mock_test для Metal.
#include <cstdlib>
#include <cstring>
#include <map>
#include <string>
#include <vector>
#define SVIT_CUDA_CHECK 1
#define SVIT_CUDA_MOCK 1
#include "gpu_plan.h"
#include "svit_looks.h"
static int g_x = 0, g_y = 0;
#define SVK static void
#define GID_XY int x = g_x, y = g_y;
#include "cuda_kernels.cu"
#undef SVK
#undef GID_XY
#include "cuda_backend.h"

using namespace svitcuda;
static int launches = 0, allocs = 0;
static float* P(void* a) { return (float*)(size_t)*(CUdeviceptr*)a; }
template <class T> static T& V(void* a) { return *(T*)a; }

static CUresult mInit(unsigned) { return 0; }
static CUresult mDeviceGet(CUdevice* d, int) { *d = 0; return 0; }
static CUresult mName(char* n, int len, CUdevice) { std::snprintf(n, len, "Mock RTX"); return 0; }
static CUresult mRetain(CUcontext* c, CUdevice) { *c = (CUcontext)0x1; return 0; }
static CUresult mRelease(CUdevice) { return 0; }
static CUresult mGetCur(CUcontext* c) { *c = (CUcontext)0x1; return 0; }
static CUresult mPush(CUcontext) { return 0; }
static CUresult mPop(CUcontext* c) { if (c) *c = (CUcontext)0x1; return 0; }
static CUresult mPtrAttr(void* data, int attr, CUdeviceptr) { if (attr != 1) return 1; *(CUcontext*)data = (CUcontext)0x1; return 0; }
static CUresult mLoad(CUmodule* m, const void* img, unsigned, int*, void**) {
    // PTX має бути справжнім текстом PTX з усіма ядрами
    const char* s = (const char*)img;
    if (!std::strstr(s, ".entry k_final")) return 200;
    *m = (CUmodule)0x2; return 0;
}
static CUresult mGetFn(CUfunction* f, CUmodule, const char* name) {
    for (int i = 0; i < K_N; ++i) if (!std::strcmp(name, kKernelNames[i])) { *f = (CUfunction)(size_t)(i + 1); return 0; }
    return 500;
}
static CUresult mLaunch(CUfunction f, unsigned gx, unsigned gy, unsigned, unsigned bx, unsigned by, unsigned, unsigned,
                        CUstream, void** a, void**) {
    ++launches;
    int kid = (int)(size_t)f - 1;
    for (unsigned y = 0; y < gy * by; ++y)
        for (unsigned x = 0; x < gx * bx; ++x) {
            g_x = (int)x; g_y = (int)y;
            switch (kid) {
            case K_STAGE1: k_stage1(P(a[0]), P(a[1]), P(a[2]), (const KParams*)P(a[3])); break;
            case K_FINAL: k_final(P(a[0]), P(a[1]), P(a[2]), P(a[3]), (const KParams*)P(a[4]), P(a[5])); break;
            case K_BLURH: k_blurH(P(a[0]), P(a[1]), P(a[2]), V<BlurP>(a[3])); break;
            case K_BLURV: k_blurV(P(a[0]), P(a[1]), P(a[2]), V<BlurP>(a[3])); break;
            case K_DOWN: k_down(P(a[0]), P(a[1]), V<DownP>(a[2])); break;
            case K_DOWN2: k_down2(P(a[0]), P(a[1]), V<Down2P>(a[2])); break;
            case K_ZERO: k_zero(P(a[0]), V<Down2P>(a[1])); break;
            case K_ACCUM: k_accum(P(a[0]), P(a[1]), V<AccP>(a[2])); break;
            case K_HALAPPLY: k_halApply(P(a[0]), P(a[1]), P(a[2]), (const KParams*)P(a[3])); break;
            case K_BLOOMMIX: k_bloomMix(P(a[0]), P(a[1]), (const KParams*)P(a[2])); break;
            case K_LENSMIX: k_lensMix(P(a[0]), P(a[1]), P(a[2]), P(a[3]), (const LensP*)P(a[4])); break;
            default: return 400;
            }
        }
    return 0;
}
static CUresult mAlloc(CUdeviceptr* p, size_t n) {
    ++allocs;
    void* m = std::malloc(n); std::memset(m, 0xAB, n);   // сміття: ядра не мають читати неініціалізоване
    *p = (CUdeviceptr)(size_t)m; return 0;
}
static CUresult mFree(CUdeviceptr p) { std::free((void*)(size_t)p); return 0; }
static CUresult mCopy(CUdeviceptr d, const void* s, size_t n, CUstream) { std::memcpy((void*)(size_t)d, s, n); return 0; }
static CUresult mSync(CUstream) { return 0; }
static CUresult mErr(CUresult, const char** s) { *s = "mock"; return 0; }
svitcuda::Drv::Drv() {
    Init = mInit; DeviceGet = mDeviceGet; DeviceGetName = mName; PrimaryRetain = mRetain; PrimaryRelease = mRelease;
    CtxGetCurrent = mGetCur; CtxPush = mPush; CtxPop = mPop; PointerGetAttribute = mPtrAttr; ModuleLoadDataEx = mLoad;
    ModuleGetFunction = mGetFn; LaunchKernel = mLaunch; MemAlloc = mAlloc; MemFree = mFree; MemcpyHtoDAsync = mCopy;
    StreamSynchronize = mSync; GetErrorString = mErr; ok = true;
}

static int fails = 0;
static void cmp(const char* name, svitfilm::Params Pm, int w = 200, int h = 112, int pad = 0) {
    std::vector<float> s((size_t)w * h * 4);
    for (int y = 0; y < h; ++y) for (int x = 0; x < w; ++x) {
        float* p = &s[((size_t)y * w + x) * 4];
        p[0] = (float)x / w; p[1] = (float)y / h; p[2] = 0.5f + 0.5f * std::sin(x * 0.07f + y * 0.05f); p[3] = 0.7f;
        if ((x - w / 3) * (x - w / 3) + (y - h / 2) * (y - h / 2) < 40) p[0] = p[1] = p[2] = 1.0f;
    }
    std::vector<float> a(s.size());
    svitfilm::render(s.data(), w * 4, a.data(), w * 4, w, h, Pm);
    // кадри «на відеокарті»: рядки з запасом (pad) — як DaVinci буває передає вирівняні рядки
    const int row = w * 4 + pad;
    float* src = (float*)std::malloc((size_t)row * h * 4);
    float* dst = (float*)std::malloc((size_t)row * h * 4);
    for (int y = 0; y < h; ++y) std::memcpy(src + (size_t)y * row, s.data() + (size_t)y * w * 4, (size_t)w * 16);
    std::memset(dst, 0, (size_t)row * h * 4);
    double ms = 0;
    bool ok = svitcuda::render(nullptr, src, dst, svitfilm::buildPlan(Pm, w, h), row, row, 0, 0, w, h, true, &ms);
    float mx = 0;
    for (int y = 0; y < h; ++y) for (int i = 0; i < w * 4; ++i)
        mx = std::max(mx, std::fabs(a[(size_t)y * w * 4 + i] - dst[(size_t)y * row + i]));
    std::free(src); std::free(dst);
    bool good = ok && mx < 0.004f;
    if (!good) ++fails;
    printf("%s %-26s max %.5f\n", good ? "ok  " : "FAIL", name, mx);
}
int main() {
    printf("available: %d\n", (int)svitcuda::available());
    svitfilm::Params Pm; cmp("default", Pm);
    cmp("default padded rows", Pm, 200, 112, 16);
    Pm = svitfilm::Params(); Pm.input = svitfilm::IN_LOGC3; Pm.grainOn = true; cmp("logc3 grain", Pm);
    Pm = svitfilm::Params(); Pm.grainOn = true; Pm.grainProfile = 3; Pm.filmRes = 20; cmp("8mm grain + filmres", Pm);
    Pm = svitfilm::Params(); Pm.halOn = true; Pm.stock = 13; cmp("halation", Pm);
    Pm = svitfilm::Params(); Pm.lensOn = true; Pm.distortion = 55; Pm.chromAb = 40; Pm.edgeBlur = 50; Pm.swirl = 80; Pm.frameMode = 1; cmp("lens fisheye", Pm);
    Pm = svitfilm::Params(); Pm.halOn = true; Pm.maskMode = true; Pm.globalDiff = 90; cmp("halation mask", Pm);
    Pm = svitfilm::Params(); Pm.bloom = 1.5; cmp("bloom", Pm);
    Pm = svitfilm::Params(); Pm.mix = 30; Pm.leak = 1; Pm.frame = 9; cmp("mix leak", Pm);
    for (int i = 1; i <= (int)svitfilm::looks().size(); ++i) { svitfilm::Params Q; Q.frame = 4; svitfilm::applyLook(Q, i); cmp(svitfilm::looks()[i - 1].name, Q); }
    // друге коло тих самих кадрів: буфери мають братися з пулу, а не виділятися знову
    int before = allocs;
    { svitfilm::Params Q; Q.halOn = true; Q.bloom = 1.0; cmp("pool reuse", Q); }
    printf("launches: %d, allocations: %d (pool reuse round: +%d)\n", launches, allocs, allocs - before);
    if (allocs - before > 0) { printf("FAIL pool not reused\n"); ++fails; }
    printf("%s\n", fails ? "FAILED" : "ALL OK");
    return fails ? 1 : 0;
}
