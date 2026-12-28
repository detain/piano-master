"""P0.7.4: recording the keyboard through an Android phone's microphone.

scrcpy pulls the phone's unprocessed microphone to the PC and writes a WAV file.
Everything else (playing, sync clicks, verification, storage) is the normal rig.
Design: ``docs/specs/phone-capture.md``.
"""

from __future__ import annotations

import contextlib
import math
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import mido
import numpy as np
import soundfile as sf

from pipeline.corpus import capture, rig
from pipeline.corpus.align import to_mono
from pipeline.corpus.capture import CaptureBackend, CaptureError, KeyboardPort
from pipeline.corpus.midi_io import RawEvent, playback_schedule, read_aligned_note_ons

MIN_SDK = 30  # Android 11, the first that lets scrcpy hear the microphone
START_TIMEOUT_S = 20.0
STOP_TIMEOUT_S = 20.0
BYTES_PER_S = 48000 * 2 * 2  # scrcpy's raw audio: 48 kHz, stereo, 16 bit
WAV_HEADER = 44
# Time scrcpy may spend connecting, which counts towards its time limit.
MARGIN_S = 8.0


# --------------------------------------------------------------------------- the phone


@dataclass(frozen=True)
class Phone:
    serial: str  # for adb only; never stored
    model: str
    android: str
    sdk: int


def find_tool(name: str) -> str:
    """Path of ``adb`` or ``scrcpy``; also right after winget installed it, before PATH knows."""
    if found := shutil.which(name):
        return found
    winget = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet"
    for path in [winget / "Links" / f"{name}.exe", *sorted(winget.glob(f"Packages/*/**/{name}.exe"))]:
        if path.is_file():
            return str(path)
    raise CaptureError(f"{name} not found — run: winget install Genymobile.scrcpy")


def run_adb(*args: str) -> str:
    try:
        done = subprocess.run([find_tool("adb"), *args], capture_output=True, text=True, timeout=30, check=False)
    except subprocess.TimeoutExpired as exc:
        raise CaptureError("adb did not answer within 30 s — unplug the phone, plug it in again and retry") from exc
    if done.returncode:
        raise CaptureError(f"adb: {(done.stderr or done.stdout).strip()}")
    return done.stdout


def find_phone(adb: Callable[..., str] = run_adb) -> Phone:
    rows = [line.split() for line in adb("devices").splitlines()[1:] if line.strip()]
    if not rows:
        raise CaptureError("no phone found — plug it in by USB and turn on USB debugging "
                           "(Settings > Developer options)")
    ready = [row for row in rows if row[1] == "device"]
    if len(ready) > 1:  # may be one phone, on USB and Wi-Fi at once
        phones = {adb("-s", row[0], "shell", "getprop", "ro.serialno").strip() for row in ready}
        if len(phones) > 1:
            raise CaptureError(f"{len(phones)} Android devices are connected — leave only one plugged in")
        ready.sort(key=lambda row: row[0] not in phones)  # over USB it goes by its own serial number
    serial, state = (ready or rows)[0][:2]
    if state == "unauthorized":
        raise CaptureError("the phone has not approved this PC — unlock it and tap Allow on 'Allow USB debugging?'")
    if state != "device":
        raise CaptureError(f"the phone is {state} — unplug it, plug it in again and unlock it")

    def prop(name: str) -> str:
        return adb("-s", serial, "shell", "getprop", name).strip()

    phone = Phone(serial, prop("ro.product.model"), prop("ro.build.version.release"), int(prop("ro.build.version.sdk")))
    if phone.sdk < MIN_SDK:
        raise CaptureError(f"{phone.model} runs Android {phone.android}; recording its microphone needs Android 11 or newer")
    return phone


# --------------------------------------------------------------------------- recording


def scrcpy_options(phone: Phone, wav: Path, record_s: float) -> list[str]:
    return [
        f"--serial={phone.serial}", "--no-video", "--no-window", "--no-control", "--no-playback",
        "--audio-source=mic-unprocessed", "--audio-codec=raw", "--require-audio",
        f"--record={wav}", f"--time-limit={math.ceil(record_s)}",
    ]


def live_channels(audio: np.ndarray) -> np.ndarray:
    """``audio`` without channels 20 dB quieter than the loudest: some phones deliver
    one microphone as stereo with a nearly empty second channel."""
    level = audio.std(axis=0)
    return audio[:, level * 10 >= level.max()]


