/* Puts curves into a picture, a soft glow round them, and one soft shadow under all that's in it.

   Every piece of a curve is a capsule, and a px is lit by how near the nearest one is. So joints are round and never darker, and any
   thickness costs about the same: ten times less than Qt's pens of more than 1 px. */
#include "inside.h"

#define DARKER 2.2              /* a thin line has a thin shadow, so it gets more of it */
enum { MOST = 32 };             /* half px that a shadow reaches at most */

static void *room(Room *r, size_t needs) {
    if (r->size >= needs) return r->at;
    free(r->at);
    r->at = calloc(needs, 1);
    r->size = r->at ? needs : 0;
    return r->at;
}

static inline uint32_t *row(uint32_t *picture, int stride, int y) { return (uint32_t *)((char *)picture + (ptrdiff_t)y * stride); }
static inline uint32_t part(uint32_t a, uint32_t b) { return (a * b + 127) / 255; }     /* a of 255 parts of b */

static inline uint32_t over(uint32_t below, uint32_t colour, uint32_t rest) {           /* colour is premultiplied and lets `rest` through */
    uint32_t rb = (below & 0xff00ff) * rest + 0x800080, ag = (below >> 8 & 0xff00ff) * rest + 0x800080;
    rb = (rb + (rb >> 8 & 0xff00ff)) >> 8 & 0xff00ff;
    ag = (ag + (ag >> 8 & 0xff00ff)) & 0xff00ff00;
    return (rb | ag) + colour;
}

static inline uint32_t of_row(const uint32_t *argb, int count, int k, int height) {        /* one colour, or 256 from the view's top row to its bottom */
    int at = count == 1 ? 0 : (int)(((float)k + .5f) * 256 / (float)height);
    return argb[at > 255 ? 255 : at];
}

typedef struct { int left, right, above, below; } Seen;

static bool seen(const View *v, int width, int height, int x, int y, Seen *s) {         /* what can be seen of the view in the picture */
    if (x <= -v->width || y <= -v->height || x >= width || y >= height) return false;
    s->left = x < 0 ? -x : 0, s->right = v->width < width - x ? v->width : width - x;
    s->above = y < 0 ? -y : 0, s->below = v->height < height - y ? v->height : height - y;
    return true;
}

/* Lights the mask by how near each px is to the curve's pieces: all of it up to `reach - fade` away, nothing from `reach` on, and in
   between a straight fall, or a soft one that goes as its square. `top` gets what was touched of each column, and false is no memory */
static bool capsules(dqm *d, const View *v, int curve, const Seen *s, float reach, float fade, bool soft, uint8_t **mask, int **top) {
    int left = s->left, right = s->right, above = s->above, below = s->below;
    *mask = room(&d->mask, (size_t)v->width * (size_t)v->height);               /* turned on its side: a column lies in one piece. It's zero between two calls */
    *top = room(&d->work, 2 * (size_t)v->width * sizeof **top);
    if (!*mask || !*top) return false;
    int *high = *top, *low = high + v->width;
    for (int i = left; i < right; i++) high[i] = below, low[i] = above;
    const double *xy = v->curves[curve];
    for (int i = 0; i + 1 < v->points[curve]; i++, xy += 2) {
        float ax = (float)xy[0], ay = (float)xy[1], dx = (float)xy[2] - ax, dy = (float)xy[3] - ay, length = dx * dx + dy * dy, by = length > 0 ? 1 / length : 0;
        int x0 = (int)floorf(fminf(ax, ax + dx) - reach), x1 = (int)ceilf(fmaxf(ax, ax + dx) + reach);
        int y0 = (int)floorf(fminf(ay, ay + dy) - reach), y1 = (int)ceilf(fmaxf(ay, ay + dy) + reach);
        x0 = x0 < left ? left : x0, x1 = x1 > right ? right : x1, y0 = y0 < above ? above : y0, y1 = y1 > below ? below : y1;
        if (y0 >= y1) continue;
        for (int c = x0; c < x1; c++) {
            uint8_t *column = *mask + (ptrdiff_t)c * v->height;
            float px = (float)c + .5f - ax;
            if (y0 < high[c]) high[c] = y0;
            if (y1 > low[c]) low[c] = y1;
            for (int k = y0; k < y1; k++) {
                float py = (float)k + .5f - ay, at = (px * dx + py * dy) * by;
                at = at < 0 ? 0 : at > 1 ? 1 : at;
                float ex = px - at * dx, ey = py - at * dy, near = (reach - sqrtf(ex * ex + ey * ey)) / fade;
                near = near < 0 ? 0 : near > 1 ? 1 : near;
                uint8_t lit = (uint8_t)(255 * (soft ? near * near : near) + .5f);
                column[k] = lit > column[k] ? lit : column[k];
            }
        }
    }
    return true;
}

