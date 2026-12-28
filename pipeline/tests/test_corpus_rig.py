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
    find_attacks,
    verify_alignment,
)
from pipeline.corpus.instrument import InstrumentSetup, Voice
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


def _heard(audio_onsets):
    """A perfect ear: the nearest of ``audio_onsets`` to each expected time."""
    audio = np.sort(np.asarray(audio_onsets, dtype=float))
    return lambda expected: audio[np.abs(audio[None] - expected[:, None]).argmin(axis=1)]


def test_verify_alignment_passes_and_removes_constant_bias():
    midi = _grid()
    audio = midi + 0.0071 + np.random.default_rng(1).normal(0, 0.0008, midi.size)
    rep = verify_alignment(midi, _heard(audio), ClockMap(1.0, 0.0), [])
    assert rep.passed, rep.reason
    assert rep.bias_ms == pytest.approx(7.1, abs=0.3)
    assert rep.final_map.offset == pytest.approx(0.0071, abs=3e-4)


def test_verify_alignment_fails_on_jitter_beyond_tolerance():
    midi = _grid()
    audio = midi + np.random.default_rng(2).uniform(-0.02, 0.02, midi.size)
    rep = verify_alignment(midi, _heard(audio), ClockMap(1.0, 0.0), [])
    assert not rep.passed and "p95" in rep.reason


def test_verify_alignment_fails_when_notes_are_missing_from_audio():
    midi = _grid()
    rep = verify_alignment(midi, _heard(midi[::3]), ClockMap(1.0, 0.0), [])
    assert not rep.passed and "could be heard" in rep.reason


def test_verify_alignment_ignores_onsets_near_clicks():
    midi = _grid(20)
    audio = np.concatenate([midi, [0.5, 0.52]])
    rep = verify_alignment(midi, _heard(audio), ClockMap(1.0, 0.0), [0.5])
    assert rep.passed and rep.clusters == 20


def test_verify_alignment_judges_only_notes_with_space_around_them():
    """Real playing: the detector misses most notes of a fast run, so those
    notes pair up with their neighbours. That says nothing about alignment."""
    spaced = _grid(30, 0.5)
    run = 20.0 + np.arange(60) * 0.045
    audio = np.concatenate([spaced + 0.002, run[::4] + 0.002])
    rep = verify_alignment(np.concatenate([spaced, run]), _heard(audio), ClockMap(1.0, 0.0), [])
    assert rep.passed, rep.reason
    assert rep.clusters == 90
    assert rep.checked == 30
    assert rep.residual_p95_ms < 0.1


def test_verify_alignment_skips_a_note_whose_neighbour_follows_within_the_match_window():
    midi = np.concatenate([_grid(20, 0.5), _grid(20, 0.5) + 0.05])  # flams: 50 ms apart
    rep = verify_alignment(midi, _heard(midi), ClockMap(1.0, 0.0), [])
    assert rep.checked == 0


def test_verify_alignment_does_not_judge_rolled_chords():
    """Hands never land together: a soft note 16 ms before a loud one is one
    chord, but the audible attack is the second note, not the chord's start."""
    single, chord = _grid(20, 0.5), 20.0 + np.arange(10) * 0.5
    midi = np.concatenate([single, chord, chord + 0.016])
    audio = np.concatenate([single, chord + 0.016])
    rep = verify_alignment(midi, _heard(audio), ClockMap(1.0, 0.0), [])
    assert rep.passed, rep.reason
    assert rep.checked == 20


def test_verify_alignment_judges_chords_struck_together():
    chord = _grid(20, 0.5)
    midi = np.concatenate([chord, chord + 0.001, chord + 0.002])
    rep = verify_alignment(midi, _heard(chord), ClockMap(1.0, 0.0), [])
    assert rep.passed and rep.checked == 20


def test_verify_alignment_fails_with_too_few_spaced_notes():
    run = 2.0 + np.arange(100) * 0.1
    rep = verify_alignment(run, _heard(run), ClockMap(1.0, 0.0), [])
    assert not rep.passed and "well-spaced" in rep.reason