class PhoneBackend(KeyboardPort):
    """Plays over USB MIDI, records with scrcpy.

    On Windows scrcpy cannot be asked to stop early without spoiling its file, so
    it gets a time limit (``record_s``) and ``stop`` waits for it. With ``play``
    off it only records and needs no piano.
    """

    channels = 2

    def __init__(self, phone: Phone, *, record_s: float, midi_out: str | None = None,
                 play: bool = True, command: list[str] | None = None) -> None:
        if play:
            self._mido = capture._require_midi()
            self.midi_out_name = capture._pick_midi(self._mido.get_output_names(), midi_out, "out")
        self.sample_rate = 48000
        self._phone = phone
        self._record_s = record_s
        self._command = command or [find_tool("scrcpy")]
        self._lock = threading.Lock()
        self._events: list[RawEvent] = []
        self._process: subprocess.Popen | None = None
        self._folder: Path | None = None
        self._audio_zero = 0.0

    def start(self) -> None:
        self._folder = Path(tempfile.mkdtemp(prefix="keyquest-phone-"))
        try:
            if self._mido is not None:
                self._out = self._mido.open_output(self.midi_out_name)
            env = dict(os.environ)
            with contextlib.suppress(CaptureError):
                env["ADB"] = find_tool("adb")  # two adb versions would keep restarting each other
            with (self._folder / "log.txt").open("w", encoding="utf-8") as log:
                self._process = subprocess.Popen(
                    [*self._command, *scrcpy_options(self._phone, self._wav, self._record_s)],
                    stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env,
                )
            self._wait_for_sound()
        except BaseException:
            self._abandon()
            raise

    @property
    def _wav(self) -> Path:
        return self._folder / "phone.wav"

    def _log(self) -> str:
        text = (self._folder / "log.txt").read_text(encoding="utf-8", errors="replace").strip()
        return text.replace(self._phone.serial, "(phone)")[-600:] or "(it said nothing)"

    def _recorded_s(self) -> float:
        try:
            with self._wav.open("rb") as f:  # the folder listing lags behind for a file being written
                return max(0, f.seek(0, os.SEEK_END) - WAV_HEADER) / BYTES_PER_S
        except OSError:
            return 0.0

    def _wait_for_sound(self) -> None:
        deadline = time.monotonic() + START_TIMEOUT_S
        while (got := self._recorded_s()) < 0.5:
            if self._process.poll() is not None:
                raise CaptureError(f"scrcpy stopped before recording anything: {self._log()}")
            if time.monotonic() > deadline:
                raise CaptureError(f"no sound from the phone after {START_TIMEOUT_S:.0f} s — unlock it and try "
                                   f"again. scrcpy said: {self._log()}")
            time.sleep(0.05)
        self._audio_zero = self.now() - got

    def host_to_sample_estimate(self, host_s: float) -> float:
        return (host_s - self._audio_zero) * self.sample_rate

    def send(self, data: list[int]) -> float:
        if self._process is not None and self._process.poll() is not None:
            raise CaptureError(f"the phone was disconnected or stopped recording: {self._log()}")
        return super().send(data)

    def midi_in_events(self) -> list[RawEvent]:
        return []

    def stop(self) -> tuple[np.ndarray, int]:
        if sys.exc_info()[0] is not None:  # interrupted: nothing to save, do not sit out the time limit
            self._abandon()
            return np.zeros((0, self.channels), np.float32), 0
        try:
            self._process.wait(self._record_s + STOP_TIMEOUT_S)
            audio, self.sample_rate = sf.read(self._wav, dtype="float32", always_2d=True)
        except (subprocess.TimeoutExpired, sf.LibsndfileError) as exc:
            raise CaptureError(f"scrcpy left no usable recording: {self._log()}") from exc
        finally:
            self._abandon()
        return live_channels(audio), 0

    def _abandon(self) -> None:
        """Ends scrcpy if it still runs, frees the MIDI port, removes the temporary files."""
        process, self._process = self._process, None
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
        out, self._out = self._out, None
        if out is not None:
            with contextlib.suppress(Exception):
                for channel in range(16):  # a song cut short leaves notes sounding
                    out.send(self._mido.Message.from_bytes([0xB0 | channel, 64, 0]))
                    out.send(self._mido.Message.from_bytes([0xB0 | channel, 123, 0]))
            with contextlib.suppress(Exception):
                out.close()
        if self._folder is not None:
            shutil.rmtree(self._folder, ignore_errors=True)


# --------------------------------------------------------------------------- the one-song check

REFERENCE_NOTE, REFERENCE_VELOCITY = 72, 64  # C5, used for nothing else in the check song
REFERENCE_HZ = 523.25
MAX_LEVEL_CHANGE_DB = 2.0


