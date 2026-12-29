/* What only Windows can do: its clock, the sound of one program, and the memory that the plugin shares. No other file of dqm includes windows.h.

   While it hears, three threads are at it. One takes the program's sound from Windows, or all that the usual output plays. The second one
   looks at what Windows' volume mixer has about the program, so that somebody can say why it's silent: on which output it plays, how loud,
   and whether it's turned down. The third one reads the plugin, and decides whose sound counts. Only that is pushed; the other one runs on
   beside it.

   Windows' sound service can hang, and with it every call that goes there. So nobody waits for these threads for longer than a second,
   and what they share is let go by whoever needs it last. When the service starts again, a capture that's running isn't told and hears
   nothing from then on. So the second thread looks at the service, too, and the first one starts over. */
#define COBJMACROS
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <initguid.h>
#include <audioclient.h>
#include <audiopolicy.h>
#include <functiondiscoverykeys_devpkey.h>
#include <mmdeviceapi.h>
#include <tlhelp32.h>

#include "inside.h"
#include "shared.h"

enum { NAME = 800, SESSIONS = 32, FAMILY = 64, LOOK = 1500, EACH = 20, READ = 8 };      /* the last three: ms between two looks, two at the meters, and two at the plugin */
#define SOUND 0.0001            /* -80 dBFS */
#define ALIVE 300000000.0       /* ns of sound from Windows, until it's certain that the plugin is the one that misses it */
#define LATER 200000000         /* the plugin has sound this much before Windows gets the last of it */

int64_t dqm_now(void) {
    LARGE_INTEGER ticks, each;
    QueryPerformanceCounter(&ticks);
    QueryPerformanceFrequency(&each);
    int64_t whole = ticks.QuadPart / each.QuadPart, rest = ticks.QuadPart % each.QuadPart;     /* apart, or it would overflow after weeks */
    return whole * 1000000000 + rest * 1000000000 / each.QuadPart;
}

double clock_when(uint64_t ticks, int64_t now) {
    LARGE_INTEGER each;
    QueryPerformanceFrequency(&each);
    double later = (double)ticks * 1e9 / (double)each.QuadPart - (double)now;   /* a little is fine: `now` was a moment before somebody looked */
    return (double)now + (later > -60e9 && later < 20e6 ? later : -60e9);
}

enum { WINDOWS, PLUGIN };       /* whose sound counts */

typedef struct { char name[NAME]; WCHAR id[128]; int rate; } Output;

typedef struct {                /* what Windows is asked for. When any of it changes, that starts over */
    int rate;                   /* of the output that the program plays on, or most likely will. The plugin's, from the first one on */
    DWORD service;              /* the process of Windows' sound service. 0: there's none */
    bool everything;            /* all that the usual output plays, instead of only the program */
    WCHAR output[128];          /* that output, when it's everything */
} Wanted;

struct Ears {
    atomic_int needed;          /* by the dqm, and by each of the threads */
    HANDLE threads[3], over, looked, told;      /* over: nobody listens any more. looked: the first look is done. told: another copy of the plugin is to be followed */
    DWORD pid;
    float room[SHARED_RING][2]; /* the plugin's sound on its way. Only its reader is in here */
    SRWLOCK lock;               /* for all that follows */
    dqm *to;                    /* NULL when it's over, for then the dqm may be gone */
    Hearing now;
    char device[NAME];
    int own;                    /* the rate of the program's output, or of the one it had before. 0: it had none yet */
    Output usual;               /* the one that a program gets when it doesn't choose */
    Wanted wanted;
    Plugin plugin;              /* the one to follow */
    bool plugged;               /* there was one */
    int counts;                 /* WINDOWS or PLUGIN */
    int kind;                   /* what comes from Windows: 0 nothing yet, 1 the program, 3 everything */
    bool fresh;                 /* the next sound doesn't go on from the last */
    int risen;                  /* so it rises, and that's how many frames of it have */
    int64_t ends, until;        /* when the last sound that counted ends, and the plugin's last one */
    double heard;               /* what Windows has heard since then, in ns, while the plugin counted */
};

static void let_go(struct Ears *e) {
    if (atomic_fetch_sub(&e->needed, 1) != 1) return;
    CloseHandle(e->over);
    CloseHandle(e->looked);
    CloseHandle(e->told);
    free(e);
}

static bool over(struct Ears *e, DWORD ms) { return WaitForSingleObject(e->over, ms) == WAIT_OBJECT_0; }

/* ---- a program that's made up, with its own sound service, for the tests. Only the checked library has it ---- */

static struct { atomic_int on, service, rate, hangs; } pretended;       /* a rate below 0: it has no output right now, and that's what the usual one has. hangs below 0: nothing comes, not even silence */
static int pretended_rate(void) { return abs(atomic_load(&pretended.rate)); }
#define PRETENDED_ID ((WCHAR)(pretended_rate() / 10))           /* the usual output's. Another rate is another output */
#ifdef DQM_CHECKED
#define PRETENDS atomic_load(&pretended.on)
DQM_SHOWN void dqm_pretend(int service, int rate, int hangs) {
    pretended.service = service, pretended.rate = rate, pretended.hangs = hangs, pretended.on = 1;
}

/* With DQM_PRETEND around it, it does so from the start: when a whole loader is tried out, nobody can call it */
__attribute__((constructor)) static void pretend_at_once(void) {
    if (GetEnvironmentVariableW(L"DQM_PRETEND", NULL, 0)) dqm_pretend(5, 48000, 0);
}

