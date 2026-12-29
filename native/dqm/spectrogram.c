/* The spectrogram: a new column for every few milliseconds, with the level of each frequency as its colour.

   Both sides are heard apart and their energies added, so nothing cancels out. Its levels are kept beside the picture.

   The sharper modes move each line's energy to where it really is (reassignment): how the phase turns from one window to a slightly
   other one tells the frequency, and in full focus also the moment. */
#include "inside.h"

#define FLOOR (-100)            /* dB: level 0. Level 255 is 0 dB */
static const Axis axis = {0, 20, 20000};

Axis spectrogram_axis(void) { return axis; }

int hop(const dqm *d, int speed) { return (int)lround(d->rate / 187.5) * (4 >> speed); }

static int length_of(const View *v) { return v->down ? v->height : v->width; }
static int rows_of(const View *v) { return v->down ? v->width : v->height; }

static bool turn(dqm *d, View *v) {     /* everything that depends on which way it runs */
    v->down = OPTION(d, SPECTROGRAM_DIRECTION) != 0;
    int length = length_of(v), rows = rows_of(v);
    if (!v->levels) v->levels = malloc((size_t)length * (size_t)rows);
    Row *row = realloc(v->rows, (size_t)rows * sizeof *row);
    if (row) v->rows = row;
    if (!v->levels || !row) return false;
    memset(v->levels, 0, (size_t)length * (size_t)rows);
    for (int i = 0; i < rows; i++) {    /* low, mid and high share the octaves around 200 Hz and 2 kHz */
        double hz = axis_hz(&axis, (i + .5) / rows), low = fmin(fmax(log2(hz / 200) + .5, 0), 1), high = fmin(fmax(log2(hz / 2000) + .5, 0), 1);
        row[i] = (Row){(float)log2(hz / 1000), high > 0, (int)lround(256 * (high > 0 ? high : low))};
    }
    free(v->energy);
    v->energy = NULL;
    v->span = 0;
    v->head = length - 1;
    return true;
}

static void paint(const dqm *d, const View *v, int column) {
    if (!v->picture) return;
    int rows = rows_of(v);
    const uint8_t *levels = v->levels + (size_t)column * (size_t)rows;
    for (int i = 0; i < rows; i++) {
        const uint32_t (*sets)[256] = d->colours[M_SPECTROGRAM];
        const Row *row = &v->rows[i];
        *(v->down ? pixel(v, i, column) : pixel(v, column, rows - 1 - i)) = mix(sets[row->set][levels[i]], sets[row->set + 1][levels[i]], (uint32_t)row->part);
    }
}

void spectrogram_paint(dqm *d, View *v) { for (int i = 0; i < length_of(v); i++) paint(d, v, i); }

bool spectrogram_view(dqm *d, View *v) {
    if (!turn(d, v)) return false;
    const View *old = NULL;             /* what another size of it shows goes on in this one */
    for (int i = 0; i < VIEWS; i++) if (d->views[i].width && &d->views[i] != v && d->views[i].meter == v->meter && d->views[i].down == v->down) old = &d->views[i];
    if (!old) return true;
    int length = length_of(v), rows = rows_of(v), was = length_of(old), high = rows_of(old);
    for (int age = 0; age < length && age < was; age++) {
        const uint8_t *from = old->levels + (size_t)((old->head - age + was) % was) * (size_t)high;
        uint8_t *to = v->levels + (size_t)(length - 1 - age) * (size_t)rows;
        for (int i = 0; i < rows; i++) {
            int first = (int)((int64_t)i * high / rows), end = (int)((int64_t)(i + 1) * high / rows);
            to[i] = from[first];
            for (int k = first + 1; k < end; k++) to[i] = to[i] > from[k] ? to[i] : from[k];
        }
    }
    return true;
}

static void levels(const dqm *d, View *v, int column, int row, float decibels) {
    float at = (decibels + (float)OPTION(d, SPECTROGRAM_TILT) * v->rows[row].octaves - FLOOR) / -FLOOR, contrast = (float)OPTION(d, SPECTROGRAM_CONTRAST);
    at = at < 0 ? 0 : at > 1 ? 1 : contrast == 1 ? at : powf(at, contrast);
    v->levels[(size_t)column * (size_t)rows_of(v) + (size_t)row] = (uint8_t)(255 * at + .5f);
}

