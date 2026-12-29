/* "dawqol Monitor", a VST3 effect in plain C. It passes the sound on untouched, and leaves a copy of it in memory that the meters read,
   beside what the DAW says about the song and the channel. What that means they decide: here it's only passed on.

   One object with one count, seen from eight sides. No threads, no timers, no window, nothing to set. Of what the DAW hands over it keeps
   only the component handler, and that until another one comes or terminate(): PreSonus' part of it knows whether this is the Master. */
#include "vst3_c_api.h"
#include "shared.h"
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <xmmintrin.h>

#define CALL SMTG_STDMETHODCALLTYPE
#define EXPORT __declspec(dllexport)
#define OK Steinberg_kResultOk
typedef Steinberg_tresult tresult;
typedef Steinberg_char16 wide;

_Static_assert(sizeof(struct Steinberg_PFactoryInfo) == 452 && sizeof(struct Steinberg_PClassInfo) == 116 && sizeof(struct Steinberg_PClassInfo2) == 440 && sizeof(struct Steinberg_PClassInfoW) == 696, "class info");
_Static_assert(sizeof(struct Steinberg_Vst_BusInfo) == 276 && sizeof(struct Steinberg_Vst_RoutingInfo) == 12 && sizeof(struct Steinberg_Vst_ProcessSetup) == 24, "buses");
_Static_assert(sizeof(struct Steinberg_Vst_ProcessData) == 80 && offsetof(struct Steinberg_Vst_ProcessData, processContext) == 72 && sizeof(struct Steinberg_Vst_AudioBusBuffers) == 24, "process data");
_Static_assert(sizeof(struct Steinberg_Vst_ProcessContext) == 112 && offsetof(struct Steinberg_Vst_ProcessContext, tempo) == 72, "process context");

#define UID(...) SMTG_INLINE_UID(__VA_ARGS__)           /* takes CLASS_ID apart, which the build gives in one piece */
static const Steinberg_TUID OURS = UID(CLASS_ID);

/* PreSonus' extension (ipslcontextinfo.h, public domain): what the DAW's mixer says about the channel that the plugin sits on */
static const Steinberg_TUID PROVIDER = SMTG_INLINE_UID(0x483e61ea, 0x17994494, 0x8199a35a, 0xebb35e3c), PROVIDER2 = SMTG_INLINE_UID(0x61e45968, 0x3d364f39, 0xb15e1733, 0x4944172b);
static const Steinberg_TUID HANDLER = SMTG_INLINE_UID(0xc3b17bc0, 0x2c174494, 0x80293402, 0xfbc4bbf8), HANDLER2 = SMTG_INLINE_UID(0x31e29a7a, 0xe55043ad, 0x8b95b9b8, 0xda1fbe1e);
typedef struct Provider { const struct ProviderVtbl* lpVtbl; } Provider;
typedef struct ProviderVtbl {
    tresult (CALL* queryInterface)(void*, const Steinberg_TUID, void**);
    Steinberg_uint32 (CALL* addRef)(void*);
    Steinberg_uint32 (CALL* release)(void*);
    tresult (CALL* whole)(void*, Steinberg_int32*, const char*);
    tresult (CALL* words)(void*, wide*, Steinberg_int32, const char*);
    tresult (CALL* real)(void*, double*, const char*);   /* only the second version has it */
} ProviderVtbl;
typedef struct HandlerVtbl {
    tresult (CALL* queryInterface)(void*, const Steinberg_TUID, void**);
    Steinberg_uint32 (CALL* addRef)(void*);
    Steinberg_uint32 (CALL* release)(void*);
    void (CALL* changed)(void*, const char*);            /* the first version says nothing more, the second what is new */
} HandlerVtbl;

typedef struct Plug {
    Steinberg_Vst_IComponent comp;                       /* must stay first: it's IPluginBase and FUnknown too */
    Steinberg_Vst_IAudioProcessor proc;
    Steinberg_Vst_IEditController ctrl;
    Steinberg_Vst_IProcessContextRequirements req;
    Steinberg_Vst_ChannelContext_IInfoListener info;
    Steinberg_Vst_IAudioPresentationLatency late;
    struct { const HandlerVtbl* lpVtbl; } one, two;
    _Atomic uint32_t refs, calls, processing;            /* calls is odd while process() runs */
    SharedSlot* _Atomic slot;                            /* where it writes. NULL: nowhere */
    _Atomic uint64_t frames;                             /* counted here as well: what others can write to is never believed */
    uint32_t number;                                     /* the how manieth copy in this program */
    int begun;
    SRWLOCK lock;                                        /* for the next three */
    Steinberg_Vst_SpeakerArrangement layout;
    struct Steinberg_Vst_ProcessSetup setup;
    SharedSlot said;                                     /* what the DAW has said about the channel, and its own name: from `known` on */
    /* DAWs talk to these from their window's thread only */
    struct Steinberg_Vst_IComponentHandler* handler;
    Provider* provider;
    int second;                                          /* which version of it */
} Plug;

static Shared* _Atomic g_shared;                         /* made when a copy is switched on for the first time, never while a DAW only looks at the file */
static HANDLE g_mapping;                                 /* stays open: the name goes with the last handle, although the memory stays */
static SRWLOCK g_lock = SRWLOCK_INIT;
static _Atomic uint32_t g_copies;

#define SELF(p, member) ((Plug*)((char*)(p) - offsetof(Plug, member)))
static int same(const void* a, const void* b) { return !memcmp(a, b, 16); }

/* >>> The sound's own part. A DAW calls it a thousand times a second, in its most hurried thread: no lock, no memory from anywhere, no call
   that could wait. tests/test_vst3.py reads it from here to where it ends. */
#define CHUNK 128                                        /* frames at a time. Twice as many would need more stack than Windows gives without asking */
typedef union Piece { float f[CHUNK]; double d[CHUNK]; char raw[CHUNK * sizeof(double)]; } Piece;

