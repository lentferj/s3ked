# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  s3ked contributors
#
# This file is part of s3ked.
#
# This program is free software; you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation; either version 2 of the License, or (at your option)
# any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
# FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General Public License for
# more details.

"""``s3kcli`` -- a read-mostly command-line explorer for the sampler.

Deliberately narrower than the TUI. The destructive operations the protocol
offers are **not** exposed here: a shell is exactly the place where a typo or
a recalled history line fires something irreversible, and this family's
deletes have no device-side confirmation. They live behind the TUI's
arm-then-fire screen instead.

``set`` is the one write, and it is gated behind ``--allow-write``.
"""

from __future__ import annotations

import argparse
import sys
from typing import Callable, Dict, List, Optional

from vinsynlib.cli import add_common_arguments, make_parser, validate_common

from s3k import params as p
from s3k import scales

__all__ = ["main", "build_parser"]


def _fmt_table(rows: List[List[str]], headers: List[str]) -> str:
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    out = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)).rstrip()]
    out.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        out.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip())
    return "\n".join(out)


# --- commands ---------------------------------------------------------------


def _cmd_ports(_bridge, _args) -> None:
    # Guarded here rather than in main(), because s3k.bridge imports rtmidi at
    # module scope and the import above is deliberately lazy: `params` and
    # `groups` have to work on a host with no MIDI stack at all.
    from s3k.bridge import MidiUnavailable, list_ports
    from vinsynlib import midi

    try:
        ins, outs = list_ports()
    except MidiUnavailable as exc:
        # `ports` is the first thing a new user runs, and on a host with no
        # ALSA sequencer -- a container, a headless box, a CI runner -- it
        # answered with a traceback. The exception subclasses RuntimeError,
        # which main()'s offline branch does not catch; only its device-using
        # branch did, and `ports` does not go through that.
        raise SystemExit(
            f"error: {exc}\n"
            f"       s3ked needs a MIDI backend: on Linux an ALSA sequencer "
            f"(try `modprobe snd-seq`); in a container it must be passed "
            f"through."
        ) from exc
    # The listing itself is the family's, so it reads the same as the other
    # eight tools: inputs, then outputs, two spaces of indent, and a
    # bracketed mark on a port that can answer. No `likely` hints are passed:
    # the name of a port behind a DIN cable says nothing about what is on the
    # other end, and this tool has never claimed it did.
    print(midi.render_ports(ins, outs))


def _cmd_status(bridge, _args) -> None:
    status = bridge.status()
    print(f"connection          {bridge.description}")
    # No software version line: the STAT field the S1000 document calls
    # "software version VV.vv" does not carry the OS version on a real
    # S3000XL -- see RESOLUTION_NOTES §10. It is still decoded, just not
    # shown, because nothing is known about what it actually means.
    print(f"exclusive channel   {status.exclusive_channel}")
    print(
        f"header blocks       {status.used_blocks} used, "
        f"{status.free_blocks} free of {status.max_blocks}"
    )
    print(
        f"sample words        {status.used_words} used, "
        f"{status.free_words} free of {status.max_words}"
    )


def _cmd_programs(bridge, _args) -> None:
    names = bridge.program_list()
    if not names:
        print("no resident programs")
        return
    print(_fmt_table([[str(i), n] for i, n in enumerate(names)], ["num", "name"]))


def _cmd_samples(bridge, _args) -> None:
    names = bridge.sample_list()
    if not names:
        print("no resident samples")
        return
    print(_fmt_table([[str(i), n] for i, n in enumerate(names)], ["num", "name"]))