def write_check_song(path: Path) -> Path:
    """40 s: three equal soft notes, a scale, loud chords, the same soft notes, more scale."""
    notes: list[tuple[float, float, int, int]] = []  # start, length, pitch, velocity
    t = 0.0

    def add(pitches: list[int], step: float, length: float, velocity: int) -> None:
        nonlocal t
        notes.extend((t, length, p, velocity) for p in pitches)
        t += step

    scale = [p for p in range(40, 97) if p != REFERENCE_NOTE]
    for _ in range(3):
        add([REFERENCE_NOTE], 1.0, 0.5, REFERENCE_VELOCITY)
    for i in range(40):
        add([scale[(i * 23) % len(scale)]], 0.3, 0.25, 55 + (i * 17) % 50)
    for i in range(16):
        add([[40, 52, 56, 59, 64, 68], [44, 47, 56, 59, 71, 76]][i % 2], 0.4, 0.3, 118)
    t += 0.8
    for _ in range(3):
        add([REFERENCE_NOTE], 1.0, 0.5, REFERENCE_VELOCITY)
    for i in range(20):
        add([scale[(i * 31) % len(scale)]], 0.3, 0.25, 55 + (i * 17) % 50)

    events = sorted([(s, "note_on", p, v) for s, _, p, v in notes] + [(s + d, "note_off", p, 0) for s, d, p, _ in notes])
    song = mido.MidiFile(ticks_per_beat=500)
    track = mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=500_000, time=0)])
    song.tracks.append(track)
    tick = 0
    for s, kind, pitch, velocity in events:
        at = round(s * 1000)
        track.append(mido.Message(kind, note=pitch, velocity=velocity, time=at - tick))
        tick = at
    path.parent.mkdir(parents=True, exist_ok=True)
    song.save(str(path))
    return path


def take_length_s(song: Path) -> float:
    """How long scrcpy must record for one take of ``song``."""
    body = playback_schedule(song)[-1][0]
    return rig.LEAD_S + 2 * rig.GUARD_S + body + rig.BATCH_RELEASE_S + rig.TAIL_S + MARGIN_S


def level_change_db(mono: np.ndarray, sr: int, notes: list[tuple[float, int, int]]) -> float:
    """How much louder the reference notes after the loud passage are than those before it.

    The median over the note's four lowest partials: a changed gain moves them all
    alike, while someone moving in the room changes the echoes of one or two.
    """
    n = int(0.38 * sr)
    taper, time_s = np.hanning(n), np.arange(n) / sr
    starts = [int((t + 0.02) * sr) for t, pitch, _ in notes if pitch == REFERENCE_NOTE]
    change = []
    for h in (1, 2, 3, 4):
        # Piano strings sound their upper partials a little sharp.
        hz = REFERENCE_HZ * h * math.sqrt(1 + 4e-4 * h * h) * np.linspace(0.996, 1.004, 9)
        waves = taper * np.exp(-2j * np.pi * hz[:, None] * time_s)
        level = [20 * np.log10(np.abs(waves @ mono[lo:lo + n]).max() + 1e-12) for lo in starts if lo + n <= len(mono)]
        change.append(np.median(level[3:]) - np.median(level[:3]))
    return float(np.median(change))


@dataclass(frozen=True)
class CheckReport:
    take: rig.TakeResult
    peak: float
    level_change_db: float | None
    problems: list[str]

    @property
    def usable(self) -> bool:
        return not self.problems


def run_check(phone: Phone, root: Path, make_backend: Callable[[float], CaptureBackend],
              *, say: Callable[[str], None] = print) -> CheckReport:
    """Records the check song through ``phone`` and looks for reasons not to go on."""
    song = write_check_song(root / "phone-check.mid")
    take = rig.record_take(
        make_backend(take_length_s(song)), root, mode="batch", label="phone-check", source_midi=song, say=say,
        capture={"path": "phone", "spot": "check", "noise": "quiet", "phone_model": phone.model,
                 "android": phone.android},
    )
    audio, sr = sf.read(take.directory / "audio.wav", always_2d=True)
    problems, change = [], None
    aligned = take.directory / "aligned.mid"
    if aligned.exists():
        change = level_change_db(to_mono(audio), sr, read_aligned_note_ons(aligned))
        if abs(change) > MAX_LEVEL_CHANGE_DB:
            problems.append(f"the phone changes its recording level by itself ({change:+.1f} dB after loud playing), "
                            "so noise cannot be mixed in realistically afterwards")
    elif "click" in take.reason:
        problems.append("the phone did not hear the piano — unplug the cable from PHONES/OUTPUT so the speakers "
                        "work, check the piano's volume, and put the phone on the music stand")
    if take.status != "verified":
        problems.append(take.reason)
    return CheckReport(take, float(np.abs(audio).max(initial=0.0)), change, problems)