static uint64_t now(void) { LARGE_INTEGER t; QueryPerformanceCounter(&t); return (uint64_t)t.QuadPart; }

/* Before the sound of a block goes into the ring: what's old there may be gone from now on. And where the song is */
static void announce(SharedSlot* s, uint64_t at, uint64_t at_time, const struct Steinberg_Vst_ProcessData* d)
{
    const struct Steinberg_Vst_ProcessContext* c = d->processContext;
    atomic_store_explicit(&s->reserved, at + (uint64_t)d->numSamples, memory_order_relaxed);
    atomic_fetch_add_explicit(&s->seq, 1, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
    s->flags = c ? c->state : 0; s->at_frame = at; s->at_time = at_time;
    if (c) {
        s->tempo = c->tempo; s->beats = c->timeSigNumerator; s->unit = c->timeSigDenominator; s->song_frames = c->projectTimeSamples;
        s->song = c->projectTimeMusic; s->bar = c->barPositionMusic; s->loop_from = c->cycleStartMusic; s->loop_to = c->cycleEndMusic;
    }
    atomic_fetch_add_explicit(&s->seq, 1, memory_order_release);
}

/* A piece of it, always as stereo with 32 bits */
static void keep(float (*ring)[2], uint64_t at, const Piece* left, const Piece* right, size_t frames, int doubles)
{
    for (size_t i = 0; i < frames; i++) {
        float* frame = ring[(at + i) % SHARED_RING];
        frame[0] = doubles ? (float)left->d[i] : left->f[i];
        frame[1] = doubles ? (float)right->d[i] : right->f[i];
    }
}

/* And after it. With `frames` it counts, so all that a reader needs to know about it comes before */
static void finish(SharedSlot* s, uint64_t end, uint64_t at_time, const struct Steinberg_Vst_ProcessData* d, uint64_t quiet)
{
    const uint32_t n = (uint32_t)d->numSamples, smallest = atomic_load_explicit(&s->smallest, memory_order_relaxed);
    atomic_store_explicit(&s->block_mode, (uint32_t)d->processMode, memory_order_relaxed);
    if (d->processMode == Steinberg_Vst_ProcessModes_kOffline) atomic_store_explicit(&s->rendered, end, memory_order_relaxed);
    atomic_store_explicit(&s->frames, end, memory_order_release);
    atomic_store_explicit(&s->called_at, at_time, memory_order_relaxed);
    atomic_store_explicit(&s->last, n, memory_order_relaxed);
    if (!smallest || n < smallest) atomic_store_explicit(&s->smallest, n, memory_order_relaxed);
    if (n > atomic_load_explicit(&s->biggest, memory_order_relaxed)) atomic_store_explicit(&s->biggest, n, memory_order_relaxed);
    atomic_store_explicit(&s->quiet, quiet, memory_order_relaxed);
    atomic_fetch_add_explicit(&s->calls, 1, memory_order_release);
}

static tresult CALL proc_process(void* t, struct Steinberg_Vst_ProcessData* d)
{
    Plug* p = SELF(t, proc);
    if (!d) return OK;
    const uint64_t at_time = now();
    atomic_fetch_add(&p->calls, 1);                      /* odd from here on, and let_go() waits until it isn't */
    SharedSlot* s = atomic_load(&p->slot);
    if (d->numSamples <= 0 || d->numOutputs <= 0 || !d->outputs) {
        if (s) { atomic_fetch_add_explicit(&s->empty, 1, memory_order_relaxed); atomic_store_explicit(&s->empty_at, at_time, memory_order_relaxed); }
        atomic_fetch_add(&p->calls, 1);
        return OK;
    }
    const int doubles = d->symbolicSampleSize == Steinberg_Vst_SymbolicSampleSizes_kSample64;
    const size_t each = doubles ? sizeof(double) : sizeof(float), frames = (size_t)d->numSamples, whole = frames * each;
    const struct Steinberg_Vst_AudioBusBuffers* in = d->numInputs > 0 && d->inputs ? &d->inputs[0] : NULL;
    struct Steinberg_Vst_AudioBusBuffers* out = &d->outputs[0];
    char **from = in ? (char**)in->Steinberg_Vst_AudioBusBuffers_channelBuffers32 : NULL, **to = (char**)out->Steinberg_Vst_AudioBusBuffers_channelBuffers32;
    const int ins = from ? in->numChannels : 0, outs = to ? out->numChannels : 0;
    const char* source[2] = { ins > 0 ? from[0] : NULL, ins > 1 ? from[1] : NULL };
    char* target[2] = { outs > 0 ? to[0] : NULL, outs > 1 ? to[1] : NULL };

    Shared* all = atomic_load_explicit(&g_shared, memory_order_relaxed);
    float (*ring)[2] = s ? all->rings[s - all->slots] : NULL;
    const uint64_t at = atomic_load_explicit(&p->frames, memory_order_relaxed);
    if (s) announce(s, at, at_time, d);
    const unsigned rules = _mm_getcsr();                 /* some DAWs let a sum with "not a number" stop the program. Here it may not */
    _mm_setcsr(rules | 0x1F80);
    Piece hold[2];
    for (size_t done = 0; done < frames; done += CHUNK) {
        const size_t n = frames - done < CHUNK ? frames - done : CHUNK;
        /* both sides are read before one is written: DAWs hand in the same memory twice, also crosswise */
        for (int c = 0; c < 2; c++) if (source[c]) memcpy(hold[c].raw, source[c] + done * each, n * each); else memset(hold[c].raw, 0, n * each);
        for (int c = 0; c < 2; c++) if (target[c]) memcpy(target[c] + done * each, hold[c].raw, n * each);
        if (ring) keep(ring, at + done, &hold[0], &hold[ins == 1 ? 0 : 1], n, doubles);
    }
    _mm_setcsr(rules);
    if (s) {
        atomic_store_explicit(&p->frames, at + frames, memory_order_relaxed);
        finish(s, at + frames, at_time, d, ins > 0 ? in->silenceFlags : ~0ull);
    }
    atomic_fetch_add(&p->calls, 1);

    uint64_t silent = 0;
    for (int c = 0; c < outs; c++) {                     /* more sides than were agreed are passed on too */
        const char* f = c < ins ? from[c] : NULL;
        if (c > 1 && to[c]) { if (f) memmove(to[c], f, whole); else memset(to[c], 0, whole); }
        if (c < 64 && (!f || (in->silenceFlags >> c & 1))) silent |= 1ull << c;
    }
    out->silenceFlags = silent;
    for (int b = 1; b < d->numOutputs; b++) {            /* and more buses are silent, not whatever was there */
        char** more = (char**)d->outputs[b].Steinberg_Vst_AudioBusBuffers_channelBuffers32;
        const int count = more ? d->outputs[b].numChannels : 0;
        for (int c = 0; c < count; c++) if (more[c]) memset(more[c], 0, whole);
        d->outputs[b].silenceFlags = count >= 64 ? ~0ull : (1ull << count) - 1;
    }
    return OK;
}
/* <<< The end of the sound's own part. */

/* ------------------------------------------------------------------------------------------------ the memory: contract I, tools/native/layout.py */
static uint64_t started_of(HANDLE process)
{
    FILETIME made, ended, kernel, user;
    return GetProcessTimes(process, &made, &ended, &kernel, &user) ? (uint64_t)made.dwHighDateTime << 32 | made.dwLowDateTime : 0;
}

/* Is it what this version means? One that's new is empty, and whoever comes first writes what it is: everybody writes the same */
static int is_ours(Shared* all)
{
    const uint32_t wanted[] = { SHARED_MAGIC, SHARED_VERSION, sizeof(SharedHead), sizeof(SharedSlot), SHARED_SLOTS, SHARED_RING };
    if (!all->head.magic) {
        memcpy(&all->head.version, wanted + 1, sizeof wanted - sizeof *wanted);
        atomic_thread_fence(memory_order_release);
        all->head.magic = SHARED_MAGIC;
    }
    return !memcmp(&all->head, wanted, sizeof wanted);
}

/* This person's own programs may do anything with it, and nobody else anything: else a DAW that runs as administrator would lock dawqol out */
static HANDLE make_memory(void)
{
#ifdef CHECKED
    wchar_t name[128];                                   /* the tests' own. Without a name there's none */
    if (!GetEnvironmentVariableW(L"DAWQOL_SHARED", name, 128)) return NULL;
#else
    static const wchar_t name[] = L"" SHARED_NAME;
#endif
    _Alignas(8) BYTE user[sizeof(TOKEN_USER) + SECURITY_MAX_SID_SIZE], list[sizeof(ACL) + sizeof(ACCESS_ALLOWED_ACE) + SECURITY_MAX_SID_SIZE];
    SECURITY_DESCRIPTOR who;
    SECURITY_ATTRIBUTES rights = { sizeof rights, &who, FALSE };
    HANDLE token = NULL, memory = NULL;
    DWORD got = 0;
    if (!OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &token)) return NULL;
    if (GetTokenInformation(token, TokenUser, user, sizeof user, &got) && InitializeAcl((ACL*)list, sizeof list, ACL_REVISION)
        && AddAccessAllowedAce((ACL*)list, ACL_REVISION, GENERIC_ALL, ((TOKEN_USER*)user)->User.Sid) && InitializeSecurityDescriptor(&who, SECURITY_DESCRIPTOR_REVISION)
        && SetSecurityDescriptorDacl(&who, TRUE, (ACL*)list, FALSE))
        memory = CreateFileMappingW(INVALID_HANDLE_VALUE, &rights, PAGE_READWRITE, 0, sizeof(Shared), name);
    CloseHandle(token);
    return memory;
}

