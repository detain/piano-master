# Phone recordings of the DGX-520 (P0.7.4): short design

Status: **approved** (2026-12-27). Built: `phone-check` (step 1).
First try on a Galaxy S25 Ultra (Android 17), piano volume at half: recording and clicks work, no
automatic level, but only 54% of the notes were heard, the soft ones being too quiet.

## Why
KeyQuest has to recognise notes through a phone's microphone in a real room. These
recordings, with known notes, let us measure how well it does (plan §8.6.4, P0.3.2).

## Goals
- One Android phone, three spots, one playing pass per spot: music stand, about 1 m, across the room.
- At least 60 minutes of verified music in total, in quiet, TV and talking versions.
- The PC does everything except moving the phone and making the noise.

## Not goals
- The plan's 24 combinations (five phones, several pianos). One phone gives 9.
- Replaying the whole corpus, a recorder inside KeyQuest, or note-recognition scoring.

## Approaches
1. **scrcpy (chosen by the user):** a PC tool that pulls the phone's unprocessed microphone
   over USB or Wi-Fi and saves WAV. Needs Android 11+ and USB debugging.
2. Recorder inside KeyQuest: the app's exact microphone path, but the most work.
3. Ordinary recorder app: nothing for the PC to run, but manual, and many apps alter the sound.

## Songs: 11 pieces, 24.7 minutes a pass, 74 minutes over three passes
All verified over line-in already. Together they cover single notes, chords, fast runs, soft and
loud: calibration notes, Bach Prelude in C, Für Elise, Gymnopédie 1, Maple Leaf Rag, Arabesque 1,
Chopin Op. 28 No. 4, In the Hall of the Mountain King, Burgmüller Op. 100 No. 3, Schumann Op. 15
No. 1, Fantaisie-Impromptu.

## How a pass works
- The PHONES/OUTPUT cable is unplugged so the speakers sound. USB stays in.
- For each song the rig starts scrcpy (`mic-unprocessed`, raw WAV, 48 kHz) with a time limit, as it
  cannot be stopped early on Windows, then plays the head click, the song and the tail click over MIDI.
- scrcpy does not say exactly when its recording began, so the rig finds the head click by its
  pitch (C8, 4186 Hz) in the first seconds. After that the take goes through the existing check.
- A failed song is recorded again, at most twice.

## Commands
| Command | What it does |
|---|---|
| `corpus phone-check` | Finds the phone, checks Android and the microphone, records a 40 s test song and verifies it |
| `corpus play <songs> --phone --spot stand\|1m\|room` | One pass |
| `corpus noise --spot <spot> --kind tv\|talking` | Records 3 minutes of noise, piano silent |
| `corpus mix` | Makes the TV and talking versions of the verified phone takes |

## Noise
Recorded separately at each spot and added to the music on the PC at the level it was recorded.
Sounds add up in air the same way, provided the phone does not adjust its level by itself.
`phone-check` tests that: the same note must come out equally loud alone and after loud music.
The Galaxy S25 Ultra does not adjust its level: its microphone hiss stays the same throughout.

## Stored data
Same corpus folder and format. Each take also notes phone model, Android version, spot and noise;
no serial number. `corpus status` counts phone takes separately from line-in takes, and mixed
versions separately from recorded ones.

## Risks
- **Timing limit:** echoes in the room blur note starts, so the 6 ms limit may be too strict,
  mostly across the room. The limit is not changed without the user: `phone-check` and the first
  pass give the numbers to decide on.
- **Wi-Fi gaps:** lost sound shifts everything after it. The existing check rejects such takes;
  USB is the default, Wi-Fi only where the cable cannot reach.
- **Phone support:** some phones do not offer unprocessed sound. `phone-check` reports it.

## Order of work
1. `phone-check`, then stop and look at the user's phone and the numbers.
2. Passes, status and noise recording. 3. Mixing. 4. Step-by-step guide in the P0.7 runbook.

Every part is tested against the simulated keyboard with added echo, noise and an unknown start.
