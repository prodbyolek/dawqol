/* The oscilloscope: the wave as it is now. As long as it has a pitch, it stands still.

   The pitch is found as McLeod does it: the shortest shift with which the wave fits on itself nearly as well as with the best one. It's
   looked for from 20 Hz to 2 kHz, in the wave without what's above. A picture then begins where that goes up through the middle, and
   always at the same place of its period. */
#include "inside.h"

#define LOWEST 20               /* Hz */
#define HIGHEST 2000
#define SURE .5                 /* from here on it stands still */
#define UNSURE .4               /* and until it's less than that. White noise reads .2, and hardly ever more than .3 */

void scope_fit(dqm *d) {
    Scope *s = &d->scope;
    *s = (Scope){.step = (int)fmax(1, lround(d->rate / 48000.)), .half = (int)lround(95 * d->rate / 48000.), .size = 512, .start = NAN};
    while (s->size < .07 * d->rate / s->step) s->size *= 2;     /* 4096 at 44.1 and 48 kHz: 85 ms. In half of it, noise can have a pitch */
    s->taps = (2 * s->half + 1 + 3) / 4 * 4;
    double sum = 0;
    float *last = s->pass + s->taps - 1;
    for (int i = -s->half; i <= s->half; i++) {
        double turn = 2 * PI * HIGHEST * i / d->rate, x = (i ? sin(turn) / turn : 1) * (1 + cos(PI * i / (s->half + 1)));
        last[-s->half - i] = (float)x;
        sum += x;
    }
    for (int i = 0; i < s->taps; i++) s->pass[i] /= (float)(2 * sum);           /* half of both sides */
}

static int reach(const dqm *d) {        /* how many frames of the past can be used */
    const Scope *s = &d->scope;
    int frames = PAST - s->taps - 4096;
    return frames < (LOWS - 1) * s->step ? frames : (LOWS - 1) * s->step;
}

static void listen(dqm *d) {            /* brings `low` up to now */
    Scope *s = &d->scope;
    uint64_t end = d->worked / (uint64_t)s->step, most = (uint64_t)(reach(d) / s->step);
    if (end - s->made > most) s->made = end - most;
    for (; s->made < end; s->made++) {
        int frames = s->taps + (int)(d->worked - (s->made + 1) * (uint64_t)s->step);
        const float *left = past(d, 0, frames), *right = past(d, 1, frames);
        Four sum = {0, 0, 0, 0}, l, r, by;
        for (int i = 0; i < s->taps; i += 4) {
            memcpy(&l, left + i, sizeof l);
            memcpy(&r, right + i, sizeof r);
            memcpy(&by, s->pass + i, sizeof by);
            sum += (l + r) * by;
        }
        size_t at = s->made % LOWS;
        s->low[at] = s->low[at + LOWS] = sum[0] + sum[1] + sum[2] + sum[3];
    }
}

static int top(const float *fits, int *from, int most) {        /* the highest of the next shifts that fit at all. 0: there are none */
    int at = *from;
    while (at < most && fits[at] <= 0) at++;
    int best = at;
    for (; at < most && fits[at] > 0; at++) if (fits[at] > fits[best]) best = at;
    *from = at;
    return best < most && fits[best] >= fits[best + 1] ? best : 0;
}

static double fit(const float *x, int size, int shift) {        /* how well it fits on itself, 1 at most */
    double both = 0, all = 0;
    for (int i = 0; i + shift < size; i++) both += (double)x[i] * x[i + shift], all += (double)x[i] * x[i] + (double)x[i + shift] * x[i + shift];
    return all > 0 ? 2 * both / all : 0;
}

static double pitch(dqm *d, double *sure) {     /* the frames of one period, or 0. */
    Scope *s = &d->scope;
    int size = s->size, most = (int)fmin(d->rate / ((double)LOWEST * s->step), size * 7 / 8), least = d->rate / (HIGHEST * s->step);
    const float *x = s->low + ((s->made - (uint64_t)size) & (LOWS - 1));
    const Fourier *f = fourier(d, 2 * size, HANN);              /* only for its plan */
    double all = 0;
    for (int i = 0; i < size; i++) all += (double)x[i] * x[i];
    *sure = 0;
    if (!f || all < 1e-9 * size) return 0;                      /* -90 dBFS */
    float *fits = d->windowed;
    memcpy(fits, x, (size_t)size * sizeof *fits);
    memset(fits + size, 0, (size_t)size * sizeof *fits);
    kiss_fftr(f->plan, fits, d->lines);
    for (int i = 0; i <= size; i++) {
        fits[i] = d->lines[i].r * d->lines[i].r + d->lines[i].i * d->lines[i].i;
        if (i) fits[2 * size - i] = fits[i];
    }
    kiss_fftr(f->plan, fits, d->lines);                         /* the way there and the way back are the same for this */
    double under = 2 * all;
    for (int i = 0; i <= most; i++) {
        fits[i] = under > 1e-6 * all ? (float)(d->lines[i].r / (size * under)) : 0;
        under -= (double)x[i] * x[i] + (double)x[size - 1 - i] * x[size - 1 - i];
    }
    int start = 0, best = 0;
    while (start < most && fits[start] > 0) start++;            /* with hardly any shift everything fits */
    float highest = 0;
    for (int from = start, at; from < most;) if ((at = top(fits, &from, most)) >= least) highest = fmaxf(highest, fits[at]);
    for (int from = start, at; from < most && !best;) if ((at = top(fits, &from, most)) >= least && fits[at] >= .9f * highest) best = at;
    if (!best || highest <= 0) return 0;
    double a = fit(x, size, best - 1), b = fit(x, size, best), c = fit(x, size, best + 1), bend = a - 2 * b + c;       /* what's between the shifts */
    *sure = fmin(b, 1);
    return (best + (bend < 0 ? .5 * (a - c) / bend : 0)) * s->step;
}