/* Adds each line's energy where it belongs. `rises` and `ramps` are the transforms with the two other windows, `ramps` only for full focus */
static void reassign(const dqm *d, View *v, int size, int step, const kiss_fft_cpx *z, const kiss_fft_cpx *rises, const kiss_fft_cpx *ramps) {
    int rows = rows_of(v), half = v->span / 2;
    float each = (float)d->rate / (float)size, turns = (float)(d->rate / (2 * PI)), scale = (float)(rows / log2(axis.high / axis.low)), least = 1e-12f * (float)size * (float)size;
    for (int k = 1; k < size / 2; k++) {
        kiss_fft_cpx a = z[k], b = z[size - k], c = rises[k], e = rises[size - k], g = {0, 0}, h = {0, 0};
        if (ramps) g = ramps[k], h = ramps[size - k];
        for (int side = 0; side < 2; side++) {          /* the left side, then the right one turned by 90 degrees, which changes nothing here */
            float s = side ? -1 : 1, xr = a.r + s * b.r, xi = a.i - s * b.i, power = xr * xr + xi * xi;
            if (power < least) continue;
            float dr = c.r + s * e.r, di = c.i - s * e.i, hz = (float)k * each - (di * xr - dr * xi) / power * turns;
            if (hz < (float)axis.low) continue;
            int row = (int)(octaves(hz / (float)axis.low) * scale), later = 0;
            if (row >= rows) continue;
            if (ramps) {
                float tr = g.r + s * h.r, ti = g.i - s * h.i;
                later = (int)lroundf((tr * xr + ti * xi) / power / (float)step);
                if (later < -half || later > half) continue;
            }
            size_t slot = (size_t)((v->columns + (uint64_t)(v->span + later)) % (uint64_t)v->span);
            v->energy[slot * (size_t)rows + (size_t)row] += power;
        }
    }
}

static void column(dqm *d, int step, int ago) {
    int mode = (int)OPTION(d, SPECTROGRAM_MODE), size = fourier_size(d, (int)OPTION(d, SPECTROGRAM_WINDOW));
    const Fourier *f = fourier(d, size, BLACKMAN);
    const kiss_fft_cpx *z = fourier_both(d, size, BLACKMAN, ago, 0);
    const kiss_fft_cpx *rises = mode ? fourier_both(d, size, SLOPE, ago, 1) : z, *ramps = mode == 2 ? fourier_both(d, size, RAMP, ago, 2) : NULL;
    if (!f || !z || !rises || (mode == 2 && !ramps)) return;
    if (!mode) {
        float scale = (float)(1 / (f->sums[BLACKMAN] * f->sums[BLACKMAN])), *power = d->windowed;
        for (int k = 0; k <= size / 2; k++) {
            kiss_fft_cpx a = z[k], b = z[(size - k) % size];
            power[k] = (a.r * a.r + a.i * a.i + b.r * b.r + b.i * b.i) * scale;
        }
    }
    float scale = (float)(1 / (2 * size * f->squares[BLACKMAN]));       /* so a tone, whose lines all come together, still reads its level */
    int span = mode == 2 ? 2 * ((size / 2 + step - 1) / step) + 1 : 1;
    for (int i = 0; i < VIEWS; i++) {
        View *v = &d->views[i];
        if (!v->width || v->meter != M_SPECTROGRAM) continue;
        if (v->down != (OPTION(d, SPECTROGRAM_DIRECTION) != 0)) {
            if (!turn(d, v)) continue;
            spectrogram_paint(d, v);
        }
        int rows = rows_of(v), length = length_of(v);
        v->head = (v->head + 1) % length;
        v->columns++;
        if (!mode) {
            if (map_fit(&v->maps[0], axis, rows, size, d->rate)) for (int row = 0; row < rows; row++) levels(d, v, v->head, row, map_level(&v->maps[0], d->windowed, row));
            paint(d, v, v->head);
            continue;
        }
        if (v->span != span) {
            free(v->energy);
            v->energy = calloc((size_t)span * (size_t)rows, sizeof(float));
            v->span = v->energy ? span : 0;
        }
        if (!v->energy) continue;
        size_t newest = (size_t)((v->columns + (uint64_t)(span / 2)) % (uint64_t)span);
        memset(v->energy + newest * (size_t)rows, 0, (size_t)rows * sizeof(float));
        reassign(d, v, size, step, z, rises, ramps);
        for (int back = 0; back <= span / 2 && back < length; back++) {         /* a moment gets the rest of its energy a little later */
            const float *energy = v->energy + (size_t)((v->columns + (uint64_t)(span - back)) % (uint64_t)span) * (size_t)rows;
            int at = (v->head - back + length) % length;
            for (int row = 0; row < rows; row++) levels(d, v, at, row, level(energy[row] * scale));
            paint(d, v, at);
        }
    }
}

void spectrogram_work(dqm *d, int frames) {
    uint64_t step = (uint64_t)hop(d, (int)OPTION(d, SPECTROGRAM_SPEED));
    for (uint64_t end = ((d->worked - (uint64_t)frames) / step + 1) * step; end <= d->worked; end += step) column(d, (int)step, (int)(d->worked - end));
}
