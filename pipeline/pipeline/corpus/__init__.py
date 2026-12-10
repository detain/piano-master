"""DGX-520 ground-truth capture rig (plan §20 P0.7).

Records perfectly aligned (audio, MIDI) pairs from a real keyboard:

- ``align``   — sync-click detection, host→audio clock map, onset verification
- ``midi_io`` — raw event logs, aligned MIDI writer, batch playback schedule
- ``store``   — take directories, ``take.json``, the corpus ``manifest.jsonl``
- ``capture`` — real hardware backend (python-rtmidi + sounddevice; optional
  ``capture`` extra) and the backend protocol the rig drives
- ``rig``     — live record / batch play / re-verify orchestration

Everything except ``capture.HardwareBackend`` is pure and runs in CI; the
tests drive the rig end to end with a simulated keyboard.
"""
