/* What the .c files of dqm share. */
#ifndef DQM_INSIDE_H
#define DQM_INSIDE_H

#include <malloc.h>
#include <math.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#ifdef DQM_CHECKED              /* the tests' library has a wall on both sides of all its memory (in capture_win.c) */
void *walled(size_t size, bool clear);
void *walled_again(void *, size_t size);
void walled_free(void *);
#define malloc(size) walled(size, false)
#define calloc(count, size) walled((count) * (size), true)
#define realloc(at, size) walled_again(at, size)
#define free(at) walled_free(at)
#endif

#include "dqm.h"
#include "third_party/kissfft/kiss_fftr.h"
#include "settings.h"           /* the meters (M_VU, ..., METERS) and the options, from api/meters.json */

enum {
#define PLACE(name, key, least, most, normal) O_##name,
    DQM_OPTIONS(PLACE)
#undef PLACE
    OPTIONS
};
#define OPTION(d, name) ((d)->options[O_##name])

#define PI 3.14159265358979323846
#define NOTHING (-INFINITY)     /* a level that isn't there yet */

/* The numbers that dqm_frame gives, and what each one is before there's any sound. Their order is the struct's. */
#define DQM_NUMBERS(X) \
    X(rate, 0) X(channels, 0) X(worked_seconds, 0) \
    X(momentary, NOTHING) X(shortterm, NOTHING) X(integrated, NOTHING) X(lra, NOTHING) X(lra_ready, 0) \
    X(max_momentary, NOTHING) X(max_shortterm, NOTHING) X(true_peak, NOTHING) X(max_true_peak, NOTHING) X(plr, NOTHING) X(psr, NOTHING) \
    X(peak_l, NOTHING) X(peak_r, NOTHING) X(held_l, NOTHING) X(held_r, NOTHING) \
    X(rms_fast_l, NOTHING) X(rms_fast_r, NOTHING) X(rms_slow_l, NOTHING) X(rms_slow_r, NOTHING) X(vu, NOTHING) X(vu_peak, NOTHING) \
    X(correlation, 0) X(correlation_low, 0) X(correlation_mid, 0) X(correlation_high, 0) \
    X(width_low, 0) X(width_mid, 0) X(width_high, 0) X(balance_low, 0) X(balance_mid, 0) X(balance_high, 0) \
    X(pitch_hz, 0) X(pitch_sure, 0) X(playing, 0) X(playback_seconds, 0) X(silent_seconds, 0) X(gaps, 0) X(overruns, 0) \
    X(lights, 0) X(clips, 0) X(clip_peak, NOTHING) X(clip_at, -1) X(peak_at, -1) X(phase_at, -1) X(bass_at, -1) X(dc_at, -1) \
    X(bass_loss, 0) X(dc, NOTHING) X(playback_began, 0) \
    X(key, -1) X(key_sure, 0) X(note_hz, 0)

typedef struct {
#define FIELD(name, start) double name;
    DQM_NUMBERS(FIELD)
#undef FIELD
} Numbers;

/* The same for dqm_heard */
#define DQM_HEARING(X) \
    X(step, 0) X(error, 0) X(sessions, 0) X(muted, 0) X(volume, 1) X(rate, 0) X(their_peak, 0) X(our_peak, 0) X(service, 1) X(source, 0) X(plugin, 0)

typedef struct {
#define FIELD(name, start) double name;
    DQM_HEARING(FIELD)
#undef FIELD
} Hearing;
#define START(name, start) start,
#define HEARS_NOTHING ((Hearing){DQM_HEARING(START)})

enum {
    RING = 1 << 19,             /* frames between the thread that pushes and the one that draws: 10.9 s at 48 kHz */
    MARKS = 1 << 12,
    PAST = 1 << 17,             /* frames that stay for the meters: 683 ms at 192 kHz */
    TICKS = 2048,               /* hundredths of a second that are remembered: the 3 s of short-term, and 17 s that may turn out to belong to the song */
    CLASSES = 1000,
    HISTORY = 1 << 13,          /* tenths of a second of the loudness's past: 13 minutes */
    VIEWS = 64,
    SIZES = 18,                 /* Fourier transforms of up to 2^17 */
    COLUMNS = 1 << 14,          /* of the waveform's past, as many as the widest view has */
    LOWS = 1 << 15,             /* of the wave below 2 kHz: 683 ms */
    TAPS = 3072,                /* of the filter that makes it, at the highest rate */
    KEYS = 1 << 14,             /* samples that Audio Monitor's key is looked for in: 1.37 s at 12 kHz */
    HELD = 30,                  /* tenths of a second that Audio Monitor's freeze holds */
};