/* Memory for the tests. A step too far, a second free, or a look at what's gone ends the program right there, and what's fresh is full
   of NaN. Its pages: the size, a wall, the memory itself, right up to its last byte, and another wall. A size of 4 bytes times something
   odd begins at a multiple of 4 then, not of 16, which is enough for what has such a size */
#define PAGE 4096
#define PAGES(size) (((size) + PAGE - 1) / PAGE)

void *walled(size_t size, bool clear) {
    if (!size) size = 1;
    char *all = VirtualAlloc(NULL, (PAGES(size) + 3) * PAGE, MEM_RESERVE, PAGE_NOACCESS), *room = all + 2 * PAGE;
    if (!all || !VirtualAlloc(all, PAGE, MEM_COMMIT, PAGE_READWRITE) || !VirtualAlloc(room, PAGES(size) * PAGE, MEM_COMMIT, PAGE_READWRITE)) __builtin_trap();
    *(size_t *)all = size;
    memset(room, 0xff, PAGES(size) * PAGE);
    char *at = room + PAGES(size) * PAGE - size;
    return clear ? memset(at, 0, size) : at;
}

void walled_free(void *memory) {
    if (!memory) return;
    char *at = memory, *room = at - (uintptr_t)at % PAGE, *all = room - 2 * PAGE;
    for (char *c = room; c < at; c++) if (*c != (char)0xff) __builtin_trap();
    VirtualFree(all, 0, MEM_RELEASE);
}

void *walled_again(void *memory, size_t size) {
    char *at = walled(size, false);
    if (!memory) return at;
    size_t before = *(size_t *)((char *)memory - (uintptr_t)memory % PAGE - 2 * PAGE);
    memcpy(at, memory, before < size ? before : size);
    walled_free(memory);
    return at;
}
#else
#define PRETENDS 0
#endif

/* ---- the program's sound ---- */

typedef struct { UINT32 type, pid, mode; } Program;     /* AUDIOCLIENT_ACTIVATION_PARAMS, which zig's headers leave out */
typedef HRESULT (WINAPI *Activate)(LPCWSTR, REFIID, PROPVARIANT *, IActivateAudioInterfaceCompletionHandler *, IActivateAudioInterfaceAsyncOperation **);
DEFINE_GUID(IID_Agile, 0x94EA2B94, 0xE9CC, 0x49E0, 0xC0, 0xFF, 0xEE, 0x64, 0xCA, 0x8F, 0x5B, 0x90);     /* any thread may call it */
DEFINE_GUID(CLSID_Devices, 0xBCDE0395, 0xE52F, 0x467C, 0x8E, 0x3D, 0xC4, 0x57, 0x92, 0x91, 0x69, 0x2E);

typedef struct {                /* what Windows calls when it's ready, on a thread of its own. Maybe nobody waits for it any more by then */
    IActivateAudioInterfaceCompletionHandler it;
    atomic_int needed;
    HANDLE came;
    Program program;
    PROPVARIANT asked;
} Answer;

static ULONG STDMETHODCALLTYPE answer_keep(IActivateAudioInterfaceCompletionHandler *me) {
    return (ULONG)atomic_fetch_add(&((Answer *)me)->needed, 1) + 1;
}
static ULONG STDMETHODCALLTYPE answer_drop(IActivateAudioInterfaceCompletionHandler *me) {
    Answer *a = (Answer *)me;
    int left = atomic_fetch_sub(&a->needed, 1) - 1;
    if (!left) CloseHandle(a->came), free(a);
    return (ULONG)left;
}
static HRESULT STDMETHODCALLTYPE answer_is(IActivateAudioInterfaceCompletionHandler *me, REFIID id, void **out) {
    bool known = IsEqualGUID(id, &IID_IUnknown) || IsEqualGUID(id, &IID_IActivateAudioInterfaceCompletionHandler) || IsEqualGUID(id, &IID_Agile);
    if ((*out = known ? me : NULL)) answer_keep(me);
    return known ? S_OK : E_NOINTERFACE;
}
static HRESULT STDMETHODCALLTYPE answer_came(IActivateAudioInterfaceCompletionHandler *me, IActivateAudioInterfaceAsyncOperation *op) {
    (void)op;
    SetEvent(((Answer *)me)->came);
    return S_OK;
}
static IActivateAudioInterfaceCompletionHandlerVtbl answer_calls = {answer_is, answer_keep, answer_drop, answer_came};

