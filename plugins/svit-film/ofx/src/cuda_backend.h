// Svit Film — рендер на відеокарті NVIDIA через CUDA (Windows).
// Без CUDA SDK: драйвер (nvcuda.dll — є на кожному ПК з NVIDIA) підвантажується під час роботи, PTX ядер
// вшитий у плагін (gen_cuda_src.py → cuda_ptx.inc) і докомпільовується драйвером під відеокарту.
// DaVinci передає кадри як вказівники на пам'ять відеокарти і свій CUDA-потік (OFX CUDA render) —
// усе рахується там само, без копіювання через процесор. Порядок проходів — як у metal_backend.h.
#pragma once
#if defined(_WIN32) || defined(SVIT_CUDA_CHECK)
#include <algorithm>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <map>
#include <mutex>
#include <string>
#include <vector>
#if defined(_WIN32)
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#else
#include <dlfcn.h>
#endif

#include "gpu_plan.h"

namespace svitcuda {

static const char* kPtx =
#include "cuda_ptx.inc"
    ;

inline void log(const std::string& s) {
#if defined(_WIN32)
    const wchar_t* la = _wgetenv(L"LOCALAPPDATA");
    if (!la) return;
    std::wstring dir = std::wstring(la) + L"\\Svit Film";
    CreateDirectoryW(dir.c_str(), nullptr);
    FILE* f = _wfopen((dir + L"\\Svit Film.log").c_str(), L"a");
#else
    FILE* f = std::fopen("/tmp/Svit Film.log", "a");
#endif
    if (!f) return;
    std::time_t tt = std::time(nullptr); char ts[32];
    std::strftime(ts, sizeof ts, "%Y-%m-%d %H:%M:%S", std::localtime(&tt));
    std::fprintf(f, "%s [cuda] %s\n", ts, s.c_str());
    std::fclose(f);
}

// ---- драйвер CUDA (Driver API), функції беремо з nvcuda.dll
typedef int CUresult;
typedef int CUdevice;
typedef unsigned long long CUdeviceptr;
typedef void* CUcontext;
typedef void* CUmodule;
typedef void* CUfunction;
typedef void* CUstream;

struct Drv {
    bool ok = false;
    CUresult (*Init)(unsigned) = nullptr;
    CUresult (*DeviceGet)(CUdevice*, int) = nullptr;
    CUresult (*DeviceGetName)(char*, int, CUdevice) = nullptr;
    CUresult (*PrimaryRetain)(CUcontext*, CUdevice) = nullptr;
    CUresult (*PrimaryRelease)(CUdevice) = nullptr;
    CUresult (*CtxGetCurrent)(CUcontext*) = nullptr;
    CUresult (*CtxPush)(CUcontext) = nullptr;
    CUresult (*CtxPop)(CUcontext*) = nullptr;
    CUresult (*PointerGetAttribute)(void*, int, CUdeviceptr) = nullptr;
    CUresult (*ModuleLoadDataEx)(CUmodule*, const void*, unsigned, int*, void**) = nullptr;
    CUresult (*ModuleGetFunction)(CUfunction*, CUmodule, const char*) = nullptr;
    CUresult (*LaunchKernel)(CUfunction, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned,
                             CUstream, void**, void**) = nullptr;
    CUresult (*MemAlloc)(CUdeviceptr*, size_t) = nullptr;
    CUresult (*MemFree)(CUdeviceptr) = nullptr;
    CUresult (*MemcpyHtoDAsync)(CUdeviceptr, const void*, size_t, CUstream) = nullptr;
    CUresult (*StreamSynchronize)(CUstream) = nullptr;
    CUresult (*GetErrorString)(CUresult, const char**) = nullptr;
#ifdef SVIT_CUDA_MOCK
    Drv();   // тест підставляє підроблений драйвер, що виконує ядра на процесорі
#else
    Drv() {
#if defined(_WIN32)
        HMODULE m = LoadLibraryA("nvcuda.dll");
        if (!m) return;
        auto sym = [&](const char* n) { return (void*)GetProcAddress(m, n); };
#else
        void* m = dlopen("libcuda.so.1", RTLD_NOW);
        if (!m) return;
        auto sym = [&](const char* n) { return dlsym(m, n); };
#endif
        Init = (CUresult (*)(unsigned))sym("cuInit");
        DeviceGet = (CUresult (*)(CUdevice*, int))sym("cuDeviceGet");
        DeviceGetName = (CUresult (*)(char*, int, CUdevice))sym("cuDeviceGetName");
        PrimaryRetain = (CUresult (*)(CUcontext*, CUdevice))sym("cuDevicePrimaryCtxRetain");
        PrimaryRelease = (CUresult (*)(CUdevice))sym("cuDevicePrimaryCtxRelease_v2");
        CtxGetCurrent = (CUresult (*)(CUcontext*))sym("cuCtxGetCurrent");
        CtxPush = (CUresult (*)(CUcontext))sym("cuCtxPushCurrent_v2");
        CtxPop = (CUresult (*)(CUcontext*))sym("cuCtxPopCurrent_v2");
        PointerGetAttribute = (CUresult (*)(void*, int, CUdeviceptr))sym("cuPointerGetAttribute");
        ModuleLoadDataEx = (CUresult (*)(CUmodule*, const void*, unsigned, int*, void**))sym("cuModuleLoadDataEx");
        ModuleGetFunction = (CUresult (*)(CUfunction*, CUmodule, const char*))sym("cuModuleGetFunction");
        LaunchKernel = (CUresult (*)(CUfunction, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned, unsigned,
                                     CUstream, void**, void**))sym("cuLaunchKernel");
        MemAlloc = (CUresult (*)(CUdeviceptr*, size_t))sym("cuMemAlloc_v2");
        MemFree = (CUresult (*)(CUdeviceptr))sym("cuMemFree_v2");
        MemcpyHtoDAsync = (CUresult (*)(CUdeviceptr, const void*, size_t, CUstream))sym("cuMemcpyHtoDAsync_v2");
        StreamSynchronize = (CUresult (*)(CUstream))sym("cuStreamSynchronize");
        GetErrorString = (CUresult (*)(CUresult, const char**))sym("cuGetErrorString");
        ok = Init && DeviceGet && PrimaryRetain && CtxGetCurrent && CtxPush && CtxPop && PointerGetAttribute &&
             ModuleLoadDataEx && ModuleGetFunction && LaunchKernel && MemAlloc && MemFree && MemcpyHtoDAsync &&
             StreamSynchronize;
    }
#endif
};
inline Drv& drv() { static Drv d; return d; }
inline std::string err(CUresult r) {
    const char* s = nullptr;
    if (drv().GetErrorString) drv().GetErrorString(r, &s);
    return std::to_string(r) + (s ? std::string(" ") + s : std::string());
}

// ---- ядра, завантажені в CUDA-контекст
enum { K_STAGE1, K_FINAL, K_BLURH, K_BLURV, K_DOWN, K_DOWN2, K_ZERO, K_ACCUM, K_HALAPPLY, K_BLOOMMIX, K_LENSMIX, K_N };
static const char* kKernelNames[K_N] = {"k_stage1", "k_final", "k_blurH", "k_blurV", "k_down", "k_down2",
                                        "k_zero", "k_accum", "k_halApply", "k_bloomMix", "k_lensMix"};
struct Buf { CUdeviceptr p; size_t n; bool busy; };
struct Module {
    bool ok = false; std::string error;
    CUmodule mod = nullptr;
    CUfunction fn[K_N] = {};
    std::vector<Buf> pool;    // проміжні буфери кадру — перевикористовуються між кадрами
};

inline Module load(CUcontext ctx) {
    Module M;
    if (drv().CtxPush(ctx) != 0) { M.error = "cuCtxPushCurrent failed"; return M; }
    static char elog[8192];
    elog[0] = 0;
    int opts[2] = {5 /* CU_JIT_ERROR_LOG_BUFFER */, 6 /* CU_JIT_ERROR_LOG_BUFFER_SIZE_BYTES */};
    void* vals[2] = {(void*)elog, (void*)(size_t)sizeof elog};
    CUresult r = drv().ModuleLoadDataEx(&M.mod, kPtx, 2, opts, vals);
    if (r != 0) {
        M.error = "PTX JIT: " + err(r) + " " + elog;
    } else {
        M.ok = true;
        for (int i = 0; i < K_N; ++i)
            if ((r = drv().ModuleGetFunction(&M.fn[i], M.mod, kKernelNames[i])) != 0) {
                M.ok = false; M.error = std::string("no kernel ") + kKernelNames[i] + ": " + err(r); break;
            }
    }
    CUcontext dummy; drv().CtxPop(&dummy);
    return M;
}

inline std::mutex& mtx() { static std::mutex m; return m; }
inline std::map<CUcontext, Module>& cache() { static std::map<CUcontext, Module> c; return c; }
inline Module& moduleFor(CUcontext ctx) {
    auto& c = cache();
    auto it = c.find(ctx);
    if (it != c.end()) return it->second;
    Module m = load(ctx);
    if (!m.ok) log(m.error);
    return c.emplace(ctx, m).first->second;
}

// Перевірка при завантаженні плагіна: чи є NVIDIA і чи драйвер компілює наші ядра.
inline bool available() {
    static int state = -1;
    std::lock_guard<std::mutex> lk(mtx());
    if (state >= 0) return state == 1;
    state = 0;
    if (!drv().ok) { log("NVIDIA CUDA driver (nvcuda.dll) not found — CPU render"); return false; }
    CUresult r = drv().Init(0);
    if (r != 0) { log("cuInit: " + err(r)); return false; }
    CUdevice dev = 0;
    if ((r = drv().DeviceGet(&dev, 0)) != 0) { log("no CUDA device: " + err(r)); return false; }
    char name[128] = "?";
    if (drv().DeviceGetName) drv().DeviceGetName(name, sizeof name, dev);
    CUcontext ctx = nullptr;
    if ((r = drv().PrimaryRetain(&ctx, dev)) != 0 || !ctx) { log("primary context: " + err(r)); return false; }
    // DaVinci працює в тому ж «основному» контексті відеокарти — модуль, завантажений тут, згодиться для рендеру
    const Module& m = moduleFor(ctx);
    state = m.ok ? 1 : 0;
    log(m.ok ? std::string("ready on ") + name : std::string("disabled on ") + name + ": " + m.error);
    return m.ok;
}

// ---- кадр
struct Frame {
    Module* M; CUstream st; bool failed = false; std::string why;
    std::vector<size_t> used;      // індекси буферів пулу, взяті цим кадром
    CUdeviceptr buf(size_t bytes) {
        bytes = std::max<size_t>(bytes, 16);
        // найменший вільний буфер, що вміщує
        int best = -1;
        for (size_t i = 0; i < M->pool.size(); ++i)
            if (!M->pool[i].busy && M->pool[i].n >= bytes && (best < 0 || M->pool[i].n < M->pool[best].n)) best = (int)i;
        if (best < 0) {
            CUdeviceptr p = 0;
            CUresult r = drv().MemAlloc(&p, bytes);
            if (r != 0) {   // пам'ять відеокарти закінчилась — звільняємо вільні буфери пулу і пробуємо ще раз
                for (auto& b : M->pool) if (!b.busy && b.p) { drv().MemFree(b.p); b.p = 0; b.n = 0; }
                r = drv().MemAlloc(&p, bytes);
            }
            if (r != 0) { fail("cuMemAlloc " + std::to_string(bytes) + ": " + err(r)); return 0; }
            M->pool.push_back(Buf{p, bytes, false});
            best = (int)M->pool.size() - 1;
        }
        M->pool[best].busy = true;
        used.push_back((size_t)best);
        return M->pool[best].p;
    }
    CUdeviceptr bytes(const void* p, size_t n) {
        CUdeviceptr b = buf(n);
        if (b) { CUresult r = drv().MemcpyHtoDAsync(b, p, n, st); if (r != 0) fail("upload: " + err(r)); }
        return b;
    }
    void fail(const std::string& s) { if (!failed) { failed = true; why = s; } }
    // аргументи ядра: масив вказівників на значення (як вимагає cuLaunchKernel)
    void run(int kid, int w, int h, std::initializer_list<void*> args) {
        if (failed || w <= 0 || h <= 0) return;
        std::vector<void*> a(args);
        const unsigned bx = 16, by = 16;
        CUresult r = drv().LaunchKernel(M->fn[kid], ((unsigned)w + bx - 1) / bx, ((unsigned)h + by - 1) / by, 1,
                                        bx, by, 1, 0, st, a.data(), nullptr);
        if (r != 0) fail(std::string(kKernelNames[kid]) + ": " + err(r));
    }
    void blur(CUdeviceptr b, int w, int h, float sigma, CUdeviceptr tmp) {   // результат знову в b
        if (sigma < 0.3f || w < 2 || h < 2) return;
        int r; auto wt = svitfilm::blurWeights(sigma, r);
        CUdeviceptr wb = bytes(wt.data(), wt.size() * 4);
        BlurP p{w, h, r, 0};
        run(K_BLURH, w, h, {&b, &tmp, &wb, &p});
        run(K_BLURV, w, h, {&tmp, &b, &wb, &p});
    }
    void release() { for (size_t i : used) M->pool[i].busy = false; used.clear(); }
};

// Рендер кадру. srcPtr/dstPtr — пам'ять відеокарти від DaVinci, stream — його CUDA-потік (або 0).
inline bool render(void* stream, const void* srcPtr, void* dstPtr, svitfilm::FramePlan fp, int srcRowFloats,
                   int dstRowFloats, int offX, int offY, int srcW, int srcH, bool measure, double* gpuMs) {
    std::lock_guard<std::mutex> lk(mtx());
    if (!drv().ok) return false;
    CUdeviceptr srcBuf = (CUdeviceptr)(size_t)srcPtr, dstBuf = (CUdeviceptr)(size_t)dstPtr;
    // контекст, якому належить кадр DaVinci (CU_POINTER_ATTRIBUTE_CONTEXT = 1)
    CUcontext ctx = nullptr;
    CUresult r = drv().PointerGetAttribute(&ctx, 1, srcBuf);
    if (r != 0 || !ctx) {
        drv().CtxGetCurrent(&ctx);
        if (!ctx) { log("no CUDA context for the frame: " + err(r)); return false; }
    }
    Module& M = moduleFor(ctx);
    if (!M.ok) return false;
    if ((r = drv().CtxPush(ctx)) != 0) { log("cuCtxPushCurrent: " + err(r)); return false; }
    CUstream st = (CUstream)stream;

    KParams& k = fp.k;
    k.srcRow = srcRowFloats; k.dstRow = dstRowFloats; k.offX = offX; k.offY = offY; k.srcW = srcW; k.srcH = srcH;
    const int w = k.w, h = k.h;
    auto t0 = std::chrono::steady_clock::now();

    Frame F{&M, st};
    CUdeviceptr luts = F.bytes(fp.luts.data(), fp.luts.size() * 4);
    CUdeviceptr kb = F.bytes(&k, sizeof(KParams));   // параметри кадру — один раз у пам'ять відеокарти
    CUdeviceptr dummy = F.buf(16);
    CUdeviceptr lin = dummy, halo = dummy;
    if (k.needFrame && !F.failed) {
        lin = F.buf((size_t)w * h * 12);
        F.run(K_STAGE1, w, h, {&srcBuf, &lin, &luts, &kb});
        if (fp.lens.on) {
            LensP lp = fp.lens.p;
            CUdeviceptr lb[3]; const int ds[3] = {lp.d1, lp.d2, lp.d3}, lw[3] = {lp.w1, lp.w2, lp.w3}, lh[3] = {lp.h1, lp.h2, lp.h3};
            const float sg[3] = {lp.s1, lp.s2, lp.s3};
            CUdeviceptr tmp = F.buf((size_t)lw[0] * lh[0] * 12);   // рівень 1 — найбільший
            for (int i = 0; i < 3; ++i) {
                lb[i] = F.buf((size_t)lw[i] * lh[i] * 12);
                DownP dp{w, h, ds[i], lw[i], lh[i], 0, 0, 0, 0.0f, 0, 0, 0};
                F.run(K_DOWN, lw[i], lh[i], {&lin, &lb[i], &dp});
                F.blur(lb[i], lw[i], lh[i], sg[i] / ds[i], tmp);
            }
            CUdeviceptr lpb = F.bytes(&lp, sizeof(LensP));
            F.run(K_LENSMIX, w, h, {&lin, &lb[0], &lb[1], &lb[2], &lpb});
        }
        if (fp.filmResPx >= 0.3f) { CUdeviceptr tmp = F.buf((size_t)w * h * 12); F.blur(lin, w, h, fp.filmResPx, tmp); }
        if (fp.halOn) {
            struct Lv { int ds, w, h; CUdeviceptr b; };
            std::vector<Lv> pyr;
            Lv l0{k.ds0, k.aw, k.ah, F.buf((size_t)k.aw * k.ah * 12)};
            DownP dp{w, h, k.ds0, k.aw, k.ah, 1, 0, 0, fp.halT, 0, 0, 0};
            F.run(K_DOWN, l0.w, l0.h, {&lin, &l0.b, &dp});
            pyr.push_back(l0);
            while (pyr.back().w > 8 && pyr.back().h > 8 && pyr.back().ds < 64) {
                Lv p = pyr.back();
                Lv q{p.ds * 2, (p.w + 1) / 2, (p.h + 1) / 2, 0};
                q.b = F.buf((size_t)q.w * q.h * 12);
                Down2P d2{p.w, p.h, q.w, q.h};
                F.run(K_DOWN2, q.w, q.h, {&p.b, &q.b, &d2});
                pyr.push_back(q);
            }
            CUdeviceptr acc = F.buf((size_t)k.aw * k.ah * 12);
            Down2P zp{0, 0, k.aw, k.ah};
            F.run(K_ZERO, k.aw, k.ah, {&acc, &zp});
            CUdeviceptr t1 = F.buf((size_t)k.aw * k.ah * 12);
            CUdeviceptr t2 = F.buf((size_t)k.aw * k.ah * 12);
            for (auto& cpt : fp.halComps) {
                size_t li = 0;
                while (li + 1 < pyr.size() && cpt.sigmaPx / pyr[li + 1].ds >= 1.6f) ++li;
                Lv L = pyr[li];
                float sg = cpt.sigmaPx / L.ds;
                int r2 = 0; std::vector<float> wt(1, 1.0f);   // σ < 0.3 — без розмиття (як на процесорі)
                if (sg >= 0.3f) wt = svitfilm::blurWeights(sg, r2);
                CUdeviceptr wb = F.bytes(wt.data(), wt.size() * 4);
                BlurP bp{L.w, L.h, r2, 0};
                F.run(K_BLURH, L.w, L.h, {&L.b, &t2, &wb, &bp});
                F.run(K_BLURV, L.w, L.h, {&t2, &t1, &wb, &bp});
                AccP ap{L.w, L.h, k.aw, k.ah, (float)k.ds0 / L.ds, cpt.weight, 0, 0};
                F.run(K_ACCUM, k.aw, k.ah, {&t1, &acc, &ap});
            }
            if (k.maskOn) halo = F.buf((size_t)w * h * 12);
            F.run(K_HALAPPLY, w, h, {&lin, &acc, &halo, &kb});
        }
        if (fp.bloomOn) {
            CUdeviceptr b = F.buf((size_t)k.bloomW * k.bloomH * 12);
            CUdeviceptr tmp = F.buf((size_t)k.bloomW * k.bloomH * 12);
            DownP dp{w, h, k.bloomDs, k.bloomW, k.bloomH, 2, 0, 0, 0.0f, 0, 0, 0};
            F.run(K_DOWN, k.bloomW, k.bloomH, {&lin, &b, &dp});
            F.blur(b, k.bloomW, k.bloomH, fp.bloomSigma / k.bloomDs, tmp);
            F.run(K_BLOOMMIX, w, h, {&lin, &b, &kb});
        }
    }
    F.run(K_FINAL, w, h, {&srcBuf, &dstBuf, &lin, &luts, &kb, &halo});
    // чекаємо кінця кадру: проміжні буфери пулу знову вільні, а помилки видно одразу
    r = drv().StreamSynchronize(st);
    if (r != 0) F.fail("stream: " + err(r));
    if (measure && gpuMs)
        *gpuMs = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    F.release();
    CUcontext dummyCtx; drv().CtxPop(&dummyCtx);
    if (F.failed) { log("render failed: " + F.why); return false; }
    return true;
}

}  // namespace svitcuda
#endif