static Shared* shared(void)
{
    AcquireSRWLockExclusive(&g_lock);
    Shared* all = atomic_load(&g_shared);
    HANDLE memory = all ? NULL : make_memory();
    if (memory) {
        all = MapViewOfFile(memory, FILE_MAP_ALL_ACCESS, 0, 0, sizeof(Shared));
        if (all && !is_ours(all)) { UnmapViewOfFile(all); all = NULL; }
        if (all) { g_mapping = memory; atomic_store(&g_shared, all); } else CloseHandle(memory);
    }
    ReleaseSRWLockExclusive(&g_lock);
    return all;
}

/* A program that crashed can't give its slots back. Its number may be another program's by now, so the time counts too */
static void free_the_dead(Shared* all)
{
    for (uint32_t i = 0; i < SHARED_SLOTS; i++) {
        SharedSlot* s = &all->slots[i];
        uint64_t owner = atomic_load(&s->owner);
        if (!owner || (uint32_t)owner == GetCurrentProcessId()) continue;
        HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, FALSE, (DWORD)owner);
        int gone = !process && GetLastError() == ERROR_INVALID_PARAMETER;
        if (process) {
            gone = WaitForSingleObject(process, 0) == WAIT_OBJECT_0 || (atomic_load(&s->state) == 2 && started_of(process) != s->started);
            CloseHandle(process);
        }
        if (gone) atomic_compare_exchange_strong(&s->owner, &owner, 0);
    }
}

/* From here on everything that changes a slot has the copy's lock, because DAWs call from more than one thread. Only process() never waits
   for it, and what it writes is its own. While the lock is held the DAW is never called: it might come back in */
static void tell_channel(Plug* p, SharedSlot* s)
{
    const size_t from = offsetof(SharedSlot, known), to = offsetof(SharedSlot, rest_);
    atomic_fetch_add(&s->names, 1);
    atomic_thread_fence(memory_order_release);
    memcpy((char*)s + from, (char*)&p->said + from, to - from);
    atomic_fetch_add(&s->names, 1);
}