static HRESULT ask(struct Ears *e, IAudioClient **client) {     /* for the sound of the program and its children */
    Activate activate = NULL;
    HMODULE there = GetModuleHandleW(L"Mmdevapi.dll");
    if (!there) there = LoadLibraryExW(L"Mmdevapi.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    FARPROC found = there ? GetProcAddress(there, "ActivateAudioInterfaceAsync") : NULL;
    memcpy(&activate, &found, sizeof activate);
    Answer *a = activate ? calloc(1, sizeof *a) : NULL;
    if (!a) return E_NOTIMPL;
    a->it.lpVtbl = &answer_calls;
    a->needed = 1;
    a->came = CreateEventW(NULL, TRUE, FALSE, NULL);
    a->program = (Program){1, e->pid, 0};
    a->asked.vt = VT_BLOB;
    a->asked.blob.cbSize = sizeof a->program;
    a->asked.blob.pBlobData = (BYTE *)&a->program;
    IActivateAudioInterfaceAsyncOperation *op = NULL;
    IUnknown *got = NULL;
    HRESULT hr = activate(L"VAD\\Process_Loopback", &IID_IAudioClient, &a->asked, &a->it, &op), result = E_FAIL;
    if (SUCCEEDED(hr)) {
        HANDLE either[2] = {e->over, a->came};
        DWORD what = WaitForMultipleObjects(2, either, FALSE, 5000);
        hr = what == WAIT_OBJECT_0 ? E_ABORT : what == WAIT_TIMEOUT ? HRESULT_FROM_WIN32(ERROR_TIMEOUT)
           : IActivateAudioInterfaceAsyncOperation_GetActivateResult(op, &result, &got);
        if (SUCCEEDED(hr)) hr = result;
        if (SUCCEEDED(hr)) hr = IUnknown_QueryInterface(got, &IID_IAudioClient, (void **)client);
    }
    if (got) IUnknown_Release(got);
    if (op) IActivateAudioInterfaceAsyncOperation_Release(op);
    answer_drop(&a->it);
    return hr;
}

static HRESULT all_of(const WCHAR *id, IAudioClient **client) {         /* all that this output plays */
    IMMDeviceEnumerator *devices = NULL;
    IMMDevice *device = NULL;
    HRESULT hr = CoCreateInstance(&CLSID_Devices, NULL, CLSCTX_ALL, &IID_IMMDeviceEnumerator, (void **)&devices);
    if (SUCCEEDED(hr)) hr = IMMDeviceEnumerator_GetDevice(devices, id, &device);
    if (SUCCEEDED(hr)) hr = IMMDevice_Activate(device, &IID_IAudioClient, CLSCTX_ALL, NULL, (void **)client);
    if (device) IMMDevice_Release(device);
    if (devices) IMMDeviceEnumerator_Release(devices);
    return hr;
}

typedef struct {
    IAudioClient *client;
    IAudioCaptureClient *capture;
    HANDLE came;                /* Windows sets it when there's sound */
    int rate;
    bool whole;                 /* whole numbers of 16 bits, because Windows didn't want to give floats */
    int64_t played;             /* the made-up program: up to when, how many frames, with which service, and which output's sound that is. 0: its own */
    unsigned frames;
    int service, output;
} Tap;

static void tap_close(Tap *t) {
    if (t->client) IAudioClient_Stop(t->client);
    if (t->capture) IAudioCaptureClient_Release(t->capture);
    if (t->client) IAudioClient_Release(t->client);
    t->client = NULL, t->capture = NULL;
}

static HRESULT tap_open(struct Ears *e, Tap *t, const Wanted *w) {
    if (w->everything && !w->output[0]) return HRESULT_FROM_WIN32(ERROR_NOT_FOUND);     /* there's no output at all */
    if (PRETENDS) {
        if (pretended.hangs > 0) Sleep((DWORD)pretended.hangs);
        t->rate = w->rate, t->played = dqm_now(), t->frames = 0, t->service = pretended.service, t->output = w->output[0];
        return t->service ? S_OK : AUDCLNT_E_SERVICE_NOT_RUNNING;
    }
    if (!e->pid && !w->everything) return E_INVALIDARG;         /* that's no program */
    HRESULT hr = E_FAIL;
    for (int whole = 0; whole < 2; whole++) {
        tap_close(t);
        t->whole = whole, t->rate = whole ? 44100 : w->rate;
        if (FAILED(hr = w->everything ? all_of(w->output, &t->client) : ask(e, &t->client))) return hr;
        AcquireSRWLockExclusive(&e->lock);
        if (e->now.step == 1) e->now.step = 2;
        ReleaseSRWLockExclusive(&e->lock);
        WORD each = whole ? 4 : 8;
        WAVEFORMATEX format = {whole ? WAVE_FORMAT_PCM : WAVE_FORMAT_IEEE_FLOAT, 2, (DWORD)t->rate, (DWORD)t->rate * each, each, (WORD)(4 * each), 0};
        /* 0x00020000 is what the program plays, 0x00040000 tells us when there's some, 0x80000000 lets Windows make our format of it. Half a second has room */
        hr = IAudioClient_Initialize(t->client, AUDCLNT_SHAREMODE_SHARED, 0x80060000u, 5000000, 0, &format, NULL);
        if (hr != AUDCLNT_E_UNSUPPORTED_FORMAT) break;
    }
    if (SUCCEEDED(hr)) hr = IAudioClient_SetEventHandle(t->client, t->came);
    if (SUCCEEDED(hr)) hr = IAudioClient_GetService(t->client, &IID_IAudioCaptureClient, (void **)&t->capture);
    return SUCCEEDED(hr) ? IAudioClient_Start(t->client) : hr;
}

/* The sound of the source that counts, for the meters. When another one had been heard before: what's earlier than the end of that is left
   out, and the rest rises over 5 ms, or it would crack. A real hole in the sound is seen by dqm_push, by the time */
static void hand_over(struct Ears *e, const float *pcm, int frames, int rate, int64_t when, int flags) {
    if (e->fresh) {
        double before = ceil((double)(e->ends - when) * rate / 1e9);
        if (before >= frames) return;
        if (before > 0) {
            if (pcm) pcm += 2 * (int)before;
            frames -= (int)before;
            when += llround(before * 1e9 / rate);
        }
        e->fresh = false, e->risen = 0, flags &= ~1;
    }
    float rise[2 * 4096], peak = 0;
    int whole = rate < 200 * 4096 ? rate / 200 : 4096, rises = e->risen < whole ? whole - e->risen : 0;
    if (rises > frames) rises = frames;
    for (int i = 0; i < 2 * frames && pcm; i++) {
        float x = clean(pcm[i]);
        if (i < 2 * rises) rise[i] = x *= (float)(e->risen + i / 2) / (float)whole;
        peak = fmaxf(peak, fabsf(x));
    }
    if (rises) dqm_push(e->to, pcm ? rise : NULL, rises, 2, rate, when, flags), e->risen += rises;
    if (rises < frames) dqm_push(e->to, pcm ? pcm + 2 * rises : NULL, frames - rises, 2, rate, when + (int64_t)rises * 1000000000 / rate, flags);
    if (peak > e->now.our_peak) e->now.our_peak = peak;
    e->ends = when + (int64_t)frames * 1000000000 / rate;
}

static void pass(struct Ears *e, const float *pcm, int frames, int rate, int64_t when, DWORD flags) {   /* from Windows */
    if (flags & AUDCLNT_BUFFERFLAGS_SILENT) pcm = NULL;
    AcquireSRWLockExclusive(&e->lock);
    if (e->to && e->counts == WINDOWS) hand_over(e, pcm, frames, rate, when, !!(flags & AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY));
    else if (when > e->until + LATER) {
        bool sound = false;
        for (int i = 0; pcm && i < 2 * frames; i++) sound |= fabsf(pcm[i]) > SOUND;
        if (sound) e->heard += frames * 1e9 / rate;
    }
    ReleaseSRWLockExclusive(&e->lock);
}

static void asked(struct Ears *e, int source, int64_t when) {   /* all that it had by then is handed over */
    AcquireSRWLockExclusive(&e->lock);
    if (e->to && e->counts == source) atomic_store_explicit(&e->to->asked, when, memory_order_release);
    ReleaseSRWLockExclusive(&e->lock);
}

static HRESULT tap_take(struct Ears *e, Tap *t) {       /* all the sound there is by now */
    float pcm[2 * 2048];
    if (PRETENDS) {
        if (pretended.hangs > 0) Sleep((DWORD)pretended.hangs);
        if (pretended.hangs < 0) return t->played = dqm_now(), t->frames = 0, S_OK;
        float size = t->output ? t->output == PRETENDED_ID ? .2f : 0 : pretended.rate > 0 ? .1f * (float)(e->pid % 10) : 0;
        if (t->service != pretended.service) size = 0;  /* silence comes, too, after a service has gone, or while there's no output */
        for (; t->played + 10000000 <= dqm_now(); t->played += 10000000) {
            DWORD flags = t->frames ? 0 : AUDCLNT_BUFFERFLAGS_DATA_DISCONTINUITY;
            for (int i = 0; i < t->rate / 100; i++) pcm[2 * i] = pcm[2 * i + 1] = size * sinf((float)(t->frames++ & 63) * (float)PI / 32);
            pass(e, pcm, t->rate / 100, t->rate, t->played, flags);
        }
        return S_OK;
    }
    for (;;) {
        BYTE *data = NULL;
        UINT32 frames = 0;
        DWORD flags = 0;
        UINT64 at = 0, when = 0;                        /* `when` counts 100 ns. `at` is always 0 here */
        HRESULT hr = IAudioCaptureClient_GetNextPacketSize(t->capture, &frames);
        if (SUCCEEDED(hr) && frames) hr = IAudioCaptureClient_GetBuffer(t->capture, &data, &frames, &flags, &at, &when);
        if (FAILED(hr) || !frames) return hr;
        if (!t->whole) pass(e, (const float *)data, (int)frames, t->rate, (int64_t)when * 100, flags);
        for (UINT32 from = 0, some; t->whole && from < frames; from += some) {
            some = frames - from < 2048 ? frames - from : 2048;
            for (UINT32 i = 0; i < 2 * some; i++) pcm[i] = (float)((const int16_t *)data)[2 * from + i] / 32768;
            pass(e, pcm, (int)some, t->rate, (int64_t)when * 100 + (int64_t)from * 1000000000 / t->rate, from ? flags & AUDCLNT_BUFFERFLAGS_SILENT : flags);
        }
        if (FAILED(hr = IAudioCaptureClient_ReleaseBuffer(t->capture, frames))) return hr;
    }
}

static void say(struct Ears *e, int step, HRESULT error) {
    AcquireSRWLockExclusive(&e->lock);
    e->now.step = step;
    e->now.error = (double)(ULONG)error;
    ReleaseSRWLockExclusive(&e->lock);
}

static void runs(struct Ears *e, bool everything) {     /* from now on that's what comes from Windows */
    AcquireSRWLockExclusive(&e->lock);
    e->now.step = 3, e->now.error = 0;
    int kind = everything ? 3 : 1;
    if (e->counts == WINDOWS) e->now.source = kind;
    e->kind = kind;
    ReleaseSRWLockExclusive(&e->lock);
}

static bool still(struct Ears *e, const Wanted *w) {
    AcquireSRWLockExclusive(&e->lock);
    const Wanted *now = &e->wanted;
    bool same = now->rate == w->rate && now->service == w->service && now->everything == w->everything && !wcscmp(now->output, w->output);
    ReleaseSRWLockExclusive(&e->lock);
    return same;
}

static DWORD WINAPI hears(void *arg) {
    struct Ears *e = arg;
    CoInitializeEx(NULL, COINIT_MULTITHREADED);
    SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST);     /* in a process below normal that's an ordinary thread's: it gets its turn on a busy computer, and stays below the DAW's sound */
    HANDLE first[2] = {e->over, e->looked};
    WaitForMultipleObjects(2, first, FALSE, 1000);      /* then the rate is known, and it needn't start over for it */
    Tap t = {.came = CreateEventW(NULL, FALSE, FALSE, NULL)};
    HANDLE either[2] = {e->over, t.came};
    DWORD failed = 0;                                   /* how often in a row. Meanwhile the last error stays readable */
    while (!over(e, 0)) {
        AcquireSRWLockExclusive(&e->lock);
        Wanted w = e->wanted;
        if (!failed) e->now.step = 1;
        ReleaseSRWLockExclusive(&e->lock);
        HRESULT hr = w.service ? tap_open(e, &t, &w) : AUDCLNT_E_SERVICE_NOT_RUNNING;
        if (SUCCEEDED(hr)) failed = 0, runs(e, w.everything);
        while (SUCCEEDED(hr) && still(e, &w) && WaitForMultipleObjects(2, either, FALSE, PRETENDS && pretended.hangs >= 0 ? 10 : 100) != WAIT_OBJECT_0) {
            int64_t now = dqm_now();
            hr = tap_take(e, &t);
            asked(e, WINDOWS, now);
        }
        tap_close(&t);
        if (SUCCEEDED(hr)) continue;
        say(e, hr == E_ACCESSDENIED ? -1 : 4, hr);
        if (failed < 3) failed++;
        for (DWORD ms = 0; ms < 1000 * failed && still(e, &w) && !over(e, 100); ms += 100) ;        /* sooner, when something is different */
    }
    CloseHandle(t.came);
    CoUninitialize();
    let_go(e);
    return 0;
}

