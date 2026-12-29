/* Audio Monitor's key and loudest note: the Spectrum's readout "Key and note". It works only while a Spectrum view is there and
   spectrum.key is 1, and forgets all it heard when it stops.

   The key: once a second, the last 1.37 s of the mono sum below 5 kHz (about 12000 samples a second at every rate) goes through one
   transform. Each of its peaks from 50 Hz to 5 kHz within 60 dB of the highest, and 15 dB above the 65 lines around it (in dB, on
   average), adds the square root of its size to its pitch class, and the classes fade with τ = 20 s of sound. Noise has peaks too, and
   more of them in the wider semitones at the top of each octave, which looked like D minor in pink noise: it hardly ever stands out so far. The key is the one of the 24 whose profile fits them best by Pearson's r, after EDMA's
   profiles (Faraldo, Gómez, Jordà and Herrera, "Key Estimation in Electronic Dance Music", 2016). It's as sure as it beats the second
   best by, and until 8 s of sound have added and that's at least 0.03, it's still listening.

   The note: the Scope's pitch when that's clear and the Spectrum has sound there, else the Spectrum's highest line, between two lines
   on a parabola. The second rule is for chords: C-E-G repeats at C2, which nobody plays. */
#include "inside.h"

#define CUT 5000.0              /* Hz: what's above goes before the samples are taken */
#define LOWEST 50.0             /* Hz: the peaks that count */
#define HIGHEST 5000.0
#define DEPTH 60.0              /* dB under the highest peak */
#define WIDE 32                 /* lines on each side that a peak must stand out from */
#define STANDS 15.0             /* dB above their average in dB. Noise does that once in 50 million lines */
#define FADE 20.0               /* s of sound */
#define LOUD -50.0              /* LUFS momentary: a quieter second adds nothing */
#define FIRST 8                 /* seconds of sound before there's a key */
#define SURE .03
#define CLEAR .8                /* the Scope's pitch counts from this clarity on */
#define NOTE_LOW 30.0           /* Hz */
#define QUIET -60.0             /* dBFS: with nothing above it there's no note */
#define THERE 20.0              /* dB: the Scope's pitch counts when the Spectrum has it within this of its highest line */

static const double MAJOR[12] = {1.00, .29, .50, .40, .60, .56, .32, .80, .31, .45, .42, .39};       /* EDMA's, from the tonic up */
static const double MINOR[12] = {1.00, .31, .44, .58, .33, .49, .29, .78, .43, .29, .53, .32};

static void forget(Key *k) {    /* all it heard, not how it hears */
    memset(k->ring, 0, sizeof k->ring);
    memset(k->state, 0, sizeof k->state);
    memset(k->chroma, 0, sizeof k->chroma);
    k->on = false;
    k->left = k->step;
    k->made = k->next = 0;
    k->heard = 0;
}

void key_fit(dqm *d) {
    Key *k = &d->key;
    k->step = (int)fmax(1, lround(d->rate / 12000.));
    bands_fit(&k->pass, CUT, CUT, d->rate);
    forget(k);
    d->out.key = -1, d->out.key_sure = 0;
}

void key_work(dqm *d, int frames) {
    Key *k = &d->key;
    if (!k->on) k->on = true, k->next = d->ticks + 100;      /* the first look when there's a second of it */
    const float *left = past(d, 0, frames), *right = past(d, 1, frames);
    for (int i = 0; i < frames; i++) {
        double x = filter(k->pass.filters[0], k->state[1], filter(k->pass.filters[0], k->state[0], .5 * ((double)left[i] + right[i])));
        if (--k->left > 0) continue;
        k->left = k->step;
        k->ring[k->made++ % KEYS] = (float)x;
    }
}

static double fits(const double chroma[12], const double profile[12], int tonic) {      /* Pearson's r, the profile's first class on the tonic */
    double c = 0, p = 0, both = 0, cc = 0, pp = 0;
    for (int i = 0; i < 12; i++) c += chroma[i] / 12, p += profile[i] / 12;
    for (int i = 0; i < 12; i++) {
        double x = chroma[(i + tonic) % 12] - c, y = profile[i] - p;
        both += x * y, cc += x * x, pp += y * y;
    }
    return cc > 0 ? both / sqrt(cc * pp) : 0;
}

