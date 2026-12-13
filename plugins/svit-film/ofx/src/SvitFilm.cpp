// Svit Film — OpenFX-плагін для DaVinci Resolve (Effects → OpenFX → Svit → Svit Film).
// Обгортка над svitfilm_core.h: опис ефекту, повзунки й обробка кадру.
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <atomic>
#include <mutex>
#include <thread>
#include <string>
#include <vector>
#include <fstream>
#include <sys/stat.h>

#if !defined(_WIN32)
#include <dlfcn.h>
#include <spawn.h>
#include <sys/wait.h>
extern char** environ;
#else
#ifndef NOMINMAX
#define NOMINMAX
#endif
#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#include <windows.h>
#endif

#include "ofxCore.h"
#include "ofxImageEffect.h"
#include "ofxParam.h"
#include "ofxProperty.h"
#include "svitfilm_core.h"
#include "svit_looks.h"
#include "gpu_plan.h"
#include "ofxGPURender.h"
#if defined(__APPLE__) || defined(SVIT_METAL_CHECK)
#include "metal_backend.h"
#endif
#if defined(_WIN32) || defined(SVIT_CUDA_CHECK)
#include "cuda_backend.h"
#endif

#ifndef SVIT_VERSION
#define SVIT_VERSION "dev"
#endif

#if defined(_WIN32)
#define SVIT_EXPORT extern "C" __declspec(dllexport)
#else
#define SVIT_EXPORT extern "C" __attribute__((visibility("default")))
#endif

namespace {

OfxHost* gHost = nullptr;
const OfxImageEffectSuiteV1* gEffect = nullptr;
const OfxPropertySuiteV1* gProp = nullptr;
const OfxParameterSuiteV1* gParam = nullptr;

void setHost(OfxHost* h) { gHost = h; }

#if defined(_WIN32)
// Windows: шляхи в UTF-8 усередині плагіна, на диск — через «широкі» функції (кирилиця в імені користувача)
std::wstring widen(const std::string& s) {
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, nullptr, 0);
    if (n <= 1) return std::wstring();
    std::wstring w((size_t)n - 1, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, &w[0], n);
    return w;
}
std::string narrow(const wchar_t* w) {
    int n = WideCharToMultiByte(CP_UTF8, 0, w, -1, nullptr, 0, nullptr, nullptr);
    if (n <= 1) return std::string();
    std::string s((size_t)n - 1, '\0');
    WideCharToMultiByte(CP_UTF8, 0, w, -1, &s[0], n, nullptr, nullptr);
    return s;
}
// %APPDATA%\Svit Film  або  %LOCALAPPDATA%\Svit Film (створюється за потреби)
std::string winDir(const wchar_t* var) {
    const wchar_t* v = _wgetenv(var);
    if (!v || !*v) v = _wgetenv(L"TEMP");
    if (!v) return std::string();
    std::wstring d = std::wstring(v) + L"\\Svit Film";
    CreateDirectoryW(d.c_str(), nullptr);
    return narrow(d.c_str());
}
FILE* wopen(const std::string& path, const wchar_t* mode) { return _wfopen(widen(path).c_str(), mode); }
#endif

OfxStatus onLoad() {
    if (!gHost) return kOfxStatErrMissingHostFeature;
    gEffect = (const OfxImageEffectSuiteV1*)gHost->fetchSuite(gHost->host, kOfxImageEffectSuite, 1);
    gProp = (const OfxPropertySuiteV1*)gHost->fetchSuite(gHost->host, kOfxPropertySuite, 1);
    gParam = (const OfxParameterSuiteV1*)gHost->fetchSuite(gHost->host, kOfxParameterSuite, 1);
    return (gEffect && gProp && gParam) ? kOfxStatOK : kOfxStatErrMissingHostFeature;
}

OfxStatus describe(OfxImageEffectHandle effect) {
    OfxPropertySetHandle p;
    gEffect->getPropertySet(effect, &p);
    gProp->propSetString(p, kOfxPropLabel, 0, "Svit Film");
    gProp->propSetString(p, kOfxPropShortLabel, 0, "Svit Film");
    gProp->propSetString(p, kOfxPropLongLabel, 0, "Svit Film — film emulation");
    gProp->propSetString(p, kOfxPropPluginDescription, 0,
                         "Film emulation by SadSvit: negative -> print density pipeline, 20 camera stocks, 3 print stocks, "
                         "halation, bloom, density grain. Stock data are experimental estimates, not measurements.");
    gProp->propSetString(p, kOfxImageEffectPluginPropGrouping, 0, "Svit");
    gProp->propSetString(p, kOfxImageEffectPropSupportedContexts, 0, kOfxImageEffectContextFilter);
    gProp->propSetString(p, kOfxImageEffectPropSupportedContexts, 1, kOfxImageEffectContextGeneral);
    gProp->propSetString(p, kOfxImageEffectPropSupportedPixelDepths, 0, kOfxBitDepthFloat);
    gProp->propSetInt(p, kOfxImageEffectPropSupportsTiles, 0, 0);
    gProp->propSetInt(p, kOfxImageEffectPropSupportsMultiResolution, 0, 0);
    gProp->propSetInt(p, kOfxImageEffectPropTemporalClipAccess, 0, 0);
    gProp->propSetInt(p, kOfxImageEffectPluginPropHostFrameThreading, 0, 0);   // потоки — наші
    gProp->propSetString(p, kOfxImageEffectPluginRenderThreadSafety, 0, kOfxImageEffectRenderFullySafe);
#if defined(__APPLE__) || defined(SVIT_METAL_CHECK)
    // відеокарта Мака: оголошуємо Metal, лише якщо ядра справді скомпілювалися на цьому Маку
    if (std::getenv("SVIT_FILM_NO_METAL") == nullptr && svitmetal::available())
        gProp->propSetString(p, kOfxImageEffectPropMetalRenderSupported, 0, "true");
#endif
#if defined(_WIN32) || defined(SVIT_CUDA_CHECK)
    // відеокарта NVIDIA (Windows): оголошуємо CUDA, лише якщо драйвер справді скомпілював наші ядра
    if (std::getenv("SVIT_FILM_NO_CUDA") == nullptr && svitcuda::available()) {
        gProp->propSetString(p, kOfxImageEffectPropCudaRenderSupported, 0, "true");
        gProp->propSetString(p, kOfxImageEffectPropCudaStreamSupported, 0, "true");
    }
#endif
    return kOfxStatOK;
}

// ---- параметри
OfxPropertySetHandle defineGroup(OfxParamSetHandle ps, const char* name, const char* label, bool open = true) {
    OfxPropertySetHandle pp;
    gParam->paramDefine(ps, kOfxParamTypeGroup, name, &pp);
    gProp->propSetString(pp, kOfxPropLabel, 0, label);
    gProp->propSetInt(pp, kOfxParamPropGroupOpen, 0, open ? 1 : 0);
    return pp;
}

void defineDouble(OfxParamSetHandle ps, const char* name, const char* label, double def, double mn, double mx,
                  const char* parent, const char* hint, double incr = 0.01, int digits = 2) {
    OfxPropertySetHandle pp;
    gParam->paramDefine(ps, kOfxParamTypeDouble, name, &pp);
    gProp->propSetString(pp, kOfxPropLabel, 0, label);
    gProp->propSetString(pp, kOfxParamPropHint, 0, hint);
    gProp->propSetString(pp, kOfxParamPropDoubleType, 0, kOfxParamDoubleTypeScale);
    gProp->propSetDouble(pp, kOfxParamPropDefault, 0, def);
    gProp->propSetDouble(pp, kOfxParamPropMin, 0, mn);
    gProp->propSetDouble(pp, kOfxParamPropMax, 0, mx);
    gProp->propSetDouble(pp, kOfxParamPropDisplayMin, 0, mn);
    gProp->propSetDouble(pp, kOfxParamPropDisplayMax, 0, mx);
    gProp->propSetDouble(pp, kOfxParamPropIncrement, 0, incr);
    gProp->propSetInt(pp, kOfxParamPropDigits, 0, digits);
    gProp->propSetInt(pp, kOfxParamPropAnimates, 0, 1);
    if (parent) gProp->propSetString(pp, kOfxParamPropParent, 0, parent);
}