typedef struct {                /* what holds in the ring from this frame on */
    uint64_t at;
    int64_t time;
    int rate, channels, gap;
    int plays;                  /* what the DAW says: 1 it plays, 0 it doesn't, -1 nothing */
    bool held;                  /* it has only just exported */
    bool plugin;                /* it's the plugin's sound */
} Mark;

typedef float Four __attribute__((vector_size(16)));

typedef struct {
    int phases;                 /* what one sample becomes for the true peak: 4, 2 or 1, by the rate */
    float half[24];             /* what's halfway between two samples, for 2 */
    float top[2], vu_top;       /* the highest in this tick */
    float peaks[TICKS], vu_peaks[TICKS];        /* and in the ones before */
    double bar[2], held[2];     /* dB */
    int stays[2];               /* ticks for which held stays where it is */
    double squares[2][2], keep[2];              /* RMS: each side, fast and slow */
    double needle[2][2], swing[5], scale;       /* the VU's: b0, b1, b2, a1, a2, and what makes a sine read its peak */
    double at[2];               /* where they are. The second one is only for the louder of L and R */
    uint32_t silent;            /* ticks in a row that nobody could hear */
} Peaks;

typedef struct {                /* how often each level was there, in steps of 0.1 LU from -70 LUFS up. A whole day needs no more room */
    uint32_t count[CLASSES];
    double energy[CLASSES];
} Levels;

typedef struct {
    double shelf[5], pass[5];   /* the K-weighting: b0, b1, b2, a1, a2 of its two filters */
    double state[2][4], sum[2];
    double ticks[TICKS];        /* the energy of each */
    uint32_t since, counted;    /* the one that integrated, LRA and the maxima begin with, and up to where they've been counted */
    Levels blocks, shorts;
    bool whole;                 /* a file: all of it counts, whatever is quiet in it */
    bool playing, ended;        /* ended: its numbers stay, whatever comes until the next one */
    uint32_t loud, quiet;       /* how many in a row were above PLAYS by now, or weren't */
    uint32_t heard, first;      /* how many were since the last pause that ends a playback, and the first one of them */
    uint32_t began, last;       /* the playback's first one, and the last loud one */
    int plays;                  /* as a Mark has it */
    bool held;                  /* that, too */
    bool stopped;               /* the DAW wasn't playing when it was last heard of, and no playback has begun past it */
} Loudness;

enum { BLACKMAN, HANN, SLOPE, RAMP, SHAPES };   /* the last two are Blackman-Harris's rise, and itself times how far the middle is */

typedef struct {                /* one size of Fourier transform. They're made when somebody needs them, and stay */
    kiss_fftr_cfg plan;
    kiss_fft_cfg both;          /* for left and right at once */
    float *windows[SHAPES];
    double sums[SHAPES], squares[SHAPES];
} Fourier;

typedef struct { int kind; double low, high; } Axis;    /* 0 log, 1 linear, 2 mel, 3 Bark, as the option has them */

typedef struct {                /* where the lines of a spectrum are on an axis */
    Axis axis;
    int pixels, size, rate;     /* what it was made for */
    float *edges;               /* the line, with its fraction, at the edge of each px */
} Map;

typedef struct {                /* a spectrum that has a past. All of it is power: a sine reads the square of its peak */
    int size, shape, channel;
    int lines;                  /* how many of them it works out */
    float *now, *peak, *stays;  /* each line: after its rise and fall, the peak line's, and the seconds for which that stays */
    float *shown[3];            /* those two as they're drawn, smoothed and tilted, and what's held */
    uint64_t at;                /* when it was made */
    float *sums;                /* Audio Monitor's freeze: each tenth of a second's lines, by the seconds that each transform stands for */
    float weights[HELD];        /* and those seconds */
    uint64_t tenth;             /* the tenth of a second of the last one, since the rate began */
    float *held;                /* their average when it froze */
    bool frozen;
    double looks[2];            /* the smoothing and tilt that its shown[2] has */
} Spectrum;

