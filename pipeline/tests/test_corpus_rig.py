"""P0.7 capture rig: alignment maths, corpus store, and the full rig driven by
a simulated keyboard (synth latency + sample-clock drift + jitter), so the
whole capture → align → verify → store path is proven without hardware."""

from __future__ import annotations

import json
from pathlib import Path

import mido
import numpy as np
import pytest

from pipeline.corpus import store
from pipeline.corpus.align import (
    AlignmentConfig,
    AlignmentError,
    ClockMap,
    cluster_onsets,
    detect_click,
    verify_alignment,
)
from pipeline.corpus.midi_io import (
    RawEvent,
    note_on_times,
    playback_schedule,
    read_aligned_note_ons,
    read_raw_events,
    write_aligned_midi,
    write_raw_events,
)
from pipeline.corpus.rig import CLICK_NOTE, play_batch, record_take, reverify_take
from pipeline.corpus.simulate import SimulatedKeyboard, render_tone

SR = 48000

# --------------------------------------------------------------------------- align


def test_clock_map_from_two_clicks_recovers_rate_and_offset():
    m = ClockMap.from_clicks([10.0, 610.0], [0.5, 0.5 + 600.0 * (1 + 40e-6)])
    assert m.drift_ppm == pytest.approx(40.0, abs=1e-6)
    assert m.to_audio(10.0) == pytest.approx(0.5)


def test_clock_map_single_click_has_unit_rate():
    m = ClockMap.from_clicks([3.0], [1.25])
    assert m.rate == 1.0 and m.to_audio(4.0) == pytest.approx(2.25)


def test_clock_map_rejects_implausible_drift():
    with pytest.raises(AlignmentError, match="ppm"):
        ClockMap.from_clicks([0.0, 100.0], [0.0, 101.0])


def test_detect_click_is_submillisecond():
    audio = np.random.default_rng(0).normal(0, 1e-4, SR * 3)
    render_tone(audio, SR, CLICK_NOTE, 127, 1.2345, 1.31)
    assert detect_click(audio, SR, 1.1) == pytest.approx(1.2345, abs=0.001)


def test_detect_click_raises_when_silent():
    audio = np.random.default_rng(0).normal(0, 1e-4, SR * 3)
    with pytest.raises(AlignmentError, match="no sync click"):
        detect_click(audio, SR, 1.0)


def test_cluster_onsets_groups_chords():
    assert cluster_onsets(np.array([1.0, 1.01, 1.02, 1.5, 2.0, 2.025]), 0.03).tolist() == [1.0, 1.5, 2.0]


def _grid(n=200, step=0.25):
    return 2.0 + np.arange(n) * step


def test_verify_alignment_passes_and_removes_constant_bias():
    midi = _grid()
    audio = midi + 0.0071 + np.random.default_rng(1).normal(0, 0.0008, midi.size)
    rep = verify_alignment(midi, audio, ClockMap(1.0, 0.0), [])
    assert rep.passed, rep.reason
    assert rep.bias_ms == pytest.approx(7.1, abs=0.3)
    assert rep.final_map.offset == pytest.approx(0.0071, abs=3e-4)


def test_verify_alignment_fails_on_jitter_beyond_tolerance():
    midi = _grid()
    audio = midi + np.random.default_rng(2).uniform(-0.02, 0.02, midi.size)
    rep = verify_alignment(midi, audio, ClockMap(1.0, 0.0), [])
    assert not rep.passed and "p95" in rep.reason


def test_verify_alignment_fails_when_notes_are_missing_from_audio():
    midi = _grid()
    rep = verify_alignment(midi, midi[::3], ClockMap(1.0, 0.0), [])
    assert not rep.passed and "matched" in rep.reason


def test_verify_alignment_ignores_onsets_near_clicks():
    midi = _grid(20)
    audio = np.concatenate([midi, [0.5, 0.52]])
    rep = verify_alignment(midi, audio, ClockMap(1.0, 0.0), [0.5])
    assert rep.passed and rep.clusters == 20


# --------------------------------------------------------------------------- midi_io


def test_aligned_midi_round_trip_is_sub_millisecond(tmp_path: Path):
    events = [(0.12345, [0x90, 60, 100]), (0.5, [0x80, 60, 0]), (1.98765, [0x91, 64, 30]), (2.0, [0xFE])]
    write_aligned_midi(tmp_path / "a.mid", events)
    ons = read_aligned_note_ons(tmp_path / "a.mid")
    assert [(p, v) for _, p, v in ons] == [(60, 100), (64, 30)]  # 0xFE (active sensing) dropped
    assert [t for t, _, _ in ons] == pytest.approx([0.12345, 1.98765], abs=0.00006)  # 0.1 ms ticks


