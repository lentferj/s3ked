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

"""``s3ked`` -- the Textual terminal editor.

Four panes, left to right and top to bottom: **Programs** (from RPLIST),
**Keygroups** (of the selected program), **Parameters** (of whichever of the
two is focused), and **Samples** (from RSLIST).

Three rules this file exists to enforce, all inherited from the sibling
projects and all learned from real breakage:

* **Every MIDI call runs in a worker thread, serialised by one lock.** The
  bridge is not thread-safe and nothing may issue two requests on one
  connection at once.
* **Writes are gated and destructive operations are never key-bound.** The
  write gate is off by default and shown in the header when armed; the
  deletes live behind an arm-then-fire modal reached only from the Master
  screen.
* **Caches are memory-only and invalidated bluntly.** A front-panel edit is
  invisible to us, so anything persisted would confidently lie.

Unlike the sibling eosed project there is no selection-scoping machinery
here, and that absence is deliberate: EOS's protocol is stateful, so eosed
must re-establish PRESET_SELECT before every access and record the scope on
every undo entry. This protocol carries program number, keygroup and byte
offset explicitly in each message, so none of that complexity is needed.
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    DataTable,
    Header,
    Input,
    Label,
    Static,
)
from vinsynlib.cli import add_common_arguments, make_parser, validate_common
from vinsynlib.keys import legend_from_bindings as _legend_from_bindings
from vinsynlib.keys import wrap_blocks as _wrap_blocks
from vinsynlib.ui.hints import KeyHints as _KeyHints
from vinsynlib.ui.modals import ChoiceScreen as _ChoiceScreen

from s3k import messages as m
from s3k import params as p

__all__ = ["KeyHints", "S3kedApp", "legend_blocks", "main", "wrap_blocks"]


@dataclass(frozen=True)
class _Change:
    """One recorded write, enough to replay it backwards.

    Simpler than the sibling eosed project's equivalent because this protocol
    is not stateful: a ``(region, index, keygroup, offset)`` tuple means the
    same thing whenever it is replayed, so there is no selection scope to
    restore first.
    """

    region: str
    index: int
    keygroup: int
    name: str
    old: object
    new: object


class ConfirmScreen(ModalScreen[bool]):
    """Generic yes/no, used for anything that cannot be undone."""

    BINDINGS = [
        Binding("escape", "dismiss_false", "Cancel"),
        Binding("y", "confirm", "Yes"),
        Binding("n", "dismiss_false", "No"),
    ]

    def __init__(self, prompt: str) -> None:
        super().__init__()
        self.prompt = prompt

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Label(self.prompt, id="confirm-prompt")
            yield Label("[b]y[/b] confirm    [b]n[/b] / [b]esc[/b] cancel")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_dismiss_false(self) -> None:
        self.dismiss(False)


class LoadOptionsScreen(ModalScreen[Optional[Tuple[bool, bool, int, Optional[int]]]]):
    """How to load: onto what is resident, or onto an emptied machine.

    Three things could be asked here and only two can be answered.

    **All three questions have answers**, which they did not until §94.

    - **What to load** — the LOAD page's eight types. The register the load
      trigger uses *is* that field, and writing value n performs type n, so
      every one of them is a real choice here. The screen opens on whatever
      the panel is showing.

      `Operating System` is deliberately absent from the cycle. It loads an
      OS off the disc over the running one; the bridge guards it behind an
      explicit flag and a keypress is not that.

    The other two:

    - **Clearing first** is not the panel's CLR, which is a panel chain with
      its own on-screen prompt and no remote equivalent (§75). It is deleting
      every resident sample and program, and the last program cannot be
      deleted, so one always survives (`clear_memory`).
    - **Renumbering** is the panel's `RNUM` → `SEQU`, and it matters because
      the load appends and `PRGNUM` is reloaded verbatim: load four volumes
      and four programs claim number 1, stacking on one program change (§91).
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "go", "Continue"),
        Binding("t", "next_type", "Load type"),
        Binding("a", "add", "Add to memory"),
        Binding("c", "clear", "Clear first"),
        Binding("n", "toggle_renumber", "Renumber"),
    ]

    #: Offered in this order, panel order minus the guarded one. `Operating
    #: System` (6) is not cycled to: the bridge refuses it without force, and
    #: a load screen is not where somebody should be able to reach an OS
    #: overwrite by holding a key down.
    OFFERED_TYPES = (0, 1, 2, 3, 4, 5, 7)

    #: Types that act on a single directory entry rather than the whole
    #: volume. s3ked places the machine's highlight itself, at `word[7]`
    #: (§97), so these load the row selected in the Disk pane.
    CURSOR_TYPES = frozenset({4, 5})

    def __init__(
        self,
        *,
        resident_programs: int = 0,
        load_type: Optional[int] = None,
        item: Optional[int] = None,
        item_label: str = "",
    ) -> None:
        super().__init__()
        self.clear_first = False
        self.renumber = False
        self.resident_programs = resident_programs
        #: The directory entry the Disk pane is sitting on, if any. Passed to
        #: the machine's own highlight before a cursor-type load fires.
        self.item = item
        self.item_label = item_label
        #: What the panel was on when this opened, kept so the screen can say
        #: when the choice has moved away from it.
        self.panel_type = load_type
        self.load_type = load_type if load_type in self.OFFERED_TYPES else 1

    def compose(self) -> ComposeResult:
        with Vertical(id="loadopts-box"):
            yield Label("[b]Load[/b]")
            yield Label("")
            yield Label("", id="loadopts-what")
            yield Label("", id="loadopts-cursor")
            yield Label("", id="loadopts-where")
            yield Label("", id="loadopts-renumber")
            yield Label("")
            yield Label(
                "[b]t[/b] type   [b]a[/b] add   [b]c[/b] clear first"
                "   [b]n[/b] renumber   [b]enter[/b] go   "
                "[b]esc[/b] cancel"
            )

    def on_mount(self) -> None:
        self._redraw()

    def _redraw(self) -> None:
        # Readable, not settable: the panel writes its selection into the
        # trigger register, and triggering IS writing that register, so
        # firing a load always sets the type to 1 (§93). Showing the value
        # and what firing will do to it beats a menu that cannot reach it.
        name = m.LOAD_TYPES.get(self.load_type, "unnamed")
        if self.panel_type is None:
            note = "[dim]— panel setting could not be read[/dim]"
        elif self.panel_type == self.load_type:
            note = "[dim]— as on the panel[/dim]"
        else:
            note = f"[dim]— panel: {m.LOAD_TYPES.get(self.panel_type, self.panel_type)}[/dim]"
        self.query_one("#loadopts-what", Label).update(
            rf"  [dim]what:[/dim]  [b]{name}[/b]  \[[b]t[/b]] {note}"
        )
        cursor_note = ""
        if self.load_type in self.CURSOR_TYPES:
            cursor_note = (
                f"  [dim]item:[/dim]  [b]{self.item_label}[/b]"
                if self.item is not None
                else "  [b]no item selected[/b] — pick a row in the Disk pane"
            )
        self.query_one("#loadopts-cursor", Label).update(cursor_note)

        mark = lambda on: "[b]>[/b]" if on else " "
        self.query_one("#loadopts-where", Label).update(
            f"  [dim]where:[/dim]  {mark(not self.clear_first)} [b]a[/b]dd to "
            f"what is resident    {mark(self.clear_first)} [b]c[/b]lear first"
        )

        if self.clear_first:
            note = "  [dim]clear deletes every sample and program; one program survives[/dim]"
        elif self.renumber:
            note = (
                "  [dim]renumber:[/dim] [b]on[/b] — every program gets a "
                "distinct number, in list order"
            )
        else:
            note = (
                "  [dim]renumber:[/dim] off — loaded programs keep their "
                "own numbers and may collide"
            )
        self.query_one("#loadopts-renumber", Label).update(note)

    def action_next_type(self) -> None:
        """Step the load type. Nothing is sent -- writing it would load."""
        offered = self.OFFERED_TYPES
        at = offered.index(self.load_type) if self.load_type in offered else 0
        self.load_type = offered[(at + 1) % len(offered)]
        self._redraw()

    def action_add(self) -> None:
        self.clear_first = False
        self._redraw()

    def action_clear(self) -> None:
        self.clear_first = True
        self._redraw()

    def action_toggle_renumber(self) -> None:
        # Meaningless when memory is emptied first: nothing is there to
        # collide with, and the volume's own numbering arrives intact.
        if self.clear_first:
            return
        self.renumber = not self.renumber
        self._redraw()

    def action_go(self) -> None:
        if self.load_type in self.CURSOR_TYPES and self.item is None:
            self.app.notify_status(
                "that type loads one item — select one in the Disk pane", refused=True
            )
            return
        self.dismiss(
            (
                self.clear_first,
                self.renumber and not self.clear_first,
                self.load_type,
                self.item if self.load_type in self.CURSOR_TYPES else None,
            )
        )

    def action_cancel(self) -> None:
        self.dismiss(None)


class MasterScreen(ModalScreen[Optional[str]]):
    """Arm-then-fire menu for the destructive operations.

    Deliberately requires two keypresses -- arm, then Enter to fire -- rather
    than binding any single key to a destructive action. The protocol offers
    no device-side confirmation and no undo for any of these, so the guard
    has to live here. See DISCLAIMER.md and CLAUDE.md's hardware rules.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "fire", "Fire"),
    ]

    _ACTIONS: Dict[str, Tuple[str, str]] = {
        "1": ("delete_program", "Delete the selected program and its keygroups"),
        "2": ("delete_keygroup", "Delete the selected keygroup"),
        "3": ("delete_sample", "Delete the selected sample"),
        "4": ("clear_memory", "Clear memory — delete EVERY program and sample"),
        "5": ("renumber_programs", "Renumber programs 1, 2, 3 … in list order"),
    }

    #: How fast the armed line alternates. Fast enough to read as urgent,
    #: slow enough that the words stay legible while it does.
    FLASH_SECONDS = 0.45

    def __init__(self, context: str) -> None:
        super().__init__()
        self.context = context
        self.armed: Optional[str] = None
        self._flash = None
        self._flash_on = False

    def compose(self) -> ComposeResult:
        with Vertical(id="master-box"):
            yield Label("[b]Destructive operations[/b]", id="master-title")
            yield Label(self.context, id="master-context")
            for key, (_action, description) in self._ACTIONS.items():
                yield Label(f"  [b]{key}[/b]  {description}")
            yield Label("", id="master-armed")
            yield Label("Press a number to arm, [b]Enter[/b] to fire, [b]Esc[/b] to cancel.")

    def on_key(self, event) -> None:
        if event.key in self._ACTIONS:
            self.armed = self._ACTIONS[event.key][0]
            # `\[` escapes the bracket. Written as [ARMED] it was parsed as
            # MARKUP -- Rich read it as a style tag named "ARMED" and the word
            # never appeared at all, on the one screen where a keypress
            # destroys something. Found by a test asserting it was on screen.
            self.query_one("#master-armed", Label).update(
                rf"[b]\[ARMED][/b] {self._ACTIONS[event.key][1]} — Enter to fire"
            )
            self._start_flashing()
            event.stop()

    def _start_flashing(self) -> None:
        """Alternate the armed line, by TIMER rather than by the blink attribute.

        `text-style: blink` is ANSI SGR 5, which a good many terminals drop
        silently -- and a warning that renders as ordinary text on somebody
        else's terminal is worse than no warning, because it looks like it
        worked. Toggling a class cannot be ignored by a terminal: it is two
        different sets of colours, drawn alternately.
        """
        if self._flash is not None:
            return
        self._flash = self.set_interval(self.FLASH_SECONDS, self._flash_once)

    def _flash_once(self) -> None:
        self._flash_on = not self._flash_on
        try:
            self.query_one("#master-armed", Label).set_class(self._flash_on, "-flash")
        except Exception:
            self._stop_flashing()

    def _stop_flashing(self) -> None:
        if self._flash is not None:
            self._flash.stop()
            self._flash = None

    def action_fire(self) -> None:
        self._stop_flashing()
        self.dismiss(self.armed)

    def action_cancel(self) -> None:
        self._stop_flashing()
        self.dismiss(None)


#: How much of a parameter's description the table shows. The full text is
#: in the edit dialog, which is where somebody has stopped to read; this
#: column exists so the NAMES are not the only thing on offer. Akai's are
#: terse to the point of opacity -- LOVEL2, VTUNO1, K_DAR3 -- and a table of
#: them tells a reader nothing they did not already know.
_GLOSS_WIDTH = 42


def _distance_to_range(param, value: int) -> int:
    """How far outside `param`'s declared range `value` sits; 0 if inside.

    `value` is in DISPLAY space and the declared range is in REGISTER space,
    which differ wherever `display_offset` is set -- `PRGNUM`, `POLYPH` and
    now `PMCHAN`. Not subtracting it here made OMNI (255 stored, 256
    displayed) read as one past a 0..255 maximum, so a nudge would have
    walked it down to stored 254: a valid channel, silently chosen.
    """
    stored = value - param.display_offset
    return max(param.minimum - stored, stored - param.maximum, 0)


def _fmt_bytes(n: int) -> str:
    """A size a person can read, and never `0.00` for something real.

    A program file is about a kilobyte -- all header and keygroups -- so MB
    with two decimals would print it as 0.00, which reads as "nothing" and
    is the complaint this column exists to answer.
    """
    if n <= 0:
        return "—"
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.2f} MB"


def _display_range(param) -> str:
    """The declared range as the panel and the edit box number it."""
    return f"{param.minimum + param.display_offset}..{param.maximum + param.display_offset}"


def _gloss(param) -> str:
    """One short human line for a parameter, cut to fit the column."""
    text = (param.desc or "").strip()
    if not text:
        return ""
    # Cut on a word boundary where there is one: a description chopped
    # mid-word reads as corruption rather than as abbreviation.
    if len(text) <= _GLOSS_WIDTH:
        return text
    cut = text[: _GLOSS_WIDTH - 1]
    if " " in cut:
        cut = cut[: cut.rindex(" ")]
    return cut + "…"


#: Separator between key hints in the legend, matching the family.
_LEGEND_SEP = " · "


def wrap_blocks(blocks, width: int, sep: str = _LEGEND_SEP) -> str:
    """Pack ``blocks`` into lines no wider than ``width``, joined by ``sep``.

    Re-exported from :func:`vinsynlib.keys.wrap_blocks`, which every tool in
    this family now uses. Kept as a name because it is part of this module's
    published surface and because three tests call it directly.
    """
    return _wrap_blocks(blocks, width, sep)


class KeyHints(_KeyHints):
    """The legend, folded to the terminal's width over as many lines as it needs.

    **Replaces Textual's ``Footer``**, which is hardcoded to one line and
    truncates rather than wrapping. At 80x24 -- the smallest size this project
    claims to support -- it showed six of thirteen bindings and silently cut
    the rest, so the disk, load, menu, boards and audit keys were
    undiscoverable to anyone who had not read the README. Neither
    ``height: auto`` nor a grid layout changes that; both were measured.

    The widget is now the family's (:class:`vinsynlib.ui.hints.KeyHints`),
    which is k2kremote's and eosed's approach arrived at four times over and
    is now written once. The shared widget caps the legend at ``MAX_LINES``
    and points at the full list; this one raises the cap to fit its own
    legend, and adds the one thing the shared widget does not do:
    ``set_blocks``.

    The right column shows one of two things -- the parameter table or the
    disk browser -- and half the keys change with it, so the legend changes
    with it. That was worth a method here. It was NOT worth the widget: the
    copy this file carried was the same forty lines as four other projects',
    and the shared one is the same widget with the same folding and the same
    reason for it.
    """

    # The family caps the legend at two lines and lets an app pick its own.
    # Two is right for the canonical list; s3ked's is longer, and the disk
    # browser's is longer still. Measured at a hundred columns (98 usable):
    # the main legend wraps to three lines and the browser's to four, so a
    # two-line cap would hide `? Help` in both and `left Back to list` in
    # the browser's. Four shows each whole list at that width and still
    # caps it on a narrow terminal.
    MAX_LINES = 4

    def set_blocks(self, blocks) -> None:
        """Replace the legend, in place.

        Named to match what it replaces: this is the whole reason for the
        subclass, and a reader who finds it should not have to go looking
        through the rest of the class to work out why it is here.
        """
        self._blocks = list(blocks)
        self._render_hints()


def legend_blocks(bindings) -> List[str]:
    """The legend's blocks for a class's ``BINDINGS``.

    The family's :func:`vinsynlib.keys.legend_from_bindings`, so the list is
    built from the bindings that actually exist rather than from a second
    list kept in step with them by hand. ``show=False`` entries are dropped,
    the way ``Footer`` dropped them.

    ``PRESS_NAMES`` rather than nothing: the library prints a binding's key
    name, and Textual's name for the help key is ``question_mark``, which is
    a name for a key rather than the key. The family hands that translation
    in as a parameter for exactly this case.
    """
    return _legend_from_bindings(bindings, press_names=PRESS_NAMES)


#: Textual key *names* that should not reach a user verbatim. A binding may
#: list several keys -- "plus,equals_sign" -- which is exactly what to
#: dispatch on and exactly the wrong thing to print.
PRESS_NAMES = {
    "equals_sign": "=",
    "plus": "+",
    "minus": "-",
    "pageup": "PgUp",
    "pagedown": "PgDn",
    "question_mark": "?",
}


def _key_text(binding) -> str:
    """One binding's key, as somebody would type it.

    The first key of a multi-key binding, translated out of Textual's
    vocabulary. Without this the help screen reads "plus,equals_sign Value
    +1", which is a name for a key rather than the key.
    """
    first = binding.key.split(",", maxsplit=1)[0]
    return PRESS_NAMES.get(first, first)


class ReportScreen(ModalScreen[None]):
    """A read-only result: integrity, or who uses a sample."""

    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close"),
        Binding("enter", "close", "Close"),
    ]

    def __init__(self, title: str, body: str, footer: str) -> None:
        super().__init__()
        self.title_text = title
        self.body = body
        self.footer = footer

    def compose(self) -> ComposeResult:
        with Vertical(id="report-box"):
            yield Label(f"[b]{self.title_text}[/b]", id="report-title")
            with VerticalScroll(id="report-scroll"):
                yield Static(self.body, id="report-body")
            yield Label(self.footer, id="report-footer")
            yield Label("[b]Esc[/b] close")

    def action_close(self) -> None:
        self.dismiss(None)


class SourceScreen(ModalScreen[None]):
    """Pick what the LOAD page points at: SCSI device, media, partition.

    **Stays open across changes.** It used to dismiss on every keypress, so
    setting a drive and a partition meant opening it twice -- and the disk was
    re-read after each, seven round trips a time. Now each key applies
    immediately, the rows update in place, and the directory is re-read once
    when the dialog closes.

    Every row here is a miscellaneous-data byte found by changing it on the
    front panel and seeing which one moved -- the specification documents the
    addressing and not the meanings.

    The volume is settable too, since §96: it is `byte[4]`, which this
    project had already found and called a hold flag. It is chosen from the
    Disk pane rather than here, because choosing it needs the list of volumes
    beside it -- `byte[49]` still reads like a volume and still is not one.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        # The app's `r` never reaches a modal: the active screen's bindings
        # are the ones considered. So the dialog carries the key and forwards
        # it, which is what makes "refresh" mean the same thing in every
        # window.
        Binding("r", "refresh", "Refresh"),
    ]

    def action_refresh(self) -> None:
        self.app.action_refresh()

    def __init__(self, source: Dict[str, int], device_types: Dict[int, str]) -> None:
        super().__init__()
        self.source = dict(source or {})
        # passed in rather than imported: app.py must not import s3k.bridge,
        # which pulls in rtmidi, or --demo stops working without it
        self.device_types = device_types
        self.changed = False

    def compose(self) -> ComposeResult:
        with Vertical(id="source-box"):
            # "SCSI" is the sampler's own word for this page --
            # the LOAD page reaches it with F5, labelled SCSI.
            yield Label("[b]SCSI[/b]", id="source-title")
            yield Label(self._drive_row(), id="source-drive")
            yield Label(self._device_row(), id="source-device")
            yield Label(self._partition_row(), id="source-partition")
            yield Label(
                "  Volume          [dim]settable — Enter on a row in the Disk pane[/dim]",
                id="source-volume",
            )
            yield Label("")
            yield Label("[b]Volumes on this drive and partition[/b]", id="source-vols-title")
            # Cheap enough to re-read on every change: the volume list pages
            # sixteen records a request, so a 30-volume disc is two round
            # trips. The DIRECTORY is the expensive one -- one request per
            # entry -- and is still deferred to when this closes.
            with VerticalScroll(id="source-vols"):
                yield Label("", id="source-vols-body")
            yield Label("")
            yield Label(
                "[dim]Each key writes to the machine at once. The "
                "directory is re-read when\n  this closes, not after "
                "every change.[/dim]"
            )
            yield Label("[b]Esc[/b] close", id="source-close")

    #: Device types for which a SCSI id means anything. The floppy is not on
    #: the bus, so its id is inert -- changing it moves nothing, which reads
    #: as a broken key unless the screen says why.
    _SCSI_DEVICES = (1, 2)  # hard, flash

    def _drive_row(self) -> str:
        row = (
            f"  SCSI drive      [b]{self.source.get('scsi_drive_id', '?')}"
            f"[/b]        press [b]0[/b]-[b]7[/b]"
        )
        if self.source.get("device_type") not in self._SCSI_DEVICES:
            row += "  [dim]— ignored while the device is FLOPPY[/dim]"
        return row

    def _device_row(self) -> str:
        kind = self.source.get("device_type")
        name = self.device_types.get(kind, f"? ({kind})")
        return (
            f"  Device          [b]{name}[/b]     [b]f[/b] floppy   [b]h[/b] hard   [b]x[/b] flash"
        )

    def _partition_row(self) -> str:
        part = self.source.get("partition")
        shown = chr(65 + part) if isinstance(part, int) else "?"
        # \[ is Rich's escape for a literal bracket. Writing [b][[/b] renders
        # "[/b]" instead: Rich reads [[ as the escape and the /b] falls
        # through as plain text.
        return (
            f"  Partition       [b]{shown}[/b]        [b]\\[[/b] and [b]][/b] here, or in the panes"
        )

    def update_volumes(self, volumes) -> None:
        """List what is on the drive and partition now selected.

        The point is finding the disc you meant: stepping the SCSI ID with
        nothing to show is guesswork, and this family gives no other way to
        tell one drive from another without loading from it.
        """
        try:
            body = self.query_one("#source-vols-body", Label)
            title = self.query_one("#source-vols-title", Label)
        except Exception:
            return

        # The title is set on EVERY path. Updating it only when there were
        # volumes left the old count sitting above "nothing here", so an
        # empty partition read as though it still held the previous disc's
        # eighteen.
        if volumes is None:
            title.update("[b]Volumes here[/b]")
            body.update("  [dim]could not be read[/dim]")
        elif not volumes:
            title.update("[b]Volumes here[/b]  [dim](none)[/dim]")
            body.update("  [dim]nothing on this partition[/dim]")
        else:
            title.update(f"[b]Volumes here[/b]  [dim]({len(volumes)})[/dim]")
            body.update("\n".join(f"  [b]v{v.index}[/b]  {v.name.strip()}" for v in volumes))

    def update_source(self, source: Dict[str, int]) -> None:
        """Re-render the rows from what the machine now reports."""
        self.source = dict(source or {})
        self.changed = True
        try:
            self.query_one("#source-drive", Label).update(self._drive_row())
            self.query_one("#source-device", Label).update(self._device_row())
            self.query_one("#source-partition", Label).update(self._partition_row())
        except Exception:
            pass

    def on_key(self, event) -> None:
        # `event.character`, not `event.key`. Textual names punctuation keys:
        # "[" arrives as "left_square_bracket", so matching on `key` silently
        # never fired and the partition could not be stepped from this dialog
        # at all -- while the same keys worked on the main screen, because a
        # Binding("[") is resolved by Textual rather than compared here.
        key = event.character or event.key
        if key in "01234567" and len(key) == 1:
            change = ("drive", int(key))
        elif key in ("f", "h", "x"):
            change = ("device", {"f": 0, "h": 1, "x": 2}[key])
        elif key in ("[", "]"):
            change = ("partition", -1 if key == "[" else +1)
        else:
            return
        event.stop()
        self.app.apply_source_change(*change)

    def action_cancel(self) -> None:
        self.dismiss(None)


