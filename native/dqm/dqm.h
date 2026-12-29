/* dqm, dawqol's measuring library: it hears one program, measures it, and draws the meters' curves and pictures.

   Everything that others may use stands here. dawqol/dqm.py is the only one that does. Colours are ARGB32 as Qt has them. */
#ifndef DQM_H
#define DQM_H

#include <stdint.h>

#ifdef _WIN32
#define DQM_SHOWN __declspec(dllexport)
#else
#define DQM_SHOWN __attribute__((visibility("default")))
#endif

#define DQM_API 4
typedef struct dqm dqm;

DQM_SHOWN int         dqm_api(void);
DQM_SHOWN int64_t     dqm_now(void);            /* ns, Windows' performance counter. Python's perf_counter_ns is another clock */
DQM_SHOWN const char *dqm_names(void);          /* what dqm_frame and dqm_file write, all doubles, in order: "rate,channels,momentary,..." */
DQM_SHOWN const char *dqm_hearing_names(void);  /* the same for dqm_heard */
DQM_SHOWN dqm        *dqm_new(void);
DQM_SHOWN void        dqm_free(dqm *);
DQM_SHOWN int         dqm_set(dqm *, const char *key, double value);  /* into the list's range. -1: a key it doesn't know, or no number */
DQM_SHOWN double      dqm_get(dqm *, const char *key);                /* NaN: a key it doesn't know */

/* pcm: float32, interleaved. t_ns: when its first frame was. flags: 1 a gap before it, 2 silent (pcm may be NULL), 4 a render, of which
   nothing counts, 8 the DAW says whether it plays, 16 it does, 32 it has only just exported: unless it plays, that's no playback,
   64 it's the plugin's sound (Audio Monitor's plugin, dawqol Monitor).
   Returns how many frames had room. One thread at a time pushes, a listener's or a test's; everything else is for the one that draws. */
DQM_SHOWN int         dqm_push(dqm *, const float *pcm, int frames, int channels, int rate, int64_t t_ns, int flags);
DQM_SHOWN int         dqm_frame(dqm *, int64_t now_ns, void *numbers, int bytes); /* works through what's older than 30 ms. -1: another size */
DQM_SHOWN int         dqm_reset(dqm *, int what);                     /* 1 integrated, LRA and maxima (-1 while "keep" is on), 2 held peaks */

DQM_SHOWN int         dqm_view(dqm *, int meter, int width, int height); /* device px. Its number, or -1. meter: its place in meters.json */
DQM_SHOWN int         dqm_bind(dqm *, int view, void *memory, int stride); /* where a view that has a picture writes it */
DQM_SHOWN int         dqm_drop(dqm *, int view);
DQM_SHOWN int         dqm_head(dqm *, int view);                      /* the newest column of a picture that's written round and round */
DQM_SHOWN double      dqm_where(dqm *, int view, double hz);          /* where a frequency is on the view's axis, in device px from the left or the top */
DQM_SHOWN double      dqm_hz(dqm *, int view, double at);             /* and back */
DQM_SHOWN int         dqm_colours(dqm *, int meter, int set, const uint32_t *argb, int count); /* sets 0-3, premultiplied. Colours what's there anew */
DQM_SHOWN int         dqm_points(dqm *, int view, int part, double *xy, int most); /* a curve as it is now, in the view's px: how many points */
DQM_SHOWN int         dqm_freeze(dqm *, int on);      /* 1: holds the spectrum's last 3 s as part 2 of every Spectrum view, 0: lets go. -1: no Spectrum is shown */
/* dqm_points, dqm_draw and dqm_fill take part 2 for a Spectrum view: no points while nothing is held. A new rate or Detail lets go */
/* They draw into an ARGB32 picture, premultiplied, of width x height. The curve: its view's corner lies at x, y, and nothing is
   touched outside of the view or the picture. argb: count 1 for one colour, or 256 from the view's top row to its bottom, not
   premultiplied. Another count is -1. The fill goes below a curve: all of argb would be at the view's top, nothing is at its bottom.
   The shadow goes under all that's in the picture, in rgb: 0xRRGGBB. */
DQM_SHOWN int         dqm_draw(dqm *, int view, int part, uint32_t *picture, int stride, int width, int height, int x, int y,
                               double thickness, const uint32_t *argb, int count);
DQM_SHOWN int         dqm_fill(dqm *, int view, int part, uint32_t *picture, int stride, int width, int height, int x, int y,
                               const uint32_t *argb, int count);
DQM_SHOWN int         dqm_shadow(dqm *, uint32_t *picture, int stride, int width, int height, double size, double strength, uint32_t rgb);
/* dqm_glow lights what's round a curve, as dqm_draw takes it, to lie under it: strength 0-1 of argb, gone min(3 x thickness, 24) px further */
DQM_SHOWN int         dqm_glow(dqm *, int view, int part, uint32_t *picture, int stride, int width, int height, int x, int y,
                               double thickness, double strength, const uint32_t *argb, int count);
DQM_SHOWN int         dqm_file(const char *utf8, const volatile int *stop, void *numbers, int bytes); /* 0, 1 stopped, -1 can't be read */
/* Audio Monitor's streaming check: what a service does to a playback. mode 0 "peak": turns up only until the true peak reaches the ceiling
   (Spotify Normal and Quiet, Apple), 1 "limiter": turns up all the way and limits what goes over the ceiling (Spotify Loud), 2 "down": only
   turns down. dB, above 0 up, below 0 down; NaN when integrated isn't a number. left[0]: dB it stays quieter than the target,
   left[1]: dB the limiter takes off */
DQM_SHOWN double      dqm_streaming(double integrated, double true_peak, double target, int mode, double ceiling, double left[2]);

DQM_SHOWN int         dqm_hear(dqm *, uint32_t pid);                  /* starts three threads: the capture, the look at Windows' sessions, the plugin's reader */
DQM_SHOWN int         dqm_deaf(dqm *);                                /* ends them, within a second */
DQM_SHOWN int         dqm_heard(dqm *, void *hearing, int bytes);     /* the two peaks are the highest since the last call */
DQM_SHOWN int         dqm_device(dqm *, int which, char *utf8, int bytes); /* the name of the DAW's output in Windows (0), or of the usual one (1). bytes: at least 800 */
DQM_SHOWN int         dqm_everything(dqm *, int on);                  /* 1: all that the usual output plays, instead of only the DAW's sound */
/* The copy of the plugin that counts: the name of its memory, and whose it is there. An owner of 0: none. It counts until this is called
   again, also after another dqm_hear. -1: such a long name can't be right */
DQM_SHOWN int         dqm_follow(dqm *, const char *memory, uint64_t owner, uint64_t instance);

#endif