def test_playback_schedule_honours_tempo_changes(tmp_path: Path):
    mid = mido.MidiFile(ticks_per_beat=480)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    tr.append(mido.MetaMessage("set_tempo", tempo=500_000, time=0))  # 120 bpm
    tr.append(mido.Message("note_on", note=60, velocity=90, time=480))  # 0.5 s
    tr.append(mido.MetaMessage("set_tempo", tempo=1_000_000, time=0))  # 60 bpm
    tr.append(mido.Message("note_off", note=60, velocity=0, time=480))  # +1.0 s
    mid.save(tmp_path / "t.mid")
    sched = playback_schedule(tmp_path / "t.mid")
    assert [round(t, 6) for t, _ in sched] == [0.5, 1.5]


def test_playback_schedule_rejects_garbage(tmp_path: Path):
    (tmp_path / "bad.mid").write_bytes(b"not midi")
    with pytest.raises(ValueError, match="cannot read MIDI"):
        playback_schedule(tmp_path / "bad.mid")


def test_raw_events_round_trip(tmp_path: Path):
    ev = [RawEvent(1.000000001, "in", [0x90, 60, 1]), RawEvent(2.5, "out", [0xB0, 64, 127])]
    write_raw_events(tmp_path / "r.jsonl", ev)
    assert read_raw_events(tmp_path / "r.jsonl") == ev


# --------------------------------------------------------------------------- store


def test_take_id_and_manifest_latest_entry_wins(tmp_path: Path):
    from datetime import UTC, datetime

    tid = store.new_take_id("batch", "Für Elise (op. 59)!", datetime(2026, 12, 10, 1, 2, 3, tzinfo=UTC))
    assert tid == "20261210T010203Z-batch-f-r-elise-op-59"
    base = {"take_id": tid, "recorded_utc": "x", "verified_utc": "y", "mode": "batch",
            "duration_s": 1800.0, "notes": 10, "alignment": None}
    store.append_manifest(tmp_path, {**base, "status": "failed", "reason": "bad"})
    store.append_manifest(tmp_path, {**base, "status": "verified", "reason": "ok"})
    assert store.read_manifest(tmp_path)[tid]["status"] == "verified"
    assert store.summarize(tmp_path) == {
        "takes": 1, "verified": 1, "failed": 0, "verified_hours": 0.5, "verified_notes": 10,
    }


# --------------------------------------------------------------------------- rig (simulated)


def _song(path: Path, n: int = 60, seed: int = 3) -> Path:
    """Dense-ish test arrangement: single notes, fast repeats and chords."""
    rng = np.random.default_rng(seed)
    mid = mido.MidiFile(ticks_per_beat=480)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    tr.append(mido.MetaMessage("set_tempo", tempo=500_000, time=0))
    pending = 0
    for i in range(n):
        gap = int(rng.choice([120, 160, 240, 480]))
        notes = [int(p) for p in rng.choice(np.arange(40, 90), 1 if i % 4 else 3, replace=False)]
        for j, p in enumerate(notes):
            tr.append(mido.Message("note_on", note=p, velocity=int(rng.integers(50, 120)),
                                   time=pending if j == 0 else 0))
        pending = 0
        for j, p in enumerate(notes):
            tr.append(mido.Message("note_off", note=p, velocity=0, time=gap - 20 if j == 0 else 0))
        pending = 20
    mid.save(path)
    return path


def _assert_aligned_to_truth(take_dir: Path, kb: SimulatedKeyboard, truth_host: np.ndarray, played: bool):
    ons = np.array([t for t, _, _ in read_aligned_note_ons(take_dir / "aligned.mid")])
    expected = np.array([kb.true_audio_time(t, played=played) for t in truth_host])
    assert ons.size == expected.size
    # Ground truth lands on the true sound onsets: well inside the 5 ms spec.
    assert np.median(np.abs(ons - expected)) < 0.001
    assert np.max(np.abs(ons - expected)) < 0.0025


