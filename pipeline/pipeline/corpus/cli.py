"""``pipeline corpus ...`` — DGX-520 ground-truth capture rig (plan P0.7)."""

from __future__ import annotations

import argparse
import itertools
import json
import threading
from pathlib import Path

from pipeline.build.errors import CliError

_HELP = "DGX-520 ground-truth capture rig: record/play/verify aligned audio+MIDI takes (P0.7)"

SPOTS = ("stand", "1m", "half", "room")


def add_subparser(subparsers: argparse._SubParsersAction) -> None:
    corpus = subparsers.add_parser("corpus", help=_HELP, description=_HELP)
    sub = corpus.add_subparsers(dest="corpus_command", required=True)

    def common(p: argparse.ArgumentParser, *, hardware: bool = True) -> None:
        p.add_argument("--root", type=Path, help="corpus root (default $KEYQUEST_CORPUS_DIR or content/corpus)")
        p.add_argument("--tolerance-ms", type=float, default=6.0, help="max onset error at the percentile (default 6)")
        p.add_argument("--min-match-rate", type=float, default=0.75, help="min fraction of well-spaced MIDI notes found in the audio")
        if hardware:
            p.add_argument("--midi-in", help="MIDI input name (substring); default: the only non-system port")
            p.add_argument("--midi-out", help="MIDI output name (substring); default: the only non-system port")
            p.add_argument("--audio-in", help="audio input index or name substring (default: 'line in')")
            p.add_argument("--sample-rate", type=int, default=48000)
            p.add_argument("--channels", type=int, default=2)

    sub.add_parser("devices", help="list MIDI ports and audio inputs")

    rec = sub.add_parser("record", help="P0.7.1 live take: you play, the rig records MIDI + audio")
    rec.add_argument("--name", default="live", help="label for the take id")
    rec.add_argument("--duration", type=float, help="seconds to record (default: until Enter)")
    common(rec)

    play = sub.add_parser("play", help="P0.7.3 unattended: play MIDI files into the keyboard and capture")
    play.add_argument("midi", nargs="+", type=Path, help="MIDI files or directories of .mid files")
    play.add_argument("--repeat", type=int, default=1, help="passes over the file list")
    play.add_argument("--retries", type=int, default=2, help="re-recordings of a take that fails verification")
    play.add_argument("--voice", default="0/113/1", help="keyboard voice as MSB/LSB/PROGRAM from the manual's voice list, "
                      "or 'file' to leave it to the MIDI file (default 0/113/1 = Live! Grand Piano)")
    play.add_argument("--volume", type=int, default=127, help="keyboard MIDI master volume 0-127 (default 127)")
    play.add_argument("--simulate", action="store_true", help="dry run against a simulated keyboard (no hardware)")
    play.add_argument("--phone", action="store_true", help="P0.7.4 record through an Android phone's microphone "
                      "(speakers on, --spot required) and check against the line-in take of the same song")
    play.add_argument("--spot", choices=SPOTS,
                      help="where the phone is: music stand, about 1 m away, halfway across the room, across the room")
    common(play)

    check = sub.add_parser("phone-check", help="P0.7.4 record a 40 s test song through an Android phone and judge it")
    check.add_argument("--midi-out", help="MIDI output name (substring); default: the only non-system port")
    check.add_argument("--root", type=Path, help="where to keep the test take (default <corpus root>/phone-check)")

    noise = sub.add_parser("noise", help="P0.7.4 record background noise through the phone, piano silent")
    noise.add_argument("--kind", choices=("tv", "talking"), required=True)
    noise.add_argument("--spot", choices=SPOTS, required=True, help="where the phone is, as in 'play --phone'")
    noise.add_argument("--minutes", type=float, default=3.0)
    noise.add_argument("--root", type=Path)

    mix = sub.add_parser("mix", help="P0.7.4 make noisy versions of the verified phone takes")
    mix.add_argument("--root", type=Path)

    ver = sub.add_parser("verify", help="P0.7.2 re-run alignment + verification on stored takes")
    ver.add_argument("--line-in-root", type=Path, help="corpus with the line-in takes to check phone takes against "
                     "(default: the take's own)")
    ver.add_argument("takes", nargs="+", type=Path, help="take directories")
    common(ver, hardware=False)

    sub.add_parser("status", help="corpus totals (verified hours, takes)").add_argument("--root", type=Path)


def _cfg(args: argparse.Namespace):
    from pipeline.corpus.align import AlignmentConfig

    return AlignmentConfig(tolerance_ms=args.tolerance_ms, min_match_rate=args.min_match_rate)