typedef struct {                /* a line of the spectrogram */
    float octaves;              /* from 1 kHz */
    int set, part;              /* its colours: this set, and how much of the next one, up to 256 */
} Row;

typedef struct {
    int meter, width, height;   /* no width: there's no view under this number */
    double *curves[3];          /* the Spectrum's third: what Audio Monitor's freeze holds */
    int points[3];
    Map maps[2];

    uint32_t *picture;          /* somebody else's memory */
    int stride;                 /* bytes */
    int head;                   /* the newest column of a picture that's written round and round, or its newest row */
    bool down;                  /* a spectrogram whose time runs down */
    uint8_t *levels;            /* its columns, from the lowest line up, so that new colours can show on all of them */
    Row *rows;
    float *energy;              /* what the sharper modes add up: a column, or in full focus some around the newest */
    int span;                   /* how many columns that has */
    uint64_t columns;           /* how many there were */
    float *planes;              /* the stereo picture: how much each px is lit, in up to three clouds */
} View;

typedef struct {                /* splits a sound into low, mid and high (Linkwitz-Riley, 24 dB for each octave) */
    double low, high, rate;     /* what it was made for */
    double filters[4][5];       /* below and above both crossings */
} Bands;

typedef struct {                /* one column of the waveform. Two lanes when both channels show, else one */
    float low[2], high[2], bands[2][3];
    int lanes;
} Column;

typedef struct {
    Column *past, now;          /* a ring */
    uint64_t count;             /* how many there were */
    Bands bands;
    double state[2][8][2];      /* for each lane */
    float last[2];              /* the sample before, so that the columns join */
    int mode;                   /* the colours that the pictures have */
} Waveform;

typedef struct {
    int step, half, taps, size; /* frames for a sample of `low`, so that it has about 48000 a second at every rate; the filter's; and in how many of them a pitch is looked for */
    float pass[TAPS];           /* the filter. It's as long before its middle as after it, so nothing moves */
    float low[2 * LOWS];        /* the wave below 2 kHz, everything twice */
    uint64_t made;              /* how many samples of it there are */
    bool still;                 /* the wave has a pitch, so it can stand still */
    double start, from, span;   /* the frame that such a picture begins with (else NAN), the one that this picture begins with, and its frames */
} Scope;

typedef struct {
    double sums[3], bands[3][3];        /* left², right² and left × right, averaged: of all, and of low, mid and high */
    Bands cut;
    double state[2][8][2];      /* for each side */
    int planes;                 /* the clouds there are: one, or one for each band */
    float top;                  /* the loudest point of late */
    float lit;                  /* what a point that's fully lit has in the planes by now. It grows, and so all that's there fades */
} Stereo;

/* Audio Monitor's mix lights, of one playback: what lit up since `since`, and when. Ticks are dqm's */
enum { L_CLIPPING, L_PEAK, L_PHASE, L_BASS, L_DC, LIGHTS };
enum { DC_TICKS = 200 };        /* of the mean that DC offset is */

typedef struct {                /* what one tick had */
    uint16_t clips;             /* occasions that began in it */
    uint8_t over;               /* 1 its true peak was above -1 dBTP, 2 above -2 */
    float top;                  /* the highest sample over full scale */
} Moment;

typedef struct {                /* what the lights say */
    int lit;                    /* 1 << each that's on */
    uint32_t at[LIGHTS];        /* the tick it came on with */
    int clips;
    float top;
    double loss, dc;            /* dB that the lows lose in mono at worst, and the largest mean of 2 s as a size */
} Lit;

