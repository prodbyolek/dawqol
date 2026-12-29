/* Audio Monitor's streaming check: what a service does to a playback, after its integrated loudness and its true peak.

   Every service turns a song that's louder than its target down. A quieter one: "peak" turns it up only until the true peak reaches the
   ceiling (Spotify Normal and Quiet, Apple Music), "limiter" turns it up all the way and limits what goes over the ceiling (Spotify Loud),
   "down" leaves it as it is (YouTube, SoundCloud, Tidal, Amazon Music, Deezer). Spotify's own example: a -20 LUFS track with a -5 dBTP
   peak goes up 4 dB. */
#include "inside.h"

enum { MODE_PEAK, MODE_LIMITER, MODE_DOWN };

double dqm_streaming(double integrated, double true_peak, double target, int mode, double ceiling, double left[2]) {
    double spare[2];
    if (!left) left = spare;
    left[0] = left[1] = NAN;
    if (!isfinite(integrated) || isnan(true_peak) || !isfinite(target) || !isfinite(ceiling) || mode < MODE_PEAK || mode > MODE_DOWN) return NAN;
    double change = target - integrated;
    left[0] = left[1] = 0;
    if (change <= 0) return change;
    if (mode == MODE_LIMITER) {
        left[1] = fmax(0, true_peak + change - ceiling);
        return change;
    }
    double up = mode == MODE_PEAK ? fmin(change, fmax(0, ceiling - true_peak)) : 0;
    left[0] = change - up;
    return up;
}