/* Lays what's lit into the picture, in each row's colour and `much` of 255 as strong, and leaves the mask zero again */
static void lay(const View *v, const Seen *s, uint8_t *mask, const int *top, const int *low, uint32_t *picture, int stride, int x, int y,
                const uint32_t *argb, int count, uint32_t much) {
    for (int c = s->left; c < s->right; c++) {
        uint8_t *column = mask + (ptrdiff_t)c * v->height;
        for (int k = top[c]; k < low[c]; k++) {
            if (!column[k]) continue;
            uint32_t colour = of_row(argb, count, k, v->height), alpha = part(column[k], part(colour >> 24, much)), *to = row(picture, stride, y + k) + x + c;
            *to = over(*to, alpha << 24 | part(colour >> 16 & 255, alpha) << 16 | part(colour >> 8 & 255, alpha) << 8 | part(colour & 255, alpha), 255 - alpha);
            column[k] = 0;
        }
    }
}

int dqm_draw(dqm *d, int number, int curve, uint32_t *picture, int stride, int width, int height, int x, int y, double thickness, const uint32_t *argb, int count) {
    const View *v = view(d, number);
    if (!v || curve < 0 || curve > 2 || !v->curves[curve] || !argb || (count != 1 && count != 256)) return -1;
    Seen s;
    if (!seen(v, width, height, x, y, &s)) return 0;
    uint8_t *mask;
    int *top;
    if (!capsules(d, v, curve, &s, (float)fmin(fmax(thickness, .1), 64) / 2 + .5f, 1, false, &mask, &top)) return -1;
    lay(v, &s, mask, top, top + v->width, picture, stride, x, y, argb, count, 255);
    return 0;
}

int dqm_glow(dqm *d, int number, int curve, uint32_t *picture, int stride, int width, int height, int x, int y, double thickness, double strength,
             const uint32_t *argb, int count) {
    const View *v = view(d, number);
    if (!v || curve < 0 || curve > 2 || !v->curves[curve] || !argb || (count != 1 && count != 256)) return -1;
    if (!(strength > 0)) return 0;                      /* also for NaN */
    Seen s;
    if (!seen(v, width, height, x, y, &s)) return 0;
    double t = fmin(fmax(thickness, .1), 64), spread = fmin(3 * t, 24);
    uint8_t *mask;
    int *top;
    if (!capsules(d, v, curve, &s, (float)(t / 2 + spread), (float)spread, true, &mask, &top)) return -1;
    lay(v, &s, mask, top, top + v->width, picture, stride, x, y, argb, count, (uint32_t)(255 * fmin(strength, 1) + .5));
    return 0;
}

int dqm_fill(dqm *d, int number, int curve, uint32_t *picture, int stride, int width, int height, int x, int y, const uint32_t *argb, int count) {
    const View *v = view(d, number);
    if (!v || curve < 0 || curve > 2 || !v->curves[curve] || !argb || (count != 1 && count != 256)) return -1;
    Seen s;
    if (!seen(v, width, height, x, y, &s)) return 0;
    float *top = room(&d->work, (size_t)v->width * sizeof *top);        /* the highest point in each column */
    if (!top) return -1;
    for (int c = s.left; c < s.right; c++) top[c] = (float)v->height;
    const double *xy = v->curves[curve];
    for (int i = 0; i + 1 < v->points[curve]; i++, xy += 2) {
        float ax = (float)xy[0], ay = (float)xy[1], bx = (float)xy[2], by = (float)xy[3], steep = bx > ax ? (by - ay) / (bx - ax) : 0;
        for (int c = ax < (float)s.left ? s.left : (int)ax; c < s.right && (float)c <= bx; c++) {
            float from = ax > (float)c ? ax : (float)c, to = bx < (float)(c + 1) ? bx : (float)(c + 1);
            top[c] = fminf(top[c], bx > ax ? fminf(ay + steep * (from - ax), ay + steep * (to - ax)) : fminf(ay, by));
        }
    }
    for (int k = s.above; k < s.below; k++) {
        uint32_t *to = row(picture, stride, y + k) + x, colour = of_row(argb, count, k, v->height), r = colour >> 16 & 255, g = colour >> 8 & 255, b = colour & 255;
        float most = (float)(colour >> 24) * (1 - ((float)k + .5f) / (float)v->height), low = (float)(k + 1);
        for (int c = s.left; c < s.right; c++) {
            float in = low - top[c];
            uint32_t much = (uint32_t)(most * (in < 0 ? 0 : in > 1 ? 1 : in) + .5f);
            if (much) to[c] = over(to[c], much << 24 | part(r, much) << 16 | part(g, much) << 8 | part(b, much), 255 - much);
        }
    }
    return 0;
}

