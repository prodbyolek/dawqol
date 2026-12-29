/* The stereo picture, and how alike both sides are.

   Each sample is a point. What both sides share goes up and down, what's only left goes to the upper left and back. A point lights up
   what it meets, and that fades by itself. By band, low, mid and high are three clouds, so a wide one shows beside a loud narrow one. */
#include "inside.h"

#define LOW 200                 /* Hz: the bands */
#define HIGH 2000
#define HIT .35f                /* how much a point lights up, at 48 kHz */
#define RANGE 40                /* dB from the middle to the edge, with "Log" */
#define LEAST .01f              /* -40 dBFS: what's quieter isn't made any larger for "Always full size", or it would show hiss */
#define FALLS 2                 /* s in which the loudest point of late is down to 1/e */
#define QUIET 1e-9              /* -90 dBFS: from there on down nothing is said about both sides */

enum { GONIOMETER, LISSAJOUS, HALF_CIRCLE };

void stereo_fit(dqm *d) {
    Stereo *s = &d->stereo;
    memset(s->sums, 0, sizeof s->sums);
    memset(s->bands, 0, sizeof s->bands);
    memset(s->state, 0, sizeof s->state);
}

bool stereo_view(View *v) {
    v->planes = calloc((size_t)v->width * (size_t)v->height, 3 * sizeof *v->planes);
    return v->planes;
}

typedef struct { float *planes, x, y, radius; int width, height; } Place;       /* the picture's middle, in px whose middles are whole numbers */

static Place place(const View *v, int kind) {
    float wide = (float)(v->width - 1), high = (float)(v->height - 1);
    Place p = {v->planes, wide / 2, high / 2, fminf(wide, high) / 2, v->width, v->height};
    if (kind == HALF_CIRCLE) p.radius = floorf(fminf(wide / 2, high)), p.y = floorf((high + p.radius) / 2);         /* its base line */
    return p;
}

static inline void hit(const Place *p, int plane, float x, float y, float lit, float much) {
    float across = fminf(fmaxf(p->x + x * p->radius, 0), (float)(p->width - 1)), down = fminf(fmaxf(p->y - y * p->radius, 0), (float)(p->height - 1));
    int i = (int)across, k = (int)down, beside = i + 1 < p->width, below = k + 1 < p->height ? p->width : 0;
    float a = across - (float)i, b = down - (float)k, *at = p->planes + (ptrdiff_t)(plane * p->height + k) * p->width + i;
    at[0] += (lit - at[0]) * much * (1 - a) * (1 - b);
    if (beside) at[1] += (lit - at[1]) * much * a * (1 - b);
    if (below) at[below] += (lit - at[below]) * much * (1 - a) * b;
    if (beside && below) at[below + 1] += (lit - at[below + 1]) * much * a * b;
}

static void draw(dqm *d, const float *left, const float *right, int frames) {
    Stereo *s = &d->stereo;
    int kind = (int)OPTION(d, STEREO_VIEW), planes = OPTION(d, STEREO_COLOUR) ? 3 : 1, count = 0;
    bool curved = OPTION(d, STEREO_SCALE) != 0, full = OPTION(d, STEREO_NORMALIZE) != 0;
    float rises = (float)exp(1000 / (OPTION(d, STEREO_PERSISTENCE) * d->rate)), falls = (float)exp(-1. / (FALLS * d->rate)), much = HIT * fminf(1, 48000.f / (float)d->rate);
    Place places[VIEWS];
    bool again = s->lit > 1e6f, anew = s->planes != planes;
    for (int i = 0; i < VIEWS; i++) {
        View *v = &d->views[i];
        if (!v->width || v->meter != M_STEREO) continue;
        size_t all = 3 * (size_t)v->width * (size_t)v->height;
        if (anew) memset(v->planes, 0, all * sizeof *v->planes);
        else if (again) for (size_t k = 0; k < all; k++) v->planes[k] /= s->lit;
        places[count++] = place(v, kind);
    }
    if (anew) memset(s->state, 0, sizeof s->state);
    if (anew || again) s->lit = 1;
    s->planes = planes;
    bands_fit(&s->cut, LOW, HIGH, d->rate);
    for (int i = 0; i < frames; i++) {
        float l[3] = {left[i]}, r[3] = {right[i]}, size = sqrtf((l[0] * l[0] + r[0] * r[0]) / 2);       /* the middle at full scale is 1 */
        s->lit *= rises;
        s->top = fmaxf(size, s->top * falls);
        float gain = full ? 1 / fmaxf(s->top, LEAST) : 1;
        if (planes == 3) split(&s->cut, s->state[0], left[i], l), split(&s->cut, s->state[1], right[i], r);
        for (int k = 0; k < planes; k++) {
            float power = (l[k] * l[k] + r[k] * r[k]) / 2, by = gain;
            if (power * gain * gain < 1e-10f) continue;         /* silence is no point */
            size = sqrtf(power);
            if (curved) {
                float far = 1 + level(power * gain * gain) / RANGE;
                if (far <= 0) continue;
                by = fminf(far, 1) / size;
            } else if (size * gain > 1) by = 1 / size;
            float x = by * (kind == LISSAJOUS ? l[k] * .70710678f : (r[k] - l[k]) / 2), y = by * (kind == LISSAJOUS ? r[k] * .70710678f : (l[k] + r[k]) / 2);
            if (kind == HALF_CIRCLE && y < 0) x = -x, y = -y;
            for (int j = 0; j < count; j++) hit(&places[j], k, x, y, s->lit, much);
        }
    }
}

