/* Only for the tests: all that a DAW can do to a few copies, at once and as fast as it goes. The tests' own Python can't do that, because its
   threads take turns. One thread plays each copy's sound, one names their channels, one reads the memory as the meters do, and the one that
   calls storm() switches them off and on and ends them. */
#include "vst3_c_api.h"
#include "shared.h"
#define WIN32_LEAN_AND_MEAN
#include <windows.h>

#define BLOCK 256
#define MOST 8
typedef struct Storm Storm;
typedef struct Sound { Storm* storm; Steinberg_Vst_IComponent* comp; uint32_t in[2][BLOCK], out[2][BLOCK]; } Sound;
struct Storm {
    Sound sounds[MOST];
    int count;
    _Atomic int stop;
    _Atomic uint64_t blocks, wrong, looks, torn;         /* wrong: blocks that didn't come out as they went in. torn: what was read and can't be */
};

static void* face(Steinberg_Vst_IComponent* comp, const Steinberg_TUID iid)
{
    void* it = NULL;
    comp->lpVtbl->queryInterface(comp, iid, &it);
    comp->lpVtbl->release(comp);                         /* the caller holds it while this runs */
    return it;
}

static DWORD WINAPI play(void* given)
{
    Sound* sound = given;
    Steinberg_Vst_IAudioProcessor* proc = face(sound->comp, Steinberg_Vst_IAudioProcessor_iid);
    float *from[2] = { (float*)sound->in[0], (float*)sound->in[1] }, *to[2] = { (float*)sound->out[0], (float*)sound->out[1] };
    for (uint32_t n = 1; !atomic_load(&sound->storm->stop); n++) {
        for (int i = 0; i < BLOCK; i++) { sound->in[0][i] = n; sound->in[1][i] = ~n; }  /* another number in each block, on both sides and in the song */
        struct Steinberg_Vst_AudioBusBuffers in = { .numChannels = 2 }, out = { .numChannels = 2 };
        in.Steinberg_Vst_AudioBusBuffers_channelBuffers32 = from; out.Steinberg_Vst_AudioBusBuffers_channelBuffers32 = to;
        struct Steinberg_Vst_ProcessContext song = { .state = n, .tempo = n, .projectTimeMusic = n, .barPositionMusic = n, .cycleStartMusic = n, .cycleEndMusic = n, .projectTimeSamples = n };
        struct Steinberg_Vst_ProcessData data = { .numSamples = BLOCK, .numInputs = 1, .numOutputs = 1, .inputs = &in, .outputs = &out, .processContext = &song };
        if (proc->lpVtbl->process(proc, &data) || memcmp(sound->in, sound->out, sizeof sound->in)) atomic_fetch_add(&sound->storm->wrong, 1);
        atomic_fetch_add(&sound->storm->blocks, 1);
        data.numSamples = 0;
        if (n % 16 == 0) proc->lpVtbl->process(proc, &data);
    }
    return 0;
}

/* A list that says the same number, or a hundred times the same letter, to whatever it's asked */
typedef struct Said { Steinberg_Vst_IAttributeListVtbl* lpVtbl; uint32_t n; } Said;
static Steinberg_tresult SMTG_STDMETHODCALLTYPE number(void* t, Steinberg_Vst_IAttributeList_AttrID key, Steinberg_int64* to) { (void)key; *to = ((Said*)t)->n; return Steinberg_kResultOk; }
static Steinberg_tresult SMTG_STDMETHODCALLTYPE letters(void* t, Steinberg_Vst_IAttributeList_AttrID key, Steinberg_Vst_TChar* to, Steinberg_uint32 bytes)
{
    (void)key; (void)bytes;
    for (int i = 0; i < 100; i++) to[i] = (Steinberg_Vst_TChar)('a' + ((Said*)t)->n % 26);
    to[100] = 0;
    return Steinberg_kResultOk;
}

static DWORD WINAPI name_them(void* given)
{
    Storm* storm = given;
    Steinberg_Vst_IAttributeListVtbl table = { .getInt = number, .getString = letters };
    Said said = { &table, 0 };
    for (; !atomic_load(&storm->stop); said.n++) {
        Steinberg_Vst_IComponent* comp = storm->sounds[said.n % (uint32_t)storm->count].comp;
        Steinberg_Vst_ChannelContext_IInfoListener* info = face(comp, Steinberg_Vst_ChannelContext_IInfoListener_iid);
        Steinberg_Vst_IAudioPresentationLatency* late = face(comp, Steinberg_Vst_IAudioPresentationLatency_iid);
        info->lpVtbl->setChannelContextInfos(info, (struct Steinberg_Vst_IAttributeList*)&said);
        late->lpVtbl->setAudioPresentationLatencySamples(late, Steinberg_Vst_BusDirections_kOutput, 0, said.n);
    }
    return 0;
}

