"""Sync-click detection, host→audio clock mapping and alignment verification.

Clock model
-----------
MIDI events are stamped on the host clock (``time.perf_counter`` seconds).
Audio is stamped by sample index. A take has a sync click at its head and its
tail: the rig sends a loud note to the keyboard at known host times, and we
find each click's attack in the audio. Two (host, audio) pairs give a linear
map ``audio_s = rate * host_s + offset`` that absorbs the constant latency of
the keyboard's synth AND the drift between the sound card's sample clock and
the host clock (tens of ppm — ~100 ms over an hour if ignored).

Verification (plan P0.7.2)
--------------------------
MIDI onsets are clustered into chords and mapped into audio time, and the
sharpest treble attack near each is timed in the audio. Only well-spaced
clusters are judged: the search does not know pitch, so a note with close
neighbours could be paired with the wrong one and says nothing about the
clocks. Hand-rolled chords are skipped too, as they have no single attack time.

Three systematic errors are then estimated from the matched notes:

* a constant bias: click path vs played-note path, plus the detector's lag;
* a tilt: each click is only located to a ms or two, which leaves the map a
  few ms off at one end. On real takes the click-only drift ranged from -45 to
  +21 ppm, the drift fitted from all notes from 1 to 15 ppm;
* a bass lag: low notes are heard late, more so in dense music.

Bias and tilt belong to the clock and go into the final map. The bass lag is
the detector's fault, so it only corrects the check. To keep the check honest,
each note is judged against a fit made without it. The take passes when enough
of the judged clusters match and the residual spread stays within tolerance
(default 6 ms p95). Failing takes are re-recorded, never hand-fixed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace

import numpy as np

# Spacing that separates a sync click from any playing (seconds of required
# silence around it is the rig's job; this is how far we search for it).
CLICK_SEARCH_WINDOW_S = 0.35
# Minimum click-to-noise energy ratio (linear power) to accept a click.
CLICK_MIN_SNR = 30.0  # ≈ 15 dB
CLICK_HZ = 4186.0  # C8, the note the rig uses as its click
ROOM_CLICK_BAND_HZ = (3600.0, 4800.0)
CLICK_TONE_RATIO = 8.0  # both clicks' C8 against the quiet parts of the take (18 dB)
# Fraction of the click's peak energy (above the floor) that marks its attack.
CLICK_ATTACK_FRACTION = 0.05
# Timing a note's attack. A note starts with a sharp step in the treble, whatever
# its pitch and however much bass is ringing; following only the note's own
# partials, bass included, was worse. Calibrated on 13 DGX-520 takes, then checked on all 62
# usable ones (2026-12-27, plan section 24).
ATTACK_BAND_HZ = (2000.0, 12000.0)
# A phone in a room: the microphone hisses above 7 kHz (Galaxy S25 Ultra) and
# hardly any of the piano is left there.
PHONE_ATTACK_BAND_HZ = (2000.0, 6500.0)
# Phone recordings are 20 dB quieter than line-in; the search expects line-in levels.
LINE_IN_PEAK = 0.35
ATTACK_FFT_S = 1024 / 48000
ATTACK_RISE_S = 0.010
ATTACK_COMPRESSION = 3000.0  # log(1 + this * amplitude): soft notes count, noise does not
# The analysis window reaches a note before its centre does, so the sharpest rise
# comes this much before the note. Isolated notes: 4.4 and 3.5 ms on two DGX
# takes, 4.0 ms on the simulated keyboard.
ATTACK_LEAD_S = 0.004
# How far the attack must stand out from the median around it. At 99% of the
# places where no note starts it is below 2.2; 95% of real notes are above 3.2.
ATTACK_MIN_RATIO = 2.5
# A sample this close to full scale is clipped; more than this many is distortion.
CLIP_LEVEL = 0.999
MAX_CLIPPED_SAMPLES = 10
# Max plausible sample-clock vs host-clock rate error (parts per million).
MAX_DRIFT_PPM = 1000.0


class AlignmentError(Exception):
    """A take cannot be aligned (missing click, absurd drift, no notes...)."""


@dataclass(frozen=True)
class ClockMap:
    """``audio_s = rate * host_s + offset``."""

    rate: float
    offset: float

    def to_audio(self, host_s):
        """Works for floats and numpy arrays alike."""
        return self.rate * host_s + self.offset

    @property
    def drift_ppm(self) -> float:
        return (self.rate - 1.0) * 1e6

    @staticmethod
    def from_clicks(host_s: list[float], audio_s: list[float]) -> ClockMap:
        """Map from one click (rate fixed at 1) or two (head + tail)."""
        if len(host_s) != len(audio_s) or not host_s:
            raise AlignmentError("need matching host/audio click times")
        if len(host_s) == 1:
            return ClockMap(1.0, audio_s[0] - host_s[0])
        span = host_s[-1] - host_s[0]
        if span <= 0:
            raise AlignmentError("tail click is not after head click")
        rate = (audio_s[-1] - audio_s[0]) / span
        if abs(rate - 1.0) * 1e6 > MAX_DRIFT_PPM:
            raise AlignmentError(
                f"clock drift {abs(rate - 1.0) * 1e6:.0f} ppm is implausible "
                f"(> {MAX_DRIFT_PPM:.0f}) — a click was probably misdetected"
            )
        return ClockMap(rate, audio_s[0] - rate * host_s[0])


def to_mono(audio: np.ndarray) -> np.ndarray:
    a = np.asarray(audio, dtype=np.float64)
    return a.mean(axis=1) if a.ndim == 2 else a


def clipped_samples(audio: np.ndarray) -> int:
    """How many samples (over all channels) sit at full scale."""
    return int(np.count_nonzero(np.abs(audio) >= CLIP_LEVEL))


def detect_click(
    mono: np.ndarray,
    sr: int,
    expected_s: float,
    *,
    window_s: float = CLICK_SEARCH_WINDOW_S,
) -> float:
    """Audio time (s) of the sync click's attack near ``expected_s``.

    Energy envelope (1 ms centred moving average of x²) inside the search
    window; the attack is the first sample whose envelope rises above
    ``floor + 5 % * (peak - floor)``. Raises if nothing clearly louder than
    the floor is there (keyboard muted, wrong input, cable unplugged).
    """
    lo = max(0, int((expected_s - window_s) * sr))
    hi = min(len(mono), int((expected_s + window_s) * sr))
    if hi - lo < sr // 100:
        raise AlignmentError(f"sync click search window at {expected_s:.3f}s is outside the audio")
    seg = mono[lo:hi]
    win = max(1, sr // 1000)
    env = np.convolve(seg * seg, np.ones(win) / win, mode="same")
    floor = float(np.percentile(env, 10))
    peak_i = int(np.argmax(env))
    peak = float(env[peak_i])
    if peak <= max(floor, 1e-12) * CLICK_MIN_SNR:
        raise AlignmentError(
            f"no sync click near {expected_s:.2f}s (peak/floor {peak / max(floor, 1e-12):.1f}x) — "
            "is the keyboard's audio reaching the input and its volume up?"
        )
    threshold = floor + CLICK_ATTACK_FRACTION * (peak - floor)
    # Walk back from the peak to the start of the contiguous rise.
    below = np.nonzero(env[:peak_i] <= threshold)[0]
    i = int(below[-1]) + 1 if below.size else 0
    return (lo + i) / sr


def locate_clicks(
    mono: np.ndarray, sr: int, expected_s: float, gap_s: float, *, search_s: float = 3.0
) -> float:
    """Rough time (s) of the head click when it may be ``search_s`` off ``expected_s``.

    Looks for the C8 of both clicks at once, ``gap_s`` apart, and scores a spot by
    the weaker of the two, so music next to a click cannot be taken for it.
    """
    from scipy.signal import butter, sosfiltfilt

    band = butter(2, [CLICK_HZ * 0.96, CLICK_HZ * 1.04], "bandpass", fs=sr, output="sos")
    hop, width = sr // 200, 4  # 5 ms steps, 20 ms wide
    power = sosfiltfilt(band, mono)[: len(mono) // hop * hop].reshape(-1, hop) ** 2
    level = np.sqrt(np.convolve(power.mean(axis=1), np.ones(width) / width, mode="same"))
    floor = float(np.percentile(level, 20)) + 1e-9

    def at(t: np.ndarray, slack: int) -> np.ndarray:
        i = np.round(t * sr / hop).astype(int)[:, None] + np.arange(-slack, slack + 1)
        return np.where((i >= 0) & (i < level.size), level[np.clip(i, 0, level.size - 1)], 0.0).max(axis=1)

    heads = np.arange(max(0.0, expected_s - search_s), expected_s + search_s, hop / sr)
    score = np.minimum(at(heads, 0), at(heads + gap_s, 10))  # 50 ms: clock drift over a long take
    best = int(score.argmax())
    if score[best] < CLICK_TONE_RATIO * floor:
        raise AlignmentError("the sync clicks were not heard in the recording")
    # The click rings on, in a room for longer: go back to where it began.
    while best > 0 and score[best - 1] >= score.max() * 0.3:
        best -= 1
    return float(heads[best])


def time_room_click(mono: np.ndarray, sr: int, rough_s: float) -> float:
    """Exact time (s) of a click ``locate_clicks`` found, listening near its pitch
    only: other sounds in the room may be louder than the click itself."""
    from scipy.signal import butter, sosfiltfilt

    band = butter(2, ROOM_CLICK_BAND_HZ, "bandpass", fs=sr, output="sos")
    return detect_click(sosfiltfilt(band, mono), sr, rough_s, window_s=0.1)


def find_attacks(
    mono: np.ndarray, sr: int, expected_s: np.ndarray, *, window_s: float = 0.060,
    band_hz: tuple[float, float] = ATTACK_BAND_HZ,
) -> np.ndarray:
    """Audio time (s, 1 ms steps) of the note attack nearest in kind to each expected time.

    Takes the sharpest treble rise within ``window_s`` either side; NaN where
    nothing stands out. A wrong expected time is not hidden by this: the attack
    is then found off-centre, or nowhere.
    """
    hop = max(1, sr // 1000)
    n_fft = 2 ** round(np.log2(ATTACK_FFT_S * sr))
    reach = round(window_s * sr / hop)
    half_rise = max(1, round(ATTACK_RISE_S * sr / hop / 2))
    margin = (reach + half_rise) * hop + n_fft
    padded = np.pad(np.asarray(mono, dtype=np.float32), margin)
    hz = np.fft.rfftfreq(n_fft, 1 / sr)
    band = (hz >= band_hz[0]) & (hz < band_hz[1])
    taper = np.hanning(n_fft).astype(np.float32)
    span = 2 * (reach + half_rise) * hop + n_fft

    found = np.full(len(expected_s), np.nan)
    for i, t in enumerate(expected_s):
        centre = round(float(t) * sr)
        lo = centre + margin - (reach + half_rise) * hop - n_fft // 2
        if lo < 0 or lo + span > padded.size:
            continue
        frames = np.lib.stride_tricks.sliding_window_view(padded[lo:lo + span], n_fft)[::hop]
        amplitude = np.abs(np.fft.rfft(frames * taper, axis=1)[:, band]) / (n_fft / 4)
        level = np.log1p(ATTACK_COMPRESSION * amplitude)
        rise = np.maximum(level[2 * half_rise:] - level[:-2 * half_rise], 0).mean(axis=1)
        best = int(rise.argmax())
        if rise[best] >= ATTACK_MIN_RATIO * (np.median(rise) + 1e-3):
            found[i] = (centre + (best - reach) * hop) / sr + ATTACK_LEAD_S
    return found


def cluster_onsets(onsets_s: np.ndarray, gap_s: float) -> np.ndarray:
    """Group onsets closer than ``gap_s`` to the cluster's first note (chords); return cluster starts."""
    if onsets_s.size == 0:
        return onsets_s
    s = np.sort(onsets_s)
    starts = [s[0]]
    for t in s[1:]:
        if t - starts[-1] > gap_s:
            starts.append(t)
    return np.asarray(starts)