/* ---- what Windows' volume mixer has about it ---- */

typedef struct Meter Meter;     /* IAudioMeterInformation, which zig's headers only name */
struct Meter {
    const struct {
        HRESULT (STDMETHODCALLTYPE *QueryInterface)(Meter *, REFIID, void **);
        ULONG (STDMETHODCALLTYPE *AddRef)(Meter *);
        ULONG (STDMETHODCALLTYPE *Release)(Meter *);
        HRESULT (STDMETHODCALLTYPE *GetPeakValue)(Meter *, float *);
    } *lpVtbl;
};
DEFINE_GUID(IID_Meter, 0xC02216F6, 0x8C67, 0x4B5B, 0x9D, 0x00, 0xD0, 0x08, 0xE7, 0x3E, 0x00, 0x64);

typedef struct {                /* one program on one output */
    Meter *meter;
    DWORD pid;
    Output on;
    bool runs, muted;
    float volume, peak;         /* the peak is the highest since the look */
} Session;

static void output(IMMDevice *device, Output *o) {      /* all of it lies in the registry, so nobody opens the device for that */
    IPropertyStore *store = NULL;
    PROPVARIANT name, format;
    LPWSTR id = NULL;
    memset(o, 0, sizeof *o);
    if (SUCCEEDED(IMMDevice_GetId(device, &id)) && wcslen(id) < sizeof o->id / sizeof *o->id) wcscpy(o->id, id);
    CoTaskMemFree(id);
    if (FAILED(IMMDevice_OpenPropertyStore(device, STGM_READ, &store))) return;
    PropVariantInit(&name);
    PropVariantInit(&format);
    if (SUCCEEDED(IPropertyStore_GetValue(store, &PKEY_Device_FriendlyName, &name)) && name.vt == VT_LPWSTR
        && !WideCharToMultiByte(CP_UTF8, 0, name.pwszVal, -1, o->name, NAME, NULL, NULL)) o->name[0] = 0;
    if (SUCCEEDED(IPropertyStore_GetValue(store, &PKEY_AudioEngine_DeviceFormat, &format)) && format.vt == VT_BLOB && format.blob.cbSize >= sizeof(WAVEFORMATEX))
        o->rate = (int)((const WAVEFORMATEX *)format.blob.pBlobData)->nSamplesPerSec;
    PropVariantClear(&name);
    PropVariantClear(&format);
    IPropertyStore_Release(store);
}

