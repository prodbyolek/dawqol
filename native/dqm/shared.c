/* What a copy of the plugin "dawqol Monitor" writes into its memory, read by somebody who believes none of it: any program of this person can
   write there, too. What's where stands in shared.h.

   The plugin puts each block into a ring, and says when it was called. Whoever reads comes every few ms, copies what's new, and looks
   afterwards whether all of that was still there. DAWs call in bursts, so the frames get an even clock of their own here, which never says
   that a frame was before it came. A DAW that exports runs away from that clock, and nothing of an export is handed over. */
#include "inside.h"
#include "shared.h"

enum { FILLED = 2, OFFLINE = 2, PLAYING = 2 };  /* a slot's state, VST3's mode for an export, and its bit for a DAW that plays */
#define MS 1000000.0            /* in ns, like every time here */
#define SOON (20 * MS)          /* a look that comes later than this after the one before was held up */
#define STANDS (150 * MS)       /* one that gets no sound for so long doesn't run. DAWs leave out a call or two while somebody clicks */
#define STEADY (100 * MS)       /* one that runs for so long is in step with the clock */
#define AHEAD (300 * MS)        /* what's further ahead than this stays where it is, until the clock has come closer */
#define AWAY (600 * MS)         /* sound that's so far ahead is an export that the DAW doesn't call one */
#define SLOWS (200 * MS)        /* and that's over when it hasn't been faster than the clock for so long */
#define EARLY (20 * MS)         /* a call that comes so much sooner than it's due isn't what makes it faster */
#define AFTER 3.0               /* s of sound after an export that are no playback: FL plays a short one by itself then */
#define RELAXED(of) atomic_load_explicit(&(of), memory_order_relaxed)

void shared_start(Follow *f, uint64_t owner, uint64_t instance) { *f = (Follow){.owner = owner, .instance = instance}; }

static bool is_ours(const Follow *f, const SharedSlot *s) {
    return atomic_load_explicit(&s->owner, memory_order_acquire) == f->owner && atomic_load_explicit(&s->state, memory_order_acquire) == FILLED
        && __atomic_load_n(&s->instance, __ATOMIC_RELAXED) == f->instance;
}

static const SharedSlot *find(Follow *f, const Shared *all) {
    const SharedHead *h = &all->head;
    if (h->magic != SHARED_MAGIC || h->version != SHARED_VERSION || h->head_bytes != sizeof *h || h->slot_bytes != sizeof(SharedSlot)
        || h->slots != SHARED_SLOTS || h->ring_frames != SHARED_RING) return NULL;
    for (unsigned i = 0; i < SHARED_SLOTS; i++) {       /* it's mostly where it was */
        unsigned place = (f->place + i) % SHARED_SLOTS;
        if (is_ours(f, &all->slots[place])) return f->place = place, &all->slots[place];
    }
    return NULL;
}

static double length(const Follow *f, uint64_t frames) { return (double)frames * 1e9 / f->rate; }
static double time_of(const Follow *f, uint64_t frame) { return f->zero + length(f, frame - f->base); }

static void anew(Follow *f, uint64_t frames, uint32_t last, double called) {    /* the next frame is the first one that counts */
    f->read = f->seen = f->base = frames;
    f->zero = called + length(f, last);
    f->fast = 0;
}

static void is(Follow *f, Taken *t, int what, double until) {
    if (what != RUNS) f->begun = 0;
    t->is = f->is = what;
    t->until = f->until = (int64_t)until;
}

/* The sound from f->read to `end`, as it still was there. False: it's gone */
static bool copied(Follow *f, const Shared *all, const SharedSlot *s, uint64_t end, float (*room)[2]) {
    uint64_t size = end - f->read, at = f->read % SHARED_RING, turn = SHARED_RING - at;
    if (size > SHARED_RING) return false;
    const float (*ring)[2] = all->rings[s - all->slots];
    memcpy(room, ring + at, (size < turn ? size : turn) * sizeof *room);
    if (size > turn) memcpy(room + turn, ring, (size - turn) * sizeof *room);
    atomic_thread_fence(memory_order_acquire);
    return f->read + SHARED_RING >= RELAXED(s->reserved) && is_ours(f, s);
}

