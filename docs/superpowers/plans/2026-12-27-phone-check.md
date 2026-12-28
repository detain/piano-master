# phone-check Implementation Plan

> **For agentic workers:** executed inline in one session (the user approved building this step). Steps use checkbox syntax.

**Goal:** `pipeline corpus phone-check` finds the Android phone, records a 40 s test song through its microphone and says whether the recording is usable.

**Architecture:** a second capture backend that plays over the same MIDI port but records with scrcpy. The rig, store and timing check stay as they are; the test take goes to its own corpus root, so it never counts as corpus material.

**Tech Stack:** Python, mido, scrcpy 5.1, adb, scipy (already a dependency of librosa).

**Spec:** `docs/specs/phone-capture.md`, "Order of work" step 1.

## Global Constraints
- Android 11+ (API 30); source `mic-unprocessed`, codec `raw`, 48 kHz WAV.
- Limits unchanged: 6 ms p95, 75% heard. Phone model and Android version are stored, never the serial number.
- Commit to master, then pull and push.

## Review Focus
- No phone, two phones, or an unapproved phone: say which, and what to do.
- PHONES cable left in, so the phone hears nothing: say so.
- scrcpy exits early (screen locked, audio refused): show its own message, do not hang.
- Recording starts up to seconds off the estimate: the clicks are still found.
- Room rumble louder than the click: the click is still found.

### Task 1: Find the clicks in room sound
**Files:** `pipeline/pipeline/corpus/align.py`, `pipeline/tests/test_corpus_phone.py`
**Produces:** `locate_clicks(mono, sr, expected_s, gap_s, *, search_s=3.0) -> float` (rough head-click time; raises `AlignmentError`); `treble(mono, sr) -> np.ndarray` (2 kHz high-pass, no delay).
- [ ] Tests: start 2.5 s off; rumble 20 dB over the click; loud notes near the head click; silence raises.
- [ ] Implement: C8-band envelope; best offset by the weaker of the two clicks `gap_s` apart.

### Task 2: Record with scrcpy
**Files:** `capture.py` (split the MIDI half of `HardwareBackend` into `KeyboardPort`), new `phone.py`, `rig.py` (`record_take(..., capture: dict | None)` stored in take.json; phone takes find clicks in `treble`).
**Produces:** `Phone(serial, model, android, sdk)`, `find_phone(adb) -> Phone`, `PhoneBackend(phone, *, record_s, midi_out=None, command=None)`.
- [ ] Tests, with a stand-in scrcpy script: records, waits for the file to close, reports an early exit with its message; the phone-list cases above.

### Task 3: The command
**Files:** `phone.py` (`write_check_song(path)`, `level_change_db(...)`, `run_check(...)`), `cli.py`, runbook.
- [ ] Tests on the simulated keyboard with echo, noise and unknown start: passes; automatic level is reported; silence says to unplug the cable.
- [ ] Full suite, runbook steps, commit, pull, push.
