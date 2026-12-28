"""Capture backends: the protocol the rig drives, and the real hardware one.

``HardwareBackend`` needs the optional ``capture`` extra
(``pip install -e ".[capture]"`` → python-rtmidi + sounddevice); everything
else in the corpus package runs without it.
"""

from __future__ import annotations

import contextlib
import threading
import time
from typing import Protocol

import numpy as np

from pipeline.corpus.midi_io import RawEvent

# MIDI realtime / housekeeping messages that never belong in a take.
_IGNORED_STATUS = {0xF8, 0xFA, 0xFB, 0xFC, 0xFE, 0xFF}

# Recording buffer. "low" gave 22 ms on the real line-in, and any longer stall
# of the PC silently lost audio; 0.5 s survived a 300 ms stall. It adds no
# delivery delay, and the sync clicks measure latency anyway.
BUFFER_S = 0.5
# Lost audio shows as the sample count falling behind the clock for good. The
# best of ~1 s of callbacks is steady to under 1 ms on the real line-in.
LEAD_CALLBACKS = 200
LEAD_WINDOW = 3
LOST_AUDIO_S = 0.005


class CaptureError(Exception):
    """Hardware is missing, ambiguous or misbehaving."""


class CaptureBackend(Protocol):
    sample_rate: int
    channels: int

    def start(self) -> None: ...
    def now(self) -> float: ...
    def sleep_until(self, host_s: float) -> None: ...
    def send(self, data: list[int]) -> float: ...
    def midi_in_events(self) -> list[RawEvent]: ...
    def host_to_sample_estimate(self, host_s: float) -> float: ...
    def stop(self) -> tuple[np.ndarray, int]: ...


def count_gaps(leads_s: list[float]) -> int:
    """How many times audio went missing, from the best (samples - clock) of each second."""
    gaps, i = 0, 1
    while i < len(leads_s):
        before = max(leads_s[max(0, i - LEAD_WINDOW):i])
        if before - max(leads_s[i:i + LEAD_WINDOW]) > LOST_AUDIO_S:
            gaps += 1
            i += LEAD_WINDOW  # past the windows that still see this gap
        else:
            i += 1
    return gaps


def _require_midi():
    try:
        import mido
        import rtmidi  # noqa: F401  (mido's backend)
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise CaptureError(
            f"MIDI support missing ({exc.name}) — run: pip install -e \".[capture]\""
        ) from exc
    return mido


def _require_capture_deps():
    try:
        import mido
        import rtmidi  # noqa: F401  (mido's backend)
        import sounddevice
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise CaptureError(
            f"capture dependencies missing ({exc.name}) — run: pip install -e \".[capture]\""
        ) from exc
    return mido, sounddevice


def list_devices() -> dict[str, list[str]]:
    mido, sd = _require_capture_deps()
    apis = sd.query_hostapis()
    audio_in = [
        f"{i}: {d['name']} [{apis[d['hostapi']]['name']}] {d['max_input_channels']}ch "
        f"{int(d['default_samplerate'])}Hz"
        for i, d in enumerate(sd.query_devices())
        if d["max_input_channels"] > 0
    ]
    return {"midi_in": mido.get_input_names(), "midi_out": mido.get_output_names(), "audio_in": audio_in}


def _pick_midi(names: list[str], wanted: str | None, kind: str) -> str:
    candidates = [n for n in names if (wanted or "").lower() in n.lower()] if wanted else [
        n for n in names if "microsoft gs" not in n.lower() and "through" not in n.lower()
    ]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise CaptureError(f"no MIDI {kind} matching {wanted!r}; available: {names or 'none'} "
                           "— is the keyboard on and plugged in?")
    raise CaptureError(f"several MIDI {kind}s match {wanted!r}: {candidates} — pass --midi-{kind} NAME")


def _pick_audio(sd, wanted: str | None) -> int:
    devices = sd.query_devices()
    apis = sd.query_hostapis()
    if wanted is not None and wanted.isdigit():
        idx = int(wanted)
        if idx >= len(devices) or devices[idx]["max_input_channels"] == 0:
            raise CaptureError(f"audio device {idx} is not an input")
        return idx
    matches = [
        i for i, d in enumerate(devices)
        if d["max_input_channels"] > 0 and (wanted or "line in").lower() in d["name"].lower()
    ]
    if not matches:
        raise CaptureError(f"no audio input matching {wanted or 'line in'!r} — plug the keyboard's "
                           "output into line-in, or pass --audio-in (see `pipeline corpus devices`)")
    # Prefer WASAPI (lowest-latency shared mode on Windows), then anything.
    matches.sort(key=lambda i: 0 if "WASAPI" in apis[devices[i]["hostapi"]]["name"] else 1)
    return matches[0]