void defineLabel(OfxParamSetHandle ps, const char* name, const char* label, const char* def, const char* parent) {
    OfxPropertySetHandle pp;
    gParam->paramDefine(ps, kOfxParamTypeString, name, &pp);
    gProp->propSetString(pp, kOfxPropLabel, 0, label);
    gProp->propSetString(pp, kOfxParamPropStringMode, 0, kOfxParamStringIsLabel);
    gProp->propSetString(pp, kOfxParamPropDefault, 0, def);
    gProp->propSetInt(pp, kOfxParamPropAnimates, 0, 0);
    gProp->propSetInt(pp, kOfxParamPropEvaluateOnChange, 0, 0);
    gProp->propSetInt(pp, kOfxParamPropPersistant, 0, 0);
    if (parent) gProp->propSetString(pp, kOfxParamPropParent, 0, parent);
}

void defineChoice(OfxParamSetHandle ps, const char* name, const char* label, const char* const* opts, int n,
                  int def, const char* parent, const char* hint) {
    OfxPropertySetHandle pp;
    gParam->paramDefine(ps, kOfxParamTypeChoice, name, &pp);
    gProp->propSetString(pp, kOfxPropLabel, 0, label);
    gProp->propSetString(pp, kOfxParamPropHint, 0, hint);
    for (int i = 0; i < n; ++i) gProp->propSetString(pp, kOfxParamPropChoiceOption, i, opts[i]);
    gProp->propSetInt(pp, kOfxParamPropDefault, 0, def);
    gProp->propSetInt(pp, kOfxParamPropAnimates, 0, 0);
    if (parent) gProp->propSetString(pp, kOfxParamPropParent, 0, parent);
}

// ---- Улюблені образи: ~/Library/Application Support/Svit Film/favorites.txt (назва образу в рядку)
std::string favDir() {
#if defined(_WIN32)
    return winDir(L"APPDATA");                      // %APPDATA%\Svit Film
#endif
    const char* home = std::getenv("HOME");
    std::string h = home ? home : "/tmp";
#ifdef __APPLE__
    return h + "/Library/Application Support/Svit Film";
#else
    return h + "/.svitfilm";
#endif
}
std::vector<std::string> readFavs() {
    std::vector<std::string> v;
#if defined(_WIN32)
    if (FILE* wf = wopen(favDir() + "\\favorites.txt", L"rb")) {
        char buf[512];
        while (std::fgets(buf, sizeof buf, wf)) {
            std::string line(buf);
            while (!line.empty() && (line.back() == '\n' || line.back() == '\r')) line.pop_back();
            if (line.empty()) continue;
            for (auto& l : svitfilm::looks())
                if (line == l.name) { v.push_back(line); break; }
        }
        std::fclose(wf);
    }
    return v;
#endif
    std::ifstream f(favDir() + "/favorites.txt");
    std::string line;
    while (std::getline(f, line)) {
        if (line.empty()) continue;
        for (auto& l : svitfilm::looks())
            if (line == l.name) { v.push_back(line); break; }   // лише ті, що існують
    }
    return v;
}
void writeFavs(const std::vector<std::string>& v) {
#if defined(_WIN32)
    if (FILE* wf = wopen(favDir() + "\\favorites.txt", L"wb")) {
        for (auto& n : v) std::fprintf(wf, "%s\n", n.c_str());
        std::fclose(wf);
    }
    return;
#endif
    std::string d = favDir();
#if !defined(_WIN32)
    std::string parent = d.substr(0, d.rfind('/'));
    mkdir(parent.c_str(), 0755); mkdir(d.c_str(), 0755);
    std::ofstream f(d + "/favorites.txt");
    for (auto& n : v) f << n << "\n";
#endif
}
static std::vector<std::string> gFavMenu;   // що показано в меню «★ Favourites» (знімок при завантаженні плагіна)

void defineButton(OfxParamSetHandle ps, const char* name, const char* label, const char* parent,
                  const char* hint) {
    OfxPropertySetHandle pp;
    gParam->paramDefine(ps, kOfxParamTypePushButton, name, &pp);
    gProp->propSetString(pp, kOfxPropLabel, 0, label);
    gProp->propSetString(pp, kOfxParamPropHint, 0, hint);
    if (parent) gProp->propSetString(pp, kOfxParamPropParent, 0, parent);
}

void defineBool(OfxParamSetHandle ps, const char* name, const char* label, int def, const char* parent,
                const char* hint) {
    OfxPropertySetHandle pp;
    gParam->paramDefine(ps, kOfxParamTypeBoolean, name, &pp);
    gProp->propSetString(pp, kOfxPropLabel, 0, label);
    gProp->propSetString(pp, kOfxParamPropHint, 0, hint);
    gProp->propSetInt(pp, kOfxParamPropDefault, 0, def);
    gProp->propSetInt(pp, kOfxParamPropAnimates, 0, 0);
    if (parent) gProp->propSetString(pp, kOfxParamPropParent, 0, parent);
}

