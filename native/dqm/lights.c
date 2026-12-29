/* Audio Monitor's mix lights: clipping, peak over -1, out of phase, wide bass and DC offset. Each one stays on for the whole playback.

   They count what loudness counts: nothing that's held right after an export, and nothing that was rendered (that never comes in). Each light
   keeps the tick it came on with, and each tick of the last 20 s keeps what it had. So a playback that turns out to have begun a few seconds
   earlier, as loudness.c finds out after a second of sound, still gets what came in those seconds. When a playback has ended, its lights stay
   as they were until the next one begins.

   Clipping: samples over full scale, counted as occasions. Another one begins after 10 ms without such a sample. From the plugin, three
   samples in a row that are the same and at least 0.9999 are one too: a master that's cut off at 0 dBFS.
   Peak over -1: the true peak above -1 dBTP, or above -2 once integrated is louder than -14 LUFS.
   Out of phase: correlation below 0 for 2 s while there is real sound, momentary above -40 LUFS.
   Wide bass: below 120 Hz, correlation under 0.6 for 3 s, while the lows have at least 1 % of all the energy of the last 3 s and there is real
   sound. bass_loss is what the lows lose in mono, from the moment it came on, at worst.
   DC offset: the mean of the last 2 s at least 0.01 (-40 dBFS) on either side, for 5 s.
   The correlations are their own, over 600 ms: the meter's "Correlation time" changes no light. */
#include "inside.h"

#define GAP 100                 /* 1 / s: after 10 ms without a sample over full scale, the next one is another occasion */
#define FLAT .9999f
#define TOP1 .8912509f          /* -1 dBTP */
#define TOP2 .7943282f          /* -2 */
#define LOUD (-14)              /* LUFS: integrated, from where on -2 counts */
#define REAL (-40)              /* LUFS: momentary */
#define LOW 120                 /* Hz */
#define WIDE .6
#define SHARE .01
#define OFFSET .01
#define QUIET 1e-9              /* -90 dBFS: from there on down nothing is said about both sides */
enum { PHASE_RUN = 200, BASS_RUN = 300, DC_RUN = 500, ALIKE = 60, ENERGY = 300 };      /* ticks */

static bool later(uint32_t a, uint32_t b) { return (int32_t)(a - b) > 0; }     /* a comes after b */

static double alike(const double *sums) { return sums[0] < QUIET || sums[1] < QUIET ? 0 : fmin(fmax(sums[2] / sqrt(sums[0] * sums[1]), -1), 1); }

static bool lit(const Lit *s, int light) { return s->lit >> light & 1; }

static void light(Lit *s, int light, uint32_t tick) {
    if (!lit(s, light)) s->lit |= 1 << light, s->at[light] = tick;
}

static void show(dqm *d) {
    const Lights *g = &d->lights;
    const Lit *s = g->ended ? &g->kept : &g->now;
    double *at[LIGHTS] = {&d->out.clip_at, &d->out.peak_at, &d->out.phase_at, &d->out.bass_at, &d->out.dc_at};
    for (int k = 0; k < LIGHTS; k++) *at[k] = lit(s, k) ? (int32_t)(s->at[k] - g->began) / 100.0 : -1;
    d->out.lights = s->lit;
    d->out.clips = s->clips;
    d->out.clip_peak = decibels(s->top);
    d->out.bass_loss = lit(s, L_BASS) ? s->loss : 0;
    d->out.dc = lit(s, L_DC) ? decibels(s->dc) : NOTHING;
}

static void peak(dqm *d) {
    Lights *g = &d->lights;
    if (g->over[1] && d->out.integrated > LOUD) light(&g->now, L_PEAK, g->first[1]);
    else if (g->over[0]) light(&g->now, L_PEAK, g->first[0]);
}

/* Forgets what's older than that tick, and counts again what isn't. The tick that's being made counts when it has frames: right after a
   tick its moment isn't empty yet */
static void forget(dqm *d, uint32_t tick) {
    Lights *g = &d->lights;
    Lit *s = &g->now;
    s->clips = 0, s->top = 0, s->lit &= ~(1 << L_CLIPPING | 1 << L_PEAK);
    g->over[0] = g->over[1] = false;
    for (uint32_t t = tick, end = d->ticks + (d->filled > 0); t != end; t++) {
        const Moment *m = &g->moments[t % TICKS];
        s->clips += m->clips;
        s->top = fmaxf(s->top, m->top);
        if (m->clips) light(s, L_CLIPPING, t);
        for (int k = 0; k < 2; k++) if (m->over >> k & 1 && !g->over[k]) g->over[k] = true, g->first[k] = t;
    }
    peak(d);
    for (int k = L_PHASE; k <= L_DC; k++) if (lit(s, k) && later(tick, s->at[k])) s->lit &= ~(1 << k);
    if (!lit(s, L_BASS)) s->loss = 0;
    if (!lit(s, L_DC)) s->dc = 0;
}

void lights_begin(dqm *d, uint32_t tick) {
    Lights *g = &d->lights;
    if (d->loudness.whole || !d->rate) return;      /* a file is one, from its first frame on */
    if (d->ticks - tick >= TICKS) tick = d->ticks - (TICKS - 1);        /* only what's remembered */
    g->began = g->since = tick;
    g->ended = false;
    d->out.playback_began = (double)(next(d) - llround(((double)(d->ticks - tick) * d->tick + d->filled) * 1e9 / d->rate));
    forget(d, tick);
    show(d);
}

void lights_reset(dqm *d) {
    Lights *g = &d->lights;
    memset(g->moments, 0, sizeof g->moments);
    g->now = g->kept = (Lit){0};
    g->over[0] = g->over[1] = false;
    g->ended = false;
    g->since = d->ticks;
    show(d);
}

