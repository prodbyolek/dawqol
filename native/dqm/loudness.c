/* Loudness after ITU-R BS.1770 and EBU Tech 3341 and 3342.

   Both sides go through two filters that hear like people do, and every hundredth of a second gives one energy, a "tick". Everything
   else is made of ticks: momentary is the mean of 40, short-term of 300.

   Integrated loudness, LRA and the maxima are about one playback. It has begun after a second above -60 LUFS momentary, and counts from that
   second on. A snare on its own never gets there, so 4 s that come together without a pause of 4 s are one too, from the first sound on. It
   has ended after 4 s below. What fades out in these 4 s only counts once the song goes on: a song's range doesn't grow because somebody
   pressed stop. Then its numbers stay until the next one: a sample that's clicked meanwhile isn't part of it.

   When the DAW itself says that it plays, one begins right there, all of it counts, and it doesn't end, however quiet it is.

   A playback at another rate is another one, but the numbers of the last one stay until that has begun: FL makes the plugin anew for another
   rate, also for an export's. Right after an export FL plays a short sound by itself, with the transport stopped, and what comes then begins
   no playback and counts for none, unless the DAW says that it plays. */
#include "inside.h"

enum { MOMENT = 40, SHORT = 300, STEP = 10, STARTS = 100, SPARSE = 400, ENDS = 400 };
#define PLAYS (-60)             /* LUFS */

static double lufs(double energy) { return -0.691 + 10 * log10(energy); }       /* of nothing: minus infinity */

static double mean(const Loudness *l, uint32_t end, int ticks) {        /* of the ones before `end` */
    double sum = 0;
    for (int i = 1; i <= ticks; i++) sum += l->ticks[(end - (uint32_t)i) % TICKS];
    return sum / ticks;
}

static void put(Levels *into, double energy) {
    double level = lufs(energy);
    if (!(level > -70)) return;
    int at = (int)((level + 70) * 10);
    if (at >= CLASSES) at = CLASSES - 1;
    into->count[at]++;
    into->energy[at] += energy;
}

/* Only what's louder than a part of the mean counts. A step passes as a whole, by its own mean */
static double gate(const Levels *all, double part) {
    double energy = 0, count = 0;
    for (int i = 0; i < CLASSES; i++) energy += all->energy[i], count += all->count[i];
    return count ? energy / count * part : INFINITY;
}

static bool passes(const Levels *all, int i, double gate) { return all->count[i] && all->energy[i] > gate * all->count[i]; }

static double integrated(const Levels *all) {
    double limit = gate(all, .1), energy = 0, count = 0;                /* 10 LU below */
    for (int i = 0; i < CLASSES; i++) if (passes(all, i, limit)) energy += all->energy[i], count += all->count[i];
    return count ? lufs(energy / count) : NOTHING;
}

static double range(const Levels *all) {        /* from what 10 % are below to what 95 % are below */
    double limit = gate(all, .01), count = 0, seen = 0, low = NAN;      /* 20 LU below */
    for (int i = 0; i < CLASSES; i++) if (passes(all, i, limit)) count += all->count[i];
    double tenth = floor((count - 1) * .10 + .5), last = floor((count - 1) * .95 + .5);
    for (int i = 0; i < CLASSES; i++) {
        if (!passes(all, i, limit)) continue;
        seen += all->count[i];
        if (isnan(low) && seen > tenth) low = lufs(all->energy[i] / all->count[i]);
        if (seen > last) return lufs(all->energy[i] / all->count[i]) - low;
    }
    return NOTHING;
}

