/* A meter set from its first day to its last: its settings, the sound that comes in, and the walk through it.

   One thread pushes, another one draws. Between them there's a ring without a lock. What the thread that draws works through is always
   30 ms old: sound arrives in lumps of 10 ms, and a picture that shows all there is would stumble along with them. */
#include "inside.h"

#ifdef __SSE2__
#include <emmintrin.h>
#endif

#define SECOND 1000000000LL
#define MS 1000000LL
#define OLD (30 * MS)           /* what's younger waits */
#define JUMP (50 * MS)          /* sound that comes this much later than it should has a gap before it */
#define LONGEST (5 * SECOND)    /* a longer break isn't caught up on. It's enough to end a playback */
#define PATIENCE (200 * MS)     /* when nothing comes for so long, there's silence */

int dqm_api(void) { return DQM_API; }

#define NAME(name, start) "," #name
const char *dqm_names(void) {
    static const char names[] = DQM_NUMBERS(NAME);
    return names + 1;       /* without the first comma */
}
const char *dqm_hearing_names(void) {
    static const char names[] = DQM_HEARING(NAME);
    return names + 1;
}
#undef NAME

static const struct { const char *key; double least, most, normal; } known[OPTIONS] = {
#define ROW(name, key, least, most, normal) {key, least, most, normal},
    DQM_OPTIONS(ROW)
#undef ROW
};

static int option(const char *key) {
    for (int i = 0; i < OPTIONS; i++) if (!strcmp(known[i].key, key)) return i;
    return -1;
}

int dqm_set(dqm *d, const char *key, double value) {
    int i = option(key);
    if (i < 0 || !isfinite(value)) return -1;
    d->options[i] = fmin(fmax(value, known[i].least), known[i].most);
    return 0;
}

double dqm_get(dqm *d, const char *key) {
    int i = option(key);
    return i < 0 ? NAN : d->options[i];
}

dqm *dqm_new(void) {
    dqm *d = calloc(1, sizeof *d);
    if (!d) return NULL;
#define BEGIN(name, start) d->out.name = start;
    DQM_NUMBERS(BEGIN)
#undef BEGIN
    for (int i = 0; i < OPTIONS; i++) d->options[i] = known[i].normal;
    peaks_new(d);
    return d;
}

void dqm_free(dqm *d) {
    if (!d) return;
    dqm_deaf(d);
    for (int i = 0; i < VIEWS; i++) dqm_drop(d, i);
    spectrum_forget(d);
    fourier_free(d);
    free(d->waveform.past);
    free(d->mask.at);
    free(d->work.at);
    free(d);
}

/* ---- the views: what's drawn, how big ---- */

View *view(dqm *d, int number) { return number >= 0 && number < VIEWS && d->views[number].width ? &d->views[number] : NULL; }

int dqm_view(dqm *d, int meter, int width, int height) {
    if (meter < 0 || meter >= METERS || width < 1 || height < 1 || width > 16384 || height > 16384) return -1;
    int number = 0;
    while (number < VIEWS && d->views[number].width) number++;
    if (number == VIEWS) return -1;
    View *v = &d->views[number];
    int curves = meter == M_SPECTRUM ? 3 : meter == M_LOUDNESS ? 2 : meter == M_SCOPE;
    for (int i = 0; i < curves; i++) {
        v->curves[i] = malloc((2 * (size_t)width + 2) * 2 * sizeof(double));
        if (!v->curves[i]) {
            while (i--) free(v->curves[i]);
            *v = (View){0};
            return -1;
        }
    }
    v->meter = meter, v->width = width, v->height = height;
    d->showing[meter]++;
    if ((meter == M_SPECTROGRAM && !spectrogram_view(d, v)) || (meter == M_WAVEFORM && !waveform_view(d, v)) || (meter == M_STEREO && !stereo_view(v))) {
        dqm_drop(d, number);
        return -1;
    }
    return number;
}

int dqm_drop(dqm *d, int number) {
    View *v = view(d, number);
    if (!v) return -1;
    d->showing[v->meter]--;
    free(v->curves[0]);
    free(v->curves[1]);
    free(v->curves[2]);
    free(v->maps[0].edges);
    free(v->maps[1].edges);
    free(v->levels);
    free(v->rows);
    free(v->energy);
    free(v->planes);
    *v = (View){0};
    return 0;
}