static void tell_setup(Plug* p, SharedSlot* s)
{
    const uint32_t channels = p->layout == Steinberg_Vst_SpeakerArr_kMono ? 1 : 2;
    atomic_store(&s->setup_mode, (uint32_t)p->setup.processMode);
    atomic_store(&s->bits, p->setup.symbolicSampleSize ? 64 : 32);
    atomic_store(&s->largest, (uint32_t)p->setup.maxSamplesPerBlock);
    if (s->rate == p->setup.sampleRate && s->channels == channels) return;
    atomic_fetch_add(&s->epoch, 1);
    atomic_thread_fence(memory_order_release);
    s->rate = p->setup.sampleRate; s->channels = channels; s->epoch_at = atomic_load(&p->frames);
    atomic_fetch_add(&s->epoch, 1);
}

static void claim(Plug* p)
{
    Shared* all = atomic_load(&p->slot) ? NULL : shared();
    if (!all) return;
    for (int round = 0; round < 2; round++) {
        for (uint32_t i = 0; i < SHARED_SLOTS; i++) {
            SharedSlot* s = &all->slots[i];
            uint64_t nobody = 0;
            if (!atomic_compare_exchange_strong(&s->owner, &nobody, (uint64_t)p->number << 32 | GetCurrentProcessId())) continue;
            atomic_store(&s->state, 1);
            memset((char*)s + offsetof(SharedSlot, plugin), 0, sizeof *s - offsetof(SharedSlot, plugin));
            memset(all->rings[i], 0, sizeof all->rings[i]);  /* touched here, so that process() never waits for memory */
            atomic_store(&p->frames, 0);
            s->plugin = NUMBER; s->started = started_of(GetCurrentProcess()); s->instance = now();
            tell_channel(p, s);
            tell_setup(p, s);
            atomic_store(&s->state, 2);
            atomic_store(&p->slot, s);
            atomic_store(&s->processing, atomic_load(&p->processing));  /* last: setProcessing() has no lock, and looks for the slot after it */
            return;
        }
        if (!round) free_the_dead(all);
    }
}

static void let_go(Plug* p)
{
    SharedSlot* s = atomic_exchange(&p->slot, (SharedSlot*)0);
    if (!s) return;
    const uint32_t n = atomic_load(&p->calls);           /* a process() that runs may still write to it: wait for that one, but not for ever */
    for (int i = 0; (n & 1) && atomic_load(&p->calls) == n && i < 4; i++) Sleep(i ? 15 : 0);
    if ((n & 1) && atomic_load(&p->calls) == n) return;
    atomic_store(&s->state, 0);
    atomic_store(&s->owner, 0);
}

/* ------------------------------------------------------------------------------------------------ FUnknown, the same from every side */
static void drop_handler(Plug* p)
{
    Provider* provider = p->provider;
    struct Steinberg_Vst_IComponentHandler* handler = p->handler;
    p->provider = NULL; p->handler = NULL; p->second = 0;
    if (provider) provider->lpVtbl->release(provider);
    if (handler) handler->lpVtbl->release(handler);
}

static tresult ask(Plug* p, const Steinberg_TUID iid, void** face)
{
    if (!face) return Steinberg_kInvalidArgument;
    *face = NULL;
    if (!iid) return Steinberg_kInvalidArgument;
    if (same(iid, Steinberg_FUnknown_iid) || same(iid, Steinberg_IPluginBase_iid) || same(iid, Steinberg_Vst_IComponent_iid)) *face = &p->comp;
    else if (same(iid, Steinberg_Vst_IAudioProcessor_iid)) *face = &p->proc;
    else if (same(iid, Steinberg_Vst_IEditController_iid)) *face = &p->ctrl;
    else if (same(iid, Steinberg_Vst_IProcessContextRequirements_iid)) *face = &p->req;
    else if (same(iid, Steinberg_Vst_ChannelContext_IInfoListener_iid)) *face = &p->info;
    else if (same(iid, Steinberg_Vst_IAudioPresentationLatency_iid)) *face = &p->late;
    else if (same(iid, HANDLER)) *face = &p->one;
    else if (same(iid, HANDLER2)) *face = &p->two;
    else return Steinberg_kNoInterface;
    atomic_fetch_add(&p->refs, 1);
    return OK;
}

static uint32_t give_back(Plug* p)
{
    const uint32_t left = atomic_fetch_sub(&p->refs, 1) - 1;
    if (!left) { drop_handler(p); let_go(p); HeapFree(GetProcessHeap(), 0, p); }
    return left;
}

#define FACE(member) \
    static tresult CALL member##_ask(void* t, const Steinberg_TUID iid, void** face) { return ask(SELF(t, member), iid, face); } \
    static Steinberg_uint32 CALL member##_more(void* t) { return atomic_fetch_add(&SELF(t, member)->refs, 1) + 1; } \
    static Steinberg_uint32 CALL member##_less(void* t) { return give_back(SELF(t, member)); }
FACE(comp) FACE(proc) FACE(ctrl) FACE(req) FACE(info) FACE(late) FACE(one) FACE(two)

