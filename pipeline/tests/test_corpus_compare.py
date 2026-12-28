"""P0.7.4: a phone take is timed against the verified line-in take of the same song."""

from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import mido
import numpy as np
import pytest
from test_corpus_phone import PHONE, SR, RoomPhone

from pipeline.corpus import phone as ph
from pipeline.corpus import rig, store
from pipeline.corpus.align import AlignmentError, ClockMap
from pipeline.corpus.compare import Recording, compare_recordings
from pipeline.corpus.instrument import InstrumentSetup, Voice
from pipeline.corpus.midi_io import read_aligned_note_ons, read_raw_events
from pipeline.corpus.simulate import SimulatedKeyboard, render_tone

CAPTURE = {"path": "phone", "spot": "half", "noise": "quiet"}


class FarPhone(RoomPhone):
    """Too faint, echoing and hissing for single soft notes to be timed."""

    gain = 0.01
    echo = 1.0
    hiss = 4e-4
    room = 1e-4  # everyday noise, as loud as the softest notes

    def stop(self):
        audio, overflows = super().stop()
        noise = np.random.default_rng(6).normal(0, self.room, len(audio))
        return audio + noise[:, None] * [1, 0.01], overflows


class LosesSound(FarPhone):
    lost_s = 0.024  # more would already show in the clicks of so short a song

    def stop(self):
        audio, overflows = super().stop()
        half = len(audio) // 2
        return np.delete(audio, slice(half, half + int(self.lost_s * SR)), axis=0), overflows


def _soft_song(path: Path, seed: int = 4) -> Path:
    rng = np.random.default_rng(seed)
    track = mido.MidiTrack()
    for _ in range(90):
        pitch = int(rng.integers(45, 85))
        track.append(mido.Message("note_on", note=pitch, velocity=int(rng.integers(30, 55)), time=60))
        track.append(mido.Message("note_off", note=pitch, velocity=0, time=int(rng.integers(150, 320))))
    path.parent.mkdir(parents=True, exist_ok=True)
    song = mido.MidiFile(ticks_per_beat=480, tracks=[track])
    song.save(str(path))
    return path


@pytest.fixture(scope="module")
def cabled(tmp_path_factory):
    """A corpus holding one verified line-in take, and the song it is of."""
    root = tmp_path_factory.mktemp("cabled")
    song = _soft_song(root / "songs" / "soft.mid")
    take = rig.record_take(SimulatedKeyboard(seed=7), root, mode="batch", label="soft", source_midi=song,
                           say=lambda _: None)
    assert take.status == "verified", take.reason
    return root, song, take


@pytest.fixture
def corpus(cabled, tmp_path):
    root, song, take = cabled
    shutil.copytree(root, tmp_path / "corpus")
    return tmp_path / "corpus", song, take


def _phone_take(root: Path, song: Path, backend, **kw):
    return rig.record_take(backend, root, mode="batch", label=song.stem, source_midi=song, say=lambda _: None,
                           capture=CAPTURE, **kw)


def test_a_faint_phone_take_is_verified_against_the_line_in_take(corpus, tmp_path):
    root, song, cable = corpus
    alone = _phone_take(tmp_path / "elsewhere", song, FarPhone(seed=1))
    assert alone.status == "failed"  # single notes cannot be timed in it

    phone = FarPhone(seed=1)
    take = _phone_take(root, song, phone)
    assert take.status == "verified", take.reason
    stored = json.loads((take.directory / "take.json").read_text(encoding="utf-8"))["alignment"]
    assert stored["method"] == "line-in" and stored["reference"] == cable.take_id
    sent = [e for e in read_raw_events(take.directory / "raw_midi.jsonl")
            if e.data[0] & 0xF0 == 0x90 and e.data[2] and e.data[1] != rig.CLICK_NOTE]
    truth = np.array([phone.true_audio_time(e.t, played=False) for e in sent])
    aligned = np.array([t for t, _, _ in read_aligned_note_ons(take.directory / "aligned.mid")])
    assert np.abs(aligned - truth).max() < 0.004


def test_a_phone_take_with_lost_sound_is_rejected(corpus):
    root, song, _ = corpus
    take = _phone_take(root, song, LosesSound(seed=1))
    assert take.status == "failed" and "line-in" in take.reason


def test_a_phone_take_can_be_checked_against_another_corpus(corpus, tmp_path):
    root, song, _ = corpus
    assert _phone_take(tmp_path / "apart", song, FarPhone(seed=1), reference_root=root).status == "verified"


def test_reverify_uses_the_line_in_take_too(corpus):
    root, song, _ = corpus
    take = _phone_take(root, song, FarPhone(seed=1))
    assert rig.reverify_take(root, take.directory).status == "verified"


# --------------------------------------------------------------------------- the comparison alone


def _recording(shift_s=lambda t: 0.0, seed: int = 0, seconds: float = 40.0) -> Recording:
    rng = np.random.default_rng(seed)
    onsets, pitches = np.arange(0.5, seconds - 1, 0.3), []
    mono = np.random.default_rng(99).normal(0, 2e-4, int((seconds + 1) * SR))
    for t in onsets:
        pitches.append(int(rng.integers(45, 85)))
        at = t + shift_s(t)
        render_tone(mono, SR, pitches[-1], 60, at, at + 0.2)
    return Recording(mono, SR, ClockMap(1.0, 0.0), onsets, np.array(pitches))


def test_a_constant_offset_is_measured_and_removed():
    report = compare_recordings(_recording(lambda t: 0.0085), _recording())
    assert report.passed, report.reason
    assert report.bias_ms == pytest.approx(8.5, abs=0.5) and report.residual_max_ms < 1.0