def _root(args: argparse.Namespace) -> Path:
    from pipeline.corpus.store import default_root

    return args.root or default_root()


def _midi_files(paths: list[Path]) -> list[Path]:
    files: list[Path] = []
    for p in paths:
        if p.is_dir():
            files += sorted(itertools.chain(p.rglob("*.mid"), p.rglob("*.midi")))
        elif p.is_file():
            files.append(p)
        else:
            raise CliError(f"{p}: no such MIDI file or directory")
    if not files:
        raise CliError("no .mid/.midi files found")
    return files


def _hardware(args: argparse.Namespace, *, record_midi_in: bool):
    from pipeline.corpus.capture import HardwareBackend

    backend = HardwareBackend(
        midi_in=args.midi_in, midi_out=args.midi_out, audio_in=args.audio_in,
        sample_rate=args.sample_rate, channels=args.channels, record_midi_in=record_midi_in,
    )
    devices = {"midi_in": backend.midi_in_name, "midi_out": backend.midi_out_name,
               "audio_in": backend.audio_in_name}
    return backend, devices


def _print_result(r) -> None:
    p95 = f"{r.residual_p95_ms:.2f} ms" if r.residual_p95_ms is not None else "-"
    print(f"==> {r.status.upper()}: {r.take_id}  ({r.duration_s:.1f}s, {r.notes} notes, p95 {p95})")
    print(f"    {r.reason}")
    print(f"    {r.directory}")


def _play_phone(args: argparse.Namespace, files: list[Path], setup) -> int:
    from pipeline.corpus import phone as ph
    from pipeline.corpus import rig, store

    if not args.spot:
        raise CliError("--phone needs --spot (stand, 1m, half or room): where is the phone?")
    phone = ph.find_phone()
    capture = {"path": "phone", "spot": args.spot, "noise": "quiet", "phone_model": phone.model,
               "android": phone.android}
    everything = len(files)
    files = [f for f in files if not store.has_phone_take(_root(args), store.sha256_file(f), args.spot)]
    if len(files) < everything:
        print(f"{everything - len(files)} song(s) already recorded at spot '{args.spot}', leaving them out")
    if not files:
        return 0
    lengths = {f: ph.take_length_s(f) for f in files}
    print(f"Phone: {phone.model}, Android {phone.android}, spot '{args.spot}'. {len(files)} song(s), "
          f"about {args.repeat * sum(lengths.values()) / 60:.0f} min - keep quiet...")
    for f in files:
        if not store.find_reference(_root(args), store.sha256_file(f), setup.to_dict(), 48000):
            print(f"    note: {f.name} has no verified line-in take; its notes are checked one by one")
    results = []
    for f in files:  # one by one: scrcpy must know beforehand how long to record
        results += rig.play_batch(
            lambda f=f: ph.PhoneBackend(phone, record_s=lengths[f], midi_out=args.midi_out),
            _root(args), [f], repeat=args.repeat, retries=args.retries, setup=setup, cfg=_cfg(args), capture=capture,
            error_wait_s=3.0,
        )
        if results[-1].status == "error":
            try:
                ph.find_phone()
            except ph.CaptureError as exc:
                print(f"==> Stopped, the phone is gone: {exc}\n    Connect it and run the same command again; "
                      "it goes on with the songs still missing.")
                break
    return _batch_summary(args, results, len(files))


def _batch_summary(args: argparse.Namespace, results: list, files: int) -> int:
    ok = [r for r in results if r.status == "verified"]
    print(f"==> {len(ok)} verified take(s), {sum(r.duration_s for r in ok) / 60:.1f} min; "
          f"{len(results) - len(ok)} failed attempt(s). Corpus: {_root(args)}")
    # Success = every file got a verified take on every pass.
    return 0 if len(ok) == files * args.repeat else 1


