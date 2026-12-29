/* Peaks, RMS and the VU's needle.

   What a wave does between its samples can be louder than they are. So each sample becomes four, as ITU-R BS.1770 annex 2 says, two at
   88.2 and 96 kHz, and from 176.4 kHz on they're close enough as they are. */
#include "inside.h"

enum { ANNEX = 12, HALF = 24, SHOWN = 150 };    /* SHOWN: ticks for which the VU's peak stays */

static const Four taps[ANNEX] = {        /* annex 2's four phases, one in each column */
    {0.0017089843750f, -0.0291748046875f, -0.0189208984375f, -0.0083007812500f},
    {0.0109863281250f, 0.0292968750000f, 0.0330810546875f, 0.0148925781250f},
    {-0.0196533203125f, -0.0517578125000f, -0.0582275390625f, -0.0266113281250f},
    {0.0332031250000f, 0.0891113281250f, 0.1015625000000f, 0.0476074218750f},
    {-0.0594482421875f, -0.1665039062500f, -0.2003173828125f, -0.1022949218750f},
    {0.1373291015625f, 0.4650878906250f, 0.7797851562500f, 0.9721679687500f},
    {0.9721679687500f, 0.7797851562500f, 0.4650878906250f, 0.1373291015625f},
    {-0.1022949218750f, -0.2003173828125f, -0.1665039062500f, -0.0594482421875f},
    {0.0476074218750f, 0.1015625000000f, 0.0891113281250f, 0.0332031250000f},
    {-0.0266113281250f, -0.0582275390625f, -0.0517578125000f, -0.0196533203125f},
    {0.0148925781250f, 0.0330810546875f, 0.0292968750000f, 0.0109863281250f},
    {-0.0083007812500f, -0.0189208984375f, -0.0291748046875f, 0.0017089843750f},
};

static double bessel(double x) {        /* I0 */
    double sum = 1, part = 1;
    for (int n = 1; n < 40; n++) part *= x * x / (4.0 * n * n), sum += part;
    return sum;
}

void peaks_fit(dqm *d) {
    Peaks *p = &d->peaks;
    memset(p->needle, 0, sizeof p->needle);
    p->top[0] = p->top[1] = 0;  /* of a tick that's never finished */
    p->phases = d->rate < 80000 ? 4 : d->rate < 160000 ? 2 : 1;
    double half[HALF], sum = 0;
    for (int i = 0; i < HALF; i++) {
        double at = i - (HALF - 1) / 2.0, edge = at / (HALF / 2.0);
        sum += half[i] = sin(PI * at) / (PI * at) * bessel(8 * sqrt(1 - edge * edge));
    }
    for (int i = 0; i < HALF; i++) p->half[i] = (float)(half[i] / sum);
    p->keep[0] = 1 - exp(-1 / (.125 * d->rate));
    p->keep[1] = 1 - exp(-1.0 / d->rate);
    double turn = 13.512 / d->rate, damp = 4 * 0.81272 * turn, a = 4 + damp + turn * turn, b = turn * turn / a;
    double swing[5] = {b, 2 * b, b, (2 * turn * turn - 8) / a, (4 - damp + turn * turn) / a};
    memcpy(p->swing, swing, sizeof swing);
    p->scale = PI / 2 * (p->phases == 4 ? 1.0093 : 1);          /* annex 2's phases read a tone a little low on average */
}

void peaks_new(dqm *d) {
    Peaks *p = &d->peaks;
    p->bar[0] = p->bar[1] = p->held[0] = p->held[1] = NOTHING;
}

static inline Four between(const Peaks *p, const float *x) {    /* a sample and the ones before it: what the wave does there */
    Four y = {0, 0, 0, 0};
    if (p->phases == 4) for (int i = 0; i < ANNEX; i++) y += taps[i] * x[-i];
    else {
        y[0] = x[0];
        if (p->phases == 2) for (int i = 0; i < HALF; i++) y[1] += p->half[i] * x[-i];
    }
    return y;
}

static inline float highest(Four y) {
    y = __builtin_elementwise_abs(y);
    float a = y[0] > y[1] ? y[0] : y[1], b = y[2] > y[3] ? y[2] : y[3];
    return a > b ? a : b;
}