def test_verify_alignment_rejects_mistimed_spaced_notes_despite_a_dense_correct_passage():
    rng = np.random.default_rng(4)
    spaced, run = _grid(30, 0.5), 20.0 + np.arange(300) * 0.1
    audio = np.concatenate([spaced + rng.uniform(-0.03, 0.03, spaced.size), run])
    rep = verify_alignment(np.concatenate([spaced, run]), _heard(audio), ClockMap(1.0, 0.0), [])
    assert not rep.passed and "p95" in rep.reason


def _soft_notes(click: bool) -> tuple[np.ndarray, np.ndarray]:
    audio = np.random.default_rng(0).normal(0, 5e-4, SR * 12)
    if click:
        render_tone(audio, SR, CLICK_NOTE, 127, 1.0, 1.08)
    starts = 2.5 + np.arange(16) * 0.5
    for i, t in enumerate(starts):
        render_tone(audio, SR, 55 + i % 8, 22, t, t + 0.45)
    return audio, starts


@pytest.mark.parametrize("click", [False, True])
def test_find_attacks_times_soft_notes_whatever_else_is_in_the_take(click):
    audio, starts = _soft_notes(click)
    err = find_attacks(audio, SR, starts + 0.004) - starts
    assert np.ptp(err) < 0.006


@pytest.mark.parametrize("pitch", [33, 48, 60, 72, 88])
def test_find_attacks_gives_the_start_of_the_note_not_its_middle(pitch):
    mono, starts = np.random.default_rng(0).normal(0, 3e-4, SR * 12), 1.0 + np.arange(20) * 0.5
    for t in starts:
        render_tone(mono, SR, pitch, 80, t, t + 0.3)
    assert np.nanmedian(find_attacks(mono, SR, starts) - starts) == pytest.approx(0.0, abs=0.0012)


def test_find_attacks_does_not_depend_on_the_recording_level():
    audio, starts = _soft_notes(click=False)
    np.testing.assert_allclose(find_attacks(audio * 4, SR, starts), find_attacks(audio, SR, starts), atol=0.003)


def test_find_attacks_hears_nothing_where_no_note_starts():
    mono = np.random.default_rng(0).normal(0, 3e-4, SR * 65)
    mono += 1e-3 * np.sin(2 * np.pi * 60 * np.arange(mono.size) / SR)  # mains hum
    render_tone(mono, SR, 69, 90, 1.0, 1.5)
    times = find_attacks(mono, SR, np.concatenate([[1.0], np.arange(5.0, 64.0, 0.5)]))
    assert times[0] == pytest.approx(1.0, abs=0.01)
    assert np.isnan(times[1:]).mean() > 0.97


def test_find_attacks_handles_digital_silence_and_the_ends_of_the_take():
    assert np.isnan(find_attacks(np.zeros(SR), SR, np.array([0.0, 0.5, 1.0]))).all()
    assert find_attacks(np.zeros(SR), SR, np.zeros(0)).size == 0


def test_find_attacks_hears_a_soft_note_repeated_under_a_ringing_chord():
    """The old whole-take detector missed most of these (Chopin, Grieg: 72 to 76% found)."""
    mono = np.random.default_rng(0).normal(0, 3e-4, SR * 12)
    for pitch in (36, 43, 48):
        render_tone(mono, SR, pitch, 100, 1.0, 11.0)
    starts = 2.0 + np.arange(40) * 0.2
    for t in starts:
        render_tone(mono, SR, 48, 45, t, t + 0.18)
    times = find_attacks(mono, SR, starts)
    assert np.isfinite(times).mean() > 0.95
    assert np.nanpercentile(np.abs(times - starts - np.nanmedian(times - starts)), 95) < 0.004