/* What's before `end` counts for the numbers that began with the tick `since`. A window that isn't full yet doesn't */
static void count(dqm *d, uint32_t end) {
    Loudness *l = &d->loudness;
    uint32_t ticks = end - l->since;
    bool step = ticks % STEP == 0;
    d->out.max_true_peak = fmax(d->out.max_true_peak, decibels(d->peaks.peaks[(end - 1) % TICKS]));
    if (ticks >= MOMENT) {
        double energy = mean(l, end, MOMENT);
        d->out.max_momentary = fmax(d->out.max_momentary, lufs(energy));
        if (step) put(&l->blocks, energy);
    }
    if (ticks >= SHORT) {
        double energy = mean(l, end, SHORT);
        d->out.max_shortterm = fmax(d->out.max_shortterm, lufs(energy));
        if (step) put(&l->shorts, energy);
    }
    if (!step) return;
    d->out.integrated = integrated(&l->blocks);
    d->out.lra = range(&l->shorts);
    d->out.lra_ready = ticks >= 6000;           /* it jumps about in the first minute */
}

static void start_over(dqm *d, uint32_t tick) {
    Loudness *l = &d->loudness;
    memset(&l->blocks, 0, sizeof l->blocks);
    memset(&l->shorts, 0, sizeof l->shorts);
    l->since = l->counted = tick;
    l->ended = false;
    d->out.integrated = d->out.lra = d->out.max_momentary = d->out.max_shortterm = d->out.max_true_peak = d->out.plr = NOTHING;
    d->out.lra_ready = 0;
}

static void begin(dqm *d, uint32_t tick) {      /* a playback, from there on */
    Loudness *l = &d->loudness;
    l->playing = true;
    l->began = tick;
    l->last = tick;             /* it's 0 s long until its first loud or playing tick, not since the last one's */
    if (l->plays) l->stopped = false;
    if (l->ended) l->ended = false, l->counted = tick;                  /* with "keep" on it goes on from there */
    if (!OPTION(d, LOUDNESS_KEEP) && !l->whole) start_over(d, tick);
    lights_begin(d, tick);      /* Audio Monitor's mix lights start over, also with "keep" on */
}

/* What the DAW says from the next frame on: 1 it plays, 0 it doesn't, -1 nothing. When it already plays as it's heard for the first time, a
   playback that runs goes on. But the DAW may also have stopped, then nobody heard it for a while, and nothing has begun since.
   held: it has only just exported */
void loudness_plays(dqm *d, int plays, bool held) {
    Loudness *l = &d->loudness;
    l->plays = plays;
    l->held = held;
    if (!plays) l->stopped = true;
    if (plays == 1 && (l->stopped || !l->playing)) begin(d, d->ticks);
}

void loudness_tick(dqm *d) {
    Loudness *l = &d->loudness;
    l->ticks[(d->ticks - 1) % TICKS] = (l->sum[0] + l->sum[1]) / d->tick;
    l->sum[0] = l->sum[1] = 0;
    d->out.momentary = lufs(mean(l, d->ticks, MOMENT));
    d->out.shortterm = lufs(mean(l, d->ticks, SHORT));

    bool plays = l->plays == 1, held = l->held && !plays, loud = d->out.momentary > PLAYS && !held;
    l->loud = loud ? l->loud + 1 : 0;
    l->quiet = loud ? 0 : l->quiet + 1;
    if (l->quiet == ENDS || held) l->heard = 0;
    if (loud && !l->heard++) l->first = d->ticks - 1;
    if (!l->playing && (l->loud == STARTS || l->heard == SPARSE)) {
        uint32_t back = l->loud == STARTS ? STARTS : d->ticks - l->first, far = TICKS - SHORT;
        begin(d, d->ticks - (back < far ? back : far));
    }
    if (l->playing && (loud || plays)) l->last = d->ticks;
    if (l->playing && l->quiet >= ENDS && !plays && !l->whole) l->playing = false, l->ended = true;
    if (held) l->counted = d->ticks;    /* none of it counts, not even later */
    else if (l->whole || plays || (!l->ended && (loud || !l->playing))) while (l->counted != d->ticks) count(d, ++l->counted);
    if (d->ticks % STEP == 0) {
        d->history[0][d->ticks / STEP % HISTORY] = (float)d->out.shortterm;
        d->history[1][d->ticks / STEP % HISTORY] = (float)d->out.momentary;
    }
    d->out.playing = l->playing;
    d->out.playback_seconds = (l->last - l->began) / 100.0 * (l->playing || d->out.playback_seconds > 0);

    double highest = decibels(peaks_highest(d, d->peaks.peaks, SHORT));
    d->out.true_peak = highest;
    d->out.psr = isfinite(highest) && isfinite(d->out.shortterm) ? highest - d->out.shortterm : NOTHING;
    d->out.plr = isfinite(d->out.max_true_peak) && isfinite(d->out.integrated) ? d->out.max_true_peak - d->out.integrated : NOTHING;
}