class LoadingScreen(ModalScreen[None]):
    """Held open while the sampler loads, because nothing else can tell us.

    There is no completion signal. `STAT` carries no busy flag, and the only
    way to watch progress is to poll -- which is what preceded the machine
    sitting at BUSY until a power cycle (§71). So the person watching the
    front panel is the sensor, and closing this is the signal.

    Deliberately short. It is read while waiting for a machine, not studied.
    """

    BINDINGS = [
        Binding("escape", "done", "Done"),
        Binding("enter", "done", "Done"),
        Binding("q", "done", "Done"),
    ]

    def __init__(self, leftover: bool = False) -> None:
        super().__init__()
        #: Whether closing this will also remove the program the clear could
        #: not delete. Worth saying: the leftover is visible on the sampler
        #: while this dialog is up, and looks like the clear having failed.
        #: Asked as "the sampler has finished, 1 ZZ CLEARED is still there?"
        self.leftover = leftover

    def compose(self) -> ComposeResult:
        with Vertical(id="loading-box"):
            yield Label("[b]Loading[/b]")
            yield Label("")
            yield Label("Close when the sampler has finished.")
            yield Label("[dim]Nothing is being sent to it meanwhile.[/dim]")
            yield Label("")
            if self.leftover:
                yield Label(
                    f"[dim]The cleared machine keeps one program — the last "
                    f"cannot be deleted — so it is\n  parked as "
                    f"[b]{S3kedApp.CLEARED_MARKER}[/b] and removed when you "
                    f"close this.[/dim]"
                )
                yield Label("")
            yield Label("[b]Esc[/b] — then the lists refresh")

    def action_done(self) -> None:
        self.dismiss(None)


class BoardsScreen(ModalScreen[Optional[set]]):
    """Declare which expansion boards the machine has.

    The device cannot be asked. No reply carries a fitted-options field, and
    the mode register opens pages the panel refuses (§86), so nothing on the
    wire distinguishes a fitted board from an absent one.

    It matters because the fields behind these boards are not merely inert
    without them: the panel gates their pages outright, and an S3000XL was
    crashed twice in one session with the same flooding-display signature
    while that area was being exercised (§85, §90). So the default is to
    assume nothing is fitted and refuse those fields.
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    _BOARDS = {
        "1": ("IB304F", "2nd filter board — filter 2, tone section, envelope 3"),
        "2": ("EB16", "multi-effects board — the EFFECTS pages"),
    }

    def __init__(self, fitted: set) -> None:
        super().__init__()
        self.fitted = set(fitted)

    def compose(self) -> ComposeResult:
        with Vertical(id="boards-box"):
            yield Label("[b]Expansion boards fitted[/b]", id="boards-title")
            yield Label("")
            for key, (name, what) in self._BOARDS.items():
                yield Label(self._row(key, name, what), id=f"board-{name}")
            yield Label("")
            yield Label(
                "[dim]Fields behind an undeclared board are refused, "
                "for reading and writing\n  alike. The machine cannot "
                "be asked which are fitted, so this is a\n  declaration "
                "— and a wrong one is how a sampler gets "
                "crashed.[/dim]"
            )
            yield Label("[b]1[/b]/[b]2[/b] toggle    [b]enter[/b] save    [b]esc[/b] cancel")

    def _row(self, key: str, name: str, what: str) -> str:
        mark = "[b]fitted[/b]" if name in self.fitted else "[dim]not fitted[/dim]"
        return f"  [b]{key}[/b]  {name:<8} {mark}   [dim]{what}[/dim]"

    def on_key(self, event) -> None:
        if event.key in self._BOARDS:
            name = self._BOARDS[event.key][0]
            self.fitted ^= {name}
            self.query_one(f"#board-{name}", Label).update(
                self._row(event.key, name, self._BOARDS[event.key][1])
            )
            event.stop()
        elif event.key == "enter":
            self.dismiss(self.fitted)
            event.stop()

    def action_cancel(self) -> None:
        self.dismiss(None)


class MenuScreen(ModalScreen[Optional[int]]):
    """Jump the machine to any of its eleven main-menu pages.

    This is not button injection -- there is no keypress message anywhere in
    this protocol. The current page is a variable, `byte[91]`, and writing it
    moves the machine.

    All eleven values are named, read off the panel one at a time (§84).
    Naming them needed somebody at the machine, because the enumeration has
    gaps that rule out guessing: GLOBAL is the second button of the second
    row and reads 8, where its position would make it 5.

    **Stays open across changes**, like the SCSI screen. It used to
    dismiss on the first key that matched, so choosing the wrong page meant
    pressing `g` again to get back -- and this is the sort of tool where Esc
    should be the only way out of a dialog.
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, current: Optional[int], modes: Dict[int, str]) -> None:
        super().__init__()
        self.current = current
        self.modes = modes

    def compose(self) -> ComposeResult:
        here = self.modes.get(self.current, f"unnamed ({self.current})")
        with Vertical(id="menu-box"):
            yield Label("[b]Main menu[/b]", id="menu-title")
            yield Label(f"  now showing: [b]{here}[/b]", id="menu-here")
            yield Label("")
            for key, (value, name) in self._CHOICES.items():
                yield Label(f"  [b]{key}[/b]  {name}  [dim]({value})[/dim]")
            yield Label("")
            yield Label(
                "[dim]EDIT is a modifier, not a page: eight buttons, "
                "seven modes, and EDIT\n  combines with four of them "
                "— which is the eleven the manual counts.[/dim]"
            )
            yield Label(
                "[b]Esc[/b] close  [dim]— the page changes as you press, and this stays open[/dim]"
            )

    #: All eleven, keyed 0-9 then a for LOAD. The order is the register's
    #: own, which is also the panel's: base/edit pairs, then the three
    #: disk-and-system pages.
    _CHOICES = {
        "0": (0, "SINGLE"),
        "1": (1, "SINGLE EDIT"),
        "2": (2, "MULTI"),
        "3": (3, "MULTI EDIT"),
        "4": (4, "SAMPLE"),
        "5": (5, "SAMPLE EDIT"),
        "6": (6, "EFFECTS"),
        "7": (7, "EFFECTS EDIT"),
        "8": (8, "GLOBAL"),
        "9": (9, "SAVE"),
        "a": (10, "LOAD"),
    }

    def on_key(self, event) -> None:
        # `event.character`, not `event.key`, for the same reason SourceScreen
        # uses it: Textual names some keys rather than passing the character.
        key = event.character or event.key
        if key in self._CHOICES:
            event.stop()
            self.app.apply_menu_change(self._CHOICES[key][0])

    def show_current(self, current) -> None:
        """Repaint the "now showing" line from what the machine REPORTS.

        Not from what was asked for. Writing 0 answers REPLY *error* and
        switches the page anyway, and other values answer OK -- the
        acknowledgement is wrong in both directions, so only the read-back
        tells the truth (§79).
        """
        self.current = current
        here = self.modes.get(current, f"unnamed ({current})")
        try:
            self.query_one("#menu-here", Label).update(f"  now showing: [b]{here}[/b]")
        except Exception:
            pass

    def action_cancel(self) -> None:
        self.dismiss(None)


#: How many parts a multi holds. MEASURED on hardware 2026-09-10 (§214): the
#: machine accepts a write to parts 0-15 and answers REPLY *error* code 1 for
#: 16, 20 and 31. Reads cannot establish this -- part 16 and above return part
#: 15's buffer byte-for-byte, with no error (§11 Finding A) -- so the write
#: path is the oracle here, and it refuses cleanly without aliasing onto the
#: last valid part.
_MULTI_PARTS = 16

#: What the panel's `F6 INIT` writes into a multi slot, measured 2026-11-30
#: (RESOLUTION_NOTES §276): every field changed first, one INIT, then a
#: diff of all sixteen parts. Only the target part changed, and it came back
#: as this table. `PMCHAN` is per-slot and is filled in by the action --
#: INIT gives the slot its own channel, which is a real consequence, not a
#: neutral clear.
_MULTI_INIT = {
    "PRNAME": "",  # 12 spaces in the device's charset, not zeros
    "PRIORT": 1,  # norm
    "PLAYLO": 24,  # C0
    "PLAYHI": 127,  # G8
    "OUTPUT": 255,
    "STEREO": 99,
    "PANPOS": 0,
    "VOSCL": 50,
    "TRANSPOSE": 0,
    "PFXCHAN": 0,  # OFF
    "PFXSLEV": 25,
    "PTUNOCM": 0,
}


def _multi_channel_label(value) -> str:
    """A part's MIDI channel as the machine's panel shows it.

    `PMCHAN` carries `display_offset=1`, so the header hands back the
    PANEL's number already: 1-16, with OMNI as 256 (stored 255). The same
    convention as `PRGNUM`, keygroups, FX slots, volume and V-curve. §134's
    note records that the panel CLAMPS a stored value above 15 to "Ch 16"
    while keeping the byte, so this clamps too rather than printing a
    number the panel would never show.

    A failed read arrives as "" or "?" and is passed through untouched;
    those mean "unknown", which is not a channel.
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return str(value)
    if number == 256:  # stored 255, OMNI
        return "OMNI"
    return str(max(1, min(number, 16)))


class EditValueScreen(ModalScreen[Optional[str]]):
    """Prompt for a new parameter value."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, param: p.Parameter, current) -> None:
        super().__init__()
        self.param = param
        self.current = current

    def compose(self) -> ComposeResult:
        param = self.param
        span = (
            _display_range(param) if param.kind == "num" else f"text, up to {param.size} characters"
        )
        if param.values:
            # Named values belong on the range line: "range: 1..256" alone
            # reads as 256 channels, and a note that then says "0 to 15" is
            # the register's language, not the one this box takes.
            named = ", ".join(f"{v} = {name}" for v, name in sorted(param.values.items()))
            span = f"{span}  ({named})"
        with Vertical(id="edit-box"):
            yield Label(f"[b]{param.name}[/b]  ({param.group})")
            if param.desc:
                yield Label(param.desc, id="edit-desc")
            yield Label(f"range: {span}")
            # NOT the note, for a field with a display offset. Those notes
            # are the measured record and they are written in REGISTER
            # numbers -- PMCHAN's quotes the spec's "0 to 15", PRGNUM's is a
            # caller audit. The box takes the PANEL's numbers, so showing the
            # note here asks for one and explains the other. desc and the
            # range line already say everything a person typing needs;
            # `s3kcli get` still prints the note for anyone who wants the
            # record.
            if param.notes and not param.display_offset:
                yield Label(f"note: {param.notes}", id="edit-note")
            yield Input(value=str(self.current), id="edit-input")

    def on_mount(self) -> None:
        self.query_one("#edit-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class VolumeNameScreen(ModalScreen[Optional[str]]):
    """Type a name for the volume a save is about to create or rewrite.

    Naming is a **separate operation from saving** on this machine, not an
    argument to it: the save names the volume `VOLUME nnn` itself and nothing
    sent at save time changes that (§127). So this asks for a name the app
    will apply afterwards, and says so, rather than implying the save carries
    it.
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, current: str = "") -> None:
        super().__init__()
        self.current = current

    def compose(self) -> ComposeResult:
        with Vertical(id="edit-box"):
            yield Label("[b]Name the volume[/b]")
            yield Label(
                "Applied after the save, as a second operation — "
                "the machine names it itself first.",
                id="edit-desc",
            )
            yield Label(
                f"up to {m.NAME_LENGTH} characters, upper case, from the Akai character set"
            )
            yield Input(value=self.current, id="edit-input")

    def on_mount(self) -> None:
        self.query_one("#edit-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)


class SaveOptionsScreen(ModalScreen[Optional[Tuple[int, bool, Optional[str]]]]):
    """What to save, and where to put it. The Load screen's mirror.

    The destination registers are the **same ones the Load page uses** --
    drive, device, partition and volume are shared, measured rather than
    assumed (SAVE_PLAN phase A). So this screen does not offer them again:
    they are set from the Disk pane and shown here as what they are.

    What it does offer is the two things that are only meaningful on this
    side:

    - **What to save** -- the same eight types the load side uses, and they
      are different KINDS of save rather than more and less of one (§130).
      `ENTIRE VOLUME` is the only one that writes the effects file, the multi
      file, the drum-input page and the take list; a librarian offering only
      `ALL PROGS+SAMPLES` silently drops all four. `Operating System` is
      absent for the same reason as on the Load screen.
    - **New volume, or rewrite the selected one.** These are two different
      registers, not one with a flag: `byte[8]` creates, `byte[9]` overwrites
      (§127). Rewriting is destructive and **also resets the volume's name**,
      which is how the register was found in the first place.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
        Binding("enter", "go", "Continue"),
        Binding("t", "next_type", "Save type"),
        Binding("w", "new_volume", "New volume"),
        Binding("r", "rewrite", "Rewrite selected"),
        Binding("e", "edit_name", "Name"),
    ]

    #: Panel order minus the guarded one, exactly as the Load screen offers.
    OFFERED_TYPES = (0, 1, 2, 3, 4, 5, 7)

    #: Types that act on the highlighted directory entry rather than on
    #: everything resident.
    CURSOR_TYPES = frozenset({4, 5})

    def __init__(
        self,
        *,
        save_type: int = 0,
        volume: Optional[int] = None,
        volume_count: Optional[int] = None,
        volume_name: str = "",
        resident_programs: int = 0,
        resident_samples: int = 0,
    ) -> None:
        super().__init__()
        self.save_type = save_type if save_type in self.OFFERED_TYPES else 0
        self.rewrite = False
        self.new_name: Optional[str] = None
        self.volume = volume
        self.volume_count = volume_count
        self.volume_name = volume_name
        self.resident_programs = resident_programs
        self.resident_samples = resident_samples

    def compose(self) -> ComposeResult:
        with Vertical(id="saveopts-box"):
            # Said on the screen itself and not only in the README, following
            # k2kremote's macro editor: the person about to press enter is the
            # one who needs it. The second line is the specific hazard rather
            # than a general caution -- every other operation in this app
            # touches RAM, and this one is the first that does not.
            yield Static(
                "⚠  EXPERIMENTAL — writes to the DISC, and there is "
                "no undo\n   the registers are measured (§127); this "
                "screen has never fired one at real media",
                id="savewarn",
            )
            yield Label("[b]Save[/b]")
            yield Label("")
            yield Label("", id="saveopts-what")
            yield Label("", id="saveopts-where")
            yield Label("", id="saveopts-name")
            yield Label("", id="saveopts-warn")
            yield Label("")
            yield Label(
                "[b]t[/b] type   [b]w[/b] new volume   "
                "[b]r[/b] rewrite selected   [b]e[/b] name   "
                "[b]enter[/b] go   [b]esc[/b] cancel"
            )

    def on_mount(self) -> None:
        self._redraw()

    def _redraw(self) -> None:
        name = m.LOAD_TYPES.get(self.save_type, "unnamed")
        extra = ""
        if self.save_type == 0:
            extra = "[dim]— effects, multi, drum inputs and take list too[/dim]"
        elif self.save_type == 1:
            extra = "[dim]— programs and samples only[/dim]"
        elif self.save_type in self.CURSOR_TYPES:
            extra = "[dim]— the row selected in the Disk pane[/dim]"
        self.query_one("#saveopts-what", Label).update(
            rf"  [dim]what:[/dim]  [b]{name}[/b]  \[[b]t[/b]] {extra}"
        )

        mark = lambda on: "[b]>[/b]" if on else " "
        if self.rewrite:
            target = (
                f"volume {self.volume + 1}"
                + (f" [b]{self.volume_name}[/b]" if self.volume_name else "")
                if self.volume is not None
                else "the selected volume"
            )
        else:
            nxt = "" if self.volume_count is None else f" (slot {self.volume_count + 1})"
            target = f"a new volume{nxt}"
        self.query_one("#saveopts-where", Label).update(
            f"  [dim]where:[/dim]  {mark(not self.rewrite)} ne[b]w[/b] volume"
            f"    {mark(self.rewrite)} [b]r[/b]ewrite selected"
            f"\n  [dim]target:[/dim]  {target}"
        )

        if self.new_name:
            shown = f"[b]{self.new_name}[/b]"
        elif self.rewrite:
            shown = "[dim]machine resets it to VOLUME nnn — press e to set one[/dim]"
        else:
            shown = "[dim]machine names it VOLUME nnn — press e to set one[/dim]"
        self.query_one("#saveopts-name", Label).update(f"  [dim]name:[/dim]   {shown}")

        warn = ""
        if self.rewrite:
            warn = (
                "  [b]This overwrites a volume that exists.[/b] There is "
                "no undo,\n  and the volume's name is reset even if the "
                "save is a subset."
            )
        self.query_one("#saveopts-warn", Label).update(warn)

    def action_next_type(self) -> None:
        offered = self.OFFERED_TYPES
        at = offered.index(self.save_type) if self.save_type in offered else 0
        self.save_type = offered[(at + 1) % len(offered)]
        self._redraw()

    def action_new_volume(self) -> None:
        self.rewrite = False
        self._redraw()

    def action_rewrite(self) -> None:
        self.rewrite = True
        self._redraw()

    def action_edit_name(self) -> None:
        def took(value) -> None:
            if value is None:
                return
            value = value.strip().upper()
            if not value:
                self.new_name = None
                self._redraw()
                return
            try:
                m.encode_name(value, m.NAME_LENGTH)
            except ValueError as exc:
                # encode_name refuses what the machine cannot store rather
                # than substituting, which is the behaviour to surface here:
                # a silently mangled name is how a volume gets two of them.
                self.app.notify_status(f"name: {exc}", refused=True)
                return
            self.new_name = value
            self._redraw()

        self.app.push_screen(VolumeNameScreen(self.new_name or ""), took)

    def action_go(self) -> None:
        if self.resident_programs == 0 and self.resident_samples == 0:
            self.app.notify_status("nothing resident to save", refused=True)
            return
        self.dismiss((self.save_type, self.rewrite, self.new_name))

    def action_cancel(self) -> None:
        self.dismiss(None)


