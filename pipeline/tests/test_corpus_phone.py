"""P0.7.4 phone recordings: finding the clicks in room sound, recording through
scrcpy (a stand-in program here), and the one-song phone check."""

from __future__ import annotations

import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.signal import butter, sosfiltfilt

from pipeline.corpus import phone as ph
from pipeline.corpus.align import AlignmentError, locate_clicks, time_room_click
from pipeline.corpus.capture import CaptureError
from pipeline.corpus.rig import CLICK_NOTE
from pipeline.corpus.simulate import SimulatedKeyboard, render_tone

SR = 48000
PHONE = ph.Phone(serial="SECRET123", model="Test Phone", android="14", sdk=34)

# --------------------------------------------------------------------------- clicks


def _room(head_s: float = 4.0, gap_s: float = 12.0, rumble: float = 0.0) -> np.ndarray:
    """Two clicks with loud music in between, starting 1.5 s after the first."""
    n = int((head_s + gap_s + 2) * SR)
    mono = np.random.default_rng(0).normal(0, 3e-4, n)
    mono += rumble * np.sin(2 * np.pi * 50 * np.arange(n) / SR)
    for t in (head_s, head_s + gap_s):
        render_tone(mono, SR, CLICK_NOTE, 127, t, t + 0.08)
    for i, pitch in enumerate((84, 96, 60, 84, 72, 96) * 5):
        t = head_s + 1.5 + i * 0.25
        render_tone(mono, SR, pitch, 120, t, t + 0.2)
    return mono


@pytest.mark.parametrize("off_s", [-2.5, 0.0, 2.5])
def test_clicks_are_found_when_the_recording_start_is_only_roughly_known(off_s):
    assert locate_clicks(_room(), SR, 4.0 + off_s, 12.0) == pytest.approx(4.0, abs=0.03)


def test_clicks_are_found_and_timed_under_rumble_much_louder_than_they_are():
    mono = _room(rumble=0.9)
    rough = locate_clicks(mono, SR, 3.0, 12.0)
    assert time_room_click(mono, SR, rough) == pytest.approx(4.0, abs=0.002)


def test_a_louder_noise_just_before_the_click_is_not_taken_for_it():
    mono = _room()
    at = int(3.71 * SR)
    burst = np.random.default_rng(1).normal(0, 0.1, int(0.1 * SR))  # someone puts down a cup
    mono[at:at + burst.size] += burst
    assert time_room_click(mono, SR, locate_clicks(mono, SR, 3.9, 12.0)) == pytest.approx(4.0, abs=0.002)


def test_a_click_that_rings_on_is_found_at_its_start():
    mono = np.random.default_rng(0).normal(0, 3e-4, 18 * SR)
    t = np.arange(int(0.5 * SR)) / SR
    swell = np.minimum(0.6 + 2 * t, 1.0) * np.exp(-2 * np.maximum(t - 0.2, 0))  # echoes add to it at first
    for head in (4.0, 16.0):
        mono[int(head * SR):][: t.size] += 0.02 * swell * np.sin(2 * np.pi * 4186 * t)
    assert locate_clicks(mono, SR, 4.0, 12.0) == pytest.approx(4.0, abs=0.03)


def test_a_room_without_clicks_is_reported():
    with pytest.raises(AlignmentError, match="click"):
        locate_clicks(np.random.default_rng(0).normal(0, 3e-4, SR * 20), SR, 4.0, 12.0)


# --------------------------------------------------------------------------- finding the phone


def _adb(devices: str, props: dict[str, str] | None = None):
    props = props or {"ro.product.model": "Test Phone", "ro.build.version.release": "14", "ro.build.version.sdk": "34"}

    def adb(*args: str) -> str:
        if args == ("devices",):
            return "List of devices attached\n" + devices
        if args[-1] == "ro.serialno":  # the phone's own, however it is connected
            return args[1].removeprefix("adb-").split("-")[0]
        return props[args[-1]]

    return adb


def test_find_phone_reads_model_and_version():
    assert ph.find_phone(_adb("SECRET123\tdevice\n")) == PHONE


@pytest.mark.parametrize(("devices", "says"), [
    ("", "USB debugging"),
    ("A\tunauthorized\n", "Allow"),
    ("A\tdevice\nB\tdevice\n", "only one"),
    ("A\toffline\n", "offline"),
])
def test_find_phone_says_what_to_do(devices, says):
    with pytest.raises(CaptureError, match=says):
        ph.find_phone(_adb(devices))


WIFI = "adb-SECRET123-ntpsQA._adb-tls-connect._tcp"