static void paint(dqm *d, View *v) {
    if (v->picture && v->meter == M_SPECTROGRAM) spectrogram_paint(d, v);
    if (v->picture && v->meter == M_WAVEFORM) waveform_paint(d, v);
    if (v->picture && v->meter == M_STEREO) stereo_paint(d, v);
}

int dqm_bind(dqm *d, int number, void *memory, int stride) {
    View *v = view(d, number);
    if (!v || !memory || stride < 4 * v->width) return -1;
    v->picture = memory;
    v->stride = stride;
    for (int y = 0; y < v->height; y++) memset(pixel(v, 0, y), 0, 4 * (size_t)v->width);
    paint(d, v);
    return 0;
}

int dqm_head(dqm *d, int number) {
    const View *v = view(d, number);
    return v ? v->head : -1;
}

int dqm_colours(dqm *d, int meter, int set, const uint32_t *argb, int count) {
    if (meter < 0 || meter >= METERS || set < 0 || set > 3 || count < 0 || count > 256) return -1;
    memcpy(d->colours[meter][set], argb, (size_t)count * sizeof *argb);
    for (int i = 0; i < VIEWS; i++) if (d->views[i].width && d->views[i].meter == meter) paint(d, &d->views[i]);
    return 0;
}

int dqm_points(dqm *d, int number, int part, double *xy, int most) {
    const View *v = view(d, number);
    if (!v || part < 0 || part > 2 || !v->curves[part]) return 0;
    int n = v->points[part] < most ? v->points[part] : most;
    if (n <= 0) return 0;
    memcpy(xy, v->curves[part], (size_t)n * 2 * sizeof(double));
    return n;
}

double dqm_where(dqm *d, int number, double hz) {
    const View *v = view(d, number);
    if (!v || (v->meter != M_SPECTRUM && v->meter != M_SPECTROGRAM)) return NAN;
    Axis axis = v->meter == M_SPECTRUM ? spectrum_axis(d) : spectrogram_axis();
    double at = axis_at(&axis, hz);
    return v->meter == M_SPECTRUM || v->down ? at * v->width : (1 - at) * v->height;    /* low is left, or at the bottom */
}

double dqm_hz(dqm *d, int number, double at) {
    const View *v = view(d, number);
    if (!v || (v->meter != M_SPECTRUM && v->meter != M_SPECTROGRAM)) return NAN;
    Axis axis = v->meter == M_SPECTRUM ? spectrum_axis(d) : spectrogram_axis();
    return axis_hz(&axis, v->meter == M_SPECTRUM || v->down ? at / v->width : 1 - at / v->height);
}

/* ---- the thread that pushes ---- */

/* Notes when the sound from here on was, unless the last note still tells it. False: there's no room for one */
static bool note(dqm *d, uint64_t at, int channels, int rate, int64_t time, int flags) {
    uint32_t marked = atomic_load_explicit(&d->marked, memory_order_relaxed);
    const Mark *last = &d->marks[(marked - 1) % MARKS];
    int gap = 0, plays = flags & 8 ? !!(flags & 16) : -1;
    bool held = !!(flags & 32), plugin = !!(flags & 64);
    if (marked) {
        int64_t late = time - last->time - (int64_t)((double)(at - last->at) * 1e9 / last->rate);
        gap = (flags & 1 && late > 0) || late > JUMP;
        if (!gap && rate == last->rate && channels == last->channels && plays == last->plays && held == last->held && plugin == last->plugin && at - last->at < 256 && llabs(late) < MS) return true;
    }
    if (marked - atomic_load_explicit(&d->taken, memory_order_acquire) == MARKS) return false;
    d->marks[marked % MARKS] = (Mark){at, time, rate, channels, gap, plays, held, plugin};
    atomic_store_explicit(&d->marked, marked + 1, memory_order_release);
    if (gap) atomic_fetch_add(&d->gaps, 1);
    return true;
}