static inline void swing(Peaks *p, int needle, Four y) {
    y = __builtin_elementwise_abs(y);
    p->at[needle] = filter(p->swing, p->needle[needle], (y[0] + y[1] + y[2] + y[3]) / p->phases);
}

void peaks_work(dqm *d, int frames) {
    Peaks *p = &d->peaks;
    const float *left = past(d, 0, frames + HALF) + HALF, *right = past(d, 1, frames + HALF) + HALF;
    int channel = (int)OPTION(d, VU_CHANNEL);
    for (int i = 0; i < frames; i++) {
        Four l = between(p, left + i), r = between(p, right + i), v = channel < 2 ? l : channel == 2 ? r : channel == 3 ? (l + r) / 2 : (l - r) / 2;
        float tops[2] = {fmaxf(highest(l), fabsf(left[i])), fmaxf(highest(r), fabsf(right[i]))}, top = highest(v);
        if (channel < 3) top = channel == 0 ? fmaxf(tops[0], tops[1]) : tops[channel - 1];
        p->vu_top = fmaxf(p->vu_top, top);
        swing(p, 0, v);
        if (channel == 0) swing(p, 1, r);
        for (int side = 0; side < 2; side++) {
            double x = side ? right[i] : left[i];
            p->top[side] = fmaxf(p->top[side], tops[side]);
            for (int speed = 0; speed < 2; speed++) p->squares[side][speed] += p->keep[speed] * (x * x - p->squares[side][speed]);
        }
    }
    if (channel) p->at[1] = 0;
}

float peaks_highest(const dqm *d, const float *of, int ticks) {
    float top = 0;
    for (int i = 1; i <= ticks; i++) top = fmaxf(top, of[(d->ticks - (uint32_t)i) % TICKS]);
    return top;
}

void peaks_tick(dqm *d) {
    Peaks *p = &d->peaks;
    double falls = OPTION(d, LOUDNESS_FALL) / 100;
    for (int side = 0; side < 2; side++) {
        double top = p->top[side];
        if (OPTION(d, LOUDNESS_PEAK) == 0) {
            const float *x = past(d, side, d->tick);
            top = 0;
            for (int i = 0; i < d->tick; i++) top = fmax(top, fabsf(x[i]));
        }
        top = decibels(top);
        p->bar[side] = fmax(top, p->bar[side] - falls);
        if (top >= p->held[side]) p->held[side] = top, p->stays[side] = (int)(OPTION(d, LOUDNESS_HOLD) * 100);
        else if (p->stays[side] > 0) p->stays[side]--;
        else p->held[side] = fmax(p->bar[side], p->held[side] - falls);
    }
    uint32_t at = (d->ticks - 1) % TICKS;
    p->peaks[at] = fmaxf(p->top[0], p->top[1]);
    p->silent = p->peaks[at] < 1e-6f ? p->silent + 1 : 0;       /* -120 dBFS */
    p->vu_peaks[at] = p->vu_top;
    p->top[0] = p->top[1] = p->vu_top = 0;
}

void peaks_let_go(dqm *d) {
    Peaks *p = &d->peaks;
    for (int side = 0; side < 2; side++) p->held[side] = p->bar[side], p->stays[side] = 0;
}

void peaks_show(dqm *d) {
    Peaks *p = &d->peaks;
    d->out.peak_l = p->bar[0], d->out.peak_r = p->bar[1];
    d->out.held_l = p->held[0], d->out.held_r = p->held[1];
    d->out.rms_fast_l = decibels(sqrt(p->squares[0][0])), d->out.rms_fast_r = decibels(sqrt(p->squares[1][0]));
    d->out.rms_slow_l = decibels(sqrt(p->squares[0][1])), d->out.rms_slow_r = decibels(sqrt(p->squares[1][1]));
    d->out.vu = decibels(p->scale * fmax(p->at[0], p->at[1])) - OPTION(d, VU_REFERENCE);
    d->out.vu_peak = decibels(peaks_highest(d, p->vu_peaks, SHOWN));
    d->out.silent_seconds = p->silent / 100.0;
}