class KeyboardPort:
    """The MIDI-out half of a backend: the host clock and sending notes on it."""

    _mido = None
    _out = None
    _lock: threading.Lock
    _events: list[RawEvent]

    def now(self) -> float:
        return time.perf_counter()

    def sleep_until(self, host_s: float) -> None:
        while True:
            remaining = host_s - time.perf_counter()
            if remaining <= 0:
                return
            if remaining > 0.003:
                time.sleep(remaining - 0.002)

    def send(self, data: list[int]) -> float:
        t = time.perf_counter()
        self._out.send(self._mido.Message.from_bytes(data))
        with self._lock:
            self._events.append(RawEvent(t, "out", list(data)))
        return t

    def sent_events(self) -> list[RawEvent]:
        with self._lock:
            return [e for e in self._events if e.direction == "out"]


class HardwareBackend(KeyboardPort):
    """Real keyboard over USB MIDI + its audio output on a sound-card input.

    MIDI-in messages are stamped with ``time.perf_counter()`` in the callback;
    the rig's sends are stamped just before they go out. Audio blocks are
    appended from the PortAudio callback; overflows are counted (a dropped
    block breaks alignment, so the rig fails such takes). Windows usually drops
    audio without reporting it, so gaps against the clock are counted as well.
    """

    def __init__(
        self,
        *,
        midi_in: str | None = None,
        midi_out: str | None = None,
        audio_in: str | None = None,
        sample_rate: int = 48000,
        channels: int = 2,
        blocksize: int = 256,
        record_midi_in: bool = True,
    ) -> None:
        self._mido, self._sd = _require_capture_deps()
        self.sample_rate = sample_rate
        self.channels = channels
        self._blocksize = blocksize
        self.midi_out_name = _pick_midi(self._mido.get_output_names(), midi_out, "out")
        self.midi_in_name = (
            _pick_midi(self._mido.get_input_names(), midi_in, "in") if record_midi_in else None
        )
        self._audio_index = _pick_audio(self._sd, audio_in)
        self.audio_in_name = self._sd.query_devices(self._audio_index)["name"]
        self._lock = threading.Lock()
        self._events: list[RawEvent] = []
        self._blocks: list[np.ndarray] = []
        self._marks: list[tuple[float, int]] = []
        self._frames = 0
        self._callbacks = 0
        self._leads: list[float] = []
        self._best_lead = -float("inf")
        self._overflows = 0
        self._stream = None
        self._in = None
        self._out = None

    def _on_audio(self, indata, frames, _time, status) -> None:
        now = time.perf_counter()
        if status.input_overflow:
            self._overflows += 1
        self._blocks.append(indata.copy())
        self._frames += frames
        self._callbacks += 1
        self._best_lead = max(self._best_lead, self._frames / self.sample_rate - now)
        if self._callbacks % LEAD_CALLBACKS == 0:
            self._leads.append(self._best_lead)
            self._best_lead = -float("inf")
        if self._callbacks <= 400 or self._callbacks % 200 == 0:
            self._marks.append((now, self._frames))

    def _on_midi(self, msg) -> None:
        now = time.perf_counter()
        data = msg.bytes()
        if data and data[0] not in _IGNORED_STATUS:
            with self._lock:
                self._events.append(RawEvent(now, "in", data))

    def start(self) -> None:
        try:
            self._out = self._mido.open_output(self.midi_out_name)
            if self.midi_in_name:
                self._in = self._mido.open_input(self.midi_in_name, callback=self._on_midi)
            self._stream = self._sd.InputStream(
                device=self._audio_index,
                channels=self.channels,
                samplerate=self.sample_rate,
                dtype="float32",
                blocksize=self._blocksize,
                latency=BUFFER_S,
                callback=self._on_audio,
            )
            self._stream.start()
            time.sleep(0.3)  # let the stream settle so the first marks are meaningful
            if not self._marks:
                raise CaptureError(f"audio input {self.audio_in_name!r} delivered no data")
        except Exception:
            # MME MIDI ports are exclusive: a leaked port would make every
            # retry in this process fail too.
            self._close_all()
            raise

    def midi_in_events(self) -> list[RawEvent]:
        with self._lock:
            return [e for e in self._events if e.direction == "in"]

    def host_to_sample_estimate(self, host_s: float) -> float:
        k = np.median([frames - t * self.sample_rate for t, frames in self._marks])
        return host_s * self.sample_rate + float(k)

    def _close_all(self) -> None:
        """Closes stream and ports, each independently, so one failure never leaks the rest."""
        stream, self._stream = self._stream, None
        ports, self._in, self._out = (self._in, self._out), None, None
        try:
            if stream is not None:
                try:
                    stream.stop()
                finally:
                    stream.close()
        finally:
            for port in ports:
                if port is not None:
                    with contextlib.suppress(Exception):  # best effort; keep closing the rest
                        port.close()

    def stop(self) -> tuple[np.ndarray, int]:
        self._close_all()
        audio = np.concatenate(self._blocks) if self._blocks else np.zeros((0, self.channels), np.float32)
        return audio, self._overflows + count_gaps(self._leads)