static int family(DWORD pid, DWORD *pids) {             /* the program, its children, and theirs */
    int n = 1;
    pids[0] = pid;
    HANDLE all = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0);
    if (all == INVALID_HANDLE_VALUE) return n;
    PROCESSENTRY32W one = {.dwSize = sizeof one};
    for (int before = 0; before != n;) {                /* until a round adds nobody */
        before = n;
        for (BOOL more = Process32FirstW(all, &one); more; more = Process32NextW(all, &one)) {
            bool child = false, known = false;
            for (int i = 0; i < n; i++) child |= pids[i] == one.th32ParentProcessID, known |= pids[i] == one.th32ProcessID;
            if (child && !known && n < FAMILY) pids[n++] = one.th32ProcessID;
        }
    }
    CloseHandle(all);
    return n;
}

static bool session(IAudioSessionControl *control, const DWORD *pids, int most, Session *s) {   /* false: it's another program's, or it's over */
    IAudioSessionControl2 *who = NULL;
    ISimpleAudioVolume *volume = NULL;
    AudioSessionState state = AudioSessionStateExpired;
    bool ours = false;
    memset(s, 0, sizeof *s);
    if (SUCCEEDED(IAudioSessionControl_QueryInterface(control, &IID_IAudioSessionControl2, (void **)&who))) {
        IAudioSessionControl2_GetProcessId(who, &s->pid);
        for (int i = 0; i < most; i++) ours |= pids[i] == s->pid;
        IAudioSessionControl2_Release(who);
    }
    if (!ours || FAILED(IAudioSessionControl_GetState(control, &state)) || state == AudioSessionStateExpired) return false;
    if (FAILED(IAudioSessionControl_QueryInterface(control, &IID_Meter, (void **)&s->meter))) return false;
    s->runs = state == AudioSessionStateActive;
    s->volume = 1;
    if (SUCCEEDED(IAudioSessionControl_QueryInterface(control, &IID_ISimpleAudioVolume, (void **)&volume))) {
        BOOL muted = FALSE;
        ISimpleAudioVolume_GetMasterVolume(volume, &s->volume);
        ISimpleAudioVolume_GetMute(volume, &muted);
        s->muted = muted;
        ISimpleAudioVolume_Release(volume);
    }
    return true;
}