def test_sound_that_moves_partway_is_rejected():
    report = compare_recordings(_recording(lambda t: 0.015 * (t > 25)), _recording())
    assert not report.passed and report.residual_max_ms > 6


def test_one_short_passage_out_of_place_is_rejected():
    assert not compare_recordings(_recording(lambda t: 0.02 * (18 < t < 28)), _recording()).passed


def test_an_offset_too_large_for_click_error_is_rejected():
    report = compare_recordings(_recording(lambda t: 0.03), _recording())
    assert not report.passed and "offset" in report.reason


def test_the_song_a_few_beats_away_is_not_taken_for_the_right_place():
    # Steady notes line up with themselves; only the whole song shows the mistake.
    take = _recording()
    moved = Recording(np.roll(take.mono, int(2.1 * SR)), SR, take.clock, take.onsets_host_s, take.pitches)
    report = compare_recordings(moved, take)
    assert not report.passed and "2.1 s" in report.reason


def test_other_music_is_not_taken_for_the_song():
    take, other = _recording(seed=1), _recording(seed=2)
    report = compare_recordings(take, Recording(other.mono, SR, other.clock, take.onsets_host_s, take.pitches))
    assert not report.passed


def test_silence_is_rejected():
    take = _recording()
    silent = Recording(np.zeros_like(take.mono), SR, take.clock, take.onsets_host_s, take.pitches)
    assert not compare_recordings(silent, take).passed


def test_different_notes_cannot_be_compared():
    with pytest.raises(AlignmentError, match="same notes"):
        compare_recordings(_recording(seed=1), _recording(seed=2))


# --------------------------------------------------------------------------- choosing the line-in take


def test_reference_is_a_verified_line_in_take_of_the_same_song_and_voice(corpus, tmp_path):
    root, song, cable = corpus
    _phone_take(root, song, FarPhone(seed=1))
    sha, setup = store.sha256_file(song), InstrumentSetup().to_dict()
    assert store.find_reference(root, sha, setup, SR) == store.take_dir(root, cable.take_id)
    other_voice = InstrumentSetup(voice=Voice.parse("0/112/1")).to_dict()
    assert store.find_reference(root, sha, other_voice, SR) is None
    assert store.find_reference(root, "0" * 64, setup, SR) is None
    assert store.find_reference(root, sha, setup, 44100) is None
    assert store.find_reference(tmp_path / "empty", sha, setup, SR) is None


def test_status_counts_phone_takes_apart(corpus):
    root, song, _ = corpus
    before = store.summarize(root)
    _phone_take(root, song, FarPhone(seed=1))
    after = store.summarize(root)
    phone = after.pop("phone")
    assert after == before
    assert phone["half"]["verified"] == 1 and phone["half"]["verified_hours"] > 0


# --------------------------------------------------------------------------- the command


def test_play_phone_records_a_pass(corpus, monkeypatch, capsys):
    from pipeline.cli import main

    root, song, _ = corpus
    asked = []
    monkeypatch.setattr(ph, "find_phone", lambda: PHONE)
    monkeypatch.setattr(ph, "PhoneBackend",
                        lambda phone, record_s, midi_out: asked.append(record_s) or FarPhone(seed=1))
    assert main(["corpus", "play", str(song), "--phone", "--spot", "half", "--root", str(root)]) == 0
    assert asked == [pytest.approx(ph.take_length_s(song))]
    assert "1 verified" in capsys.readouterr().out
    newest = max((root / "takes").glob("*"), key=lambda d: d.stat().st_mtime)
    text = (newest / "take.json").read_text(encoding="utf-8")
    assert json.loads(text)["capture"] == {**CAPTURE, "phone_model": "Test Phone", "android": "14"}
    assert "SECRET123" not in text


def _second_song(root: Path) -> Path:
    return _soft_song(root / "songs" / "zz.mid", seed=5)


def test_play_phone_leaves_out_songs_it_already_has(corpus, monkeypatch, capsys):
    from pipeline.cli import main

    root, song, _ = corpus
    _phone_take(root, song, FarPhone(seed=1))
    played = []
    monkeypatch.setattr(ph, "find_phone", lambda: PHONE)
    monkeypatch.setattr(ph, "PhoneBackend", lambda *a, **k: played.append(1) or FarPhone(seed=1))
    args = ["corpus", "play", str(song), "--phone", "--root", str(root), "--spot"]
    assert main([*args, "half"]) == 0
    assert not played and "already" in capsys.readouterr().out
    assert main([*args, "room"]) == 0  # another spot is another recording
    assert played


def test_play_phone_stops_when_the_phone_is_gone(corpus, monkeypatch, capsys):
    from pipeline.cli import main
    from pipeline.corpus.capture import CaptureError

    root, song, _ = corpus
    other, found = _second_song(root), []

    def find():
        if found:
            raise CaptureError("no phone found")
        found.append(1)
        return PHONE

    def gone(*a, **k):
        raise CaptureError("scrcpy: device disconnected")

    monkeypatch.setattr(ph, "find_phone", find)
    monkeypatch.setattr(ph, "PhoneBackend", gone)
    started = time.monotonic()
    assert main(["corpus", "play", str(song), str(other), "--phone", "--spot", "half", "--root", str(root)]) == 1
    out = capsys.readouterr().out
    assert time.monotonic() - started < 10
    assert "same command" in out and "zz.mid (attempt" not in out


def test_play_phone_needs_to_know_the_spot(corpus, capsys):
    from pipeline.cli import main

    assert main(["corpus", "play", str(corpus[1]), "--phone", "--root", str(corpus[0])]) != 0
    assert "--spot" in capsys.readouterr().err