/* Each part of a slot has a number of its own that's odd while it's written. What was read between twice the same even one has to fit together */
static int fits(const SharedSlot* s, const float (*ring)[2])
{
    const uint64_t owner = atomic_load(&s->owner), instance = s->instance;
    if (!owner || atomic_load(&s->state) != 2) return 1;
    int fine = 1;
    uint32_t before = atomic_load(&s->names);
    uint16_t text[3] = { s->channel[0], s->channel[50], s->channel[99] };
    atomic_thread_fence(memory_order_acquire);
    if (before % 2 == 0 && atomic_load(&s->names) == before) fine &= text[0] == text[1] && text[1] == text[2];
    before = atomic_load(&s->seq);
    const double song[6] = { s->flags, s->tempo, s->song, s->bar, s->loop_from, s->loop_to };
    atomic_thread_fence(memory_order_acquire);
    if (before % 2 == 0 && atomic_load(&s->seq) == before) for (int i = 1; i < 6; i++) fine &= song[i] == song[0];
    const uint64_t end = atomic_load(&s->frames);
    if (end >= BLOCK) {
        const uint32_t(*sound)[2] = (const uint32_t(*)[2])ring;
        const uint32_t n = sound[(end - BLOCK) % SHARED_RING][0];
        int whole = 1;
        for (uint64_t f = end - BLOCK; f < end; f++) whole &= sound[f % SHARED_RING][0] == n && sound[f % SHARED_RING][1] == ~n;
        atomic_thread_fence(memory_order_acquire);
        if (atomic_load(&s->reserved) <= end - BLOCK + SHARED_RING) fine &= whole;
    }
    /* another copy may have it by now, and then nothing of this counts */
    return fine || atomic_load(&s->owner) != owner || s->instance != instance || atomic_load(&s->state) != 2;
}

static DWORD WINAPI look(void* given)
{
    Storm* storm = given;
    wchar_t name[128];
    HANDLE memory = GetEnvironmentVariableW(L"DAWQOL_SHARED", name, 128) ? OpenFileMappingW(FILE_MAP_READ, FALSE, name) : NULL;
    const Shared* all = memory ? MapViewOfFile(memory, FILE_MAP_READ, 0, 0, sizeof(Shared)) : NULL;
    for (uint32_t i = 0; all && !atomic_load(&storm->stop); i = (i + 1) % SHARED_SLOTS) {
        if (!fits(&all->slots[i], all->rings[i])) atomic_fetch_add(&storm->torn, 1);
        atomic_fetch_add(&storm->looks, 1);
    }
    if (all) UnmapViewOfFile(all);
    if (memory) CloseHandle(memory);
    return 0;
}

/* said: blocks, wrong, times switched off and on, looks, torn */
__declspec(dllexport) void storm(Steinberg_Vst_IComponent** comps, int count, int ms, uint64_t* said)
{
    Storm* storm = HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, sizeof *storm);
    HANDLE threads[MOST + 2];
    storm->count = count < MOST ? count : MOST;
    for (int i = 0; i < storm->count; i++) { storm->sounds[i].storm = storm; storm->sounds[i].comp = comps[i]; }
    for (int i = 0; i < storm->count; i++) threads[i] = CreateThread(NULL, 0, play, &storm->sounds[i], 0, NULL);
    threads[storm->count] = CreateThread(NULL, 0, name_them, storm, 0, NULL);
    threads[storm->count + 1] = CreateThread(NULL, 0, look, storm, 0, NULL);
    uint64_t switches = 0;
    for (const uint64_t end = GetTickCount64() + (uint64_t)ms; GetTickCount64() < end; switches++) {
        Steinberg_Vst_IComponent* comp = comps[switches % (uint64_t)storm->count];
        Steinberg_Vst_IAudioProcessor* proc = face(comp, Steinberg_Vst_IAudioProcessor_iid);
        struct Steinberg_Vst_ProcessSetup setup = { .maxSamplesPerBlock = BLOCK, .sampleRate = switches / 7 % 2 ? 44100 : 48000 };
        proc->lpVtbl->setupProcessing(proc, &setup);
        comp->lpVtbl->setActive(comp, 1);
        proc->lpVtbl->setProcessing(proc, switches % 3 != 0);
        comp->lpVtbl->setActive(comp, 0);
        if (switches % 5 == 0) { comp->lpVtbl->terminate(comp); comp->lpVtbl->initialize(comp, NULL); }
    }
    atomic_store(&storm->stop, 1);
    WaitForMultipleObjects((DWORD)storm->count + 2, threads, TRUE, INFINITE);
    for (int i = 0; i < storm->count + 2; i++) CloseHandle(threads[i]);
    said[0] = storm->blocks; said[1] = storm->wrong; said[2] = switches; said[3] = storm->looks; said[4] = storm->torn;
    HeapFree(GetProcessHeap(), 0, storm);
}
