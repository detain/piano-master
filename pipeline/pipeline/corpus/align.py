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
onsets detected in the audio. One constant bias (the difference between the
click path and the played-note path, plus the detector's own lag) is taken as
the median error and folded into the final map. The take passes when enough
clusters match and the residual spread stays within tolerance (default 5 ms
p95). Failing takes are re-recorded, never hand-fixed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

import numpy as np

# Spacing that separates a sync click from any playing (seconds of required
# silence around it is the rig's job; this is how far we search for it).
CLICK_SEARCH_WINDOW_S = 0.35
# Minimum click-to-noise energy ratio (linear power) to accept a click.
CLICK_MIN_SNR = 30.0  # ≈ 15 dB
# Fraction of the click's peak energy (above the floor) that marks its attack.
CLICK_ATTACK_FRACTION = 0.05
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

    def shifted(self, seconds: float) -> ClockMap:
        return ClockMap(self.rate, self.offset + seconds)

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
            onset_envelope=env, sr=sr, hop_length=hop, backtrack=True, units="frames"
        )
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
    tolerance_ms: float = 5.0  # P0.7.2: onsets within 5 ms
    tolerance_percentile: float = 95.0
    # Sanity check, not the accuracy gate: dense passages hide quiet notes
    # under louder sustained ones, so the onset detector's recall — not the
    # alignment — sets this (simulated dense material: 86-98%). Misalignment
    # is caught by the residual percentile below. Recalibrate on real takes.
    min_match_rate: float = 0.75
    match_window_ms: float = 60.0
    chord_gap_ms: float = 30.0
    max_bias_ms: float = 80.0
    click_guard_s: float = 0.5  # ignore onsets this close to a sync click


@dataclass(frozen=True)
class AlignmentReport:
    passed: bool
    reason: str
    clusters: int
    matched: int
    match_rate: float
    bias_ms: float
    residual_p50_ms: float
    residual_p95_ms: float
    residual_max_ms: float
    drift_ppm: float
    final_rate: float
    final_offset: float

    @property
    def final_map(self) -> ClockMap:
        return ClockMap(self.final_rate, self.final_offset)

    def to_dict(self) -> dict:
        return asdict(self)


def verify_alignment(
    midi_onsets_host_s: np.ndarray,
    audio_onsets_s: np.ndarray,
    clock: ClockMap,
    click_audio_s: list[float],
    cfg: AlignmentConfig = AlignmentConfig(),
) -> AlignmentReport:
    """Match MIDI note onsets to audio onsets; see module docstring."""
    mapped = np.asarray(clock.to_audio(np.asarray(midi_onsets_host_s, dtype=float)))

    def away_from_clicks(t: np.ndarray) -> np.ndarray:
        keep = np.ones(t.shape, dtype=bool)
        for c in click_audio_s:
            keep &= np.abs(t - c) > cfg.click_guard_s
        return t[keep]

    clusters = cluster_onsets(away_from_clicks(mapped), cfg.chord_gap_ms / 1000)
    audio = np.sort(away_from_clicks(np.asarray(audio_onsets_s, dtype=float)))

    def report(passed: bool, reason: str, matched: int = 0, bias: float = 0.0,
               res: np.ndarray | None = None) -> AlignmentReport:
        r = np.abs(res) if res is not None and res.size else np.zeros(1)
        final = clock.shifted(bias)
        return AlignmentReport(
            passed=passed,
            reason=reason,
            clusters=int(clusters.size),
            matched=matched,
            match_rate=matched / clusters.size if clusters.size else 0.0,
            bias_ms=bias * 1000,
            residual_p50_ms=float(np.percentile(r, 50) * 1000),
            residual_p95_ms=float(np.percentile(r, cfg.tolerance_percentile) * 1000),
            residual_max_ms=float(r.max() * 1000),
            drift_ppm=clock.drift_ppm,
            final_rate=final.rate,
            final_offset=final.offset,
        )

    if clusters.size == 0:
        return report(False, "no MIDI notes to verify")
    if audio.size == 0:
        return report(False, "no note onsets detected in the audio")

    idx = np.clip(np.searchsorted(audio, clusters), 1, max(1, audio.size - 1))
    left = audio[idx - 1]
    right = audio[np.minimum(idx, audio.size - 1)]
    nearest = np.where(np.abs(clusters - left) <= np.abs(right - clusters), left, right)
    err = nearest - clusters
    ok = np.abs(err) <= cfg.match_window_ms / 1000
    matched = int(ok.sum())
    if matched == 0:
        return report(False, "no MIDI note matched an audio onset — wrong input or bad clicks")
    bias = float(np.median(err[ok]))
    res = err[ok] - bias
    rep = report(True, "ok", matched, bias, res)
    if rep.match_rate < cfg.min_match_rate:
        return report(False, f"only {rep.match_rate:.0%} of notes matched an audio onset "
                      f"(need {cfg.min_match_rate:.0%})", matched, bias, res)
    if abs(rep.bias_ms) > cfg.max_bias_ms:
        return report(False, f"constant offset {rep.bias_ms:.1f} ms exceeds "
                      f"{cfg.max_bias_ms:.0f} ms — clicks and notes disagree", matched, bias, res)
    if rep.residual_p95_ms > cfg.tolerance_ms:
        return report(False, f"onset error p{cfg.tolerance_percentile:.0f} "
                      f"{rep.residual_p95_ms:.2f} ms > {cfg.tolerance_ms} ms", matched, bias, res)
    return rep