class S3kedApp(App):
    """The editor."""

    CSS = """
    Screen { layout: vertical; }
    #panes { height: 1fr; }
    #left { width: 40%; }
    /* Four stacked tables in the left column. The disk is the one that is
       empty until asked for, so it gets the smallest share. */
    #volumes { height: 1fr; }
    #right { width: 60%; }
    DataTable { height: 1fr; }
    .pane-title { background: $panel; padding: 0 1; }
    #status { height: auto; padding: 0 1; }
    /* Permanent, unlike #status: the machine's free memory is ambient
       information, and it must not scroll away with the last message. */
    #memory { height: 1; padding: 0 1; color: $text-muted; }
    /* A refusal has to be seen. The gate-locked message sat in the same
       muted style as "5 program(s), 9 sample(s)", so pressing a key and
       having nothing happen read as a broken feature rather than a closed
       gate -- which is exactly how it was reported. */
    /* $warning, and the box border with it: this is the only screen in the
       app that writes to the medium rather than to RAM. Same treatment as
       k2kremote gives its online macro editor, for the same reason. */
    #savewarn { color: $warning; text-style: bold; }
    #saveopts-box { border: round $warning; padding: 1 2; width: 78;
                    max-width: 96%; }
    #saveopts-warn { color: $warning; }
    #status.-refused { background: $error; color: $text; text-style: bold; }
    /* Red, not the accent colour. The armed gate is the one state where a
       keypress reaches the hardware, and $accent is also used for ordinary
       emphasis elsewhere -- a warning that looks like decoration is not a
       warning. $error is the theme's red and stays red across themes. */
    Header.-write-armed { background: $error; color: $text; text-style: bold; }
    /* max-width, not just width: a fixed 70 columns is wider than the
       window the moment somebody resizes, and the overflow is CLIPPED rather
       than wrapped -- the same failure the Footer had, which is why KeyHints
       exists. Reported from live use as truncated dialog text. */
    /* The armed line on the Master screen. Red at rest, inverted on the
       flash, so the two states differ in BOTH directions -- a terminal that
       renders one of them oddly still shows a change. */
    #master-armed { color: $error; text-style: bold; }
    #master-armed.-flash { background: $error; color: $text; text-style: bold; }
    #confirm-box, #master-box, #edit-box, #loadopts-box {
        width: 70; max-width: 100%; padding: 1 2;
        border: thick $panel; background: $surface;
    }
    /* And the labels inside must wrap to the box rather than size to their
       own content and push past it. */
    #loadopts-box Label, #confirm-box Label, #master-box Label {
        width: 100%;
    }
    #edit-desc, #edit-note { color: $text-muted; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        # Not Enter: a focused DataTable consumes it for row selection, so an
        # app-level Enter binding never fires. Enter still works, via
        # on_data_table_row_selected below.
        Binding("e", "edit", "Edit value"),
        Binding("w", "toggle_write", "Write gate"),
        Binding("z", "undo", "Undo"),
        Binding("Z", "undo_all", "Undo all"),
        Binding("plus", "nudge_up", "Nudge +", show=False),
        Binding("minus", "nudge_down", "Nudge -", show=False),
        Binding("equals_sign", "nudge_up", "Nudge +", show=False),
        Binding("h", "history", "History"),
        Binding("m", "master", "Master"),
        Binding("M", "multi", "Multi"),
        Binding("I", "init_multi_part", "Init part"),
        Binding("d", "disk", "Read disk"),
        Binding("[", "partition_prev", "Prev partition", show=False),
        Binding("]", "partition_next", "Next partition", show=False),
        Binding("l", "load_volume", "Load"),
        # Capital: a save WRITES TO THE DISC, and the shifted key keeps it
        # off the same reflex as `l`. It is still gated on top of that.
        Binding("S", "save_volume", "Save"),
        Binding("escape", "close_disk", "Back", show=False),
        Binding("s", "source", "SCSI"),
        Binding("g", "menu", "Main menu"),
        Binding("B", "boards", "Boards fitted"),
        Binding("i", "integrity", "Integrity"),
        Binding("question_mark", "help", "Help"),
        Binding("a", "all_samples", "All samples"),
        Binding("u", "usage", "Who uses"),
        # Tab moves between the three SOURCE panes only, and `right` drops
        # into the parameter table for whichever is focused.
        #
        # The parameter pane used to sit last in one ring of four, which made
        # keygroup parameters visible but unreachable: the pane follows the
        # focused source, so tabbing from keygroups towards it TRANSITED the
        # samples pane and repointed it to sample fields before you arrived.
        # Reported from live use twice -- "I always get samples param pane".
        # Nothing is traversed on the way now, so nothing can repoint it.
        #
        # `priority` because a focused DataTable consumes both arrows: with
        # `cursor_type="row"` Textual's `action_cursor_right` falls through to
        # horizontal scrolling, so an ordinary app binding would never fire --
        # the same trap already documented for Enter above.
        # `priority` for the same reason as the arrows, but a different
        # consumer: Textual's own Screen binds `tab` to focus movement, and a
        # Screen binding is resolved before an App one -- so without this the
        # action below never runs. It looked like it did: plain focus_next
        # agrees with it for the first two steps and only differs on the wrap.
        Binding("tab", "next_pane", "Next pane", show=False, priority=True),
        Binding("right", "enter_params", "Parameters", priority=True),
        Binding("left", "leave_params", "Back to list", priority=True),
    ]

    #: The panes Tab cycles, in order. The parameter table is deliberately
    #: NOT among them; it is reached with `right` and left with `left`/Esc.
    _SOURCE_PANES = ("programs", "keygroups", "samples")
    _MULTI_PANES = ("multi-parts",)

    def __init__(
        self, bridge, *, allow_write: bool = False, config_path: Optional[str] = None
    ) -> None:
        super().__init__()
        self.bridge = bridge
        self.allow_write = allow_write
        #: Where a board declaration is persisted. None means this session
        #: only -- the demo and most tests, which must not write a user's file.
        self._config_path = config_path
        self._bridge_lock = threading.Lock()
        self._programs: List[str] = []
        #: Real RPLIST indices in the order the Programs pane draws them. The
        #: machine's list stays in load order and does not re-sort after a
        #: PRGNUM write (§92), so the display sorts itself by program number
        #: and remembers that order across catalog reloads.
        self._program_order: List[int] = []
        #: Counts shown in the Programs pane's title, from the background scan.
        self._duplicate_total = 0
        self._missing_programs = 0
        self._samples: List[str] = []
        self._keygroups: int = 0
        self._program_keygroups: List[dict] = []
        self._disk_entries: List[object] = []
        #: Whether `d` has ever run. An empty Disk pane is the normal startup
        #: state, not a failure, and `r` only picks the disk up once there is
        #: something to pick up -- see action_refresh.
        self._disk_read = False
        #: Bumped whenever the catalog is replaced, so a footprint scan can
        #: stop instead of writing sizes into rows that now mean other programs.
        self._footprint_token = 0
        #: Which of the two things the right column is showing.
        self._disk_showing = False
        #: The source pane `right` was pressed in, so Esc/`left` can go back.
        self._param_origin: str = "programs"
        self._multi_showing = False
        self._multi_refilling = False
        self._multi_cols: list = []
        #: (name, PRGNUM) of everything resident before a load, so the
        #: arrivals can be identified afterwards rather than guessed at.
        self._before_load = None
        #: True while a table is being repopulated by us. Filling a DataTable
        #: fires row-highlighted events, and the programs branch of that
        #: handler has no has-focus guard -- by design, so arrowing a program
        #: loads it -- which meant every refresh reloaded program 0 and
        #: dragged the parameter pane along with it.
        self._refilling = False
        #: Which program the parameter pane is currently built from. The
        #: row-highlighted handler compares against it, because a flag cannot
        #: cover a Textual message that is DELIVERED LATER: move_cursor posts
        #: its event, the handler runs after the guard has been cleared, and
        #: the reload lands anyway. Comparing state works whenever it runs.
        self._loaded_program = None
        #: Outstanding nudge runs, keyed by (region, index, keygroup, name),
        #: so _after_write can collapse a run into one undo entry and skip
        #: the catalog re-read. Keyed per field rather than a single slot: a
        #: second nudge -- or an edit completing -- while one is in flight
        #: must not consume or overwrite another field's run.
        self._nudging: Dict[Tuple[str, int, int, str], bool] = {}
        #: Serial number of the most recent parameter-pane request. Each pane
        #: is filled by a worker doing a MIDI round trip, so tabbing quickly
        #: puts several in flight at once -- and without this the pane showed
        #: whichever RETURNED last rather than whichever was ASKED last.
        #: Invisible in the demo, where a round trip costs nothing; on the
        #: machine it meant tabbing to the keygroup pane and landing on the
        #: sample fields.
        self._param_request = 0
        #: What the samples pane is scoped to: "keygroup", "program" or
        #: "all". The program-centric redesign dropped the global list
        #: entirely, which lost the view the audit work is done from; the
        #: keygroup scope was added because selecting a keygroup and still
        #: being shown the whole program's samples reads as the pane
        #: ignoring the selection. `a` cycles whichever scopes apply.
        self._samples_scope = "program"
        #: Which keygroup the pane is scoped to, when it is scoped to one.
        self._samples_keygroup: Optional[int] = None
        self._words_free: Optional[int] = None
        self._total_words: Optional[int] = None
        self._param_values: Dict[str, object] = {}
        #: What the parameter pane is currently showing: (region, index,
        #: keygroup). The edit path writes through this, not through the
        #: selected program -- showing keygroup fields while writing to the
        #: program header would corrupt a different parameter at the same
        #: offset, silently.
        self._param_context: Tuple[str, int, int] = ("program", 0, 0)
        self._param_rows: List[p.Parameter] = []
        self._undo: List[_Change] = []
        self.last_status = ""  # exposed for tests

    # -- layout -------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="panes"):
            with Vertical(id="left"):
                yield Static("Programs", classes="pane-title", id="programs-title")
                yield DataTable(id="programs", cursor_type="row")
                yield Static("Keygroups", classes="pane-title", id="keygroups-title")
                yield DataTable(id="keygroups", cursor_type="row")
                yield Static("Samples used", classes="pane-title", id="progsamples-title")
                yield DataTable(id="samples", cursor_type="row")
                # The multi REPLACES the three program-centric panes rather
                # than sharing the screen with them. They are alternatives:
                # the programs list is one keypress from reloading itself
                # over whatever the parameter pane is showing, and it has to
                # follow its cursor without a focus guard (filling the
                # keygroup pane moves that cursor too). So while the multi is
                # up, the pane that would steal the view is not on screen.
                yield Static("Multi", classes="pane-title", id="multi-title")
                yield DataTable(id="multi-parts", cursor_type="row")
            # The right column is one pane showing one of two things. The
            # disk browser used to be a quarter of the left column, where a
            # 55-item volume listing had five rows to live in and the four
            # program-centric panes were squeezed for it. Neither is wanted
            # at the same time as the other: reading a parameter table and
            # picking something to load are different jobs.
            with Vertical(id="right"):
                yield Static("Parameters", classes="pane-title", id="param-title")
                yield DataTable(id="parameters", cursor_type="row")
                yield Static("Disk", classes="pane-title", id="disk-title")
                yield DataTable(id="volumes", cursor_type="row")
        yield Static("", id="status")
        yield Static("", id="memory")
        # Not Footer(): it is one line and truncates. See KeyHints.
        #
        # Built from BINDINGS rather than written out: a hand-written legend
        # is a second list to keep in step, and it drifts. Both this and
        # _refresh_key_hints go through legend_blocks, so they cannot
        # disagree about which keys exist.
        yield KeyHints(legend_blocks(self.BINDINGS), id="keyhints")

    def on_mount(self) -> None:
        self.title = "s3ked"
        self.sub_title = self.bridge.description
        self.refresh_memory()
        # Says what to press rather than sitting blank: an empty pane with a
        # one-word title reads as broken, and this one is empty on every
        # launch by design.
        self.query_one("#disk-title", Static).update("Disk — press [b]d[/b]")
        # The right column starts on Parameters. Both sets of widgets exist
        # from the start so nothing has to be built on the way in.
        for widget_id in ("disk-title", "volumes", "multi-title", "multi-parts"):
            self.query_one(f"#{widget_id}").display = False
        for table_id, columns in (
            ("multi-parts", ("", "section", "program", "ch")),
            ("programs", ("num", "prg", "name", "data", "smp")),
            ("keygroups", ("kg", "range")),
            ("samples", ("sample", "status")),
            ("volumes", ("vol", "name", "size")),
            ("parameters", ("off", "name", "value", "what")),
        ):
            table = self.query_one(f"#{table_id}", DataTable)
            if table_id == "programs":
                # Fixed widths for the two computed columns. Left to size
                # themselves the name column takes the room and the size is
                # clipped to its first characters -- "246.5 KB / 8 smp"
                # showed as "246.", which reads as a number, not a size.
                table.add_column("num", width=4)
                table.add_column("prg", width=5)
                table.add_column("name")
                table.add_column("data", width=9)
                table.add_column("smp", width=4)
                continue
            table.add_columns(*columns)
        self._refresh_write_badge()
        self.action_refresh()

    # -- status / badges ----------------------------------------------------

    def notify_status(self, message: str, *, refused: bool = False) -> None:
        """Put a message on the status line.

        ``refused`` marks it as something the user asked for and did not
        get -- a locked gate, an undeclared board, a guard that fired. Those
        render on the error colour, because a refusal that looks like a
        progress report is indistinguishable from the feature being broken.
        """
        self.last_status = message
        try:
            widget = self.query_one("#status", Static)
            widget.update(message)
            widget.set_class(refused, "-refused")
        except Exception:
            pass

    def _refresh_write_badge(self) -> None:
        header = self.query_one(Header)
        header.set_class(self.allow_write, "-write-armed")
        pending = f"  |  {len(self._undo)} change(s)" if self._undo else ""
        self.sub_title = (
            f"{self.bridge.description}  |  "
            f"write {'ARMED' if self.allow_write else 'locked'}{pending}"
        )

    # -- workers ------------------------------------------------------------

    @work(thread=True)
    def _load_catalog(self, announce: bool = True) -> None:
        try:
            with self._bridge_lock:
                programs = self.bridge.program_list()
                samples = self.bridge.sample_list()
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"error: {exc}")
            return
        self.call_from_thread(self._apply_catalog, programs, samples, announce)

    def _apply_catalog(
        self, programs: List[str], samples: List[str], announce: bool = True
    ) -> None:
        table = self.query_one("#programs", DataTable)
        # Capture the selection BEFORE clear(): rebuilding resets the cursor
        # to row 0, so reading it afterwards always said "program 0" -- and
        # since every parameter write ends with a catalog reload, editing a
        # keygroup field bounced the pane back to program 0's parameters
        # immediately afterwards, and a second edit went somewhere else
        # entirely. Clamped to the last row rather than to 0, so a list that
        # shrank keeps the nearest survivor instead of jumping to the top.
        selected = self._selected_program()
        if selected is None:
            selected = 0
        if programs:
            selected = min(selected, len(programs) - 1)
        self._programs = programs
        self._samples = samples
        self._refilling = True
        try:
            table.clear()
            order = self._program_display_order(len(programs))
            self._program_order = order
            for index in order:
                table.add_row(str(index), "", programs[index], "", "")
        finally:
            self._refilling = False
        # Fill every row's size in the background: the references live in
        # each program's keygroups, so a row is blank until its turn. Doing
        # it for the selected program alone left the rest empty until they
        # were focused, which reads as "no data" rather than "not read yet".
        self._footprint_token += 1
        self.scan_program_footprints(self._footprint_token)
        # The #samples pane is the SELECTED PROGRAM's samples now, filled by
        # _fill_program_samples. The global resident list stays in
        # self._samples, which the integrity check and `u` both use.
        # A refresh triggered by a write must not clobber that write's
        # confirmation -- the catalog reload finishes last, so without this
        # the user only ever sees the program count.
        if announce:
            self.notify_status(f"{len(programs)} program(s), {len(samples)} sample(s)")
        if not programs:
            return
        # Keep the selection: restore the cursor to the captured row and load
        # that same program, so a refresh never moves the user and a later
        # write cannot land on a program the cursor no longer names.
        for row in range(table.row_count):
            if str(table.get_row_at(row)[0]).strip() == str(selected):
                table.move_cursor(row=row)
                break
        region, index, keygroup = self._param_context
        self._load_program(selected, restore=(region, index, keygroup))

    @work(thread=True)
    def _load_program_worker(self, index: int, token: int = 0, restore=None) -> None:
        try:
            with self._bridge_lock:
                header = self.bridge.get_header("program", index)
                keygroups = self._read_keygroups(index, header)
                footprint = self._program_footprint(keygroups)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"error: {exc}")
            return
        self.call_from_thread(
            self._apply_program, index, header, keygroups, footprint, token, restore
        )

    def _read_keygroups(self, program: int, header) -> List[dict]:
        """Each keygroup's key range and the samples its zones name.

        **One read per keygroup, not five.** The whole 192-byte header comes
        back in a single request, so the key range and all four zone names
        cost exactly what the range alone used to. A 61-keygroup program is
        61 round trips.

        The offsets are good: §81 wrote ``LONOTE``/``HINOTE`` while measuring
        whether overlapping keygroups layer, and the machine sounded or
        stayed silent exactly as predicted across six settings. The zone
        names are the same field `analysis.collect` walks.

        A keygroup that will not read yields a row marked unreadable rather
        than failing the pane: a partial answer about the others is worth
        more than none.
        """
        count = int(header.get("GROUPS", 0) or 0)
        size = p.REGION_SIZES["keygroup"]
        lo_off = p.lookup(("keygroup", "LONOTE")).offset
        hi_off = p.lookup(("keygroup", "HINOTE")).offset
        zone_offs = [
            p.lookup(("keygroup", n)).offset for n in ("SNAME1", "SNAME2", "SNAME3", "SNAME4")
        ]
        out: List[dict] = []
        for kg in range(count):
            try:
                raw = self.bridge.get_header_bytes("keygroup", program, 0, size, selector=kg)
            except Exception:
                out.append({"lo": -1, "hi": -1, "samples": [], "read": False})
                continue
            names = []
            for off in zone_offs:
                chunk = raw[off : off + m.NAME_LENGTH]
                if not any(chunk):
                    continue  # unwritten
                name = m.decode_name(list(chunk))
                if name.strip():  # twelve spaces = unassigned
                    names.append(name.strip())
            out.append(
                {"lo": int(raw[lo_off]), "hi": int(raw[hi_off]), "samples": names, "read": True}
            )
        return out

    def _load_program(self, index: int, restore=None) -> None:
        """Read one program and fill the panes from it.

        ``restore`` is the ``_param_context`` to put back afterwards, used by
        a refresh so that re-reading the catalog does not drag the parameter
        pane back to the program view while somebody is editing a keygroup.

        ``restore`` travels WITH the request -- through the worker into
        ``_apply_program`` -- rather than in an instance field, so two
        overlapping loads cannot overwrite each other's context.
        """
        self._load_program_worker(index, self._claim_param_pane(), restore)

    def _program_footprint(self, keygroups, resident=None) -> Optional[tuple]:
        """(words, found, missing) for the samples this program references.

        The references are already in `keygroups` -- `_read_keygroups` reads
        all four zone names -- so this only resolves each unique name to the
        resident sample and reads its `SLNGTH`, "number of data points",
        which are 16-bit words. That is what the program's data occupies in
        memory, and it can be known because the program is resident.

        `None` if the sample list cannot be read; the row then keeps what it
        had rather than showing a number that is not the answer.
        """
        try:
            names: List[str] = []
            for kg in keygroups or ():
                for name in kg.get("samples", ()):
                    if name not in names:
                        names.append(name)
            if resident is None:
                resident = [n.strip() for n in self.bridge.sample_list()]
            at: Dict[str, int] = {}
            for i, name in enumerate(resident):
                at.setdefault(name, i)
            slngth = p.lookup(("sample", "SLNGTH"))
            words = 0
            found = 0
            for name in names:
                i = at.get(name)
                if i is None:
                    continue  # named but not resident
                raw = self.bridge.get_header_bytes("sample", i, slngth.offset, slngth.size)
                words += int.from_bytes(bytes(raw), "little")
                found += 1
            return words, found, len(names) - found
        except Exception:
            return None

    @work(thread=True)
    def refresh_memory(self) -> None:
        """Re-read free memory for the permanent line.

        Called after anything that can move it -- a load, a clear, a delete,
        a manual refresh -- rather than on a timer: the machine has no
        notification for this, and polling would put a round trip on a
        clock.
        """
        try:
            with self._bridge_lock:
                status = self.bridge.status()
        except Exception:
            return
        self.call_from_thread(self._set_memory, status.free_words, status.max_words)

    def _mark_memory_stale(self) -> None:
        """Say the memory line is stale rather than probing a loading machine.

        Closing the load dialog says "I have stopped waiting", not "the
        machine is idle". §71's machine was wedged by polls during a load, so
        this does not ask; it says so, and `r` asks.
        """
        try:
            self.query_one("#memory", Static).update(
                "RAM  ?  — the machine was loading; press r to re-read"
            )
        except Exception:
            pass

    def _set_memory(self, free, total) -> None:
        """Show free memory, and keep the load budget in step with it.

        The load confirmation reads `_words_free`, so the line and the
        budget are one fact rather than two reads that can disagree.
        """
        self._words_free = free
        self._total_words = total
        if free is None or total is None:
            text = "RAM  unknown — the machine did not answer"
        else:
            text = f"RAM  {_fmt_bytes(free * 2)} free of {_fmt_bytes(total * 2)}"
        try:
            self.query_one("#memory", Static).update(text)
        except Exception:
            pass

    @work(thread=True)
    def scan_program_footprints(self, token: int) -> None:
        """Fill every program's size columns, one row at a time.

        Each program's sample references live in its keygroups, so this is
        the audit walk narrowed to sizes: one header read per program, one
        per keygroup, one per referenced sample. Rows fill as each finishes
        rather than all at the end, and the walk stops if the catalog is
        replaced under it -- a size written into the wrong row is worse than
        a blank one.
        """
        try:
            with self._bridge_lock:
                resident = [n.strip() for n in self.bridge.sample_list()]
        except Exception:
            return
        missing_programs = 0
        missing_samples = 0
        for index in range(len(self._programs)):
            if token != self._footprint_token:
                return
            try:
                with self._bridge_lock:
                    header = self.bridge.get_header("program", index)
                    keygroups = self._read_keygroups(index, header)
                    footprint = self._program_footprint(keygroups, resident)
            except Exception:
                continue
            if footprint is not None:
                _words, _found, missing = footprint
                if missing:
                    missing_programs += 1
                    missing_samples += missing
                self.call_from_thread(
                    self._set_program_footprint,
                    index,
                    footprint,
                    header.get("PRGNUM"),
                )
        self.call_from_thread(self._sort_programs_by_number)
        self.call_from_thread(self._flag_duplicate_program_numbers)
        self.call_from_thread(self._flag_missing_samples, missing_programs, missing_samples)

    def _set_program_footprint(self, index: int, footprint, prgnum=None) -> None:
        words, samples, _missing = footprint
        try:
            table = self.query_one("#programs", DataTable)
            if prgnum is not None:
                table.update_cell_at((index, 1), str(prgnum))
            table.update_cell_at((index, 3), _fmt_bytes(words * 2))
            table.update_cell_at((index, 4), str(samples))
        except Exception:
            pass  # the row is gone; not worth an error

    def _flag_duplicate_program_numbers(self) -> None:
        """Mark programs that share a device number: they STACK (§91).

        The list position is not the number that plays a program, and two
        volumes loaded without renumbering each start at 1. A user looking at
        `num 0` and `num 1` has no way to see that both answer program change
        1, and one change fires both.
        """
        table = self.query_one("#programs", DataTable)
        seen: Dict[str, List[int]] = {}
        for row in range(table.row_count):
            try:
                value = str(table.get_row_at(row)[1]).strip()
            except Exception:
                continue
            if value.isdigit():
                seen.setdefault(value, []).append(row)
        dupes = {v: rows for v, rows in seen.items() if len(rows) > 1}
        for value, rows in dupes.items():
            for row in rows:
                try:
                    table.update_cell_at((row, 1), f"{value} !")
                except Exception:
                    pass
        # The count goes in the pane title, not the status line. A background
        # scan must not overwrite what the action just said -- a clear-then-
        # load's "leftover removed" was being replaced by this a moment later.
        self._duplicate_total = sum(len(rows) for rows in dupes.values())
        self._refresh_programs_title()

    def _flag_missing_samples(self, programs: int, samples: int) -> None:
        """Say when programs name samples the machine does not hold.

        This is how a load that stopped with "insufficient waveform memory"
        looks from inside: the programs arrived and their samples did not.
        The machine's LCD says so and nothing tells us -- there is no error
        field in RSTAT -- but the references are readable, so the gap is.
        """
        self._missing_programs = programs
        self._refresh_programs_title()

    def _refresh_programs_title(self) -> None:
        notes = []
        if self._missing_programs:
            notes.append(f"{self._missing_programs} with missing samples")
        if self._duplicate_total:
            notes.append(f"{self._duplicate_total} share a number (m to renumber)")
        text = "Programs" + (" — " + "; ".join(notes) if notes else "")
        try:
            self.query_one("#programs-title", Static).update(text)
        except Exception:
            pass

    def _apply_program(
        self,
        index: int,
        header: Dict[str, object],
        keygroups=None,
        footprint=None,
        token: int = 0,
        restore=None,
    ) -> None:
        """Fill the keygroup pane and the samples-used pane for one program.

        The panes are program-centric on purpose. The samples pane used to be
        the machine's whole `SLIST` -- a global inventory, which answers "what
        is in memory" rather than "what does this program need". Work here is
        program-first, so the pane now lists what the selected program
        references and says which of those the machine does not hold.
        """
        if token and token != self._param_request:
            return  # a later request has already claimed the pane; a
            # stale overlapping load must change NOTHING, not
            # even the keygroup/sample/title state below
        self._keygroups = int(header.get("GROUPS", 0) or 0)
        self._program_keygroups = list(keygroups or ())
        # A new program has no keygroup selected yet, so the pane goes back
        # to describing the program. Leaving it scoped to the old keygroup
        # index would point it at an unrelated keygroup of a different one.
        self._samples_keygroup = None
        if self._samples_scope == "keygroup":
            self._samples_scope = "program"

        # The linked-data total for this program's row. Its own file size is
        # not known for a resident program -- that came off a disc -- so the
        # number is the samples it references, which is the part that
        # occupies memory.
        if footprint is not None:
            self._set_program_footprint(index, footprint, header.get("PRGNUM"))

        table = self.query_one("#keygroups", DataTable)
        table.clear()
        for kg in range(self._keygroups):
            row = self._program_keygroups[kg] if kg < len(self._program_keygroups) else None
            if row is None or not row["read"]:
                table.add_row(str(kg), "?")
                continue
            lo, hi = row["lo"], row["hi"]
            # An inverted range selects nothing, measured (§81). Printing it
            # as a range would read as a keygroup spanning it backwards.
            span = f"{p.note_name(lo)}–{p.note_name(hi)}" + ("  (dead)" if lo > hi else "")
            table.add_row(str(kg), span)

        self._fill_program_samples()
        self.query_one("#param-title", Static).update(
            f"Parameters — program {index} ({header.get('PRNAME', '')})"
        )
        # The panes above are filled regardless -- they describe this program
        # and somebody asked for it. Only the PARAMETER pane is gated, because
        # that is the one a later request may already have claimed.
        self._loaded_program = index
        self._show_params("program", header, index)
        if restore and restore[0] != "program":
            self._restore_param_context(*restore)

    def _restore_param_context(self, region: str, at: int, keygroup: int) -> None:
        """Put back the pane a catalog reload displaced, by RE-READING it.

        This used to set `_param_context` to the displaced region while
        leaving the program's parameters on screen -- so the pane showed one
        thing and the app believed another. Two consequences, and the second
        is the dangerous one:

        * the pane visibly bounced to the program view, which is the exact
          behaviour ``restore`` exists to prevent, and
        * `_param_rows` and `_param_values` were the PROGRAM's while
          `_param_context` named a keygroup or a multi part -- so the next
          edit would take a program parameter's offset and write it into
          whatever region the context claimed. Offsets do not agree between
          regions, so that is an arbitrary byte into an unrelated structure.

        Every parameter write ends with a catalog reload, so it was reachable
        by editing a multi part twice in a row.

        A region we cannot re-read leaves the honest program context standing.
        Showing the program and saying so is always safe; saying something
        else never is.
        """
        token = self._claim_param_pane()
        if region == "keygroup":
            self._load_keygroup_worker(at, keygroup, token)
        elif region in ("multi", "multipart"):
            self._load_multi_worker(region, at, token)
        elif region == "sample":
            names = self._samples or []
            if 0 <= at < len(names):
                self._load_sample_worker(at, names[at], token)

    def action_all_samples(self) -> None:
        """Swap the samples pane between this program's and every resident one.

        The redesign made that pane program-centric and quietly removed the
        only view of what the machine actually holds. `u` and the audit both
        still read the full list; nothing showed it.
        """
        order = (["keygroup"] if self._samples_keygroup is not None else []) + ["program", "all"]
        at = order.index(self._samples_scope) if self._samples_scope in order else 0
        self._samples_scope = order[(at + 1) % len(order)]
        self._fill_program_samples()
        self.notify_status(
            {
                "keygroup": f"samples: keygroup {self._samples_keygroup} only",
                "program": "samples: what this program uses",
                "all": "samples: everything resident",
            }[self._samples_scope]
        )

    def _fill_all_samples(self) -> None:
        """Every resident sample, marking the ones this program references.

        Deliberately NOT a full cross-reference: knowing which samples no
        program anywhere uses means walking every keygroup of every program,
        which is what `i` does and what it takes seconds to do. This is the
        cheap view -- the machine's own sample list, with the current
        program's usage overlaid from data already in hand.
        """
        table = self.query_one("#samples", DataTable)
        table.clear()
        used = {name for row in self._program_keygroups for name in row.get("samples", ())}
        for name in self._samples:
            table.add_row(name, "used" if name.strip() in {u.strip() for u in used} else "")
        self.query_one("#progsamples-title", Static).update(
            f"All samples  [dim]({len(self._samples)} resident — [b]a[/b] for this program)[/dim]"
        )

    def _fill_program_samples(self) -> None:
        """What this program references, and which of it the machine lacks.

        Missing first, because that is the only thing here with no other
        indicator: an over-budget load reports "insufficient waveform memory"
        once and then behaves normally, leaving programs resident, selectable
        and silent (§73). Everything else in this pane the sampler will tell
        you itself.

        A zone that cannot sound is not counted as missing -- an inverted or
        zero-height velocity range keeps whatever name it last held (§81),
        and reporting that as a fault is a problem the user cannot act on and
        did not cause.
        """
        if self._samples_scope == "all":
            self._fill_all_samples()
            return
        table = self.query_one("#samples", DataTable)
        table.clear()
        resident = {s.strip() for s in self._samples}

        # Scoped to one keygroup, that keygroup's rows are the whole story.
        # Anything else means the pane answers a question about the program
        # while the cursor sits on a keygroup, which reads as the pane
        # ignoring the selection.
        rows = self._program_keygroups
        one = self._samples_keygroup
        if self._samples_scope == "keygroup" and one is not None:
            rows = rows[one : one + 1] if one < len(rows) else []

        used: List[str] = []
        for row in rows:
            for name in row.get("samples", ()):
                if name not in used:
                    used.append(name)

        missing = [n for n in used if n not in resident]
        present = [n for n in used if n in resident]
        for name in missing:
            table.add_row(name, "MISSING")
        for name in present:
            table.add_row(name, "ok")

        title = self.query_one("#progsamples-title", Static)
        hint = "  [dim]([b]a[/b] to change scope)[/dim]"
        what = (
            f"Samples used — keygroup {one}"
            if self._samples_scope == "keygroup" and one is not None
            else "Samples used"
        )
        if missing:
            title.update(f"{what} — {len(missing)} MISSING of {len(used)}{hint}")
        else:
            title.update(f"{what} — {len(used)}{hint}")

    def _show_params(
        self, region: str, values: Dict[str, object], index: int = 0, keygroup: int = 0
    ) -> None:
        self._param_values = values
        self._param_context = (region, index, keygroup)
        table = self.query_one("#parameters", DataTable)
        # Keep the cursor on the same PARAMETER across a rebuild. clear()
        # resets it to row 0, and this runs after every write -- so an edit
        # bounced the cursor onto PRIDENT, a read-only block address, and a
        # held nudge stepped its field once and then refused for as long as
        # the key was down. Remembered by NAME, since the row set changes
        # with the region -- and read off the OLD rows first: reading the new
        # ones at the old cursor names an unrelated parameter that happens
        # to sit at that row in the new region.
        was_on = None
        old_rows = self._param_rows
        if 0 <= table.cursor_row < len(old_rows):
            was_on = old_rows[table.cursor_row].name
        self._param_rows = p.region_params(region)
        table.clear()
        for param in self._param_rows:
            table.add_row(
                str(param.offset),
                param.name,
                p.describe_value(param, values.get(param.name)),
                _gloss(param),
            )
        if was_on is not None:
            for row, param in enumerate(self._param_rows):
                if param.name == was_on:
                    table.move_cursor(row=row)
                    break

    # -- actions ------------------------------------------------------------

    def action_refresh(self) -> None:
        """Re-read what is on screen. `r`, everywhere.

        The reason to press it is the same in every window -- something
        changed on the machine and the screen is now stale -- so which read
        that means depends on what is showing, not on which key was pressed.

        The disk joins in only once `d` has read it. It is 7 round trips for
        a full disk and a machine with none attached fails the read, so
        paying that on every refresh -- including the one at startup -- would
        make the common case worse to spare one keypress in the other. Once
        the pane is showing something, a refresh that leaves it stale is the
        surprising behaviour instead, which is how this got noticed.
        """
        if isinstance(self.screen, SourceScreen):
            # The SCSI/LOAD dialog: its own source rows and volume listing,
            # not the catalog behind it.
            self.notify_status("reading the load source...")
            self._refresh_source_worker()
            return
        self.notify_status("reading catalog...")
        self._load_catalog()
        # The catalog is programs and samples. The multi is a separate read
        # and was left showing whatever it had when the pane opened, so `r`
        # did not refresh the content of the window it was pressed in.
        if self._multi_showing:
            self._refresh_multi()
        if self._disk_read:
            self._read_disk_worker()
        self.refresh_memory()

    def _refresh_multi(self) -> None:
        """Re-read the multi in place, keeping the cursor where it was.

        Not a reopen: `_show_multi_pane` would jump back to the file header
        and lose the part being looked at, which is the opposite of what a
        refresh is for.
        """
        table = self.query_one("#multi-parts", DataTable)
        row = min(table.cursor_row, _MULTI_PARTS)
        self._fill_multi_list()
        self.scan_multi_parts()
        table.move_cursor(row=row)
        self._load_multi_row(row)

    def action_disk(self) -> None:
        """Show the disk browser, or close it. Reads the volume list on open.

        Deliberately not part of the startup catalog. It is 7 round trips and
        about 1.2 s for a full disk, and a machine with no disk attached would
        make that a failure on every launch rather than on request.

        A TOGGLE, not a one-way door: this was `_show_disk_pane(True)` and the
        only way out was Escape, whose binding is `show=False` -- so nothing
        on screen said it closed the pane, and the key that opened it did
        nothing when pressed again. `M` has always been a toggle; this now is
        too, and the two read the same way.
        """
        if self._disk_showing:
            self._show_disk_pane(False)
            self.notify_status("")
            return
        self._open_disk()

    def _open_disk(self) -> None:
        """Show the disk browser and read it. NOT a toggle.

        Kept separate from `action_disk` because two workers end by
        re-reading the listing -- the partition stepper and a device/drive
        change -- and call this. Routing them through the toggle closed the
        pane they were supposed to update, which is how `]` came to leave
        the title reading HARD-:A.
        """
        self._show_disk_pane(True)
        self.notify_status("reading the disk…")
        self._read_disk_worker()

    @work(thread=True)
    def _read_disk_worker(self) -> None:
        try:
            with self._bridge_lock:
                source, source_error = None, None
                try:
                    source = self.bridge.load_source()
                except Exception as exc:
                    # Carried to the end rather than reported here: a status
                    # emitted mid-worker is overwritten by the completion
                    # message a moment later, so the user never sees it. An
                    # older machine may genuinely not answer, and silence
                    # would look like a device with no LOAD page.
                    source_error = str(exc)
                # Force the machine to look at the medium again before
                # listing it. It caches the directory across a card swap
                # (§112), and a stale listing is indistinguishable from a
                # fresh one -- right shape, right counts, wrong disc.
                try:
                    self.bridge.refresh_media()
                except Exception:
                    pass  # older machine, or no disk: fall through
                volumes = self.bridge.volume_list()
                try:
                    entries = self.bridge.hd_directory(1)
                except Exception:
                    # A machine with no volume loaded answers with empty
                    # records rather than an error, but an older one might
                    # not implement RHDDIR at all -- the volumes are still
                    # worth showing.
                    entries = []
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"disk: {exc}")
            return
        # A load -- from `l`, or from the front panel while this was open --
        # changes what is resident, and the machine announces nothing. Jan hit
        # exactly this: loaded a volume, and the program list still showed the
        # seven from before. Two extra requests, taken whenever the user is
        # already doing disk work, which is when a load is likely to have
        # happened.
        try:
            with self._bridge_lock:
                programs = self.bridge.program_list()
                samples = self.bridge.sample_list()
                try:
                    status = self.bridge.status()
                except Exception:
                    status = None
        except Exception:
            programs = samples = None
            status = None
        self.call_from_thread(self._show_volumes, volumes, entries, source, source_error, status)
        if programs is not None:
            self.call_from_thread(self._refresh_catalog_lists, programs, samples)

    def _refresh_catalog_lists(self, programs, samples) -> None:
        """Re-fill the program list if it has gone stale under us."""
        if programs == self._programs and samples == self._samples:
            return
        previous = len(self._programs)
        self._programs, self._samples = list(programs), list(samples)
        table = self.query_one("#programs", DataTable)
        selected = self._selected_program()
        if selected is None:
            selected = 0
        if self._programs:
            selected = min(selected, len(self._programs) - 1)
        self._refilling = True
        try:
            table.clear()
            order = self._program_display_order(len(self._programs))
            self._program_order = order
            for index in order:
                table.add_row(str(index), "", self._programs[index], "", "")
            if self._programs:
                for at in range(table.row_count):
                    if str(table.get_row_at(at)[0]).strip() == str(selected):
                        table.move_cursor(row=at)
                        break
        finally:
            self._refilling = False
        self.notify_status(
            f"catalog changed while you were away: {previous} → "
            f"{len(self._programs)} program(s), {len(self._samples)} sample(s)"
        )
        if not self._programs:
            return
        # The list changed under us -- from the front panel, or a load -- so
        # the derived panes may describe a program that moved or is gone.
        # RowHighlighted is suppressed during the refill above, so reload the
        # selected program explicitly rather than leaving stale panes up.
        region, index, keygroup = self._param_context
        self._load_program(selected, restore=(region, index, keygroup))

    @staticmethod
    def _describe_source(source) -> str:
        """The LOAD source line: HARD-:C vol 000 (SCSI 3).

        The volume is 0-BASED here, matching the list beside it (`v0` ...
        `v11`) and the register. §96 recorded the panel saying "at 005"
        while a volume was being stepped, and that reading is 1-based --
        but it is the transient step text, not the LOAD page, which carries
        the volume's NAME and no number. So there is no panel number for
        this line to agree with, and two 0-based numbers on one screen that
        disagree about the same volume is the worse defect: the list's
        index is the one a person picks from.

        The volume went missing from this line for an hour on the way: the
        key really was absent from `load_source()`, because the register had
        been found and misnamed rather than not found.
        """
        if not source:
            return ""
        device = {0: "FLOPPY", 1: "HARD", 2: "FLASH"}.get(
            source.get("device_type"), f"DEV{source.get('device_type')}"
        )
        letter = chr(65 + source.get("partition", 0))
        volume = source.get("volume")
        shown = f" vol {volume:03d}" if volume is not None else ""
        return f"{device}-:{letter}{shown}  (SCSI {source.get('scsi_drive_id')})"

    def action_partition_prev(self) -> None:
        self._step_partition(-1)

    def action_partition_next(self) -> None:
        self._step_partition(+1)

    def _step_partition(self, delta: int) -> None:
        """Move the LOAD selection. This WRITES, so the gate applies.

        It loads nothing -- the protocol cannot -- but it does change what the
        machine has selected, and the front panel follows. Anything that
        changes the device belongs behind the same gate as an edit.
        """
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        self._step_partition_worker(delta)

    @work(thread=True)
    def _step_partition_worker(self, delta: int) -> None:
        try:
            with self._bridge_lock:
                current = self.bridge.load_source()["partition"]
                self.bridge.select_partition(max(0, min(7, current + delta)))
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"partition: {exc}")
            return
        self.call_from_thread(self._open_disk)

    def action_integrity(self) -> None:
        """Which zones name a sample the machine does not hold.

        These are the silent ones. A load that overran memory leaves the
        programs resident and selectable, and nothing on the machine says
        which of them lost their samples (§73) -- this is the only place
        that information exists.
        """
        self.notify_status("walking every keygroup…")
        self._audit_worker(None)

    def action_usage(self) -> None:
        """Every zone naming the selected sample, across all programs.

        The name comes from the row, not from indexing the global sample
        list. That list and this pane were the same thing until the pane
        became program-centric; indexing one by the other's cursor now picks
        a different sample entirely, and would do it silently.
        """
        table = self.query_one("#samples", DataTable)
        row = table.cursor_row
        if row is None or row >= table.row_count:
            self.notify_status("select a sample first")
            return
        name = str(table.get_row_at(row)[0]).strip()
        self.notify_status(f"looking for uses of {name!r}…")
        self._audit_worker(name)

    @work(thread=True)
    def _audit_worker(self, sample: Optional[str]) -> None:
        from s3k import analysis

        try:
            with self._bridge_lock:
                audit = analysis.collect(self.bridge)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"audit: {exc}")
            return
        self.call_from_thread(self._show_audit, audit, sample)

    def _show_audit(self, audit, sample: Optional[str]) -> None:
        from s3k import analysis

        if sample is not None:
            where = audit.usage(sample)
            body = (
                "\n".join(
                    f"  program {r.program} ({r.program_name})  "
                    f"keygroup {r.keygroup}  zone {r.zone}"
                    for r in where[:24]
                )
                or "  nothing uses it"
            )
            extra = f"\n  … and {len(where) - 24} more" if len(where) > 24 else ""
            self.push_screen(
                ReportScreen(f"Uses of [b]{sample}[/b]", body + extra, f"{len(where)} zone(s)")
            )
            return

        dangling = audit.dangling()
        if dangling:
            lines = []
            for program, refs in audit.programs_playing_silence().items():
                names = sorted({r.sample for r in refs})
                lines.append(
                    f"  program {program} ({refs[0].program_name}): {len(refs)} silent zone(s)"
                )
                lines.append(
                    f"      naming {', '.join(names[:4])}" + (" …" if len(names) > 4 else "")
                )
            body = "\n".join(lines)
        else:
            body = "  Every zone names a sample the machine holds."
        self.push_screen(ReportScreen("Integrity", body, audit.summary()))

    def action_source(self) -> None:
        """Show the load source and let it be changed."""
        # Checked BEFORE the dialog opens, matching action_load_volume. The
        # old order pushed the screen, took a keypress, closed, and then
        # reported the refusal in the status line -- which reads as "pressing
        # any button just returns without changing anything", because that is
        # exactly what it looks like.
        if not self.allow_write:
            self.notify_status(
                "write gate is locked — press w to arm it before changing the load source",
                refused=True,
            )
            return
        self.notify_status("reading the load source…")
        self._open_source()

    @work(thread=True)
    def _open_source(self) -> None:
        # Same reason as _open_menu: a bridge read on the UI thread stalls
        # the app behind any worker holding the lock, and reads as a dead key.
        try:
            with self._bridge_lock:
                source = self.bridge.load_source()
        except Exception as exc:
            self.call_from_thread(
                self.notify_status, f"load source unavailable: {exc}", refused=True
            )
            return
        self.call_from_thread(self._show_source, source)

    def _show_source(self, source) -> None:
        self.notify_status("")
        self._source_volumes_worker()

        def closed(_result) -> None:
            # One disk re-read when the dialog closes, not one per keypress.
            # Each is seven round trips, and a user setting a drive and a
            # partition would otherwise pay for both before seeing either.
            #
            # `_open_disk`, NOT `action_disk`: the latter is a toggle, so
            # closing the dialog after changing anything closed the disk
            # browser the change was made to look at.
            if getattr(self, "_source_dirty", False):
                self._source_dirty = False
                self._open_disk()

        self.push_screen(SourceScreen(source, self.bridge.DEVICE_TYPES), closed)

    @work(thread=True)
    def _refresh_source_worker(self) -> None:
        """Re-read the load source and its volumes for an open dialog."""
        try:
            with self._bridge_lock:
                source = self.bridge.load_source()
                volumes = self.bridge.volume_list()
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"refresh: {exc}", refused=True)
            return
        self.call_from_thread(self._refresh_source_dialog, source, volumes)

    @work(thread=True)
    def _source_volumes_worker(self) -> None:
        """Fill the dialog's listing when it opens, not only after a change."""
        try:
            with self._bridge_lock:
                volumes = self.bridge.volume_list()
        except Exception:
            volumes = None
        self.call_from_thread(self._fill_source_volumes, volumes)

    def _fill_source_volumes(self, volumes) -> None:
        screen = self.screen_stack[-1] if self.screen_stack else None
        if isinstance(screen, SourceScreen):
            screen.update_volumes(volumes)

    def apply_source_change(self, what: str, value: int) -> None:
        """Apply one change from the open SCSI dialog.

        The dialog stays up, so this writes and then refreshes its rows from
        what the machine reports -- not from what was asked for. Three of
        these registers acknowledge an error and perform the write anyway,
        and one acknowledges OK and ignores it (§76), so the display has to
        follow the read-back.
        """
        self._source_dirty = True
        self._source_change_worker(what, value)

    @work(thread=True)
    def _source_change_worker(self, what: str, value: int) -> None:
        try:
            with self._bridge_lock:
                if what == "drive":
                    source = self.bridge.select_drive(value)
                elif what == "device":
                    source = self.bridge.select_device(value)
                else:
                    current = self.bridge.load_source()["partition"]
                    source = self.bridge.select_partition(max(0, min(7, current + value)))
            volumes = self._volumes_after_a_source_change()
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"{what}: {exc}", refused=True)
            return
        self.call_from_thread(self._refresh_source_dialog, source, volumes)

    #: Backoff for a volume list that does not answer at once. Nothing is
    #: waited BEFORE the first attempt: the common case answers immediately,
    #: and a delay on every keypress would be a tax paid by everyone to cover
    #: the slow case.
    SOURCE_RETRY = 0.8
    SOURCE_TRIES = 5

    def _volumes_after_a_source_change(self):
        """Re-read the volume list, retrying only if it does not answer.

        Changing the drive sends the machine off to read different media,
        which is mechanical -- selecting a drive after a CD was observed
        timing out for several seconds. One immediate read is therefore not
        always enough, and the original code did exactly one.

        Returning None means "could not be read", which the dialog says out
        loud. That is the honest answer; showing the previous drive's list
        would be worse than either.
        """
        import time

        for attempt in range(self.SOURCE_TRIES):
            try:
                with self._bridge_lock:
                    return self.bridge.volume_list()
            except Exception:
                if attempt + 1 == self.SOURCE_TRIES:
                    return None
                # No explicit drain: send_and_receive already drains before
                # sending, and reaching into the transport's private methods
                # from here breaks the demo bridge, which duck-types only the
                # surface the app is supposed to use.
                time.sleep(self.SOURCE_RETRY)
        return None

    def _refresh_source_dialog(self, source, volumes=None) -> None:
        screen = self.screen_stack[-1] if self.screen_stack else None
        if isinstance(screen, SourceScreen):
            screen.update_source(source)
            screen.update_volumes(volumes)
        part = source.get("partition")
        self.notify_status(
            f"source: SCSI {source.get('scsi_drive_id')}, "
            f"{self.bridge.DEVICE_TYPES.get(source.get('device_type'), '?')}, "
            f"partition {chr(65 + part) if isinstance(part, int) else '?'}"
        )

    @work(thread=True)
    def _select_source_worker(self, what: str, value: int) -> None:
        try:
            with self._bridge_lock:
                if what == "drive":
                    source = self.bridge.select_drive(value)
                else:
                    source = self.bridge.select_device(value)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"{what}: {exc}")
            return
        got = source.get("scsi_drive_id" if what == "drive" else "device_type")
        if got != value:
            # the machine is the authority, not the acknowledgement -- writing
            # byte[4] is acked and ignored, and writing mode 0 errors and works
            self.call_from_thread(
                self.notify_status, f"{what}: asked for {value}, machine reads {got}"
            )
            return
        self.call_from_thread(self._open_disk)

    def action_boards(self) -> None:
        """Declare which expansion boards this machine has. Saved to config.

        Upper-case B deliberately: this changes what the editor will let you
        touch, and a mistyped lower-case key should not silently unfence
        fields that have crashed a sampler.
        """
        from s3k import bridge as bridge_mod

        def chosen(fitted) -> None:
            if fitted is None:
                return
            self.bridge.boards = {b.upper() for b in fitted}
            shown = ", ".join(sorted(fitted)) or "none"
            if self._config_path is None:
                self.notify_status(f"boards fitted: {shown} — this session only")
                return
            try:
                bridge_mod.save_boards(fitted, self._config_path)
            except Exception as exc:
                self.notify_status(f"boards: {shown}, but not saved ({exc})")
                return
            self.notify_status(f"boards fitted: {shown} — saved")

        self.push_screen(BoardsScreen(getattr(self.bridge, "boards", set())), chosen)

    def action_help(self) -> None:
        """Show this screen.

        Added with the family's shared `? help` key, which s3ked did not
        have. The key itself is the reason: a user who learns `? help` in
        any other tool of this family should not find it absent here, and the
        spec's editor tier lists it.

        The body is assembled from BINDINGS rather than written out, for the
        same reason the legend is: a hand-written key list is a second list to
        keep in step with the first, and it drifts. Anything that is not a
        keystroke -- what the panes are, when writes are refused -- is prose
        underneath, because prose is what it is.
        """
        rows = [
            f"{_key_text(binding)}  {binding.description}"
            for binding in self.BINDINGS
            if isinstance(binding, Binding) and binding.show
        ]
        body = "\n".join(rows)
        self.push_screen(
            ReportScreen(
                "s3ked keys",
                body,
                f"{len(rows)} keys; z/Z undo, h history, w the write gate",
            )
        )

    def action_menu(self) -> None:
        """Move the machine to another main-menu page."""
        # Checked BEFORE the dialog opens, matching action_load_volume. The
        # old order pushed the screen, took a keypress, closed, and then
        # reported the refusal in the status line -- which reads as "pressing
        # any button just returns without changing anything", because that is
        # exactly what it looks like.
        if not self.allow_write:
            self.notify_status(
                "write gate is locked — press w to arm it before changing the main menu",
                refused=True,
            )
            return
        self.notify_status("reading the current page…")
        self._open_menu()

    @work(thread=True)
    def _open_menu(self) -> None:
        # In a worker, not inline. Reading the page is a MIDI round trip, and
        # taking the bridge lock on the UI thread blocks the whole app for as
        # long as any background worker holds it -- which looks exactly like
        # the key doing nothing. Reported twice as "g Main Menu does nothing";
        # the first fix moved the write-gate check earlier and left this.
        try:
            with self._bridge_lock:
                current = self.bridge.mode()
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"main menu unavailable: {exc}", refused=True)
            return
        self.call_from_thread(self._show_menu, current)

    def _show_menu(self, current: int) -> None:
        self.notify_status("")
        self.push_screen(MenuScreen(current, self.bridge.MODES))

    def apply_menu_change(self, value: int) -> None:
        """Apply one page change from the open Main menu dialog.

        The dialog stays up. It used to dismiss on the first key that
        matched, so choosing the wrong page meant pressing `g` again to get
        back -- reported in live use, and the same complaint the SCSI
        screen drew before it was changed the same way. Esc is now the only
        way out of either.
        """
        self._select_mode_worker(value)

    @work(thread=True)
    def _select_mode_worker(self, value: int) -> None:
        try:
            with self._bridge_lock:
                got = self.bridge.select_mode(value)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"main menu: {exc}")
            return
        name = self.bridge.MODES.get(got, str(got))
        self.call_from_thread(
            self.notify_status,
            f"main menu: {name}"
            if got == value
            else f"main menu: asked for {value}, machine shows {name}",
        )
        # The dialog is still up, so it repaints from the read-back.
        self.call_from_thread(self._refresh_menu_screen, got)

    def _refresh_menu_screen(self, current: int) -> None:
        screen = self.screen_stack[-1] if self.screen_stack else None
        if isinstance(screen, MenuScreen):
            screen.show_current(current)

    def _show_disk_pane(self, showing: bool) -> None:
        """Swap the right column between Parameters and the disk browser."""
        self._disk_showing = showing
        for widget_id in ("param-title", "parameters"):
            self.query_one(f"#{widget_id}").display = not showing
        for widget_id in ("disk-title", "volumes"):
            self.query_one(f"#{widget_id}").display = showing
        if showing:
            self.query_one("#volumes", DataTable).focus()
        else:
            self.query_one("#parameters", DataTable).focus()
        self._refresh_key_hints()

    def action_close_disk(self) -> None:
        # Esc means "back one step", and inside the parameter table that step
        # is the list you came from -- not closing the disk browser, which is
        # not even on screen then.
        if self._in_params() and not self._disk_showing:
            self.action_leave_params()
            return
        if self._disk_showing:
            self._show_disk_pane(False)
            self.notify_status("")

    # -- moving between the panes -------------------------------------------

    def _focused_id(self) -> Optional[str]:
        return self.focused.id if self.focused is not None else None

    def _tab_order(self) -> Tuple[str, ...]:
        """What `Tab` cycles.

        With the multi up there is only one source pane, so cycling the
        source panes moved focus to the table it was already on and Tab
        looked broken. The two panes actually on screen are the part list and
        the parameters, so those are what it moves between.
        """
        if self._multi_showing:
            return ("multi-parts", "parameters")
        return self._SOURCE_PANES

    def _source_panes(self) -> Tuple[str, ...]:
        """Which left-column tables `Tab` cycles and `left` returns to.

        The multi replaces the program panes rather than joining them, so
        while it is up it is the only source there is.
        """
        return self._MULTI_PANES if self._multi_showing else self._SOURCE_PANES

    def _in_params(self) -> bool:
        return self._focused_id() == "parameters"

    def action_next_pane(self) -> None:
        """Tab: the next SOURCE pane, wrapping.

        Falls back to plain focus movement whenever the main screen is not
        the one in front, so dialogs keep tabbing between their own widgets.
        """
        if len(self.screen_stack) > 1 or self._disk_showing:
            self.screen.focus_next()
            return
        here = self._focused_id()
        order = self._tab_order()
        step = (order.index(here) + 1) % len(order) if here in order else 0
        self.query_one(f"#{order[step]}", DataTable).focus()

    def action_enter_params(self) -> None:
        """`right`: drop into the parameter table for the focused pane.

        Repoints the pane from the focused source first. Tabbing already does
        that, but arriving from a pane whose answer never landed -- a refresh
        that failed, a program with no keygroups -- would otherwise put the
        cursor in a table showing something else entirely.
        """
        here = self._focused_id()
        if here not in self._source_panes() or self._disk_showing:
            # Not a source pane: leave the key doing what the widget does.
            scroll = getattr(self.focused, "action_scroll_right", None)
            if scroll is not None:
                scroll()
            return
        table = self.query_one(f"#{here}", DataTable)
        row = table.cursor_row
        # Dispatch on the pane, with NO default. This was an `else:` meaning
        # "program", so `right` from the multi list read a PROGRAM at the
        # part's row number and put it in the pane -- the same shape as the
        # restore path that relabelled instead of restoring. A fallback that
        # guesses a region is worse than one that does nothing, because
        # nothing is visible and a wrong region is not.
        loader = {
            "keygroups": self._load_keygroup,
            "samples": self._load_sample_row,
            "multi-parts": self._load_multi_row,
            "programs": self._load_program,
        }.get(here)
        if loader is None:
            return
        loader(row)
        self._param_origin = here
        self.query_one("#parameters", DataTable).focus()

    def action_leave_params(self) -> None:
        """`left` (and Esc): back to the list the parameters came from."""
        if not self._in_params() or self._disk_showing:
            scroll = getattr(self.focused, "action_scroll_left", None)
            if scroll is not None:
                scroll()
            return
        origin = self._param_origin
        if origin not in self._source_panes():
            origin = self._source_panes()[0]
        self.query_one(f"#{origin}", DataTable).focus()

    #: Extra hints for the disk browser -- keys whose meaning is specific to
    #: it, or which have no app-level binding to describe them.
    _DISK_HINTS = ("esc back", "enter select volume")

    def _refresh_key_hints(self) -> None:
        """The legend, ADDING to the bindings rather than replacing them.

        This used to swap in a hardcoded list of eight strings while the disk
        browser was open, which silently dropped thirteen keys that still
        worked -- `m` for the Master screen among them, reported from live
        use as "master is missing in the menu list". Two copies of a list is
        the shape; the copy without a compiler behind it is the one that
        rots.
        """
        blocks = legend_blocks(self.BINDINGS)
        if self._disk_showing:
            blocks = list(self._DISK_HINTS) + blocks
        try:
            self.query_one("#keyhints", KeyHints).set_blocks(blocks)
        except Exception:
            pass

    def action_load_volume(self) -> None:
        """Load the selected volume into the machine. **This writes.**

        The trigger is the panel's LOAD softkey and only that one, and it
        APPENDS. The panel's other softkey, CLR, has no remote equivalent --
        the trigger register acts on the value 1 and stores every other value
        without doing anything (§74) -- so "clear first" here is not CLR; it
        is deleting what is resident and then loading, which is why it goes
        through the same arm-then-fire confirmation the Master screen uses.

        Not the Master screen's arm-then-fire: it adds, and what it adds can
        be deleted again. But it moves megabytes, takes seconds to minutes,
        and fails messily when the volume is larger than free memory -- so it
        confirms, and the confirmation shows whether it fits, which is the one
        thing the machine will not tell you until it has already half-loaded.
        """
        # `l` from the main view opens the browser rather than firing
        # anything: choosing WHAT to load is the first half of loading, and
        # it needs the listing in front of you. `l` again, from inside,
        # is the one that starts a load.
        if not self._disk_showing:
            self.action_disk()
            return
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        if not self._disk_entries:
            self.notify_status("nothing read yet — press d")
            return

        self._open_load_options()

    @work(thread=True)
    def _open_load_options(self) -> None:
        # Read the panel's load type fresh rather than caching it: it is a
        # front-panel setting and the person may have changed it since the
        # disk was read. One round trip, ~10 ms.
        try:
            with self._bridge_lock:
                current = self.bridge.load_type()
        except Exception:
            current = None
        self.call_from_thread(self._show_load_options, current)

    def _show_load_options(self, current_type) -> None:
        def chosen(options) -> None:
            if options is None:
                return
            self._confirm_load(*options)

        item, label = self._selected_disk_item()
        # A row is selected, so default to loading just that -- which is why
        # somebody navigated to it. The whole-volume types are one `t` away.
        if item is not None and current_type not in LoadOptionsScreen.CURSOR_TYPES:
            current_type = 4 if label.startswith("prog") else 5
        self.push_screen(
            LoadOptionsScreen(
                resident_programs=len(self._programs),
                load_type=current_type,
                item=item,
                item_label=label,
            ),
            chosen,
        )

    def _selected_disk_item(self):
        """Which directory entry the Disk pane is sitting on, if any.

        Returns ``(index, label)`` -- the index is `hd_directory`'s and is
        what `word[7]` takes (§97). A volume row or the divider is not an
        item and gives ``(None, "")``.
        """
        try:
            table = self.query_one("#volumes", DataTable)
            row = table.get_row_at(table.cursor_row)
        except Exception:
            return None, ""
        kind, name = str(row[0]), str(row[1])
        if kind not in ("prog", "samp"):
            return None, ""
        # The pane lists volumes first, then a divider, then the entries in
        # order -- so the entry's position among the entry rows is its
        # directory index.
        seen = 0
        for at in range(table.cursor_row):
            try:
                if str(table.get_row_at(at)[0]) in ("prog", "samp"):
                    seen += 1
            except Exception:
                break
        return seen, f"{kind} {name}"

    def _confirm_load(
        self, clear_first: bool, renumber: bool, load_type: int = 1, item: Optional[int] = None
    ) -> None:
        """Show what the load costs, then fire it.

        The budget depends on the answer to the first question. Adding is
        measured against what is free right now, because the load appends
        (§73). Clearing first frees everything held, so the budget is the
        machine's whole memory -- measuring a clear-then-load against current
        free would refuse loads that would comfortably fit.
        """
        if item is not None and item < len(self._disk_entries):
            # One item, so the budget is that item and not the volume.
            wanted = [self._disk_entries[item]]
        else:
            wanted = self._disk_entries

        def words(entry) -> int:
            """Memory the entry itself takes, in 16-bit words.

            A sample's audio for a sample. A program's own file -- header and
            keygroups -- for a program, which is a kilobyte and not zero.
            """
            if getattr(entry, "is_sample", False):
                return entry.audio_words
            return entry.size_bytes // 2

        # A program's samples are SEPARATE directory entries, and the file
        # that names them is on the disc. The specification is explicit that
        # there is no remote access to disk files, so the sample list cannot
        # be read before the load. Summing the program's own zero audio words
        # is what printed "0.00 MB?" and told the user nothing.
        single_program = (
            item is not None
            and 0 <= item < len(self._disk_entries)
            and self._disk_entries[item].is_program
        )
        unknown = single_program and load_type in (4, 7)  # these bring samples

        needed = None if unknown else sum(words(e) for e in wanted)
        mb = lambda w: _fmt_bytes(w * 2)  # words -> bytes, KB when small
        budget = self._total_words if clear_first else self._words_free
        # Unknown is neither "fits" nor "does not fit": treating it as fits
        # suppressed the over-budget warning whenever the status read had
        # failed, and claiming it does not fit would refuse loads blindly.
        fits = None if (budget is None or needed is None) else needed <= budget

        type_name = m.LOAD_TYPES.get(load_type, load_type)
        if unknown:
            headline = (
                f"{type_name}: {len(wanted)} item(s), size unknown — the "
                f"samples it names are on the disc and cannot be counted "
                f"before loading"
            )
        elif fits is not False:
            headline = f"{type_name}: {len(wanted)} item(s), {mb(needed)}?"
        else:
            headline = f"{type_name}: {len(wanted)} item(s), {mb(needed)} — THIS DOES NOT FIT"
        detail = ""
        if unknown:
            detail += (
                "\n\nA program's samples are separate directory entries, and "
                "the list that names them is inside the program file on the "
                "disc. There is no way to read that before loading, so the "
                "space cannot be checked in advance. Loading the program "
                "alone (Cursor Item only) is the way to see what it needs. "
                "If the machine stops with INSUFFICIENT WAVEFORM MEMORY, the "
                "samples that did not arrive are marked MISSING in the "
                "samples pane and counted in the Programs title."
            )
        if budget is None:
            detail += (
                "\n\nMemory size unknown — the machine could not be "
                "asked, so this load cannot be checked in advance."
            )
        if clear_first:
            detail += (
                "\n\nEVERY resident program and sample is deleted first. "
                "There is no undo, and this is not the panel's CLR — it is "
                "a delete, so one program will survive it."
            )
            if budget is not None:
                detail += f"\n\ntotal memory: {mb(budget)}"
        elif budget is not None:
            detail += f"\n\nfree memory: {mb(budget)}"
        if renumber:
            detail += (
                "\n\nAfterwards every program is renumbered in list "
                "order, so nothing shares a MIDI program number."
            )
        if load_type not in (0, 1) and item is None and fits is not False:
            detail += (
                "\n\nThe size above is the whole volume; this type "
                "loads part of it, so it will use less."
            )
        if fits is False:
            detail += (
                "\n\nThe machine will load what it can and stop with "
                "'insufficient waveform memory'. Programs whose samples "
                "did not arrive play silence."
            )

        def go(confirmed) -> None:
            if confirmed:
                self._load_worker(
                    clear_first=clear_first, renumber=renumber, load_type=load_type, item=item
                )

        self.push_screen(ConfirmScreen(headline + detail), go)

    #: What the leftover program is renamed to between a clear and the load
    #: that follows, so it can be found and deleted afterwards. Uppercase,
    #: twelve characters or fewer, and only characters the Akai charset can
    #: store -- `encode_name` refuses anything else rather than substituting.
    CLEARED_MARKER = "ZZ CLEARED"

    #: How long to keep trying to remove the marked leftover after the load
    #: dialog closes. The dialog is a person saying "it looks finished", which
    #: is not the same as finished -- and while the leftover is the only
    #: program the machine ACCEPTS the delete and ignores it.
    #:
    #: Three minutes, not twelve seconds. The first version allowed 8 tries at
    #: 1.5 s, a figure taken from a demo where loads are instant; against a
    #: real machine the load had not arrived and the cleanup gave up, leaving
    #: exactly the leftover it exists to remove. A load moves megabytes off
    #: mechanical media and there is no completion signal to wait on (§71), so
    #: the only honest bound is one longer than a load plausibly takes.
    LEFTOVER_RETRY = 3.0
    LEFTOVER_TRIES = 60

    @work(thread=True)
    def _load_worker(
        self,
        *,
        clear_first: bool = False,
        renumber: bool = False,
        load_type: int = 1,
        item: Optional[int] = None,
    ) -> None:
        leftover = False
        try:
            with self._bridge_lock:
                if clear_first:
                    self.call_from_thread(self.notify_status, "clearing memory…")
                    self.bridge.clear_memory()
                    leftover = self._mark_the_leftover()
                # Snapshot the incumbents BEFORE the load. A load inserts in
                # program-number order rather than appending (§107), so
                # afterwards there is no way to tell arrivals from residents
                # by position -- the two volumes comb together.
                self._before_load = self.bridge.resident_pairs() if renumber else None
                self.bridge.trigger_load(load_type, item=item)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"load: {exc}")
            return
        self.call_from_thread(self._await_load, renumber, leftover)

    def _mark_the_leftover(self) -> bool:
        """Rename the program a clear could not delete, so it can be later.

        `clear_memory` empties everything except **the last program**: the
        machine acknowledges that delete and ignores it. So a clear-then-load
        always left the survivor behind, carrying `PRGNUM` 0, colliding with
        the first program loaded -- two programs on number 1, both sounding.
        Reported as "I always end up with 2x Program 1", and the panel's own
        CLR does not do it.

        The survivor is only undeletable **while it is the last one**. After
        the load it is not, so it can go then -- which needs it to be
        identifiable afterwards, and a name is the only handle this protocol
        offers. Renaming is safe: it is a byte write to `PRNAME`, and two
        programs may share a name without either being deleted (§13a). The
        whole-header writes that DO delete by name are not used here.

        Returns whether there is something to clean up.
        """
        names = self.bridge.program_list()
        if len(names) != 1:
            # Nothing survived, or something unexpected did. Renaming on a
            # guess would put a marker on a program somebody wanted.
            return False
        param = p.lookup(("program", "PRNAME"))
        self.bridge.set_parameter(param, 0, self.CLEARED_MARKER)
        return True

    def _await_load(self, renumber: bool = False, leftover: bool = False) -> None:
        """Wait for the person to say the load finished, then refresh.

        The alternative is polling, and a 58.7 MB load probed every eight
        seconds ran in stop-start bursts and ended sitting at BUSY until the
        machine was power cycled (§71). Whether the probing caused that is
        not established -- which is reason enough not to repeat it.

        The renumber has to happen here rather than in the load worker: it
        reads the program list, and the program list is not final until the
        load is. This dialog is the only signal that it is.
        """

        def done(_result) -> None:
            if leftover:
                self.notify_status("removing what the clear could not…")
                self._remove_leftover_worker(renumber)
                return
            if renumber:
                self.notify_status("renumbering…")
                self._renumber_worker()
                return
            self.notify_status("re-reading after the load…")
            self._load_catalog()
            # NOT `refresh_memory`: §71 wedged a machine by probing around a
            # load, and this app's rule is that the trigger stops and the
            # person refreshes. The line says it is stale instead.
            self._mark_memory_stale()

        self.push_screen(LoadingScreen(leftover=leftover), done)

    @work(thread=True)
    def _remove_leftover_worker(self, renumber: bool = False) -> None:
        """Delete the marked survivor, now that the load has made it deletable.

        Located by the marker rather than by index, because a load does not
        simply append -- an arriving program was observed being inserted
        mid-list (§100). An index taken before the load means nothing after.
        """
        import time

        removed, left, why = 0, None, None
        try:
            for attempt in range(self.LEFTOVER_TRIES):
                with self._bridge_lock:
                    names = [n.strip() for n in self.bridge.program_list()]
                marked = [i for i, n in enumerate(names) if n == self.CLEARED_MARKER]
                if not marked:
                    break  # already gone, or never marked
                if len(names) == 1:
                    # It is the ONLY program, so the machine will accept the
                    # delete and ignore it -- that is why clear_memory cannot
                    # empty memory in the first place. The load has not landed
                    # yet; waiting is the whole fix.
                    why = "the load had not arrived"
                    if attempt and not attempt % 5:
                        self.call_from_thread(
                            self.notify_status,
                            f"waiting for the load before removing "
                            f"{self.CLEARED_MARKER}… "
                            f"({int(attempt * self.LEFTOVER_RETRY)}s)",
                        )
                    time.sleep(self.LEFTOVER_RETRY)
                    continue
                with self._bridge_lock:
                    for index in reversed(marked):
                        self.bridge.delete_program(index)
                    # VERIFY. The device acknowledges a refused delete, so the
                    # ack proves nothing; only the list does.
                    after = [n.strip() for n in self.bridge.program_list()]
                if self.CLEARED_MARKER not in after:
                    removed, left = len(marked), len(after)
                    break
                why = "the delete was acknowledged and ignored"
                time.sleep(self.LEFTOVER_RETRY)
            else:
                with self._bridge_lock:
                    left = len(self.bridge.program_list())
        except Exception as exc:
            self.call_from_thread(
                self.notify_status, f"the cleared program could not be removed: {exc}", refused=True
            )
            self._load_catalog(announce=False)
            return
        if removed:
            message = f"cleared and loaded; {removed} leftover removed"
            self.call_from_thread(self.notify_status, f"{message} ({left} program(s))")
        else:
            # Never claim it went when it did not. It is still on the machine,
            # named, and it will collide on program number 1.
            self.call_from_thread(
                self.notify_status,
                f"{self.CLEARED_MARKER} is still resident"
                + (f" — {why}" if why else "")
                + "; delete it from the Master screen",
                refused=True,
            )
        if renumber:
            self._renumber_worker()
        else:
            self._load_catalog(announce=False)

    @work(thread=True)
    def _renumber_worker(self) -> None:
        before = getattr(self, "_before_load", None)
        try:
            with self._bridge_lock:
                if before:
                    result = self.bridge.renumber_after_load(before)
                    # A snapshot that no longer matches means the assumption
                    # behind it failed -- a program went missing, or the order
                    # moved. Numbering from it would be guesswork, so fall
                    # back to the whole-list renumber, which needs no
                    # assumption at all.
                    if result.get("unmatched"):
                        result = self.bridge.renumber_programs()
                        result["fell_back"] = True
                else:
                    result = self.bridge.renumber_programs()
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"renumber: {exc}")
            return
        finally:
            self._before_load = None
        message = f"renumbered {result['renumbered']} program(s)"
        if result.get("arrivals"):
            message += (
                f" — {result['arrivals']} newly loaded now "
                f"{result['incumbents'] + 1}"
                f"–{result['incumbents'] + result['arrivals']}"
            )
        if result.get("fell_back"):
            message += " (list changed under the snapshot; renumbered all)"
        if result.get("beyond_range"):
            message += f", {result['beyond_range']} past program 128 and left alone"
        self.call_from_thread(self.notify_status, message)
        self._load_catalog(announce=False)

    def action_save_volume(self) -> None:
        """Save what is in memory to the disc. **Writes to the medium.**

        Behind the write gate like every other operation that changes the
        device, and unlike a load it changes the *disc* rather than RAM --
        so the confirmation names the volume it is about to create or destroy
        rather than the memory it will use.
        """
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        self._open_save_options()

    @work(thread=True)
    def _open_save_options(self) -> None:
        # Read the destination fresh. It is the same selection the LOAD page
        # uses -- shared registers -- so the Disk pane's current volume is
        # where a rewrite would land, and the person may have moved it.
        volume = count = None
        vol_name = ""
        try:
            with self._bridge_lock:
                where = self.bridge.save_source()
                volume = where.get("volume")
                names = [str(v.name).rstrip() for v in self.bridge.volume_list()]
            count = len(names)
            if volume is not None and 0 <= volume < count:
                vol_name = names[volume]
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"save: cannot read the destination: {exc}")
            return
        self.call_from_thread(self._show_save_options, volume, count, vol_name)

    def _show_save_options(self, volume, count, vol_name) -> None:
        def chosen(options) -> None:
            if options is None:
                return
            self._confirm_save(*options)

        self.push_screen(
            SaveOptionsScreen(
                volume=volume,
                volume_count=count,
                volume_name=vol_name,
                resident_programs=len(self._programs),
                resident_samples=len(self._samples),
            ),
            chosen,
        )

    def _confirm_save(self, save_type: int, rewrite: bool, name: Optional[str]) -> None:
        """Say exactly what is about to be written, and over what."""
        type_name = m.LOAD_TYPES.get(save_type, save_type)
        counted = f"{len(self._programs)} program(s), {len(self._samples)} sample(s)"
        if rewrite:
            headline = f"REWRITE the selected volume with {type_name}?"
            detail = (
                f"\n\n{counted} in memory are written over a volume that "
                f"already exists. There is no undo.\n\n"
                "The machine also RESETS that volume's name to VOLUME nnn, "
                "even though the save may be a subset of what was there."
            )
        else:
            headline = f"Create a new volume — {type_name}?"
            detail = f"\n\n{counted} in memory are written to a new volume."
        if save_type == 0:
            detail += (
                "\n\nENTIRE VOLUME also writes the effects file, the "
                "multi file, the drum-input page and the take list."
            )
        elif save_type == 1:
            detail += (
                "\n\nALL PROGS+SAMPLES writes no effects file, no "
                "multi, no drum inputs and no take list. Only "
                "ENTIRE VOLUME does."
            )
        if name:
            detail += (
                f"\n\nThen renamed to {name!r} — a second operation, which can fail on its own."
            )

        def go(confirmed) -> None:
            if confirmed:
                self._save_worker(save_type=save_type, rewrite=rewrite, name=name)

        self.push_screen(ConfirmScreen(headline + detail), go)

    @work(thread=True)
    def _save_worker(self, *, save_type: int, rewrite: bool, name: Optional[str]) -> None:
        """Fire the save. **Does not poll while it works.**

        The machine stops acknowledging during a save, so a status read here
        would time out on a SUCCESSFUL write -- the bug this method exists on
        the far side of, and the same one that made `trigger_load` fail
        mid-load. The bridge reads the destination BEFORE firing and returns
        that; nothing is asked of the machine again until the disk is re-read.
        """
        self.call_from_thread(self.notify_status, "saving…")
        try:
            with self._bridge_lock:
                if rewrite:
                    where = self.bridge.save_to_selected_volume(save_type)
                else:
                    where = self.bridge.save_to_new_volume(save_type, name=name)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"save: {exc}")
            return
        if rewrite and name:
            # The settle pause stays, but OUTSIDE the lock: the machine needs
            # the quiet time, and nothing else may use the bridge while it is
            # saving anyway -- holding the lock across a multi-second sleep
            # would stall every other worker for no reason.
            time.sleep(getattr(self.bridge, "_SAVE_SETTLE", 3.0))
            try:
                with self._bridge_lock:
                    self.bridge.rename_volume(name)
            except Exception as exc:
                # The save itself already landed: this is a successful save
                # with a failed rename, not a failed save.
                self.call_from_thread(
                    self.notify_status,
                    f"saved, but the rename to {name!r} failed: {exc}; press d to re-read the disc",
                )
                return
            where["name"] = name
        told = name or where.get("name")
        self.call_from_thread(
            self.notify_status,
            f"saved — {m.LOAD_TYPES.get(save_type, save_type)}"
            + (f", named {told}" if told else "")
            + "; press d to re-read the disc",
        )

    def _show_volumes(self, volumes, entries, source=None, source_error=None, status=None) -> None:
        table = self.query_one("#volumes", DataTable)
        # Selecting a volume re-reads the disk, which rebuilds this table --
        # and a rebuilt DataTable puts its cursor back on row 0. So pressing
        # Enter on v4 selected v4 and then jumped the cursor to v0, which
        # reads as the selection having been undone. Remembered by LABEL
        # rather than by row number, because the directory below the divider
        # changes length with the volume -- and by NAME within a label,
        # because every directory row shares its label with the others
        # ("prog"/"samp"), so a label alone restores the first entry rather
        # than the selected one.
        was = None
        if table.row_count:
            try:
                current = table.get_row_at(table.cursor_row)
                was = (
                    str(current[0]),
                    str(current[1]) if len(current) > 1 else "",
                    table.cursor_row,
                )
            except Exception:
                was = None

        table.clear()
        selected = (source or {}).get("volume")
        for volume in volumes:
            # Which one the machine is actually pointing at. The title says
            # so too, but the mark is where the eye already is.
            here = " ◂" if volume.index == selected else ""
            table.add_row(f"v{volume.index}", f"{volume.name}{here}", "")
        # The rows below are a DIFFERENT list: the directory of whichever
        # volume the panel has selected, not more volumes. Concatenated with
        # no divider they read as volumes with odd numbering -- asked in live
        # use as "what are these entries below v8?".
        if entries:
            table.add_row("", "── in the selected volume ──", "")
        for entry in entries:
            kind = "prog" if getattr(entry, "is_program", False) else "samp"
            # A sample shows the memory it will take (its audio, not the
            # 150-byte file header); a program shows its own file, which is
            # header and keygroups. The samples a program NAMES are separate
            # rows -- and cannot be attributed to it before it is loaded,
            # because the reference list is inside the file on the disc.
            if getattr(entry, "is_sample", False):
                size = entry.audio_words * 2
            else:
                size = entry.size_bytes
            table.add_row(f"{kind}", entry.name, _fmt_bytes(size))

        if was is not None:
            label, name, at = was
            target = None
            # The exact position first: labels repeat across directory rows,
            # and even names need not be unique, so the row we were on is the
            # best answer when it still describes the same entry.
            if 0 <= at < table.row_count:
                try:
                    here = table.get_row_at(at)
                    if str(here[0]) == label and (len(here) < 2 or str(here[1]) == name):
                        target = at
                except Exception:
                    pass
            if target is None:
                for row in range(table.row_count):
                    try:
                        here = table.get_row_at(row)
                    except Exception:
                        break
                    if str(here[0]) == label and (len(here) < 2 or str(here[1]) == name):
                        target = row
                        break
            if target is None:
                for row in range(table.row_count):
                    try:
                        if str(table.get_row_at(row)[0]) == label:
                            target = row
                            break
                    except Exception:
                        break
            if target is not None:
                table.move_cursor(row=target)
        self._disk_entries = list(entries or [])
        self._disk_read = True
        # DeviceStatus calls it free_words. Asking for words_free got None
        # and fell through to a hardcoded 16 Mword machine, which is right
        # only for a fully expanded one -- so a 2 MB S3000XL was told
        # everything fit. Read in the worker above, under the bridge lock;
        # calling it here would issue MIDI from the UI thread.
        if status is not None:
            self._set_memory(status.free_words, status.max_words)
        else:
            self._set_memory(None, None)
        where = self._describe_source(source)
        loaded = f", {len(entries)} items" if entries else ""
        cost = ""
        if entries:
            words = sum(getattr(e, "audio_words", 0) for e in entries)
            if words:
                cost = f", {words * 2 / 1024 / 1024:.1f} MB"
        head = f"Disk — {where}" if where else "Disk"
        self.query_one("#disk-title", Static).update(
            f"{head} — {len(volumes)} vol{loaded}{cost}"
            if volumes or entries
            else f"{head} — empty"
        )
        note = f"  (load source unavailable: {source_error})" if source_error else ""
        # Neither of these may say a volume is a front-panel job: it stopped
        # being one in §96, and the first of them was still saying so a day
        # later, in the status line of the very screen that selects volumes.
        if entries:
            self.notify_status(
                f"{len(volumes)} volume(s); {len(entries)} item(s) in the "
                f"selected volume. Enter selects a volume; l loads; "
                f"[ and ] step the partition.{note}"
            )
        else:
            self.notify_status(
                f"{len(volumes)} volume(s), and the selected one reads as "
                f"empty. Enter on a volume row selects it.{note}"
            )

    def action_toggle_write(self) -> None:
        self.allow_write = not self.allow_write
        self._refresh_write_badge()
        self.notify_status(
            "write gate ARMED — edits will reach the device"
            if self.allow_write
            else "write gate locked"
        )

    def _selected_program(self) -> Optional[int]:
        """The real RPLIST index under the cursor.

        The pane is drawn in program-number order, so the row is NOT the
        index: `num` carries the index, and every write addresses by it.
        """
        table = self.query_one("#programs", DataTable)
        if not table.row_count or table.cursor_row >= table.row_count:
            return None
        try:
            return int(str(table.get_row_at(table.cursor_row)[0]).strip())
        except (ValueError, IndexError):
            return None

    def _program_display_order(self, count: int) -> List[int]:
        """RPLIST indices in the order the pane should draw them."""
        order = [i for i in self._program_order if i < count]
        seen = set(order)
        order.extend(i for i in range(count) if i not in seen)
        return order

    def _sort_programs_by_number(self) -> None:
        """Draw the Programs pane in program-number order.

        The machine's RPLIST stays in load order and does not re-sort a
        PRGNUM write (§92), so a renumber can leave the numbers ascending
        while the list is not. Sorting the display is the app's job; `num`
        keeps the real index, which is what addresses a program.
        """
        table = self.query_one("#programs", DataTable)
        rows = []
        for at in range(table.row_count):
            cells = [str(x) for x in table.get_row_at(at)]
            try:
                key = int(cells[1].strip().rstrip("!").strip())
            except (ValueError, IndexError):
                return  # not filled yet; the machine's order stands
            rows.append((key, cells))
        if [k for k, _cells in rows] == sorted(k for k, _cells in rows):
            return
        selected = self._selected_program()
        self._refilling = True
        try:
            table.clear()
            ordered = sorted(rows, key=lambda pair: pair[0])
            for _key, cells in ordered:
                table.add_row(*cells)
            self._program_order = [int(cells[0]) for _key, cells in ordered]
        finally:
            self._refilling = False
        if selected is not None:
            for at in range(table.row_count):
                if str(table.get_row_at(at)[0]).strip() == str(selected):
                    table.move_cursor(row=at)
                    break

    def _selected_param(self) -> Optional[p.Parameter]:
        table = self.query_one("#parameters", DataTable)
        if not table.row_count or table.cursor_row >= len(self._param_rows):
            return None
        return self._param_rows[table.cursor_row]

    def action_edit(self) -> None:
        param = self._selected_param()
        if param is None:
            self.notify_status("no parameter selected")
            return
        # A multi part's program name is not editable text. The field REPORTS
        # the assignment and does not control it -- writing a resident name
        # stores it byte-exact and leaves the part silent (§232/§233) -- so a
        # text prompt here would accept a name and change nothing. The route
        # that works is a program change on the part's own channel, and this
        # is the one place that can offer it: pick by name, send, re-read.
        if param.region == "multipart" and param.name == "PRNAME":
            self._pick_part_program()
            return
        if not param.writable:
            why = "read-only" if param.readonly else "an internal block address"
            self.notify_status(f"{param.name} is {why}", refused=True)
            return
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        current = self._param_values.get(param.name)
        # A field with named values is a CHOICE, not a number to translate.
        # The siblings all pick from a list for these, and it is the only
        # reading of `OUTPUT` that does not make the user hold `1-8` and
        # `0-7` in their head at once.
        if param.kind == "num" and param.values and len(param.values) > 1:
            self._pick_named_value(param, current)
            return

        def apply(value: Optional[str]) -> None:
            if value is not None:
                self._write_param(param, current, value)

        self.push_screen(EditValueScreen(param, current), apply)

    def _pick_named_value(self, param, current) -> None:
        """`e` on a field with named values: choose one, write it.

        The list is the parameter's own `values`, in value order, so the
        label is the machine's wording rather than the register's number.
        A current value outside the map (the register can hold one, §277)
        selects the first entry rather than inventing a position.
        """
        choices = sorted(param.values.items())
        labels = [name for _value, name in choices]
        try:
            here = [value for value, _name in choices].index(current)
        except ValueError:
            here = 0

        def chosen(index: Optional[int]) -> None:
            if index is None:
                return
            self._write_param(param, current, str(choices[index][0]))

        self.push_screen(_ChoiceScreen(f"{param.name} ({param.group})", labels, here), chosen)

    # -- choosing a multi part's program ------------------------------------

    def _pick_part_program(self) -> None:
        """`e` on a part's `PRNAME`: choose from the resident programs by name.

        **This sends a program change**, which is a write, so it asks the
        gate before opening a list that would otherwise refuse at the end.

        `PRNAME` itself is not written. §233 measured that writing it stores
        the name and leaves the part silent, so the name is a report of what
        the machine resolved, not a control. A list that appeared to set it
        would be the "accepts a value which has no effect" failure the
        field's `readonly` flag exists to prevent.
        """
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        names = [n.strip() for n in self._programs]
        if not names:
            self.notify_status("no resident programs to choose from", refused=True)
            return
        channel = self._param_values.get("PMCHAN")
        if not isinstance(channel, int):
            self.notify_status("this part has no channel to send on")
            return
        if channel == 256:  # stored 255; the header is in display space
            # OMNI answers on every channel, so there is no single one to
            # address. Picking one would be guessing which other part also
            # answers there; refuse and let the person choose.
            self.notify_status(
                "this part is OMNI — give it one channel before choosing a program",
                refused=True,
            )
            return
        # Display 1-16 -> wire 0-15. The panel clamps a stored value above
        # 15 to Ch 16, so 17..255 display clamps with it rather than being
        # sent as a status byte above 0xCF.
        wire = min(max(channel, 1), 16) - 1
        part = self._param_context[1]
        current = str(self._param_values.get("PRNAME", "") or "").strip()
        try:
            here = names.index(current)
        except ValueError:
            here = 0

        def chosen(index: Optional[int]) -> None:
            if index is None:
                return
            self._send_part_program(part, wire, index, names[index])

        self.push_screen(_ChoiceScreen(f"Program for part {part + 1}", names, here), chosen)

    def _send_part_program(self, part: int, channel: int, number: int, expected: str) -> None:
        self.notify_status(
            f"part {part + 1}: sending program change {number} on channel {channel + 1}…"
        )
        self._send_part_program_worker(part, channel, number, expected)

    @work(thread=True)
    def _send_part_program_worker(
        self, part: int, channel: int, number: int, expected: str
    ) -> None:
        try:
            with self._bridge_lock:
                self.bridge.send_program_change(channel, number)
                header = self.bridge.get_header("multipart", part)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"program change: {exc}", refused=True)
            return
        self.call_from_thread(self._after_part_program, part, header, expected)

    def _after_part_program(self, part: int, header, expected: str) -> None:
        """Show what the part reports now, and say whether it followed.

        This is the check §233 did not make. That disc proved *writing
        `PRNAME`* changes nothing; it did not prove a program change works.
        So the pick is reported as the machine's answer, not as the pick:
        if the name did not follow, the status says so rather than showing a
        row that looks changed.
        """
        name = str(header.get("PRNAME", "") or "").strip()
        self.set_multi_part(part, name, str(header.get("PMCHAN", "")))
        if name == expected.strip():
            self.notify_status(f"part {part + 1}: {name}")
        else:
            self.notify_status(
                f"part {part + 1} still reports {name!r} — the program change was "
                f"sent, but the name did not follow",
                refused=True,
            )
        if self._param_context[:2] == ("multipart", part):
            self._load_multi_row(part + 1)

    def action_nudge_up(self) -> None:
        self._nudge(+1)

    def action_nudge_down(self) -> None:
        self._nudge(-1)

    def _nudge(self, delta: int) -> None:
        """Step the selected parameter by one. **This writes.**

        Held down, the terminal's own key repeat drives it, so this has to be
        cheap: an ordinary edit ends by re-reading the whole catalog, which is
        two list requests and is nowhere near fast enough to sit under a
        repeating key. A nudge cannot change a name -- it is refused on text
        and array fields -- so the catalog cannot have gone stale and the
        re-read is skipped.

        Consecutive nudges of one field **collapse into a single undo entry**,
        keeping the value the run started from. Ten taps of `+` should be one
        thing to undo, not ten; the sibling eosed does the same.
        """
        param = self._selected_param()
        if param is None:
            self.notify_status("no parameter selected")
            return
        if not param.writable:
            why = "read-only" if param.readonly else "an internal block address"
            self.notify_status(f"{param.name} is {why}", refused=True)
            return
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        if param.kind == "text" or param.is_array:
            self.notify_status(f"{param.name} is not a number — use e", refused=True)
            return
        current = self._param_values.get(param.name)
        if not isinstance(current, int):
            self.notify_status(f"{param.name} has no value to step yet")
            return

        value = current + delta
        outside = _distance_to_range(param, current) > 0
        if _distance_to_range(param, value) > 0:
            # A value already OUTSIDE the declared range is not hypothetical.
            # The machine does not validate every field -- `V_LOUD` stores
            # +50 while saturating at +20 (scales.py) -- and the panel can
            # put one there. Refusing every step then traps the value: the
            # user cannot walk it back, and the message claims it is "at its
            # minimum" when it is far past the maximum.
            #
            # So a step is judged by whether it moves TOWARDS the range.
            if _distance_to_range(param, value) >= _distance_to_range(param, current):
                if outside:
                    why = "outside its range, and this moves it further"
                else:
                    why = "at its maximum" if delta > 0 else "at its minimum"
                self.notify_status(
                    f"{param.name} is {why} ({p.describe_value(param, current)})", refused=True
                )
                return
            # ...and a step that DOES move towards the range must land inside
            # it, because `encode_field` refuses anything outside on the way
            # to the wire. Stepping by one from 60 towards a 40 maximum only
            # produces 59, which is refused exactly like 60 was, so the
            # escape hatch above existed for two months without ever firing.
            # Snap to the boundary instead: one press rescues the value,
            # which is what "walk it back" was for.
            low = param.minimum + param.display_offset
            high = param.maximum + param.display_offset
            value = min(max(value, low), high)
            self.notify_status(
                f"{param.name} was {p.describe_value(param, current)}, "
                f"outside {_display_range(param)} -- "
                f"moved to {p.describe_value(param, value)}"
            )

        region, index, keygroup = self._param_context
        nudges = self._nudging
        if not isinstance(nudges, dict):
            nudges = self._nudging = {}
        nudges[(region, index, keygroup, param.name)] = True
        self._write_param_worker(param, index, value, current, keygroup)

    @work(thread=True)
    def _write_param_worker(
        self,
        param: p.Parameter,
        index: int,
        value,
        old,
        keygroup: int = 0,
        record: bool = True,
    ) -> None:
        try:
            with self._bridge_lock:
                self.bridge.set_parameter(param, index, value, keygroup=keygroup)
                header = self.bridge.get_header(param.region, index, keygroup=keygroup)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"error: {exc}")
            return
        self.call_from_thread(self._after_write, param, index, old, value, header, keygroup, record)

    def _write_param(self, param: p.Parameter, current, raw: str) -> None:
        # Through the pane's own context, not the selected program. The two
        # were the same while the pane only ever showed program fields;
        # they are not now, and using the program index for a keygroup or
        # sample field would write to a different structure at the same
        # offset without any error.
        region, index, keygroup = self._param_context
        if param.region != region:
            self.notify_status(
                f"{param.name} is a {param.region} field but the pane is "
                f"showing {region} — refusing rather than guessing",
                refused=True,
            )
            return
        if index is None:
            self.notify_status("nothing selected")
            return
        if param.is_array:
            # One value per element, comma-separated. Without this the field
            # is only reachable through an error message: int() rejects the
            # list and a bare number is refused by encode_field, which is
            # correct but leaves TEMPER uneditable.
            parts = [x for x in raw.replace(" ", ",").split(",") if x]
            if len(parts) != param.elements:
                self.notify_status(f"{param.name} needs {param.elements} values, got {len(parts)}")
                return
            try:
                value = [int(x, 0) for x in parts]
            except ValueError:
                self.notify_status(f"{raw!r} is not {param.elements} numbers")
                return
        elif param.kind == "text":
            value = raw
        else:
            try:
                value = int(raw, 0)
            except ValueError:
                self.notify_status(f"{raw!r} is not a number")
                return
        self._write_param_worker(param, index, value, current, keygroup)

    def _after_write(
        self,
        param: p.Parameter,
        index: int,
        old,
        new,
        header: Dict[str, object],
        keygroup: int = 0,
        record: bool = True,
    ) -> None:
        # `record` is False when the write IS an undo. Without it the undo
        # appends its own reversal to the log, so the log never drains:
        # pressing z twice undid and then REDID, and Z replayed a stack of
        # undo-entries instead of the edits. Found on hardware; every
        # synthetic test passed, because they never pressed z and then looked
        # at the log.
        #
        # The KEYGROUP is the one the write actually went to, not 0. This
        # recorded a hardcoded zero until 2026-08-15, so undoing an edit made
        # on keygroup 3 put the old value into keygroup 0.
        key = (param.region, index, keygroup, param.name)
        nudges = self._nudging
        nudge = nudges.pop(key, None) if isinstance(nudges, dict) else None
        if record and nudge is not None and self._undo:
            last = self._undo[-1]
            same = (last.region, last.index, last.keygroup, last.name)
            if same == key and last.new == old:
                # Extend the run rather than logging every tap: the entry
                # keeps the value the run STARTED from, so one undo puts the
                # whole run back.
                self._undo[-1] = _Change(
                    region=last.region,
                    index=last.index,
                    keygroup=last.keygroup,
                    name=last.name,
                    old=last.old,
                    new=new,
                )
                record = False
        if record:
            self._undo.append(
                _Change(
                    region=param.region,
                    index=index,
                    keygroup=keygroup,
                    name=param.name,
                    old=old,
                    new=new,
                )
            )
        # Blunt invalidation: any write could have changed a name, and a name
        # change moves what the catalog says. Cheaper to re-read than to
        # reason about which caches a given write could not have touched.
        # WITH the index and keygroup. Defaulting them reset _param_context
        # to (region, 0, 0) after every write, so a second edit on keygroup 3
        # silently landed on keygroup 0 -- the same silent wrong-target write
        # the log bug produced, by a different route.
        self._show_params(param.region, header, index, keygroup)
        # The multi list is a second view of the same part. A channel edit
        # updated the pane and left the list showing the old number, so the
        # two disagreed on the screen whose whole job is which part is on
        # which channel. Refreshed from the re-read header, not from `new`,
        # so the row says what the machine says.
        if param.region == "multipart" and self._multi_showing:
            self.set_multi_part(
                index,
                str(header.get("PRNAME", "") or ""),
                str(header.get("PMCHAN", "")),
            )
        self._refresh_write_badge()
        self.notify_status(f"{param.name} = {p.describe_value(param, new)}")
        if nudge is None:
            # A nudge cannot rename anything -- text and array fields are
            # refused -- so the catalog cannot be stale, and re-reading it
            # under a repeating key would make the whole thing unusable.
            self._load_catalog(announce=False)

    def action_undo(self) -> None:
        if not self._undo:
            self.notify_status("nothing to undo")
            return
        if not self.allow_write:
            self.notify_status("write gate is locked — undo is a write", refused=True)
            return
        change = self._undo[-1]
        param = p.lookup((change.region, change.name))
        self._undo_single_worker(param, change)

    @work(thread=True)
    def _undo_single_worker(self, param: p.Parameter, change: _Change) -> None:
        try:
            with self._bridge_lock:
                self.bridge.set_parameter(param, change.index, change.old, keygroup=change.keygroup)
                header = self.bridge.get_header(
                    param.region, change.index, keygroup=change.keygroup
                )
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"undo {change.name}: {exc}")
            return
        self.call_from_thread(self._after_undo_single, param, change, header)

    def _after_undo_single(
        self, param: p.Parameter, change: _Change, header: Dict[str, object]
    ) -> None:
        # Popped only now that the write has landed, like the bulk undo: a
        # failure leaves the entry in place, retryable, instead of discarding
        # the old value with the write unconfirmed.
        if change in self._undo:
            self._undo.remove(change)
        self._show_params(param.region, header, change.index, change.keygroup)
        self._refresh_write_badge()
        self.notify_status(f"{param.name} = {p.describe_value(param, change.old)}")
        self._load_catalog(announce=False)

    def action_undo_all(self) -> None:
        """Put everything back, newest first. **This writes, repeatedly.**

        The sibling eosed offers `Z` alongside `z` and this did not. Replayed
        backwards because two edits to the same field must land in reverse
        order or the older value wins.
        """
        if not self._undo:
            self.notify_status("nothing to undo")
            return
        if not self.allow_write:
            self.notify_status("write gate is locked — undo is a write", refused=True)
            return
        self.notify_status(f"undoing {len(self._undo)} change(s)…")
        self._undo_all_worker()

    @work(thread=True)
    def _undo_all_worker(self) -> None:
        done, failed = 0, None
        while self._undo:
            change = self._undo[-1]
            param = p.lookup((change.region, change.name))
            try:
                with self._bridge_lock:
                    self.bridge.set_parameter(
                        param, change.index, change.old, keygroup=change.keygroup
                    )
            except Exception as exc:
                failed = f"{change.name}: {exc}"
                break
            # Popped only after the write lands, so a failure part-way leaves
            # the rest of the log intact and retryable rather than discarded.
            self._undo.pop()
            done += 1
        message = f"undid {done} change(s)"
        if failed:
            message += f"; stopped at {failed}"
        self.call_from_thread(self.notify_status, message)
        self.call_from_thread(self._refresh_write_badge)
        self._load_catalog(announce=False)

    def action_history(self) -> None:
        """Every write this session, with where it went.

        Region, index and keygroup are shown as their own column for the
        reason eosed shows scope: the same parameter name at two different
        keygroups is two genuinely different fields, and a list that omits
        that is a list of things you cannot tell apart.
        """
        if not self._undo:
            self.push_screen(
                ReportScreen(
                    "Change history",
                    "  nothing written this session.",
                    "Edits are logged here with the value they replaced.",
                )
            )
            return
        lines = [
            f"  {'#':>3}  {'where':<22}  {'parameter':<10}  {'old':>12}  {'new':>12}",
            "  " + "-" * 68,
        ]
        for number, change in enumerate(self._undo, 1):
            where = f"{change.region} {change.index}"
            if change.region == "keygroup":
                where += f" kg {change.keygroup}"
            param = p.lookup((change.region, change.name))
            lines.append(
                f"  {number:>3}  {where:<22}  {change.name:<10}  "
                f"{p.describe_value(param, change.old):>12}  "
                f"{p.describe_value(param, change.new):>12}"
            )
        self.push_screen(
            ReportScreen(
                "Change history",
                "\n".join(lines),
                f"{len(self._undo)} change(s) — z undoes the last, Z undoes all",
            )
        )

    def action_multi(self) -> None:
        """`M`: swap the left column between the programs and the multi.

        A toggle, not a modal. The multi is where effects routing lives --
        `multi` holds `FX1`-`FX4`, and each `multipart` carries its own
        `PFXCHAN` and `PFXSLEV`. Akai documents offset 114 twice and
        differently: "Not used" in the program header, "Effects send level"
        here. The program copy is inert and this one is live, so a send level
        set in EDIT PROGRAM does nothing (§213).

        **The 16 parts are measured, not assumed** (§214). Reads could not
        have told us: part 16 and above return part 15's buffer byte-for-byte
        with no error (§11 Finding A), and a multi part cannot be told from a
        program header by its block identifier, so `multipart` is absent from
        `BLOCK_IDENT` and that defence does not apply. The *write* path
        answers -- parts 0-15 accept, 16 and beyond return REPLY error code 1
        -- and it does not alias onto part 15 while refusing.

        Editing needs nothing new: `_show_params` and the write path are
        region-generic, so the parameter pane, the editor, the gate and the
        nudge handling all work here unchanged.
        """
        self._show_multi_pane(not self._multi_showing)

    def action_init_multi_part(self) -> None:
        """`I`: clear the selected part to the panel's `F6 INIT` state.

        The protocol has no init command, so this writes what the panel's
        INIT was measured to write (§276). **It is not a neutral clear:**
        INIT gives the slot its own channel (part 1 -> Ch 1, part 2 -> Ch 2),
        and another part may already answer there. The confirmation says so
        rather than letting it be discovered later.
        """
        if not self._multi_showing:
            self.notify_status("press M for the multi first", refused=True)
            return
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        row = self.query_one("#multi-parts", DataTable).cursor_row
        if row <= 0:
            self.notify_status("select a part, not the file header", refused=True)
            return
        part = row - 1
        channel = part + 1
        self.push_screen(
            ConfirmScreen(
                f"Clear part {part + 1} to the panel's INIT state?\n"
                f"Its settings are lost, and it takes channel {channel} — "
                f"which another part may already use."
            ),
            lambda ok: self._init_multi_part(part) if ok else None,
        )

    def _init_multi_part(self, part: int) -> None:
        self.notify_status(f"clearing part {part + 1}…")
        self._init_multi_part_worker(part)

    @work(thread=True)
    def _init_multi_part_worker(self, part: int) -> None:
        values = dict(_MULTI_INIT)
        values["PMCHAN"] = part + 1  # the panel's number; the register is 0-based
        try:
            with self._bridge_lock:
                for name, value in values.items():
                    param = p.lookup(("multipart", name))
                    # set_header_bytes, not set_parameter: PRNAME is
                    # `readonly` here because writing it cannot SELECT a
                    # program (§233). INIT writes it anyway, and blanking the
                    # name is the point of the clear.
                    self.bridge.set_header_bytes(
                        "multipart",
                        part,
                        param.offset,
                        p.encode_field(param, value),
                        selector=1,
                    )
                header = self.bridge.get_header("multipart", part)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"init part {part + 1}: {exc}", refused=True)
            return
        self.call_from_thread(self._after_init_multi_part, part, header)

    def _after_init_multi_part(self, part: int, header) -> None:
        self.set_multi_part(
            part, str(header.get("PRNAME", "") or ""), str(header.get("PMCHAN", ""))
        )
        if self._param_context[:2] == ("multipart", part):
            self._load_multi_row(part + 1)
        self.notify_status(f"part {part + 1}: cleared, channel {header.get('PMCHAN')}")

    def _show_multi_pane(self, showing: bool) -> None:
        """Swap the left column between the program panes and the multi."""
        self._multi_showing = showing
        for widget_id in (
            "programs-title",
            "programs",
            "keygroups-title",
            "keygroups",
            "progsamples-title",
            "samples",
        ):
            self.query_one(f"#{widget_id}").display = not showing
        for widget_id in ("multi-title", "multi-parts"):
            self.query_one(f"#{widget_id}").display = showing
        if showing:
            self._fill_multi_list()
            self.query_one("#multi-parts", DataTable).focus()
            self.scan_multi_parts()
            self._load_multi_row(0)
        else:
            table = self.query_one("#programs", DataTable)
            table.focus()
            selected = self._selected_program()
            if selected is not None:
                self._load_program(selected)
        self._refresh_key_hints()

    def _fill_multi_list(self) -> None:
        table = self.query_one("#multi-parts", DataTable)
        self._multi_cols = list(table.columns)
        self._multi_refilling = True
        try:
            table.clear()
            table.add_row("", "file header", "MULTINAME, FX1-FX4", "", key="header")
            for part in range(_MULTI_PARTS):
                # "…" is "not read yet", which a blank would not distinguish
                # from a part with no program on it.
                #
                # 1-BASED, like the panel: the register's part 0 is the
                # panel's part 1, and a list that numbers them differently
                # from the machine in front of the user is the bug this
                # numbering exists to avoid. The ROW KEY stays 0-based --
                # `part{part}` is the wire index, not a label.
                table.add_row(str(part + 1), f"part {part + 1}", "…", "", key=f"part{part}")
        finally:
            self._multi_refilling = False

    def set_multi_part(self, part: int, name: str, chan: str) -> None:
        """Fill one part's row as its read lands.

        Row by row rather than after a full scan: sixteen header reads is
        several seconds on the wire, and a list that will not appear until it
        knows everything is worse than one that fills in.
        """
        if not self._multi_showing:
            return
        table = self.query_one("#multi-parts", DataTable)
        try:
            table.update_cell(f"part{part}", self._multi_cols[2], name or "—")
            table.update_cell(f"part{part}", self._multi_cols[3], _multi_channel_label(chan))
        except Exception:
            pass  # the row is gone, which is not worth an error

    def _load_multi_row(self, row: int) -> None:
        region, index = ("multi", 0) if row <= 0 else ("multipart", row - 1)
        self.notify_status(
            f"reading part {index + 1}…"
            if region == "multipart"
            else "reading the multi file header…"
        )
        self._load_multi_worker(region, index, self._claim_param_pane())

    @work(thread=True)
    def scan_multi_parts(self) -> None:
        """Read each part's program and MIDI channel to fill the list.

        Without this the list was sixteen rows reading "part 0" ... "part 15"
        -- a menu with no information in it, in front of the one structure
        whose whole point is which program sits on which MIDI channel.
        """
        for part in range(_MULTI_PARTS):
            if not self._multi_showing:
                return
            try:
                with self._bridge_lock:
                    header = self.bridge.get_header("multipart", part)
            except Exception:
                self.call_from_thread(self.set_multi_part, part, "?", "")
                continue
            name = str(header.get("PRNAME", "") or "").strip()
            self.call_from_thread(self.set_multi_part, part, name, str(header.get("PMCHAN", "")))

    @work(thread=True)
    def _load_multi_worker(self, region: str, index: int, token: int) -> None:
        try:
            with self._bridge_lock:
                header = self.bridge.get_header(region, index)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"{region}: {exc}", refused=True)
            return
        self.call_from_thread(self._apply_multi, region, index, header, token)

    def _apply_multi(self, region: str, index: int, header, token: Optional[int] = None) -> None:
        if token is not None and token != self._param_request:
            return  # a later request has already claimed the pane
        if region == "multi":
            title = "Parameters — multi file header"
        else:
            name = str(header.get("PRNAME", "") or "").strip()
            title = f"Parameters — multi part {index + 1}"
            if name:
                title += f" ({name})"
        self.query_one("#param-title", Static).update(title)
        self._show_params(region, header, index)

    def action_master(self) -> None:
        index = self._selected_program()
        context = (
            f"program {index}: {self._programs[index]}"
            if index is not None and index < len(self._programs)
            else "no program selected"
        )

        def chosen(action: Optional[str]) -> None:
            if action == "clear_memory":
                self._confirm_clear()
            elif action == "renumber_programs":
                self._confirm_renumber()
            elif action:
                self._confirm_destructive(action, index)

        self.push_screen(MasterScreen(context), chosen)

    def _confirm_renumber(self) -> None:
        """Give every resident program a distinct number, in list order.

        The panel's `RNUM` -> `SEQU`. Loading volumes without it leaves
        programs sharing a number, and programs sharing a number **stack**:
        one program change fires all of them (§91). The numbers are assigned
        in list order, so the write leaves the list already in number order
        -- which is the half of `BTSORT` this needs, and the half that can be
        had (§92).
        """
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        self.push_screen(
            ConfirmScreen(
                "Renumber every resident program 1, 2, 3 … in list order?\n"
                "Programs that shared a number will stop stacking on one "
                "program change."
            ),
            lambda ok: self._renumber_now() if ok else None,
        )

    def _renumber_now(self) -> None:
        self.notify_status("renumbering…")
        self._renumber_now_worker()

    @work(thread=True)
    def _renumber_now_worker(self) -> None:
        try:
            with self._bridge_lock:
                result = self.bridge.renumber_programs()
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"renumber: {exc}", refused=True)
            return
        did = result.get("renumbered", 0)
        beyond = result.get("beyond_range", 0)
        message = f"renumbered {did} program(s)"
        if beyond:
            message += f"; {beyond} left alone, beyond the 0-127 range"
        self.call_from_thread(self._after_renumber, message)

    def _after_renumber(self, message: str) -> None:
        self.notify_status(message)
        self._load_catalog()

    def _confirm_clear(self) -> None:
        """The remote half of the panel's CLR: delete everything resident.

        CLR itself cannot be reached -- it is a panel chain with its own
        on-screen prompt (§74). This is the same effect built out of DELS and
        DELP, which is why it lives behind the same arm-then-fire as they do
        rather than next to the load.
        """
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return
        held = (
            self._total_words - self._words_free
            if self._total_words and self._words_free is not None
            else None
        )
        detail = f"\n\n{held * 2 / 1024 / 1024:.2f} MB resident" if held is not None else ""

        def go(confirmed: bool) -> None:
            if confirmed:
                self._clear_worker()

        self.push_screen(
            ConfirmScreen(
                f"Delete [b]every resident program and sample[/b]?{detail}"
                "\n\nThere is no undo. One program always survives — the "
                "machine refuses to delete the last one."
            ),
            go,
        )

    @work(thread=True)
    def _clear_worker(self) -> None:
        try:
            with self._bridge_lock:
                result = self.bridge.clear_memory()
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"clear: {exc}")
            return
        self.call_from_thread(
            self.notify_status,
            f"cleared {result['samples']} sample(s) and "
            f"{result['programs']} program(s); "
            f"{result['programs_left']} program(s) left",
        )
        self.call_from_thread(self.action_refresh)

    def _confirm_destructive(self, action: str, index: Optional[int]) -> None:
        if index is None:
            self.notify_status("nothing selected")
            return
        if not self.allow_write:
            self.notify_status("write gate is locked — press w to arm it", refused=True)
            return

        if action == "delete_keygroup":
            target = self.query_one("#keygroups", DataTable).cursor_row
            if not self._keygroups:
                self.notify_status("this program has no keygroups")
                return
            what = f"keygroup {target} of program {index}"
        elif action == "delete_sample":
            # RESOLVE BY NAME, NOT BY ROW. `cursor_row` is a position in this
            # pane; `delete_sample` takes a RESIDENT sample number. They are
            # equal only in the "all" scope. The DEFAULT scope is "program",
            # where the rows are the program's referenced names with the
            # MISSING ones first -- so row 0 is routinely a sample the machine
            # does not even hold, and deleting "row 0" deleted resident sample
            # 0, an arbitrary sample the user never looked at.
            #
            # The confirmation did not save it: it printed `_samples[target]`,
            # so it named the real victim truthfully -- just not the row the
            # user had selected. And in "all" scope the dialog always agrees
            # with the highlight, so the habit built there is the one that
            # fails here.
            #
            # `action_usage`'s docstring has warned about this exact crossing
            # since the pane became program-centric, and the read-only paths
            # were fixed to resolve by name. This one was not. The suite could
            # not catch it: both index spaces are individually valid, so
            # nothing is ever malformed.
            if not self._samples:
                self.notify_status("no samples")
                return
            table = self.query_one("#samples", DataTable)
            row = table.cursor_row
            if row is None or row >= table.row_count:
                self.notify_status("select a sample first")
                return
            name = str(table.get_row_at(row)[0]).strip()
            matches = [i for i, n in enumerate(self._samples) if n.strip() == name]
            if not matches:
                self.notify_status(f"{name!r} is not resident — nothing to delete", refused=True)
                return
            if len(matches) > 1:
                # §80: the machine enforces no name uniqueness. The read-only
                # path takes the first match and says so, which is fine for a
                # read and never for a delete -- there is no undo and the
                # device does not ask again.
                self.notify_status(
                    f"{len(matches)} resident samples are named {name!r}"
                    " — refusing to guess which to delete",
                    refused=True,
                )
                return
            target = matches[0]
            what = f"sample {target} ({name})"
        else:
            target = index
            what = f"program {index} ({self._programs[index]}) and its keygroups"

        def go(confirmed: bool) -> None:
            if confirmed:
                self._destructive_worker(action, index, target)

        self.push_screen(
            ConfirmScreen(
                f"Delete [b]{what}[/b]?\n\n"
                "This cannot be undone. The device will not ask again, and "
                "nothing in this project has been verified against hardware."
            ),
            go,
        )

    @work(thread=True)
    def _destructive_worker(self, action: str, program: int, target: int) -> None:
        try:
            with self._bridge_lock:
                if action == "delete_program":
                    self.bridge.delete_program(target)
                elif action == "delete_keygroup":
                    self.bridge.delete_keygroup(program, target)
                else:
                    self.bridge.delete_sample(target)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"error: {exc}")
            return
        # The undo log describes parameter writes; a delete cannot be replayed
        # backwards, so the log is dropped rather than left implying it could.
        self.call_from_thread(self._after_destructive, f"{action} on {target} done")

    def _after_destructive(self, message: str) -> None:
        self._undo.clear()
        self._refresh_write_badge()
        self.notify_status(message)
        self._load_catalog()
        self.refresh_memory()

    # -- events -------------------------------------------------------------

    def _select_volume_row(self, event) -> None:
        """Enter on a volume row selects it. **This writes.**

        It used to say a volume was a front-panel job, because §72 said so.
        The register was there all along under another name (§96). Rows below
        the divider are the selected volume's directory, not volumes, and
        selecting one of those means nothing.
        """
        table = event.data_table
        try:
            label = str(table.get_row_at(event.cursor_row)[0])
        except Exception:
            return
        if not label.startswith("v"):
            return  # a directory row, or the divider
        if not self.allow_write:
            self.notify_status(
                "write gate is locked — press w to arm it before changing the volume", refused=True
            )
            return
        try:
            index = int(label[1:])
        except ValueError:
            return
        self.notify_status(f"selecting volume {index + 1:03d}…")
        self._select_volume_worker(index)

    @work(thread=True)
    def _select_volume_worker(self, index: int) -> None:
        try:
            with self._bridge_lock:
                self.bridge.select_volume(index)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"volume: {exc}", refused=True)
            return
        # The directory now describes a different volume, so re-read it.
        self.call_from_thread(self._read_disk_worker)

    def on_descendant_focus(self, event) -> None:
        """Moving focus to a pane shows that pane's parameters.

        Without this, tabbing to the keygroup list left the parameter pane
        describing the program until the cursor happened to move -- and a
        cursor moved to the row it already occupies fires nothing, so
        arriving on a single-keygroup program showed the wrong fields
        indefinitely.
        """
        table = getattr(event, "widget", None)
        table_id = getattr(table, "id", None)
        if table_id == "keygroups":
            self._load_keygroup(table.cursor_row)
        elif table_id == "samples":
            self._load_sample_row(table.cursor_row)
        elif table_id == "programs":
            row = table.cursor_row
            if row is not None:
                self._load_program(row)

    def on_data_table_row_highlighted(self, event) -> None:
        """Follow the cursor: the parameter pane shows whatever is selected.

        **Only when the table has focus.** Filling the keygroup pane after a
        program loads moves its cursor too, and reacting to that would swap
        the parameters to a keygroup the moment a program was chosen -- the
        opposite of what selecting a program means.
        """
        table = event.data_table
        # A table that is NOT ON SCREEN must never drive the parameter pane.
        # The programs table follows its cursor without a focus guard -- it
        # has to, because filling the keygroup pane moves that cursor -- and
        # it kept doing so while hidden behind the multi. So pressing `left`
        # in the multi loaded a PROGRAM over the part being read, from a
        # table the user could not see. Focus was correct throughout, which
        # is why a test asserting focus passed while this was broken.
        if not table.display:
            return
        if table.id == "multi-parts":
            if not self._multi_refilling:
                self._load_multi_row(event.cursor_row)
        elif table.id == "programs":
            if self._refilling or event.cursor_row == self._loaded_program:
                return  # our own repopulation, not the user moving
            self._load_program(event.cursor_row)
        elif not table.has_focus:
            return
        elif table.id == "keygroups":
            self._load_keygroup(event.cursor_row)
        elif table.id == "samples":
            self._load_sample_row(event.cursor_row)

    def _claim_param_pane(self) -> int:
        """Take the parameter pane for the request about to be made.

        Returns a serial the worker carries and its apply step checks. An
        older answer arriving afterwards is dropped: it answers a question the
        user has already moved on from.
        """
        self._param_request += 1
        return self._param_request

    def _load_keygroup(self, keygroup: int) -> None:
        program = self._selected_program()
        if program is None or keygroup is None:
            return
        if keygroup >= self._keygroups:
            return
        self._load_keygroup_worker(program, keygroup, self._claim_param_pane())

    @work(thread=True)
    def _load_keygroup_worker(self, program: int, keygroup: int, token: int) -> None:
        try:
            with self._bridge_lock:
                header = self.bridge.get_header("keygroup", program, keygroup=keygroup)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"keygroup: {exc}")
            return
        self.call_from_thread(self._apply_keygroup, program, keygroup, header, token)

    def _apply_keygroup(
        self, program: int, keygroup: int, header, token: Optional[int] = None
    ) -> None:
        if token is not None and token != self._param_request:
            return  # a later request has already claimed the pane
        self.query_one("#param-title", Static).update(
            f"Parameters — program {program} keygroup {keygroup}"
        )
        # Follow the selection. Only a deliberate move lands here -- the
        # row-highlight handler ignores the cursor unless the keygroup table
        # has focus -- so filling the pane after a program load cannot
        # narrow it behind the user's back.
        self._samples_keygroup = keygroup
        if self._samples_scope != "all":
            self._samples_scope = "keygroup"
        self._fill_program_samples()
        self._show_params("keygroup", header, program, keygroup)

    def _load_sample_row(self, row: Optional[int]) -> None:
        """Show the selected sample's own header.

        The pane lists the program's samples by NAME, so the machine's index
        has to be looked up. Names are not unique -- the sampler enforces no
        uniqueness and two resident samples can share one (§80) -- so this
        takes the first match and says so rather than pretending the choice
        was determined.
        """
        table = self.query_one("#samples", DataTable)
        if row is None or row >= table.row_count:
            return
        name = str(table.get_row_at(row)[0]).strip()
        matches = [i for i, n in enumerate(self._samples) if n.strip() == name]
        if not matches:
            self.notify_status(f"{name} is not resident — nothing to show")
            return
        if len(matches) > 1:
            self.notify_status(
                f"{len(matches)} resident samples are named {name!r}; showing the first"
            )
        self._load_sample_worker(matches[0], name, self._claim_param_pane())

    @work(thread=True)
    def _load_sample_worker(self, index: int, name: str, token: int) -> None:
        try:
            with self._bridge_lock:
                header = self.bridge.get_header("sample", index)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"sample: {exc}")
            return
        self.call_from_thread(self._apply_sample, index, name, header, token)

    def _apply_sample(self, index: int, name: str, header, token: Optional[int] = None) -> None:
        if token is not None and token != self._param_request:
            return  # a later request has already claimed the pane
        self.query_one("#param-title", Static).update(f"Parameters — sample {index} ({name})")
        self._show_params("sample", header, index)

    def on_data_table_row_selected(self, event) -> None:
        # Enter on the parameters table means "edit this one".
        if event.data_table.id == "parameters":
            self.action_edit()
        elif event.data_table.id == "volumes":
            self._select_volume_row(event)
        elif event.data_table.id == "programs":
            self._activate_program_row(event)

    def _activate_program_row(self, event) -> None:
        """Enter on a program row makes it the active one. **This writes.**

        It selects a NUMBER, not a program: the machine's `PROGRAM NUMBER`
        register takes the row's `PRGNUM`, and every resident program sharing
        that number becomes active and sounds with it (§91). That is not a
        limitation of this code -- it is what the field means -- so when it
        happens the status line says how many will sound.
        """
        if not self.allow_write:
            self.notify_status(
                "write gate is locked — press w to arm it before changing the active program",
                refused=True,
            )
            return
        row = event.cursor_row
        if not 0 <= row < len(self._programs):
            return
        self._activate_program_worker(row)

    @work(thread=True)
    def _activate_program_worker(self, index: int) -> None:
        try:
            with self._bridge_lock:
                number = self.bridge.get_header_bytes(
                    "program", index, p.lookup(("program", "PRGNUM")).offset, 1
                )[0]
                self.bridge.select_program_number(number)
                sharing = self.bridge.program_numbers().count(number)
        except Exception as exc:
            self.call_from_thread(self.notify_status, f"active program: {exc}", refused=True)
            return
        # 1-based, because that is what the machine's own display says.
        message = f"active program number {number + 1}"
        if sharing > 1:
            message += f" — {sharing} programs share it and will all sound (press i, or renumber)"
        self.call_from_thread(self.notify_status, message)


