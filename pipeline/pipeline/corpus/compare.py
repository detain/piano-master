"""P0.7.4: checks a phone recording against the line-in recording of the same song.

In a room, soft notes are too faint to time one by one. But the rig has played
the same MIDI file into a cable before, and that take is verified. So the phone
take is laid over it, ten seconds at a time, and the shift at which the two
sound most alike is measured for each stretch. Every stretch must agree: lost
sound or a wrong clock would move some of them. A steady rhythm also fits itself
a few beats away, so the song as a whole must fit best where it belongs.

What is compared is where the sound rises, in two dozen frequency bands. That
survives echo, hiss and the phone's own tone colour. Notes are not judged singly;
that the keyboard played what it was sent is what the line-in take showed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from itertools import pairwise

import numpy as np

from pipeline.corpus.align import (
    ATTACK_COMPRESSION,
    ATTACK_FFT_S,
    LINE_IN_PEAK,
    AlignmentConfig,
    AlignmentError,
    ClockMap,
)

BANDS_HZ = np.geomspace(250, 6500, 25)
STEP_S = 0.001
RISE_STEPS = 10
WINDOW_S = 10.0
HOP_S = 5.0
MAX_SHIFT_S = 0.1
MIN_NOTES = 5  # a stretch with fewer has too little to compare
MIN_STRETCHES = 3
# The best shift must beat every other (more than PEAK_WIDTH_S away) by this factor.
# Measured on Fuer Elise through a phone: 2.2 and up, still so 24 dB fainter.
# Other songs laid over it: 1.0 to 1.4 in the middle.
MIN_PEAK_RATIO = 1.5
PEAK_WIDTH_S = 0.025
# Both takes are timed from the same clicks; six real ones were 1.3 to 8.8 ms apart.
MAX_OFFSET_MS = 10.0
COARSE_STEPS = 5  # for placing the song as a whole

DEFAULT_CONFIG = AlignmentConfig()


@dataclass(frozen=True)
class Recording:
    mono: np.ndarray
    sr: int
    clock: ClockMap  # host time -> audio time
    onsets_host_s: np.ndarray
    pitches: np.ndarray


@dataclass(frozen=True)
class ComparisonReport:
    passed: bool
    reason: str
    checked: int  # stretches with enough notes in them
    matched: int  # ... in which the two takes could be laid over each other
    match_rate: float
    bias_ms: float
    residual_p50_ms: float
    residual_p95_ms: float
    residual_max_ms: float
    drift_ppm: float
    final_rate: float
    final_offset: float
    method: str = "line-in"
    reference: str | None = None  # take id of the line-in take

    @property
    def final_map(self) -> ClockMap:
        return ClockMap(self.final_rate, self.final_offset)

    def to_dict(self) -> dict:
        return asdict(self)


def _rises(rec: Recording) -> np.ndarray:
    """(time in ms steps, band): how fast each band is getting louder."""
    n = round(ATTACK_FFT_S * rec.sr)
    hz = np.fft.rfftfreq(n, 1 / rec.sr)
    edges = np.searchsorted(hz, BANDS_HZ)
    bands = [(a, b) for a, b in pairwise(edges) if b > a]
    taper = (np.hanning(n) / (n / 4)).astype(np.float32)
    peak = np.abs(rec.mono).max(initial=0.0)
    sound = np.pad(rec.mono * (LINE_IN_PEAK / peak if peak else 0.0), n // 2).astype(np.float32)
    starts = np.round(np.arange(0, len(rec.mono) / rec.sr, STEP_S) * rec.sr).astype(int)
    level = np.empty((starts.size, len(bands)), np.float32)
    frames = np.lib.stride_tricks.sliding_window_view(sound, n)
    for i in range(0, starts.size, 4000):
        spectrum = np.abs(np.fft.rfft(frames[starts[i:i + 4000]] * taper, axis=1))
        level[i:i + 4000] = np.stack([spectrum[:, a:b].mean(axis=1) for a, b in bands], axis=1)
    level = np.log1p(ATTACK_COMPRESSION * level)
    rise = np.zeros_like(level)
    rise[RISE_STEPS:] = np.maximum(level[RISE_STEPS:] - level[:-RISE_STEPS], 0)
    return rise


def _cut(rises: np.ndarray, first: int, count: int) -> np.ndarray:
    """``count`` rows from ``first`` (zeros outside), each band evened out."""
    out = np.zeros((count, rises.shape[1]), np.float32)
    lo, hi = max(first, 0), min(first + count, len(rises))
    if hi > lo:
        out[lo - first:hi - first] = rises[lo:hi]
    out -= out.mean(axis=0)
    return out / (out.std(axis=0) + 0.02)


def _best_shift(take: np.ndarray, reference: np.ndarray) -> tuple[float, float]:
    """(shift in steps from the start of ``take``, how clearly it is the best one)."""
    size = len(take) + len(reference)
    product = np.fft.rfft(take, size, axis=0) * np.conj(np.fft.rfft(reference, size, axis=0))
    alike = np.fft.irfft(product.sum(axis=1), size)[: len(take) - len(reference) + 1]
    best = int(alike.argmax())
    others = alike[np.abs(np.arange(alike.size) - best) > PEAK_WIDTH_S / STEP_S]
    if alike[best] <= 0 or not 0 < best < alike.size - 1:
        return float(best), 0.0
    before, at, after = alike[best - 1:best + 2]
    bend = before - 2 * at + after
    return best + (0.5 * (before - after) / bend if bend else 0.0), at / max(others.max(), 1e-9)


def _whole_song_shift(rises: np.ndarray, first: int, reference_rises: np.ndarray, reference_first: int, count: int) -> float:
    """How late (s) the song as a whole is in the take, anywhere in the recording."""
    def coarse(x: np.ndarray) -> np.ndarray:
        x = x[: len(x) // COARSE_STEPS * COARSE_STEPS].reshape(-1, COARSE_STEPS, x.shape[1]).mean(axis=1)
        x = x - x.mean(axis=0)
        return x / (x.std(axis=0) + 0.02)

    take, song = coarse(rises), coarse(_cut(reference_rises, reference_first, count))
    size = len(take) + len(song)
    product = np.fft.rfft(take, size, axis=0) * np.conj(np.fft.rfft(song, size, axis=0))
    at = int(np.fft.irfft(product.sum(axis=1), size).argmax())
    if at >= len(take):  # wrapped round: before the recording starts
        at -= size
    return (at * COARSE_STEPS - first) * STEP_S


def stretch_shifts(take: Recording, reference: Recording) -> tuple[np.ndarray, np.ndarray, float]:
    """For each stretch of the song: how late (s) ``take`` is, and how clear that is.
    Last, how late the song as a whole is."""
    if not np.array_equal(take.pitches, reference.pitches):
        raise AlignmentError("the two takes do not hold the same notes")
    rises, reference_rises = _rises(take), _rises(reference)
    on, reference_on = take.onsets_host_s, reference.onsets_host_s
    room = round(MAX_SHIFT_S / STEP_S)
    count = round(WINDOW_S / STEP_S)
    shifts, clear = [], []
    last = max(reference_on[-1] - WINDOW_S + 1.0, reference_on[0])
    for start in np.append(np.arange(reference_on[0], last, HOP_S), last) - 0.2:
        inside = (reference_on >= start) & (reference_on < start + WINDOW_S)
        if inside.sum() < MIN_NOTES:
            continue
        # The PC does not play a file twice at exactly the same moments.
        played = float(np.median(on[inside] - reference_on[inside]))
        there = reference.clock.to_audio(start) / STEP_S
        here = take.clock.to_audio(start + played) / STEP_S
        a, b = round(there), round(here) - room
        shift, ratio = _best_shift(_cut(rises, b, count + 2 * room), _cut(reference_rises, a, count))
        shifts.append(((b + shift - here) - (a - there)) * STEP_S)
        clear.append(ratio)
    whole = _whole_song_shift(
        rises, round(take.clock.to_audio(on[0]) / STEP_S),
        reference_rises, round(reference.clock.to_audio(reference_on[0]) / STEP_S),
        round((reference_on[-1] - reference_on[0]) / STEP_S) + 200,
    )
    return np.array(shifts), np.array(clear), whole


def compare_recordings(
    take: Recording, reference: Recording, cfg: AlignmentConfig = DEFAULT_CONFIG, *, reference_id: str | None = None
) -> ComparisonReport:
    shifts, clear, whole = stretch_shifts(take, reference)
    ok = clear >= MIN_PEAK_RATIO
    bias = float(np.median(shifts[ok])) if ok.any() else 0.0
    off = np.abs(shifts[ok] - bias) * 1000 if ok.any() else np.zeros(1)
    rate = float(ok.mean()) if ok.size else 0.0
    reason = "ok"
    if ok.size < MIN_STRETCHES:
        reason = f"too short to compare with the line-in take ({ok.size} stretches, need {MIN_STRETCHES})"
    elif rate < cfg.min_match_rate:
        reason = (f"only {rate:.0%} of the song could be matched to its line-in take "
                  f"(need {cfg.min_match_rate:.0%})")
    elif abs(whole) > MAX_SHIFT_S:
        reason = f"the song fits its line-in take best {abs(whole):.1f} s away from where the clicks put it"
    elif abs(bias) * 1000 > MAX_OFFSET_MS:
        reason = f"constant offset {bias * 1000:.1f} ms against the line-in take exceeds {MAX_OFFSET_MS:.0f} ms"
    elif off.max() > cfg.tolerance_ms:  # not the percentile: one stretch is ten seconds of music
        reason = f"part of the song is {off.max():.1f} ms away from its line-in take (max {cfg.tolerance_ms} ms)"
    return ComparisonReport(
        passed=reason == "ok", reason=reason, checked=int(ok.size), matched=int(ok.sum()), match_rate=rate,
        bias_ms=bias * 1000,
        residual_p50_ms=float(np.percentile(off, 50)), residual_p95_ms=float(np.percentile(off, 95)),
        residual_max_ms=float(off.max()), drift_ppm=take.clock.drift_ppm,
        final_rate=take.clock.rate, final_offset=take.clock.offset + bias, reference=reference_id,
    )