def run(args: argparse.Namespace) -> int:
    from pipeline.corpus import rig, store
    from pipeline.corpus.align import AlignmentError
    from pipeline.corpus.capture import CaptureError

    try:
        cmd = args.corpus_command
        if cmd == "devices":
            from pipeline.corpus.capture import list_devices

            for kind, names in list_devices().items():
                print(f"{kind}:")
                for n in names or ["(none)"]:
                    print(f"  {n}")
            return 0

        if cmd == "status":
            print(json.dumps({"root": str(_root(args)), **store.summarize(_root(args))}, indent=2))
            return 0

        if cmd == "verify":
            failed = 0
            for d in args.takes:
                if not (d / "take.json").exists():
                    raise CliError(f"{d}: not a take directory (no take.json)")
                if store.read_take_json(d).get("mixed"):
                    print(f"==> {d.name}: mixed, not checked - verify the take it was made from")
                    continue
                # Record into the take's own corpus unless --root says otherwise.
                root = args.root or (d.parent.parent if d.parent.name == "takes" else _root(args))
                r = rig.reverify_take(root, d, _cfg(args), reference_root=args.line_in_root)
                _print_result(r)
                failed += r.status != "verified"
            return 1 if failed else 0

        if cmd == "phone-check":
            from pipeline.corpus import phone as ph

            phone = ph.find_phone()
            print(f"Phone: {phone.model}, Android {phone.android}. Recording for about a minute - keep quiet...")
            report = ph.run_check(
                phone, args.root or store.default_root() / "phone-check",
                lambda record_s: ph.PhoneBackend(phone, record_s=record_s, midi_out=args.midi_out),
            )
            _print_result(report.take)
            print(f"    loudest sound: {report.peak:.0%} of full scale")
            if report.level_change_db is not None:
                print(f"    level after loud playing: {report.level_change_db:+.1f} dB (within 2 is fine)")
            for problem in report.problems:
                print(f"    PROBLEM: {problem}")
            print("==> The phone is ready." if report.usable else "==> Not ready yet.")
            return 0 if report.usable else 1

        if cmd == "noise":
            from pipeline.corpus import noise as nz
            from pipeline.corpus import phone as ph

            phone, seconds = ph.find_phone(), args.minutes * 60
            print(f"Phone: {phone.model}, Android {phone.android}, spot '{args.spot}'.")
            print(f"Recording for {args.minutes:g} min - " + (
                "leave the TV on at its usual volume, and stay quiet yourself." if args.kind == "tv" else
                "talk as you normally would, without long breaks. The words are kept in the recording."))
            backend = ph.PhoneBackend(phone, record_s=seconds + ph.MARGIN_S, play=False)
            result = nz.record_noise(backend, _root(args), kind=args.kind, spot=args.spot, phone=phone, seconds=seconds)
            louder = f", {result.above_quiet_db:.0f} dB above the quiet room" if result.above_quiet_db is not None else ""
            print(f"==> {'USABLE' if result.usable else 'NOT USABLE'}: {result.duration_s:.0f} s{louder}")
            print(f"    {result.reason}\n    {result.directory}")
            return 0 if result.usable else 1

        if cmd == "mix":
            from pipeline.corpus import noise as nz

            noises = nz.usable_noises(_root(args))
            if not noises:
                raise CliError("no usable noise recorded yet - run: pipeline corpus noise --kind tv --spot half")
            for _, n in noises:
                print(f"Noise: {n['kind']} at '{n['spot']}', {n['duration_s']:.0f} s")
            made = nz.mix_all(_root(args))
            for d in made:
                print(f"    {d.name}: piano {store.read_take_json(d)['mixed']['snr_db']:+.0f} dB against the noise")
            print(f"==> {len(made)} noisy version(s) made. Corpus: {_root(args)}")
            return 0

        if cmd == "record":
            backend, devices = _hardware(args, record_midi_in=True)
            done = threading.Event()
            if args.duration is None:
                threading.Thread(target=lambda: (input(), done.set()), daemon=True).start()
            r = rig.record_take(
                backend, _root(args), mode="live", label=args.name, duration_s=args.duration,
                should_stop=done.is_set, cfg=_cfg(args), devices=devices,
            )
            _print_result(r)
            return 0 if r.status == "verified" else 1

        if cmd == "play":
            from pipeline.corpus.instrument import InstrumentSetup, Voice

            files = _midi_files(args.midi)
            setup = InstrumentSetup(
                voice=None if args.voice == "file" else Voice.parse(args.voice), volume=args.volume
            )
            if args.phone:
                return _play_phone(args, files, setup)
            if args.simulate:
                from pipeline.corpus.simulate import SimulatedKeyboard

                seeds = itertools.count()
                make = lambda: SimulatedKeyboard(seed=next(seeds))
                devices = {"simulated": True}
            else:
                devices = _hardware(args, record_midi_in=False)[1]  # fail fast on bad devices
                make = lambda: _hardware(args, record_midi_in=False)[0]
            results = rig.play_batch(
                make, _root(args), files, repeat=args.repeat, retries=args.retries,
                setup=setup, cfg=_cfg(args), devices=devices,
            )
            return _batch_summary(args, results, len(files))
    except (CaptureError, AlignmentError, ValueError, OSError) as exc:
        raise CliError(str(exc)) from exc
    raise CliError(f"unknown corpus command {args.corpus_command!r}")