@dataclass(frozen=True)
class AlignmentConfig:
    # P0.7.2. Raised from 5 on 2026-12-26: the onset detector's own error reached
    # 5.6 ms on well-recorded songs with low notes and big chords. (A better one
    # followed on 2026-12-27; the limit stayed.)
    tolerance_ms: float = 6.0
    tolerance_percentile: float = 95.0
    # Sanity check, not the accuracy gate: how many attacks can be heard — not
    # the alignment — sets this. Misalignment is caught by the residual
    # percentile above.
    min_match_rate: float = 0.75
    # Only clusters with this much space before them are judged (and none
    # following within the match window). A sixteenth note at 100 bpm.
    min_spacing_ms: float = 150.0
    min_checked: int = 10  # fewer judged clusters than this proves nothing
    # Fewer matches than this get a constant bias only: with 30 notes the fit
    # invents about 1.2 ms of tilt, with 50 it stays under 1 ms.
    min_fit: int = 50
    max_tilt_ms: float = 10.0  # over the take; more is not click error
    match_window_ms: float = 60.0
    chord_gap_ms: float = 30.0
    max_bias_ms: float = 80.0
    click_guard_s: float = 0.5  # ignore onsets this close to a sync click


@dataclass(frozen=True)
class AlignmentReport:
    passed: bool
    reason: str
    clusters: int  # all note/chord onsets in the take
    checked: int  # the well-spaced ones, which the figures below are about
    matched: int
    match_rate: float
    bias_ms: float
    residual_p50_ms: float
    residual_p95_ms: float
    residual_max_ms: float
    drift_ppm: float  # from the clicks alone; final_rate has the refined value
    tilt_ms: float
    bass_lag_ms_per_octave: float
    final_rate: float
    final_offset: float

    @property
    def final_map(self) -> ClockMap:
        return ClockMap(self.final_rate, self.final_offset)

    def to_dict(self) -> dict:
        return asdict(self)