typedef struct {
    uint32_t began, since;      /* the playback's first tick, and what's older than this one doesn't count */
    Lit now, kept;              /* kept: the playback has ended, and its lights stay as they were until the next one */
    bool ended;
    Moment moments[TICKS];      /* of the last ones, so that a playback that turns out to have begun earlier gets what was there */
    int hot;                    /* frames that the last occasion of clipping still goes on for */
    float last[2];              /* the plugin's last sample on each side */
    int same[2];                /* and how many in a row were that one, near full scale */
    bool over[2];               /* above -1 and -2 dBTP, since `since` */
    uint32_t first[2];          /* the first ticks that were */
    Bands low;                  /* below 120 Hz, 24 dB an octave */
    double state[2][2][2];      /* each side's two filters */
    double sums[8];             /* of this tick: left², right², left × right, the same of the lows, left and right */
    double alike[2][3];         /* left², right² and left × right over 600 ms: of all, and of the lows */
    double energy[2];           /* of the lows and of all, over 3 s */
    double means[DC_TICKS][2], mean[2];           /* left and right of each tick, and of the last 2 s */
    uint32_t runs[3];           /* ticks in a row that were out of phase, wide in the lows, offset */
} Lights;

/* Audio Monitor's key: the mono sum below 5 kHz, a sample of it every `step` frames, about 12000 a second at every rate */
typedef struct {
    bool on;                    /* it listens */
    int step, left;             /* frames for a sample, and until the next one */
    Bands pass;                 /* 5 kHz, twice */
    double state[2][2];
    float ring[KEYS];
    uint32_t made;              /* samples so far */
    uint32_t next;              /* the tick of the next look */
    double chroma[12];          /* each pitch class from C up, as it fades */
    int heard;                  /* looks that added to it */
} Key;

typedef struct { void *at; size_t size; } Room;         /* memory that grows when more of it is needed */

typedef struct {                /* which copy of the plugin is followed. No owner: none */
    char memory[256];           /* the name of its memory */
    uint64_t owner, instance;   /* its program and its number in there, and when it took its place */
} Plugin;

struct dqm {
    double options[OPTIONS];
    Numbers out;
    View views[VIEWS];
    int showing[METERS];        /* how many views of each there are */

    float ring[RING][2];
    Mark marks[MARKS];
    _Atomic uint64_t written, read;
    _Atomic uint32_t marked, taken, gaps, overruns;

    int rate, channels;
    int64_t since;              /* the clock: when a frame was, and how many were worked through from that one on */
    uint64_t done;
    _Atomic int64_t asked;      /* when the listening thread last had handed over all there was */
    int64_t looked;             /* up to when the last dqm_frame worked */
    bool waiting;               /* nothing comes any more, so it's silence that goes by */
    uint64_t worked;            /* frames since this rate began */
    double earlier;             /* seconds before that */
    int tick, filled;           /* frames in a tick, a hundredth of a second, and in the one that's being made */
    uint32_t ticks;             /* how many there were */
    float past[2][2 * PAST];    /* both sides, everything twice, so that the last ones always lie in one piece */

    Peaks peaks;
    Loudness loudness;
    Lights lights;
    Key key;
    float history[2][HISTORY];  /* short-term and momentary, LUFS, every tenth of a second */
    Fourier fouriers[SIZES];
    kiss_fft_cpx *lines;        /* what the last transform gave, and what went into it */
    float *windowed;
    kiss_fft_cpx *pairs[4];     /* the same for both sides at once: up to three results, and what went in */
    uint32_t colours[METERS][4][256];   /* each picture's sets, premultiplied. Set 3 is the Waveform's gradient */
    Spectrum spectra[2];        /* the second one is finer, for sharper lows */
    Waveform waveform;
    Scope scope;
    Stereo stereo;
    Room mask, work;            /* for drawing */
    struct Ears *ears;          /* what it hears a program with, in capture_win.c. NULL: it doesn't */
    Plugin plugin;              /* what dqm_follow said last. It counts for the next dqm_hear, too */
    bool everything;            /* the same for dqm_everything */
    bool from_plugin;           /* what's worked through now is the plugin's sound */
};

static inline int64_t next(const dqm *d) {     /* when the next frame is, by dqm_now's clock */
    return d->since + llround((double)d->done * 1e9 / d->rate);
}

