"""MIDI side of the capture rig: raw event logs, aligned MIDI, playback schedules."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import mido
import numpy as np

# 1 beat = 1 s (tempo 1_000_000 µs) at 10_000 ticks/beat → 0.1 ms per tick.
ALIGNED_TICKS_PER_BEAT = 10_000
ALIGNED_TEMPO = 1_000_000


@dataclass(frozen=True)
class RawEvent:
    """One MIDI message on the host clock. ``direction`` is ``in`` (from the
    keyboard) or ``out`` (sent by the rig)."""

    t: float
    direction: str
    data: list[int]


def is_note_on(data: list[int]) -> bool:
    return len(data) >= 3 and (data[0] & 0xF0) == 0x90 and data[2] > 0


def note_on_times(events: list[RawEvent]) -> np.ndarray:
    return np.asarray([e.t for e in events if is_note_on(e.data)], dtype=float)


def note_on_pitches(events: list[RawEvent]) -> np.ndarray:
    """MIDI note numbers, in the same order as ``note_on_times``."""
    return np.asarray([e.data[1] for e in events if is_note_on(e.data)], dtype=int)


def write_raw_events(path: Path, events: list[RawEvent]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for e in events:
            f.write(json.dumps({"t": round(e.t, 9), "dir": e.direction, "data": e.data}) + "\n")


def read_raw_events(path: Path) -> list[RawEvent]:
    out: list[RawEvent] = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                d = json.loads(line)
                out.append(RawEvent(float(d["t"]), d["dir"], list(d["data"])))
    return out


def write_aligned_midi(path: Path, events: list[tuple[float, list[int]]]) -> None:
    """Writes ``(audio_seconds, bytes)`` channel messages as a type-0 MIDI file
    whose time zero is audio sample 0 (0.1 ms resolution)."""
    mid = mido.MidiFile(type=0, ticks_per_beat=ALIGNED_TICKS_PER_BEAT)
    track = mido.MidiTrack()
    mid.tracks.append(track)
    track.append(mido.MetaMessage("set_tempo", tempo=ALIGNED_TEMPO, time=0))
    last_tick = 0
    for t, data in sorted(events, key=lambda x: x[0]):
        if not data or data[0] < 0x80 or data[0] >= 0xF0:
            continue  # only channel voice messages belong in the ground truth
        tick = max(0, round(float(t) * ALIGNED_TICKS_PER_BEAT))
        try:
            msg = mido.Message.from_bytes(data)
        except ValueError:
            continue
        track.append(msg.copy(time=max(0, tick - last_tick)))
        last_tick = max(last_tick, tick)
    track.append(mido.MetaMessage("end_of_track", time=0))
    mid.save(str(path))


def read_aligned_note_ons(path: Path) -> list[tuple[float, int, int]]:
    """(seconds, pitch, velocity) for every note-on in an aligned MIDI file."""
    out: list[tuple[float, int, int]] = []
    t = 0.0
    for msg in mido.MidiFile(str(path)):
        t += msg.time
        if msg.type == "note_on" and msg.velocity > 0:
            out.append((t, msg.note, msg.velocity))
    return out


def playback_schedule(midi_path: Path) -> list[tuple[float, list[int]]]:
    """``(seconds_from_start, bytes)`` for every channel message in a MIDI file,
    honouring its tempo map. Meta and SysEx messages are dropped."""
    try:
        mid = mido.MidiFile(str(midi_path))
    except (OSError, ValueError, EOFError) as exc:
        raise ValueError(f"cannot read MIDI file {midi_path}: {exc}") from exc
    out: list[tuple[float, list[int]]] = []
    t = 0.0
    for msg in mid:  # iteration yields delta times in seconds, tempo-aware
        t += msg.time
        if not msg.is_meta and msg.type != "sysex":
            out.append((t, msg.bytes()))
    return out