static void blur(const uint8_t *from, uint8_t *to, ptrdiff_t wide, int w, int h, ptrdiff_t step, const uint16_t *weights, int radius, uint16_t *sums) {
    for (int y = 0; y < h; y++, from += wide, to += wide) {
        for (int x = 0; x < w; x++) sums[x] = (uint16_t)(weights[0] * from[x]);
        for (int j = 1; j <= radius; j++) {
            const uint8_t *before = from - j * step, *after = from + j * step;
            uint16_t by = weights[j];
            for (int x = 0; x < w; x++) sums[x] = (uint16_t)(sums[x] + by * (before[x] + after[x]));
        }
        for (int x = 0; x < w; x++) to[x] = (uint8_t)(sums[x] >> 8);
    }
}

int dqm_shadow(dqm *d, uint32_t *picture, int stride, int width, int height, double size, double strength, uint32_t rgb) {
    if (width < 1 || height < 1) return -1;
    if (!(size > 0) || !(strength > 0)) return 0;
    int w = (width + 1) / 2, h = (height + 1) / 2;      /* it's made half as big, with an empty border */
    ptrdiff_t wide = w + 2 * MOST;
    size_t plane = ((size_t)wide * (size_t)(h + 2 * MOST) + 1) / 2 * 2;
    uint8_t *memory = room(&d->work, 2 * plane + (4 * (size_t)w + 2) * sizeof(uint16_t));
    if (!memory) return -1;
    memset(memory, 0, 2 * plane);
    uint8_t *half = memory + MOST * wide + MOST, *across = half + plane;
    uint16_t *sums = (uint16_t *)(memory + 2 * plane), *mixed = sums + 1, *full = mixed + w + 1, weights[MOST + 1];

    double sigma = fmax(size / 4, .6), total = 0, bell[MOST + 1];       /* its size is about two of them, in whole px */
    int radius = (int)fmin(ceil(2.5 * sigma), MOST), left = 256;
    for (int j = 0; j <= radius; j++) total += (j ? 2 : 1) * (bell[j] = exp(-.5 * j * j / (sigma * sigma)));
    for (int j = radius; j > 0; j--) left -= 2 * (weights[j] = (uint16_t)(256 * bell[j] / total + .5));
    weights[0] = (uint16_t)left;

    for (int y = 0; y < h; y++) {
        const uint32_t *p = row(picture, stride, 2 * y), *q = 2 * y + 1 < height ? row(picture, stride, 2 * y + 1) : p;
        uint8_t *to = half + y * wide;
        for (int x = 0; x < width / 2; x++) to[x] = (uint8_t)(((p[2 * x] >> 24) + (p[2 * x + 1] >> 24) + (q[2 * x] >> 24) + (q[2 * x + 1] >> 24)) >> 2);
        if (width & 1) to[w - 1] = (uint8_t)(((p[width - 1] >> 24) + (q[width - 1] >> 24)) >> 1);
    }
    blur(half, across, wide, w, h, 1, weights, radius, sums);
    blur(across, half, wide, w, h, wide, weights, radius, sums);

    uint32_t dark = (uint32_t)(256 * fmin(strength, 1) * DARKER);
    for (int y = 0; y < height; y++) {
        int at = y - 1;                                 /* it lies 1 px lower */
        const uint8_t *near = half + (at >> 1) * wide, *far = at & 1 ? near + wide : near - wide;
        for (int x = -1; x <= w; x++) mixed[x] = (uint16_t)(3 * near[x] + far[x]);
        for (int x = 0; x < w; x++) full[2 * x] = (uint16_t)(mixed[x - 1] + 3 * mixed[x]), full[2 * x + 1] = (uint16_t)(3 * mixed[x] + mixed[x + 1]);
        uint32_t *to = row(picture, stride, y);
        for (int x = 0; x < width; x++) {               /* everything fits into 16 bits, so eight px go at once */
            uint16_t much = (uint16_t)((uint16_t)(full[x] << 4) * dark >> 16);
            full[x] = much > 255 ? 255 : much;
        }
        for (int x = 0; x < width; x++) {               /* what's there covers it */
            uint16_t much = (uint16_t)(full[x] * (255 - (to[x] >> 24)) + 128);
            full[x] = (uint16_t)((uint16_t)(much + (much >> 8)) >> 8);
        }
        if (rgb == 0) for (int x = 0; x < width; x++) to[x] += (uint32_t)full[x] << 24;
        else if (rgb == 0xFFFFFF) for (int x = 0; x < width; x++) to[x] += full[x] * 0x01010101u;
        else for (int x = 0; x < width; x++) to[x] += (uint32_t)full[x] << 24 | part(full[x], rgb >> 16 & 255) << 16 | part(full[x], rgb >> 8 & 255) << 8 | part(full[x], rgb & 255);
    }
    return 0;
}