void key_tick(dqm *d) {
    Key *k = &d->key;
    if (d->ticks < k->next) return;
    k->next = d->ticks + 100;
    const Fourier *f = fourier(d, KEYS, HANN);
    if (!f) return;
    float *x = d->windowed;
    for (int i = 0; i < KEYS; i++) x[i] = k->ring[(k->made + (uint32_t)i) % KEYS] * f->windows[HANN][i];
    kiss_fftr(f->plan, x, d->lines);
    double hz = (double)d->rate / k->step / KEYS, added[12] = {0}, all = 0;     /* of one line */
    int low = (int)ceil(LOWEST / hz), high = (int)fmin(HIGHEST / hz, KEYS / 2 - 1 - WIDE);
    for (int i = low - WIDE; i <= high + WIDE + 1; i++) x[i] = .5f * logf(d->lines[i].r * d->lines[i].r + d->lines[i].i * d->lines[i].i + 1e-30f);
    float top = x[low];         /* now the logarithm of each size, and of the highest */
    for (int i = low; i <= high; i++) top = fmaxf(top, x[i]);
    double around = 0, deep = top - DEPTH * log(10.) / 20, stands = STANDS * log(10.) / 20;
    for (int i = low - WIDE; i <= low + WIDE; i++) around += x[i];
    for (int i = low; i <= high; around += x[i + WIDE + 1] - x[i - WIDE], i++) {
        if (x[i] < deep || x[i] <= x[i - 1] || x[i] <= x[i + 1] || x[i] - around / (2 * WIDE + 1) < stands) continue;
        double a = x[i - 1], b = x[i], c = x[i + 1], bend = a - 2 * b + c, size = exp(.5 * b);
        double at = (i + (bend < 0 ? .5 * (a - c) / bend : 0)) * hz;
        int note = (int)lround(69 + 12 * log2(at / 440)) % 12;
        added[(note + 12) % 12] += size;
        all += size;
    }
    if (all > 0 && d->out.momentary > LOUD) {
        for (int i = 0; i < 12; i++) k->chroma[i] = k->chroma[i] * exp(-1 / FADE) + added[i];
        k->heard++;
    }
    double best = -2, second = -2;
    int which = -1;
    for (int tonic = 0; tonic < 12; tonic++) {
        for (int minor = 0; minor < 2; minor++) {
            double r = fits(k->chroma, minor ? MINOR : MAJOR, tonic);
            if (r > best) second = best, best = r, which = 12 * minor + tonic;
            else if (r > second) second = r;
        }
    }
    d->out.key_sure = k->heard ? best - second : 0;
    d->out.key = k->heard >= FIRST && d->out.key_sure >= SURE ? which : -1;
}

static double at(const Spectrum *s, double line) {      /* how loud the Spectrum is at a line, or between two */
    int i = (int)line;
    return i >= 0 && i < s->size / 2 ? level(fmax(s->now[i], s->now[i + 1])) : -140;
}

static double loudest(const dqm *d, double *top) {      /* the Spectrum's highest line from 30 Hz to 5 kHz, in Hz, and how loud it is */
    const Spectrum *s = &d->spectra[0];
    *top = -140;
    if (!s->size || !s->now) return 0;
    double hz = (double)d->rate / s->size;
    int low = (int)fmax(1, ceil(NOTE_LOW / hz)), high = (int)fmin(HIGHEST / hz, s->size / 2 - 1), best = low;
    for (int i = low; i <= high; i++) if (s->now[i] > s->now[best]) best = i;
    double a = level(s->now[best - 1]), b = level(s->now[best]), c = level(s->now[best + 1]), bend = a - 2 * b + c;
    *top = b;
    return (best + (bend < 0 ? .5 * (a - c) / bend : 0)) * hz;
}

void key_show(dqm *d) {
    if (!d->showing[M_SPECTRUM] || !OPTION(d, SPECTRUM_KEY)) {
        if (d->key.on) forget(&d->key);
        d->out.key = -1, d->out.key_sure = d->out.note_hz = 0;
        return;
    }
    double top, hz = loudest(d, &top), sure = d->out.pitch_sure, pitch = d->out.pitch_hz;    /* the Scope's, when it's shown */
    if (top <= QUIET) {
        d->out.note_hz = 0;
        return;
    }
    if (!d->showing[M_SCOPE]) pitch = scope_pitch(d, &sure);
    const Spectrum *s = &d->spectra[0];
    bool there = pitch > 0 && at(s, pitch * s->size / d->rate) >= top - THERE;
    d->out.note_hz = sure >= CLEAR && there ? pitch : hz;
}