static int look(DWORD pid, Session *found, Output *usual) {     /* pid 0: only the usual output is looked for */
    DWORD pids[FAMILY];
    int many = pid ? family(pid, pids) : 0, n = 0;
    UINT outputs = 0;
    IMMDeviceEnumerator *devices = NULL;
    IMMDeviceCollection *all = NULL;
    IMMDevice *device = NULL;
    if (FAILED(CoCreateInstance(&CLSID_Devices, NULL, CLSCTX_ALL, &IID_IMMDeviceEnumerator, (void **)&devices))) return 0;
    if (SUCCEEDED(IMMDeviceEnumerator_GetDefaultAudioEndpoint(devices, eRender, eConsole, &device))) {
        output(device, usual);
        IMMDevice_Release(device);
    }
    if (many && SUCCEEDED(IMMDeviceEnumerator_EnumAudioEndpoints(devices, eRender, DEVICE_STATE_ACTIVE, &all))) IMMDeviceCollection_GetCount(all, &outputs);
    for (UINT i = 0; i < outputs; i++) {
        IAudioSessionManager2 *manager = NULL;
        IAudioSessionEnumerator *list = NULL;
        int count = 0, before = n;
        if (FAILED(IMMDeviceCollection_Item(all, i, &device))) continue;
        if (SUCCEEDED(IMMDevice_Activate(device, &IID_IAudioSessionManager2, CLSCTX_ALL, NULL, (void **)&manager))
            && SUCCEEDED(IAudioSessionManager2_GetSessionEnumerator(manager, &list))) IAudioSessionEnumerator_GetCount(list, &count);
        for (int s = 0; s < count && n < SESSIONS; s++) {
            IAudioSessionControl *control = NULL;
            if (FAILED(IAudioSessionEnumerator_GetSession(list, s, &control))) continue;
            if (session(control, pids, many, &found[n])) n++;
            IAudioSessionControl_Release(control);
        }
        for (Output o; before < n; before++) output(device, &o), found[before].on = o;
        if (list) IAudioSessionEnumerator_Release(list);
        if (manager) IAudioSessionManager2_Release(manager);
        IMMDevice_Release(device);
    }
    if (all) IMMDeviceCollection_Release(all);
    IMMDeviceEnumerator_Release(devices);
    return n;
}

static bool same(const Session *a, const Session *b) { return a->pid == b->pid && !strcmp(a->on.name, b->on.name); }

/* The one that counts. It stays the same as long as it isn't silent while another one plays: each change of the output may be another
   rate, and that starts the meters over. NULL: there's none */
static const Session *choose(const Session *found, int n, const Session *before) {
    const Session *loudest = NULL, *known = NULL;
    for (int i = 0; i < n; i++) {
        if (same(&found[i], before) && (!known || found[i].peak > known->peak)) known = &found[i];
        if (!loudest || found[i].peak > loudest->peak || (found[i].peak == loudest->peak && found[i].runs && !loudest->runs)) loudest = &found[i];
    }
    return known && (known->peak > SOUND || loudest->peak <= SOUND) ? known : loudest;
}

static DWORD service_of(SC_HANDLE sound) {              /* 0: it doesn't run. When Windows doesn't say, it's taken to run */
    if (PRETENDS) return (DWORD)pretended.service;
    SERVICE_STATUS_PROCESS now;
    DWORD size;
    if (!sound || !QueryServiceStatusEx(sound, SC_STATUS_PROCESS_INFO, (BYTE *)&now, sizeof now, &size)) return 1;
    return now.dwCurrentState == SERVICE_RUNNING ? now.dwProcessId : 0;
}

/* What Windows is asked for, by all that's known now. With a plugin the rate stays: a change of the source mustn't be one of the rate */
static void ask_for(struct Ears *e) {
    Wanted *w = &e->wanted;
    int rate = !w->everything && e->own ? e->own : e->usual.rate;
    if (rate && !e->plugged) w->rate = rate;
    wcscpy(w->output, w->everything ? e->usual.id : L"");
}