def test_batch_take_end_to_end(tmp_path: Path):
    song = _song(tmp_path / "song.mid")
    kb = SimulatedKeyboard(drift_ppm=55.0, seed=7)
    result = record_take(kb, tmp_path / "corpus", mode="batch", label="song", source_midi=song,
                         say=lambda _: None)
    assert result.status == "verified", result.reason
    meta = json.loads((result.directory / "take.json").read_text())
    # Drift precision is click error / take span: ~±30 ppm on this ~30 s take,
    # ~±0.5 ppm on an hour. Alignment accuracy is asserted against truth below.
    assert meta["alignment"]["drift_ppm"] == pytest.approx(55.0, abs=40.0)
    assert set(meta["files"]) == {"audio.wav", "raw_midi.jsonl", "aligned.mid"}
    assert meta["source"]["name"] == "song.mid"
    truth = note_on_times([e for e in kb._sent if not (len(e.data) > 1 and e.data[1] == CLICK_NOTE)])
    _assert_aligned_to_truth(result.directory, kb, truth, played=False)
    assert store.summarize(tmp_path / "corpus")["verified"] == 1


def test_live_take_end_to_end(tmp_path: Path):
    rng = np.random.default_rng(11)
    perf, t = [], 3.0
    for _ in range(80):
        t += float(rng.uniform(0.12, 0.5))
        for p in rng.choice(np.arange(36, 96), int(rng.choice([1, 1, 2, 4])), replace=False):
            perf += [RawEvent(t, "in", [0x90, int(p), 90]), RawEvent(t + 0.1, "in", [0x80, int(p), 0])]
    kb = SimulatedKeyboard(performance=perf, drift_ppm=-30.0, seed=5)
    result = record_take(kb, tmp_path, mode="live", label="improv", duration_s=t - 1.5,
                         say=lambda _: None)
    assert result.status == "verified", result.reason
    _assert_aligned_to_truth(result.directory, kb, note_on_times(kb.midi_in_events()), played=True)


def test_reverify_reproduces_and_tightened_tolerance_fails(tmp_path: Path):
    song = _song(tmp_path / "song.mid", n=30)
    first = record_take(SimulatedKeyboard(seed=1), tmp_path, mode="batch", label="s",
                        source_midi=song, say=lambda _: None)
    again = reverify_take(tmp_path, first.directory)
    assert again.status == "verified"
    assert again.residual_p95_ms == pytest.approx(first.residual_p95_ms, abs=1e-6)
    strict = reverify_take(tmp_path, first.directory, AlignmentConfig(tolerance_ms=0.01))
    assert strict.status == "failed"
    assert store.read_manifest(tmp_path)[first.take_id]["status"] == "failed"


def test_batch_retries_a_failed_take_instead_of_fixing_it(tmp_path: Path):
    song = _song(tmp_path / "song.mid", n=20)
    backends = iter([SimulatedKeyboard(noise_db=-66, latency_s=5.0, seed=2),  # click never heard in window
                     SimulatedKeyboard(seed=3)])
    results = play_batch(lambda: next(backends), tmp_path / "c", [song], retries=2, say=lambda _: None)
    assert [r.status for r in results] == ["failed", "verified"]
    assert "sync click" in results[0].reason
    assert not (results[0].directory / "aligned.mid").exists()


def test_audio_overflow_fails_the_take(tmp_path: Path):
    class Overflowing(SimulatedKeyboard):
        def stop(self):
            audio, _ = super().stop()
            return audio, 3

    result = record_take(Overflowing(), tmp_path, mode="batch", label="s",
                         source_midi=_song(tmp_path / "s.mid", n=10), say=lambda _: None)
    assert result.status == "failed" and "overflowed 3x" in result.reason


def test_hardware_start_failure_closes_what_it_opened():
    """A failed start must not leak the (exclusive, on Windows) MIDI out port —
    otherwise every retry in an unattended batch fails too."""
    import threading

    from pipeline.corpus.capture import HardwareBackend

    class Port:
        closed = False

        def close(self):
            self.closed = True

    out = Port()

    class FakeMido:
        @staticmethod
        def open_output(name):
            return out

        @staticmethod
        def open_input(name, callback):
            raise OSError("MIDI in busy")

    hw = object.__new__(HardwareBackend)  # skip device discovery
    hw._mido, hw._sd = FakeMido, None
    hw.midi_out_name, hw.midi_in_name = "out", "in"
    hw._stream = hw._in = hw._out = None
    hw._lock = threading.Lock()
    with pytest.raises(OSError, match="busy"):
        hw.start()
    assert out.closed and hw._out is None
