/* The waveform: for each column how far the sound went up and down, coloured by what's in it.

   Three bands are filtered out of it (Linkwitz-Riley, 24 dB per octave), and a column's colour is that of its bands, mixed by their
   peaks. The columns are kept as numbers, so another size or other colours show at once on what's there. */
#include "inside.h"

enum { BANDS, ONE, BY_LEVEL, GRADIENT };

static void cross(double f[2][5], double hz, double rate) {     /* Butterworth: what's below and what's above. Twice in a row it's half at hz */
    double k = tan(PI * fmin(hz, .45 * rate) / rate), a = 1 + sqrt(2) * k + k * k, a1 = 2 * (k * k - 1) / a, a2 = (1 - sqrt(2) * k + k * k) / a;
    double below[5] = {k * k / a, 2 * k * k / a, k * k / a, a1, a2}, above[5] = {1 / a, -2 / a, 1 / a, a1, a2};
    memcpy(f[0], below, sizeof below);
    memcpy(f[1], above, sizeof above);
}

void bands_fit(Bands *b, double low, double high, double rate) {
    if (b->low == low && b->high == high && b->rate == rate) return;
    b->low = low, b->high = high, b->rate = rate;
    cross(&b->filters[0], low, rate);
    cross(&b->filters[2], high, rate);
}

static void fresh(Waveform *w, int lanes) {
    w->now = (Column){.lanes = lanes, .low = {w->last[0], w->last[1]}, .high = {w->last[0], w->last[1]}};
}

void waveform_fit(dqm *d) {
    memset(d->waveform.state, 0, sizeof d->waveform.state);
}

static void paint(const dqm *d, const View *v, int x, const Column *c) {
    if (!v->picture) return;
    const uint32_t (*sets)[256] = d->colours[M_WAVEFORM];
    for (int y = 0; y < v->height; y++) *pixel(v, x, y) = 0;
    for (int lane = 0; c && lane < c->lanes; lane++) {
        float share = (float)v->height / (float)c->lanes, middle = floorf(share * ((float)lane + .5f)) + .5f;
        float top = middle - c->high[lane] * share / 2 - .5f, bottom = middle - c->low[lane] * share / 2 + .5f;         /* 1 px at least */
        float from = share * (float)lane, to = share * (float)(lane + 1);
        top = top < from ? from : top > to - 1 ? to - 1 : top;
        bottom = bottom > to ? to : bottom < top + 1 ? top + 1 : bottom;
        uint32_t colour = sets[1][0];
        const float *b = c->bands[lane];
        if (d->waveform.mode == BANDS) {
            float all = b[0] + b[1] + b[2] + 1e-12f;
            uint32_t mid = (uint32_t)(256 * b[1] / all + .5f), high = (uint32_t)(256 * b[2] / all + .5f), low = 256 - mid - high < 257 ? 256 - mid - high : 0;
            colour = 0;
            for (int shift = 0; shift < 32; shift += 8) colour |= (((sets[0][0] >> shift & 255) * low + (sets[0][1] >> shift & 255) * mid + (sets[0][2] >> shift & 255) * high) >> 8) << shift;
        } else if (d->waveform.mode == BY_LEVEL) {
            float peak = fmaxf(fabsf(c->low[lane]), fabsf(c->high[lane])), at = 1 + level(peak * peak) / 48;
            colour = sets[2][(int)(255 * (at < 0 ? 0 : at > 1 ? 1 : at) + .5f)];
        }
        for (int y = top < 0 ? 0 : (int)top; y < v->height && (float)y < bottom; y++) {
            float covered = fminf(bottom, (float)(y + 1)) - fmaxf(top, (float)y);
            uint32_t here = colour;
            if (d->waveform.mode == GRADIENT) {         /* by how far the row is from the lane's middle: the peaks get the set's end */
                float far = fabsf((float)y + .5f - middle) / (share / 2);
                here = sets[3][(int)(255 * (far > 1 ? 1 : far) + .5f)];
            }
            if (covered > 0) *pixel(v, x, y) += mix(0, here, (uint32_t)(256 * covered + .5f));      /* two lanes may share a pixel */
        }
    }
}

void waveform_paint(dqm *d, View *v) {
    const Waveform *w = &d->waveform;
    for (int age = 0; age < v->width; age++)
        paint(d, v, (v->head - age + v->width) % v->width, (uint64_t)age < w->count ? &w->past[(w->count - 1 - (uint64_t)age) % COLUMNS] : NULL);
}

bool waveform_view(dqm *d, View *v) {
    Waveform *w = &d->waveform;
    if (!w->past) w->past = malloc(COLUMNS * sizeof *w->past);
    if (d->showing[M_WAVEFORM] == 1) w->count = 0;      /* nobody looked, so what's there is from some other time */
    v->head = v->width - 1;
    w->mode = (int)OPTION(d, WAVEFORM_COLOUR);
    return w->past != NULL;
}

void waveform_show(dqm *d) {
    if (d->waveform.mode == (int)OPTION(d, WAVEFORM_COLOUR)) return;
    d->waveform.mode = (int)OPTION(d, WAVEFORM_COLOUR);
    for (int i = 0; i < VIEWS; i++) if (d->views[i].width && d->views[i].meter == M_WAVEFORM) waveform_paint(d, &d->views[i]);
}

void waveform_work(dqm *d, int frames) {
    Waveform *w = &d->waveform;
    int channel = (int)OPTION(d, WAVEFORM_CHANNEL), lanes = channel == 0 ? 2 : 1;      /* both, mid, side, left, right */
    bands_fit(&w->bands, OPTION(d, WAVEFORM_LOW_CROSS), OPTION(d, WAVEFORM_HIGH_CROSS), d->rate);
    if (w->now.lanes != lanes) fresh(w, lanes);
    uint64_t step = (uint64_t)hop(d, (int)(OPTION(d, WAVEFORM_LINKED) ? OPTION(d, SPECTROGRAM_SPEED) : OPTION(d, WAVEFORM_SPEED)));
    uint64_t start = d->worked - (uint64_t)frames;
    const float *left = past(d, 0, frames), *right = past(d, 1, frames);
    for (int i = 0; i < frames; i++) {
        for (int lane = 0; lane < lanes; lane++) {
            float l = left[i], r = right[i], x = channel == 0 ? (lane ? r : l) : channel == 1 ? (l + r) / 2 : channel == 2 ? (l - r) / 2 : channel == 3 ? l : r;
            float parts[3];
            split(&w->bands, w->state[lane], x, parts);
            Column *c = &w->now;
            c->low[lane] = fminf(c->low[lane], x), c->high[lane] = fmaxf(c->high[lane], x);
            for (int k = 0; k < 3; k++) c->bands[lane][k] = fmaxf(c->bands[lane][k], fabsf(parts[k]));
            w->last[lane] = x;
        }
        if ((start + (uint64_t)i + 1) % step) continue;
        Column *done = &w->past[w->count++ % COLUMNS];
        *done = w->now;
        fresh(w, lanes);
        for (int k = 0; k < VIEWS; k++) {
            View *v = &d->views[k];
            if (!v->width || v->meter != M_WAVEFORM) continue;
            v->head = (v->head + 1) % v->width;
            paint(d, v, v->head, done);
        }
    }
}