int dqm_push(dqm *d, const float *pcm, int frames, int channels, int rate, int64_t t_ns, int flags) {
    if (frames <= 0 || channels < 1 || rate < 8000 || rate > 768000) return 0;
    if (flags & 4) return frames;
    uint64_t at = atomic_load_explicit(&d->written, memory_order_relaxed);
    int room = (int)(RING - (at - atomic_load_explicit(&d->read, memory_order_acquire)));
    int fit = frames < room ? frames : room;
    if (fit && !note(d, at, channels, rate, t_ns, flags)) fit = 0;
    if (fit < frames) atomic_fetch_add(&d->overruns, 1);
    for (int i = 0; i < fit; i++) {
        float *to = d->ring[(at + (uint64_t)i) % RING];
        const float *from = pcm && !(flags & 2) ? pcm + (size_t)i * (size_t)channels : NULL;
        to[0] = from ? clean(from[0]) : 0;
        to[1] = from ? clean(from[channels > 1]) : 0;
    }
    atomic_store_explicit(&d->written, at + (uint64_t)fit, memory_order_release);
    return fit;
}

/* ---- the thread that draws ---- */

static void fit(dqm *d, int rate) {
    if (d->rate) d->earlier += (double)d->worked / d->rate;
    d->rate = rate;
    d->worked = 0;
    d->tick = (rate + 50) / 100;
    d->filled = 0;
    memset(d->past, 0, sizeof d->past);
    peaks_fit(d);
    loudness_fit(d);
    spectrum_forget(d);
    waveform_fit(d);
    scope_fit(d);
    stereo_fit(d);
    lights_fit(d);              /* Audio Monitor's mix lights */
    key_fit(d);                 /* and its key */
}

static void work(dqm *d, const float (*pcm)[2], int frames) {   /* at most a tick's. Without pcm it's silence */
    bool keyed = d->showing[M_SPECTRUM] && OPTION(d, SPECTRUM_KEY);     /* Audio Monitor's "Key and note" */
    for (int i = 0; i < frames; i++) {
        size_t at = (d->worked + (uint64_t)i) & (PAST - 1);
        d->past[0][at] = d->past[0][at + PAST] = pcm ? pcm[i][0] : 0;
        d->past[1][at] = d->past[1][at + PAST] = pcm ? pcm[i][1] : 0;
    }
    d->worked += (uint64_t)frames;
    d->done += (uint64_t)frames;
    peaks_work(d, frames);
    loudness_work(d, frames);
    lights_work(d, frames);
    if (d->showing[M_SPECTROGRAM]) spectrogram_work(d, frames);
    if (d->showing[M_WAVEFORM]) waveform_work(d, frames);
    stereo_work(d, frames);
    if (keyed) key_work(d, frames);
    if ((d->filled += frames) < d->tick) return;
    d->filled = 0;
    d->ticks++;
    peaks_tick(d);
    loudness_tick(d);
    lights_tick(d);
    if (keyed) key_tick(d);
    if (d->showing[M_STEREO] || d->showing[M_CORRELATION]) stereo_tick(d);
}

static int due(const dqm *d, int64_t until, uint64_t most) {    /* how many of the next frames are older than that, up to the tick's end */
    double frames = ceil((double)(until - d->since) * d->rate / 1e9) - (double)d->done;
    if (frames <= 0) return 0;
    uint64_t left = (uint64_t)(d->tick - d->filled), least = most < left ? most : left;
    return frames < (double)least ? (int)frames : (int)least;
}

static bool silence(dqm *d, int64_t to, int64_t until) {        /* up to there, as far as that's due. True: all of it is done */
    for (;;) {
        int64_t left = llround((double)(to - next(d)) * d->rate / 1e9);
        if (left <= 0) return true;
        int frames = due(d, until, (uint64_t)left);
        if (!frames) return false;
        work(d, NULL, frames);
    }
}

/* What hasn't come by then is silence. But when the listening thread is late, the computer is busy, and it still brings what's missing. After a second nobody waits for that */
static int64_t quiet_until(const dqm *d, int64_t until) {
    int64_t asked = atomic_load_explicit(&d->asked, memory_order_acquire) - OLD;
    return d->ears && until - asked > PATIENCE && until - asked < SECOND ? asked : until;
}