def _cmd_audit(bridge, args) -> None:
    """Cross-reference: what points at what, and what points at nothing.

    The dangling list is the reason this exists. A load that exceeds free
    memory says "insufficient waveform memory" once and then behaves
    normally, leaving programs resident whose samples never arrived -- and
    they play silence with nothing on the machine to say so (§73).
    """
    from s3k import analysis

    audit = analysis.collect(bridge)

    if args.sample is not None:
        where = audit.usage(args.sample)
        if not where:
            held = args.sample.strip() in {s.strip() for s in audit.resident}
            print(
                f"nothing uses {args.sample!r}"
                + ("" if held else " (and no resident sample has that name)")
            )
            return
        print(
            _fmt_table(
                [[str(r.program), r.program_name, str(r.keygroup), str(r.zone)] for r in where],
                ["prog", "program", "kg", "zone"],
            )
        )
        print(f"\n{len(where)} zone(s) use {args.sample!r}")
        return

    dangling = audit.dangling()
    if dangling:
        print(
            "DANGLING -- these zones name a sample the machine does not hold, and play silence:\n"
        )
        print(
            _fmt_table(
                [
                    [str(r.program), r.program_name, str(r.keygroup), str(r.zone), r.sample]
                    for r in dangling
                ],
                ["prog", "program", "kg", "zone", "names"],
            )
        )
        print()
    if audit.orphans() and args.verbose:
        print(f"unused samples (memory nothing plays): {', '.join(audit.orphans())}\n")
    if audit.ambiguous():
        for name, count in audit.ambiguous().items():
            print(
                f"AMBIGUOUS: {count} resident samples are named {name!r}; "
                f"a zone naming it cannot be resolved to one of them"
            )
        print()
    for index, name in audit.unread:
        print(
            f"NOT READ: program {index} ({name}) -- keygroup count "
            f"unreadable, so its zones were not walked"
        )
    print(audit.summary())


def _cmd_header(bridge, args) -> None:
    values = bridge.get_header(args.region, args.index, keygroup=args.keygroup)
    rows = []
    for param in p.region_params(args.region):
        if args.group and not (
            param.group == args.group or param.group.startswith(args.group + ".")
        ):
            continue
        rows.append(
            [
                str(param.offset),
                param.name,
                param.group,
                p.describe_value(param, values[param.name]),
            ]
        )
    if not rows:
        print(f"no parameters in group {args.group!r}")
        return
    print(_fmt_table(rows, ["off", "name", "group", "value"]))


def _cmd_get(bridge, args) -> None:
    param = p.lookup(args.name, args.region)
    value = bridge.get_parameter(param, args.index, keygroup=args.keygroup)
    # `value` is in display space; show the byte the machine actually holds
    # alongside it, which differs only where display_offset is set.
    if param.kind == "text":
        stored = value
    elif param.is_array:
        stored = tuple(v - param.display_offset for v in value)
    else:
        stored = value - param.display_offset
    print(f"{param.name} = {p.describe_value(param, value)}  (raw {stored!r})")
    if param.notes:
        print(f"  note: {param.notes}")


def _value_from_quantity(param, text: str) -> int:
    """`set FILFRQ 500Hz` -> the value that produces 500 Hz on the hardware.

    Whether the request landed inside the range the law was measured over is
    said out loud rather than swallowed: outside it the number is an
    extrapolation, and a caller deserves to know which kind of answer it got.
    """
    try:
        value, exact = scales.value_from_quantity(param.region, param.name, text)
    except ValueError as exc:
        raise ValueError(f"{param.name} is numeric; {text!r} is not a number ({exc})") from None

    clamped = max(param.minimum, min(param.maximum, value))
    if clamped != value:
        print(
            f"note: {text} works out to {param.name} {value}, outside "
            f"{param.minimum}..{param.maximum}; clamped to {clamped}"
        )
    elif not exact:
        scale = scales.scale_for(param.region, param.name)
        print(
            f"note: {text} is outside the range {param.name} was measured "
            f"over ({scale.fitted[0]}..{scale.fitted[1]}); {clamped} is "
            f"extrapolated, not measured"
        )
    return clamped


