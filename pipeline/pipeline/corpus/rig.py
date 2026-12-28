"""Take orchestration: live record, batch play, re-verify (plan P0.7.1–P0.7.3).

Timeline of every take (host clock)::

    start ─ [ setup ] ─ lead ─ HEAD CLICK ─ guard ─ [ body ] ─ guard ─ TAIL CLICK ─ tail ─ stop

The body is either the player (live) or a MIDI file sent to the keyboard
(batch). Clicks are a loud high note sent to the keyboard; the hands-off
guard gaps keep them isolated so they are unambiguous in the audio.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import soundfile as sf

from pipeline.corpus import store
from pipeline.corpus.align import (
    ATTACK_BAND_HZ,
    LINE_IN_PEAK,
    MAX_CLIPPED_SAMPLES,
    PHONE_ATTACK_BAND_HZ,
    AlignmentConfig,
    AlignmentError,
    ClockMap,
    clipped_samples,
    detect_click,
    find_attacks,
    locate_clicks,
    time_room_click,
    to_mono,
    verify_alignment,
)
from pipeline.corpus.capture import CaptureBackend
from pipeline.corpus.compare import Recording, compare_recordings
from pipeline.corpus.instrument import InstrumentSetup
from pipeline.corpus.midi_io import (
    RawEvent,
    note_on_pitches,
    note_on_times,
    playback_schedule,
    read_raw_events,
    write_aligned_midi,
    write_raw_events,
)

RIG_VERSION = "p0.7-v1"
CLICK_NOTE = 108  # C8: high, short decay, far above most playing
CLICK_VELOCITY = 127
CLICK_LENGTH_S = 0.08
LEAD_S = 1.0
RESET_SETTLE_S = 0.2  # the keyboard needs a moment after a GM reset
GUARD_S = 1.5  # silence around each click
TAIL_S = 1.0
BATCH_RELEASE_S = 3.0  # let the last notes ring out before the tail click
ERROR_TRIES = 3  # per file, for device errors rather than failed takes
ERROR_WAIT_S = 30.0  # time for a USB device to come back
DEFAULT_ALIGNMENT = AlignmentConfig()
DEFAULT_SETUP = InstrumentSetup()


@dataclass(frozen=True)
class TakeResult:
    take_id: str
    directory: Path
    status: str  # verified | failed | error (nothing recorded)
    reason: str
    duration_s: float
    notes: int
    residual_p95_ms: float | None


def _click(backend: CaptureBackend) -> float:
    t = backend.send([0x90, CLICK_NOTE, CLICK_VELOCITY])
    backend.sleep_until(t + CLICK_LENGTH_S)
    backend.send([0x80, CLICK_NOTE, 0])
    return t


def _all_notes_off(backend: CaptureBackend, channels: set[int]) -> None:
    for ch in sorted(channels):
        backend.send([0xB0 | ch, 64, 0])  # sustain off
        backend.send([0xB0 | ch, 123, 0])  # all notes off


def _set_up_instrument(
    backend: CaptureBackend, setup: InstrumentSetup, schedule: list[tuple[float, list[int]]]
) -> None:
    # A channel whose file picks another instrument is left to the file: our
    # bank would stick to its program change and select some other voice.
    own_voice = {
        data[0] & 0x0F for _, data in schedule
        if data[0] & 0xF0 == 0xC0 and setup.voice and data[1] != setup.voice.program - 1
    }
    # Channel 0 always counts: the sync clicks play on it.
    channels = {0} | {data[0] & 0x0F for _, data in schedule}
    backend.sleep_until(backend.send(setup.reset_message()) + RESET_SETTLE_S)
    for message in setup.messages(channels - own_voice):
        backend.send(message)


def record_take(
    backend: CaptureBackend,
    root: Path,
    *,
    mode: str,
    label: str,
    source_midi: Path | None = None,
    setup: InstrumentSetup = DEFAULT_SETUP,
    duration_s: float | None = None,
    should_stop: Callable[[], bool] = lambda: False,
    say: Callable[[str], None] = print,
    cfg: AlignmentConfig = DEFAULT_ALIGNMENT,
    devices: dict | None = None,
    capture: dict | None = None,
    reference_root: Path | None = None,
) -> TakeResult:
    """Captures one take, verifies it, writes it into the corpus.

    ``capture`` says how the sound was picked up when not by line-in, e.g.
    ``{"path": "phone", "spot": "stand"}``. A phone take is checked against the
    line-in take of the same song in ``reference_root`` (default ``root``), if any.
    """
    if mode not in ("live", "batch"):
        raise ValueError(f"unknown mode {mode!r}")
    schedule = playback_schedule(source_midi) if mode == "batch" and source_midi else []
    if mode == "batch" and not schedule:
        raise ValueError(f"{source_midi}: no MIDI channel messages to play")
    recorded = datetime.now(UTC)

    backend.start()
    t0 = backend.now()
    truth: list[RawEvent] = []
    clicks: list[float] = []
    try:
        if mode == "live":
            say("Hands off the keys - sync click coming...")
        else:
            _set_up_instrument(backend, setup, schedule)
        backend.sleep_until(t0 + LEAD_S)
        clicks.append(_click(backend))
        body_start = clicks[0] + GUARD_S
        backend.sleep_until(body_start)

        if mode == "batch":
            channels = {data[0] & 0x0F for _, data in schedule}
            for offset, data in schedule:
                backend.sleep_until(body_start + offset)
                truth.append(RawEvent(backend.send(data), "out", data))
            backend.sleep_until(backend.now() + BATCH_RELEASE_S)
            _all_notes_off(backend, channels)
        else:
            say("Play now." + (f" Recording for {duration_s:.0f}s." if duration_s else
                               " Press Enter when finished."))
            end = body_start + duration_s if duration_s else None
            while not should_stop() and (end is None or backend.now() < end):
                backend.sleep_until(backend.now() + 0.05)
            say("Stop playing and let the notes ring out - hands off for the tail click...")

        backend.sleep_until(backend.now() + GUARD_S)
        clicks.append(_click(backend))
        backend.sleep_until(clicks[1] + TAIL_S)
    finally:
        audio, overflows = backend.stop()

    raw = list(truth) if mode == "batch" else backend.midi_in_events()
    # The raw log also keeps the rig's clicks and housekeeping for forensics.
    log = sorted(
        raw + [RawEvent(t, "out", [0x90, CLICK_NOTE, CLICK_VELOCITY]) for t in clicks],
        key=lambda e: e.t,
    )
    click_estimates = [backend.host_to_sample_estimate(t) / backend.sample_rate for t in clicks]

    take_id, directory = store.create_take_dir(root, store.new_take_id(mode, label, recorded))
    sf.write(directory / "audio.wav", audio, backend.sample_rate, subtype="PCM_24")
    write_raw_events(directory / "raw_midi.jsonl", log)
    meta = {
        "schema": store.TAKE_SCHEMA,
        "take_id": take_id,
        "recorded_utc": recorded.isoformat(timespec="seconds"),
        "mode": mode,
        "label": label,
        "rig_version": RIG_VERSION,
        "source": (
            {"name": source_midi.name, "path": str(source_midi), "sha256": store.sha256_file(source_midi)}
            if source_midi else None
        ),
        "devices": devices or {},
        "capture": capture or {"path": "line-in"},
        "instrument": setup.to_dict() if mode == "batch" else None,
        "sample_rate": backend.sample_rate,
        "channels": int(audio.shape[1]) if audio.ndim == 2 else 1,
        "duration_s": round(len(audio) / backend.sample_rate, 3),
        "audio_overflows": overflows,
        "click": {
            "note": CLICK_NOTE,
            "host_s": clicks,
            "estimated_audio_s": click_estimates,
        },
        "truth_direction": "out" if mode == "batch" else "in",
    }
    return _analyze_and_save(root, directory, meta, audio, raw, cfg, reference_root)


def _is_click(meta: dict, e: RawEvent) -> bool:
    return (
        len(e.data) > 1 and e.data[1] == meta["click"]["note"]
        and any(abs(e.t - c) < 1e-6 for c in meta["click"]["host_s"])
    )


def _stored_truth(directory: Path, meta: dict) -> list[RawEvent]:
    events = read_raw_events(directory / "raw_midi.jsonl")
    return [e for e in events if e.direction == meta["truth_direction"] and not _is_click(meta, e)]


def _line_in_recording(directory: Path) -> Recording:
    meta = store.read_take_json(directory)
    audio, sr = sf.read(directory / "audio.wav", always_2d=True)
    truth = _stored_truth(directory, meta)
    clock = ClockMap(meta["alignment"]["final_rate"], meta["alignment"]["final_offset"])
    return Recording(to_mono(audio), sr, clock, note_on_times(truth), note_on_pitches(truth))


def _analyze_and_save(
    root: Path,
    directory: Path,
    meta: dict,
    audio: np.ndarray,
    truth: list[RawEvent],
    cfg: AlignmentConfig,
    reference_root: Path | None = None,
) -> TakeResult:
    sr = meta["sample_rate"]
    mono = to_mono(audio)
    onsets = note_on_times(truth)
    meta["notes"] = int(onsets.size)
    meta["alignment"] = None
    meta["click"]["audio_s"] = None
    status, reason = "failed", ""
    try:
        if meta["audio_overflows"]:
            raise AlignmentError(f"audio input overflowed {meta['audio_overflows']}x (dropped audio)")
        if (clipped := clipped_samples(audio)) > MAX_CLIPPED_SAMPLES:
            raise AlignmentError(
                f"audio clipped ({clipped} samples at full scale) — turn the keyboard's volume "
                "or the line-in level down and record again"
            )
        time_click, note_sound, band_hz = detect_click, mono, ATTACK_BAND_HZ
        reference = None
        if (meta.get("capture") or {}).get("path") == "phone":
            # Nobody knows to better than a second or so when the phone started.
            head, tail = meta["click"]["host_s"]
            found = locate_clicks(mono, sr, meta["click"]["estimated_audio_s"][0], tail - head)
            meta["click"]["estimated_audio_s"] = [found, found + tail - head]
            time_click = time_room_click
            note_sound = mono * LINE_IN_PEAK / np.abs(mono).max()
            band_hz = PHONE_ATTACK_BAND_HZ
            if meta["source"]:
                reference = store.find_reference(
                    reference_root or root, meta["source"]["sha256"], meta["instrument"], sr
                )
        click_audio = [
            time_click(mono, sr, est) for est in meta["click"]["estimated_audio_s"]
        ]
        meta["click"]["audio_s"] = click_audio
        clock = ClockMap.from_clicks(meta["click"]["host_s"], click_audio)

        def locate(expected: np.ndarray) -> np.ndarray:
            return find_attacks(note_sound, sr, expected, window_s=cfg.match_window_ms / 1000, band_hz=band_hz)

        if reference:
            report = compare_recordings(
                Recording(mono, sr, clock, onsets, note_on_pitches(truth)), _line_in_recording(reference), cfg,
                reference_id=reference.name,
            )
        else:
            report = verify_alignment(onsets, locate, clock, click_audio, cfg, pitches=note_on_pitches(truth))
        meta["alignment"] = report.to_dict()
        status = "verified" if report.passed else "failed"
        reason = report.reason
        final = report.final_map
        write_aligned_midi(
            directory / "aligned.mid",
            [(float(final.to_audio(e.t)), e.data) for e in truth],
        )
    except AlignmentError as exc:
        reason = str(exc)
        (directory / "aligned.mid").unlink(missing_ok=True)

    meta["status"] = status
    meta["reason"] = reason
    meta["verified_utc"] = datetime.now(UTC).isoformat(timespec="seconds")
    meta["tolerances"] = {
        "tolerance_ms": cfg.tolerance_ms,
        "tolerance_percentile": cfg.tolerance_percentile,
        "min_match_rate": cfg.min_match_rate,
        "min_spacing_ms": cfg.min_spacing_ms,
        "min_checked": cfg.min_checked,
    }
    meta["files"] = {
        p.name: store.sha256_file(p)
        for p in sorted(directory.iterdir())
        if p.name != "take.json"
    }
    store.write_take_json(directory, meta)
    store.append_manifest(root, meta)
    align = meta["alignment"] or {}
    return TakeResult(
        meta["take_id"], directory, status, reason, meta["duration_s"], meta["notes"],
        align.get("residual_p95_ms"),
    )


def reverify_take(
    root: Path, directory: Path, cfg: AlignmentConfig = DEFAULT_ALIGNMENT, *, reference_root: Path | None = None
) -> TakeResult:
    """Re-runs alignment + verification on a stored take (e.g. after tuning tolerances)."""
    meta = store.read_take_json(directory)
    if meta.get("mixed"):
        raise AlignmentError(f"{directory.name} is mixed - verify {meta['mixed']['take']}, which it was made from")
    audio, sr = sf.read(directory / "audio.wav", always_2d=True)
    if sr != meta["sample_rate"]:
        raise AlignmentError(f"{directory}: audio.wav rate {sr} != take.json {meta['sample_rate']}")
    return _analyze_and_save(root, directory, meta, audio, _stored_truth(directory, meta), cfg, reference_root)


def play_batch(
    make_backend: Callable[[], CaptureBackend],
    root: Path,
    midi_files: list[Path],
    *,
    repeat: int = 1,
    retries: int = 2,
    setup: InstrumentSetup = DEFAULT_SETUP,
    say: Callable[[str], None] = print,
    cfg: AlignmentConfig = DEFAULT_ALIGNMENT,
    devices: dict | None = None,
    capture: dict | None = None,
    error_wait_s: float = ERROR_WAIT_S,
) -> list[TakeResult]:
    """P0.7.3: plays each file into the keyboard and captures it, unattended.

    A take that fails verification is re-recorded up to ``retries`` times —
    never hand-fixed (P0.7.2). An error (keyboard unplugged, unreadable file)
    is tried ``ERROR_TRIES`` times whatever ``retries`` is, then the run moves
    on to the next file: one hiccup must not end a night's recording.
    """
    results: list[TakeResult] = []
    for round_no in range(repeat):
        for path in midi_files:
            attempt = errors = 0
            while attempt <= retries and errors < ERROR_TRIES:
                say(f"[{round_no + 1}/{repeat}] {path.name} (attempt {attempt + errors + 1})")
                try:
                    result = record_take(
                        make_backend(), root, mode="batch", label=path.stem, source_midi=path,
                        setup=setup, say=say, cfg=cfg, devices=devices, capture=capture,
                    )
                except Exception as exc:  # noqa: BLE001 - MIDI and audio drivers raise their own types
                    errors += 1
                    reason = f"{type(exc).__name__}: {exc}"
                    results.append(TakeResult("-", root, "error", reason, 0.0, 0, None))
                    say(f"    error: {reason}")
                    if errors < ERROR_TRIES:
                        time.sleep(error_wait_s)
                    continue
                attempt += 1
                results.append(result)
                p95 = f"{result.residual_p95_ms:.2f} ms" if result.residual_p95_ms is not None else "-"
                say(f"    {result.status}: {result.reason} (p95 {p95}, {result.notes} notes)")
                if result.status == "verified":
                    break
    return results