def test_verify_alignment_counts_unheard_notes_as_unmatched():
    midi = _grid(100)
    for heard, passes in ((80, True), (70, False)):
        attacks = np.where(np.arange(100) % 10 < heard // 10, midi, np.nan)
        rep = verify_alignment(midi, lambda expected, a=attacks: a, ClockMap(1.0, 0.0), [])
        assert rep.matched == heard and rep.passed is passes


def _noisy_song(n: int = 200, step: float = 0.2, noise_ms: float = 1.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(MIDI times, pitches, audio times) of a steady song with ``noise_ms`` of detector scatter."""
    rng = np.random.default_rng(12)
    midi = 2.0 + np.arange(n) * step
    pitches = rng.integers(33, 90, n)
    return midi, pitches, midi + rng.normal(0, noise_ms / 1000, n)


def test_verify_alignment_judges_a_song_in_steady_fast_notes():
    midi, pitches, audio = _noisy_song(step=0.2)
    rep = verify_alignment(midi, _heard(audio), ClockMap(1.0, 0.0), [], pitches=pitches)
    assert rep.passed, rep.reason
    assert rep.checked == 200


def test_verify_alignment_corrects_for_low_notes_being_detected_late():
    midi, pitches, audio = _noisy_song()
    late = 0.005 * np.maximum(0, (60 - pitches) / 12)
    assert not verify_alignment(midi, _heard(audio + late), ClockMap(1.0, 0.0), []).passed
    rep = verify_alignment(midi, _heard(audio + late), ClockMap(1.0, 0.0), [], pitches=pitches)
    assert rep.passed, rep.reason
    assert rep.bass_lag_ms_per_octave == pytest.approx(5.0, abs=0.4)
    # The lag is the detector's: it must not leak into the clock map.
    assert rep.final_map.to_audio(20.0) == pytest.approx(20.0, abs=0.0005)


def test_verify_alignment_removes_the_tilt_left_by_mistimed_clicks():
    midi, pitches, audio = _noisy_song()
    true = ClockMap(1.0 + 0.006 / 40.0, -0.001)  # 6 ms over the 40 s take
    rep = verify_alignment(midi, _heard(true.to_audio(audio)), ClockMap(1.0, 0.0), [1.0, 43.0], pitches=pitches)
    assert rep.passed, rep.reason
    for t in (2.0, 42.0):
        assert rep.final_map.to_audio(t) == pytest.approx(true.to_audio(t), abs=0.0006)


def test_verify_alignment_rejects_a_tilt_too_large_for_click_error():
    midi, pitches, audio = _noisy_song()
    tilted = ClockMap(1.0 + 0.02 / 40.0, 0.0).to_audio(audio)
    rep = verify_alignment(midi, _heard(tilted), ClockMap(1.0, 0.0), [1.0, 43.0], pitches=pitches)
    assert not rep.passed and "drift" in rep.reason


def test_corrections_cannot_hide_random_timing_errors():
    midi, pitches, audio = _noisy_song()
    for seed in range(10):
        wrong = midi + np.random.default_rng(seed).uniform(-0.01, 0.01, midi.size)
        assert not verify_alignment(wrong, _heard(audio), ClockMap(1.0, 0.0), [1.0, 43.0], pitches=pitches).passed


@pytest.mark.parametrize(("p95_ms", "passes"), [(5.6, True), (6.4, False)])
def test_default_timing_limit_is_6_ms(p95_ms, passes):
    midi = _grid(40, 0.5)
    errors = np.tile([1, -1], 20) * p95_ms / 1000
    rep = verify_alignment(midi, _heard(midi + errors), ClockMap(1.0, 0.0), [], AlignmentConfig(min_fit=1000))
    assert rep.residual_p95_ms == pytest.approx(p95_ms, abs=0.01)
    assert rep.passed is passes


def test_command_line_uses_the_same_default_limits():
    import argparse

    from pipeline.corpus.cli import _cfg, add_subparser

    parser = argparse.ArgumentParser()
    add_subparser(parser.add_subparsers())
    assert _cfg(parser.parse_args(["corpus", "verify", "some-take"])) == AlignmentConfig()


def test_short_takes_get_no_tilt_or_pitch_fit():
    """A handful of notes cannot pin those down; a wild fit would bend the map."""
    midi, pitches, audio = _noisy_song(n=20, step=0.5)
    rep = verify_alignment(midi, _heard(audio), ClockMap(1.0, 0.0), [1.0, 43.0], pitches=pitches)
    assert rep.passed, rep.reason
    assert rep.final_rate == 1.0 and rep.bass_lag_ms_per_octave == 0.0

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


# --------------------------------------------------------------------------- instrument setup

GM_ON = [0xF0, 0x7E, 0x7F, 0x09, 0x01, 0xF7]
REVERB_OFF = [0xF0, 0x43, 0x10, 0x4C, 0x02, 0x01, 0x00, 0x00, 0x00, 0xF7]


def test_setup_sends_the_bytes_the_dgx_manual_documents():
    setup = InstrumentSetup(voice=Voice(0, 113, 1), volume=100)
    assert setup.reset_message() == GM_ON
    assert setup.messages({0, 9}) == [
        [0xF0, 0x7F, 0x7F, 0x04, 0x01, 0x00, 100, 0xF7],  # master volume
        REVERB_OFF,
        [0xB0, 0, 0], [0xB0, 32, 113], [0xC0, 0],  # bank, then program (sent 0-based)
    ]  # nothing for channel 10 (index 9): drums


def test_setup_without_a_voice_still_sets_volume_and_reverb():
    msgs = InstrumentSetup(voice=None).messages({0, 1})
    assert len(msgs) == 2 and REVERB_OFF in msgs


def test_voice_parses_the_manuals_numbering():
    assert Voice.parse("0/113/1") == Voice(0, 113, 1)


@pytest.mark.parametrize("bad", ["0/113", "0/113/0", "0/128/1", "0/113/129", "a/b/c", ""])
def test_voice_rejects_bad_text(bad):
    with pytest.raises(ValueError, match="MSB/LSB/PROGRAM"):
        Voice.parse(bad)


@pytest.mark.parametrize("volume", [-1, 128])
def test_setup_rejects_out_of_range_volume(volume):
    with pytest.raises(ValueError, match="volume"):
        InstrumentSetup(volume=volume)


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
    # Ground truth lands on the true sound onsets: well inside the 6 ms spec.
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


def test_batch_take_sets_up_the_instrument_before_the_head_click(tmp_path: Path):
    kb = SimulatedKeyboard(seed=7)
    result = record_take(kb, tmp_path / "c", mode="batch", label="s",
                         source_midi=_song(tmp_path / "s.mid", n=30), say=lambda _: None)
    first_click = next(i for i, e in enumerate(kb._sent) if e.data[:2] == [0x90, CLICK_NOTE])
    before = [e.data for e in kb._sent[:first_click]]
    assert before[0] == GM_ON
    assert before[1:] == InstrumentSetup().messages({0})
    assert kb._sent[1].t - kb._sent[0].t >= 0.1  # the reset needs a moment
    meta = json.loads((result.directory / "take.json").read_text())
    assert meta["instrument"] == {"voice": "0/113/1", "volume": 127, "reverb": "off"}


def test_batch_setup_leaves_channels_that_choose_another_instrument_alone(tmp_path: Path):
    """Our bank would otherwise stick to the file's own program change and
    turn its strings into some other voice, or none."""
    mid = mido.MidiFile(ticks_per_beat=480)
    tr = mido.MidiTrack()
    mid.tracks.append(tr)
    tr.append(mido.Message("program_change", channel=0, program=0))
    tr.append(mido.Message("program_change", channel=1, program=48))
    for ch in (0, 1):
        tr.append(mido.Message("note_on", channel=ch, note=60, velocity=80))
        tr.append(mido.Message("note_off", channel=ch, note=60, time=480))
    mid.save(tmp_path / "duet.mid")
    kb = SimulatedKeyboard()
    record_take(kb, tmp_path / "c", mode="batch", label="s", source_midi=tmp_path / "duet.mid",
                say=lambda _: None)
    assert [e.data for e in kb._sent if e.data[:2] == [0xB0, 32]] == [[0xB0, 32, 113]]
    assert not [e for e in kb._sent if e.data[:2] == [0xB1, 32]]


def test_live_take_does_not_touch_the_players_settings(tmp_path: Path):
    kb = SimulatedKeyboard(performance=_expressive_performance())
    result = record_take(kb, tmp_path, mode="live", label="l", duration_s=5.0, say=lambda _: None)
    assert {e.data[1] for e in kb._sent} == {CLICK_NOTE}
    assert json.loads((result.directory / "take.json").read_text())["instrument"] is None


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
    song = _song(tmp_path / "song.mid", n=30)
    backends = iter([SimulatedKeyboard(noise_db=-66, latency_s=5.0, seed=2),  # click never heard in window
                     SimulatedKeyboard(seed=3)])
    results = play_batch(lambda: next(backends), tmp_path / "c", [song], retries=2, say=lambda _: None)
    assert [r.status for r in results] == ["failed", "verified"]
    assert "sync click" in results[0].reason
    assert not (results[0].directory / "aligned.mid").exists()


class _Unplugged(SimulatedKeyboard):
    """Dies part-way through a take, with an error type of the driver's own."""

    def send(self, data):
        if self.now() > self.audio_start_host_s + 2:
            raise RuntimeError("MidiOutWinMM::sendMessage: error sending MIDI message.")
        return super().send(data)


def test_batch_retries_after_a_device_error_even_with_no_retries(tmp_path: Path):
    song = _song(tmp_path / "song.mid", n=30)
    backends = iter([_Unplugged(), SimulatedKeyboard(seed=3)])
    said: list[str] = []
    results = play_batch(lambda: next(backends), tmp_path / "c", [song], retries=0,
                         error_wait_s=0, say=said.append)
    assert [r.status for r in results] == ["error", "verified"]
    assert "error sending MIDI" in results[0].reason
    assert any("error sending MIDI" in line for line in said)


def test_batch_moves_on_when_one_file_keeps_failing(tmp_path: Path):
    broken = tmp_path / "broken.mid"
    broken.write_bytes(b"not a MIDI file")
    song = _song(tmp_path / "song.mid", n=30)
    results = play_batch(lambda: SimulatedKeyboard(seed=3), tmp_path / "c", [broken, song],
                         retries=0, error_wait_s=0, say=lambda _: None)
    assert [r.status for r in results] == ["error"] * 3 + ["verified"]


def test_audio_overflow_fails_the_take(tmp_path: Path):
    class Overflowing(SimulatedKeyboard):
        def stop(self):
            audio, _ = super().stop()
            return audio, 3

    result = record_take(Overflowing(), tmp_path, mode="batch", label="s",
                         source_midi=_song(tmp_path / "s.mid", n=10), say=lambda _: None)
    assert result.status == "failed" and "overflowed 3x" in result.reason


def test_clipped_audio_fails_the_take_and_says_to_turn_it_down(tmp_path: Path):
    class TooLoud(SimulatedKeyboard):
        def stop(self):
            audio, overflows = super().stop()
            return np.clip(audio * 20, -1.0, 1.0), overflows

    result = record_take(TooLoud(), tmp_path, mode="batch", label="s",
                         source_midi=_song(tmp_path / "s.mid", n=20), say=lambda _: None)
    assert result.status == "failed"
    assert "clipped" in result.reason and "down" in result.reason


def _expressive_performance(seed: int = 21) -> list[RawEvent]:
    """Soft single notes with room around them, broken up by fast legato runs."""
    rng = np.random.default_rng(seed)
    perf, t = [], 3.0
    for phrase in range(8):
        for _ in range(4):
            p, v = int(rng.integers(48, 72)), int(rng.integers(25, 80))
            perf += [RawEvent(t, "in", [0x90, p, v]), RawEvent(t + 0.4, "in", [0x80, p, 0])]
            t += float(rng.uniform(0.35, 0.6))
        for i in range(10):
            p = 52 + (i * 2 + phrase) % 20
            perf += [RawEvent(t, "in", [0x90, p, int(rng.integers(22, 60))]),
                     RawEvent(t + 0.12, "in", [0x80, p, 0])]
            t += 0.05
        t += 0.5
    return perf


def test_live_take_with_soft_notes_and_fast_runs_verifies(tmp_path: Path):
    perf = _expressive_performance()
    kb = SimulatedKeyboard(performance=perf, seed=6)
    result = record_take(kb, tmp_path, mode="live", label="expr", duration_s=perf[-1].t, say=lambda _: None)
    assert result.status == "verified", result.reason
    _assert_aligned_to_truth(result.directory, kb, note_on_times(kb.midi_in_events()), played=True)


def test_live_take_with_mistimed_midi_is_rejected(tmp_path: Path):
    """The control: the same audio must not verify against wrong MIDI times."""
    perf = _expressive_performance()

    class Mistimed(SimulatedKeyboard):
        stopped = False

        def stop(self):
            out = super().stop()
            self.stopped = True
            return out

        def midi_in_events(self):
            events = super().midi_in_events()
            if not self.stopped:
                return events
            rng = np.random.default_rng(9)
            return [RawEvent(e.t + float(rng.uniform(-0.03, 0.03)), "in", e.data) for e in events]

    result = record_take(Mistimed(performance=perf, seed=6), tmp_path, mode="live", label="bad",
                         duration_s=perf[-1].t, say=lambda _: None)
    assert result.status == "failed"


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


@pytest.fixture
def line_in(monkeypatch):
    """The real backend on a fake sound card. ``record(lost)`` runs 60 s of audio,
    dropping ``lost[second]`` ms at that second, and returns (overflows, stream options)."""
    from types import SimpleNamespace

    from pipeline.corpus import capture

    clock = SimpleNamespace(now=100.0)
    opened: dict = {}

    class FakeSoundCard:
        def __init__(self, **options):
            opened.update(options)

        def start(self):
            self._run(0.0, 1.0)

        def _run(self, start_s: float, end_s: float, lost: dict[int, float] | None = None):
            block, status = np.zeros((256, 2), np.float32), SimpleNamespace(input_overflow=False)
            lost, missing = dict(lost or {}), 0.0
            for n in range(round(start_s * SR / 256), round(end_s * SR / 256)):
                missing += lost.pop(int(n * 256 / SR), 0.0) / 1000
                late = 0.012 * ((n * 7) % 10) / 10  # packets arrive up to 12 ms late
                clock.now = 100.0 + (n + 1) * 256 / SR + missing + late
                opened["callback"](block, 256, None, status)

        def stop(self): ...
        def close(self): ...

    port = SimpleNamespace(close=lambda: None)
    mido_ = SimpleNamespace(get_output_names=lambda: ["Piano"], open_output=lambda name: port)
    sd = SimpleNamespace(
        InputStream=FakeSoundCard,
        query_devices=lambda i=None: (d := {"name": "Line in", "max_input_channels": 2, "hostapi": 0}) and (
            [d] if i is None else d),
        query_hostapis=lambda: [{"name": "Windows WASAPI"}],
    )
    monkeypatch.setattr(capture, "_require_capture_deps", lambda: (mido_, sd))
    monkeypatch.setattr(capture.time, "perf_counter", lambda: clock.now)
    monkeypatch.setattr(capture.time, "sleep", lambda s: None)

    def record(lost: dict[int, float]):
        hw = capture.HardwareBackend(record_midi_in=False)
        hw.start()
        hw._stream._run(1.0, 60.0, lost)
        return hw.stop()[1], opened

    return record


@pytest.mark.parametrize(("lost", "gaps"), [({}, 0), ({30: 38.0}, 1), ({3: 38.0, 40: 47.0}, 2)])
def test_audio_lost_without_a_warning_is_counted(line_in, lost, gaps):
    """Windows drops audio during a hiccup and never sets the overflow flag; in
    the first overnight run that cost four takes 36 to 85 ms each."""
    assert line_in(lost)[0] == gaps


def test_recording_buffer_outlasts_a_pc_hiccup(line_in):
    """The 'low' setting gives 22 ms on the real card: a 30 ms stall lost audio."""
    latency = line_in({})[1]["latency"]
    assert isinstance(latency, float) and latency >= 0.3
