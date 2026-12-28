"""A simulated keyboard + sound card for exercising the rig without hardware.

Renders piano-like tones (harmonic partials, ~2 ms attack, exponential decay)
for every note the rig sends or the "player" plays, onto an audio clock that
deliberately differs from the host clock: a constant synth latency, a sample
clock drift, per-note jitter and a noise floor. The tests use it to prove the
rig recovers the true alignment; ``pipeline corpus play --simulate`` uses it
for a dry run.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from pipeline.corpus.midi_io import RawEvent


@dataclass
class SimulatedKeyboard:
    """Backend implementing the rig's ``CaptureBackend`` protocol in virtual time."""

    sample_rate: int = 48000
    channels: int = 2
    latency_s: float = 0.0123  # keyboard synth: MIDI in -> sound out
    played_latency_s: float = 0.0041  # key press -> sound (local keys)
    drift_ppm: float = 42.0  # sound card clock vs host clock
    jitter_ms: float = 0.3  # per-note sound-onset jitter (std dev)
    noise_db: float = -66.0
    audio_start_host_s: float = 100.0  # host time of audio sample 0
    performance: list[RawEvent] = field(default_factory=list)  # live "player", host-relative
    seed: int = 0

    def __post_init__(self) -> None:
        self._now = 0.0
        self._sent: list[RawEvent] = []
        self._started_at: float | None = None
        self._rng = np.random.default_rng(self.seed)

    # --- CaptureBackend protocol -------------------------------------------------
    def start(self) -> None:
        self._now = self.audio_start_host_s + 0.05
        self._started_at = self._now

    def now(self) -> float:
        return self._now

    def sleep_until(self, host_s: float) -> None:
        self._now = max(self._now, host_s)

    def send(self, data: list[int]) -> float:
        self._sent.append(RawEvent(self._now, "out", list(data)))
        return self._now

    def midi_in_events(self) -> list[RawEvent]:
        assert self._started_at is not None
        return [
            RawEvent(self._started_at + e.t, "in", e.data)
            for e in self.performance
            if self._started_at + e.t <= self._now
        ]

    def host_to_sample_estimate(self, host_s: float) -> float:
        # A rough estimate as the real backend gives it: ignores drift and
        # latency, off by up to ~30 ms.
        return (host_s - self.audio_start_host_s) * self.sample_rate

    def stop(self) -> tuple[np.ndarray, int]:
        sr = self.sample_rate
        n = int((self._now - self.audio_start_host_s + 0.5) * sr)
        rate = 1.0 + self.drift_ppm * 1e-6
        mono = self._rng.normal(0.0, 10 ** (self.noise_db / 20), n)
        for events, latency in ((self._sent, self.latency_s), (self.midi_in_events(), self.played_latency_s)):
            for on_t, off_t, pitch, vel in note_spans(events, self._now):
                jitter = self._rng.normal(0.0, self.jitter_ms / 1000)
                start = (on_t - self.audio_start_host_s) * rate + latency + jitter
                end = (off_t - self.audio_start_host_s) * rate + latency
                render_tone(mono, sr, pitch, vel, start, end)
        audio = np.repeat(mono[:, None], self.channels, axis=1).astype(np.float32)
        return audio, 0

    # --- test hooks --------------------------------------------------------------
    def true_audio_time(self, host_s: float, *, played: bool) -> float:
        rate = 1.0 + self.drift_ppm * 1e-6
        lat = self.played_latency_s if played else self.latency_s
        return (host_s - self.audio_start_host_s) * rate + lat


def note_spans(events: list[RawEvent], end_s: float) -> list[tuple[float, float, int, int]]:
    """(on, off, pitch, velocity) for every note-on in ``events`` (running notes end at ``end_s``)."""
    held: dict[tuple[int, int], tuple[float, int]] = {}
    spans: list[tuple[float, float, int, int]] = []
    for e in sorted(events, key=lambda e: e.t):
        if len(e.data) < 3:
            continue
        kind, ch, pitch, vel = e.data[0] & 0xF0, e.data[0] & 0x0F, e.data[1], e.data[2]
        key = (ch, pitch)
        if kind == 0x90 and vel > 0:
            if key in held:
                on, v = held.pop(key)
                spans.append((on, e.t, pitch, v))
            held[key] = (e.t, vel)
        elif kind in (0x80, 0x90) and key in held:
            on, v = held.pop(key)
            spans.append((on, e.t, pitch, v))
    spans += [(on, end_s, k[1], v) for k, (on, v) in held.items()]
    return spans


def _partials(pitch: int, sr: int) -> list[tuple[int, float]]:
    """(harmonic, amplitude): five strong low ones, plus a few up in the treble as loud,
    next to the rest of the note, as the DGX-520's are at middle velocity."""
    f0 = 440.0 * 2 ** ((pitch - 69) / 12)
    low = [(1, 1.0), (2, 0.5), (3, 0.3), (4, 0.15), (5, 0.08)]
    treble = 0.5 * float(np.interp(pitch, [30, 47, 62, 77], [0.04, 0.08, 0.2, 0.25]))
    high = sorted({round(hz / f0) for hz in (2200, 3000, 4200, 6000, 8500)})
    return [(h, a) for h, a in low + [(h, treble) for h in high if h > 5] if f0 * h < sr / 2]


def render_tone(out: np.ndarray, sr: int, pitch: int, velocity: int, start_s: float, end_s: float) -> None:
    """Adds a piano-ish tone into ``out`` (in place)."""
    i0 = round(float(start_s) * sr)
    if i0 >= len(out):
        return
    i0 = max(i0, 0)
    dur = max(0.05, end_s - start_s) + 0.25  # release tail
    n = min(len(out) - i0, int(dur * sr))
    t = np.arange(n) / sr
    f0 = 440.0 * 2 ** ((pitch - 69) / 12)
    amp = 0.25 * (velocity / 127) ** 1.5
    wave = np.zeros(n)
    for h, a in _partials(pitch, sr):
        wave += a * np.sin(2 * np.pi * f0 * h * t)
    env = np.minimum(1.0, t / 0.002) * np.exp(-t / (0.9 if pitch < 72 else 0.4))
    hold = int(max(0.0, end_s - start_s) * sr)
    if hold < n:
        env[hold:] *= np.exp(-(t[hold:] - t[hold]) / 0.06)
    out[i0 : i0 + n] += amp * wave * env