/* ------------------------------------------------------------------------------------------------ IPluginBase, and the state */
static tresult begin(Plug* p, struct Steinberg_FUnknown* context)
{
    if (p->begun) return Steinberg_kResultFalse;
    p->begun = 1;
    Steinberg_Vst_IHostApplication* app = NULL;
    uint16_t name[256] = {0};
    if (context && context->lpVtbl->queryInterface(context, Steinberg_Vst_IHostApplication_iid, (void**)&app) == OK && app) {
        if (app->lpVtbl->getName(app, (wide*)name) != OK) name[0] = 0;
        app->lpVtbl->release(app);
    }
    name[127] = 0;
    AcquireSRWLockExclusive(&p->lock);
    memcpy(p->said.host, name, sizeof p->said.host);
    ReleaseSRWLockExclusive(&p->lock);
    return OK;
}
static tresult end(Plug* p)
{
    drop_handler(p);
    AcquireSRWLockExclusive(&p->lock);
    let_go(p);
    atomic_store(&p->processing, 0);
    p->begun = 0;
    ReleaseSRWLockExclusive(&p->lock);
    return OK;
}
static tresult CALL comp_initialize(void* t, struct Steinberg_FUnknown* c) { return begin(SELF(t, comp), c); }
static tresult CALL comp_terminate(void* t) { return end(SELF(t, comp)); }
static tresult CALL ctrl_initialize(void* t, struct Steinberg_FUnknown* c) { return begin(SELF(t, ctrl), c); }
static tresult CALL ctrl_terminate(void* t) { return end(SELF(t, ctrl)); }

/* There's nothing to store, and still 64 bytes: Live 12.3.5 crashes on a Set with less when the plugin is gone (2026-12-25). */
static tresult keep_state(struct Steinberg_IBStream* s)
{
    uint32_t state[16] = { 0x64717764, 1 };
    Steinberg_int32 n = 0;
    return s ? s->lpVtbl->write(s, state, sizeof state, &n) : Steinberg_kInvalidArgument;
}
static tresult take_state(struct Steinberg_IBStream* s) { return s ? OK : Steinberg_kInvalidArgument; }

/* ------------------------------------------------------------------------------------------------ IComponent */
static tresult CALL comp_getControllerClassId(void* t, Steinberg_TUID id) { (void)t; (void)id; return Steinberg_kNotImplemented; }
static tresult CALL comp_setIoMode(void* t, Steinberg_Vst_IoMode mode) { (void)t; (void)mode; return Steinberg_kNotImplemented; }
static Steinberg_int32 CALL comp_getBusCount(void* t, Steinberg_Vst_MediaType type, Steinberg_Vst_BusDirection way)
{
    (void)t;
    return type == Steinberg_Vst_MediaTypes_kAudio && (way == Steinberg_Vst_BusDirections_kInput || way == Steinberg_Vst_BusDirections_kOutput);
}
static tresult CALL comp_getBusInfo(void* t, Steinberg_Vst_MediaType type, Steinberg_Vst_BusDirection way, Steinberg_int32 index, struct Steinberg_Vst_BusInfo* bus)
{
    if (!bus || index != 0 || !comp_getBusCount(t, type, way)) return Steinberg_kInvalidArgument;
    memset(bus, 0, sizeof *bus);
    bus->mediaType = type;
    bus->direction = way;
    bus->channelCount = SELF(t, comp)->layout == Steinberg_Vst_SpeakerArr_kMono ? 1 : 2;
    const char* name = way == Steinberg_Vst_BusDirections_kInput ? "Input" : "Output";
    for (int i = 0; name[i]; i++) bus->name[i] = name[i];
    bus->busType = Steinberg_Vst_BusTypes_kMain;
    bus->flags = Steinberg_Vst_BusInfo_BusFlags_kDefaultActive;
    return OK;
}
static tresult CALL comp_getRoutingInfo(void* t, struct Steinberg_Vst_RoutingInfo* in, struct Steinberg_Vst_RoutingInfo* out)
{
    (void)t;
    if (!in || !out || in->mediaType != Steinberg_Vst_MediaTypes_kAudio || in->busIndex != 0) return Steinberg_kResultFalse;
    *out = *in;
    return OK;
}
static tresult CALL comp_activateBus(void* t, Steinberg_Vst_MediaType type, Steinberg_Vst_BusDirection way, Steinberg_int32 index, Steinberg_TBool on)
{
    (void)on;
    return index == 0 && comp_getBusCount(t, type, way) ? OK : Steinberg_kInvalidArgument;
}
static tresult CALL comp_setActive(void* t, Steinberg_TBool on)
{
    Plug* p = SELF(t, comp);
    AcquireSRWLockExclusive(&p->lock);
    if (on) claim(p);
    SharedSlot* s = atomic_load(&p->slot);
    if (s) atomic_store(&s->active, on != 0);            /* it stays the copy's: DAWs switch a plugin off and on around every export */
    ReleaseSRWLockExclusive(&p->lock);
    return OK;
}
static tresult CALL comp_setState(void* t, struct Steinberg_IBStream* s) { (void)t; return take_state(s); }
static tresult CALL comp_getState(void* t, struct Steinberg_IBStream* s) { (void)t; return keep_state(s); }

