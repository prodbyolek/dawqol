/* The spectrum: how loud each frequency is, how that rises and falls, and a line for its peaks. And Audio Monitor's freeze: the last 3 s
   held, a true average of them (each tenth of a second is a sum, never an exponential one), drawn with the view's axis, smoothing and tilt
   as they are now. A new rate or another Detail lets go of it, a new playback doesn't. */
#include "inside.h"

#define STAYS 1.5f              /* s for the peak line, which then falls by FALLS dB in a second */
#define FALLS 12
#define SHARP 250.0             /* Hz: below, a window that's four times as long can take over. They share the octave around it */

Axis spectrum_axis(const dqm *d) {
    return (Axis){(int)OPTION(d, SPECTRUM_AXIS), OPTION(d, SPECTRUM_LOW), OPTION(d, SPECTRUM_HIGH)};
}

static void forget(Spectrum *s) {
    free(s->now);
    free(s->peak);
    free(s->stays);
    free(s->shown[0]);
    free(s->shown[1]);
    free(s->shown[2]);
    free(s->sums);
    free(s->held);
    *s = (Spectrum){0};
}

void spectrum_forget(dqm *d) {
    forget(&d->spectra[0]);
    forget(&d->spectra[1]);
}

/* 1/n octave: each line becomes the mean of what's around it, at least itself. Then the tilt, in dB for each octave from 1 kHz on */
static void smooth(const dqm *d, const float *from, float *to, int lines, double hz) {
    int choice = (int)OPTION(d, SPECTRUM_SMOOTHING);
    double part = choice ? 1 / (choice == 1 ? 48. : choice == 2 ? 24. : choice == 3 ? 12. : 6.) : 0, wide = exp2(part) - exp2(-part);
    double tilt = OPTION(d, SPECTRUM_TILT) / (10 * log10(2)), below = 0, under = 0;    /* sums of all before `low` and before `high` */
    int low = 0, high = 0;
    for (int i = 0; i < lines; i++) {
        double width = fmax(1, i * wide), a = i + .5 - width / 2, b = fmin(i + .5 + width / 2, lines);
        while (low + 1 <= (int)a) below += from[low++];
        while (high + 1 <= (int)b) under += from[high++];
        double sum = under + (high < lines ? (b - high) * from[high] : 0) - below - (a - low) * from[low];
        to[i] = (float)(fmax(sum, 0) / (b - a) * (tilt == 0 ? 1 : pow(fmax(i, .5) * hz / 1000, tilt)));
    }
}

/* Brings one of the two up to now. `lines` of it are enough */
static bool listen(dqm *d, Spectrum *s, int size, int lines) {
    int shape = (int)OPTION(d, SPECTRUM_SHAPE), channel = (int)OPTION(d, SPECTRUM_CHANNEL);
    if (s->size != size) {
        forget(s);
        size_t room = (size_t)size / 2 + 1;
        s->now = calloc(room, sizeof(float)), s->peak = calloc(room, sizeof(float)), s->stays = calloc(room, sizeof(float));
        s->shown[0] = calloc(room, sizeof(float)), s->shown[1] = calloc(room, sizeof(float)), s->shown[2] = calloc(room, sizeof(float));
        s->sums = calloc((size_t)HELD * (size_t)lines, sizeof(float)), s->held = calloc(room, sizeof(float));
        if (!s->now || !s->peak || !s->stays || !s->shown[0] || !s->shown[1] || !s->shown[2] || !s->sums || !s->held) {
            forget(s);
            return false;
        }
        s->size = size;
        s->lines = lines;
        s->channel = -1;
    }
    bool anew = s->channel != channel;          /* what another channel did has nothing to do with this one */
    if (anew) for (int i = 0; i < lines; i++) s->now[i] = s->peak[i] = s->stays[i] = 0;
    else if (s->shape == shape && d->worked - s->at < (uint64_t)size / 32) return true;    /* a long window hardly changes in one picture */
    const kiss_fft_cpx *x = fourier_lines(d, size, shape, channel);
    if (!x) return false;
    double seconds = (double)(d->worked - s->at) / d->rate, attack = OPTION(d, SPECTRUM_ATTACK) / 1000, release = OPTION(d, SPECTRUM_RELEASE) / 1000;
    double sum = fourier(d, size, shape)->sums[shape];
    float scale = (float)(4 / (sum * sum)), up = attack > 0 && !anew ? (float)-expm1(-seconds / attack) : 1, down = (float)-expm1(-seconds / release);
    float falls = (float)pow(10, -FALLS * seconds / 10), stands = (float)fmin(seconds, .1);    /* what a transform stands for in the freeze's sums */
    uint64_t tenth = d->worked * 10 / (uint64_t)d->rate;
    if (anew || tenth - s->tenth >= HELD) memset(s->sums, 0, (size_t)HELD * (size_t)lines * sizeof(float)), memset(s->weights, 0, sizeof s->weights);
    else for (uint64_t gone = s->tenth + 1; gone <= tenth; gone++) {
        memset(s->sums + gone % HELD * (size_t)lines, 0, (size_t)lines * sizeof(float));
        s->weights[gone % HELD] = 0;
    }
    float *into = s->sums + tenth % HELD * (size_t)lines;
    s->weights[tenth % HELD] += stands;
    s->tenth = tenth;
    for (int i = 0; i < lines; i++) {
        float power = (x[i].r * x[i].r + x[i].i * x[i].i) * scale, off = power - s->now[i];
        s->now[i] += off * (off > 0 ? up : down);
        into[i] += power * stands;
    }
    smooth(d, s->now, s->shown[0], lines, (double)d->rate / size);
    for (int i = 0; i < lines; i++) {
        if (s->shown[0][i] >= s->peak[i]) s->peak[i] = s->shown[0][i], s->stays[i] = STAYS;
        else if (s->stays[i] > 0) s->stays[i] -= (float)seconds;
        else s->peak[i] = fmaxf(s->peak[i] * falls, s->shown[0][i]);
    }
    memcpy(s->shown[1], s->peak, (size_t)lines * sizeof(float));
    s->shape = shape;
    s->channel = channel;
    s->at = d->worked;
    return true;
}

