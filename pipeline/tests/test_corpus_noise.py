"""P0.7.4: background noise recorded by the phone, and mixing it into phone takes."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from test_corpus_phone import _RECORDS, PHONE, SR, _stand_in

from pipeline.corpus import noise as nz
from pipeline.corpus import phone as ph
from pipeline.corpus import rig, store
from pipeline.corpus.align import AlignmentError
from pipeline.corpus.midi_io import write_aligned_midi

QUIET, LOUD = 1e-4, 3e-3


class NoisePhone:
    """Stands in for the phone: delivers ``sound`` and never plays anything."""

    sample_rate = SR

    def __init__(self, sound: np.ndarray):
        self.sound, self.started = sound, False

    def start(self):
        self.started = True

    def stop(self):
        return self.sound[:, None].astype(np.float32), 0


def _hiss(seconds: float, level: float, seed: int = 0) -> np.ndarray:
    return np.random.default_rng(seed).normal(0, level, int(seconds * SR))


def _take(root: Path, name: str, *, seconds: float = 8.0, sha: str = "a" * 64, spot: str = "half", status="verified",
          level: float = 0.02, model: str = "Test Phone", recorded: str = "2026-12-28T01:00:00+00:00") -> Path:
    """A phone take as the rig stores it: 1 s of quiet room, a click, then music."""
    take_id, d = store.create_take_dir(root, name)
    mono = _hiss(seconds, QUIET, seed=1)
    t = np.arange(mono.size - 2 * SR) / SR
    mono[2 * SR:] += level * np.sin(2 * np.pi * 440 * t)
    sf.write(d / "audio.wav", mono[:, None], SR, subtype="PCM_24")
    (d / "raw_midi.jsonl").write_text("", encoding="utf-8")
    write_aligned_midi(d / "aligned.mid", [(2.0, [0x90, 69, 80]), (seconds - 1, [0x80, 69, 0])])
    meta = {
        "schema": store.TAKE_SCHEMA, "take_id": take_id, "recorded_utc": recorded, "verified_utc": recorded,
        "mode": "batch", "source": {"name": "s.mid", "sha256": sha}, "duration_s": seconds, "notes": 1,
        "sample_rate": SR, "channels": 1, "status": status, "reason": "ok", "alignment": {"residual_p95_ms": 1.0},
        "capture": {"path": "phone", "spot": spot, "noise": "quiet", "phone_model": model, "android": "14"},
        "click": {"audio_s": [1.5, seconds - 0.5]}, "files": {},
    }
    store.write_take_json(d, meta)
    store.append_manifest(root, meta)
    return d


def _noise(root: Path, kind: str = "tv", *, seconds: float = 20.0, level: float = LOUD, seed: int = 9, **kw):
    return nz.record_noise(NoisePhone(_hiss(seconds, level, seed)), root, kind=kind, spot=kw.pop("spot", "half"),
                           phone=kw.pop("phone", PHONE), seconds=seconds)


# --------------------------------------------------------------------------- recording


def test_noise_is_stored_with_where_and_what(tmp_path):
    _take(tmp_path, "one")
    result = _noise(tmp_path)
    assert result.usable, result.reason
    meta = json.loads((result.directory / "noise.json").read_text(encoding="utf-8"))
    assert (meta["kind"], meta["spot"], meta["phone_model"]) == ("tv", "half", "Test Phone")
    assert "SECRET123" not in json.dumps(meta)
    assert meta["above_quiet_db"] == pytest.approx(20 * np.log10(LOUD / QUIET), abs=1.5)
    audio, sr = sf.read(result.directory / "audio.wav")
    assert sr == SR and len(audio) == 20 * SR


def test_noise_hardly_louder_than_the_quiet_room_is_not_usable(tmp_path):
    _take(tmp_path, "one")
    result = _noise(tmp_path, level=1.3 * QUIET)
    assert not result.usable and "louder" in result.reason


def test_one_bang_in_a_quiet_room_is_not_talking(tmp_path):
    _take(tmp_path, "one")
    sound = _hiss(20, QUIET)
    sound[5 * SR:6 * SR] += _hiss(1, 0.1)
    result = nz.record_noise(NoisePhone(sound), tmp_path, kind="talking", spot="half", phone=PHONE, seconds=20)
    assert not result.usable


def test_noise_that_stops_early_is_not_usable(tmp_path):
    result = nz.record_noise(NoisePhone(_hiss(6, LOUD)), tmp_path, kind="tv", spot="half", phone=PHONE, seconds=20)
    assert not result.usable and "6 s" in result.reason


def test_distorted_noise_is_not_usable(tmp_path):
    assert "clipped" in _noise(tmp_path, level=2.0).reason


def test_the_phone_records_noise_without_a_piano(tmp_path, monkeypatch):
    def no_midi():
        raise AssertionError("asked for MIDI")

    monkeypatch.setattr("pipeline.corpus.capture._require_midi", no_midi)
    backend = ph.PhoneBackend(PHONE, record_s=1, play=False, command=_stand_in(tmp_path, _RECORDS))
    backend.start()
    audio, _ = backend.stop()
    assert len(audio) > SR // 2


# --------------------------------------------------------------------------- mixing


def _read(d: Path) -> tuple[np.ndarray, dict]:
    return sf.read(d / "audio.wav", always_2d=True)[0], store.read_take_json(d)


def test_mixing_adds_the_noise_as_loud_as_it_was_recorded(tmp_path):
    clean = _take(tmp_path, "one")
    noise = _noise(tmp_path)
    [mixed] = nz.mix_all(tmp_path)
    audio, meta = _read(mixed)
    added = (audio - _read(clean)[0])[:, 0]
    source = sf.read(noise.directory / "audio.wav")[0]
    at = round(meta["mixed"]["noise_start_s"] * SR)
    assert np.abs(added - source[at:at + added.size]).max() < 1e-5
    assert meta["capture"]["noise"] == "tv" and meta["status"] == "verified"
    assert meta["mixed"]["take"] == "one" and meta["mixed"]["noise"] == noise.noise_id
    in_band = 10 * np.log10((SR / 2) / (6500 - 200))  # white noise reaches beyond the band it is judged in
    assert meta["mixed"]["snr_db"] == pytest.approx(20 * np.log10(0.02 / np.sqrt(2) / LOUD) + in_band, abs=1)
    assert (mixed / "aligned.mid").read_bytes() == (clean / "aligned.mid").read_bytes()
    assert meta["files"]["audio.wav"] == store.sha256_file(mixed / "audio.wav")


def test_noise_shorter_than_the_song_goes_round_without_a_jump(tmp_path):
    clean = _take(tmp_path, "one", seconds=30)
    t = np.arange(12 * SR) / SR
    tone = 0.01 * np.sin(2 * np.pi * 300 * t)
    nz.record_noise(NoisePhone(tone), tmp_path, kind="tv", spot="half", phone=PHONE, seconds=12)
    [mixed] = nz.mix_all(tmp_path)
    added = (_read(mixed)[0] - _read(clean)[0])[:, 0]
    steepest = 0.01 * 2 * np.pi * 300 / SR
    assert np.abs(np.diff(added)).max() < 2 * steepest
    level = np.sqrt((added[: 29 * SR].reshape(-1, SR) ** 2).mean(axis=1))
    assert level.min() > 0.5 * 0.01 / np.sqrt(2)


def test_mixing_uses_the_same_spot_and_phone_only(tmp_path):
    _take(tmp_path, "far", spot="room", sha="b" * 64)
    _take(tmp_path, "other-phone", model="Other", sha="c" * 64)
    _take(tmp_path, "bad", status="failed", sha="d" * 64)
    _noise(tmp_path)
    assert nz.mix_all(tmp_path) == []


def test_mixing_takes_the_newest_recording_of_a_song_and_the_newest_usable_noise(tmp_path):
    _take(tmp_path, "old", recorded="2026-12-28T01:00:00+00:00")
    _take(tmp_path, "new", recorded="2026-12-28T02:00:00+00:00")
    _noise(tmp_path, "talking")
    best = _noise(tmp_path, seed=2)
    _noise(tmp_path, level=QUIET)  # unusable
    mixed = nz.mix_all(tmp_path)
    assert sorted(d.name for d in mixed) == ["new-talking", "new-tv"]
    assert _read(store.take_dir(tmp_path, "new-tv"))[1]["mixed"]["noise"] == best.noise_id


def test_mixing_again_only_redoes_what_changed(tmp_path):
    _take(tmp_path, "one")
    _noise(tmp_path)
    assert len(nz.mix_all(tmp_path)) == 1
    assert nz.mix_all(tmp_path) == []
    newer = _noise(tmp_path, seed=3)
    assert [d.name for d in nz.mix_all(tmp_path)] == ["one-tv"]
    assert _read(store.take_dir(tmp_path, "one-tv"))[1]["mixed"]["noise"] == newer.noise_id


def test_a_mix_that_would_distort_is_turned_down_as_a_whole(tmp_path):
    _take(tmp_path, "one", level=0.9)
    _noise(tmp_path, level=0.1)
    [mixed] = nz.mix_all(tmp_path)
    audio, meta = _read(mixed)
    assert np.abs(audio).max() < 0.999 and meta["mixed"]["gain"] < 1


def test_status_counts_mixed_takes_apart(tmp_path):
    _take(tmp_path, "one")
    before = store.summarize(tmp_path)
    _noise(tmp_path)
    nz.mix_all(tmp_path)
    after = store.summarize(tmp_path)
    mixed = after.pop("phone_mixed")
    assert after == before and mixed["half tv"]["verified"] == 1


def test_a_mixed_take_does_not_stand_in_for_a_recorded_one(tmp_path):
    _take(tmp_path, "one")
    _noise(tmp_path)
    [mixed] = nz.mix_all(tmp_path)
    (store.take_dir(tmp_path, "one") / "take.json").unlink()
    assert not store.has_phone_take(tmp_path, "a" * 64, "half")
    with pytest.raises(AlignmentError, match="mixed"):
        rig.reverify_take(tmp_path, mixed)


# --------------------------------------------------------------------------- the commands


def test_commands_record_and_mix(tmp_path, monkeypatch, capsys):
    from pipeline.cli import main

    asked = {}

    def backend(phone, record_s, play):
        asked.update(record_s=record_s, play=play)
        return NoisePhone(_hiss(180, LOUD))

    _take(tmp_path, "one")
    monkeypatch.setattr(ph, "find_phone", lambda: PHONE)
    monkeypatch.setattr(ph, "PhoneBackend", backend)
    assert main(["corpus", "noise", "--kind", "tv", "--spot", "half", "--root", str(tmp_path)]) == 0
    assert asked["play"] is False and asked["record_s"] > 180
    assert "SECRET123" not in capsys.readouterr().out
    assert main(["corpus", "mix", "--root", str(tmp_path)]) == 0
    assert "1 noisy" in capsys.readouterr().out


def test_mix_without_noise_says_what_to_do(tmp_path, capsys):
    from pipeline.cli import main

    _take(tmp_path, "one")
    assert main(["corpus", "mix", "--root", str(tmp_path)]) != 0
    assert "corpus noise" in capsys.readouterr().err