def _cmd_set(bridge, args) -> None:
    if not args.allow_write:
        raise ValueError(
            "writing is disabled; pass --allow-write if you mean it "
            "(and read DISCLAIMER.md first -- these byte offsets are "
            "unverified against hardware)"
        )
    param = p.lookup(args.name, args.region)
    value: object = args.value
    if param.is_array:
        # An array field takes one value per element, comma-separated. Writing
        # a single number here used to broadcast it across the whole span:
        # `set TEMPER 0 -5` put C at -5 cents and every other note at -1.
        parts = [x for x in str(args.value).replace(" ", ",").split(",") if x]
        if len(parts) != param.elements:
            raise SystemExit(
                f"{param.name} holds {param.elements} values, one per "
                f"element; got {len(parts)}. Pass them comma-separated, e.g. "
                f"--  0,-14,0,-2,16,0,-12,2,-10,0,-6,14"
            )
        try:
            value = [int(x, 0) for x in parts]
        except ValueError:
            raise SystemExit(f"{param.name}: every value must be a number")
    elif param.kind != "text":
        try:
            value = int(args.value, 0)
        except ValueError:
            # Not a number -- it may still be a physical quantity, if this
            # parameter is one of the ones whose scale was measured. A plain
            # number never takes this path, so `50` and `50Hz` cannot be
            # confused for each other.
            value = _value_from_quantity(param, args.value)
    bridge.set_parameter(param, args.index, value, keygroup=args.keygroup)
    read_back = bridge.get_parameter(param, args.index, keygroup=args.keygroup)
    # The device may ignore or clamp a write rather than taking it -- and the
    # old code printed whatever came back as a success either way. Compare
    # against what was asked for and say so when they differ.
    if param.is_array:
        taken = list(read_back) == list(value)
    else:
        taken = read_back == value
    if taken:
        print(f"{param.name} = {p.describe_value(param, read_back)}")
    else:
        print(
            f"{param.name} = {p.describe_value(param, read_back)} "
            f"(asked for {value!r} — the device did not take it)"
        )


def _cmd_params(_bridge, args) -> None:
    """List the parameter table itself. Needs no device."""
    rows = []
    for param in p._PARAMS:
        if args.region and param.region != args.region:
            continue
        if args.group and not (
            param.group == args.group or param.group.startswith(args.group + ".")
        ):
            continue
        if args.search and args.search.upper() not in param.name.upper():
            continue
        rows.append(
            [
                param.region,
                str(param.offset),
                param.name,
                param.group,
                # The range a caller may TYPE, which is the displayed one:
                # PMCHAN stores 0..255 and takes 1..256.
                f"{param.minimum + param.display_offset}..{param.maximum + param.display_offset}"
                if param.kind == "num"
                else param.kind,
                param.unit or "",
            ]
        )
    if not rows:
        print("no parameters match")
        return
    print(_fmt_table(rows, ["region", "off", "name", "group", "range", "unit"]))


def _cmd_groups(_bridge, args) -> None:
    for name in p.groups(args.region):
        print(f"{name}  ({len(p.group_params(name))})")


#: Commands that need no device at all, so they never build a bridge.
_OFFLINE: Dict[str, Callable] = {
    "ports": _cmd_ports,
    "params": _cmd_params,
    "groups": _cmd_groups,
}

_COMMANDS: Dict[str, Callable] = {
    **_OFFLINE,
    "status": _cmd_status,
    "programs": _cmd_programs,
    "samples": _cmd_samples,
    "audit": _cmd_audit,
    "header": _cmd_header,
    "get": _cmd_get,
    "set": _cmd_set,
}