static void look(const dqm *d, Spectrum *s) {           /* what's held, as it's drawn now */
    double smoothing = OPTION(d, SPECTRUM_SMOOTHING), tilt = OPTION(d, SPECTRUM_TILT);
    if (!s->frozen || (s->looks[0] == smoothing && s->looks[1] == tilt)) return;
    smooth(d, s->held, s->shown[2], s->lines, (double)d->rate / s->size);
    s->looks[0] = smoothing, s->looks[1] = tilt;
}

void spectrum_show(dqm *d) {
    int size = fourier_size(d, (int)OPTION(d, SPECTRUM_WINDOW)), fine = size > PAST / 4 ? PAST : 4 * size;
    listen(d, &d->spectra[0], size, size / 2 + 1);
    if (OPTION(d, SPECTRUM_LOWS)) listen(d, &d->spectra[1], fine, (int)fmin(3 * SHARP * fine / d->rate, fine / 2 + 1));
    look(d, &d->spectra[0]);
    look(d, &d->spectra[1]);
}

int dqm_freeze(dqm *d, int on) {
    if (!d->showing[M_SPECTRUM]) return -1;
    for (int k = 0; k < 2; k++) {
        Spectrum *s = &d->spectra[k];
        double seconds = 0;
        s->frozen = false;
        for (int tenth = 0; tenth < HELD; tenth++) seconds += s->weights[tenth];
        if (!on || !s->sums || seconds <= 0) continue;
        for (int i = 0; i < s->lines; i++) {
            double sum = 0;
            for (int tenth = 0; tenth < HELD; tenth++) sum += s->sums[tenth * (size_t)s->lines + i];
            s->held[i] = (float)(sum / seconds);
        }
        s->frozen = true;
        s->looks[0] = NAN;
        look(d, s);
    }
    for (int i = 0; i < VIEWS; i++) if (d->views[i].width && d->views[i].meter == M_SPECTRUM) spectrum_curves(d, &d->views[i]);   /* at once */
    return 0;
}

void spectrum_curves(dqm *d, View *v) {
    const Spectrum *s = d->spectra;
    Axis axis = spectrum_axis(d);
    bool sharp = OPTION(d, SPECTRUM_LOWS) && s[1].size;
    if (!s->size || !map_fit(&v->maps[0], axis, v->width, s->size, d->rate) || (sharp && !map_fit(&v->maps[1], axis, v->width, s[1].size, d->rate))) return;
    double top = OPTION(d, SPECTRUM_CEILING), range = fmax(top - OPTION(d, SPECTRUM_FLOOR), 10);
    v->points[2] = 0;
    for (int part = 0; part < 3; part++) {
        if (part == 2 && (!v->curves[2] || !s[0].frozen)) break;
        bool lows = sharp && (part < 2 || s[1].frozen);         /* what's held has them when they were on as it froze */
        double *to = v->curves[part] + 2;
        for (int i = 0; i < v->width; i++) {
            double level = map_level(&v->maps[0], s[0].shown[part], i);
            if (lows) {
                double coarse = log2(fmax(axis_hz(&axis, (i + .5) / v->width), 1) / SHARP) + .5;
                if (coarse < 1) level = coarse <= 0 ? map_level(&v->maps[1], s[1].shown[part], i)
                                                    : coarse * level + (1 - coarse) * map_level(&v->maps[1], s[1].shown[part], i);
            }
            to[2 * i] = i + .5;
            to[2 * i + 1] = fmin(fmax((top - level) / range, 0) * v->height, v->height + 4);     /* silence lies below what's seen */
        }
        to[-2] = 0, to[-1] = to[1];
        to[2 * v->width] = v->width, to[2 * v->width + 1] = to[2 * v->width - 1];
        v->points[part] = v->width + 2;
    }
}