static void walk(dqm *d, int64_t until) {
    int64_t quiet = quiet_until(d, until);      /* before it looks what there is */
    uint64_t read = atomic_load_explicit(&d->read, memory_order_relaxed), written = atomic_load_explicit(&d->written, memory_order_acquire);
    uint32_t taken = atomic_load_explicit(&d->taken, memory_order_relaxed), marked = atomic_load_explicit(&d->marked, memory_order_acquire);
    while (read != written) {
        const Mark *mark = taken != marked ? &d->marks[taken % MARKS] : NULL;
        if (mark && mark->at == read) {
            if (mark->gap && d->rate) {
                if (mark->time - next(d) > PATIENCE) loudness_plays(d, -1, false);
                if (mark->time - next(d) > LONGEST) d->since = mark->time - LONGEST, d->done = 0;
                if (!silence(d, mark->time, until)) break;
            }
            if (mark->rate != d->rate) fit(d, mark->rate);
            d->channels = mark->channels;
            d->from_plugin = mark->plugin;
            d->since = mark->time, d->done = 0;
            loudness_plays(d, mark->plays, mark->held);
            d->waiting = false;
            atomic_store_explicit(&d->taken, ++taken, memory_order_release);
            continue;
        }
        uint64_t end = mark && mark->at < written ? mark->at : written, turn = RING - read % RING;
        int frames = due(d, until, end - read < turn ? end - read : turn);
        if (!frames) break;
        work(d, (const float (*)[2])d->ring[read % RING], frames);
        atomic_store_explicit(&d->read, read += (uint64_t)frames, memory_order_release);
    }
    /* Nothing came for a while: from then on it's silence that goes by. When nobody looked for longer, only from the last look on */
    if (read == written && d->rate && (d->waiting || quiet - next(d) > PATIENCE)) {
        int64_t from = quiet - next(d) > SECOND ? d->looked : next(d);
        if (quiet > from && quiet - from <= SECOND) {
            d->since = from, d->done = 0;
            d->waiting = true;
            loudness_plays(d, -1, false);       /* nobody says anything any more */
            silence(d, quiet, quiet);
        }
    }
    d->looked = quiet;
}

static void show(dqm *d) {      /* what's only worked out once for each picture */
    peaks_show(d);
    if (d->showing[M_SPECTRUM]) spectrum_show(d);
    if (d->showing[M_WAVEFORM]) waveform_show(d);
    stereo_show(d);
    if (d->showing[M_SCOPE]) scope_show(d);
    else d->out.pitch_hz = d->out.pitch_sure = 0;
    key_show(d);
    for (int i = 0; i < VIEWS; i++) {
        View *v = &d->views[i];
        if (!v->width) continue;
        if (v->meter == M_LOUDNESS) loudness_curves(d, v);
        if (v->meter == M_SPECTRUM) spectrum_curves(d, v);
        if (v->meter == M_SCOPE) scope_curves(d, v);
    }
}

int dqm_frame(dqm *d, int64_t now_ns, void *numbers, int bytes) {
    if (bytes != (int)sizeof(Numbers)) return -1;
#ifdef __SSE2__
    unsigned before = _mm_getcsr();
    _mm_setcsr(before | 0x8040);        /* what's too small to matter counts as 0. Otherwise the silence after a sound costs ten times as much */
#endif
    walk(d, now_ns - OLD);
    if (d->rate) show(d);
#ifdef __SSE2__
    _mm_setcsr(before);
#endif
    d->out.rate = d->rate;
    d->out.channels = d->channels;
    d->out.worked_seconds = d->earlier + (d->rate ? (double)d->worked / d->rate : 0);
    d->out.gaps = atomic_load(&d->gaps);
    d->out.overruns = atomic_load(&d->overruns);
    memcpy(numbers, &d->out, sizeof(Numbers));
    return 0;
}

int dqm_reset(dqm *d, int what) {
    if (what & 2) peaks_let_go(d);
    if (what & 1) lights_reset(d);      /* also while "keep" is on */
    return what & 1 && !loudness_reset(d) ? -1 : 0;
}
