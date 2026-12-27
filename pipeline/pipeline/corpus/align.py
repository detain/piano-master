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
MIDI onsets are clustered into chords, mapped into audio time, and matched to
onsets detected in the audio. Only well-spaced clusters are judged: the onset
detector does not know pitch and misses many notes of a fast run, so a note
with close neighbours gets paired with the wrong one and says nothing about
the clocks. Hand-rolled chords are skipped too, as they have no single attack
time.

Three systematic errors are then estimated from the matched notes:

* a constant bias: click path vs played-note path, plus the detector's lag;
* a tilt: each click is only located to a ms or two, which leaves the map a
  few ms off at one end. On real takes the click-only drift ranged from -45 to
  +21 ppm, the drift fitted from all notes from 1 to 15 ppm;
* a bass lag: the detector hears low notes late, more so in dense music.

Bias and tilt belong to the clock and go into the final map. The bass lag is
the detector's fault, so it only corrects the check. To keep the check honest,
each note is judged against a fit made without it. The take passes when enough
of the judged clusters match and the residual spread stays within tolerance
(default 6 ms p95). Failing takes are re-recorded, never hand-fixed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace

import numpy as np

# Spacing that separates a sync click from any playing (seconds of required
# silence around it is the rig's job; this is how far we search for it).
CLICK_SEARCH_WINDOW_S = 0.35
# Minimum click-to-noise energy ratio (linear power) to accept a click.
CLICK_MIN_SNR = 30.0  # ≈ 15 dB
# Fraction of the click's peak energy (above the floor) that marks its attack.
CLICK_ATTACK_FRACTION = 0.05
# Spectral-flux rise (mean dB per mel band) that counts as a note attack. An
# absolute value on purpose: librosa's default is relative to the loudest
# attack in the chunk, which is our own sync click, and that hid soft notes.
# Calibrated on the first two DGX-520 takes (2026-12-27).
ONSET_FLUX_DELTA = 0.5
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


def detect_audio_onsets(
    mono: np.ndarray, sr: int, *, hop: int | None = None, chunk_s: float = 30.0
) -> np.ndarray:
    """Note-attack times (s) in the audio at ~1.3 ms resolution.

    librosa spectral-flux onsets with backtracking to the preceding energy
    minimum (the attack start, not the flux peak). Processed in ``chunk_s``
    chunks with 1 s of padding each side so hour-long takes stay in memory.
    """
    import librosa

    hop = hop or (64 if sr >= 32000 else 32)
    pad = sr
    step = int(chunk_s * sr)
    found: list[np.ndarray] = []
    for core_lo in range(0, len(mono), step):
        core_hi = min(len(mono), core_lo + step)
        lo = max(0, core_lo - pad)
        hi = min(len(mono), core_hi + pad)
        seg = mono[lo:hi].astype(np.float32)
        env = librosa.onset.onset_strength(y=seg, sr=sr, hop_length=hop, n_fft=1024)
        frames = librosa.onset.onset_detect(
            onset_envelope=env, sr=sr, hop_length=hop, units="frames",
            normalize=False, delta=ONSET_FLUX_DELTA,
        )
        if frames.size == 0:  # a long rest; librosa cannot backtrack nothing
            continue
        frames = librosa.onset.onset_backtrack(frames, env)
        t = (lo + frames.astype(np.int64) * hop) / sr
        found.append(t[(t >= core_lo / sr) & (t < core_hi / sr)])
    return np.sort(np.concatenate(found)) if found else np.zeros(0)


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
    # 5.6 ms on well-recorded songs with low notes and big chords.
    tolerance_ms: float = 6.0
    tolerance_percentile: float = 95.0
    # Sanity check, not the accuracy gate: the onset detector's recall — not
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


BASS_BELOW = 60  # MIDI note; the detector's lag grows below middle C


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
    audio_onsets_s: np.ndarray,
    clock: ClockMap,
    click_audio_s: list[float],
    cfg: AlignmentConfig = AlignmentConfig(),
    *,
    pitches: np.ndarray | None = None,
) -> AlignmentReport:
    """Match MIDI note onsets to audio onsets; see module docstring.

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
    audio = np.sort(np.asarray(audio_onsets_s, dtype=float))
    audio = audio[away_from_clicks(audio)]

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
    if audio.size == 0:
        return report(False, "no note onsets detected in the audio")

    idx = np.clip(np.searchsorted(audio, judged), 1, max(1, audio.size - 1))
    left = audio[idx - 1]
    right = audio[np.minimum(idx, audio.size - 1)]
    nearest = np.where(np.abs(judged - left) <= np.abs(right - judged), left, right)
    err = nearest - judged
    ok = np.abs(err) <= cfg.match_window_ms / 1000
    matched = int(ok.sum())
    if matched == 0:
        return report(False, "no MIDI note matched an audio onset — wrong input or bad clicks")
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
        return fail(f"only {rep.match_rate:.0%} of well-spaced notes matched an audio onset "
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