View *view(dqm *, int number);  /* NULL: there's none under it */

static inline const float *past(const dqm *d, int side, int frames) {   /* the last ones */
    return d->past[side] + ((d->worked - (uint64_t)frames) & (PAST - 1));
}

/* What a meter's file has: _fit is for a new rate, _work gets the sound, as many frames as there are but never more than a tick's,
   _tick comes after each tick, and _show writes the numbers before they go out. */
void peaks_new(dqm *);
void peaks_fit(dqm *);
void peaks_work(dqm *, int frames);
void peaks_tick(dqm *);
void peaks_show(dqm *);
void peaks_let_go(dqm *);
float peaks_highest(const dqm *, const float *of, int ticks);           /* of the last ones */

void loudness_fit(dqm *);
void loudness_work(dqm *, int frames);
void loudness_tick(dqm *);
void loudness_plays(dqm *, int plays, bool held);
bool loudness_reset(dqm *);             /* false: they're to be kept */

void lights_fit(dqm *);
void lights_work(dqm *, int frames);
void lights_tick(dqm *);
void lights_begin(dqm *, uint32_t tick);        /* a playback, from that tick on */
void lights_reset(dqm *);

void key_fit(dqm *);            /* Audio Monitor's key and note, only while there's a Spectrum view and spectrum.key is 1 */
void key_work(dqm *, int frames);
void key_tick(dqm *);
void key_show(dqm *);           /* also when they aren't wanted: then it forgets */

void loudness_curves(dqm *, View *);

/* Fourier transforms of the last sound. `size` is a power of 2 */
enum { LEFT, RIGHT, MID, SIDE };
const Fourier *fourier(dqm *, int size, int shape);                     /* NULL: no memory */
const kiss_fft_cpx *fourier_lines(dqm *, int size, int shape, int channel);     /* size / 2 + 1 of them */
/* Left and right in one transform, of the sound up to `ago` frames before now. Line k of the left side is (z[k] + z*[size - k]) / 2,
   of the right one (z[k] - z*[size - k]) / 2i. `place`, 0 to 2, is where the result stays */
const kiss_fft_cpx *fourier_both(dqm *, int size, int shape, int ago, int place);
void fourier_free(dqm *);
int fourier_size(const dqm *, int choice);                              /* of "21 ms", "43 ms", ... at this rate */

double axis_at(const Axis *, double hz);                                /* 0..1 */
double axis_hz(const Axis *, double at);
bool map_fit(Map *, Axis, int pixels, int size, int rate);              /* false: no memory */
float map_level(const Map *, const float *power, int pixel);            /* dB: the highest line in it, or what's between two */

static inline float octaves(float x) {          /* log2, ten times as fast as Windows', and right to 0.00001 */
    union { float f; uint32_t i; } bits = {x};
    float whole = (float)((int)(bits.i >> 23) - 127);
    bits.i = (bits.i & 0x7fffff) | 0x3f800000;
    float m = bits.f;
    return whole + (((((-3.4436006e-2f * m + 3.1821337e-1f) * m - 1.2315303f) * m + 2.5988452f) * m - 3.3241990f) * m + 3.1157899f) * (m - 1);
}
static inline float level(float power) { return 3.0102999566f * octaves(power + 1e-14f); }     /* dB, -140 at least */

static inline double filter(const double f[5], double state[2], double x) {     /* two poles, two zeros: b0, b1, b2, a1, a2 */
    double y = f[0] * x + state[0];
    state[0] = f[1] * x - f[3] * y + state[1];
    state[1] = f[2] * x - f[4] * y;
    return y;
}

void bands_fit(Bands *, double low, double high, double rate);
static inline void split(const Bands *b, double state[8][2], double x, float to[3]) {
    to[0] = (float)filter(b->filters[0], state[1], filter(b->filters[0], state[0], x));
    to[2] = (float)filter(b->filters[3], state[3], filter(b->filters[3], state[2], x));
    to[1] = (float)filter(b->filters[2], state[7], filter(b->filters[2], state[6], filter(b->filters[1], state[5], filter(b->filters[1], state[4], x))));
}