@pytest.mark.parametrize(("devices", "serial"), [
    (f"SECRET123\tdevice\n{WIFI}\tdevice\n", "SECRET123"),
    (f"{WIFI}\tdevice\nSECRET123\tdevice\n", "SECRET123"),
    (f"{WIFI}\tdevice\n", WIFI),
    (f"{WIFI}\toffline\nSECRET123\tdevice\n", "SECRET123"),
])
def test_one_phone_on_usb_and_wifi_is_one_phone_and_usb_is_preferred(devices, serial):
    assert ph.find_phone(_adb(devices)).serial == serial


def test_find_phone_rejects_old_android():
    props = {"ro.product.model": "Old", "ro.build.version.release": "10", "ro.build.version.sdk": "29"}
    with pytest.raises(CaptureError, match="Android 11"):
        ph.find_phone(_adb("A\tdevice\n", props))


# --------------------------------------------------------------------------- scrcpy


@pytest.fixture
def midi(monkeypatch):
    port = SimpleNamespace(closed=False, sent=[])
    port.close = lambda: setattr(port, "closed", True)
    port.send = port.sent.append
    mido_ = SimpleNamespace(
        get_output_names=lambda: ["Piano"], open_output=lambda name: port,
        Message=SimpleNamespace(from_bytes=lambda data: data),
    )
    monkeypatch.setattr("pipeline.corpus.capture._require_midi", lambda: mido_)
    return port


def _stand_in(tmp_path: Path, body: str) -> list[str]:
    """A program that takes scrcpy's options and behaves like ``body``."""
    script = tmp_path / "scrcpy_stand_in.py"
    script.write_text(textwrap.dedent("""
        import sys, time, wave
        opt = dict(a[2:].split("=", 1) for a in sys.argv[1:] if a.startswith("--") and "=" in a)
    """) + textwrap.dedent(body), encoding="utf-8")
    return [sys.executable, str(script)]


_RECORDS = """
    end = time.time() + float(opt["time-limit"])
    f = open(opt["record"], "wb")
    w = wave.open(f, "wb"); w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
    while time.time() < end:
        w.writeframes(b"\\x10\\x00" * 2 * 4800); f.flush(); time.sleep(0.1)
    w.close()
"""


def test_phone_backend_records_until_the_file_is_closed(tmp_path, midi):
    backend = ph.PhoneBackend(PHONE, record_s=2, command=_stand_in(tmp_path, _RECORDS))
    backend.start()
    t = backend.send([0x90, 60, 64])
    assert abs(backend.host_to_sample_estimate(t) / SR - 0.5) < 1.5
    audio, overflows = backend.stop()
    assert audio.shape[1] == 2 and len(audio) > SR and overflows == 0
    assert backend.sample_rate == SR
    assert midi.closed and midi.sent[0] == [0x90, 60, 64]


def test_phone_backend_passes_on_scrcpys_own_message(tmp_path, midi):
    command = _stand_in(tmp_path, 'print("ERROR: Could not capture audio: unlock the device"); sys.exit(1)')
    started = time.monotonic()
    with pytest.raises(CaptureError, match="unlock the device"):
        ph.PhoneBackend(PHONE, record_s=60, command=command).start()
    assert time.monotonic() - started < 10 and midi.closed


def test_ctrl_c_does_not_wait_for_the_time_limit(tmp_path, midi):
    backend = ph.PhoneBackend(PHONE, record_s=60, command=_stand_in(tmp_path, _RECORDS))
    backend.start()
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        try:
            raise KeyboardInterrupt
        finally:
            backend.stop()
    assert time.monotonic() - started < 5 and midi.closed


_UNPLUGGED = """
    w = wave.open(opt["record"], "wb"); w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000)
    w.writeframes(b"\\x10\\x00" * 2 * 48000); w.close()
    time.sleep(0.5); print("WARN: Device disconnected"); sys.exit(2)
"""


def test_a_phone_lost_during_a_song_ends_it_and_quiets_the_piano(tmp_path, midi):
    backend = ph.PhoneBackend(PHONE, record_s=60, command=_stand_in(tmp_path, _UNPLUGGED))
    backend.start()
    with pytest.raises(CaptureError, match="disconnected"):
        for _ in range(100):
            backend.send([0x90, 60, 64])
            time.sleep(0.05)
    with pytest.raises(CaptureError):
        try:
            raise CaptureError("x")
        finally:
            backend.stop()
    assert [0xB0, 123, 0] in midi.sent and midi.closed