OfxStatus describeInContext(OfxImageEffectHandle effect, OfxPropertySetHandle /*inArgs*/) {
    OfxPropertySetHandle cp;
    gEffect->clipDefine(effect, kOfxImageEffectSimpleSourceClipName, &cp);
    gProp->propSetString(cp, kOfxImageEffectPropSupportedComponents, 0, kOfxImageComponentRGBA);
    gProp->propSetInt(cp, kOfxImageClipPropIsMask, 0, 0);
    gProp->propSetInt(cp, kOfxImageEffectPropSupportsTiles, 0, 0);
    gEffect->clipDefine(effect, kOfxImageEffectOutputClipName, &cp);
    gProp->propSetString(cp, kOfxImageEffectPropSupportedComponents, 0, kOfxImageComponentRGBA);
    gProp->propSetInt(cp, kOfxImageEffectPropSupportsTiles, 0, 0);

    OfxParamSetHandle ps;
    gEffect->getParamSet(effect, &ps);

    using namespace svitfilm;
    std::vector<const char*> stockNames, printNames;
    for (int k = 0; k < kNumStocks; ++k) stockNames.push_back(kStocks[k].name);
    for (int k = 0; k < kNumPrints; ++k) printNames.push_back(kPrints[k].name);
    printNames.push_back("Film Scan (no print)");

    gFavMenu = readFavs();
    std::vector<std::string> lookNameStore = {"None (clean)"};
    for (auto& l : looks()) {
        bool fav = false;
        for (auto& f : gFavMenu) if (f == l.name) fav = true;
        lookNameStore.push_back(fav ? std::string("\xE2\x98\x85 ") + l.name : std::string(l.name));
    }
    std::vector<const char*> lookNames;
    for (auto& n : lookNameStore) lookNames.push_back(n.c_str());
    std::vector<std::string> favStore = {gFavMenu.empty() ? "(none yet - pick a look and press Add / Remove Favourite)" : "Pick a favourite..."};
    for (auto& f : gFavMenu) favStore.push_back(f);
    std::vector<const char*> favNames;
    for (auto& n : favStore) favNames.push_back(n.c_str());
    defineGroup(ps, "gLook", "Svit Look");
    defineChoice(ps, "favLook", "\xE2\x98\x85 Favourites", favNames.data(), (int)favNames.size(), 0, "gLook",
                 "Your favourite looks. New favourites appear here after DaVinci restarts.");
    defineChoice(ps, "look", "Look", lookNames.data(), (int)lookNames.size(), 0, "gLook",
                 "Ready looks (\xE2\x98\x85 = favourite). None = clean image, nothing applied.");
    defineButton(ps, "favToggle", "\xE2\x98\x85 Add / Remove Favourite", "gLook", "Add the current look to favourites, or remove it.");
    defineBool(ps, "lookApplyAll", "Apply All Settings", 1, "gLook",
               "On: picking a look sets every control below to the look's values - tweak anything. "
               "Off: the look works underneath and the controls stay at zero; whatever you change is added on top of the look.");
    defineDouble(ps, "lookAmount", "Look Amount", 100.0, 0.0, 200.0, "gLook",
                 "Strength of the look: 0 = no look, 100 = as designed, 200 = double. Re-applies the look.", 1, 1);
    defineLabel(ps, "lookInfo", "About", "Pick a look or set everything by hand.", "gLook");

    defineGroup(ps, "gInput", "Input");
    defineChoice(ps, "input", "Source", kInputNames, kNumInputs, IN_REC709, "gInput",
                 "Colour space and gamma of what comes into this node.");

    defineGroup(ps, "gExposure", "Exposure");
    defineDouble(ps, "exposure", "Exposure", 0.0, -4.0, 4.0, "gExposure", "Exposure in stops, before the film.");
    defineDouble(ps, "blacks", "Blacks", 0.0, -1.0, 1.0, "gExposure", "Lift (+) or crush (-) the shadows before the film.");
    defineDouble(ps, "whites", "Whites", 0.0, -1.0, 1.0, "gExposure", "Brighter (+) or darker (-) highlights before the film.");
    defineDouble(ps, "temp", "Temperature", 0.0, -1.0, 1.0, "gExposure", "Warmer / cooler light on the film.");
    defineDouble(ps, "tint", "Tint", 0.0, -1.0, 1.0, "gExposure", "Greener / more magenta light on the film.");

    defineGroup(ps, "gLens", "Lens");
    defineBool(ps, "lensOn", "Enabled", 0, "gLens", "Vintage lens: distortion, fringes, soft swirly edges, black frames.");
    {
        static std::vector<std::string> st = {"Custom"};
        static std::vector<const char*> nm;
        if (nm.empty()) { for (auto& l : svitfilm::lensPresets()) st.push_back(l.name); for (auto& x : st) nm.push_back(x.c_str()); }
        defineChoice(ps, "lensProfile", "Lens", nm.data(), (int)nm.size(), 0, "gLens", "Pick a lens - the sliders below are set, then tweak.");
    }
    defineDouble(ps, "distortion", "Distortion", 0.0, -100.0, 100.0, "gLens", "+ barrel / fisheye bulge, - pincushion.");
    defineDouble(ps, "lensZoom", "Zoom", 100.0, 50.0, 200.0, "gLens", "Scale the picture inside the lens (crop in / out).");
    defineDouble(ps, "chromAb", "Chromatic Aberration", 0.0, 0.0, 100.0, "gLens", "Red/blue colour fringes toward the edges.");
    defineDouble(ps, "edgeBlur", "Edge Softness", 0.0, 0.0, 100.0, "gLens", "Corners go soft like old glass.");
    defineDouble(ps, "swirl", "Swirl", 0.0, 0.0, 100.0, "gLens", "Edge blur spins around the centre (Helios / Petzval).");
    defineDouble(ps, "tiltShift", "Tilt-Shift", 0.0, 0.0, 100.0, "gLens", "Blur top and bottom, sharp band in the middle.");
    defineDouble(ps, "lensGlow", "Glow", 0.0, 0.0, 100.0, "gLens", "Soft halo of old uncoated glass wide open.");
    defineDouble(ps, "lensVig", "Lens Vignette", 0.0, 0.0, 100.0, "gLens", "Natural light falloff of the lens.");
    {
        static const char* fr[] = {"None", "Round (Fisheye)", "Film Gate (rounded)", "4:3 Gate"};
        defineChoice(ps, "frameMode", "Black Frame", fr, 4, 0, "gLens", "Black mask like a real lens or camera gate.");
    }
    defineDouble(ps, "frameSize", "Frame Size", 100.0, 30.0, 150.0, "gLens", "Size of the black frame opening.");
    defineDouble(ps, "frameSoft", "Frame Softness", 20.0, 0.0, 100.0, "gLens", "Soft or hard edge of the frame.");
    defineLabel(ps, "lensInfo", "About", "Pick a lens or set the sliders.", "gLens");

    defineGroup(ps, "gFilm", "Film");
    defineChoice(ps, "stock", "Profile", stockNames.data(), kNumStocks, 1, "gFilm", "Camera film stock.");
    defineDouble(ps, "pushPull", "Push/Pull (Ev)", 0.0, -2.0, 3.0, "gFilm",
                 "Push (+) / pull (-) processing: contrast, fog and grain change; the print is re-timed.", 0.1, 3);
    defineBool(ps, "filmOn", "Enabled", 0, "gFilm", "Off = neutral reference negative.");
    defineLabel(ps, "status", "Profile Status", kStocks[1].status, "gFilm");

    defineGroup(ps, "gDev", "Film Developer", false);
    defineDouble(ps, "contrastBoost", "Contrast Boost", 0.0, -100.0, 100.0, "gDev", "Development contrast (negative gamma).", 1, 1);
    defineDouble(ps, "gammaCorr", "Gamma Correction", 0.0, -100.0, 100.0, "gDev", "Midtone density.", 1, 1);
    defineDouble(ps, "colorSep", "Color Separation", 100.0, 0.0, 200.0, "gDev", "Interlayer (DIR) colour separation of the stock.", 1, 1);
    defineDouble(ps, "colorBoost", "Color Boost", 0.0, -100.0, 100.0, "gDev", "Dye density saturation.", 1, 1);
    defineBool(ps, "devOn", "Enabled", 0, "gDev", "Turn the developer controls on.");

    defineGroup(ps, "gComp", "Film Compression", false);
    defineDouble(ps, "impact", "Impact", 60.0, 0.0, 100.0, "gComp", "Highlight compression strength.", 1, 1);
    defineDouble(ps, "compWhite", "White Point", 100.0, 0.0, 100.0, "gComp", "Where compression starts.", 1, 1);
    defineDouble(ps, "tonalRange", "Tonal Range", 30.0, 0.0, 100.0, "gComp", "How soft the compression is.", 1, 1);
    defineDouble(ps, "colorDensity", "Color Density", 50.0, 0.0, 100.0, "gComp", "Subtractive density: saturated colours get deeper.", 1, 1);
    defineBool(ps, "compOn", "Enabled", 0, "gComp", "Turn film compression on.");

    defineGroup(ps, "gPrint", "Print");
    defineChoice(ps, "print", "Print Film", printNames.data(), (int)printNames.size(), 0, "gPrint",
                 "Print stock the negative is printed on, or a flat film scan.");
    defineDouble(ps, "printExposure", "Print Exposure", 0.0, -2.0, 2.0, "gPrint", "Brighter (+) / darker (-) print.", 0.01, 2);
    defineDouble(ps, "lightR", "Printer Light R", 0.0, -12.0, 12.0, "gPrint", "Printer points: + = more red light = less red.", 0.5, 1);
    defineDouble(ps, "lightG", "Printer Light G", 0.0, -12.0, 12.0, "gPrint", "Printer points: + = more green light = less green.", 0.5, 1);
    defineDouble(ps, "lightB", "Printer Light B", 0.0, -12.0, 12.0, "gPrint", "Printer points: + = more blue light = less blue.", 0.5, 1);
    defineBool(ps, "printOn", "Enabled", 0, "gPrint", "Off = neutral reference print.");

    defineGroup(ps, "gHal", "Halation");
    defineChoice(ps, "halProfile", "Profile", kHalProfileNames, kNumHalProfiles, 0, "gHal",
                 "Film format and anti-halation backing. Picking a profile sets the controls below and turns halation on. Custom = 35 mm and the backing of the chosen stock.");
    defineDouble(ps, "srcLimiter", "Source Limiter", 15.0, 0.0, 100.0, "gHal", "How bright a source must be to halate.", 1, 1);
    defineDouble(ps, "bgGain", "Background Gain", 80.0, 0.0, 100.0, "gHal", "Lower = halos only over darker backgrounds.", 1, 1);
    defineDouble(ps, "smoothness", "Smoothness", 50.0, 0.0, 100.0, "gHal", "Scattering in the emulsion: softer halos.", 1, 1);
    defineDouble(ps, "localDiff", "Local Diffusion", 15.0, 0.0, 100.0, "gHal", "Halo radius (effective base thickness).", 1, 1);
    defineDouble(ps, "globalDiff", "Global Diffusion", 25.0, 0.0, 100.0, "gHal", "Wide secondary red glare.", 1, 1);
    defineDouble(ps, "amplify", "Amplify", 70.0, 0.0, 100.0, "gHal", "Re-exposure strength of the red/green layers.", 1, 1);
    defineDouble(ps, "hue", "Hue", 50.0, 0.0, 100.0, "gHal", "0 = pure red, 100 = orange (green layer).", 1, 1);
    defineDouble(ps, "blueComp", "Blue Comp.", 100.0, 0.0, 100.0, "gHal", "Keeps halos visible over blue backgrounds.", 1, 1);
    defineDouble(ps, "halImpact", "Impact", 70.0, 0.0, 100.0, "gHal", "Opacity of the effect.", 1, 1);
    defineBool(ps, "maskMode", "Mask Mode", 0, "gHal", "Show the halation alone.");
    defineBool(ps, "halOn", "Enabled", 0, "gHal", "Turn halation on.");

    defineGroup(ps, "gBloom", "Bloom", false);
    defineDouble(ps, "bloom", "Bloom", 0.0, 0.0, 2.0, "gBloom", "Lens diffusion of bright areas.");

    defineGroup(ps, "gGrain", "Film Grain");
    defineChoice(ps, "grainProfile", "Profile", kGrainProfileNames, kNumGrainProfiles, 0, "gGrain",
                 "Format and speed. Picking a profile sets Size, Amount and the tone controls below and turns grain on. Custom = 35 mm, grain of the chosen stock.");
    defineDouble(ps, "grainSize", "Size", 12.0, 1.0, 40.0, "gGrain", "Dye cloud size, micrometres. Picking a Profile sets it.", 0.1, 2);
    defineDouble(ps, "grainAmount", "Amount", 35.0, 0.0, 100.0, "gGrain", "RMS granularity (35 = stock / preset value).", 1, 1);
    defineDouble(ps, "filmRes", "Film Resolution", 75.0, 0.0, 100.0, "gGrain", "Emulsion sharpness (MTF).", 1, 1);
    defineDouble(ps, "gShadows", "Shadows", 30.0, 0.0, 100.0, "gGrain", "Grain in the shadows.", 1, 1);
    defineDouble(ps, "gMid", "Midtones", 55.0, 0.0, 100.0, "gGrain", "Grain in the midtones.", 1, 1);
    defineDouble(ps, "gHigh", "Highlights", 65.0, 0.0, 100.0, "gGrain", "Grain in the highlights.", 1, 1);
    defineDouble(ps, "chroma", "Chroma", 65.0, 0.0, 100.0, "gGrain", "How independent the grain is in each colour layer.", 1, 1);
    defineChoice(ps, "filmType", "Film Type", kFilmTypeNames, 2, 0, "gGrain", "Grain in the negative (printed) or in the positive.");
    defineChoice(ps, "grainMode", "Mode", kGrainModeNames, 2, 0, "gGrain", "Analogue = clumped grain, Digital = clean noise.");
    defineBool(ps, "freezeGrain", "Freeze Grain", 0, "gGrain", "Keep the same grain on every frame.");
    defineBool(ps, "grainOn", "Enabled", 0, "gGrain", "Turn grain on.");

    defineGroup(ps, "gExpired", "Expired Film", false);
    defineDouble(ps, "age", "Age (years)", 0.0, 0.0, 30.0, "gExpired", "How long past its date: fog, colour shift, lost contrast, more grain.", 0.5, 1);
    defineChoice(ps, "storage", "Storage", kStorageNames, 3, 1, "gExpired", "Where the roll was kept.");

    defineGroup(ps, "gLeak", "Light Leak", false);
    defineDouble(ps, "leak", "Amount", 0.0, 0.0, 2.0, "gLeak", "Light leaking onto the film from the edge (exposes before development).");
    defineDouble(ps, "leakHue", "Hue", 40.0, 0.0, 100.0, "gLeak", "Red -> orange -> yellow.", 1, 1);
    defineDouble(ps, "leakSpeed", "Drift", 0.3, 0.0, 1.0, "gLeak", "How fast the leak moves.");
    defineChoice(ps, "leakPos", "Edge", kLeakPosNames, 5, 4, "gLeak", "Where the leak comes from. Random changes every ~2 s.");

    defineGroup(ps, "gLab", "Lab", false);
    defineDouble(ps, "cross", "Cross Process", 0.0, 0.0, 100.0, "gLab", "Slide film in negative chemistry: cyan shadows, yellow highlights.", 1, 1);
    defineDouble(ps, "flicker", "Flicker", 0.0, 0.0, 1.0, "gLab", "Exposure flicker from frame to frame.");

    defineGroup(ps, "gCamera", "Camera", false);
    defineDouble(ps, "vignette", "Vignette", 0.0, 0.0, 1.0, "gCamera", "Darker corners.");
    defineDouble(ps, "weave", "Gate Weave", 0.0, 0.0, 1.0, "gCamera", "Subtle frame jitter like a projector.");

    defineGroup(ps, "gExpand", "Expand");
    defineDouble(ps, "blackPoint", "Black Point", 0.0, -10.0, 20.0, "gExpand", "Output black point.");
    defineDouble(ps, "whitePoint", "White Point", 100.0, 50.0, 150.0, "gExpand", "Output white point.", 0.1, 1);
    defineChoice(ps, "colorMode", "Color Mode", kColorModeNames, kNumColorModes, 0, "gExpand", "Expand RGB or luminance only.");
    defineBool(ps, "expandOn", "Enabled", 1, "gExpand", "Turn expand on.");

    defineGroup(ps, "gOutput", "Output");
    defineChoice(ps, "output", "Output", kOutputNames, kNumOutputs, OUT_REC709, "gOutput", "Display colour space of the result.");
    defineDouble(ps, "mix", "Mix", 100.0, 0.0, 100.0, "gOutput", "Blend with the neutral (no film) rendering.", 1, 1);
    defineBool(ps, "fastPreview", "Fast Preview", 0, "gOutput",
               "Process at half resolution for smooth playback. Turn off before the final render.");

    defineGroup(ps, "gAbout", "Svit Film v" SVIT_VERSION, false);
    defineButton(ps, "update", "Update Svit Film", "gAbout", "Check GitHub for a new Svit Film version and install it.");
    return kOfxStatOK;
}