static DWORD WINAPI looks(void *arg) {
    struct Ears *e = arg;
    CoInitializeEx(NULL, COINIT_MULTITHREADED);
    SC_HANDLE manager = OpenSCManagerW(NULL, NULL, SC_MANAGER_CONNECT), sound = manager ? OpenServiceW(manager, L"Audiosrv", SERVICE_QUERY_STATUS) : NULL;
    Session *found = calloc(SESSIONS, sizeof *found), main = {0};
    int n = 0;
    for (bool ended = !found; !ended;) {
        const Session *best = choose(found, n, &main);  /* by the peaks since the last look */
        if (best) main = *best;
        for (int i = 0; i < n; i++) if (found[i].meter) found[i].meter->lpVtbl->Release(found[i].meter);
        DWORD service = service_of(sound);
        Output usual = {0};
        int running = 0;
        n = 0;
        if (PRETENDS && pretended.rate && service) usual = (Output){"Pretend output", {PRETENDED_ID}, pretended_rate()};
        if (PRETENDS && pretended.rate > 0 && service) found[n++] = (Session){NULL, e->pid, {"G\xc5\x82o\xc5\x9bniki \xe2\x80\x94 \xe6\x9b\xb2", {0}, pretended.rate}, true, false, .75f, 0};
        if (!PRETENDS && service) n = look(e->pid, found, &usual);
        for (int i = 0; i < n; i++) running += found[i].runs;
        best = choose(found, n, &main);                 /* all of them are silent yet, so it's the same one if it's still there */

        AcquireSRWLockExclusive(&e->lock);
        e->wanted.service = service;
        e->now.service = service != 0;
        e->now.sessions = running;
        e->now.muted = best && best->muted;
        e->now.volume = best ? best->volume : 1;
        e->now.rate = best ? best->on.rate : 0;
        strcpy(e->device, best ? best->on.name : "");
        if (best && best->on.rate) e->own = best->on.rate;
        e->usual = usual;
        ask_for(e);
        ReleaseSRWLockExclusive(&e->lock);
        SetEvent(e->looked);

        for (int at = PRETENDS ? LOOK - 300 : 0; at < LOOK && !ended; at += EACH) {     /* a meter only knows the last hundredth of a second */
            float top = 0;
            for (int i = 0; i < n; i++) {
                float now = 0;
                if (PRETENDS) now = .1f * (float)(e->pid % 10);
                else if (FAILED(found[i].meter->lpVtbl->GetPeakValue(found[i].meter, &now))) now = 0;
                if (now > found[i].peak) found[i].peak = now;
                if (now > top) top = now;
            }
            AcquireSRWLockExclusive(&e->lock);
            if (top > e->now.their_peak) e->now.their_peak = top;
            ReleaseSRWLockExclusive(&e->lock);
            ended = over(e, EACH);
        }
    }
    for (int i = 0; i < n; i++) if (found[i].meter) found[i].meter->lpVtbl->Release(found[i].meter);
    free(found);
    if (sound) CloseServiceHandle(sound);
    if (manager) CloseServiceHandle(manager);
    CoUninitialize();
    let_go(e);
    return 0;
}

/* ---- the plugin, and whose sound counts ---- */

static const void *memory_of(const char *name) {        /* only for reading. NULL: it isn't there yet, or it isn't what it should be */
    WCHAR wide[256];
    if (!MultiByteToWideChar(CP_UTF8, 0, name, -1, wide, 256)) return NULL;
    HANDLE there = OpenFileMappingW(FILE_MAP_READ, FALSE, wide);
    const void *all = there ? MapViewOfFile(there, FILE_MAP_READ, 0, 0, sizeof(Shared)) : NULL;
    if (there) CloseHandle(there);
    MEMORY_BASIC_INFORMATION is;
    if (all && (!VirtualQuery(all, &is, sizeof is) || is.State != MEM_COMMIT || is.RegionSize < sizeof(Shared))) UnmapViewOfFile(all), all = NULL;
    return all;
}

/* Whose sound counts from now on. Without a reason it stays the one it was */
static int which(const struct Ears *e, const Taken *t) {
    bool plugin = e->counts == PLUGIN, windows = e->now.step == 3 && (e->kind == 3 || e->now.sessions > 0);     /* the second one: Windows hears something */
    if (t->is == RUNS) return plugin || t->steady ? PLUGIN : WINDOWS;
    if (t->is == EXPORTS) return e->counts;
    if (t->is == UNCALLED) return plugin && e->heard < ALIVE ? PLUGIN : WINDOWS;
    if (t->is == OFF) return windows ? WINDOWS : PLUGIN;
    return WINDOWS;
}

static void decide(struct Ears *e, const Taken *t) {
    AcquireSRWLockExclusive(&e->lock);
    if (t->rate) e->wanted.rate = t->rate, e->plugged = true;
    if (t->is == RUNS || t->is == EXPORTS) e->until = t->until, e->heard = 0;
    int counts = which(e, t);
    if (counts != e->counts) e->fresh = true, e->now.source = counts == PLUGIN ? 2 : e->kind;
    e->counts = counts;
    e->now.plugin = t->is;
    if (e->to && counts == PLUGIN && t->frames) hand_over(e, t->pcm[0], t->frames, t->rate, t->time, (t->plays < 0 ? 0 : t->plays ? 8 | 16 : 8) | (t->held ? 32 : 0) | 64);
    ReleaseSRWLockExclusive(&e->lock);
}

