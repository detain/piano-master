"""P0.7.4: background noise, recorded by the phone and mixed into its takes.

Sounds add up in air as numbers do, provided the phone does not change its level
by itself (``phone-check`` tests that). So the TV or people talking are recorded
once per spot, without the piano, and added to the music here at the level they
had. ::

    <root>/noise/<noise_id>/   audio.wav, noise.json
    <root>/takes/<take_id>-tv/ a mixed take: the same notes, "mixed" in take.json
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import soundfile as sf

from pipeline.corpus import store
from pipeline.corpus.align import MAX_CLIPPED_SAMPLES, clipped_samples, to_mono
from pipeline.corpus.midi_io import read_aligned_note_ons

NOISE_SCHEMA = "keyquest.corpus.noise/v1"
KINDS = ("tv", "talking")
LEVEL_BAND_HZ = (200.0, 6500.0)  # what matters for hearing the piano; rumble and hiss do not
MIN_ABOVE_QUIET_DB = 6.0
MIN_LENGTH = 0.9  # of the time asked for
CROSSFADE_S = 1.0
MAX_PEAK = 0.98


@dataclass(frozen=True)
class NoiseResult:
    noise_id: str
    directory: Path
    usable: bool
    reason: str
    duration_s: float
    above_quiet_db: float | None  # None: no phone take at this spot to compare with


def _band(mono: np.ndarray, sr: int) -> np.ndarray:
    from scipy.signal import butter, sosfiltfilt

    return sosfiltfilt(butter(4, LEVEL_BAND_HZ, "bandpass", fs=sr, output="sos"), mono)


def _db(x: np.ndarray) -> float:
    return 10 * math.log10(float(np.mean(x**2)) + 1e-15) if x.size else -150.0


def _usual_level_db(mono: np.ndarray, sr: int) -> float:
    """The median second: a single bang does not make a noisy room."""
    x = _band(mono, sr)
    return float(np.median([_db(x[i:i + sr]) for i in range(0, max(1, x.size - sr + 1), sr)]))


def _phone_takes(root: Path) -> list[tuple[Path, dict]]:
    """Verified, unmixed phone takes, newest first."""
    found = []
    for entry in store.read_manifest(root).values():
        directory = store.take_dir(root, entry["take_id"])
        if entry["status"] == "verified" and store.is_quiet_phone(entry) and (directory / "take.json").exists():
            found.append((directory, store.read_take_json(directory)))
    return sorted(found, key=lambda t: t[1]["recorded_utc"], reverse=True)


def _same_place(meta: dict, spot: str, model: str) -> bool:
    return meta["capture"]["spot"] == spot and meta["capture"]["phone_model"] == model


def _quiet_level_db(root: Path, spot: str, model: str) -> float | None:
    """The room without noise: the moments before the start click of the newest takes."""
    levels = []
    for directory, meta in _phone_takes(root):
        if _same_place(meta, spot, model) and len(levels) < 5:
            sr = meta["sample_rate"]
            audio, _ = sf.read(directory / "audio.wav", always_2d=True,
                               start=int(0.3 * sr), stop=int((meta["click"]["audio_s"][0] - 0.15) * sr))
            levels.append(_db(_band(to_mono(audio), sr)))
    return float(np.median(levels)) if levels else None


def record_noise(backend, root: Path, *, kind: str, spot: str, phone, seconds: float) -> NoiseResult:
    """Records ``seconds`` of noise; stored even when not usable, but then never mixed."""
    recorded = datetime.now(UTC)
    backend.start()
    audio, _ = backend.stop()
    sr = backend.sample_rate
    audio = audio[: int(seconds * sr)]
    length, mono = len(audio) / sr, to_mono(audio)

    quiet = _quiet_level_db(root, spot, phone.model)
    above = _usual_level_db(mono, sr) - quiet if quiet is not None and mono.size else None
    reason = "ok"
    if length < MIN_LENGTH * seconds:
        reason = f"only {length:.0f} s were recorded instead of {seconds:.0f}"
    elif (clipped := clipped_samples(audio)) > MAX_CLIPPED_SAMPLES:
        reason = f"clipped ({clipped} samples at full scale) - too loud for the phone, turn it down"
    elif above is not None and above < MIN_ABOVE_QUIET_DB:
        reason = (f"most of it is only {above:.0f} dB louder than the quiet room (need {MIN_ABOVE_QUIET_DB:.0f}) - "
                  "turn it up, or keep talking without long breaks")

    base = noise_id = f"{recorded:%Y%m%dT%H%M%S}Z-{spot}-{kind}"
    n = 1
    while (directory := root / "noise" / noise_id).exists():
        n += 1
        noise_id = f"{base}-{n}"
    directory.mkdir(parents=True)
    sf.write(directory / "audio.wav", audio, sr, subtype="PCM_24")
    (directory / "noise.json").write_text(json.dumps({
        "schema": NOISE_SCHEMA, "noise_id": noise_id, "recorded_utc": recorded.isoformat(timespec="microseconds"),
        "kind": kind, "spot": spot, "phone_model": phone.model, "android": phone.android,
        "sample_rate": sr, "duration_s": round(length, 3), "above_quiet_db": above,
        "usable": reason == "ok", "reason": reason, "sha256": store.sha256_file(directory / "audio.wav"),
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return NoiseResult(noise_id, directory, reason == "ok", reason, length, above)


# --------------------------------------------------------------------------- mixing


def usable_noises(root: Path) -> list[tuple[Path, dict]]:
    """The newest usable recording of each kind, spot and phone."""
    metas = [(p.parent, json.loads(p.read_text(encoding="utf-8"))) for p in (root / "noise").glob("*/noise.json")]
    newest: dict[tuple, tuple[Path, dict]] = {}
    for directory, meta in sorted(metas, key=lambda t: t[1]["recorded_utc"]):
        if meta["usable"]:
            newest[meta["kind"], meta["spot"], meta["phone_model"]] = (directory, meta)
    return list(newest.values())


def _stretch(noise: np.ndarray, sr: int, length: int, seed: str) -> tuple[np.ndarray, int]:
    """(``length`` samples of ``noise``, where in it they start); goes round if it is too short."""
    rng = np.random.default_rng(int.from_bytes(hashlib.sha256(seed.encode()).digest()[:8], "big"))
    if noise.size >= length:
        start = int(rng.integers(0, noise.size - length + 1))
        return noise[start:start + length], start
    fade = min(int(CROSSFADE_S * sr), noise.size // 4)
    start = int(rng.integers(0, noise.size - 2 * fade))
    up = np.sin(np.linspace(0, np.pi / 2, fade))
    out = noise[start:].copy()
    while out.size < length:
        joined = out[-fade:] * up[::-1] + noise[:fade] * up
        out = np.concatenate([out[:-fade], joined, noise[fade:]])
    return out[:length], start


def _mix(root: Path, take: Path, meta: dict, noise_dir: Path, noise: dict) -> Path:
    take_id = f"{meta['take_id']}-{noise['kind']}"
    directory = store.take_dir(root, take_id)
    audio, sr = sf.read(take / "audio.wav", always_2d=True)
    sound = to_mono(sf.read(noise_dir / "audio.wav", always_2d=True)[0])
    added, start = _stretch(sound, sr, len(audio), f"{meta['take_id']} {noise['noise_id']}")
    onsets = [t for t, _, _ in read_aligned_note_ons(take / "aligned.mid")]
    music = slice(int(onsets[0] * sr), int((onsets[-1] + 1) * sr))
    snr = _db(_band(to_mono(audio), sr)[music]) - _db(_band(added, sr)[music])
    mixed = audio + added[:, None]
    gain = min(1.0, MAX_PEAK / float(np.abs(mixed).max()))

    directory.mkdir(parents=True, exist_ok=True)
    (directory / "take.json").unlink(missing_ok=True)  # until everything else is in place
    sf.write(directory / "audio.wav", mixed * gain, sr, subtype="PCM_24")
    for name in ("aligned.mid", "raw_midi.jsonl"):
        shutil.copyfile(take / name, directory / name)
    result = {
        **meta,
        "take_id": take_id,
        "capture": {**meta["capture"], "noise": noise["kind"]},
        "mixed": {
            "take": meta["take_id"], "noise": noise["noise_id"], "noise_start_s": start / sr,
            "snr_db": round(snr, 2), "gain": gain, "mixed_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        },
        "reason": f"mixed from {meta['take_id']} and {noise['noise_id']}",
        "files": {p.name: store.sha256_file(p) for p in sorted(directory.iterdir()) if p.name != "take.json"},
    }
    store.write_take_json(directory, result)
    store.append_manifest(root, result)
    return directory


def mix_all(root: Path) -> list[Path]:
    """Noisy versions of the newest phone take of each song and spot, where not made yet."""
    takes: dict[tuple, tuple[Path, dict]] = {}
    for directory, meta in _phone_takes(root):
        place = meta["capture"]["spot"], meta["capture"]["phone_model"]
        takes.setdefault((meta["source"]["sha256"], *place), (directory, meta))
    made = []
    for noise_dir, noise in usable_noises(root):
        for take, meta in takes.values():
            if not _same_place(meta, noise["spot"], noise["phone_model"]):
                continue
            done = store.take_dir(root, f"{meta['take_id']}-{noise['kind']}") / "take.json"
            if done.exists() and store.read_take_json(done.parent)["mixed"]["noise"] == noise["noise_id"]:
                continue
            made.append(_mix(root, take, meta, noise_dir, noise))
    return made