def build_parser() -> argparse.ArgumentParser:
    parser = make_parser("s3ked", "Terminal editor for the Akai S1000/S3000 sampler family.")
    # Every shared option's help text is the family's, from vinsynlib.spec.
    # --allow-write gained help text here, where it had none: it is the one
    # flag in this program whose absence arms nothing, and it is the flag a
    # reader is most likely to be unsure about.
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
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    # The family's range check, before any port is opened: an exclusive
    # channel outside 0-15 is not a channel, and a mistyped one used to reach
    # SETEX -- which addresses a machine that is not this one, or is this one
    # as if it were a different sibling.
    validate_common(args, channel_names=())

    # Before any port is opened: SIGTERM otherwise ends the process where it
    # stands, leaving the port open and the sampler composing an answer
    # nobody will read. See s3k.bridge.install_clean_exit.
    if not args.demo:
        from s3k import bridge as _b

        _b.install_clean_exit()

    if args.demo:
        from s3ked.demo import DemoBridge

        bridge = DemoBridge()
    else:
        from s3k import bridge as b

        kwargs = {}
        if args.timeout is not None:
            kwargs["timeout"] = args.timeout
        try:
            if args.port:
                bridge = b.S3kBridge.standard(
                    args.port,
                    exclusive_channel=args.exclusive_channel or 0,
                    **kwargs,
                )
            else:
                channel = args.exclusive_channel
                bridge = b.S3kBridge.autodetect(
                    channels=(channel,) if channel is not None else (0,),
                    config_path=args.config or b.DEFAULT_CONFIG_PATH,
                    scan=bool(args.scan),
                    # A sweep probes every output port with its own timeout,
                    # and on a studio box that is tens of seconds. Without a
                    # line per port the terminal looks hung until the TUI
                    # starts -- which is exactly what `--scan` used to do.
                    # Same wording as `s3kcli`, on stderr, because stdout
                    # belongs to the TUI.
                    on_try=lambda name: print(f"  probing {name}...", file=sys.stderr),
                )
        except Exception as exc:
            sys.exit(f"error: {exc}")

    # --demo gets no config path: a demo must never write a user's settings.
    # The constructor sits INSIDE the try: if it raises after the bridge was
    # opened, the finally still closes the port rather than leaking it.
    app = None
    try:
        app = S3kedApp(
            bridge,
            allow_write=args.allow_write,
            config_path=None if args.demo else (args.config or b.DEFAULT_CONFIG_PATH),
        )
        app.run()
    finally:
        _close_when_idle(app, bridge)
    return 0