bool loudness_reset(dqm *d) {
    if (OPTION(d, LOUDNESS_KEEP)) return false;
    d->loudness.loud = d->loudness.heard = 0;   /* what was before doesn't count for a new one either */
    start_over(d, d->ticks);
    return true;
}

void loudness_fit(dqm *d) {
    Loudness *l = &d->loudness;
    memset(l->state, 0, sizeof l->state);
    l->sum[0] = l->sum[1] = 0;
    if (l->playing) l->playing = false, l->ended = true;        /* a playback at another rate is another one */
    l->loud = l->heard = 0;     /* and what was before doesn't count for it */
    double k = tan(PI * 1681.974450955533 / d->rate), q = 0.7071752369554196, high = pow(10, 3.999843853973347 / 20), band = pow(high, 0.4996667741545416);
    double a = 1 + k / q + k * k;
    double shelf[5] = {(high + band * k / q + k * k) / a, 2 * (k * k - high) / a, (high - band * k / q + k * k) / a, 2 * (k * k - 1) / a, (1 - k / q + k * k) / a};
    k = tan(PI * 38.13547087602444 / d->rate), q = 0.5003270373238773, a = 1 + k / q + k * k;
    double pass[5] = {1, -2, 1, 2 * (k * k - 1) / a, (1 - k / q + k * k) / a};
    memcpy(l->shelf, shelf, sizeof shelf);
    memcpy(l->pass, pass, sizeof pass);
}

void loudness_work(dqm *d, int frames) {
    Loudness *l = &d->loudness;
    for (int side = 0; side < (d->channels == 1 ? 1 : 2); side++) {     /* one channel is one channel, not two that are the same */
        const float *x = past(d, side, frames);
        double *state = l->state[side], sum = l->sum[side];
        for (int i = 0; i < frames; i++) {
            double y = filter(l->pass, state + 2, filter(l->shelf, state, x[i]));
            sum += y * y;
        }
        l->sum[side] = sum;
    }
}

/* The last minutes. Each point is the loudest of a few tenths of a second, always of the same ones, so the curve runs without a flicker */
void loudness_curves(dqm *d, View *v) {
    double target = OPTION(d, LOUDNESS_TARGET), up = OPTION(d, LOUDNESS_SCALE) ? 18 : 9, all = OPTION(d, LOUDNESS_HISTORY_SECONDS) * 10;
    double now = d->ticks / (double)STEP, each = v->width / all;        /* px for a tenth of a second */
    int64_t together = (int64_t)ceil(1 / each - 1e-9), last = (int64_t)now;
    if (together < 1) together = 1;
    for (int part = 0; part < 2; part++) {
        double *to = v->curves[part];
        int n = 0;
        for (int64_t first = (last - (int64_t)all) / together * together; first <= last && n < 2 * v->width; first += together) {
            double x = v->width - (now - first - (together - 1) / 2.0) * each, top = NOTHING;
            if (first + together <= 1 || x < -each * (double)together) continue;       /* the first tenth has number 1 */
            for (int64_t i = first > 1 ? first : 1; i < first + together && i <= last; i++) top = fmax(top, d->history[part][i % HISTORY]);
            to[2 * n] = fmin(x, v->width);
            to[2 * n++ + 1] = fmin(fmax((target + up - top) / (3 * up), 0) * v->height, v->height + 4);
        }
        if (n) to[2 * n] = v->width, to[2 * n + 1] = to[2 * n - 1], n++;
        v->points[part] = n;
    }
}