void shared_take(Follow *f, const void *memory, int64_t now, float (*room)[2], Taken *t) {
    const Shared *all = memory;
    const SharedSlot *s = find(f, all);
    bool met = f->met;
    *t = (Taken){.plays = -1};
    f->met = false;
    if (!s) return;

    uint32_t epoch = atomic_load_explicit(&s->epoch, memory_order_acquire), channels = __atomic_load_n(&s->channels, __ATOMIC_RELAXED);
    double rate;
    __atomic_load(&s->rate, &rate, __ATOMIC_RELAXED);
    atomic_thread_fence(memory_order_acquire);
    if (epoch & 1 || RELAXED(s->epoch) != epoch) {      /* the DAW is changing it right now, so all of it counts as it was at the last look. Or it died there */
        if (met && (double)(now - f->looked) < STANDS) f->met = true, t->is = f->is, t->until = f->until;
        return;
    }
    uint64_t frames = atomic_load_explicit(&s->frames, memory_order_acquire), rendered = RELAXED(s->rendered);
    if (!(rate >= 8000 && rate <= 768000) || channels < 1 || channels > 2 || frames > RELAXED(s->reserved) || (met && frames < f->seen)) return;
    uint32_t last = RELAXED(s->last), flags = __atomic_load_n(&s->flags, __ATOMIC_RELAXED);
    double called = clock_when(RELAXED(s->called_at), now), passed = (double)(now - f->looked);
    f->looked = now;
    f->met = true;

    /* An export that the DAW marks: in the setup, or in the last block, which says nothing any more when it's long ago */
    if (RELAXED(s->setup_mode) == OFFLINE || (RELAXED(s->block_mode) == OFFLINE && (double)now - called < AHEAD)) {
        f->exports = true;
        is(f, t, EXPORTS, (double)now);
        return;
    }
    f->zero -= passed * .0005;  /* 0.5 ms in a second: the DAW's clock isn't quite the computer's, and one hiccup shouldn't count for ever */
    if (!met || f->exports || rate != f->rate || rendered > f->read) {  /* the last one: an export that came and went between two looks */
        if (f->exports) f->after = frames + (uint64_t)(AFTER * rate);
        f->rate = rate;
        f->exports = false;
        if (!met) f->begun = 0;
        anew(f, frames, last, called);
    }
    if (rendered && rendered + (uint64_t)(AFTER * rate) > f->after) f->after = rendered + (uint64_t)(AFTER * rate);     /* also before anybody followed it */
    t->rate = (int)lround(rate);
    t->plays = flags ? !!(flags & PLAYING) : -1;

    /* The clock. The first new frame may have come as late as the last call, unless this look was held up: then only the last block is sure */
    if (frames > f->seen) {
        uint64_t from = passed < SOON ? f->seen : frames - last;
        f->zero = fmax(f->zero, called - length(f, from - f->base));
        f->seen = frames;
    }

    /* An export that nobody marks */
    double end = time_of(f, frames), ahead = end - (double)now;
    if (!f->fast && ahead > AWAY) f->fast = now, f->from = frames;
    if (f->fast) {
        if (length(f, frames - f->from) > (double)(now - f->fast) + EARLY) f->fast = now, f->from = frames;
        if ((double)(now - f->fast) > SLOWS) anew(f, frames, last, called), f->after = frames + (uint64_t)(AFTER * rate);    /* the next look goes on from here */
        is(f, t, EXPORTS, (double)now);
        return;
    }

    if (-ahead > STANDS) {      /* FL calls a plugin that's switched off with nothing, Live says that it doesn't use it */
        bool off = RELAXED(s->active) && (!RELAXED(s->processing) || (double)now - clock_when(RELAXED(s->empty_at), now) < STANDS);
        is(f, t, off ? OFF : UNCALLED, end);
        return;
    }
    if (!f->begun) f->begun = now, f->first = frames;
    t->steady = (double)(now - f->begun) >= STEADY && length(f, frames - f->first) > STEADY * .8;
    is(f, t, RUNS, end);

    if (ahead > AHEAD) {        /* a DAW with a long buffer fills all of it at once */
        double due = ((double)now + AHEAD - time_of(f, f->read)) * rate / 1e9;
        uint64_t some = due > 0 ? (uint64_t)due : 0;
        if (some < frames - f->read) frames = f->read + some;
    }
    if (!copied(f, all, s, frames, room)) {     /* whoever reads was held up for longer than the ring lasts */
        f->read = f->seen;
        return;
    }
    t->pcm = room;
    t->frames = (int)(frames - f->read);
    t->time = (int64_t)time_of(f, f->read);
    t->held = f->read < f->after;
    f->read = frames;
}

#ifdef DQM_CHECKED
/* For the tests: one look at a time that's made up, by a reader that starts over when it's another copy. Returns the sound. What it said:
   what the copy does, the rate, how many frames, when the first one was, whether it's in step, and whether it comes right after an export */
DQM_SHOWN const void *dqm_look(const void *memory, uint64_t owner, uint64_t instance, int64_t now, double said[6]) {
    static Follow f;
    static float room[SHARED_RING][2];
    Taken t;
    if (f.owner != owner || f.instance != instance) shared_start(&f, owner, instance);
    shared_take(&f, memory, now, room, &t);
    said[0] = t.is, said[1] = t.rate, said[2] = t.frames, said[3] = (double)t.time, said[4] = t.steady, said[5] = t.held;
    return t.pcm;
}
#endif