BASS_BELOW = 60  # MIDI note; attacks are heard later and later below middle C


def _error_terms(times_s: np.ndarray, pitches: np.ndarray) -> np.ndarray:
    """Columns: constant, octaves below middle C, seconds from the middle of the notes."""
    return np.column_stack([
        np.ones(times_s.size),
        np.maximum(0.0, (BASS_BELOW - pitches) / 12),
        times_s - times_s.mean(),
    ])


def _robust_fit(terms: np.ndarray, err: np.ndarray, *, rounds: int = 8) -> np.ndarray:
    """Least squares with outliers down-weighted (Huber)."""
    weight = np.ones(err.size)
    for _ in range(rounds):
        coef = np.linalg.lstsq(terms * weight[:, None], err * weight, rcond=None)[0]
        res = err - terms @ coef
        spread = 1.48 * np.median(np.abs(res - np.median(res))) + 1e-9
        weight = np.sqrt(np.minimum(1.0, 1.5 * spread / np.maximum(np.abs(res), 1e-12)))
    return coef


def _held_out_residuals(terms: np.ndarray, err: np.ndarray, *, folds: int = 5) -> np.ndarray:
    """Each note's error against a fit made from the other folds only."""
    fold = np.arange(err.size) % folds
    res = np.empty(err.size)
    for k in range(folds):
        out = fold == k
        res[out] = err[out] - terms[out] @ _robust_fit(terms[~out], err[~out])
    return res