void lights_fit(dqm *d) {
    Lights *g = &d->lights;
    bands_fit(&g->low, LOW, 2000, d->rate);
    memset(g->state, 0, sizeof g->state);
    memset(g->sums, 0, sizeof g->sums);
    memset(g->alike, 0, sizeof g->alike);
    memset(g->energy, 0, sizeof g->energy);
    memset(g->means, 0, sizeof g->means);
    memset(g->mean, 0, sizeof g->mean);
    memset(g->runs, 0, sizeof g->runs);
    memset(g->same, 0, sizeof g->same);
    g->hot = 0;
}

static bool flat(Lights *g, int side, float x) {        /* the third of three samples in a row that are the same, near full scale */
    if (x == g->last[side] && fabsf(x) >= FLAT) {
        if (g->same[side] < 3) g->same[side]++;
        return g->same[side] == 3;
    }
    g->last[side] = x;
    g->same[side] = fabsf(x) >= FLAT;
    return false;
}

void lights_work(dqm *d, int frames) {
    Lights *g = &d->lights;
    if (d->loudness.held && d->loudness.plays != 1) return;
    const float *left = past(d, 0, frames), *right = past(d, 1, frames);
    const double *low = g->low.filters[0];
    Moment *now = &g->moments[d->ticks % TICKS];
    double s[8];
    memcpy(s, g->sums, sizeof s);
    for (int i = 0; i < frames; i++) {
        double l = left[i], r = right[i];
        double a = filter(low, g->state[0][1], filter(low, g->state[0][0], l)), b = filter(low, g->state[1][1], filter(low, g->state[1][0], r));
        s[0] += l * l, s[1] += r * r, s[2] += l * r, s[3] += a * a, s[4] += b * b, s[5] += a * b, s[6] += l, s[7] += r;
        float top = fmaxf(fabsf(left[i]), fabsf(right[i]));
        bool over = top > 1;
        if (d->from_plugin) {   /* both sides go on, even when one is enough */
            bool one = flat(g, 0, left[i]), other = flat(g, 1, right[i]);
            over |= one || other;
        }
        if (!over) {
            if (g->hot) g->hot--;
            continue;
        }
        if (!g->hot) {          /* another occasion */
            if (now->clips < UINT16_MAX) now->clips++;
            g->now.clips++;
            light(&g->now, L_CLIPPING, d->ticks);
        }
        g->hot = d->rate / GAP;
        now->top = fmaxf(now->top, top);
        g->now.top = fmaxf(g->now.top, top);
    }
    memcpy(g->sums, s, sizeof s);
}

static bool run(Lights *g, int number, int which, bool now, uint32_t needed, uint32_t tick) {  /* true: that light has just come on */
    g->runs[which] = now ? g->runs[which] + 1 : 0;
    if (g->runs[which] < needed || lit(&g->now, number)) return false;
    uint32_t from = tick - g->runs[which] + 1;
    light(&g->now, number, later(g->since, from) ? g->since : from);
    return true;
}

void lights_tick(dqm *d) {
    Lights *g = &d->lights;
    const Loudness *l = &d->loudness;
    uint32_t tick = d->ticks - 1;
    bool counts = !(l->held && l->plays != 1), real = counts && d->out.momentary > REAL;
    Moment *moment = &g->moments[tick % TICKS];
    const double *s = g->sums;
    double each = 1.0 / d->tick, keep = -expm1(-1.0 / ALIKE), slow = -expm1(-1.0 / ENERGY);

    float top = d->peaks.peaks[tick % TICKS];
    if (counts) moment->over = (uint8_t)((top > TOP1) | (top > TOP2) << 1);
    for (int k = 0; k < 2; k++) if (moment->over >> k & 1 && !g->over[k]) g->over[k] = true, g->first[k] = tick;
    peak(d);

    for (int k = 0; k < 6; k++) g->alike[k / 3][k % 3] += keep * (s[k] * each - g->alike[k / 3][k % 3]);
    g->energy[0] += slow * ((s[3] + s[4]) * each - g->energy[0]);
    g->energy[1] += slow * ((s[0] + s[1]) * each - g->energy[1]);
    run(g, L_PHASE, 0, real && alike(g->alike[0]) < 0, PHASE_RUN, tick);

    const double *lows = g->alike[1];
    double both = lows[0] + lows[1], loss = both > QUIET ? 10 * log10(fmax((both + 2 * lows[2]) / (2 * both), 1e-6)) : 0;    /* -60 dB at most */
    bool wide = real && alike(lows) < WIDE && g->energy[0] > QUIET && g->energy[0] >= SHARE * g->energy[1];
    if (run(g, L_BASS, 1, wide, BASS_RUN, tick)) g->now.loss = loss;
    else if (wide && lit(&g->now, L_BASS)) g->now.loss = fmin(g->now.loss, loss);

    for (int k = 0; k < 2; k++) {               /* added up anew each time, so that nothing creeps in over hours */
        g->means[tick % DC_TICKS][k] = s[6 + k];
        g->mean[k] = 0;
        for (int i = 0; i < DC_TICKS; i++) g->mean[k] += g->means[i][k];
    }
    double size = fmax(fabs(g->mean[0]), fabs(g->mean[1])) / (DC_TICKS * (double)d->tick);
    bool offset = counts && size >= OFFSET;
    if (run(g, L_DC, 2, offset, DC_RUN, tick)) g->now.dc = size;
    else if (offset && lit(&g->now, L_DC)) g->now.dc = fmax(g->now.dc, size);

    memset(g->sums, 0, sizeof g->sums);
    g->moments[(tick + 1) % TICKS] = (Moment){0};       /* the next one begins empty */
    if (l->ended && !g->ended) g->ended = true, g->kept = g->now;
    show(d);
}