#: How long shutdown waits for an in-flight SysEx exchange to finish.
#: Generous: a whole-header read is ~128 ms and a directory walk is one
#: request per entry, so a worker mid-listing needs seconds, not milliseconds.
SHUTDOWN_GRACE = 8.0


def _close_when_idle(app, bridge, grace: float = SHUTDOWN_GRACE) -> None:
    """Close the bridge, but not while a worker is mid-exchange.

    **Closing the port tidily is not enough, and §95 said it was.** That
    section fixed SIGTERM ending the process where it stood, and reasoned
    that raising from the handler was safe because Python delivers signals
    between bytecodes, so the frame on the wire is whole -- "only the
    conversation is abandoned".

    An abandoned conversation IS the wedge. The application's bridge calls
    run in worker threads; a signal arriving on the main thread unwinds it
    and closes the port underneath a worker that has sent a request and is
    waiting for the answer. The sampler is left composing a reply for a
    listener that has gone, which is exactly the state §95 described and
    then failed to prevent -- demonstrated by wedging an S3000XL a second
    time with §95's fix in place, by SIGTERMing a TUI six seconds old that
    was still doing its startup catalog read.

    So this takes the same lock every bridge call takes. A worker mid-request
    holds it until its reply arrives; shutdown waits for that and then
    closes. The wait is bounded, because a hung worker must not hold the
    process open forever -- but a bounded wait that usually succeeds is a
    great deal better than no wait at all.
    """
    lock = getattr(app, "_bridge_lock", None)
    acquired = False
    if lock is not None:
        acquired = lock.acquire(timeout=grace)
    try:
        bridge.close()
    finally:
        if acquired:
            lock.release()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