static inline uint32_t mix(uint32_t a, uint32_t b, uint32_t part) {     /* of two colours, part / 256 of the second */
    uint32_t odd = ((a & 0xff00ff) * (256 - part) + (b & 0xff00ff) * part) >> 8 & 0xff00ff;
    return odd | (((a >> 8 & 0xff00ff) * (256 - part) + (b >> 8 & 0xff00ff) * part) & 0xff00ff00);
}

/* Pictures that are written round and round, a column for each `hop` frames */
int hop(const dqm *, int speed);
static inline uint32_t *pixel(const View *v, int x, int y) { return (uint32_t *)((char *)v->picture + (ptrdiff_t)y * v->stride) + x; }

Axis spectrogram_axis(void);
bool spectrogram_view(dqm *, View *);           /* false: no memory */
void spectrogram_work(dqm *, int frames);
void spectrogram_paint(dqm *, View *);          /* all of it, anew */

Axis spectrum_axis(const dqm *);
void spectrum_show(dqm *);
void spectrum_curves(dqm *, View *);
void spectrum_forget(dqm *);

bool waveform_view(dqm *, View *);              /* false: no memory */
void waveform_fit(dqm *);
void waveform_work(dqm *, int frames);
void waveform_show(dqm *);
void waveform_paint(dqm *, View *);

bool stereo_view(View *);                       /* false: no memory */
void stereo_fit(dqm *);
void stereo_work(dqm *, int frames);
void stereo_tick(dqm *);
void stereo_show(dqm *);
void stereo_paint(dqm *, View *);

void scope_fit(dqm *);
void scope_show(dqm *);
double scope_pitch(dqm *, double *sure);        /* Hz of McLeod's pitch in the last 85 ms, whether the Scope is shown or not, and how clear it is. 0: none */
void scope_curves(dqm *, View *);

static inline float soft(float a, float b, float c, float d, float at) {        /* a soft curve through four values: what's between b and c */
    return b + .5f * at * (c - a + at * (2 * a - 5 * b + 4 * c - d + at * (3 * (b - c) + d - a)));
}

static inline double decibels(double size) { return size > 0 ? 20 * log10(size) : NOTHING; }

static inline float clean(float x) {    /* what's no number is silence, and nothing is louder than +60 dBFS */
    return x > -1000 ? (x < 1000 ? x : 1000) : (x <= -1000 ? -1000 : 0);
}

/* The plugin, read out of the memory that it shares */
enum { GONE, UNCALLED, RUNS, OFF, EXPORTS };    /* what a copy does: it isn't there, nobody calls it, it runs, it's switched off, its DAW exports */

typedef struct {                /* one copy, and how far it has been read. Times are in ns, by dqm_now's clock */
    uint64_t owner, instance;
    unsigned place;             /* its slot, or where to look first */
    bool met;                   /* the last look found it, so all that follows holds */
    int is;
    double rate;
    uint64_t read, seen;        /* handed over up to this frame, and there were so many at the last look */
    uint64_t base;              /* its clock: when this frame was */
    double zero;
    int64_t looked, until;      /* the last look, and the end of its last sound */
    int64_t begun, fast;        /* since when it runs, and when it last was faster than the clock. 0: it doesn't, and it isn't */
    uint64_t first, from;       /* how many frames there were at both */
    bool exports;               /* it did, by the DAW's word */
    uint64_t after;             /* what comes before this frame comes right after an export */
} Follow;

typedef struct {                /* what one look gives */
    const float (*pcm)[2];
    int frames, rate;           /* no rate: none that counts */
    int64_t time;               /* of the first frame */
    int is, plays;              /* the second one is what the DAW says: it does, it doesn't, or below 0 nothing */
    bool steady;                /* it's in step with the clock */
    int64_t until;
    bool held;                  /* it comes right after an export */
} Taken;

void shared_start(Follow *, uint64_t owner, uint64_t instance);
void shared_take(Follow *, const void *memory, int64_t now, float (*room)[2], Taken *);     /* room: for as many frames as a ring has */
double clock_when(uint64_t ticks, int64_t now);         /* in capture_win.c: a moment by the plugin's word, in ns. A minute ago, when that can't be */

#endif
