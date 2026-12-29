/* Songs on the disk: the same numbers as for what's playing, but of the whole file at once. WAV (RF64 and W64 too), AIFF, FLAC and MP3,
   told apart by what's in them. */
#include <stdio.h>

#include "inside.h"

#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Weverything"
#pragma clang attribute push(__attribute__((minsize)), apply_to = function)     /* half the size, and still a song in a moment */
#define DRWAV_API static
#define DRWAV_PRIVATE static
#define DRFLAC_API static
#define DRFLAC_PRIVATE static
#define DRMP3_API static
#define DRMP3_PRIVATE static
#define DR_WAV_IMPLEMENTATION
#define DR_FLAC_IMPLEMENTATION
#define DR_MP3_IMPLEMENTATION
#define DR_MP3_FLOAT_OUTPUT             /* or it would cut off what's louder than full scale */
#define DR_FLAC_NO_OGG
#include "third_party/dr_libs/dr_wav.h"
#include "third_party/dr_libs/dr_flac.h"
#include "third_party/dr_libs/dr_mp3.h"
#pragma clang attribute pop
#pragma clang diagnostic pop

enum { BLOCK = 4096 };

typedef struct {
    enum { NONE, WAV, FLAC, MP3 } kind;
    drwav wav;
    drflac *flac;
    drmp3 mp3;
    unsigned channels, rate;
} Song;

#ifdef _WIN32
static wchar_t *wide(const char *utf8) {        /* Windows' names. What isn't UTF-8 is a name that doesn't exist */
    wchar_t *name = malloc((strlen(utf8) + 1) * sizeof *name), *to = name;
    for (const unsigned char *at = (const unsigned char *)utf8; name && *at;) {
        uint32_t c = *at++;
        for (int more = c >= 0xf0 ? 3 : c >= 0xe0 ? 2 : c >= 0xc0 ? 1 : 0, left = more; left; left--) {
            if (left == more) c &= 0x3fu >> more;
            if ((*at & 0xc0) == 0x80) c = c << 6 | (*at++ & 0x3f);
        }
        if (c > 0xffff) *to++ = (wchar_t)(0xd800 + ((c - 0x10000) >> 10 & 0x3ff)), c = 0xdc00 + (c & 0x3ff);
        *to++ = (wchar_t)c;
    }
    if (name) *to = 0;
    return name;
}
#define NAME wchar_t
#define OPEN(what) what##_w
#define READ(name) _wfopen(name, L"rb")
#else
static char *wide(const char *utf8) { return strdup(utf8); }
#define NAME char
#define OPEN(what) what
#define READ(name) fopen(name, "rb")
#endif

static bool begins_as_mp3(const NAME *name) {   /* its reader finds a few of its blocks in quiet samples too, when an AIFF is broken */
    unsigned char first[3] = {0};
    FILE *file = READ(name);
    if (file) fread(first, 1, 3, file), fclose(file);
    return !memcmp(first, "ID3", 3) || (first[0] == 0xff && first[1] >= 0xe0);
}

static void open_song(Song *s, const char *utf8) {
    NAME *name = wide(utf8);
    if (!name) return;
    if (OPEN(drwav_init_file)(&s->wav, name, NULL)) s->kind = WAV, s->channels = s->wav.channels, s->rate = s->wav.sampleRate;
    else if ((s->flac = OPEN(drflac_open_file)(name, NULL))) s->kind = FLAC, s->channels = s->flac->channels, s->rate = s->flac->sampleRate;
    else if (begins_as_mp3(name) && OPEN(drmp3_init_file)(&s->mp3, name, NULL)) s->kind = MP3, s->channels = s->mp3.channels, s->rate = s->mp3.sampleRate;
    free(name);
}

static int read_song(Song *s, float *pcm) {
    return s->kind == WAV ? (int)drwav_read_pcm_frames_f32(&s->wav, BLOCK, pcm) : s->kind == FLAC ? (int)drflac_read_pcm_frames_f32(s->flac, BLOCK, pcm)
         : (int)drmp3_read_pcm_frames_f32(&s->mp3, BLOCK, pcm);
}

static void close_song(Song *s) {
    if (s->kind == WAV) drwav_uninit(&s->wav);
    if (s->kind == FLAC) drflac_close(s->flac);
    if (s->kind == MP3) drmp3_uninit(&s->mp3);
}

static bool hear(dqm *d, const float *pcm, int frames, const Song *s, uint64_t *heard, Numbers *numbers) {
    if (dqm_push(d, pcm, frames, (int)s->channels, (int)s->rate, (int64_t)((double)*heard * 1e9 / s->rate), 0) != frames) return false;
    *heard += (uint64_t)frames;
    return dqm_frame(d, INT64_MAX / 2, numbers, sizeof *numbers) == 0;
}

int dqm_file(const char *utf8, const volatile int *stop, void *numbers, int bytes) {
    if (bytes != (int)sizeof(Numbers)) return -1;
    Song *s = calloc(1, sizeof *s);
    float *pcm = malloc(BLOCK * 2 * sizeof *pcm);
    dqm *d = dqm_new();
    Numbers now;
    uint64_t heard = 0;
    int result = -1;
    if (s && pcm && d) open_song(s, utf8);
    if (s && s->kind && s->channels <= 2) {     /* more of them would need to know where each one stands */
        d->loudness.whole = true;
        result = 0;
        while (!result) {
            int frames = read_song(s, pcm);
            if (stop && *stop) result = 1;
            else if (frames <= 0) break;
            else if (!hear(d, pcm, frames, s, &heard, &now)) result = -1;
        }
        if (!heard && !result) result = -1;
    }
    if (!result) {
        double seconds = (double)heard / s->rate, integrated = now.integrated;
        for (uint64_t end = heard + s->rate * 3 / 2; heard < end && !result;)           /* the range takes in the last 3 s with it, as Tech 3342 says */
            if (!hear(d, NULL, end - heard < BLOCK ? (int)(end - heard) : BLOCK, s, &heard, &now)) result = -1;
        now.integrated = integrated;
        now.plr = isfinite(integrated) && isfinite(now.max_true_peak) ? now.max_true_peak - integrated : NOTHING;
        now.worked_seconds = now.playback_seconds = seconds;
        memcpy(numbers, &now, sizeof now);
    }
    if (s) close_song(s);
    free(s);
    free(pcm);
    dqm_free(d);
    return result;
}