def verify_alignment(
    midi_onsets_host_s: np.ndarray,
    locate: Callable[[np.ndarray], np.ndarray],
    clock: ClockMap,
    click_audio_s: list[float],
    cfg: AlignmentConfig = AlignmentConfig(),
    *,
    pitches: np.ndarray | None = None,
) -> AlignmentReport:
    """Check MIDI note onsets against the attacks in the audio; see module docstring.

    ``locate`` gives the attack time in the audio (NaN: none heard) near each of
    the expected times it is passed; for real audio that is :func:`find_attacks`.
    ``pitches`` (MIDI numbers, one per onset) enables the bass-lag correction.
    """
    mapped = np.asarray(clock.to_audio(np.asarray(midi_onsets_host_s, dtype=float)))
    note_pitches = np.full(mapped.size, BASS_BELOW) if pitches is None else np.asarray(pitches)

    def away_from_clicks(t: np.ndarray) -> np.ndarray:
        keep = np.ones(t.shape, dtype=bool)
        for c in click_audio_s:
            keep &= np.abs(t - c) > cfg.click_guard_s
        return keep

    order = np.argsort(mapped, kind="stable")
    order = order[away_from_clicks(mapped[order])]
    notes, note_pitches = mapped[order], note_pitches[order]
    clusters = cluster_onsets(notes, cfg.chord_gap_ms / 1000)
    gaps = np.diff(clusters)
    space_before = np.concatenate([[np.inf], gaps]) >= cfg.min_spacing_ms / 1000
    space_after = np.concatenate([gaps, [np.inf]]) > cfg.match_window_ms / 1000
    # A chord rolled over more than the tolerance has no single attack time to test.
    first = np.searchsorted(notes, clusters, side="left")
    end = np.searchsorted(notes, clusters + cfg.chord_gap_ms / 1000, side="right")
    together = notes[end - 1] - clusters <= cfg.tolerance_ms / 1000
    is_judged = space_before & space_after & together
    judged = clusters[is_judged]
    lowest = np.array([note_pitches[a:b].min() for a, b in zip(first, end, strict=True)], dtype=float)[is_judged]

    def report(passed: bool, reason: str, matched: int = 0, bias: float = 0.0,
               res: np.ndarray | None = None, *, tilt: float = 0.0, tilt_ms: float = 0.0,
               middle: float = 0.0, bass_lag: float = 0.0) -> AlignmentReport:
        r = np.abs(res) if res is not None and res.size else np.zeros(1)
        # audio' = audio + bias + tilt * (audio - middle)
        final = ClockMap(clock.rate * (1 + tilt), clock.offset * (1 + tilt) + bias - tilt * middle)
        return AlignmentReport(
            passed=passed,
            reason=reason,
            clusters=int(clusters.size),
            checked=int(judged.size),
            matched=matched,
            match_rate=matched / judged.size if judged.size else 0.0,
            bias_ms=bias * 1000,
            residual_p50_ms=float(np.percentile(r, 50) * 1000),
            residual_p95_ms=float(np.percentile(r, cfg.tolerance_percentile) * 1000),
            residual_max_ms=float(r.max() * 1000),
            drift_ppm=clock.drift_ppm,
            tilt_ms=tilt_ms,
            bass_lag_ms_per_octave=bass_lag * 1000,
            final_rate=final.rate,
            final_offset=final.offset,
        )

    if clusters.size == 0:
        return report(False, "no MIDI notes to verify")
    if judged.size < cfg.min_checked:
        return report(False, f"only {judged.size} well-spaced notes to check timing on (need "
                      f"{cfg.min_checked}) — include some slower single notes or chords")

    err = locate(judged) - judged
    ok = np.abs(err) <= cfg.match_window_ms / 1000  # False for NaN
    matched = int(ok.sum())
    if matched == 0:
        return report(False, "no note heard where the MIDI has one — wrong input or bad clicks")
    err, when = err[ok], judged[ok]
    if matched >= cfg.min_fit:
        terms = _error_terms(when, lowest[ok])
        bias, bass_lag, tilt = (float(v) for v in _robust_fit(terms, err))
        span = float(np.ptp(click_audio_s)) if len(click_audio_s) > 1 else float(np.ptp(when))
        fit = {"tilt": tilt, "tilt_ms": tilt * span * 1000, "middle": float(when.mean()), "bass_lag": bass_lag}
        res = _held_out_residuals(terms, err)
    else:
        bias, fit = float(np.median(err)), {}
        res = err - bias
    rep = report(True, "ok", matched, bias, res, **fit)

    def fail(reason: str) -> AlignmentReport:
        return replace(rep, passed=False, reason=reason)

    if rep.match_rate < cfg.min_match_rate:
        return fail(f"only {rep.match_rate:.0%} of well-spaced notes could be heard in the audio "
                    f"(need {cfg.min_match_rate:.0%})")
    if abs(rep.bias_ms) > cfg.max_bias_ms:
        return fail(f"constant offset {rep.bias_ms:.1f} ms exceeds "
                    f"{cfg.max_bias_ms:.0f} ms — clicks and notes disagree")
    if rep.residual_p95_ms > cfg.tolerance_ms:
        return fail(f"onset error p{cfg.tolerance_percentile:.0f} "
                    f"{rep.residual_p95_ms:.2f} ms > {cfg.tolerance_ms} ms")
    if abs(rep.tilt_ms) > cfg.max_tilt_ms:
        return fail(f"notes drift {rep.tilt_ms:.1f} ms against the clicks over the take "
                    f"(max {cfg.max_tilt_ms:.0f} ms)")
    return rep