/* ------------------------------------------------------------------------------------------------ IAudioProcessor */
static tresult CALL proc_setBusArrangements(void* t, Steinberg_Vst_SpeakerArrangement* in, Steinberg_int32 ins, Steinberg_Vst_SpeakerArrangement* out, Steinberg_int32 outs)
{
    if (ins < 0 || outs < 0 || (ins && !in) || (outs && !out)) return Steinberg_kInvalidArgument;
    if (ins != 1 || outs != 1 || in[0] != out[0] || (in[0] != Steinberg_Vst_SpeakerArr_kStereo && in[0] != Steinberg_Vst_SpeakerArr_kMono)) return Steinberg_kResultFalse;
    Plug* p = SELF(t, proc);
    AcquireSRWLockExclusive(&p->lock);
    p->layout = in[0];
    SharedSlot* s = atomic_load(&p->slot);
    if (s) tell_setup(p, s);
    ReleaseSRWLockExclusive(&p->lock);
    return OK;
}
static tresult CALL proc_getBusArrangement(void* t, Steinberg_Vst_BusDirection way, Steinberg_int32 index, Steinberg_Vst_SpeakerArrangement* layout)
{
    if (!layout || index != 0 || !comp_getBusCount(NULL, Steinberg_Vst_MediaTypes_kAudio, way)) return Steinberg_kInvalidArgument;
    *layout = SELF(t, proc)->layout;
    return OK;
}
static tresult CALL proc_canProcessSampleSize(void* t, Steinberg_int32 size)
{
    (void)t;
    return size == Steinberg_Vst_SymbolicSampleSizes_kSample32 || size == Steinberg_Vst_SymbolicSampleSizes_kSample64 ? OK : Steinberg_kResultFalse;
}
static Steinberg_uint32 CALL proc_getLatencySamples(void* t) { (void)t; return 0; }
static tresult CALL proc_setupProcessing(void* t, struct Steinberg_Vst_ProcessSetup* setup)
{
    Plug* p = SELF(t, proc);
    if (!setup) return Steinberg_kInvalidArgument;
    if (proc_canProcessSampleSize(t, setup->symbolicSampleSize) != OK) return Steinberg_kResultFalse;
    AcquireSRWLockExclusive(&p->lock);
    p->setup = *setup;
    SharedSlot* s = atomic_load(&p->slot);
    if (s) tell_setup(p, s);
    ReleaseSRWLockExclusive(&p->lock);
    return OK;
}
static tresult CALL proc_setProcessing(void* t, Steinberg_TBool on)  /* it may come from the sound's thread: no lock */
{
    Plug* p = SELF(t, proc);
    atomic_store(&p->processing, on != 0);
    SharedSlot* s = atomic_load(&p->slot);
    if (s) atomic_store(&s->processing, on != 0);
    return OK;
}
static Steinberg_uint32 CALL proc_getTailSamples(void* t) { (void)t; return 0; }

/* ------------------------------------------------------------------------------------------------ IEditController, with nothing to set */
static tresult CALL ctrl_setComponentState(void* t, struct Steinberg_IBStream* s) { (void)t; (void)s; return OK; }
static tresult CALL ctrl_setState(void* t, struct Steinberg_IBStream* s) { (void)t; return take_state(s); }
static tresult CALL ctrl_getState(void* t, struct Steinberg_IBStream* s) { (void)t; return keep_state(s); }
static Steinberg_int32 CALL ctrl_getParameterCount(void* t) { (void)t; return 0; }
static tresult CALL ctrl_getParameterInfo(void* t, Steinberg_int32 i, struct Steinberg_Vst_ParameterInfo* o) { (void)t; (void)i; (void)o; return Steinberg_kInvalidArgument; }
static tresult CALL ctrl_getParamStringByValue(void* t, Steinberg_Vst_ParamID id, Steinberg_Vst_ParamValue v, Steinberg_Vst_String128 s) { (void)t; (void)id; (void)v; (void)s; return Steinberg_kResultFalse; }
static tresult CALL ctrl_getParamValueByString(void* t, Steinberg_Vst_ParamID id, Steinberg_Vst_TChar* s, Steinberg_Vst_ParamValue* v) { (void)t; (void)id; (void)s; (void)v; return Steinberg_kResultFalse; }
static Steinberg_Vst_ParamValue CALL ctrl_plain(void* t, Steinberg_Vst_ParamID id, Steinberg_Vst_ParamValue v) { (void)t; (void)id; return v; }
static Steinberg_Vst_ParamValue CALL ctrl_getParamNormalized(void* t, Steinberg_Vst_ParamID id) { (void)t; (void)id; return 0.0; }
static tresult CALL ctrl_setParamNormalized(void* t, Steinberg_Vst_ParamID id, Steinberg_Vst_ParamValue v) { (void)t; (void)id; (void)v; return Steinberg_kResultFalse; }
static struct Steinberg_IPlugView* CALL ctrl_createView(void* t, Steinberg_FIDString name) { (void)t; (void)name; return NULL; }
static tresult CALL ctrl_setComponentHandler(void* t, struct Steinberg_Vst_IComponentHandler* h)
{
    Plug* p = SELF(t, ctrl);
    drop_handler(p);
    if (!h) return OK;
    h->lpVtbl->addRef(h);
    p->handler = h;
    if (h->lpVtbl->queryInterface(h, PROVIDER2, (void**)&p->provider) == OK && p->provider) p->second = 1;
    else if (h->lpVtbl->queryInterface(h, PROVIDER, (void**)&p->provider) != OK) p->provider = NULL;
    return OK;
}

/* ------------------------------------------------------------------------------------------------ what the DAW says about the channel */
static void tell(Plug* p)
{
    AcquireSRWLockExclusive(&p->lock);
    SharedSlot* s = atomic_load(&p->slot);
    if (s) tell_channel(p, s);
    ReleaseSRWLockExclusive(&p->lock);
}

static void ask_mixer(Plug* p)
{
    Provider* v = p->provider;
    if (!v) return;
    Steinberg_int32 order = 0, main = 0, mute = 0;
    double volume = 0, pan = 0;
    uint32_t known = 0;
    if (v->lpVtbl->whole(v, &order, "index") == OK) known |= KNOWS_ORDER;
    if (v->lpVtbl->whole(v, &main, "main") == OK) known |= KNOWS_MAIN;
    if (v->lpVtbl->whole(v, &mute, "mute") == OK) known |= KNOWS_MUTE;
    if (p->second && v->lpVtbl->real(v, &volume, "volume") == OK) known |= KNOWS_VOLUME;
    if (p->second && v->lpVtbl->real(v, &pan, "pan") == OK) known |= KNOWS_PAN;
    AcquireSRWLockExclusive(&p->lock);
    if (known & KNOWS_ORDER) p->said.order = order;
    if (known & KNOWS_MAIN) p->said.main = main;
    if (known & KNOWS_MUTE) p->said.mute = mute;
    if (known & KNOWS_VOLUME) p->said.volume = volume;
    if (known & KNOWS_PAN) p->said.pan = pan;
    p->said.known |= known;
    ReleaseSRWLockExclusive(&p->lock);
    tell(p);
}
static void CALL one_changed(void* t, const char* what) { (void)what; ask_mixer(SELF(t, one)); }
static void CALL two_changed(void* t, const char* what) { (void)what; ask_mixer(SELF(t, two)); }