// ---- оновлення: кнопка запускає Contents/Resources/update.sh окремим процесом (DaVinci не чекає)
void launchUpdate() {
#if defined(__APPLE__) || defined(SVIT_METAL_CHECK)
    Dl_info info;
    if (!dladdr((const void*)&launchUpdate, &info) || !info.dli_fname) return;
    std::string bin = info.dli_fname;                       // .../Contents/MacOS/SvitFilm.ofx
    std::string::size_type k = bin.rfind("/MacOS/");
    if (k == std::string::npos) return;
    std::string script = bin.substr(0, k) + "/Resources/update.sh";
    std::string cmd = "/bin/bash '" + script + "' '" SVIT_VERSION "' >/dev/null 2>&1 &";
    char* argv[] = {(char*)"/bin/sh", (char*)"-c", (char*)cmd.c_str(), nullptr};
    pid_t pid;
    if (posix_spawn(&pid, "/bin/sh", nullptr, nullptr, argv, environ) == 0) {
        int st; waitpid(pid, &st, 0);                      // sh одразу виходить, скрипт живе у фоні
    }
#elif defined(_WIN32)
    // ...\SvitFilm.ofx.bundle\Contents\Win64\SvitFilm.ofx → ...\Contents\Resources\update.ps1
    HMODULE hm = nullptr;
    if (!GetModuleHandleExW(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                            reinterpret_cast<LPCWSTR>(&launchUpdate), &hm)) return;
    std::vector<wchar_t> buf(4096);
    DWORD n = GetModuleFileNameW(hm, buf.data(), (DWORD)buf.size());
    if (!n || n >= buf.size()) return;
    std::wstring bin(buf.data(), n);
    std::wstring::size_type k = bin.rfind(L"\\Win64\\");
    if (k == std::wstring::npos) return;
    std::wstring script = bin.substr(0, k) + L"\\Resources\\update.ps1";
    std::wstring cmd = L"powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"" + script +
                       L"\" " + widen(SVIT_VERSION);
    STARTUPINFOW si; ZeroMemory(&si, sizeof si); si.cb = sizeof si;
    PROCESS_INFORMATION pi; ZeroMemory(&pi, sizeof pi);
    // дозволяємо скрипту вивести своє вікно на передній план (DaVinci зараз активна програма — вона може це дати)
    AllowSetForegroundWindow(ASFW_ANY);
    if (CreateProcessW(nullptr, &cmd[0], nullptr, nullptr, FALSE, CREATE_NO_WINDOW, nullptr, nullptr, &si, &pi)) {
        CloseHandle(pi.hThread); CloseHandle(pi.hProcess);   // DaVinci не чекає: скрипт живе сам
    } else {
        svitcuda::log("update: CreateProcess failed, error " + std::to_string((unsigned long)GetLastError()));
    }
#endif
}

