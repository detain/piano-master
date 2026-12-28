"""Corpus layout on disk (plan P0.7 "labeled, verified, manifest-tracked").

::

    <root>/
      manifest.jsonl              append-only; one line per (re)verification —
                                  the LAST line for a take_id is current
      takes/<take_id>/
        audio.wav                 as captured (PCM 24-bit, device rate/channels)
        raw_midi.jsonl            every MIDI message on the host clock (in + out)
        aligned.mid               ground truth: time 0 = audio sample 0
        take.json                 metadata, clicks, clock map, verification report

The root defaults to ``$KEYQUEST_CORPUS_DIR`` or ``<repo>/content/corpus``
(git-ignored: takes are large binary data).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

TAKE_SCHEMA = "keyquest.corpus.take/v1"


def default_root() -> Path:
    env = os.environ.get("KEYQUEST_CORPUS_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[3] / "content" / "corpus"


def new_take_id(mode: str, label: str, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:40] or "take"
    return f"{now:%Y%m%dT%H%M%S}Z-{mode}-{slug}"


def take_dir(root: Path, take_id: str) -> Path:
    return root / "takes" / take_id


def create_take_dir(root: Path, take_id: str) -> tuple[str, Path]:
    """Creates a fresh take directory; suffixes ``-2``, ``-3``... on a same-second clash."""
    candidate, n = take_id, 1
    while True:
        directory = take_dir(root, candidate)
        try:
            directory.mkdir(parents=True, exist_ok=False)
            return candidate, directory
        except FileExistsError:
            n += 1
            candidate = f"{take_id}-{n}"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def write_take_json(directory: Path, meta: dict) -> None:
    (directory / "take.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n"
    )


def read_take_json(directory: Path) -> dict:
    return json.loads((directory / "take.json").read_text(encoding="utf-8"))


def manifest_line(meta: dict) -> dict:
    align = meta.get("alignment") or {}
    return {
        "take_id": meta["take_id"],
        "recorded_utc": meta["recorded_utc"],
        "verified_utc": meta["verified_utc"],
        "mode": meta["mode"],
        "source": (meta.get("source") or {}).get("name"),
        "duration_s": meta["duration_s"],
        "notes": meta["notes"],
        "capture": (meta.get("capture") or {}).get("path", "line-in"),
        "spot": (meta.get("capture") or {}).get("spot"),
        "noise": (meta.get("capture") or {}).get("noise"),
        "status": meta["status"],
        "reason": meta["reason"],
        "residual_p95_ms": align.get("residual_p95_ms"),
        "path": f"takes/{meta['take_id']}",
    }


def append_manifest(root: Path, meta: dict) -> None:
    root.mkdir(parents=True, exist_ok=True)
    with (root / "manifest.jsonl").open("a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(manifest_line(meta), sort_keys=True) + "\n")


def read_manifest(root: Path) -> dict[str, dict]:
    """take_id -> its latest manifest entry."""
    path = root / "manifest.jsonl"
    latest: dict[str, dict] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entry = json.loads(line)
                latest[entry["take_id"]] = entry
    return latest


def find_reference(root: Path, sha256: str, instrument: dict | None, sample_rate: int) -> Path | None:
    """The newest verified line-in take of the MIDI file ``sha256`` with the same voice."""

    def sound(setup: dict | None) -> tuple:  # the volume does not change it
        return (setup or {}).get("voice"), (setup or {}).get("reverb")

    entries = sorted(read_manifest(root).values(), key=lambda e: e["recorded_utc"], reverse=True)
    for entry in entries:
        directory = take_dir(root, entry["take_id"])
        if entry["status"] != "verified" or not (directory / "take.json").exists():
            continue
        meta = read_take_json(directory)
        if (
            (meta.get("capture") or {}).get("path", "line-in") == "line-in"
            and (meta.get("source") or {}).get("sha256") == sha256
            and sound(meta.get("instrument")) == sound(instrument)
            and meta["sample_rate"] == sample_rate
        ):
            return directory
    return None


def is_quiet_phone(entry: dict) -> bool:
    """Whether a manifest entry is a phone take as recorded, without noise mixed in."""
    return entry.get("capture") == "phone" and entry.get("noise") in (None, "quiet")


def has_phone_take(root: Path, sha256: str, spot: str) -> bool:
    """Whether a verified phone take of the MIDI file ``sha256`` at ``spot`` exists."""
    return any(
        e["status"] == "verified" and is_quiet_phone(e) and e.get("spot") == spot
        and (take_dir(root, e["take_id"]) / "take.json").exists()
        and (read_take_json(take_dir(root, e["take_id"])).get("source") or {}).get("sha256") == sha256
        for e in read_manifest(root).values()
    )


def summarize(root: Path) -> dict:
    """Totals of the line-in takes; phone takes, if any, apart and by spot, and
    those with noise mixed in apart from the recorded ones."""
    entries = list(read_manifest(root).values())
    groups: dict[str, dict[str, list[dict]]] = {}
    for e in entries:
        if e.get("capture") == "phone":
            spot = e.get("spot") or "?"
            group, name = ("phone", spot) if is_quiet_phone(e) else ("phone_mixed", f"{spot} {e['noise']}")
            groups.setdefault(group, {}).setdefault(name, []).append(e)
    totals = _totals([e for e in entries if e.get("capture") != "phone"])
    return totals | {g: {n: _totals(groups[g][n]) for n in sorted(groups[g])} for g in sorted(groups)}


def _totals(entries: list[dict]) -> dict:
    verified = [e for e in entries if e["status"] == "verified"]
    return {
        "takes": len(entries),
        "verified": len(verified),
        "failed": len(entries) - len(verified),
        "verified_hours": round(sum(e["duration_s"] for e in verified) / 3600, 3),
        "verified_notes": sum(e["notes"] for e in verified),
    }
