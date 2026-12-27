"""What the rig sets on the DGX-520 over MIDI before a playback take.

Message formats are from the owner's manual (DGX-620/520, YPG-625/525): MIDI
Data Format p. 136, voice list pp. 124-125. Playback notes go to the
instrument's MIDI tone generator, not to the voice chosen on its panel, so the
rig has to choose the voice itself. Live takes use the panel's settings and
get no setup.
"""

from __future__ import annotations

from dataclasses import dataclass

DRUM_CHANNEL = 9  # MIDI channel 10


@dataclass(frozen=True)
class Voice:
    """Bank MSB, bank LSB and program number, as the manual lists them (program 1-128)."""

    msb: int
    lsb: int
    program: int

    @staticmethod
    def parse(text: str) -> Voice:
        try:
            msb, lsb, program = (int(part) for part in text.split("/"))
        except ValueError:
            msb = lsb = program = -1
        if not (0 <= msb <= 127 and 0 <= lsb <= 127 and 1 <= program <= 128):
            raise ValueError(f"voice {text!r}: expected MSB/LSB/PROGRAM from the manual's voice list, e.g. 0/113/1")
        return Voice(msb, lsb, program)

    def __str__(self) -> str:
        return f"{self.msb}/{self.lsb}/{self.program}"


LIVE_GRAND_PIANO = Voice(0, 113, 1)


@dataclass(frozen=True)
class InstrumentSetup:
    """Same voice, MIDI volume and no reverb on every take.

    ``volume`` is the MIDI master volume. The default is full, so the front
    panel knob alone sets the recording level, as it does for live takes.
    """

    voice: Voice | None = LIVE_GRAND_PIANO  # None: leave voices to the MIDI file
    volume: int = 127

    def __post_init__(self) -> None:
        if not 0 <= self.volume <= 127:
            raise ValueError(f"volume {self.volume}: expected 0-127")

    def reset_message(self) -> list[int]:
        """GM System On: clears whatever the previous take left behind."""
        return [0xF0, 0x7E, 0x7F, 0x09, 0x01, 0xF7]

    def messages(self, channels: set[int]) -> list[list[int]]:
        """What to send after the reset; the voice goes to ``channels``, never to the drums."""
        out = [
            [0xF0, 0x7F, 0x7F, 0x04, 0x01, 0x00, self.volume, 0xF7],
            [0xF0, 0x43, 0x10, 0x4C, 0x02, 0x01, 0x00, 0x00, 0x00, 0xF7],  # reverb type: no effect
        ]
        if self.voice:
            for ch in sorted(channels - {DRUM_CHANNEL}):
                out += [
                    [0xB0 | ch, 0, self.voice.msb],
                    [0xB0 | ch, 32, self.voice.lsb],
                    [0xC0 | ch, self.voice.program - 1],
                ]
        return out

    def to_dict(self) -> dict:
        return {"voice": str(self.voice) if self.voice else None, "volume": self.volume, "reverb": "off"}