int getI(OfxImageEffectHandle inst, const char* name, OfxTime t);
double getD(OfxImageEffectHandle inst, const char* name, OfxTime t);

static thread_local int gApplying = 0;   // ми самі зараз ставимо значення — вкладені зміни ігноруємо
struct ApplyGuard { ApplyGuard() { ++gApplying; } ~ApplyGuard() { --gApplying; } };
// поле «Profile Status»: показує, що профіль — оцінка, а не виміряні дані
void updateStatus(OfxImageEffectHandle inst) {
    OfxParamSetHandle ps; OfxParamHandle h;
    gEffect->getParamSet(inst, &ps);
    if (gParam->paramGetHandle(ps, "status", &h, nullptr) != kOfxStatOK) return;
    svitfilm::Params p;
    p.stock = getI(inst, "stock", 0); p.filmOn = getI(inst, "filmOn", 0) != 0;
    if (gParam->paramSetValue) gParam->paramSetValue(h, svitfilm::statusText(p));
}

// вибір образу. Apply All Settings увімкнено — усі повзунки стають як в образі; вимкнено (або None) —
// повзунки скидаються в чистий стан (у режимі «поверх образу» це означає «рівно образ»).
void applyLookParams(OfxImageEffectHandle inst) {
    if (!gParam->paramSetValue) return;
    ApplyGuard guard;
    int i = getI(inst, "look", 0);
    bool all = getI(inst, "lookApplyAll", 0) != 0;
    svitfilm::Params P = svitfilm::neutralParams();
    if (i > 0 && all && !svitfilm::applyLook(P, i, getD(inst, "lookAmount", 0) / 100.0)) return;
    OfxParamSetHandle ps; OfxParamHandle h;
    gEffect->getParamSet(inst, &ps);
    for (auto& f : svitfilm::lookFields()) {
        if (gParam->paramGetHandle(ps, f.name, &h, nullptr) != kOfxStatOK) continue;
        double v = svitfilm::getField(P, f);
        if (f.d) gParam->paramSetValue(h, v); else gParam->paramSetValue(h, (int)v);
    }
    if (gParam->paramGetHandle(ps, "lookInfo", &h, nullptr) == kOfxStatOK)
        gParam->paramSetValue(h, i > 0 ? svitfilm::looks()[i - 1].info : "Clean image. Pick a look or set everything by hand.");
    updateStatus(inst);
}

void applyLensPreset(OfxImageEffectHandle inst) {
    if (!gParam->paramSetValue) return;
    int i = getI(inst, "lensProfile", 0);
    if (i <= 0 || i > (int)svitfilm::lensPresets().size()) return;
    ApplyGuard guard;
    const auto& L = svitfilm::lensPresets()[i - 1];
    OfxParamSetHandle ps; OfxParamHandle h;
    gEffect->getParamSet(inst, &ps);
    auto setD = [&](const char* n, double v) { if (gParam->paramGetHandle(ps, n, &h, nullptr) == kOfxStatOK) gParam->paramSetValue(h, v); };
    auto setI = [&](const char* n, int v) { if (gParam->paramGetHandle(ps, n, &h, nullptr) == kOfxStatOK) gParam->paramSetValue(h, v); };
    setI("lensOn", 1);
    setD("distortion", L.dist); setD("lensZoom", L.zoom); setD("chromAb", L.ca); setD("edgeBlur", L.blur); setD("swirl", L.swirl);
    setD("tiltShift", L.tilt); setD("lensVig", L.vig); setD("lensGlow", L.glow); setI("frameMode", L.frame); setD("frameSize", L.fsize); setD("frameSoft", L.fsoft);
    if (gParam->paramGetHandle(ps, "lensInfo", &h, nullptr) == kOfxStatOK) gParam->paramSetValue(h, L.info);
}

