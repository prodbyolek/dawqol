/* Fourier transforms, and the axes that their lines are drawn on. */
#include "inside.h"

#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Weverything"
#include "third_party/kissfft/kiss_fft.c"
#include "third_party/kissfft/kiss_fftr.c"
#pragma clang diagnostic pop

int fourier_size(const dqm *d, int choice) {
    return (1024 << choice) * (d->rate > 96000 ? 4 : d->rate > 48000 ? 2 : 1);
}

const Fourier *fourier(dqm *d, int size, int shape) {
    int place = 0;
    while (1 << place < size) place++;
    if (place >= SIZES || size < 2) return NULL;
    if (!d->lines) d->lines = malloc((PAST / 2 + 1) * sizeof *d->lines);
    if (!d->windowed) d->windowed = malloc(PAST * sizeof *d->windowed);
    Fourier *f = &d->fouriers[place];
    if (!f->plan) f->plan = kiss_fftr_alloc(size, 0, NULL, NULL);
    if (!f->windows[shape]) {
        float *w = f->windows[shape] = malloc((size_t)size * sizeof *w);
        f->sums[shape] = f->squares[shape] = 0;
        for (int i = 0; w && i < size; i++) {
            double turn = 2 * PI * i / size;
            double x = shape == HANN ? .5 - .5 * cos(turn)
                     : shape == SLOPE ? 2 * PI / size * (.48829 * sin(turn) - 2 * .14128 * sin(2 * turn) + 3 * .01168 * sin(3 * turn))
                     : .35875 - .48829 * cos(turn) + .14128 * cos(2 * turn) - .01168 * cos(3 * turn);
            w[i] = (float)(shape == RAMP ? x * (i - size / 2) : x);
            f->sums[shape] += w[i];
            f->squares[shape] += w[i] * w[i];
        }
    }
    return d->lines && d->windowed && f->plan && f->windows[shape] ? f : NULL;
}

const kiss_fft_cpx *fourier_lines(dqm *d, int size, int shape, int channel) {
    const Fourier *f = fourier(d, size, shape);
    if (!f) return NULL;
    const float *left = past(d, 0, size), *right = past(d, 1, size), *window = f->windows[shape];
    float *to = d->windowed, l = channel == RIGHT ? 0 : channel == LEFT ? 1 : .5f, r = channel == LEFT ? 0 : channel == RIGHT ? 1 : channel == MID ? .5f : -.5f;
    for (int i = 0; i < size; i++) to[i] = (l * left[i] + r * right[i]) * window[i];
    kiss_fftr(f->plan, to, d->lines);
    return d->lines;
}

const kiss_fft_cpx *fourier_both(dqm *d, int size, int shape, int ago, int place) {
    Fourier *f = (Fourier *)fourier(d, size, shape);
    if (!f || size > PAST / 4) return NULL;
    if (!f->both) f->both = kiss_fft_alloc(size, 0, NULL, NULL);
    if (!d->pairs[place]) d->pairs[place] = malloc(PAST / 4 * sizeof *d->pairs[0]);
    if (!d->pairs[3]) d->pairs[3] = malloc(PAST / 4 * sizeof *d->pairs[0]);
    if (!f->both || !d->pairs[place] || !d->pairs[3]) return NULL;
    const float *left = past(d, 0, size + ago), *right = past(d, 1, size + ago), *window = f->windows[shape];
    kiss_fft_cpx *in = d->pairs[3];
    for (int i = 0; i < size; i++) in[i].r = left[i] * window[i], in[i].i = right[i] * window[i];
    kiss_fft(f->both, in, d->pairs[place]);
    return d->pairs[place];
}

void fourier_free(dqm *d) {
    for (int i = 0; i < SIZES; i++) {
        kiss_fftr_free(d->fouriers[i].plan);
        kiss_fft_free(d->fouriers[i].both);
        for (int shape = 0; shape < SHAPES; shape++) free(d->fouriers[i].windows[shape]);
    }
    for (int i = 0; i < 4; i++) free(d->pairs[i]);
    free(d->lines);
    free(d->windowed);
}

static double bend(int kind, double hz) {
    return kind == 1 ? hz : kind == 2 ? log1p(hz / 700) : kind == 3 ? 26.81 * hz / (1960 + hz) : log(fmax(hz, 1e-3));
}

double axis_at(const Axis *a, double hz) {
    double low = bend(a->kind, a->low), high = bend(a->kind, fmax(a->high, 2 * a->low));        /* an axis from 1000 to 1000 Hz is none */
    return (bend(a->kind, hz) - low) / (high - low);
}

double axis_hz(const Axis *a, double at) {
    double low = bend(a->kind, a->low), high = bend(a->kind, fmax(a->high, 2 * a->low)), x = low + at * (high - low);
    return a->kind == 1 ? x : a->kind == 2 ? 700 * expm1(x) : a->kind == 3 ? 1960 * x / (26.81 - x) : exp(x);
}

bool map_fit(Map *m, Axis axis, int pixels, int size, int rate) {
    if (m->edges && m->pixels == pixels && m->size == size && m->rate == rate && m->axis.kind == axis.kind && m->axis.low == axis.low && m->axis.high == axis.high) return true;
    float *edges = m->pixels == pixels && m->edges ? m->edges : realloc(m->edges, ((size_t)pixels + 1) * sizeof *edges);
    if (!edges) return false;
    *m = (Map){axis, pixels, size, rate, edges};
    for (int i = 0; i <= pixels; i++) edges[i] = (float)(axis_hz(&axis, (double)i / pixels) * size / rate);
    return true;
}

float map_level(const Map *m, const float *power, int pixel) {
    float from = m->edges[pixel], to = m->edges[pixel + 1];
    int last = m->size / 2, first = (int)ceilf(from), end = (int)ceilf(to);
    if (from > (float)last) return -140;                /* above half the rate there's nothing */
    if (end > last + 1) end = last + 1;
    if (first < end) {
        float top = 0;
        for (int i = first; i < end; i++) top = top > power[i] ? top : power[i];
        return level(top);
    }
    float at = (from + to) / 2;                         /* a soft curve through the four lines around it */
    int i = (int)at;
    return soft(level(power[i > 0 ? i - 1 : 0]), level(power[i]), level(power[i < last ? i + 1 : last]), level(power[i + 2 < last ? i + 2 : last]), at - (float)i);
}
