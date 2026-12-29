# What dqm takes from others

Files as they were on GitHub on 2026-12-24, apart from one line in dr_wav.h that says "dawqol": an AIFF whose sound has a length below 8 bytes, as a crashed program leaves it, made its reader run for ever. A newer version needs that line again, if it has the same mistake. Their licences are in site/monitor/notices.txt, which the page shows and the loader carries.

| Folder | What | From | Licence |
| --- | --- | --- | --- |
| kissfft | KISS FFT 131.2.0: the Fourier transforms | github.com/mborgerding/kissfft, tag 131.2.0 (7bce4153c6bc8aba2db0e889e576f9d00505cbe1) | BSD-3-Clause |
| dr_libs | dr_wav 0.14.7, dr_flac 0.13.5, dr_mp3 0.7.5: reading songs | github.com/mackron/dr_libs, commit dfbebc36e7a17a0f9511798c1bd77d96f0e74413 | public domain, or MIT-0 |

sha256:

```
4d6bcab46f27d6d0c878e8305d4bdcfe040d52bf6656b9771f04c9fb9902c0ed  kissfft/BSD-3-Clause
a2840585f8411be8e6826a31ef15ae65c950bd74a2437a73b013398a934ad0c6  kissfft/COPYING
dd1731891d0fff0e297198847de39216c5c8b9677ea4fe53160d1f6c74218d40  kissfft/_kiss_fft_guts.h
3e8af99313c7e94f952ac12db46d3d5c5dd4a9bf93e0c32d43efa5fe39724051  kissfft/kiss_fft.c
9d6c7ddf520932c0aad669c86c064a24e571e594681be9f1491c14c9c9c75693  kissfft/kiss_fft.h
f954cb6890ec999f7fbc80cdd1c8c0194bbaeb0f1c27e11bd23450f53871cf8c  kissfft/kiss_fft_log.h
128b651120725e8d55f6b9edf5d44b06dc022b260894eac078c6ff8aa7159561  kissfft/kiss_fftr.c
a0f72c1bddc3126d7a51ad80e965b58f6af77e4419aa882a0b11951e783632a8  kissfft/kiss_fftr.h
dd1c647e6f767f8ff4b2dfae0fed314726600a01e0cf1ef556afddd5fa96ff15  dr_libs/LICENSE
bd569c910a7c465e481fd50af84e2871e81e2154e30ac510d98f953cc0d5a546  dr_libs/dr_flac.h
bd539c0cafee96a73b6075607aa3caae375ca1eda7eeb8479b87b33b16212570  dr_libs/dr_mp3.h
7115438f498ac80d172d5bba9b2802c601688ec2bc607907a991814e5b730c36  dr_libs/dr_wav.h (without that line: b5e762adf507b1d7ed02bc479475b5520a80522f32fa8e25701c4279e50f5969)
```