// пресети Film Grain і Halation: вибір профілю ставить свої значення в повзунки (як у Dehancer), а не
// працює «невидимо під ними» — так було до 3.14, і здавалось, що пресет нічого не робить
struct ParamBatch {      // кілька змін одним кроком (одне «Undo»), а DaVinci точно оновлює панель
    OfxImageEffectHandle inst; OfxParamSetHandle ps = nullptr; OfxParamHandle h = nullptr;
    explicit ParamBatch(OfxImageEffectHandle i, const char* what) : inst(i) {
        gEffect->getParamSet(inst, &ps);
        if (gParam->paramEditBegin) gParam->paramEditBegin(ps, what);
    }
    ~ParamBatch() { if (gParam->paramEditEnd) gParam->paramEditEnd(ps); }
    void d(const char* n, double v) { if (gParam->paramGetHandle(ps, n, &h, nullptr) == kOfxStatOK) gParam->paramSetValue(h, v); }
    void i(const char* n, int v) { if (gParam->paramGetHandle(ps, n, &h, nullptr) == kOfxStatOK) gParam->paramSetValue(h, v); }
};
void applyGrainPreset(OfxImageEffectHandle inst) {
    if (!gParam->paramSetValue) return;
    const int g = getI(inst, "grainProfile", 0);
    if (g <= 0 || g >= svitfilm::kNumGrainProfiles) return;
    const int iso = (g - 1) % 3, gauge = (g - 1) / 3;          // ISO 50/250/500; 8/16/35/65 мм
    ApplyGuard guard;
    ParamBatch b(inst, "Grain Profile");
    b.i("grainOn", 1);
    b.d("grainSize", svitfilm::kIsoGrainUM[iso]);
    b.d("grainAmount", 35.0);
    static const double res[4] = {55.0, 65.0, 75.0, 85.0}, sh[3] = {25.0, 30.0, 40.0}, hi[3] = {60.0, 65.0, 70.0},
                        chr[3] = {55.0, 65.0, 75.0};
    b.d("filmRes", res[gauge]);
    b.d("gShadows", sh[iso]); b.d("gMid", 55.0); b.d("gHigh", hi[iso]);
    b.d("chroma", chr[iso]);
    b.i("grainMode", 0);
}
void applyHalPreset(OfxImageEffectHandle inst) {
    if (!gParam->paramSetValue) return;
    const int hp = getI(inst, "halProfile", 0);
    if (hp <= 0 || hp >= svitfilm::kNumHalProfiles) return;
    const bool noRemjet = (hp - 1) % 2 == 1;                  // без анти-ореольного шару — ореоли сильніші й ширші
    ApplyGuard guard;
    ParamBatch b(inst, "Halation Profile");
    b.i("halOn", 1);
    b.d("srcLimiter", noRemjet ? 10.0 : 15.0); b.d("bgGain", 80.0); b.d("smoothness", 50.0);
    b.d("localDiff", noRemjet ? 30.0 : 15.0); b.d("globalDiff", noRemjet ? 40.0 : 25.0);
    b.d("amplify", noRemjet ? 85.0 : 70.0); b.d("hue", noRemjet ? 35.0 : 50.0); b.d("blueComp", 100.0);
    b.d("halImpact", noRemjet ? 85.0 : 70.0);
}

void setInfo(OfxImageEffectHandle inst, const std::string& text) {
    OfxParamSetHandle ps; OfxParamHandle h;
    gEffect->getParamSet(inst, &ps);
    if (gParam->paramSetValue && gParam->paramGetHandle(ps, "lookInfo", &h, nullptr) == kOfxStatOK) gParam->paramSetValue(h, text.c_str());
}
void toggleFavourite(OfxImageEffectHandle inst) {
    int i = getI(inst, "look", 0);
    if (i <= 0 || i > (int)svitfilm::looks().size()) { setInfo(inst, "Pick a look first, then press Add / Remove Favourite."); return; }
    std::string name = svitfilm::looks()[i - 1].name;
    auto v = readFavs();
    bool had = false;
    for (size_t k = 0; k < v.size(); ++k) if (v[k] == name) { v.erase(v.begin() + k); had = true; break; }
    if (!had) v.push_back(name);
    writeFavs(v);
    setInfo(inst, had ? "Removed \"" + name + "\" from favourites (menu updates after DaVinci restart)."
                      : "\xE2\x98\x85 Added \"" + name + "\" to favourites (shows in the Favourites menu after DaVinci restart).");
}
void pickFavourite(OfxImageEffectHandle inst) {
    int f = getI(inst, "favLook", 0);
    if (f <= 0 || f > (int)gFavMenu.size() || !gParam->paramSetValue) return;
    OfxParamSetHandle ps; OfxParamHandle h;
    gEffect->getParamSet(inst, &ps);
    const auto& L = svitfilm::looks();
    for (int i = 0; i < (int)L.size(); ++i)
        if (gFavMenu[f - 1] == L[i].name) {
            if (gParam->paramGetHandle(ps, "look", &h, nullptr) == kOfxStatOK) gParam->paramSetValue(h, i + 1);
            applyLookParams(inst);
            break;
        }
    if (gParam->paramGetHandle(ps, "favLook", &h, nullptr) == kOfxStatOK) gParam->paramSetValue(h, 0);
}

OfxStatus instanceChanged(OfxImageEffectHandle inst, OfxPropertySetHandle inArgs) {
    char* type = nullptr; char* name = nullptr; char* reason = nullptr;
    gProp->propGetString(inArgs, kOfxPropType, 0, &type);
    gProp->propGetString(inArgs, kOfxPropName, 0, &name);
    gProp->propGetString(inArgs, kOfxPropChangeReason, 0, &reason);
    if (!type || !name || std::strcmp(type, kOfxTypeParameter)) return kOfxStatReplyDefault;
    // DaVinci не завжди позначає вибір у меню як UserEdited — приймаємо все, крім наших власних змін
    const bool user = gApplying == 0 && (!reason || std::strcmp(reason, kOfxChangePluginEdited) != 0);
    if (!std::strcmp(name, "favToggle") && user) toggleFavourite(inst);
    if (!std::strcmp(name, "favLook") && user) pickFavourite(inst);
    if (!std::strcmp(name, "lensProfile") && user) applyLensPreset(inst);
    if (!std::strcmp(name, "grainProfile") && user) applyGrainPreset(inst);
    if (!std::strcmp(name, "halProfile") && user) applyHalPreset(inst);
    if (!std::strcmp(name, "update") && (!reason || !std::strcmp(reason, kOfxChangeUserEdited))) launchUpdate();
    if (!std::strcmp(name, "stock") || !std::strcmp(name, "filmOn")) updateStatus(inst);
    if ((!std::strcmp(name, "look") || !std::strcmp(name, "lookAmount") || !std::strcmp(name, "lookApplyAll")) && user)
        applyLookParams(inst);
    return kOfxStatOK;
}

// ---- обробка
double getD(OfxImageEffectHandle inst, const char* name, OfxTime t) {
    OfxParamSetHandle ps; OfxParamHandle h; double v = 0;
    gEffect->getParamSet(inst, &ps);
    if (gParam->paramGetHandle(ps, name, &h, nullptr) == kOfxStatOK) gParam->paramGetValueAtTime(h, t, &v);
    return v;
}
int getI(OfxImageEffectHandle inst, const char* name, OfxTime t) {
    OfxParamSetHandle ps; OfxParamHandle h; int v = 0;
    gEffect->getParamSet(inst, &ps);
    if (gParam->paramGetHandle(ps, name, &h, nullptr) == kOfxStatOK) gParam->paramGetValueAtTime(h, t, &v);
    return v;
}

struct Img {
    OfxPropertySetHandle h = nullptr;
    void* data = nullptr; int rowBytes = 0; OfxRectI b{0, 0, 0, 0};
    std::string depth, comps;
    bool fetch(OfxImageClipHandle clip, OfxTime t) {
        if (gEffect->clipGetImage(clip, t, nullptr, &h) != kOfxStatOK || !h) return false;
        gProp->propGetPointer(h, kOfxImagePropData, 0, &data);
        gProp->propGetInt(h, kOfxImagePropRowBytes, 0, &rowBytes);
        gProp->propGetIntN(h, kOfxImagePropBounds, 4, &b.x1);
        char* s = nullptr;
        gProp->propGetString(h, kOfxImageEffectPropPixelDepth, 0, &s); depth = s ? s : "";
        gProp->propGetString(h, kOfxImageEffectPropComponents, 0, &s); comps = s ? s : "";
        return data != nullptr;
    }
    ~Img() { if (h) gEffect->clipReleaseImage(h); }
    const float* px(int x, int y) const { return (const float*)((const char*)data + (std::ptrdiff_t)(y - b.y1) * rowBytes) + (x - b.x1) * 4; }
    float* pxw(int x, int y) { return (float*)((char*)data + (std::ptrdiff_t)(y - b.y1) * rowBytes) + (x - b.x1) * 4; }
};