# --- argument parsing -------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = make_parser(
        "s3kcli",
        "Explore an Akai S1000/S3000-family sampler over MIDI SysEx.",
        epilog="Destructive operations are intentionally not available here; "
        "use the s3ked TUI, which requires an explicit arm-then-fire step.",
        distribution="s3ked",
    )
    # Every shared option's help text is the family's, from vinsynlib.spec.
    # This tool used to word five of them its own way, and "MIDI port name
    # (default: autodetect)" is not what the other eight say for the same
    # flag -- they all promise the remembered port, and autodetect is what
    # happens when there is nothing remembered.
    #
    # --channel is deliberately absent: an S1000 is not selected by program
    # change at all, so there is no channel to send one on. A flag accepted
    # and then ignored is worse than no flag.
    add_common_arguments(
        parser,
        port=True,
        scan=True,
        channel=False,
        exclusive_channel=True,
        demo=True,
        timeout=True,
        config=True,
        allow_write=True,
    )
    # --exclusive-channel's help is the family's now, so the factory default
    # this project documented is stated where it applies: below, on the
    # value it falls back to.

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ports", help="list MIDI ports on this host")
    sub.add_parser("status", help="RSTAT: version, memory, exclusive channel")
    sub.add_parser("programs", help="list resident program names")
    sub.add_parser("samples", help="list resident sample names")

    def _add_target(sp, *, with_group: bool = False) -> None:
        sp.add_argument("index", type=int, help="program or sample number")
        sp.add_argument("--keygroup", type=int, default=0, help="keygroup number (keygroup region)")
        if with_group:
            sp.add_argument("--group", default=None, help="limit to a dotted group")

    sp = sub.add_parser("audit", help="cross-reference programs and samples: what plays silence")
    sp.add_argument(
        "--sample", metavar="NAME", help="instead, list every zone that uses this sample"
    )
    sp.add_argument(
        "-v", "--verbose", action="store_true", help="also list samples no program uses"
    )

    sp = sub.add_parser("header", help="dump one whole header, decoded")
    sp.add_argument("region", choices=p.REGIONS)
    _add_target(sp, with_group=True)

    sp = sub.add_parser("get", help="read one parameter")
    sp.add_argument("name", help="parameter name, e.g. PRIORT")
    _add_target(sp)
    sp.add_argument("--region", choices=p.REGIONS, default=None)

    sp = sub.add_parser("set", help="write one parameter (needs --allow-write)")
    sp.add_argument("name", help="parameter name")
    sp.add_argument("value", help="new value")
    _add_target(sp)
    sp.add_argument("--region", choices=p.REGIONS, default=None)

    sp = sub.add_parser("params", help="list the parameter table (no device needed)")
    sp.add_argument("--region", choices=p.REGIONS, default=None)
    sp.add_argument("--group", default=None)
    sp.add_argument("--search", default=None, help="substring of the parameter name")

    sp = sub.add_parser("groups", help="list parameter groups (no device needed)")
    sp.add_argument("--region", choices=p.REGIONS, default=None)

    return parser


def _build_bridge(args):
    if args.demo:
        from s3ked.demo import DemoBridge

        return DemoBridge()

    from s3k import bridge as b

    kwargs = {}
    if args.timeout is not None:
        kwargs["timeout"] = args.timeout
    channel = args.exclusive_channel

    if args.port:
        return b.S3kBridge.standard(
            args.port,
            exclusive_channel=(channel if channel is not None else 0),
            **kwargs,
        )

    channels = (channel,) if channel is not None else (0,)
    return b.S3kBridge.autodetect(
        channels=channels,
        config_path=args.config or b.DEFAULT_CONFIG_PATH,
        scan=bool(args.scan),
        on_try=lambda name: print(f"  probing {name}...", file=sys.stderr),
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    handler = _COMMANDS[args.command]

    # The family's range check, before any port is opened: an exclusive
    # channel outside 0-15 is not a channel, and a mistyped one used to reach
    # SETEX -- which addresses a machine that is not this one, or is this one
    # as if it were a different sibling.
    validate_common(args, channel_names=())

    if args.command in _OFFLINE:
        try:
            handler(None, args)
        except (LookupError, ValueError) as exc:
            sys.exit(f"error: {exc}")
        return 0

    # Before any port is opened. SIGTERM otherwise ends the process where it
    # stands and leaves the sampler composing an answer nobody will read,
    # which wedges it until a power cycle. See s3k.bridge.install_clean_exit.
    # Demo mode opens no ports, so it needs neither the MIDI stack nor the
    # handler -- same rule as the TUI's main().
    if not args.demo:
        from s3k import bridge as _b

        _b.install_clean_exit()

    try:
        bridge = _build_bridge(args)
    except Exception as exc:
        sys.exit(f"error: {exc}")

    try:
        handler(bridge, args)
    except (LookupError, TimeoutError, ValueError, RuntimeError) as exc:
        sys.exit(f"error: {exc}")
    finally:
        bridge.close()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