def test_phone_check_command_runs_the_check(tmp_path, monkeypatch, capsys):
    from pipeline.cli import main

    monkeypatch.setattr(ph, "find_phone", lambda: PHONE)
    monkeypatch.setattr(ph, "PhoneBackend", lambda phone, record_s, midi_out: RoomPhone(seed=1))
    assert main(["corpus", "phone-check", "--root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "The phone is ready" in out and "Test Phone" in out and "SECRET123" not in out


def test_scrcpy_is_asked_for_the_raw_microphone(tmp_path):
    options = ph.scrcpy_options(PHONE, tmp_path / "a.wav", 90)
    assert {"--audio-source=mic-unprocessed", "--audio-codec=raw", "--no-video", "--require-audio",
            "--time-limit=90", "--serial=SECRET123"} <= set(options)


# --------------------------------------------------------------------------- the check


class RoomPhone(SimulatedKeyboard):
    """The simulated keyboard heard through a phone across some air."""

    echo = 0.25  # reverberant to direct sound
    auto_level = False
    deaf = False
    gain = 0.3
    hiss = 0.0  # the Galaxy S25 Ultra's microphone hisses around 9 kHz
    someone_moves = False

    def host_to_sample_estimate(self, host_s: float) -> float:
        return super().host_to_sample_estimate(host_s) + 1.3 * self.sample_rate

    def stop(self):
        audio, overflows = super().stop()
        dry = audio[:, 0].astype(float)
        rng = np.random.default_rng(5)
        if self.deaf:
            return rng.normal(0, 3e-4, (dry.size, 2)), 0
        tail = np.arange(int(0.35 * SR)) / SR
        tail = rng.normal(0, 1, tail.size) * np.exp(-tail * 6.9 / 0.35)
        tail *= self.echo / np.sqrt(np.sum(tail**2))
        size = dry.size + tail.size
        wet = dry + np.fft.irfft(np.fft.rfft(dry, size) * np.fft.rfft(tail, size), size)[: dry.size]
        wet += 0.02 * np.sin(2 * np.pi * 50 * np.arange(dry.size) / SR)
        if self.auto_level:  # turns down within 50 ms of loud sound, recovers over seconds
            gain, step = np.ones(dry.size // 480 + 1), 480
            for i in range(1, gain.size):
                loud = np.abs(wet[(i - 1) * step:i * step]).max()
                gain[i] = min(gain[i - 1] * 1.002, 1.0, max(0.3, 0.3 / max(loud, 1e-6)))
            wet *= np.interp(np.arange(dry.size), np.arange(gain.size) * step, gain)
        if self.someone_moves:  # shifts the room's echoes: one frequency changes, the gain does not
            half = int(24.3 * SR)  # after the loud chords
            comb = sosfiltfilt(butter(1, [500, 550], "bandpass", fs=SR, output="sos"), wet)
            wet[half:] += 0.4 * comb[half:]
        noise = sosfiltfilt(butter(2, [7500, 11000], "bandpass", fs=SR, output="sos"), rng.normal(0, 1, wet.size))
        wet = self.gain * wet + self.hiss * noise / noise.std()
        return np.column_stack([wet, 0.01 * wet]), overflows  # scrcpy's second channel is all but empty


def _check(tmp_path: Path, **traits):
    kind = type("Room", (RoomPhone,), traits)
    return ph.run_check(PHONE, tmp_path, lambda record_s: kind(seed=1), say=lambda _: None)


def test_phone_check_passes_in_a_normal_room(tmp_path):
    report = _check(tmp_path)
    assert report.usable, report.problems
    assert report.take.status == "verified" and abs(report.level_change_db) < 1.0
    stored = (report.take.directory / "take.json").read_text(encoding="utf-8")
    assert '"phone_model": "Test Phone"' in stored and '"path": "phone"' in stored
    assert "SECRET123" not in stored


def test_phone_check_copes_with_a_quiet_hissing_microphone(tmp_path):
    report = _check(tmp_path, gain=0.03, hiss=5e-4)
    assert report.usable, report.problems


def test_phone_check_does_not_blame_the_phone_when_someone_moves(tmp_path):
    report = _check(tmp_path, someone_moves=True)
    assert abs(report.level_change_db) < 1.0
    assert report.usable, report.problems


def test_only_the_channel_with_sound_is_kept():
    sound = np.random.default_rng(0).normal(0, 0.01, 1000)
    assert ph.live_channels(np.column_stack([sound, 0.03 * sound])).tolist() == sound[:, None].tolist()
    assert ph.live_channels(np.column_stack([sound, 0.5 * sound])).shape == (1000, 2)
    assert ph.live_channels(np.zeros((10, 2))).shape == (10, 2)


def test_phone_check_reports_automatic_level(tmp_path):
    report = _check(tmp_path, auto_level=True)
    assert not report.usable and report.level_change_db < -2
    assert any("level" in p for p in report.problems)


def test_phone_check_says_to_unplug_the_cable_when_nothing_is_heard(tmp_path):
    report = _check(tmp_path, deaf=True)
    assert not report.usable and report.take.status == "failed"
    assert any("PHONES/OUTPUT" in p for p in report.problems)