static tresult CALL late_set(void* t, Steinberg_Vst_BusDirection way, Steinberg_int32 bus, Steinberg_uint32 samples)
{
    Plug* p = SELF(t, late);
    if (way != Steinberg_Vst_BusDirections_kOutput || bus != 0) return OK;
    AcquireSRWLockExclusive(&p->lock);
    p->said.latency = samples;
    p->said.known |= KNOWS_LATENCY;
    ReleaseSRWLockExclusive(&p->lock);
    tell(p);
    return OK;
}

/* A list has only what's new, and Live sends a list for each thing. What isn't in it stays as it was */
static void take_text(Plug* p, struct Steinberg_Vst_IAttributeList* l, const char* key, uint32_t known, uint16_t* to)
{
    uint16_t text[256] = {0};
    if (l->lpVtbl->getString(l, key, (wide*)text, 256) != OK) return;  /* that's bytes, but one Live has counted letters */
    text[127] = 0;
    AcquireSRWLockExclusive(&p->lock);
    memcpy(to, text, sizeof p->said.channel);
    p->said.known |= known;
    ReleaseSRWLockExclusive(&p->lock);
}
static void take_number(Plug* p, struct Steinberg_Vst_IAttributeList* l, const char* key, uint32_t known, int64_t* to)
{
    Steinberg_int64 number = 0;
    if (l->lpVtbl->getInt(l, key, &number) != OK) return;
    AcquireSRWLockExclusive(&p->lock);
    *to = number;
    p->said.known |= known;
    ReleaseSRWLockExclusive(&p->lock);
}
static tresult CALL info_set(void* t, struct Steinberg_Vst_IAttributeList* l)
{
    Plug* p = SELF(t, info);
    if (!l) return OK;
    take_text(p, l, Steinberg_Vst_ChannelContext_kChannelNameKey, KNOWS_NAME, p->said.channel);
    take_text(p, l, Steinberg_Vst_ChannelContext_kChannelIndexNamespaceKey, KNOWS_KIND, p->said.kind);
    take_text(p, l, Steinberg_Vst_ChannelContext_kChannelUIDKey, KNOWS_UID, p->said.uid);
    take_number(p, l, Steinberg_Vst_ChannelContext_kChannelIndexKey, KNOWS_INDEX, &p->said.index);
    take_number(p, l, Steinberg_Vst_ChannelContext_kChannelColorKey, KNOWS_COLOUR, &p->said.colour);
    take_number(p, l, Steinberg_Vst_ChannelContext_kChannelIndexNamespaceOrderKey, KNOWS_KIND_ORDER, &p->said.kind_order);
    take_number(p, l, Steinberg_Vst_ChannelContext_kChannelPluginLocationKey, KNOWS_LOCATION, &p->said.location);
    tell(p);
    return OK;
}
static Steinberg_uint32 CALL req_get(void* t)
{
    (void)t;
    return Steinberg_Vst_IProcessContextRequirements_Flags_kNeedTransportState | Steinberg_Vst_IProcessContextRequirements_Flags_kNeedTempo | Steinberg_Vst_IProcessContextRequirements_Flags_kNeedTimeSignature
         | Steinberg_Vst_IProcessContextRequirements_Flags_kNeedProjectTimeMusic | Steinberg_Vst_IProcessContextRequirements_Flags_kNeedBarPositionMusic | Steinberg_Vst_IProcessContextRequirements_Flags_kNeedCycleMusic;
}

static const Steinberg_Vst_IComponentVtbl COMP = { comp_ask, comp_more, comp_less, comp_initialize, comp_terminate, comp_getControllerClassId, comp_setIoMode, comp_getBusCount,
    comp_getBusInfo, comp_getRoutingInfo, comp_activateBus, comp_setActive, comp_setState, comp_getState };
static const Steinberg_Vst_IAudioProcessorVtbl WORK = { proc_ask, proc_more, proc_less, proc_setBusArrangements, proc_getBusArrangement, proc_canProcessSampleSize, proc_getLatencySamples,
    proc_setupProcessing, proc_setProcessing, proc_process, proc_getTailSamples };
static const Steinberg_Vst_IEditControllerVtbl CTRL = { ctrl_ask, ctrl_more, ctrl_less, ctrl_initialize, ctrl_terminate, ctrl_setComponentState, ctrl_setState, ctrl_getState,
    ctrl_getParameterCount, ctrl_getParameterInfo, ctrl_getParamStringByValue, ctrl_getParamValueByString, ctrl_plain, ctrl_plain, ctrl_getParamNormalized, ctrl_setParamNormalized,
    ctrl_setComponentHandler, ctrl_createView };
static const Steinberg_Vst_IProcessContextRequirementsVtbl REQ = { req_ask, req_more, req_less, req_get };
static const Steinberg_Vst_ChannelContext_IInfoListenerVtbl INFO = { info_ask, info_more, info_less, info_set };
static const Steinberg_Vst_IAudioPresentationLatencyVtbl LATE = { late_ask, late_more, late_less, late_set };
static const HandlerVtbl ONE = { one_ask, one_more, one_less, one_changed }, TWO = { two_ask, two_more, two_less, two_changed };