void stereo_work(dqm *d, int frames) {
    Stereo *s = &d->stereo;
    const float *left = past(d, 0, frames), *right = past(d, 1, frames);
    double keep = -expm1(-1000 / (OPTION(d, CORRELATION_TIME) * d->rate));
    for (int i = 0; i < frames; i++) {
        double l = left[i], r = right[i];
        s->sums[0] += keep * (l * l - s->sums[0]);
        s->sums[1] += keep * (r * r - s->sums[1]);
        s->sums[2] += keep * (l * r - s->sums[2]);
    }
    if (d->showing[M_STEREO]) draw(d, left, right, frames);
}

void stereo_tick(dqm *d) {      /* the bands, fifty times a second, in the last 85 ms */
    Stereo *s = &d->stereo;
    if (d->ticks % 2) return;
    int size = fourier_size(d, 2), at = 1;
    const Fourier *f = fourier(d, size, HANN);
    const kiss_fft_cpx *z = fourier_both(d, size, HANN, 0, 0);
    if (!f || !z) return;
    double keep = -expm1(-20 / OPTION(d, CORRELATION_TIME)), each = (double)d->rate / size, scale = 1 / (2 * size * f->squares[HANN]);
    for (int band = 0; band < 3; band++) {
        double sums[3] = {0};
        for (; at < size / 2 && (band == 2 || at * each < (band ? HIGH : LOW)); at++) {
            kiss_fft_cpx a = z[at], b = z[size - at];           /* the left side is a + b*, the right one (a - b*) / i */
            float lr = a.r + b.r, li = a.i - b.i, rr = a.i + b.i, ri = b.r - a.r;
            sums[0] += lr * lr + li * li, sums[1] += rr * rr + ri * ri, sums[2] += lr * rr + li * ri;
        }
        for (int k = 0; k < 3; k++) s->bands[band][k] += keep * (sums[k] * scale - s->bands[band][k]);
    }
}

static double alike(const double *sums) { return sums[0] < QUIET || sums[1] < QUIET ? 0 : fmin(fmax(sums[2] / sqrt(sums[0] * sums[1]), -1), 1); }
static double wide(const double *sums) { return sums[0] + sums[1] < QUIET ? 0 : fmin(fmax(.5 - sums[2] / (sums[0] + sums[1]), 0), 1); }
static double to_the_right(const double *sums) { return sums[0] + sums[1] < QUIET ? 0 : (sums[1] - sums[0]) / (sums[0] + sums[1]); }

void stereo_paint(dqm *d, View *v) {
    typedef int32_t Ints __attribute__((vector_size(16)));
    const Stereo *s = &d->stereo;
    if (!v->picture) return;
    int size = v->width * v->height;
    Four colours[3];            /* blue, green, red and alpha, for a px that's fully lit */
    for (int k = 0; k < 3; k++) {
        uint32_t c = s->planes == 3 ? d->colours[M_STEREO][0][k] : d->colours[M_STEREO][1][0];
        colours[k] = (Four){(float)(c & 255), (float)(c >> 8 & 255), (float)(c >> 16 & 255), (float)(c >> 24)};
    }
    float unit = s->lit > 0 ? 1 / s->lit : 0;
    for (int y = 0; y < v->height; y++) {
        const float *low = v->planes + (ptrdiff_t)y * v->width, *mid = low + size, *high = mid + size;
        uint32_t *to = pixel(v, 0, y);
        for (int x = 0; x < v->width; x++) {
            float a = low[x] * unit, b = mid[x] * unit, c = high[x] * unit, all = a + b + c;
            if (all < 1 / 512.f) {
                to[x] = 0;
                continue;
            }
            Four sum = (a * colours[0] + b * colours[1] + c * colours[2]) * ((1 - (1 - a) * (1 - b) * (1 - c)) / all) + .5f;       /* all of them, mixed as much as each is lit */
            Ints whole = __builtin_convertvector(sum, Ints);
            to[x] = (uint32_t)(whole[0] | whole[1] << 8 | whole[2] << 16) | (uint32_t)whole[3] << 24;
        }
    }
}

void stereo_show(dqm *d) {
    const Stereo *s = &d->stereo;
    static const double none[3];
    const double *band[3];
    for (int k = 0; k < 3; k++) band[k] = d->showing[M_STEREO] || d->showing[M_CORRELATION] ? s->bands[k] : none;
    d->out.correlation = alike(s->sums);
    d->out.correlation_low = alike(band[0]), d->out.correlation_mid = alike(band[1]), d->out.correlation_high = alike(band[2]);
    d->out.width_low = wide(band[0]), d->out.width_mid = wide(band[1]), d->out.width_high = wide(band[2]);
    d->out.balance_low = to_the_right(band[0]), d->out.balance_mid = to_the_right(band[1]), d->out.balance_high = to_the_right(band[2]);
    for (int i = 0; i < VIEWS; i++) if (d->views[i].width && d->views[i].meter == M_STEREO) stereo_paint(d, &d->views[i]);
}