static DWORD WINAPI reads(void *arg) {
    struct Ears *e = arg;
    SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_HIGHEST);     /* like the one that hears */
    Plugin plugin = {0};
    Follow f = {0};
    const void *memory = NULL;
    HANDLE clock = CreateWaitableTimerExW(NULL, NULL, 2, TIMER_ALL_ACCESS);     /* 2: to the ms. Windows can do that since 2018 */
    if (!clock) clock = CreateWaitableTimerW(NULL, FALSE, NULL);
    HANDLE any[3] = {e->over, e->told, clock};
    for (;;) {
        DWORD what = WaitForMultipleObjects(memory ? 3 : 2, any, FALSE, memory ? 100 : plugin.owner ? 1000 : INFINITE);
        if (what == WAIT_OBJECT_0 || what == WAIT_FAILED) break;
        if (what == WAIT_OBJECT_0 + 1) {
            if (memory) UnmapViewOfFile(memory), memory = NULL, CancelWaitableTimer(clock);
            AcquireSRWLockExclusive(&e->lock);
            plugin = e->plugin;
            ReleaseSRWLockExclusive(&e->lock);
            shared_start(&f, plugin.owner, plugin.instance);
        }
        if (!memory && plugin.owner && (memory = memory_of(plugin.memory))) {
            LARGE_INTEGER soon = {.QuadPart = -10000 * READ};
            SetWaitableTimer(clock, &soon, READ, NULL, NULL, FALSE);
        }
        int64_t now = dqm_now();
        Taken t = {.is = GONE};
        if (memory) shared_take(&f, memory, now, e->room, &t);
        decide(e, &t);
        asked(e, PLUGIN, now);
    }
    if (memory) UnmapViewOfFile(memory);
    if (clock) CloseHandle(clock);
    let_go(e);
    return 0;
}

/* ---- what others may call ---- */

int dqm_hear(dqm *d, uint32_t pid) {
    dqm_deaf(d);
    struct Ears *e = calloc(1, sizeof *e);
    if (!e) return -1;
    e->over = CreateEventW(NULL, TRUE, FALSE, NULL);
    e->looked = CreateEventW(NULL, TRUE, FALSE, NULL);
    e->told = CreateEventW(NULL, FALSE, d->plugin.owner != 0, NULL);
    e->plugin = d->plugin;
    e->pid = pid;
    e->to = d;
    e->wanted = (Wanted){.rate = 48000, .everything = d->everything};
    e->now = HEARS_NOTHING;
    InitializeSRWLock(&e->lock);
    d->ears = e;
    atomic_store(&e->needed, 1);
    LPTHREAD_START_ROUTINE all[3] = {hears, looks, reads};
    for (int i = 0; i < 3; i++) {
        atomic_fetch_add(&e->needed, 1);
        if ((e->threads[i] = CreateThread(NULL, 0, all[i], e, 0, NULL))) continue;
        let_go(e);
        dqm_deaf(d);
        return -1;
    }
    return 0;
}

int dqm_deaf(dqm *d) {
    struct Ears *e = d->ears;
    if (!e) return 0;
    d->ears = NULL;
    AcquireSRWLockExclusive(&e->lock);
    e->to = NULL;
    ReleaseSRWLockExclusive(&e->lock);
    SetEvent(e->over);
    ULONGLONG until = GetTickCount64() + 1000;
    for (int i = 0; i < 3; i++) {
        ULONGLONG now = GetTickCount64();
        if (!e->threads[i]) continue;
        WaitForSingleObject(e->threads[i], now < until ? (DWORD)(until - now) : 0);
        CloseHandle(e->threads[i]);
    }
    let_go(e);
    return 0;
}

int dqm_heard(dqm *d, void *hearing, int bytes) {
    if (bytes != (int)sizeof(Hearing)) return -1;
    Hearing now = HEARS_NOTHING;
    if (d->ears) {
        AcquireSRWLockExclusive(&d->ears->lock);
        now = d->ears->now;
        d->ears->now.their_peak = d->ears->now.our_peak = 0;
        ReleaseSRWLockExclusive(&d->ears->lock);
    }
    memcpy(hearing, &now, sizeof now);
    return 0;
}

int dqm_device(dqm *d, int which, char *utf8, int bytes) {
    if (bytes < NAME || which < 0 || which > 1) return -1;
    utf8[0] = 0;
    if (!d->ears) return 0;
    AcquireSRWLockExclusive(&d->ears->lock);
    strcpy(utf8, which ? d->ears->usual.name : d->ears->device);
    ReleaseSRWLockExclusive(&d->ears->lock);
    return 0;
}

int dqm_everything(dqm *d, int on) {
    d->everything = on;
    if (!d->ears) return 0;
    AcquireSRWLockExclusive(&d->ears->lock);
    d->ears->wanted.everything = on;
    ask_for(d->ears);
    ReleaseSRWLockExclusive(&d->ears->lock);
    return 0;
}

int dqm_follow(dqm *d, const char *memory, uint64_t owner, uint64_t instance) {
    Plugin plugin = {.owner = owner, .instance = instance};
    if (strlen(memory) >= sizeof plugin.memory) return -1;
    strcpy(plugin.memory, memory);
    d->plugin = plugin;
    if (!d->ears) return 0;
    AcquireSRWLockExclusive(&d->ears->lock);
    d->ears->plugin = plugin;
    ReleaseSRWLockExclusive(&d->ears->lock);
    SetEvent(d->ears->told);
    return 0;
}

#ifdef DQM_CHECKED
/* For the tests: what one of the two threads would say, at a time that's made up. is: what the plugin does, and flags 1 is that it's in step
   with the clock. Below 0 it's Windows' sound with Windows' flags: 1 for a gap before it, 2 for silence */
DQM_SHOWN void dqm_hands(dqm *d, int is, const float *pcm, int frames, int rate, int64_t when, int flags) {
    if (is < 0) return pass(d->ears, pcm, frames, rate, when, (DWORD)flags);
    decide(d->ears, &(Taken){(const float (*)[2])pcm, frames, rate, when, is, -1, flags, when + (int64_t)frames * 1000000000 / rate, false});
}
#endif