/* The last way up through the middle until then. It's the one at the same place of the period as last time, unless that has got lost in
   what's around it. Else it's the one before the highest part of the wave. NAN: there's none */
static double begin(const dqm *d, double until, double period) {
    const Scope *s = &d->scope;
    double best = NAN, highest = NAN, miss = .1;
    float its = 0, high = 0, up = 0;
    int64_t k = (int64_t)fmin((until + period + 1 + s->half) / s->step - 1, (double)s->made - 1);
    until = fmin(until, (double)s->made * s->step - 1 - s->half);       /* `low` is a little behind */
    for (;; k--) {
        double at = (double)k * s->step - 1 - s->half;          /* where the one before it is */
        if (at + s->step < until - 1.01 * period) return its >= high / 4 ? best : highest;
        float a = s->low[(uint64_t)(k - 1) % LOWS], b = s->low[(uint64_t)k % LOWS];
        up = b >= 0 ? fmaxf(up, b) : 0;
        if (a >= 0 || b < 0) continue;
        at += s->step * a / (a - b);
        if (at > until) continue;
        double off = (at - s->start) / period;
        off = fabs(off - round(off));
        if (up > high) high = up, highest = at;
        if (off < miss) miss = off, best = at, its = up;
    }
}

double scope_pitch(dqm *d, double *sure) {
    listen(d);
    double period = pitch(d, sure);
    return period > 0 ? d->rate / period : 0;
}

void scope_show(dqm *d) {
    Scope *s = &d->scope;
    listen(d);
    double sure, period = pitch(d, &sure), now = (double)d->worked - 1;
    d->out.pitch_hz = period > 0 ? d->rate / period : 0;
    d->out.pitch_sure = sure;
    s->still = OPTION(d, SCOPE_FOLLOW) && sure >= (s->still ? UNSURE : SURE);
    double cycles = s->still ? fmax(1, fmin(OPTION(d, SCOPE_CYCLES), floor((reach(d) - s->half) / period) - 2)) : 0;
    s->start = s->still ? begin(d, now - cycles * period, period) : NAN;
    s->span = isnan(s->start) ? OPTION(d, SCOPE_WINDOW) * d->rate / 1000 : cycles * period;
    s->from = isnan(s->start) ? now - s->span : s->start;
}

static double *point(double *to, double x, float value, int height) {
    to[0] = x;
    to[1] = fmin(fmax((1 - value) / 2 * height, -4), height + 4);               /* what's too loud leaves the view */
    return to + 2;
}

static float at(const float *x, double place) {
    int i = (int)place;
    return soft(x[i - 1], x[i], x[i + 1], x[i + 2], (float)(place - i));
}

void scope_curves(dqm *d, View *v) {
    const Scope *s = &d->scope;
    float *x = d->windowed;
    if (!x) return;
    int64_t base = (int64_t)floor(s->from) - 1;
    int frames = (int)((int64_t)d->worked - base), needed = (int)s->span + 5;
    const float *left = past(d, 0, frames), *right = past(d, 1, frames);
    for (int i = 0; i < needed; i++) x[i] = i < frames ? (left[i] + right[i]) / 2 : x[i - 1];
    double first = s->from - (double)base, each = s->span / v->width, *to = v->curves[0];
    float a = at(x, first);
    to = point(to, 0, a, v->height);
    for (int i = 0; i < v->width; i++) {
        double start = first + i * each, end = first + (i + 1) * each;
        float b = at(x, end);
        if (each > 2) {                 /* many samples in one px: how far they go, and which way first */
            float low = fminf(a, b), high = fmaxf(a, b);
            bool up = b >= a;
            for (int k = (int)ceil(start); k < end; k++) {
                if (x[k] < low) low = x[k], up = false;
                if (x[k] > high) high = x[k], up = true;
            }
            to = point(to, i + .5, up ? low : high, v->height);
            to = point(to, i + .5, up ? high : low, v->height);
        } else to = point(to, i + 1, b, v->height);
        a = b;
    }
    if (each > 2) to = point(to, v->width, a, v->height);
    v->points[0] = (int)(to - v->curves[0]) / 2;
}