/* ------------------------------------------------------------------------------------------------ the factory: there's one, and it stays */
static tresult CALL fac_ask(void* t, const Steinberg_TUID iid, void** face)
{
    if (!face) return Steinberg_kInvalidArgument;
    *face = iid && (same(iid, Steinberg_FUnknown_iid) || same(iid, Steinberg_IPluginFactory_iid) || same(iid, Steinberg_IPluginFactory2_iid) || same(iid, Steinberg_IPluginFactory3_iid)) ? t : NULL;
    return *face ? OK : Steinberg_kNoInterface;
}
static Steinberg_uint32 CALL fac_more(void* t) { (void)t; return 2; }
static Steinberg_uint32 CALL fac_less(void* t) { (void)t; return 1; }
static void put(char* to, const char* s, int n) { int i = 0; for (; s[i] && i < n - 1; i++) to[i] = s[i]; to[i] = 0; }
static void put_wide(wide* to, const char* s, int n) { int i = 0; for (; s[i] && i < n - 1; i++) to[i] = s[i]; to[i] = 0; }
static tresult CALL fac_getFactoryInfo(void* t, struct Steinberg_PFactoryInfo* f)
{
    (void)t;
    if (!f) return Steinberg_kInvalidArgument;
    memset(f, 0, sizeof *f);
    put(f->vendor, "dawqol", sizeof f->vendor); put(f->url, "https://dawqol.com", sizeof f->url);
    f->flags = Steinberg_Vst_kDefaultFactoryFlags;
    return OK;
}
static Steinberg_int32 CALL fac_countClasses(void* t) { (void)t; return 1; }
/* The three ways to ask who it is differ in how much they want to know and in their letters, and begin alike */
#define WHO(c) do { memset(c, 0, sizeof *(c)); memcpy((c)->cid, OURS, 16); (c)->cardinality = Steinberg_PClassInfo_ClassCardinality_kManyInstances; put((c)->category, "Audio Module Class", sizeof (c)->category); } while (0)
static tresult CALL fac_getClassInfo(void* t, Steinberg_int32 i, struct Steinberg_PClassInfo* c)
{
    (void)t;
    if (i != 0 || !c) return Steinberg_kInvalidArgument;
    WHO(c);
    put(c->name, NAMED, sizeof c->name);
    return OK;
}
static tresult CALL fac_getClassInfo2(void* t, Steinberg_int32 i, struct Steinberg_PClassInfo2* c)
{
    (void)t;
    if (i != 0 || !c) return Steinberg_kInvalidArgument;
    WHO(c);
    put(c->name, NAMED, sizeof c->name); put(c->subCategories, Steinberg_Vst_PlugType_kFxAnalyzer, sizeof c->subCategories); put(c->vendor, "dawqol", sizeof c->vendor);
    put(c->version, RELEASED, sizeof c->version); put(c->sdkVersion, Steinberg_Vst_SDKVersionString, sizeof c->sdkVersion);
    return OK;
}
static tresult CALL fac_getClassInfoUnicode(void* t, Steinberg_int32 i, struct Steinberg_PClassInfoW* c)
{
    (void)t;
    if (i != 0 || !c) return Steinberg_kInvalidArgument;
    WHO(c);
    put_wide(c->name, NAMED, 64); put(c->subCategories, Steinberg_Vst_PlugType_kFxAnalyzer, sizeof c->subCategories); put_wide(c->vendor, "dawqol", 64);
    put_wide(c->version, RELEASED, 64); put_wide(c->sdkVersion, Steinberg_Vst_SDKVersionString, 64);
    return OK;
}
static tresult CALL fac_setHostContext(void* t, struct Steinberg_FUnknown* c) { (void)t; (void)c; return Steinberg_kNotImplemented; }
static tresult CALL fac_createInstance(void* t, Steinberg_FIDString cid, Steinberg_FIDString iid, void** face)
{
    (void)t;
    if (!face) return Steinberg_kInvalidArgument;
    *face = NULL;
    if (!cid || !iid) return Steinberg_kInvalidArgument;
    if (!same(cid, OURS)) return Steinberg_kNoInterface;
    Plug* p = HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, sizeof *p);
    if (!p) return Steinberg_kOutOfMemory;
    p->comp.lpVtbl = (Steinberg_Vst_IComponentVtbl*)&COMP;
    p->proc.lpVtbl = (Steinberg_Vst_IAudioProcessorVtbl*)&WORK;
    p->ctrl.lpVtbl = (Steinberg_Vst_IEditControllerVtbl*)&CTRL;
    p->req.lpVtbl = (Steinberg_Vst_IProcessContextRequirementsVtbl*)&REQ;
    p->info.lpVtbl = (Steinberg_Vst_ChannelContext_IInfoListenerVtbl*)&INFO;
    p->late.lpVtbl = (Steinberg_Vst_IAudioPresentationLatencyVtbl*)&LATE;
    p->one.lpVtbl = &ONE; p->two.lpVtbl = &TWO;
    atomic_store(&p->refs, 1);
    p->layout = Steinberg_Vst_SpeakerArr_kStereo;
    p->number = atomic_fetch_add(&g_copies, 1) + 1;
    const tresult said = ask(p, iid, face);
    give_back(p);
    return said;
}
static const Steinberg_IPluginFactory3Vtbl FACTORY = { fac_ask, fac_more, fac_less, fac_getFactoryInfo, fac_countClasses, fac_getClassInfo, fac_createInstance, fac_getClassInfo2, fac_getClassInfoUnicode, fac_setHostContext };
static Steinberg_IPluginFactory3 g_factory = { (Steinberg_IPluginFactory3Vtbl*)&FACTORY };

EXPORT Steinberg_IPluginFactory3* CALL GetPluginFactory(void) { return &g_factory; }
EXPORT _Bool __cdecl InitDll(void) { return 1; }
EXPORT _Bool __cdecl ExitDll(void) { return 1; }

BOOL WINAPI DllMainCRTStartup(HINSTANCE h, DWORD why, void* ending)
{
    if (why == DLL_PROCESS_ATTACH) DisableThreadLibraryCalls(h);
    if (why == DLL_PROCESS_DETACH && !ending) {          /* only the plugin goes, not the whole program */
        if (g_shared) UnmapViewOfFile(g_shared);
        if (g_mapping) CloseHandle(g_mapping);
    }
    return TRUE;
}