// Журнал швидкості: ~/Library/Logs/Svit Film.log — рядок на кожні 24 кадри (середній час, роздільність,
// скільки кадрів DaVinci рахує одночасно, скільки ядер). Щоб знати, де саме гальмує на конкретному Маку.
void perfLog(int w, int h, double ms, const svitfilm::Params& p, bool metal = false, double gpuMs = -1) {
    static std::mutex m; static int n = 0; static double sum = 0, mx = 0; static int maxConc = 0;
    std::lock_guard<std::mutex> lk(m);
    ++n; sum += ms; mx = std::max(mx, ms);
    if (metal ? gpuMs < 0 : n < 24) return;   // Metal: пишемо на кадрах, де виміряно час відеокарти
    maxConc = std::max(maxConc, svitfilm::activeRenders().load() + 1);
#if defined(_WIN32)
    std::string ld = winDir(L"LOCALAPPDATA");             // %LOCALAPPDATA%\Svit Film\Svit Film.log
    const char* home = ld.empty() ? nullptr : ld.c_str();
#else
    const char* home = std::getenv("HOME");
#endif
    if (home) {
#if defined(_WIN32)
        if (FILE* f = wopen(std::string(home) + "\\Svit Film.log", L"a")) {
#else
        std::string path = std::string(home) + "/Library/Logs/Svit Film.log";
        if (FILE* f = std::fopen(path.c_str(), "a")) {
#endif
            std::time_t tt = std::time(nullptr); char ts[32];
            std::strftime(ts, sizeof ts, "%Y-%m-%d %H:%M:%S", std::localtime(&tt));
            if (metal)
                std::fprintf(f, "%s v%s %dx%d GPU (Metal) frame %.1f ms, CPU prep avg %.1f ms | grain %d hal %d bloom %.2f\n",
                             ts, SVIT_VERSION, w, h, gpuMs, sum / n, (int)p.grainOn, (int)p.halOn, p.bloom);
            else
                std::fprintf(f, "%s v%s %dx%d CPU avg %.0f ms max %.0f ms | cores %u, frames at once %d | grain %d hal %d bloom %.2f fast %d\n",
                             ts, SVIT_VERSION, w, h, sum / n, mx, std::thread::hardware_concurrency(), maxConc,
                             (int)p.grainOn, (int)p.halOn, p.bloom, (int)p.fastPreview);
            std::fclose(f);
        }
    }
    n = 0; sum = 0; mx = 0; maxConc = 0;
}

svitfilm::Params readParams(OfxImageEffectHandle inst, OfxTime t) {
    svitfilm::Params p;
    p.input = getI(inst, "input", t); p.output = getI(inst, "output", t);
    p.exposure = getD(inst, "exposure", t); p.blacks = getD(inst, "blacks", t); p.whites = getD(inst, "whites", t);
    p.temp = getD(inst, "temp", t); p.tint = getD(inst, "tint", t);
    p.stock = getI(inst, "stock", t); p.pushPull = getD(inst, "pushPull", t); p.filmOn = getI(inst, "filmOn", t) != 0;
    p.contrastBoost = getD(inst, "contrastBoost", t); p.gammaCorr = getD(inst, "gammaCorr", t);
    p.colorSep = getD(inst, "colorSep", t); p.colorBoost = getD(inst, "colorBoost", t); p.devOn = getI(inst, "devOn", t) != 0;
    p.impact = getD(inst, "impact", t); p.compWhite = getD(inst, "compWhite", t); p.tonalRange = getD(inst, "tonalRange", t);
    p.colorDensity = getD(inst, "colorDensity", t); p.compOn = getI(inst, "compOn", t) != 0;
    p.print = getI(inst, "print", t); p.printExposure = getD(inst, "printExposure", t);
    p.lightR = getD(inst, "lightR", t); p.lightG = getD(inst, "lightG", t); p.lightB = getD(inst, "lightB", t);
    p.printOn = getI(inst, "printOn", t) != 0;
    p.halProfile = getI(inst, "halProfile", t); p.srcLimiter = getD(inst, "srcLimiter", t); p.bgGain = getD(inst, "bgGain", t);
    p.smoothness = getD(inst, "smoothness", t); p.localDiff = getD(inst, "localDiff", t); p.globalDiff = getD(inst, "globalDiff", t);
    p.amplify = getD(inst, "amplify", t); p.hue = getD(inst, "hue", t); p.blueComp = getD(inst, "blueComp", t);
    p.halImpact = getD(inst, "halImpact", t); p.maskMode = getI(inst, "maskMode", t) != 0; p.halOn = getI(inst, "halOn", t) != 0;
    p.bloom = getD(inst, "bloom", t);
    p.grainProfile = getI(inst, "grainProfile", t); p.grainSize = getD(inst, "grainSize", t);
    p.grainAmount = getD(inst, "grainAmount", t); p.filmRes = getD(inst, "filmRes", t);
    p.gShadows = getD(inst, "gShadows", t); p.gMid = getD(inst, "gMid", t); p.gHigh = getD(inst, "gHigh", t);
    p.chroma = getD(inst, "chroma", t); p.filmType = getI(inst, "filmType", t); p.grainMode = getI(inst, "grainMode", t);
    p.freezeGrain = getI(inst, "freezeGrain", t) != 0; p.grainOn = getI(inst, "grainOn", t) != 0;
    p.vignette = getD(inst, "vignette", t); p.weave = getD(inst, "weave", t);
    p.blackPoint = getD(inst, "blackPoint", t); p.whitePoint = getD(inst, "whitePoint", t);
    p.colorMode = getI(inst, "colorMode", t); p.expandOn = getI(inst, "expandOn", t) != 0;
    p.age = getD(inst, "age", t); p.storage = getI(inst, "storage", t);
    p.leak = getD(inst, "leak", t); p.leakHue = getD(inst, "leakHue", t); p.leakSpeed = getD(inst, "leakSpeed", t);
    p.leakPos = getI(inst, "leakPos", t); p.cross = getD(inst, "cross", t); p.flicker = getD(inst, "flicker", t);
    p.mix = getD(inst, "mix", t);
    p.lensOn = getI(inst, "lensOn", t) != 0; p.distortion = getD(inst, "distortion", t); p.lensZoom = getD(inst, "lensZoom", t);
    p.chromAb = getD(inst, "chromAb", t); p.edgeBlur = getD(inst, "edgeBlur", t); p.swirl = getD(inst, "swirl", t);
    p.tiltShift = getD(inst, "tiltShift", t); p.lensVig = getD(inst, "lensVig", t); p.frameMode = getI(inst, "frameMode", t);
    p.frameSize = getD(inst, "frameSize", t); p.frameSoft = getD(inst, "frameSoft", t);
    p.lensGlow = getD(inst, "lensGlow", t);
    p.fastPreview = getI(inst, "fastPreview", t) != 0;
    int look = getI(inst, "look", t);
    if (look > 0 && !getI(inst, "lookApplyAll", t)) p = svitfilm::lookPlusOffsets(p, look, getD(inst, "lookAmount", t) / 100.0);
    if (p.lensOn && p.lensGlow > 0) p.bloom = std::min(2.0, p.bloom + p.lensGlow / 100.0 * 0.6);   // сяйво старого скла = розсіювання
    return p;
}

// Нічого не змінюється → кажемо DaVinci взяти кадр як є (жодної блідості, нуль навантаження)
OfxStatus isIdentity(OfxImageEffectHandle inst, OfxPropertySetHandle inArgs, OfxPropertySetHandle outArgs) {
    OfxTime t = 0;
    gProp->propGetDouble(inArgs, kOfxPropTime, 0, &t);
    if (!svitfilm::isIdentity(readParams(inst, t))) return kOfxStatReplyDefault;
    gProp->propSetString(outArgs, kOfxPropName, 0, kOfxImageEffectSimpleSourceClipName);
    gProp->propSetDouble(outArgs, kOfxPropTime, 0, t);
    return kOfxStatOK;
}

OfxStatus render(OfxImageEffectHandle inst, OfxPropertySetHandle inArgs) {
    OfxTime t = 0;
    gProp->propGetDouble(inArgs, kOfxPropTime, 0, &t);
    OfxImageClipHandle srcClip, dstClip;
    gEffect->clipGetHandle(inst, kOfxImageEffectSimpleSourceClipName, &srcClip, nullptr);
    gEffect->clipGetHandle(inst, kOfxImageEffectOutputClipName, &dstClip, nullptr);
    Img dst, src;
    if (!dst.fetch(dstClip, t)) return kOfxStatFailed;
    if (!src.fetch(srcClip, t)) return kOfxStatFailed;
    if (dst.depth != kOfxBitDepthFloat || src.depth != kOfxBitDepthFloat ||
        dst.comps != kOfxImageComponentRGBA || src.comps != kOfxImageComponentRGBA)
        return kOfxStatErrImageFormat;

    svitfilm::Params p = readParams(inst, t);
    {   // хост може сам попросити чорнову якість (OFX 1.4 renderQualityDraft)
        int draft = 0;
        if (gProp->propGetInt(inArgs, "OfxImageEffectPropRenderQualityDraft", 0, &draft) == kOfxStatOK && draft) p.fastPreview = true;
    }
    p.frame = t; p.originX = dst.b.x1; p.originY = dst.b.y1;

    const int w = dst.b.x2 - dst.b.x1, h = dst.b.y2 - dst.b.y1;
    if (w <= 0 || h <= 0) return kOfxStatOK;

#if defined(__APPLE__) || defined(SVIT_METAL_CHECK)
    int metalOn = 0;
    gProp->propGetInt(inArgs, kOfxImageEffectPropMetalEnabled, 0, &metalOn);
    if (metalOn) {
        // DaVinci передав кадри як id<MTLBuffer>: усе рахується на відеокарті
        void* queue = nullptr;
        gProp->propGetPointer(inArgs, kOfxImageEffectPropMetalCommandQueue, 0, &queue);
        static std::atomic<int> frameNo{0};
        bool measure = (++frameNo % 24) == 0;
        auto t0 = std::chrono::steady_clock::now();
        svitfilm::FramePlan fp = svitfilm::buildPlan(p, w, h);
        double gpuMs = -1;
        bool ok = svitmetal::render(queue, src.data, dst.data, std::move(fp), src.rowBytes / 4, dst.rowBytes / 4,
                                    dst.b.x1 - src.b.x1, dst.b.y1 - src.b.y1, src.b.x2 - src.b.x1, src.b.y2 - src.b.y1,
                                    measure, &gpuMs);
        double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
        if (!ok) { svitmetal::log("render failed (see errors above)"); return kOfxStatFailed; }
        perfLog(w, h, measure ? ms - gpuMs : ms, p, true, measure ? gpuMs : -1);
        return kOfxStatOK;
    }
#endif

#if defined(_WIN32) || defined(SVIT_CUDA_CHECK)
    int cudaOn = 0;
    gProp->propGetInt(inArgs, kOfxImageEffectPropCudaEnabled, 0, &cudaOn);
    if (cudaOn) {
        // DaVinci передав кадри в пам'яті відеокарти NVIDIA: усе рахується там (CUDA)
        void* stream = nullptr;
        gProp->propGetPointer(inArgs, kOfxImageEffectPropCudaStream, 0, &stream);
        static std::atomic<int> cudaFrameNo{0};
        bool measure = (++cudaFrameNo % 24) == 0;
        auto t0 = std::chrono::steady_clock::now();
        svitfilm::FramePlan fp = svitfilm::buildPlan(p, w, h);
        std::string mods = std::string(fp.lens.on ? " lens" : "") + (fp.filmResPx >= 0.3f ? " filmres" : "") +
                           (fp.halOn ? " hal" : "") + (fp.bloomOn ? " bloom" : "") + (p.grainOn ? " grain" : "");
        double gpuMs = -1;
        bool ok = svitcuda::render(stream, src.data, dst.data, std::move(fp), src.rowBytes / 4, dst.rowBytes / 4,
                                   dst.b.x1 - src.b.x1, dst.b.y1 - src.b.y1, src.b.x2 - src.b.x1, src.b.y2 - src.b.y1,
                                   measure, &gpuMs);
        double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
        if (!ok) return kOfxStatFailed;
        if (measure) svitcuda::log("frame " + std::to_string(w) + "x" + std::to_string(h) + " " +
                                   std::to_string((int)(gpuMs + 0.5)) + " ms (GPU), total " +
                                   std::to_string((int)(ms + 0.5)) + " ms |" + (mods.empty() ? " base" : mods));
        return kOfxStatOK;
    }
#endif

    // джерело в розмір кадру результату (якщо межі однакові — без копії)
    std::vector<float> tmp;
    const float* sp; std::ptrdiff_t sstride;
    bool same = src.b.x1 == dst.b.x1 && src.b.y1 == dst.b.y1 && src.b.x2 == dst.b.x2 && src.b.y2 == dst.b.y2 &&
                src.rowBytes % 4 == 0;
    if (same) {
        sp = (const float*)src.data; sstride = src.rowBytes / 4;
    } else {
        tmp.assign((size_t)w * h * 4, 0.0f);
        for (int y = 0; y < h; ++y)
            for (int x = 0; x < w; ++x) {
                int sx = std::clamp(dst.b.x1 + x, src.b.x1, src.b.x2 - 1), sy = std::clamp(dst.b.y1 + y, src.b.y1, src.b.y2 - 1);
                std::memcpy(&tmp[((size_t)y * w + x) * 4], src.px(sx, sy), 4 * sizeof(float));
            }
        sp = tmp.data(); sstride = (std::ptrdiff_t)w * 4;
    }
    if (dst.rowBytes % 4 != 0) return kOfxStatErrImageFormat;
    auto t0 = std::chrono::steady_clock::now();
    svitfilm::render(sp, sstride, (float*)dst.data, dst.rowBytes / 4, w, h, p);
    double ms = std::chrono::duration<double, std::milli>(std::chrono::steady_clock::now() - t0).count();
    perfLog(w, h, ms, p);
    return kOfxStatOK;
}

OfxStatus mainEntry(const char* action, const void* handle, OfxPropertySetHandle inArgs, OfxPropertySetHandle outArgs) {
    auto eff = (OfxImageEffectHandle)handle;
    try {
        if (!std::strcmp(action, kOfxActionLoad)) return onLoad();
        if (!std::strcmp(action, kOfxActionDescribe)) return describe(eff);
        if (!std::strcmp(action, kOfxImageEffectActionDescribeInContext)) return describeInContext(eff, inArgs);
        if (!std::strcmp(action, kOfxImageEffectActionRender)) return render(eff, inArgs);
        if (!std::strcmp(action, kOfxImageEffectActionIsIdentity)) return isIdentity(eff, inArgs, outArgs);
        if (!std::strcmp(action, kOfxActionInstanceChanged)) return instanceChanged(eff, inArgs);
        if (!std::strcmp(action, kOfxActionCreateInstance)) { updateStatus(eff); return kOfxStatOK; }
        if (!std::strcmp(action, kOfxActionUnload) || !std::strcmp(action, kOfxActionDestroyInstance))
            return kOfxStatOK;
    } catch (...) {
        return kOfxStatFailed;
    }
    return kOfxStatReplyDefault;
}

OfxPlugin gPlugin = {kOfxImageEffectPluginApi, 1, "com.sadsvit.SvitFilm", 2, 0, setHost, mainEntry};

}  // namespace

SVIT_EXPORT int OfxGetNumberOfPlugins(void) { return 1; }
SVIT_EXPORT OfxPlugin* OfxGetPlugin(int nth) { return nth == 0 ? &gPlugin : nullptr; }
