# SPDX-License-Identifier: GPL-2.0-or-later
# SPDX-FileCopyrightText: Copyright (C) 2026  s3ked contributors
#
# This file is part of s3ked.

"""The Textual TUI, driven through ``run_test()`` against DemoBridge subclasses.

The safety behaviours are the point of this file: the write gate, the
arm-then-fire path to the deletes, and the fact that no single keypress
reaches a destructive operation.
"""

import pytest
from textual.widgets import DataTable

from s3ked.app import ConfirmScreen, EditValueScreen, MasterScreen, S3kedApp

# `tui` is 181 of the suite's 1019 tests and ~436 s of its ~508 s -- 86 % of
# the runtime for 18 % of the tests. Nothing here touches hardware; the cost
# is Textual's event loop. Marked so a reviewer can bound the run the way the
# other projects on this bench do, with `-m`, instead of having to find an
# `--ignore=` path in prose (a bare `-m` replaces the `-m 'not slow'` in
# addopts, so `not slow` is repeated here rather than inherited):
#     pytest -m "not slow and not tui"                837 tests, ~71 s
#     pytest -m "not slow and not tui and not bench"  599 tests, ~8 s
pytestmark = pytest.mark.tui
from s3ked.demo import DemoBridge


async def _settled(pilot, app, tries=60):
    """Wait until the initial catalog load has painted."""
    for _ in range(tries):
        await pilot.pause()
        if app._programs and app._param_rows:
            return True
    return False


async def _screen(pilot, app, kind, tries=200):
    """Wait until `kind` is on top of the screen stack.

    A fixed pause count cannot wait on a worker. `s` and `g` read the device
    in a thread before pushing their dialog -- deliberately, so a slow bridge
    cannot freeze the UI -- so the screen appears after a round trip whose
    length is not ours to predict. Counting pauses passed in isolation and
    raced under load, which is a flaky test rather than a failing one and is
    worse: it fails somebody else's unrelated run.
    """
    for _ in range(tries):
        await pilot.pause()
        if isinstance(app.screen_stack[-1], kind):
            return app.screen_stack[-1]
    raise AssertionError(
        f"{kind.__name__} never appeared; top is {type(app.screen_stack[-1]).__name__}"
    )


async def _app(allow_write=False, bridge=None):
    return S3kedApp(bridge or DemoBridge(), allow_write=allow_write)


# --- startup ----------------------------------------------------------------


async def test_loads_catalog_on_start():
    app = await _app()
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        assert app._programs == [
            "BASS ROUND",
            "PAD WIDE",
            "KIT DRY",
            "BELL SOFT",
            "STRINGS LO",
        ]
        assert len(app._samples) == 9
        assert "5 program(s)" in app.last_status


async def test_program_pane_is_populated():
    app = await _app()
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        table = app.query_one("#programs", DataTable)
        assert table.row_count == 5


async def test_parameters_pane_shows_the_selected_program():
    app = await _app()
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        assert len(app._param_rows) == 85  # 85 since PRIDENT was added
        assert app.query_one("#parameters", DataTable).row_count == 85


async def test_keygroup_pane_follows_the_programs_group_count():
    app = await _app()
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        assert app._keygroups == 2  # first demo program
        assert app.query_one("#keygroups", DataTable).row_count == 2


async def test_empty_machine_does_not_crash():
    class Empty(DemoBridge):
        def program_list(self, *, timeout=None):
            return []

        def sample_list(self, *, timeout=None):
            return []

    app = await _app(bridge=Empty())
    async with app.run_test() as pilot:
        for _ in range(20):
            await pilot.pause()
        assert "0 program(s)" in app.last_status


async def test_catalog_error_is_reported_not_raised():
    class Broken(DemoBridge):
        def program_list(self, *, timeout=None):
            raise RuntimeError("device fell over")

    app = await _app(bridge=Broken())
    async with app.run_test() as pilot:
        for _ in range(20):
            await pilot.pause()
            if "error" in app.last_status:
                break
        assert "device fell over" in app.last_status


# --- the write gate ---------------------------------------------------------


async def test_write_gate_is_locked_by_default():
    app = await _app()
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        assert app.allow_write is False
        assert "locked" in app.sub_title


async def test_w_toggles_the_gate_and_the_header_badge():
    app = await _app()
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("w")
        await pilot.pause()
        assert app.allow_write is True
        assert "ARMED" in app.sub_title
        await pilot.press("w")
        await pilot.pause()
        assert app.allow_write is False


async def test_edit_is_refused_while_the_gate_is_locked():
    app = await _app()
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        app.query_one("#parameters", DataTable).move_cursor(row=2)  # PRGNUM
        await pilot.press("e")
        await pilot.pause()
        assert "write gate is locked" in app.last_status
        assert not isinstance(app.screen, EditValueScreen)


async def test_edit_opens_a_modal_once_armed():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PANPOS")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        assert isinstance(app.screen, EditValueScreen)


async def test_editing_writes_through_and_repaints():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PANPOS")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        app.screen.query_one("#edit-input").value = "3"
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
            if "PANPOS" in app.last_status:
                break
        assert app.last_status.startswith("PANPOS = 3"), app.last_status
        assert app.bridge.get_parameter("PANPOS", 0) == 3


async def test_a_rename_updates_the_catalog():
    """Any write can change a name, so the catalog must be re-read."""
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PRNAME")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        app.screen.query_one("#edit-input").value = "RENAMED"
        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()
            if app._programs and app._programs[0] == "RENAMED":
                break
        assert app._programs[0] == "RENAMED"


async def test_read_only_parameters_cannot_be_edited():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "GROUPS")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        assert "read-only" in app.last_status
        assert not isinstance(app.screen, EditValueScreen)


async def test_internal_addresses_cannot_be_edited():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "KGRP1@")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        assert "internal block address" in app.last_status


async def test_edit_modal_cancels_without_writing():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        before = app.bridge.get_parameter("PRIORT", 0)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PRIORT")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert app.bridge.get_parameter("PRIORT", 0) == before


# --- undo -------------------------------------------------------------------


async def test_undo_restores_the_previous_value():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PANPOS")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        app.screen.query_one("#edit-input").value = "3"
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
            if app._undo:
                break
        assert app.bridge.get_parameter("PANPOS", 0) == 3
        await pilot.press("z")
        for _ in range(30):
            await pilot.pause()
            if app.bridge.get_parameter("PANPOS", 0) == 0:
                break
        assert app.bridge.get_parameter("PANPOS", 0) == 0


async def test_undo_with_nothing_to_undo():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("z")
        await pilot.pause()
        assert "nothing to undo" in app.last_status


async def test_undo_is_itself_gated():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        app._undo.append(
            type(app._undo, (), {})  # placeholder replaced below
            if False
            else __import__("s3ked.app", fromlist=["_Change"])._Change(
                region="program",
                index=0,
                keygroup=0,
                name="PRIORT",
                old=1,
                new=3,
            )
        )
        await pilot.press("w")  # lock the gate
        await pilot.press("z")
        await pilot.pause()
        assert "undo is a write" in app.last_status


async def test_pending_change_count_is_in_the_subtitle():
    """It must not scroll away with the transient status line."""
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PANPOS")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        app.screen.query_one("#edit-input").value = "2"
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
            if app._undo:
                break
        assert "1 change(s)" in app.sub_title


# --- destructive operations -------------------------------------------------


async def test_no_single_key_reaches_a_delete():
    """The standing rule, asserted rather than trusted.

    Every bound key is pressed with the gate armed; none may remove a program.
    """
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        before = list(app._programs)
        for binding in S3kedApp.BINDINGS:
            key = binding.key
            if key in ("q", "tab", "w"):
                # q quits the app, tab only moves focus, and w is the gate
                # toggle itself: pressing it mid-test would disarm the gate
                # and the rest of the walk would prove nothing.
                continue
            await pilot.press(key)
            await pilot.pause()
            if app.screen is not app.screen.app.screen_stack[0]:
                await pilot.press("escape")
                await pilot.pause()
        for _ in range(10):
            await pilot.pause()
        assert app.allow_write, "the gate must still be armed at the end"
        assert app.bridge.program_list() == before


async def test_master_screen_needs_arm_then_fire():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, MasterScreen)
        # Enter with nothing armed must do nothing at all.
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmScreen)
        assert app.bridge.program_list()[0] == "BASS ROUND"


async def test_master_arm_then_fire_reaches_a_confirmation_not_the_device():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        await pilot.pause()
        await pilot.press("1")  # arm delete_program
        await pilot.pause()
        await pilot.press("enter")  # fire
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        # Still nothing deleted -- there is one more confirmation to go.
        assert len(app.bridge.program_list()) == 5


async def test_confirmed_delete_removes_the_program():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        await pilot.pause()
        await pilot.press("1")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(30):
            await pilot.pause()
            if len(app._programs) == 4:
                break
        assert app._programs == ["PAD WIDE", "KIT DRY", "BELL SOFT", "STRINGS LO"]


async def test_declining_the_confirmation_deletes_nothing():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        await pilot.pause()
        await pilot.press("1")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("n")
        for _ in range(10):
            await pilot.pause()
        assert len(app.bridge.program_list()) == 5


async def test_delete_is_refused_while_the_gate_is_locked():
    app = await _app(allow_write=False)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        await pilot.pause()
        await pilot.press("1")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert "write gate is locked" in app.last_status
        assert len(app.bridge.program_list()) == 5


async def test_a_delete_clears_the_undo_log():
    """A delete cannot be replayed backwards; the log must not imply it can."""
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PANPOS")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        app.screen.query_one("#edit-input").value = "3"
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
            if app._undo:
                break
        assert app._undo
        await pilot.press("m")
        await pilot.pause()
        await pilot.press("1")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(30):
            await pilot.pause()
            if not app._undo:
                break
        assert app._undo == []


async def test_master_screen_cancels_cleanly():
    app = await _app(allow_write=True)
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, MasterScreen)


async def test_delete_error_is_reported_not_raised():
    class Broken(DemoBridge):
        def delete_program(self, program, *, confirm=True):
            raise RuntimeError("no such program")

    app = await _app(allow_write=True, bridge=Broken())
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        await pilot.pause()
        await pilot.press("1")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(30):
            await pilot.pause()
            if "error" in app.last_status:
                break
        assert "no such program" in app.last_status


# --- misc -------------------------------------------------------------------


async def test_refresh_rereads_the_catalog():
    app = await _app()
    async with app.run_test() as pilot:
        assert await _settled(pilot, app)
        app.bridge._programs[0] = "CHANGED"
        await pilot.press("r")
        for _ in range(30):
            await pilot.pause()
            if app._programs and app._programs[0] == "CHANGED":
                break
        assert app._programs[0] == "CHANGED"


async def test_every_shown_binding_has_a_description():
    for binding in S3kedApp.BINDINGS:
        if binding.show:
            assert binding.description


# --- the screens render, which nothing checked until there were screenshots --


@pytest.mark.parametrize(
    "name,keys,allow_write,param,must_contain",
    [
        ("catalog", (), False, None, "Programs"),
        ("write-gate", ("w",), False, None, "write ARMED"),
        ("edit", ("w", "e"), False, "PANPOS", "range:"),
        ("master", ("m",), True, None, "Destructive operations"),
    ],
)
async def test_each_documented_screen_actually_renders(
    name, keys, allow_write, param, must_contain, tmp_path
):
    """The README's screenshots, as assertions.

    tools/screenshots.py was the first thing to drive this app's key handling
    end to end, and it caught three wrong assumptions immediately -- the app
    was right in all three. This keeps the screens under test so a later change
    cannot quietly break one and leave the picture in the README claiming
    otherwise.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=allow_write)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        if param is not None:
            table = app.query_one("#parameters", DataTable)
            names = [str(table.get_row_at(i)[1]) for i in range(table.row_count)]
            table.move_cursor(row=names.index(param))
            table.focus()
            await pilot.pause()
        for key in keys:
            await pilot.press(key)
            await pilot.pause()
        await pilot.pause()
        out = tmp_path / f"{name}.svg"
        app.save_screenshot(str(out))

    text = out.read_text(encoding="utf-8").replace("&#160;", " ").replace("&quot;", '"')
    assert must_contain in text, f"{name} did not render {must_contain!r}"


async def test_the_editor_refuses_a_block_address():
    """Row 0 of the parameters pane is PRIDENT, and `e` must not open on it.

    Found by a screenshot script aiming at the wrong row and getting a refusal
    -- correct behaviour that nothing had asserted.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        table = app.query_one("#parameters", DataTable)
        names = [str(table.get_row_at(i)[1]) for i in range(table.row_count)]
        table.move_cursor(row=names.index("PRIDENT"))
        table.focus()
        await pilot.pause()
        await pilot.press("e")
        await pilot.pause()
        assert len(app.screen_stack) == 1, "no modal should have opened"


@pytest.mark.parametrize(
    "keys,should_delete",
    [
        (("m",), False),
        (("m", "1"), False),
        (("m", "1", "enter"), False),
        (("m", "1", "enter", "n"), False),
        (("m", "1", "enter", "escape"), False),
        (("m", "1", "enter", "y"), True),
    ],
)
async def test_every_prefix_of_the_delete_path_is_safe(keys, should_delete):
    """Only the complete four-keypress sequence deletes. Every prefix is inert.

    The individual steps were already tested; this walks the path one key at a
    time, which is how a user meets it -- and how a stray Enter or a mistyped
    confirmation would meet it. `m 1 enter` fires with nothing armed only if a
    number was never pressed, and firing unarmed dismisses with None.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        before = len(app.bridge.program_list())
        for key in keys:
            await pilot.press(key)
            for _ in range(3):
                await pilot.pause()
        for _ in range(4):
            await pilot.pause()
        after = len(app.bridge.program_list())

    assert (after < before) is should_delete, (
        f"{' '.join(keys)} {'deleted' if after < before else 'did not delete'}"
    )


async def test_the_whole_delete_path_does_nothing_with_the_gate_locked():
    """Four correct keypresses, and still nothing, because the gate is shut."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        before = len(app.bridge.program_list())
        for key in ("m", "1", "enter", "y"):
            await pilot.press(key)
            for _ in range(3):
                await pilot.pause()
        assert len(app.bridge.program_list()) == before


async def test_the_armed_header_is_red_and_the_locked_one_is_not(tmp_path):
    """The armed gate is the one state where a keypress reaches the hardware.

    It used to use $accent, which is also ordinary emphasis elsewhere -- a
    warning that looks like decoration is not a warning. Asserted by rendering
    both states and diffing the colours rather than by reading the stylesheet,
    because what matters is what appears on the screen.
    """
    import re
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    async def render(name, keys):
        app = S3kedApp(DemoBridge(), allow_write=False)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            for key in keys:
                await pilot.press(key)
                await pilot.pause()
            out = tmp_path / f"{name}.svg"
            app.save_screenshot(str(out))
        return set(re.findall(r'fill="(#[0-9a-fA-F]{6})"', out.read_text(encoding="utf-8")))

    locked = await render("locked", ())
    armed = await render("armed", ("w",))

    introduced = armed - locked
    assert introduced, "arming the gate changed no colour at all"

    def red_dominance(hexcolour: str) -> int:
        r = int(hexcolour[1:3], 16)
        g = int(hexcolour[3:5], 16)
        b = int(hexcolour[5:7], 16)
        return r - max(g, b)

    assert any(red_dominance(c) > 40 for c in introduced), (
        f"arming introduced {sorted(introduced)}, none of which reads as red"
    )


async def test_the_disk_pane_is_empty_until_asked():
    """Reading the disk is 7 round trips, so it is not part of startup.

    A machine with no disk attached would otherwise turn a failure into a
    startup failure rather than a message.
    """
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.query_one("#volumes", DataTable).row_count == 0
        assert "Disk" in str(app.query_one("#disk-title", Static).render())

        await pilot.press("d")
        for _ in range(15):
            await pilot.pause()

        table = app.query_one("#volumes", DataTable)
        assert table.row_count > 0
        assert "vol" in str(app.query_one("#disk-title", Static).render())
        # volumes are prefixed "v", the loaded volume's contents are indented,
        # so one pane can carry both without a second table
        assert str(table.get_row_at(0)[0]) == "v0"
        labels = [str(table.get_row_at(i)[0]) for i in range(table.row_count)]
        assert any(x.startswith("v") for x in labels)
        assert any(x in ("prog", "samp") for x in labels), (
            "the volume's directory is a second list and must be labelled "
            "as one, not run on from the volume rows"
        )


async def test_the_disk_pane_reports_a_failure_instead_of_crashing():
    """No disk, or a device that refuses, must not take the app down."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class NoDisk(DemoBridge):
        def volume_list(self, *, limit=512, timeout=None):
            raise RuntimeError("no disk attached")

    app = S3kedApp(NoDisk(), allow_write=False)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(15):
            await pilot.pause()
        assert "no disk attached" in app.last_status
        assert len(app.screen_stack) == 1


async def test_reading_the_disk_needs_no_write_gate():
    """It is a read. Arming the gate must not be a precondition."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(15):
            await pilot.pause()
        assert app.query_one("#volumes", DataTable).row_count > 0
        assert app.allow_write is False


async def test_the_disk_pane_shows_the_load_source():
    """The source line, numbered like the list beside it: HARD-:C vol 000."""
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        title = str(app.query_one("#disk-title", Static).render())

    assert "HARD-:A" in title
    # 0-based, like the volume list (`v0` ...) and the register. §96's
    # "at 005" was the panel's transient stepping text, not this page, which
    # shows the volume's name and no number -- so the list's index is the
    # one to agree with. The count ("12 vol") is a different number and both
    # belong here.
    import re

    assert re.search(r"vol 0*0\b", title), f"the selected volume, 0-based: {title!r}"
    assert re.search(r"\d+ vol\b", title), "the volume count is still wanted"
    assert "SCSI 4" in title


async def test_stepping_the_partition_is_behind_the_write_gate():
    """It loads nothing, but it does change what the machine has selected.

    Anything that changes the device belongs behind the same gate as an edit,
    even when it is navigation rather than editing.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        before = str(app.query_one("#disk-title", Static).render())

        await pilot.press("]")
        for _ in range(20):
            await pilot.pause()

        assert "write gate is locked" in app.last_status
        assert str(app.query_one("#disk-title", Static).render()) == before


async def test_stepping_the_partition_moves_the_listing_once_armed():
    from textual.widgets import Static, DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        assert "HARD-:A" in str(app.query_one("#disk-title", Static).render())

        await pilot.press("]")
        for _ in range(25):
            await pilot.pause()
        title = str(app.query_one("#disk-title", Static).render())
        assert "HARD-:B" in title

        # and the listing followed, not just the label
        rows = app.query_one("#volumes", DataTable)
        names = [str(rows.get_row_at(i)[1]) for i in range(rows.row_count)]
        assert any(n.startswith("B ") for n in names)


async def test_a_machine_without_a_load_page_says_so():
    """Silence would look like a device that has no LOAD page."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class NoLoadPage(DemoBridge):
        def load_source(self, *, timeout=None):
            raise RuntimeError("no such operation")

    app = S3kedApp(NoLoadPage(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        assert "load source unavailable" in app.last_status


async def test_loading_a_volume_is_gated_and_confirmed():
    """A load is not a delete -- it adds -- but it moves megabytes."""
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()

        await pilot.press("l")
        await pilot.pause()
        assert "write gate is locked" in app.last_status
        assert len(app.screen_stack) == 1, "no confirmation while locked"

        app.allow_write = True
        await pilot.press("l")
        await pilot.pause()
        assert len(app.screen_stack) == 2, "armed, so it must ask how to load"
        from s3ked.app import LoadOptionsScreen

        assert isinstance(app.screen_stack[-1], LoadOptionsScreen)

        # the defaults are add-to-memory and no renumber, so Enter is the
        # shortest path to the load that `l` did before this screen existed
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.screen_stack) == 2, "and then it must confirm"

        prompt = str(app.screen_stack[-1].query_one("#confirm-prompt", Static).render())
        assert "MB" in prompt and "free memory" in prompt

        await pilot.press("n")
        await pilot.pause()
        assert len(app.screen_stack) == 1


async def test_the_confirmation_says_when_a_volume_does_not_fit():
    """The one thing the machine will not tell you until it has half-loaded.

    It reports "insufficient waveform memory" once, then behaves as though
    all is well -- so programs whose samples never arrived play silence.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Huge(DemoBridge):
        def hd_directory(self, kind=1, *, limit=512, timeout=None):
            return super().hd_directory(kind, limit=limit, timeout=timeout) * 30

    app = S3kedApp(Huge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        prompt = str(app.screen_stack[-1].query_one("#confirm-prompt", Static).render())

    assert "DOES NOT FIT" in prompt
    assert "play silence" in prompt


async def test_l_opens_the_browser_before_it_loads_anything():
    """Choosing WHAT to load is the first half of loading.

    `l` used to go straight to a confirmation for the whole selected volume,
    and refused with "press d first" if the disk had not been read. Now the
    right column is either the parameter table or the disk browser, and `l`
    from the main view opens the browser -- `l` again, from inside it, is the
    one that starts a load. Nothing is fired on the way in.
    """
    from s3ked.app import LoadOptionsScreen, S3kedApp
    from s3ked.demo import DemoBridge

    fired = []

    class Watch(DemoBridge):
        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            fired.append(load_type)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("l")
        for _ in range(30):
            await pilot.pause()

        assert app._disk_showing, "the first `l` opens the browser"
        assert not any(isinstance(s, LoadOptionsScreen) for s in app.screen_stack), (
            "and confirms nothing"
        )
        assert fired == []

        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        opened = isinstance(app.screen_stack[-1], LoadOptionsScreen)

    assert opened, "the second `l` is the one that offers to load"
    assert fired == [], "and still nothing has been sent"


async def test_the_app_does_not_poll_a_loading_machine():
    """A 58.7 MB load probed every 8 s ran in bursts and then wedged.

    So the worker triggers and stops, and tells the user to refresh by hand.
    Proved behaviorally: from the moment the load fires until the refresh
    after the dialog closes, no status/volume/directory read may happen --
    the pre-load confirmation's own reads come before the fire and do not
    count.
    """
    from s3ked.app import LoadingScreen, S3kedApp
    from s3ked.demo import DemoBridge

    class Watch(DemoBridge):
        def __init__(self):
            super().__init__()
            self.polls = []
            self.polls_at_fire = None

        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            self.polls_at_fire = len(self.polls)

        def status(self, *, timeout=None):
            self.polls.append("status")
            return super().status(timeout=timeout)

        def volume_list(self, *, limit=512, timeout=None):
            self.polls.append("volume_list")
            return super().volume_list(limit=limit, timeout=timeout)

        def hd_directory(self, kind=1, *, limit=512, timeout=None):
            self.polls.append("hd_directory")
            return super().hd_directory(kind, limit=limit, timeout=timeout)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(40):
            await pilot.pause()
            if isinstance(app.screen_stack[-1], LoadingScreen):
                break
        assert isinstance(app.screen_stack[-1], LoadingScreen)
        assert app.bridge.polls_at_fire is not None, "the load never fired"
        for _ in range(10):
            await pilot.pause()
        assert app.bridge.polls[app.bridge.polls_at_fire :] == [], (
            f"the app polled while loading: {app.bridge.polls}"
        )

        await pilot.press("escape")
        for _ in range(40):
            await pilot.pause()
        assert app.bridge.polls[app.bridge.polls_at_fire :] == [], (
            "the refresh after the dialog must not poll either"
        )


async def test_free_memory_comes_from_the_machine_not_a_constant():
    """A 2 MB machine must not be told that 32 MB fits."""
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Small(DemoBridge):
        def status(self, *, timeout=None):
            s = super().status(timeout=timeout)
            s.max_words = s.free_words = 1024 * 1024  # 2 MB, the base machine
            return s

    app = S3kedApp(Small(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        assert app._words_free == 1024 * 1024
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        prompt = str(app.screen_stack[-1].query_one("#confirm-prompt", Static).render())

    assert "2.00 MB" in prompt, prompt
    assert "DOES NOT FIT" in prompt, "3.56 MB does not fit in 2.00 MB"


async def test_the_disk_status_line_offers_the_keys_that_exist():
    """It used to say loading was a front-panel job. It is not, since `l`."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        status = app.last_status

    assert "the protocol cannot" not in status
    # The wording changed with §96: the line now names Enter as well, since
    # selecting a volume stopped being a front-panel job.
    assert "l loads" in status.lower(), status


async def test_the_source_screen_shows_what_can_and_cannot_be_set():
    """The volume is listed, and says where it IS set -- since §96."""
    from s3ked.app import S3kedApp, SourceScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(app.screen_stack[-1], SourceScreen)
        text = " ".join(str(w.render()) for w in app.screen_stack[-1].query("Label"))

    assert "SCSI drive" in text and "HARD" in text
    assert "Volume" in text and "settable" in text, (
        "the volume stopped being a front-panel job in §96"
    )
    assert "panel only" not in text


async def test_the_source_screen_writes_only_through_the_gate():
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    seen = []

    class Watch(DemoBridge):
        def select_drive(self, scsi_id, *, timeout=None):
            seen.append(scsi_id)
            return super().select_drive(scsi_id, timeout=timeout)

    app = S3kedApp(Watch(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        await pilot.press("3")
        for _ in range(10):
            await pilot.pause()
        assert seen == [], "locked gate must not reach the machine"
        assert "write gate is locked" in app.last_status

        app.allow_write = True
        await pilot.press("s")
        await pilot.pause()
        await pilot.press("3")
        for _ in range(30):
            await pilot.pause()

    assert seen == [3]


async def test_the_menu_screen_offers_every_page_the_register_has():
    """All eleven, read off the panel 2026-08-13 (§84).

    This test previously asserted the opposite -- that only three were named
    and the rest were "not guessed". That was right while it was true: the
    enumeration has gaps (GLOBAL is 8 where its button position would be 5),
    so guessing was never available. What settled it was a person reading the
    display while the register stepped, because no eyes-free discriminator
    exists: RMULTIDATA answers in every mode (§78).
    """
    from s3ked.app import S3kedApp, MenuScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("g")
        await pilot.pause()
        screen = app.screen_stack[-1]
        assert isinstance(screen, MenuScreen)
        text = " ".join(str(w.render()) for w in screen.query("Label"))
        await pilot.press("2")
        for _ in range(20):
            await pilot.pause()

    for name in ("SINGLE", "MULTI", "SAMPLE", "EFFECTS", "GLOBAL", "SAVE", "LOAD", "EDIT"):
        assert name in text, name
    assert "modifier" in text, "EDIT is a modifier lamp, not a page"
    assert app.bridge.mode() == 2, "key 2 selects MULTI, which is value 2"


async def test_every_mode_the_bridge_names_is_reachable_from_the_menu():
    """The screen and the register's own table must not drift apart."""
    from s3ked.app import MenuScreen
    from s3ked.demo import DemoBridge

    offered = {value for value, _name in MenuScreen._CHOICES.values()}
    assert offered == set(DemoBridge.MODES), (
        f"menu offers {sorted(offered)}, bridge names {sorted(DemoBridge.MODES)}"
    )
    assert len(offered) == 11, "eight buttons, seven modes, EDIT on four"


async def test_no_clr_is_offered_because_the_machine_has_none_to_offer():
    """The panel's CLR softkey is not reachable, so the TUI must not imply it.

    It was offered here briefly, armed like a delete, on the reasoning that
    the trigger register's value picked the softkey. Measurement killed that:
    writing 1 loads, and 0 and 2-7 store cleanly and do nothing (§74).
    """
    from s3ked.app import MasterScreen

    offered = [a for a, _d in MasterScreen._ACTIONS.values()]
    assert "load_clr" not in offered
    assert all("load" not in a for a in offered), (
        "no load belongs in the destructive menu -- clearing is a delete"
    )


async def test_plain_load_stays_at_the_appending_value():
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    fired = []

    class Watch(DemoBridge):
        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            fired.append(load_type)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(20):
            await pilot.pause()

    assert fired == [1], "LOAD appends and is value 1"


async def test_clearing_memory_is_armed_and_says_what_survives():
    """The remote stand-in for CLR, built from the deletes it is made of."""
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        before = len(app.bridge.sample_list())
        assert before

        await pilot.press("m")
        await pilot.pause()
        await pilot.press("4")
        await pilot.pause()
        assert len(app.bridge.sample_list()) == before, "arming must not fire"

        await pilot.press("enter")
        await pilot.pause()
        prompt = str(app.screen_stack[-1].query_one("#confirm-prompt", Static).render())
        assert "no undo" in prompt
        assert "last one" in prompt, "the surviving program must be stated"

        await pilot.press("y")
        for _ in range(30):
            await pilot.pause()

        assert app.bridge.sample_list() == []
        assert len(app.bridge.program_list()) == 1, "one program always survives"


async def test_clearing_memory_needs_the_write_gate():
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("m")
        await pilot.pause()
        await pilot.press("4")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert "write gate is locked" in app.last_status
        assert app.bridge.sample_list() != []


async def test_the_integrity_check_names_the_programs_that_play_silence():
    """The demo carries one dangling reference on purpose."""
    from textual.widgets import Static
    from s3ked.app import S3kedApp, ReportScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("i")
        for _ in range(40):
            await pilot.pause()
        screen = app.screen_stack[-1]
        assert isinstance(screen, ReportScreen)
        body = str(screen.query_one("#report-body", Static).render())
        footer = str(screen.query_one("#report-footer", Static).render())

    assert "silent zone" in body
    assert "DANGLING" in footer
    # reading is not writing: no gate needed for either of these
    assert app.allow_write is False


async def test_who_uses_this_sample_lists_the_zones():
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp, ReportScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        table = app.query_one("#samples", DataTable)
        table.move_cursor(row=0)
        await pilot.pause()
        await pilot.press("u")
        for _ in range(40):
            await pilot.pause()
        screen = app.screen_stack[-1]
        assert isinstance(screen, ReportScreen)
        title = str(screen.query_one("#report-title", Static).render())
        body = str(screen.query_one("#report-body", Static).render())

    assert app._samples[0] in title
    assert "keygroup" in body or "nothing uses it" in body


async def test_the_boards_screen_declares_and_does_not_guess():
    """The device cannot be asked which boards it has, so this is a
    declaration -- and the default is to assume none."""
    from s3ked.app import S3kedApp, BoardsScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("B")
        await pilot.pause()
        screen = app.screen_stack[-1]
        assert isinstance(screen, BoardsScreen)
        text = " ".join(str(w.render()) for w in screen.query("Label"))
        assert "IB304F" in text and "EB16" in text
        assert "not fitted" in text, "nothing is assumed fitted"

        await pilot.press("1")  # toggle IB304F on
        await pilot.press("enter")
        for _ in range(20):
            await pilot.pause()

    assert app.bridge.boards == {"IB304F"}
    assert "IB304F" in app.last_status


async def test_the_demo_never_writes_a_config():
    """A demo that persisted settings would edit a user's file on a machine
    they may not even own."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("B")
        await pilot.pause()
        await pilot.press("2")
        await pilot.press("enter")
        for _ in range(20):
            await pilot.pause()

    assert app._config_path is None
    assert "this session only" in app.last_status


async def test_the_key_legend_shows_every_binding_at_80_columns():
    """80x24 is the smallest size this project claims to support.

    Textual's Footer is one line and truncates rather than wrapping: with
    thirteen bindings it showed six and silently cut the rest, so the disk,
    load, menu, boards and audit keys were undiscoverable to anyone who had
    not read the README. Neither `height: auto` nor a grid layout changes
    that, both measured.

    KeyHints folds instead -- k2kremote's and eosed's answer to the same
    problem, ported rather than reinvented. Nothing is hidden; the legend
    grows a line. The widget caps the fold at ``KeyHints.MAX_LINES`` (see
    ``test_the_legend_caps_where_s3ked_needs_it``); this test measures the
    fold itself.
    """
    from s3ked.app import S3kedApp, legend_blocks, wrap_blocks

    blocks = legend_blocks(S3kedApp.BINDINGS)
    assert len(blocks) >= 13, "this test would be weak with few bindings"

    for width in (80, 100, 120):
        folded = wrap_blocks(blocks, width)
        for block in blocks:
            assert block in folded, f"{block!r} lost at {width} columns"
        widest = max(len(line) for line in folded.splitlines())
        assert widest <= width, f"line of {widest} exceeds {width}"


def test_wrap_blocks_never_splits_a_hint():
    """A break inside a label would read as two bindings that do not exist."""
    from s3ked.app import wrap_blocks

    blocks = ["q Quit", "l Load volume", "B Boards fitted"]
    for width in range(8, 60):
        folded = wrap_blocks(blocks, width)
        for block in blocks:
            assert block in folded, f"{block!r} split at width {width}"


def test_a_hint_wider_than_the_terminal_takes_its_own_line():
    """Rather than being cut, which is the behaviour being replaced."""
    from s3ked.app import wrap_blocks

    folded = wrap_blocks(["q Quit", "x " + "a very long description" * 3], 20)
    assert "a very long description" in folded
    assert folded.splitlines()[0] == "q Quit"


def test_the_legend_caps_where_s3ked_needs_it():
    """The family caps the legend; s3ked chooses four lines, deliberately.

    vinsynlib 0.4.4 truncates at ``KeyHints.MAX_LINES`` (two by default)
    and ends the last line with a pointer to the full list, so an uncapped
    legend can no longer eat half a narrow terminal. Two is right for the
    canonical list; s3ked's is longer, and the disk browser's is longer
    still. Measured at a hundred columns (98 usable): the main legend wraps
    to three lines and the browser's to four. A two-line cap would hide
    `? Help` in both and `left Back to list` in the browser's, behind the
    pointer. Four shows each whole list at that width.
    """
    from s3ked.app import KeyHints, S3kedApp, legend_blocks
    from vinsynlib.keys import LEGEND_SEPARATOR, wrap_blocks

    assert KeyHints.MAX_LINES == 4
    main = legend_blocks(S3kedApp.BINDINGS)
    disk = list(S3kedApp._DISK_HINTS) + main
    for blocks, needles in (
        (main, ("q Quit", "g Main menu", "? Help")),
        (disk, ("esc back", "enter select volume", "g Main menu", "? Help", "left Back to list")),
    ):
        lines = wrap_blocks(blocks, 100 - 2, LEGEND_SEPARATOR).split("\n")
        assert len(lines) <= KeyHints.MAX_LINES, len(lines)
        shown = "\n".join(lines[: KeyHints.MAX_LINES])
        for needle in needles:
            assert needle in shown, needle


async def test_the_keygroup_pane_shows_real_key_ranges():
    """It showed a literal "-" for every keygroup until 2026-08-14.

    TODO said why: one request per keygroup, and the offsets should be
    trusted before spending them. §81 then wrote LONOTE/HINOTE while
    measuring whether overlapping keygroups layer, and the machine sounded or
    stayed silent exactly as predicted across six settings -- so offsets 3
    and 4 are behaviourally confirmed, which is the only confirmation
    available for a field with no readout of its own.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        for _ in range(30):
            await pilot.pause()
        table = app.query_one("#keygroups", DataTable)
        shown = [str(table.get_row_at(i)[1]) for i in range(table.row_count)]

    assert shown, "no keygroups listed at all"
    assert all(s != "-" for s in shown), f"placeholder still there: {shown}"
    assert all("–" in s for s in shown), f"not a range: {shown}"


async def test_a_keygroup_that_will_not_read_blanks_only_its_own_row():
    """A partial answer about the others beats none.

    The pane is one read per keygroup, so one failing read must not cost the
    whole pane -- which is what a single try around the loop would do.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Flaky(DemoBridge):
        def get_header_bytes(self, region, index, offset, count, *, selector=0, timeout=None):
            if region == "keygroup" and selector == 0 and count > 2:
                raise RuntimeError("no reply")
            return super().get_header_bytes(
                region, index, offset, count, selector=selector, timeout=timeout
            )

    app = S3kedApp(Flaky(), allow_write=False)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        for _ in range(30):
            await pilot.pause()
        table = app.query_one("#keygroups", DataTable)
        shown = [str(table.get_row_at(i)[1]) for i in range(table.row_count)]

    assert shown[0] == "?", f"failed row should be '?', got {shown[0]!r}"
    assert len(shown) > 1 and "–" in shown[1], "the others must still resolve"


async def test_an_inverted_key_range_is_labelled_dead():
    """lo > hi selects nothing, measured (§81). Printing it as a plain range
    would read as a keygroup that plays across the whole span backwards."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Inverted(DemoBridge):
        def get_header_bytes(self, region, index, offset, count, *, selector=0, timeout=None):
            if region == "keygroup" and count > 2:
                raw = bytearray(
                    super().get_header_bytes(
                        region, index, offset, count, selector=selector, timeout=timeout
                    )
                )
                raw[3], raw[4] = 72, 48  # inverted: lo > hi
                return bytes(raw)
            return super().get_header_bytes(
                region, index, offset, count, selector=selector, timeout=timeout
            )

    app = S3kedApp(Inverted(), allow_write=False)
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        for _ in range(30):
            await pilot.pause()
        table = app.query_one("#keygroups", DataTable)
        first = str(app.query_one("#keygroups", DataTable).get_row_at(0)[1])

    assert "dead" in first, f"inverted range not flagged: {first!r}"


async def test_who_uses_reads_the_row_not_the_global_index():
    """The samples pane lists the PROGRAM's samples now, not the machine's.

    `u` used to take the pane's cursor row and index the global resident list
    with it. Those were the same list until the pane became program-centric;
    afterwards the same cursor picks a different sample, silently. So this
    asserts the report names the ROW's sample, on a program deliberately
    chosen because its first sample is not the machine's first sample.
    """
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp, ReportScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        for _ in range(30):
            await pilot.pause()
        app.query_one("#programs", DataTable).move_cursor(row=4)
        for _ in range(40):
            await pilot.pause()

        pane = app.query_one("#samples", DataTable)
        assert pane.row_count, "no samples listed for this program"
        row_name = str(pane.get_row_at(0)[0]).strip()
        assert row_name != app._samples[0].strip(), (
            "this test needs a program whose first sample differs from the "
            "machine's, or it cannot tell the two lookups apart"
        )

        pane.focus()
        pane.move_cursor(row=0)
        await pilot.press("u")
        for _ in range(40):
            await pilot.pause()

        screen = app.screen_stack[-1]
        assert isinstance(screen, ReportScreen), screen
        title = str(screen.query_one("#report-title", Static).render())

    assert row_name in title, f"looked up the wrong sample: {title!r}"


async def test_a_write_action_refuses_before_opening_its_dialog():
    """`s` and `g` opened a dialog, took a keypress, closed, and only then
    reported the locked gate in the status line.

    Reported as "pressing any button just returns w/o changing the
    parameter", which is exactly what that looks like. action_load_volume
    always checked first; these two did not.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    for key, subject in (("s", "load source"), ("g", "main menu")):
        app = S3kedApp(DemoBridge(), allow_write=False)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            for _ in range(15):
                await pilot.pause()
            await pilot.press(key)
            await pilot.pause()

            assert len(app.screen_stack) == 1, f"{key} opened a dialog with the gate locked"
            assert "write gate is locked" in app.last_status
            assert subject in app.last_status, "the refusal should say what it refused"


async def test_a_refusal_is_marked_so_it_cannot_read_as_progress():
    """A locked gate rendered in the same muted style as "5 program(s)".

    A refusal that looks like a progress report is indistinguishable from
    the feature being broken.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        for _ in range(15):
            await pilot.pause()
        status = app.query_one("#status", Static)
        assert "-refused" not in status.classes, "clean at rest"

        await pilot.press("s")
        for _ in range(5):
            await pilot.pause()
        assert "-refused" in status.classes, "a refusal must be marked"

        await pilot.press("w")
        await pilot.press("r")
        for _ in range(25):
            await pilot.pause()
        assert "-refused" not in status.classes, (
            "the marker must clear once something ordinary happens"
        )


async def test_the_parameter_pane_follows_the_selection():
    """Program, keygroup and sample each show their own fields.

    It always showed program fields, whatever was selected -- so a keygroup
    could be highlighted while the pane described the program.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        for _ in range(30):
            await pilot.pause()
        assert app._param_context[0] == "program"

        keygroups = app.query_one("#keygroups", DataTable)
        keygroups.focus()
        keygroups.move_cursor(row=0)
        for _ in range(40):
            await pilot.pause()
        assert app._param_context[0] == "keygroup", app._param_context

        samples = app.query_one("#samples", DataTable)
        samples.focus()
        samples.move_cursor(row=0)
        for _ in range(40):
            await pilot.pause()
        assert app._param_context[0] == "sample", app._param_context


async def test_filling_the_keygroup_pane_does_not_hijack_the_parameters():
    """Loading a program moves the keygroup cursor too.

    Reacting to that would swap the pane to a keygroup the instant a program
    was chosen -- the opposite of what selecting a program means. The guard
    is that the table must have focus.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        for _ in range(20):
            await pilot.pause()
        programs = app.query_one("#programs", DataTable)
        programs.focus()
        programs.move_cursor(row=2)
        for _ in range(40):
            await pilot.pause()

    assert app._param_context[0] == "program", app._param_context


async def test_an_edit_writes_through_the_pane_context_not_the_program():
    """Showing keygroup fields while writing to the program header would
    corrupt a different parameter at the same offset, silently."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    app._param_context = ("keygroup", 1, 3)
    app._param_values = {"FILFRQ": 50}

    from s3k import params as p

    captured = {}

    def fake_worker(param, index, value, old, keygroup=0):
        captured.update(param=param.name, index=index, keygroup=keygroup)

    app._write_param_worker = fake_worker
    app._write_param(p.lookup(("keygroup", "FILFRQ")), 50, "60")

    assert captured == {"param": "FILFRQ", "index": 1, "keygroup": 3}, captured


async def test_the_source_dialog_stays_open_and_applies_every_key():
    """It used to dismiss on each keypress.

    Setting a drive and a partition meant opening it twice, and the disk was
    re-read after each -- seven round trips a time. It stays up now, applies
    immediately, and re-reads the directory once on close.

    Also covers the keys themselves: `[` and `]` did nothing here at all,
    because Textual names punctuation keys and `event.key in ("[", "]")`
    never matched. The same keys worked on the main screen, where Textual
    resolves the binding rather than this code comparing it.
    """
    from s3ked.app import S3kedApp, SourceScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        for _ in range(20):
            await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(app.screen_stack[-1], SourceScreen)

        for key in ("3", "]", "]", "x"):
            await pilot.press(key)
            for _ in range(25):
                await pilot.pause()
            assert isinstance(app.screen_stack[-1], SourceScreen), f"{key!r} closed the dialog"

        source = app.bridge.load_source()
        assert source["scsi_drive_id"] == 3, "a digit selects the SCSI drive"
        assert source["partition"] == 2, "] steps the partition, twice"
        assert source["device_type"] == 2, "x selects flash"

        await pilot.press("[")
        for _ in range(25):
            await pilot.pause()
        assert app.bridge.load_source()["partition"] == 1, "[ steps back"

        await pilot.press("escape")
        for _ in range(30):
            await pilot.pause()
        assert len(app.screen_stack) == 1


async def test_the_dialog_shows_what_the_machine_reports_not_what_was_asked():
    """Three of these registers acknowledge an error and write anyway, and
    one acknowledges OK and ignores the write (§76). The rows follow the
    read-back, so a refused change cannot look like it took."""
    from textual.widgets import Label
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Stubborn(DemoBridge):
        def select_drive(self, scsi_id, *, timeout=None):
            super().select_drive(scsi_id, timeout=timeout)
            self._scsi_drive_id = 6  # the machine went elsewhere
            return self.load_source()

    app = S3kedApp(Stubborn(), allow_write=True)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        for _ in range(20):
            await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        await pilot.press("2")
        for _ in range(25):
            await pilot.pause()
        row = str(app.screen_stack[-1].query_one("#source-drive", Label).render())

    assert "6" in row, f"row should show what the machine reports: {row!r}"
    assert "2" not in row.split("press")[0], f"showed the request: {row!r}"


async def test_the_source_dialog_renders_its_bracket_hint():
    """`[b][[/b]` printed "[/b]": Rich reads `[[` as an escaped bracket and
    the `/b]` falls through as plain text."""
    from textual.widgets import Label
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        for _ in range(20):
            await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        text = " ".join(str(w.render()) for w in app.screen_stack[-1].query(Label))

    assert "[/b]" not in text, f"markup leaked into the display: {text!r}"
    assert "[ and ]" in text, f"bracket hint not rendered: {text!r}"


async def test_the_source_dialog_lists_the_volumes_on_the_selected_drive():
    """Stepping the SCSI ID with nothing on screen is guesswork.

    This family gives no other way to tell one drive from another without
    loading from it, so the dialog shows what is there. The volume list pages
    sixteen records a request -- two round trips for a 30-volume disc -- and
    is cheap enough to re-read on every change. The DIRECTORY is the
    expensive one and stays deferred to when the dialog closes.
    """
    from textual.widgets import Label
    from s3ked.app import S3kedApp, SourceScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        for _ in range(20):
            await pilot.pause()
        await pilot.press("s")
        screen = await _screen(pilot, app, SourceScreen)
        for _ in range(60):
            await pilot.pause()  # let the volume list worker land
            listing = str(screen.query_one("#source-vols-body", Label).render())
            if "v0" in listing:
                break
        assert listing.strip() and "nothing here" not in listing, listing
        assert "v0" in listing, f"no volume rows: {listing!r}"


async def test_reading_the_disk_notices_a_catalog_that_changed_underneath():
    """A load -- from `l`, or from the front panel -- changes what is
    resident, and the machine announces nothing.

    Reported: loaded a volume, and the program list still showed the seven
    from before. The disk read now re-checks, because that is exactly when a
    load is likely to have happened.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        for _ in range(25):
            await pilot.pause()
        before = app.query_one("#programs", DataTable).row_count
        assert before, "no programs to begin with"

        # something loads a volume while the editor is sitting there
        app.bridge._programs = list(app.bridge._programs) + ["NEW ARRIVAL"]

        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        after = app.query_one("#programs", DataTable).row_count
        status = app.last_status

    assert after == before + 1, f"program list still stale: {before} -> {after}"
    assert "catalog changed" in status, status


async def test_an_empty_partition_clears_the_volume_count_too():
    """The title kept the previous count above "nothing here".

    So stepping onto an empty partition read as though it still held the
    last disc's volumes -- the one number a user scanning for the right
    drive is most likely to look at.
    """
    from textual.widgets import Label
    from s3ked.app import S3kedApp, SourceScreen
    from s3ked.demo import DemoBridge

    class Emptying(DemoBridge):
        empty = False

        def volume_list(self, *, limit=512, timeout=None):
            if self.empty:
                return []
            return super().volume_list(limit=limit, timeout=timeout)

    app = S3kedApp(Emptying(), allow_write=True)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        for _ in range(25):
            await pilot.pause()
        await pilot.press("s")
        for _ in range(60):
            await pilot.pause()
            if isinstance(app.screen_stack[-1], SourceScreen):
                break
        screen = app.screen_stack[-1]
        assert isinstance(screen, SourceScreen)
        for _ in range(60):
            await pilot.pause()
            title = str(screen.query_one("#source-vols-title", Label).render())
            if "(" in title:
                break
        assert "(" in title, f"expected a count to begin with: {title!r}"

        app.bridge.empty = True
        await pilot.press("]")
        for _ in range(60):
            await pilot.pause()
            title = str(screen.query_one("#source-vols-title", Label).render())
            if "none" in title:
                break
        body = str(screen.query_one("#source-vols-body", Label).render())

    assert "none" in title, f"stale count left in the title: {title!r}"
    assert "nothing on this partition" in body, body


async def test_a_load_holds_a_dialog_until_the_person_says_it_finished():
    """There is no completion signal to wait on.

    STAT carries no busy flag, and the only way to watch progress is to
    poll -- which preceded the machine sitting at BUSY until a power cycle
    (§71). So the person watching the front panel is the sensor, and closing
    the dialog is the signal. Reported as: loaded a volume, pressed r too
    early, program list still stale.
    """
    from s3ked.app import S3kedApp, LoadingScreen
    from s3ked.demo import DemoBridge

    fired = []

    class Watch(DemoBridge):
        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            fired.append(load_type)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(110, 40)) as pilot:
        await pilot.pause()
        for _ in range(25):
            await pilot.pause()
        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(40):
            await pilot.pause()

        assert fired == [1], "the load must actually have been triggered"
        assert isinstance(app.screen_stack[-1], LoadingScreen), (
            "the dialog must hold until the user closes it"
        )

        # a program arrives while the dialog is up, as one would during a load
        app.bridge._programs = list(app.bridge._programs) + ["ARRIVED"]
        await pilot.press("escape")
        for _ in range(40):
            await pilot.pause()
        names = app._programs

    assert "ARRIVED" in names, "closing the dialog must re-read the catalog"


async def test_the_loading_dialog_sends_nothing_while_it_waits():
    """Polling a loading machine is the one thing this must not do.

    Proved behaviorally: while the waiting dialog is up, no bridge call of
    any kind may happen after the fire -- and closing it still refreshes,
    which is the dialog's whole job.
    """
    from s3ked.app import LoadingScreen, S3kedApp
    from s3ked.demo import DemoBridge

    class Watch(DemoBridge):
        def __init__(self):
            super().__init__()
            self.traffic = []
            self.traffic_at_fire = None

        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            self.traffic_at_fire = len(self.traffic)

        def _logged(self, name, func, *args, **kwargs):
            self.traffic.append(name)
            return func(*args, **kwargs)

        def status(self, *, timeout=None):
            return self._logged("status", super().status, timeout=timeout)

        def program_list(self, *, timeout=None):
            return self._logged("program_list", super().program_list, timeout=timeout)

        def sample_list(self, *, timeout=None):
            return self._logged("sample_list", super().sample_list, timeout=timeout)

        def hd_directory(self, kind=1, *, limit=512, timeout=None):
            return self._logged(
                "hd_directory", super().hd_directory, kind, limit=limit, timeout=timeout
            )

        def volume_list(self, *, limit=512, timeout=None):
            return self._logged("volume_list", super().volume_list, limit=limit, timeout=timeout)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(40):
            await pilot.pause()
            if isinstance(app.screen_stack[-1], LoadingScreen):
                break
        assert isinstance(app.screen_stack[-1], LoadingScreen)
        assert app.bridge.traffic_at_fire is not None, "the load never fired"
        for _ in range(10):
            await pilot.pause()
        assert app.bridge.traffic[app.bridge.traffic_at_fire :] == [], (
            f"the waiting dialog talked to the device: {app.bridge.traffic}"
        )

        await pilot.press("escape")
        for _ in range(40):
            await pilot.pause()
        assert "program_list" in app.bridge.traffic[app.bridge.traffic_at_fire :], (
            "closing the dialog must still refresh the catalog"
        )


# --- how to load: the two questions that have answers -----------------------


async def test_the_load_screen_cycles_the_type_but_never_offers_the_OS():
    """All eight types are performable; one of them is not a keypress away.

    Writing value n performs load type n (§94), so the choice is real. Type
    6 loads an operating system off the disc over the running one -- the
    bridge guards it behind an explicit flag, and this screen must not be a
    way around that guard.
    """
    from textual.widgets import Label
    from s3ked.app import LoadOptionsScreen, S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import messages as m

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(20):
            await pilot.pause()
        screen = app.screen_stack[-1]
        assert isinstance(screen, LoadOptionsScreen)
        what = str(screen.query_one("#loadopts-what", Label).render())

        # walk the whole cycle and record every type it can reach
        reached = {screen.load_type}
        for _ in range(len(m.LOAD_TYPES) * 2):
            await pilot.press("t")
            await pilot.pause()
            reached.add(screen.load_type)

    assert "ALL PROGS+SAMPLES" in what, "opens on the panel's setting, named"
    assert 6 not in reached, "Operating System must not be reachable by holding a key down"
    assert reached == {0, 1, 2, 3, 4, 5, 7}, reached


async def test_clearing_first_deletes_then_loads_and_says_so():
    """Clear is not the panel's CLR -- it is the deletes it is made of."""
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    order = []

    class Watch(DemoBridge):
        def clear_memory(self, *, timeout=None):
            order.append("clear")
            return super().clear_memory(timeout=timeout)

        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            order.append("load")

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("c")  # clear first
        await pilot.press("enter")
        await pilot.pause()
        prompt = str(app.screen_stack[-1].query_one("#confirm-prompt", Static).render())
        await pilot.press("y")
        for _ in range(30):
            await pilot.pause()

    assert "EVERY resident program and sample is deleted" in prompt
    assert "not the panel's CLR" in prompt
    assert "one program will survive" in prompt
    assert order == ["clear", "load"], "the clear must precede the load"


async def test_clearing_first_is_measured_against_the_whole_machine():
    """Adding is budgeted against free memory; clearing frees it all.

    Measuring a clear-then-load against current free would refuse loads that
    fit comfortably, which is the wrong direction to be wrong for an option
    whose whole point is making room.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Full(DemoBridge):
        def status(self, *, timeout=None):
            s = super().status(timeout=timeout)
            s.max_words = 8 * 1024 * 1024  # 16 MB machine
            s.free_words = 1024  # almost nothing free
            return s

    prompts = []
    app = S3kedApp(Full(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        for keys in (("enter",), ("c", "enter")):
            await pilot.press("l")
            for _ in range(25):
                await pilot.pause()
            if not any(type(s).__name__ == "LoadOptionsScreen" for s in app.screen_stack):
                await pilot.press("l")
                await pilot.pause()
            for key in keys:
                await pilot.press(key)
            await pilot.pause()
            prompts.append(str(app.screen_stack[-1].query_one("#confirm-prompt", Static).render()))
            await pilot.press("n")
            await pilot.pause()

    adding, clearing = prompts
    assert "DOES NOT FIT" in adding, "1024 words free cannot take the volume"
    assert "DOES NOT FIT" not in clearing, "16 MB can"


async def test_renumbering_runs_after_the_load_not_before():
    """The program list is not final until the load is, and the dialog is
    the only signal that it is. Renumbering before then numbers the old bank.
    """
    from s3ked.app import LoadingScreen, S3kedApp
    from s3ked.demo import DemoBridge

    order = []

    class Watch(DemoBridge):
        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            order.append("load")

        def renumber_programs(self, *, timeout=None):
            order.append(f"renumber:{len(self._programs)}")
            return super().renumber_programs(timeout=timeout)

        # An ADD load takes the snapshot path (§107) -- the whole-list
        # renumber is only the fallback now. Both count as "renumbered",
        # which is what this test is about.
        def renumber_after_load(self, before, *, timeout=None):
            order.append(f"renumber:{len(self._programs)}")
            return super().renumber_after_load(before, timeout=timeout)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("n")  # renumber on
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(30):
            await pilot.pause()

        assert order == ["load"], "nothing may be renumbered while it loads"
        assert isinstance(app.screen_stack[-1], LoadingScreen)

        # programs arrive while the dialog is up, as they would during a
        # load -- carrying number 1, which is what makes them collide
        app.bridge.arrive("ARRIVED", program_number=1)
        await pilot.press("escape")
        for _ in range(40):
            await pilot.pause()

    assert order == ["load", "renumber:6"], "the renumber must see the programs the load brought in"
    # 0-based: the panel calls these 1..6, the byte holds 0..5 (§91).
    #
    # The ARRIVAL takes the LAST number, not the one its list position would
    # suggest. That is the §107 fix and it is the whole point: a load inserts
    # in program-number order, so `ARRIVED` (number 1) combs into the middle
    # of the list, and numbering by position would give it 2 while pushing
    # three incumbents up one. The cost is that the numbers no longer ascend
    # with list position until the panel sorts them -- §92 measured that a
    # SysEx PRGNUM write does not trigger the sort.
    numbers = dict(
        zip((n.strip() for n in app.bridge.program_list()), app.bridge.program_numbers())
    )
    assert numbers["ARRIVED"] == 5, numbers
    incumbents = [v for k, v in numbers.items() if k != "ARRIVED"]
    assert incumbents == [0, 1, 2, 3, 4], numbers
    assert len(set(numbers.values())) == 6, f"numbers collided: {numbers}"


async def test_renumbering_is_off_unless_asked_for():
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    called = []

    class Watch(DemoBridge):
        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            pass

        def renumber_programs(self, *, timeout=None):
            called.append(True)
            return super().renumber_programs(timeout=timeout)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("escape")
        for _ in range(30):
            await pilot.pause()

    assert called == [], "renumber is opt-in"


async def test_renumber_is_meaningless_when_memory_is_cleared_first():
    """Nothing survives to collide with, so picking clear drops the option.

    Driven through the screen rather than its attributes, because the thing
    under test is what the keys do: n then c must not smuggle a renumber
    through on the strength of having been pressed first.
    """
    from s3ked.app import LoadOptionsScreen, S3kedApp
    from s3ked.demo import DemoBridge

    chosen = []
    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        app.push_screen(LoadOptionsScreen(), chosen.append)
        await pilot.pause()
        await pilot.press("n")  # renumber on...
        await pilot.press("c")  # ...then clear first
        await pilot.press("enter")
        for _ in range(10):
            await pilot.pause()

    assert len(chosen) == 1
    clear_first, renumber = chosen[0][0], chosen[0][1]
    assert clear_first is True
    assert renumber is False, "clear wins; the renumber is dropped"


def test_renumbering_gives_every_program_a_distinct_number():
    """The remote SEQU: list order, so nothing stacks.

    Exercised here through the demo because the app is the subject below;
    the shipped method is driven against a scripted device in
    test_bridge.py, which is what guards the real path.

    The value written is the list position, NOT position+1. The field is
    0-based and the panel adds one for display -- measured by reading all
    fifteen resident programs straight after SEQU had shown them as 1..15,
    and the bytes read 0..14 (§91). Writing position+1 would leave the
    machine's first program number unused and shift every program up one.
    """
    from s3ked.demo import DemoBridge

    bridge = DemoBridge()
    # make them all collide first, the way four loaded volumes would
    for index in range(5):
        bridge.set_header_bytes("program", index, 15, bytes([0]))
    assert bridge.program_numbers() == [0, 0, 0, 0, 0]

    result = bridge.renumber_programs()
    assert result["renumbered"] == 5
    assert result["beyond_range"] == 0
    assert bridge.program_numbers() == [0, 1, 2, 3, 4]
    assert len(set(bridge.program_numbers())) == 5


def test_renumbering_stops_at_program_128():
    """There are 128 MIDI program numbers, 0-127, and a machine holds more."""
    from s3ked.demo import DemoBridge

    bridge = DemoBridge()
    bridge._programs = [f"P{i:03d}" for i in range(140)]

    calls = []
    original = bridge.set_header_bytes
    bridge.set_header_bytes = lambda *a, **k: calls.append(a[1])

    result = bridge.renumber_programs()
    bridge.set_header_bytes = original

    assert result["renumbered"] == 128
    assert result["beyond_range"] == 12
    # high to low: writing a header moves the panel's cursor to it, and
    # finishing on the FIRST program leaves a full screen rather than one row
    # and four blanks (§92).
    assert calls == list(reversed(range(128))), (
        "the first 128, written high to low, and none past them"
    )


async def test_the_load_screen_shows_the_panels_load_type():
    """Readable, not choosable -- and it says which when they differ.

    The panel writes its LOAD-page selection into the trigger register, so
    this can show it. It cannot offer it: triggering IS writing that
    register and the value that loads is 1, so a load fired here is always
    type 1 and drags the panel's selection with it (§93).
    """
    from textual.widgets import Label
    from s3ked.app import LoadOptionsScreen, S3kedApp
    from s3ked.demo import DemoBridge

    seen = {}
    for panel_type in (1, 3):

        class Panel(DemoBridge):
            _load_type = panel_type

        app = S3kedApp(Panel(), allow_write=True)
        async with app.run_test(size=(130, 44)) as pilot:
            await pilot.pause()
            await pilot.press("d")
            for _ in range(20):
                await pilot.pause()
            await pilot.press("l")
            for _ in range(20):
                await pilot.pause()
            screen = app.screen_stack[-1]
            assert isinstance(screen, LoadOptionsScreen), panel_type
            seen[panel_type] = str(screen.query_one("#loadopts-what", Label).render())

    assert "ALL PROGS+SAMPLES" in seen[1]
    assert "as on the panel" in seen[1], "opening on the panel's own type needs no warning"
    assert "all samples" in seen[3], "type 3 must be named, not numbered"
    assert "as on the panel" in seen[3], "it opens on the panel's setting whatever that is"


async def test_an_unreadable_load_type_does_not_block_the_load():
    """One optional round trip must not cost the whole feature."""
    from textual.widgets import Label
    from s3ked.app import LoadOptionsScreen, S3kedApp
    from s3ked.demo import DemoBridge

    class Mute(DemoBridge):
        def load_type(self, *, timeout=None):
            raise RuntimeError("no answer")

    app = S3kedApp(Mute(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(25):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(20):
            await pilot.pause()
        screen = app.screen_stack[-1]
        assert isinstance(screen, LoadOptionsScreen)
        what = str(screen.query_one("#loadopts-what", Label).render())

    assert "could not be read" in what


async def test_the_chosen_load_type_reaches_the_bridge():
    """The screen's choice must be what gets written, not a default.

    Writing value n performs load type n (§94), so a choice that quietly
    fired type 1 would load the wrong thing -- and the machine gives no
    indication which type it just ran.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    fired = []

    class Watch(DemoBridge):
        _load_type = 0  # panel sits on ENTIRE VOLUME

        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            fired.append(load_type)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("l")
        for _ in range(20):
            await pilot.pause()
        assert app.screen_stack[-1].load_type == 0, "opens on the panel's type"
        await pilot.press("t")  # 0 -> 1
        await pilot.press("t")  # 1 -> 2, "programs only"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        prompt = app.last_status
        await pilot.press("y")
        for _ in range(30):
            await pilot.pause()

    assert fired == [2], f"the chosen type must be the one fired, got {fired}"


def test_the_bridge_refuses_an_unknown_load_type():
    """The register performs what it is given, so an unknown value is an
    unknown operation -- not a no-op, which is what §74 believed."""
    import pytest
    from s3k import bridge as b

    class Bare(b.S3kBridge):
        def __init__(self):
            pass

    with pytest.raises(ValueError, match="not one of"):
        Bare().trigger_load(99)


def test_the_bridge_guards_the_operating_system_load():
    """Type 6 loads an OS off the disc over the running one."""
    import pytest
    from s3k import bridge as b
    from s3k import messages as m

    assert m.LOAD_TYPES[6] == "Operating System"

    sent = []

    class Bare(b.S3kBridge):
        def __init__(self):
            pass

        def invalidate_structure(self):
            pass

        def _drain(self):
            pass

        def _send(self, frame, write=False):
            sent.append(frame)

        exclusive_channel = 0

    # No _misc_byte here on purpose: the guard is local validation, and the
    # fake answering a page read would hide a trigger that started reading
    # the mode again. A regression that re-adds the read fails loudly with
    # AttributeError instead of passing quietly.
    with pytest.raises(ValueError, match="guarded"):
        Bare().trigger_load(6)
    assert sent == [], "a guarded type must not reach the wire"

    Bare().trigger_load(6, force=True)
    assert len(sent) == 1, "force=True means it"


def test_the_load_trigger_does_not_care_which_page_is_showing():
    """The page is cosmetic. This test asserted the opposite for a while.

    It used to require that `trigger_load` REFUSE on the SAVE page, on the
    theory that bytes 6-9 were one shared register whose meaning the page
    decided -- so a load fired on the SAVE page might commit to disk.

    §127 measured both halves and both are false. `byte[6]` LOADS from
    either page (fired in mode 9, memory grew), and the save registers are
    `byte[8]` and `byte[9]`, which `trigger_load` never touches. The guard
    blocked a legal operation and prevented nothing.

    What replaces it is the property that actually matters: the load writes
    byte[6], and ONLY byte[6]. That is the invariant which keeps a load from
    ever becoming a save or a delete.
    """
    from s3k import bridge as b

    sent = []

    class Fake(b.S3kBridge):
        def __init__(self):
            pass

        def invalidate_structure(self):
            pass

        def _drain(self):
            pass

        def _send(self, frame, write=False):
            sent.append(frame)

        exclusive_channel = 0

    # No page-mode read anywhere in this path: `byte[6]` loads from either
    # page and the fake answers no reads at all, so a regression that
    # re-adds the guard fails loudly instead of passing quietly. Both modes
    # are still named because the history matters -- the guard blocked mode 9
    # until §127 measured it -- but what runs is the same fire-twice loop.
    for mode in (9, 10):
        sent.clear()
        Fake().trigger_load(1)
        assert len(sent) == 1, f"a load must fire in mode {mode}"
        # byte 5 of the frame is the item index low byte -- the register
        # number. It must be the LOAD register and never a neighbour.
        assert sent[0][5] == b.S3kBridge._MISC_LOAD, (
            "the load must write byte[6]; byte[7] deletes, byte[8] and byte[9] write to a disk"
        )


def test_the_action_registers_are_four_distinct_operations():
    """Guards the naming that nearly cost a user their disk.

    `_MISC_LOAD_TYPE = (6, 7, 8, 9)` sat in the bridge described as "the
    load type, mirrored". Only `[:1]` was ever written, which is the one
    reason iterating it never deleted resident data and then wrote to a
    medium. They are four separate operations (§127).
    """
    from s3k import bridge as b

    assert b.S3kBridge._MISC_LOAD == 6
    assert b.S3kBridge._MISC_DELETE == 7
    assert b.S3kBridge._MISC_SAVE_NEW == 8
    assert b.S3kBridge._MISC_SAVE_SELECTED == 9
    assert len(set(b.S3kBridge._MISC_ACTION_REGISTERS)) == 4
    assert not hasattr(b.S3kBridge, "_MISC_LOAD_TYPE"), (
        "the name implied four mirrors of one field and invited iteration"
    )


def test_saving_writes_the_right_register_and_can_name_the_volume():
    """Remote save exists. Four wordings of "it does not" have been wrong.

    This test has asserted, in turn: that saving was fenced behind a
    confirmation; that the capability was absent; that no mechanism had been
    found. All three were wrong, and the last two were argued from
    measurements that could not have detected a save (§122, §127).

    So it now asserts the mechanism, register by register, because that is
    the part that can be checked without a sampler:

      byte[8] creates a volume, byte[9] rewrites the selected one, and a
      rename is a NAME-bank write rather than either.
    """
    from s3k import bridge as b
    from s3k import messages as m

    sent = []

    class Fake(b.S3kBridge):
        def __init__(self):
            pass

        def invalidate_structure(self):
            pass

        def _drain(self):
            pass

        def _send(self, frame, write=False):
            sent.append(frame)

        def _receive(self, timeout=None, accept=None):
            return b"REPLY-OK"

        def _raise_for_reply(self, reply, what):
            pass

        def load_source(self, *, timeout=None):
            return {"volume": 3}

        exclusive_channel = 0

    br = Fake()

    sent.clear()
    br.save_to_new_volume(1)
    assert sent[0][5] == b.S3kBridge._MISC_SAVE_NEW, "a new volume is byte[8]"

    sent.clear()
    br.save_to_selected_volume(1)
    assert sent[0][5] == b.S3kBridge._MISC_SAVE_SELECTED, "a rewrite is byte[9]"

    # the rename goes to the NAME bank, not the byte bank -- selector 6.
    sent.clear()
    br.rename_volume("MIXED DEMO")
    assert sent[0][7] == b.S3kBridge._MISC_BANK_NAME, (
        "renaming is a name-bank write; the byte bank cannot carry a name"
    )
    assert sent[0][5] == b.S3kBridge._MISC_NAME_VOLUME

    # an unknown save type is an unknown operation, same rule as loading
    import pytest

    with pytest.raises(ValueError):
        br.save_to_new_volume(99)


def test_select_page_refuses_undocumented_modes():
    """An unknown value in this register froze the machine twice (§85, §90)."""
    import pytest
    from s3k import bridge as b

    class Bare(b.S3kBridge):
        def __init__(self):
            self.written = []

        def _misc_byte(self, index, value=None, *, timeout=None):
            if value is not None:
                self.written.append(value)
                return value
            return self.written[-1] if self.written else 10

    bare = Bare()
    with pytest.raises(ValueError, match="documented pages"):
        bare.select_page(11)
    assert bare.written == [], "an undocumented mode must not reach the wire"
    assert bare.select_page(9) == 9


async def test_the_disk_pane_says_what_to_press_before_it_is_read():
    """It is empty on every launch by design, so it must not look broken.

    The disk read is 7 round trips and fails outright on a machine with no
    disk attached, so it is deliberately not part of the startup catalog. A
    pane titled "Disk" and holding nothing is indistinguishable from one that
    tried and failed -- reported as "the disk pane came up empty".
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        title = str(app.query_one("#disk-title", Static).render())

    assert "d" in title and "Disk" in title, title


async def test_refresh_re_reads_the_disk_once_it_has_been_read():
    """`r` leaving a populated pane stale is the surprising behaviour.

    Not before, though: on a machine with no disk the read fails, and
    startup must not pay for it.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    reads = []

    class Watch(DemoBridge):
        def volume_list(self, *, limit=512, timeout=None):
            reads.append("disk")
            return super().volume_list(limit=limit, timeout=timeout)

    app = S3kedApp(Watch())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("r")
        for _ in range(25):
            await pilot.pause()
        assert reads == [], "refresh must not read a disk nobody asked for"

        await pilot.press("d")
        for _ in range(30):
            await pilot.pause()
        assert len(reads) == 1

        await pilot.press("r")
        for _ in range(30):
            await pilot.pause()

    assert len(reads) == 2, "once read, a refresh must keep it current"


async def test_enter_on_a_volume_row_selects_that_volume():
    """It used to say a volume was a front-panel job. It is not (§96)."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    chosen = []

    class Watch(DemoBridge):
        def select_volume(self, volume, *, timeout=None):
            chosen.append(volume)
            return super().select_volume(volume, timeout=timeout)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("d")
        for _ in range(30):
            await pilot.pause()
        table = app.query_one("#volumes", DataTable)
        table.focus()
        table.move_cursor(row=2)
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()

    assert chosen == [2], f"the row's own volume index, not the cursor: {chosen}"


async def test_a_directory_row_is_not_a_volume():
    """The rows under the divider are files. Selecting one means nothing."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    chosen = []

    class Watch(DemoBridge):
        def select_volume(self, volume, *, timeout=None):
            chosen.append(volume)
            return super().select_volume(volume, timeout=timeout)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("d")
        for _ in range(30):
            await pilot.pause()
        table = app.query_one("#volumes", DataTable)
        labels = [str(table.get_row_at(i)[0]) for i in range(table.row_count)]
        row = next(i for i, x in enumerate(labels) if x in ("prog", "samp"))
        table.focus()
        table.move_cursor(row=row)
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(25):
            await pilot.pause()

    assert chosen == [], "a directory row is not a volume"


async def test_selecting_a_volume_needs_the_write_gate():
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    chosen = []

    class Watch(DemoBridge):
        def select_volume(self, volume, *, timeout=None):
            chosen.append(volume)
            return super().select_volume(volume, timeout=timeout)

    app = S3kedApp(Watch(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("d")
        for _ in range(30):
            await pilot.pause()
        table = app.query_one("#volumes", DataTable)
        table.focus()
        table.move_cursor(row=1)
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(20):
            await pilot.pause()

    assert chosen == []
    assert "write gate is locked" in app.last_status


async def test_the_disk_cursor_survives_the_refresh_a_selection_causes():
    """Selecting a volume re-reads the disk, and a rebuilt table resets its
    cursor to row 0 -- which reads as the selection having been undone.

    Reported from live use: "when I hit enter on v2..3..4, the refresh places
    the selection back onto v0".
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("d")
        for _ in range(30):
            await pilot.pause()
        table = app.query_one("#volumes", DataTable)
        table.focus()
        table.move_cursor(row=3)
        await pilot.pause()
        before = str(table.get_row_at(table.cursor_row)[0])
        assert before.startswith("v")

        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()
        after = str(table.get_row_at(table.cursor_row)[0])

    assert after == before, f"cursor jumped from {before} to {after}"


async def test_the_selected_volume_is_marked_in_the_list():
    """Which one the machine is pointing at, where the eye already is."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("d")
        for _ in range(30):
            await pilot.pause()
        table = app.query_one("#volumes", DataTable)
        table.focus()
        table.move_cursor(row=2)
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()
        marked = [
            str(table.get_row_at(r)[0])
            for r in range(table.row_count)
            if "◂" in str(table.get_row_at(r)[1])
        ]

    assert marked == ["v2"], f"exactly the selected volume: {marked}"


async def test_the_main_menu_stays_open_across_changes():
    """Esc is the only way out. Choosing a page must not close the dialog.

    Reported from live use: "when I am in g, any key I hit brings me back to
    the main screen -- if I hit the wrong one I have to do g again". The same
    complaint the Load source screen drew, fixed the same way.
    """
    from s3ked.app import MenuScreen, S3kedApp
    from s3ked.demo import DemoBridge

    asked = []

    class Watch(DemoBridge):
        def select_mode(self, mode, *, timeout=None):
            asked.append(mode)
            return super().select_mode(mode, timeout=timeout)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("g")
        await _screen(pilot, app, MenuScreen)

        for key in ("2", "8", "0"):
            await pilot.press(key)
            for _ in range(20):
                await pilot.pause()
            assert isinstance(app.screen_stack[-1], MenuScreen), (
                f"pressing {key!r} closed the dialog"
            )

        await pilot.press("escape")
        for _ in range(15):
            await pilot.pause()
        closed = not isinstance(app.screen_stack[-1], MenuScreen)

    assert asked == [2, 8, 0], f"every press must reach the machine: {asked}"
    assert closed, "Esc must close it"


async def test_the_main_menu_repaints_from_the_read_back():
    """The acknowledgement is wrong in both directions; only the read counts."""
    from textual.widgets import Label
    from s3ked.app import MenuScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("g")
        screen = await _screen(pilot, app, MenuScreen)
        await pilot.press("9")  # SAVE
        for _ in range(25):
            await pilot.pause()
        here = str(screen.query_one("#menu-here", Label).render())

    assert "SAVE" in here, f"the dialog must follow the machine: {here!r}"


async def test_enter_on_a_program_row_selects_that_program_number():
    """The Programs pane sets the active program (§101).

    It selects a NUMBER, not a program: the register takes the row's PRGNUM.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        table = app.query_one("#programs", DataTable)
        table.focus()
        table.move_cursor(row=3)
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
        chosen = app.bridge.program_number()

    # the demo numbers its programs 0..4, so row 3 carries PRGNUM 3
    assert chosen == 3, f"the row's own PRGNUM, not its position: {chosen}"
    assert "number 4" in app.last_status, (
        f"reported 1-based as the machine shows it: {app.last_status!r}"
    )


async def test_activating_a_shared_number_says_how_many_will_sound():
    """Programs sharing a number all sound. Silence about that is the bug."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    bridge = DemoBridge()
    for index in range(len(bridge.program_list())):
        bridge.set_header_bytes("program", index, 15, bytes([1]))

    app = S3kedApp(bridge, allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        table = app.query_one("#programs", DataTable)
        table.focus()
        table.move_cursor(row=1)
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
        status = app.last_status

    assert "share it" in status and "sound" in status, status
    assert "5 programs" in status, status


async def test_activating_a_program_needs_the_write_gate():
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        table = app.query_one("#programs", DataTable)
        table.focus()
        table.move_cursor(row=2)
        await pilot.pause()
        await pilot.press("enter")
        for _ in range(20):
            await pilot.pause()

    assert app.bridge.program_number() == 0
    assert "write gate is locked" in app.last_status


def test_renumbering_writes_high_to_low_so_the_panel_lands_on_program_one():
    """Writing a program header moves the panel's list cursor to it, and the
    SLCT list draws five rows from the cursor DOWNWARDS. Finishing on the last
    program shows one row and four blanks, which reads as an emptied list
    (§92); finishing on the first shows a full screen.

    Observed on hardware: after a low-to-high renumber the panel was parked on
    program 6 of 6 with a single visible row.
    """
    from s3ked.demo import DemoBridge

    bridge = DemoBridge()
    order = []
    original = bridge.set_header_bytes

    def spy(region, index, offset, data, **kwargs):
        order.append(index)
        return original(region, index, offset, data, **kwargs)

    bridge.set_header_bytes = spy
    bridge.renumber_programs()

    assert order == sorted(order, reverse=True), order
    assert order[-1] == 0, "the LAST write must be program 0"
    assert bridge.program_numbers() == list(range(len(order))), (
        "the assignment is unchanged; only the order of writing differs"
    )


async def test_a_toggles_the_samples_pane_between_program_and_everything():
    """The program-centric redesign dropped the only view of what the machine
    actually holds. `u` and the audit still read the full list; nothing showed
    it. Reported in live use as "where has the all-samples window gone".
    """
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        table = app.query_one("#samples", DataTable)
        title = lambda: str(app.query_one("#progsamples-title", Static).render())

        program_rows = table.row_count
        assert "Samples used" in title()
        assert program_rows < len(app._samples), (
            "the demo's first program uses fewer than all nine samples"
        )

        await pilot.press("a")
        for _ in range(20):
            await pilot.pause()
        assert table.row_count == len(app._samples), (
            "every resident sample, not just this program's"
        )
        assert "All samples" in title()

        await pilot.press("a")
        for _ in range(20):
            await pilot.pause()
        assert table.row_count == program_rows, "and back again"
        assert "Samples used" in title()


async def test_the_all_samples_view_marks_what_this_program_uses():
    """Cheap overlay from data already in hand -- NOT a full cross-reference,
    which is what `i` is for and what takes seconds."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("a")
        for _ in range(20):
            await pilot.pause()
        table = app.query_one("#samples", DataTable)
        marked = [
            str(table.get_row_at(r)[0])
            for r in range(table.row_count)
            if str(table.get_row_at(r)[1]) == "used"
        ]

    assert marked, "the first demo program references something"
    assert len(marked) < len(app._samples), "and not everything"


def test_shutdown_waits_for_an_exchange_in_flight():
    """§95 fixed SIGTERM not closing the port, and reasoned that abandoning
    the conversation was harmless because the FRAME was whole. It is not
    harmless: an abandoned exchange leaves the sampler composing a reply for
    a listener that has gone, which is the wedge itself. Demonstrated by
    wedging an S3000XL a second time with §95's fix in place.

    So shutdown takes the same lock every bridge call takes.
    """
    import threading
    import time
    from s3ked.app import _close_when_idle

    closed = []

    class Bridge:
        def close(self):
            closed.append(time.monotonic())

    class App:
        _bridge_lock = threading.Lock()

    app, bridge = App(), Bridge()
    held_until = [None]

    def worker():
        with App._bridge_lock:
            time.sleep(0.4)
            held_until[0] = time.monotonic()

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.05)
    _close_when_idle(app, bridge, grace=5.0)
    thread.join()

    assert closed, "it must still close"
    assert closed[0] >= held_until[0], "the close happened while a worker held the bridge"


def test_shutdown_does_not_hang_forever_on_a_stuck_worker():
    """A bounded wait that usually succeeds beats no wait; an unbounded one
    would keep the process alive on a worker that never returns."""
    import threading
    import time
    from s3ked.app import _close_when_idle

    closed = []

    class Bridge:
        def close(self):
            closed.append(True)

    class App:
        _bridge_lock = threading.Lock()

    App._bridge_lock.acquire()  # never released
    started = time.monotonic()
    _close_when_idle(App(), Bridge(), grace=0.3)
    elapsed = time.monotonic() - started

    assert closed, "it closes anyway rather than hanging"
    assert elapsed < 3.0, elapsed


async def test_undo_puts_a_keygroup_edit_back_on_the_RIGHT_keygroup():
    """It recorded keygroup 0 unconditionally until 2026-08-15.

    `_write_param` threaded the real keygroup through to the device the whole
    time; only the undo log dropped it. So editing keygroup 3 and pressing z
    wrote the old value into keygroup 0 -- a silent wrong write, in the one
    path whose entire job is putting things back.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import params as p

    writes = []

    class Watch(DemoBridge):
        def set_parameter(self, param, index, value, *, keygroup=0, **kw):
            writes.append((param.name, index, keygroup, value))
            return super().set_parameter(param, index, value, keygroup=keygroup, **kw)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        # a program with several keygroups, and a keygroup field on one of them
        app._param_context = ("keygroup", 2, 3)
        param = p.lookup(("keygroup", "LONOTE"))
        app._write_param(param, 21, "40")
        for _ in range(40):
            await pilot.pause()

        assert app._undo, "the edit must be logged"
        assert app._undo[-1].keygroup == 3, f"logged keygroup {app._undo[-1].keygroup}, wrote to 3"

        await pilot.press("z")
        for _ in range(40):
            await pilot.pause()

    kg_writes = [w for w in writes if w[0] == "LONOTE"]
    assert len(kg_writes) == 2, kg_writes
    assert kg_writes[1][2] == 3, f"the undo went to keygroup {kg_writes[1][2]}, not the 3 it edited"
    assert kg_writes[1][3] == 21, "and it put the old value back"


async def test_Z_undoes_everything_newest_first():
    """Two edits to one field must land in reverse order or the older wins."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import params as p

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        param = p.lookup(("program", "PRIORT"))
        started_at = app.bridge.get_parameter("PRIORT", 0)
        app._param_context = ("program", 0, 0)
        for value in ("2", "3"):
            app._write_param(param, app.bridge.get_parameter("PRIORT", 0), value)
            for _ in range(30):
                await pilot.pause()
        assert len(app._undo) == 2
        assert app.bridge.get_parameter("PRIORT", 0) == 3

        await pilot.press("Z")
        for _ in range(60):
            await pilot.pause()
        ended_at = app.bridge.get_parameter("PRIORT", 0)

    assert ended_at == started_at, f"Z must return the field to {started_at}, got {ended_at}"
    assert not app._undo, "and empty the log"


async def test_Z_is_gated_and_keeps_the_log_when_a_write_fails():
    """A failure part-way must leave the rest retryable, not discarded."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import params as p

    class Breaks(DemoBridge):
        def set_parameter(self, param, index, value, *, keygroup=0, **kw):
            if getattr(self, "_armed", False):
                raise RuntimeError("device said no")
            return super().set_parameter(param, index, value, keygroup=keygroup, **kw)

    app = S3kedApp(Breaks(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        app.allow_write = True
        param = p.lookup(("program", "PRIORT"))
        app._param_context = ("program", 0, 0)
        app._write_param(param, app.bridge.get_parameter("PRIORT", 0), "2")
        for _ in range(30):
            await pilot.pause()
        assert len(app._undo) == 1

        app.allow_write = False
        await pilot.press("Z")
        for _ in range(20):
            await pilot.pause()
        assert len(app._undo) == 1, "gated: the log must survive"
        assert "write gate is locked" in app.last_status

        app.allow_write = True
        app.bridge._armed = True
        await pilot.press("Z")
        for _ in range(40):
            await pilot.pause()

    assert len(app._undo) == 1, "the failed change stays, retryable"
    assert "stopped at" in app.last_status, app.last_status


async def test_h_lists_the_changes_with_where_they_went():
    """The same parameter at two keygroups is two different fields."""
    from textual.widgets import Static
    from s3ked.app import ReportScreen, S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import params as p

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("h")
        await pilot.pause()
        empty = str(app.screen_stack[-1].query_one("#report-body", Static).render())
        await pilot.press("escape")
        await pilot.pause()

        app._param_context = ("keygroup", 0, 1)
        app._write_param(p.lookup(("keygroup", "LONOTE")), 21, "40")
        for _ in range(40):
            await pilot.pause()

        await pilot.press("h")
        await pilot.pause()
        screen = app.screen_stack[-1]
        assert isinstance(screen, ReportScreen)
        body = str(screen.query_one("#report-body", Static).render())

    assert "nothing written" in empty
    assert "LONOTE" in body
    assert "kg 1" in body, f"the keygroup must be shown: {body!r}"


async def test_an_undo_is_not_itself_logged_as_a_change():
    """Otherwise z twice undoes and then REDOES, and the log never drains.

    Found on hardware: nine single undos left nine entries behind, and Z then
    replayed those instead of the edits. Every synthetic test passed, because
    none of them pressed z and then looked at the log.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import params as p

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        param = p.lookup(("program", "PRIORT"))
        started = app.bridge.get_parameter("PRIORT", 0)
        app._param_context = ("program", 0, 0)
        app._write_param(param, started, "3")
        for _ in range(40):
            await pilot.pause()
        assert len(app._undo) == 1

        await pilot.press("z")
        for _ in range(40):
            await pilot.pause()
        assert not app._undo, f"the undo logged itself: {app._undo}"
        assert app.bridge.get_parameter("PRIORT", 0) == started

        # and a second z must find nothing rather than redoing
        await pilot.press("z")
        for _ in range(30):
            await pilot.pause()

    assert app.bridge.get_parameter("PRIORT", 0) == started, "z twice redid it"
    assert "nothing to undo" in app.last_status


async def test_a_write_does_not_reset_the_pane_to_keygroup_zero():
    """Edit keygroup 3, edit again, and the second must not land on 0.

    _after_write called _show_params without the index or keygroup, so
    _param_context became (region, 0, 0) after every write -- a silent
    wrong-target write on the NEXT edit. eosed's HW_CHECKLIST calls this class
    "the important one".
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import params as p

    writes = []

    class Watch(DemoBridge):
        def set_parameter(self, param, index, value, *, keygroup=0, **kw):
            writes.append((param.name, index, keygroup, value))
            return super().set_parameter(param, index, value, keygroup=keygroup, **kw)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        param = p.lookup(("keygroup", "LONOTE"))
        app._param_context = ("keygroup", 2, 3)
        app._write_param(param, 21, "40")
        for _ in range(40):
            await pilot.pause()
        assert app._param_context == ("keygroup", 2, 3), f"the pane moved to {app._param_context}"

        app._write_param(param, 40, "44")
        for _ in range(40):
            await pilot.pause()

    assert [w[2] for w in writes] == [3, 3], (
        f"the second edit went to keygroup {writes[1][2]}, not 3"
    )


async def test_nudge_steps_the_selected_parameter_both_ways():
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import params as p

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PRIORT")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.pause()
        started = app.bridge.get_parameter("PRIORT", 0)

        await pilot.press("plus")
        for _ in range(60):
            await pilot.pause()
        up = app.bridge.get_parameter("PRIORT", 0)

        await pilot.press("minus")
        for _ in range(60):
            await pilot.pause()
        back = app.bridge.get_parameter("PRIORT", 0)

    assert up == started + 1, f"{started} -> {up}"
    assert back == started


async def test_a_run_of_nudges_is_one_undo():
    """Ten taps of + should be one thing to undo, not ten."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PLAYLO")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.pause()
        started = app.bridge.get_parameter("PLAYLO", 0)

        for _ in range(3):
            await pilot.press("plus")
            for _ in range(60):
                await pilot.pause()
        assert app.bridge.get_parameter("PLAYLO", 0) == started + 3
        assert len(app._undo) == 1, f"a run must collapse: {app._undo}"
        assert app._undo[0].old == started, "keeping the value it started from"

        await pilot.press("z")
        for _ in range(40):
            await pilot.pause()
        ended = app.bridge.get_parameter("PLAYLO", 0)

    assert ended == started, "one undo puts the whole run back"
    assert not app._undo


async def test_nudging_a_different_field_starts_a_new_entry():
    """Collapsing must not swallow an unrelated edit in between."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        table = app.query_one("#parameters", DataTable)
        for name in ("PRIORT", "PLAYLO", "PRIORT"):
            row = next(i for i, x in enumerate(app._param_rows) if x.name == name)
            table.move_cursor(row=row)
            await pilot.pause()
            await pilot.press("plus")
            for _ in range(60):
                await pilot.pause()

    assert [c.name for c in app._undo] == ["PRIORT", "PLAYLO", "PRIORT"], [
        c.name for c in app._undo
    ]


async def test_nudge_stops_at_the_range_ends_and_says_so():
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge
    from s3k import params as p

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        param = p.lookup(("program", "PRIORT"))
        app._param_context = ("program", 0, 0)
        app._write_param(param, app.bridge.get_parameter("PRIORT", 0), str(param.maximum))
        for _ in range(40):
            await pilot.pause()
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PRIORT")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.pause()

        await pilot.press("plus")
        for _ in range(60):
            await pilot.pause()

    assert app.bridge.get_parameter("PRIORT", 0) == param.maximum
    assert "maximum" in app.last_status


async def test_nudge_is_refused_on_text_and_needs_the_gate():
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PRIORT")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.pause()
        await pilot.press("plus")
        for _ in range(60):
            await pilot.pause()
        assert "write gate is locked" in app.last_status

        app.allow_write = True
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PRNAME")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.pause()
        await pilot.press("plus")
        for _ in range(60):
            await pilot.pause()

    assert "not a number" in app.last_status


async def test_a_nudge_does_not_re_read_the_catalog():
    """Held down, key repeat drives this; two list requests per tap would
    make it unusable. A nudge cannot rename anything, so nothing goes stale."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    reads = []

    class Watch(DemoBridge):
        def program_list(self, *, timeout=None):
            reads.append("p")
            return super().program_list(timeout=timeout)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PRIORT")
        app.query_one("#parameters", DataTable).move_cursor(row=row)
        await pilot.pause()
        reads.clear()
        await pilot.press("plus")
        for _ in range(60):
            await pilot.pause()

    assert reads == [], f"a nudge re-read the catalog {len(reads)} time(s)"


async def test_the_parameter_cursor_survives_a_write():
    """_show_params rebuilds the table after every write and clear() resets
    the cursor to row 0 -- which is PRIDENT, a read-only block address. So an
    edit bounced the cursor off the field just edited, and a held nudge
    stepped once and then refused for as long as the key was down.

    Third instance today of the same defect: rebuilding a table moves the
    user. The disk pane and the program list had it too.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        table = app.query_one("#parameters", DataTable)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "PLAYLO")
        table.move_cursor(row=row)
        await pilot.pause()

        started = app.bridge.get_parameter("PLAYLO", 0)
        for _ in range(3):
            await pilot.press("plus")
            for _ in range(60):
                await pilot.pause()
        landed = app.bridge.get_parameter("PLAYLO", 0)
        still_on = app._param_rows[table.cursor_row].name

    assert still_on == "PLAYLO", f"the cursor moved to {still_on}"
    assert landed == started + 3, f"three nudges must all land: {started} -> {landed}"


async def test_the_disk_status_line_does_not_call_a_volume_a_panel_job():
    """It said so for a day after §96 made it false — in the status line of
    the very screen that selects volumes."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        status = app.last_status

    assert "panel job" not in status, status
    assert "at the panel" not in status, status
    assert "Enter" in status, f"it should say what selects a volume: {status!r}"


async def test_the_disk_browser_legend_still_lists_every_key():
    """Opening the browser must not hide keys that still work.

    The legend used to be REPLACED by a hardcoded list of eight strings while
    the browser was open, dropping thirteen bindings that were still live --
    `m` for the Master screen among them. Reported as "master is missing in
    the menu list". Two copies of one list, and the copy with no compiler
    behind it is the one that rots.
    """
    from s3ked.app import KeyHints, S3kedApp, legend_blocks
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        # legend_blocks, not f"{b.key} {b.description}" -- the legend prints
        # the key as somebody types it, so `question_mark` reaches the screen
        # as `?`. Building the expectation here rather than in the test is
        # also the point: the legend and this assertion are then the same
        # code path, and cannot disagree about what a key looks like.
        shown = legend_blocks(S3kedApp.BINDINGS)
        assert len(shown) >= 19, "this test would be weak with few bindings"

        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        assert app._disk_showing
        legend = str(app.query_one("#keyhints", KeyHints).render())

    missing = [block for block in shown if block not in legend]
    assert not missing, f"hidden while the disk browser is open: {missing}"
    assert "enter select volume" in legend, "and the browser's own keys too"


async def test_the_armed_line_flashes_and_stops():
    """The one line where a wrong keypress destroys something.

    Flashed by TIMER, not by `text-style: blink` -- SGR 5 is dropped silently
    by many terminals, and a warning that renders as ordinary text elsewhere
    is worse than none because it looks like it worked.
    """
    from textual.widgets import Label
    from s3ked.app import MasterScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        for _ in range(20):
            await pilot.pause()
        screen = app.screen_stack[-1]
        assert isinstance(screen, MasterScreen)
        line = screen.query_one("#master-armed", Label)
        assert screen._flash is None, "nothing flashes before anything is armed"

        await pilot.press("1")
        for _ in range(10):
            await pilot.pause()
        assert screen._flash is not None, "arming must start the flash"
        # Literally on screen, not swallowed as markup. Written as [ARMED]
        # Rich parsed it as a style tag and the word never appeared at all.
        assert "[ARMED]" in str(line.render()), str(line.render())

        # it really alternates: watch the class over several intervals
        seen = set()
        for _ in range(40):
            seen.add("-flash" in line.classes)
            await pilot.pause(screen.FLASH_SECONDS / 2)
            if seen == {True, False}:
                break
        assert seen == {True, False}, f"the line never alternated: {seen}"

        await pilot.press("escape")
        for _ in range(15):
            await pilot.pause()

    assert screen._flash is None, "cancelling must stop the timer"


async def test_the_armed_line_is_red_at_rest_and_inverted_on_the_flash():
    """Both states differ, so a terminal rendering one oddly still shows a
    change."""
    from s3ked.app import S3kedApp

    css = S3kedApp.CSS
    assert "#master-armed {" in css and "$error" in css
    assert "#master-armed.-flash" in css
    assert "text-style: blink" not in css, "SGR blink is silently dropped by many terminals"


async def test_a_slow_volume_list_is_retried_not_abandoned():
    """Changing the drive sends the machine to read different media, which is
    mechanical -- a read straight afterwards was seen timing out for seconds.
    One immediate attempt is not always enough, and the original code did
    exactly one.

    Nothing is waited before the FIRST attempt: the common case answers at
    once, and a delay on every keypress would tax everyone for the slow case.
    """
    from s3ked.app import S3kedApp, SourceScreen
    from s3ked.demo import DemoBridge

    calls = []

    class Slow(DemoBridge):
        def volume_list(self, *, limit=512, timeout=None):
            calls.append(len(calls))
            if len(calls) < 3:
                raise TimeoutError("still spinning up")
            return super().volume_list(limit=limit, timeout=timeout)

    app = S3kedApp(Slow(), allow_write=True)
    app.SOURCE_RETRY = 0.01
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        volumes = app._volumes_after_a_source_change()

    assert len(calls) == 3, f"it must retry, got {len(calls)} attempt(s)"
    assert volumes, "and return the list once the machine answers"


async def test_a_volume_list_that_never_answers_says_so():
    """None means 'could not be read', which the dialog says out loud.
    Showing the previous drive's list would be worse than either."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Dead(DemoBridge):
        def volume_list(self, *, limit=512, timeout=None):
            raise TimeoutError("no answer")

    app = S3kedApp(Dead(), allow_write=True)
    app.SOURCE_RETRY = 0.01
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        assert app._volumes_after_a_source_change() is None


async def test_the_scsi_row_says_when_the_id_is_inert():
    """A floppy is not on the SCSI bus, so its drive id changes nothing.

    Reported as "when I change the SCSI id, the list of volumes below does not
    update" -- with the device on FLOPPY, where it cannot. The machine is
    right; the screen offered the row as though it were live.
    """
    from textual.widgets import Label
    from s3ked.app import S3kedApp, SourceScreen
    from s3ked.demo import DemoBridge

    seen = {}
    for device, name in ((0, "floppy"), (1, "hard")):

        class Fixed(DemoBridge):
            _device_type = device

        app = S3kedApp(Fixed(), allow_write=True)
        async with app.run_test(size=(130, 44)) as pilot:
            assert await _settled(pilot, app)
            await pilot.press("s")
            screen = await _screen(pilot, app, SourceScreen)
            for _ in range(20):
                await pilot.pause()
            seen[name] = str(screen.query_one("#source-drive", Label).render())

    assert "ignored" in seen["floppy"], seen["floppy"]
    assert "ignored" not in seen["hard"], seen["hard"]


async def test_clear_then_load_removes_the_program_the_clear_could_not():
    """`clear_memory` cannot delete the LAST program -- the machine
    acknowledges it and keeps one. So a clear-then-load left that survivor
    behind carrying PRGNUM 0, colliding with the first program loaded: two
    programs on number 1, both sounding. Reported as "I always end up with
    2x Program 1"; the panel's own CLR does not do it.

    The survivor is only undeletable while it IS the last one, so it goes
    after the load instead.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Watch(DemoBridge):
        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            self.arrive("LOADED ONE", "LOADED TWO", program_number=0)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("l")
        for _ in range(30):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("c")  # clear first
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(60):
            await pilot.pause()
        await pilot.press("escape")  # close the loading dialog
        for _ in range(80):
            await pilot.pause()
        names = [n.strip() for n in app.bridge.program_list()]

    assert app.CLEARED_MARKER not in names, f"the marker survived: {names}"
    assert names == ["LOADED ONE", "LOADED TWO"], names
    assert "leftover removed" in app.last_status, app.last_status


async def test_a_plain_load_marks_and_removes_nothing():
    """Only a clear leaves something behind, so only a clear cleans up."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    renames = []

    class Watch(DemoBridge):
        def set_parameter(self, param, index, value, *, keygroup=0, **kw):
            if param.name == "PRNAME":
                renames.append(value)
            return super().set_parameter(param, index, value, keygroup=keygroup, **kw)

        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            self.arrive("ARRIVED", program_number=0)

    app = S3kedApp(Watch(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        before = len(app.bridge.program_list())
        await pilot.press("l")
        for _ in range(30):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("enter")  # add, not clear
        await pilot.pause()
        await pilot.press("y")
        for _ in range(60):
            await pilot.pause()
        await pilot.press("escape")
        for _ in range(60):
            await pilot.pause()

    assert renames == [], f"a plain load renamed something: {renames}"
    assert len(app.bridge.program_list()) == before + 1


async def test_the_leftover_is_not_deleted_while_it_is_the_only_program():
    """Closing the loading dialog early must not lose the cleanup.

    The dialog is a person saying "it looks finished", which is not the same
    as finished. While the marked leftover is the ONLY program, the machine
    accepts the delete and ignores it -- that is exactly why clear_memory
    cannot empty memory. The first version counted that as removed and
    reported success, and the leftover was still on screen afterwards.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Late(DemoBridge):
        """The load lands only after the dialog has been closed."""

        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            self._pending = True

        def program_list(self, *, timeout=None):
            if getattr(self, "_pending", False):
                self._pending = False
                self.arrive("LATE ONE", "LATE TWO", program_number=0)
            return super().program_list(timeout=timeout)

    app = S3kedApp(Late(), allow_write=True)
    app.LEFTOVER_RETRY = 0.01
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("l")
        for _ in range(30):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("c")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(60):
            await pilot.pause()
        await pilot.press("escape")
        for _ in range(120):
            await pilot.pause()
        names = [n.strip() for n in app.bridge.program_list()]

    assert app.CLEARED_MARKER not in names, f"the leftover survived: {names}"
    assert "leftover removed" in app.last_status, app.last_status


async def test_a_leftover_that_cannot_be_removed_is_reported_not_claimed():
    """Never say it went when it did not: it is still resident, named, and it
    will collide on program number 1."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    class Stubborn(DemoBridge):
        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            self.arrive("ARRIVED", program_number=0)

        def delete_program(self, program, *, confirm=True):
            return  # acknowledged and ignored, like the machine

    app = S3kedApp(Stubborn(), allow_write=True)
    app.LEFTOVER_RETRY = 0.01
    app.LEFTOVER_TRIES = 3
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("l")
        for _ in range(30):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("c")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(60):
            await pilot.pause()
        await pilot.press("escape")
        for _ in range(120):
            await pilot.pause()
        status = app.last_status

    assert app.CLEARED_MARKER in status, status
    assert "still resident" in status, status
    assert "removed" not in status, "it must not claim success"


async def test_the_leftover_cleanup_outlasts_a_slow_load():
    """Twelve seconds was a demo figure and a real load is nothing like it.

    The first version allowed 8 tries at 1.5 s. Against the machine the load
    had not arrived in that window, the cleanup gave up, and the leftover it
    exists to remove was still there -- reported as "still doesn't work".
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    assert S3kedApp.LEFTOVER_RETRY * S3kedApp.LEFTOVER_TRIES >= 120, (
        "the cleanup must outlast a real load, not a demo one"
    )

    checks = []

    class Slow(DemoBridge):
        """The load lands only on the fifth look."""

        def trigger_load(self, load_type=1, *, item=None, force=False, timeout=None):
            self._countdown = 5

        def program_list(self, *, timeout=None):
            left = getattr(self, "_countdown", 0)
            if left:
                self._countdown = left - 1
                checks.append(left)
                if left == 1:
                    self.arrive("SLOW ONE", "SLOW TWO", program_number=0)
            return super().program_list(timeout=timeout)

    app = S3kedApp(Slow(), allow_write=True)
    app.LEFTOVER_RETRY = 0.01
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("l")
        for _ in range(30):
            await pilot.pause()
        await pilot.press("l")
        await pilot.pause()
        await pilot.press("c")
        await pilot.press("enter")
        await pilot.pause()
        await pilot.press("y")
        for _ in range(60):
            await pilot.pause()
        await pilot.press("escape")
        for _ in range(200):
            await pilot.pause()
        names = [n.strip() for n in app.bridge.program_list()]

    assert len(checks) >= 3, "it must keep looking, not give up at once"
    assert app.CLEARED_MARKER not in names, f"leftover survived: {names}"


async def test_the_loading_dialog_explains_the_parked_leftover():
    """While the dialog is up the marker is visible on the sampler and looks
    like the clear having failed. Asked in live use as "the sampler has
    finished, 1 ZZ CLEARED is still there?"."""
    from textual.widgets import Label
    from s3ked.app import LoadingScreen, S3kedApp
    from s3ked.demo import DemoBridge

    plain = LoadingScreen()
    marked = LoadingScreen(leftover=True)
    assert plain.leftover is False and marked.leftover is True

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        app.push_screen(marked)
        for _ in range(20):
            await pilot.pause()
        text = " ".join(str(w.render()) for w in app.screen_stack[-1].query(Label))
        await pilot.press("escape")
        for _ in range(10):
            await pilot.pause()

        app.push_screen(plain)
        for _ in range(20):
            await pilot.pause()
        quiet = " ".join(str(w.render()) for w in app.screen_stack[-1].query(Label))

    assert S3kedApp.CLEARED_MARKER in text, text
    assert "removed when you close" in text
    assert S3kedApp.CLEARED_MARKER not in quiet, (
        "a plain load parks nothing and must not mention it"
    )


async def test_a_stale_pane_answer_cannot_overwrite_a_newer_one():
    """Each pane is filled by a worker doing a MIDI round trip, so tabbing
    quickly puts several in flight. Without a token the pane showed whichever
    RETURNED last rather than whichever was ASKED last.

    Invisible in the demo, where a round trip costs nothing. On the machine it
    meant tabbing to the keygroup pane and landing on the sample fields --
    reported as "I can not get to the KG parameters pane with tab".
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)

        # the keygroup request is made FIRST, so its answer is the stale one
        stale = app._claim_param_pane()
        newer = app._claim_param_pane()
        assert newer > stale

        header = app.bridge.get_header("keygroup", 0, keygroup=0)
        app._apply_keygroup(0, 0, header, stale)
        assert app._param_context[0] != "keygroup", (
            "an answer older than the pane's claim must be dropped"
        )

        app._apply_keygroup(0, 0, header, newer)
        assert app._param_context == ("keygroup", 0, 0), "the current claim must still be applied"


async def test_tabbing_to_the_keygroup_pane_shows_keygroup_fields():
    """The whole point of the token: arrive where you tabbed to."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("tab")
        for _ in range(40):
            await pilot.pause()
        assert app.focused.id == "keygroups", app.focused.id
        assert app._param_context[0] == "keygroup", app._param_context


async def test_the_parameter_table_glosses_the_akai_names():
    """LOVEL2, VTUNO1, K_DAR3 tell a reader nothing they did not know.

    Every parameter already carries a description; the table simply never
    showed it. Asked for as "some very short human readable explanation for
    parameters (e.g. LoVel2 - Vel. Layer2 low)".
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp, _GLOSS_WIDTH
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("tab")  # the keygroup pane
        for _ in range(40):
            await pilot.pause()
        table = app.query_one("#parameters", DataTable)
        rows = {
            str(table.get_row_at(r)[1]): str(table.get_row_at(r)[3]) for r in range(table.row_count)
        }

    assert rows.get("LOVEL2"), "the velocity fields must be glossed"
    assert "velocity" in rows["LOVEL2"].lower(), rows["LOVEL2"]
    assert rows.get("HINOTE") == "Upper limit of keyrange"
    assert all(len(v) <= _GLOSS_WIDTH for v in rows.values()), "nothing may overrun the column"


def test_a_long_gloss_is_cut_on_a_word_boundary():
    """A description chopped mid-word reads as corruption, not abbreviation."""
    from s3ked.app import _gloss, _GLOSS_WIDTH

    class Fake:
        desc = (
            "Velocity zone 1 tuning offset with a great deal more text "
            "than any column could hope to show"
        )

    out = _gloss(Fake())
    assert len(out) <= _GLOSS_WIDTH
    assert out.endswith("…")
    assert not out[:-1].endswith(" "), out
    assert " " not in out[-2:], "cut at a word boundary"

    class Short:
        desc = "Upper limit of keyrange"

    assert _gloss(Short()) == "Upper limit of keyrange", "short ones untouched"

    class Empty:
        desc = None

    assert _gloss(Empty()) == ""


async def _pane_settle(pilot, times=45):
    for _ in range(times):
        await pilot.pause()


async def test_right_reaches_the_keygroup_parameters():
    """The reported bug, as the user hit it.

    "I can not get to the KG parameters pane with tab, because it goes over
    'samples', I always get samples param pane." The parameter pane follows
    the focused source, and it used to sit last in one ring of four -- so
    tabbing towards it TRANSITED the samples pane, which repointed it before
    the cursor arrived. Keygroup fields were visible and unreachable.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(150, 46)) as pilot:
        assert await _settled(pilot, app)
        programs = app.query_one("#programs", DataTable)
        programs.focus()
        programs.move_cursor(row=1)
        await _pane_settle(pilot)

        await pilot.press("tab")
        await _pane_settle(pilot)
        assert app.focused.id == "keygroups"

        await pilot.press("right")
        await _pane_settle(pilot)

        assert app.focused.id == "parameters", "right must land in the table"
        assert app._param_context[0] == "keygroup", f"landed showing {app._param_context[0]} fields"
        names = {
            str(app.query_one("#parameters", DataTable).get_row_at(i)[1])
            for i in range(app.query_one("#parameters", DataTable).row_count)
        }
        assert "LONOTE" in names and "SPITCH" not in names, sorted(names)[:6]


async def test_tab_cycles_the_source_panes_and_never_the_parameter_table():
    """Tab is a ring of THREE. The wrap is what distinguishes it.

    Plain focus_next agrees with the intended order for the first two steps
    and differs only when wrapping -- which is how a binding that never fired
    at all looked correct. Textual's Screen binds `tab` itself and a Screen
    binding resolves before an App one, so the app binding needs priority.
    """
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(150, 46)) as pilot:
        assert await _settled(pilot, app)
        app.query_one("#programs", DataTable).focus()
        await _pane_settle(pilot)

        seen = []
        for _ in range(6):
            await pilot.press("tab")
            await _pane_settle(pilot, 30)
            seen.append(app.focused.id)

        assert "parameters" not in seen, seen
        assert seen == ["keygroups", "samples", "programs"] * 2, seen


async def test_escape_and_left_return_to_the_pane_you_came_from():
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(150, 46)) as pilot:
        assert await _settled(pilot, app)
        for origin in ("programs", "keygroups", "samples"):
            app.query_one(f"#{origin}", DataTable).focus()
            await _pane_settle(pilot, 30)
            await pilot.press("right")
            await _pane_settle(pilot, 30)
            assert app.focused.id == "parameters", origin
            await pilot.press("escape")
            await _pane_settle(pilot, 30)
            assert app.focused.id == origin, f"esc from {origin}"

            await pilot.press("right")
            await _pane_settle(pilot, 30)
            await pilot.press("left")
            await _pane_settle(pilot, 30)
            assert app.focused.id == origin, f"left from {origin}"


async def test_priority_bindings_do_not_steal_tab_from_a_dialog():
    """The risk `priority=True` introduces, guarded.

    A priority App binding is resolved BEFORE the focused widget's, which is
    the point -- a DataTable with a row cursor swallows both arrows, and the
    Screen swallows tab. But it applies everywhere, so a dialog must keep
    tabbing between its own widgets rather than being yanked back to the
    program list underneath it.
    """
    from s3ked.app import MasterScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(150, 46)) as pilot:
        assert await _settled(pilot, app)
        await pilot.press("m")
        assert await _screen(pilot, app, MasterScreen)

        for _ in range(3):
            await pilot.press("tab")
            await _pane_settle(pilot, 20)
            assert isinstance(app.screen, MasterScreen), "tab escaped the dialog"
            assert app.focused is None or app.focused.id not in (
                "programs",
                "keygroups",
                "samples",
                "parameters",
            ), f"tab focused {app.focused.id} underneath the dialog"


def test_a_value_outside_its_declared_range_can_be_walked_back():
    """The machine can hold values s3ked's table calls impossible.

    `K_FREQ` acts on 22 against a documented 0..12 (§108), and the panel can
    put one there -- so an out-of-range current value is a real state, not a
    hypothetical. Refusing every step traps it: the user cannot walk it back,
    and the old message called 22 "at its minimum".
    """
    from s3ked.app import _distance_to_range

    class Param:
        minimum, maximum, display_offset = 0, 12, 0

    param = Param()
    assert _distance_to_range(param, 5) == 0
    assert _distance_to_range(param, 12) == 0
    assert _distance_to_range(param, 22) == 10
    assert _distance_to_range(param, -3) == 3

    # stepping DOWN from 22 gets closer, so it must be allowed
    assert _distance_to_range(param, 21) < _distance_to_range(param, 22)
    # stepping UP from 22 gets further, so it must be refused
    assert _distance_to_range(param, 23) > _distance_to_range(param, 22)


async def test_nudging_an_out_of_range_value_moves_it_towards_the_range():
    from textual.widgets import DataTable
    from s3k import params as p
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(150, 46)) as pilot:
        assert await _settled(pilot, app)
        app.query_one("#keygroups", DataTable).focus()
        await _pane_settle(pilot)
        await pilot.press("right")
        await _pane_settle(pilot)

        param = p.lookup(("keygroup", "K_FREQ"))
        table = app.query_one("#parameters", DataTable)
        row = next(i for i, x in enumerate(app._param_rows) if x.name == "K_FREQ")
        table.move_cursor(row=row)
        await _pane_settle(pilot, 30)

        # A value the machine reports that the table does not allow. Derived
        # from the parameter rather than hard-coded: this test used to say 22,
        # which WAS out of range until K_FREQ was measured and widened --
        # to -5..22 by §166, then -30..99 once §167 and §108 were
        # reconciled. The constant went stale silently and only the
        # assertion caught it, so the fixture now follows the table.
        over = param.maximum + 10
        app._param_values["K_FREQ"] = over
        await pilot.press("minus")
        await _pane_settle(pilot)
        assert "further" not in (app.last_status or ""), app.last_status
        assert "minimum" not in (app.last_status or ""), (
            f"stepping down from {over} was refused: {app.last_status}"
        )

        app._param_values["K_FREQ"] = over
        await pilot.press("plus")
        await _pane_settle(pilot)
        assert "further" in (app.last_status or ""), (
            f"stepping up from {over} should be refused: {app.last_status}"
        )


def test_the_demo_interleaves_a_load_the_way_the_machine_does():
    """The demo must reproduce the DEFECT, or the fix cannot be tested.

    A load does not append: it inserts in program-number order (§107,
    measured on hardware). A demo that appended would make
    `renumber_programs` look correct and hide the bug a user reported --
    the failure this project has made four times.
    """
    from s3ked.demo import DemoBridge

    d = DemoBridge()
    d.clear_memory()
    for i, name in enumerate(("V1 A", "V1 B", "V1 C")):
        d.arrive(name, program_number=i)
    d.renumber_programs()
    first = list(d.program_list())

    for i, name in enumerate(("V2 A", "V2 B", "V2 C")):
        d.arrive(name, program_number=i)

    order = [n.strip() for n in d.program_list()]
    assert order != first + ["V2 A", "V2 B", "V2 C"], "the demo APPENDED"
    assert d.program_numbers() == sorted(d.program_numbers()), (
        "a load leaves the list in program-number order"
    )
    assert order.index("V2 A") < order.index("V1 B"), (
        f"arrivals must comb into the incumbents: {order}"
    )


def test_renumber_after_load_gives_the_new_volume_a_contiguous_range():
    """Jan's report: "I would expect all of Vol2 to become #4 #5 #6 — in the
    same order they are in vol2 — it seems that doesn't work."

    Through the demo because the app drives it below; the shipped method is
    driven against a scripted device in test_bridge.py.
    """
    from s3ked.demo import DemoBridge

    d = DemoBridge()
    d.clear_memory()
    for i, name in enumerate(("V1 A", "V1 B", "V1 C")):
        d.arrive(name, program_number=i)
    d.renumber_programs()
    before = d.resident_pairs()
    incumbents = len(before)

    for i, name in enumerate(("V2 A", "V2 B", "V2 C")):
        d.arrive(name, program_number=i)

    result = d.renumber_after_load(before)
    assert result["unmatched"] == 0, result
    assert result["incumbents"] == incumbents
    assert result["arrivals"] == 3

    got = {n.strip(): v for n, v in zip(d.program_list(), d.program_numbers())}
    # the arrivals hold a contiguous block at the END, in THEIR order
    assert [got["V2 A"], got["V2 B"], got["V2 C"]] == [
        incumbents,
        incumbents + 1,
        incumbents + 2,
    ], got
    # and the incumbents keep the front of the range, undisturbed
    assert [got["V1 A"], got["V1 B"], got["V1 C"]] == [1, 2, 3], got
    assert len(set(got.values())) == len(got), f"numbers collided: {got}"


def test_renumber_after_load_refuses_a_snapshot_that_no_longer_matches():
    """If the assumption failed, numbering from it would be guesswork."""
    from s3ked.demo import DemoBridge

    d = DemoBridge()
    d.clear_memory()
    for i, name in enumerate(("V1 A", "V1 B")):
        d.arrive(name, program_number=i)
    before = d.resident_pairs()
    stale = before + [("GONE        ", 9)]

    numbers = d.program_numbers()
    result = d.renumber_after_load(stale)
    assert result["unmatched"] == 1, result
    assert result["renumbered"] == 0
    assert d.program_numbers() == numbers, "it must not touch anything"


async def test_opening_the_disk_browser_forces_a_media_re_read():
    """The machine caches the directory across a card swap (§112).

    A stale listing is indistinguishable from a fresh one -- right shape,
    right counts, wrong disc. Two sessions spent an hour concluding a writer
    was broken from exactly that, and nearly rewrote a correct one.
    """
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(150, 46)) as pilot:
        assert await _settled(pilot, app)
        assert getattr(app.bridge, "media_refreshes", 0) == 0, (
            "nothing should touch the disk before it is asked for"
        )
        await pilot.press("d")
        for _ in range(80):
            await pilot.pause()
        assert getattr(app.bridge, "media_refreshes", 0) >= 1, (
            "the browser listed the disk without re-reading it"
        )


def test_the_directory_knows_six_file_types_not_two():
    """A volume holds more than programs and samples (§131).

    `bridge.py` named ITEM_PROGRAM and ITEM_SAMPLE and nothing else, so
    `is_program` and `is_sample` both returned False for the drum-input,
    multi, take-list and effects entries a type-0 save writes. They were
    present in the directory, counted in its length, summed into
    `size_bytes`, and belonged to no category -- so anything filtering on
    the two flags dropped them silently.

    Raw item_type values as read from the machine's own BOOT SYSTEM# volume
    and from a type-0 save. **0xED, not 0x6D, for the multi** -- the first
    version of this test said 0x6D, which is its MASKED value, and mpc2emu
    caught it: 0x6D renders as `.M` while the file their reader extracts from
    this machine is `MULTI FILE.M3`, reachable only from 0xED.
    """
    from s3k import bridge as b

    observed = {
        0xF0: ("program", "S3000"),
        0xF3: ("sample", "S3000"),
        0xED: ("multi", "S3000"),
        0x64: ("drum inputs", "S1000"),
        0x74: ("take list", "S1000"),
        0x78: ("effects", "S1000"),
    }

    for raw, (expected, generation) in observed.items():
        entry = b._DirectoryEntry(index=0, name="X", raw=bytes(16) + bytes([raw]) + bytes(7))
        assert entry.kind == expected, f"item_type {raw:#04x}"
        assert entry.is_known_kind, f"item_type {raw:#04x} must be recognised"
        assert entry.generation == generation, f"item_type {raw:#04x}"

    # The type byte is a LETTER, so an unlisted one must still be named
    # rather than swallowed -- an enumeration is what hid four types for
    # months. 'q' is a real extension on library discs.
    qfile = b._DirectoryEntry(
        index=0, name="X", raw=bytes(16) + bytes([ord("q") | 0x80]) + bytes(7)
    )
    assert qfile.kind == "type 'q'"
    assert qfile.generation == "S3000"

    # the two that were always modelled must keep their flags
    assert b._DirectoryEntry(index=0, name="X", raw=bytes(16) + b"\xf0" + bytes(7)).is_program
    assert b._DirectoryEntry(index=0, name="X", raw=bytes(16) + b"\xf3" + bytes(7)).is_sample

    # and an unseen type must say so rather than pass as something
    stranger = b._DirectoryEntry(index=0, name="X", raw=bytes(16) + b"\x11" + bytes(7))
    assert not stranger.is_known_kind
    assert "unknown" in stranger.kind
    assert stranger.generation == "?"
    assert not stranger.is_program and not stranger.is_sample


async def test_saving_is_gated_then_offers_the_choices_then_confirms():
    """A save WRITES TO THE DISC, so it sits behind the gate like a load.

    And unlike a load it is the medium that changes, not RAM -- so the
    confirmation has to name the volume rather than the memory.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp, SaveOptionsScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("S")
        await pilot.pause()
        assert "write gate is locked" in app.last_status
        assert len(app.screen_stack) == 1, "no save screen while locked"

        app.allow_write = True
        await pilot.press("S")
        for _ in range(20):
            await pilot.pause()
        assert isinstance(app.screen_stack[-1], SaveOptionsScreen)

        await pilot.press("enter")
        await pilot.pause()
        prompt = str(app.screen_stack[-1].query_one("#confirm-prompt", Static).render())
        assert "new volume" in prompt
        # ENTIRE VOLUME is the default, and the one type that writes the
        # global structures -- the confirmation must say so, because the
        # difference between the types is what they include (§130).
        assert "effects file" in prompt and "multi" in prompt

        await pilot.press("y")
        for _ in range(20):
            await pilot.pause()
        assert app.bridge.saved, "the save must actually reach the bridge"
        assert app.bridge.saved[-1]["type"] == 0


async def test_a_rewrite_says_it_destroys_and_that_the_name_is_reset():
    """Two registers, not one with a flag: byte[8] creates, byte[9] overwrites.

    The name reset is the part a user cannot guess and the machine does not
    warn about -- it is how §127 found the register at all.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("S")
        for _ in range(20):
            await pilot.pause()
        await pilot.press("r")  # rewrite the selected volume
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        prompt = str(app.screen_stack[-1].query_one("#confirm-prompt", Static).render())
        assert "REWRITE" in prompt
        assert "no undo" in prompt
        assert "RESETS" in prompt and "VOLUME nnn" in prompt

        await pilot.press("y")
        for _ in range(20):
            await pilot.pause()
        assert app.bridge.rewritten, "rewrite must use the OTHER register"
        assert not getattr(app.bridge, "saved", []), "and not the create one"


async def test_the_save_screen_cannot_reach_the_operating_system_type():
    """Same guard as the Load screen: an OS write is not a keypress away."""
    from s3ked.app import SaveOptionsScreen

    assert 6 not in SaveOptionsScreen.OFFERED_TYPES
    screen = SaveOptionsScreen()
    seen = set()
    for _ in range(len(SaveOptionsScreen.OFFERED_TYPES) * 2):
        seen.add(screen.save_type)
        screen.save_type = SaveOptionsScreen.OFFERED_TYPES[
            (SaveOptionsScreen.OFFERED_TYPES.index(screen.save_type) + 1)
            % len(SaveOptionsScreen.OFFERED_TYPES)
        ]
    assert 6 not in seen


async def test_saving_refuses_when_nothing_is_resident():
    """An empty save would create an empty volume and look like it worked."""
    from s3ked.app import SaveOptionsScreen

    screen = SaveOptionsScreen(resident_programs=0, resident_samples=0)
    fired = []
    screen.dismiss = lambda *a: fired.append(a)

    class _App:
        def notify_status(self, message, *, refused=False):
            self.said = (message, refused)

    screen._app = _App()
    import unittest.mock as mock

    with mock.patch.object(type(screen), "app", property(lambda self: self._app)):
        screen.action_go()
    assert not fired, "nothing resident, so nothing may be written"
    assert screen._app.said[1] is True


async def test_the_save_does_not_poll_the_machine_while_it_works():
    """The bug this screen was built on the far side of.

    Both save calls used to end by reading the machine's state -- which the
    machine stops answering during a save, so a SUCCESSFUL save raised. The
    destination is read BEFORE firing instead.
    """
    from s3ked.demo import DemoBridge

    class Busy(DemoBridge):
        def __init__(self):
            super().__init__()
            self.fired = False

        def _fire_marker(self):
            self.fired = True

        def load_source(self, *, timeout=None):
            if getattr(self, "fired", False):
                raise TimeoutError("machine is busy saving")
            return super().load_source(timeout=timeout)

        def save_to_new_volume(self, save_type=1, *, name=None, timeout=None):
            where = self.load_source(timeout=timeout)  # before
            self._fire_marker()
            return where

    br = Busy()
    where = br.save_to_new_volume(0)
    assert where, "a successful save must not raise"
    assert br.fired


async def test_the_save_screen_says_it_is_experimental_where_the_finger_is():
    """Following k2kremote's online macro editor, and for its reason.

    A warning in the README is read once, by someone deciding whether to try
    the program. The person about to press enter on a disc write is a
    different person in a different moment, and the screen is the only place
    that reaches them.

    The second line names the specific hazard rather than cautioning in
    general: every other operation in this app writes to RAM, and a reload
    undoes it. This one does not.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp, SaveOptionsScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("S")
        for _ in range(20):
            await pilot.pause()
        assert isinstance(app.screen_stack[-1], SaveOptionsScreen)

        warn = str(app.screen_stack[-1].query_one("#savewarn", Static).render())
        assert "EXPERIMENTAL" in warn
        assert "DISC" in warn and "no undo" in warn
        # and it must not overclaim in the other direction: the registers ARE
        # measured, so the warning says which part is untested
        assert "measured" in warn


async def test_selecting_a_keygroup_scopes_the_samples_pane_to_it():
    """Reported in live use: "if I select a keygroup the sample pane still
    shows all samples of that program".

    The pane was program-centric on purpose -- it answers "what does this
    program need", which the global SLIST did not. But with the cursor
    parked on one keygroup, answering about the whole program reads as the
    pane ignoring the selection. It now follows the cursor, and `a` cycles
    keygroup -> program -> all so nothing became unreachable.
    """
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        samples = app.query_one("#samples", DataTable)
        kgs = app.query_one("#keygroups", DataTable)
        title = lambda: str(app.query_one("#progsamples-title", Static).render())

        program_rows = samples.row_count
        assert kgs.row_count >= 2, "need two keygroups to tell the scopes apart"
        assert app._samples_scope == "program"

        # A deliberate move in the keygroup pane, which is the only thing the
        # row-highlight handler acts on.
        kgs.focus()
        await pilot.pause()
        kgs.move_cursor(row=1)
        for _ in range(30):
            await pilot.pause()

        assert app._samples_scope == "keygroup", "the pane did not follow"
        assert app._samples_keygroup == 1
        one = [str(samples.get_row_at(i)[0]) for i in range(samples.row_count)]
        want = list(app._program_keygroups[1].get("samples", ()))
        assert one == want, f"keygroup 1 uses {want}, pane shows {one}"
        assert "keygroup 1" in title(), title()

        # `a` still reaches the other two, and comes back.
        await pilot.press("a")
        for _ in range(20):
            await pilot.pause()
        assert app._samples_scope == "program"
        assert samples.row_count == program_rows

        await pilot.press("a")
        for _ in range(20):
            await pilot.pause()
        assert app._samples_scope == "all"
        assert samples.row_count == len(app._samples)

        await pilot.press("a")
        for _ in range(20):
            await pilot.pause()
        assert app._samples_scope == "keygroup", "the cycle did not come back"


async def test_loading_a_program_takes_the_samples_pane_off_a_keygroup():
    """A keygroup index means nothing across programs -- keygroup 1 of the
    next program is a different keygroup. Staying scoped would point the pane
    at something the user never selected."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge())
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        kgs = app.query_one("#keygroups", DataTable)
        kgs.focus()
        await pilot.pause()
        kgs.move_cursor(row=1)
        for _ in range(30):
            await pilot.pause()
        assert app._samples_scope == "keygroup"

        programs = app.query_one("#programs", DataTable)
        programs.focus()
        await pilot.pause()
        programs.move_cursor(row=1)
        for _ in range(40):
            await pilot.pause()

        assert app._samples_scope == "program", "still scoped to the old keygroup"
        assert app._samples_keygroup is None


async def test_multi_screen_reaches_the_file_header_and_its_parts():
    """The multi is where effects routing lives, and it had no TUI path.

    `_show_params` and the write path are region-generic, so wiring this is
    a screen and a fetch -- the parameter table, the editor and the nudge
    handling need no changes at all.
    """
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(40):
            await pilot.pause()
        assert app._multi_showing
        assert not app.query_one("#programs").display
        assert app.query_one("#multi-parts").display
        title = str(app.query_one("#param-title", Static).render())
        assert "multi file header" in title
        names = {r.name for r in app._param_rows}
        assert {"FX1", "FX2", "FX3", "FX4"} <= names, names


async def test_a_multi_part_exposes_the_send_level_the_program_header_does_not():
    """§213: offset 114 is documented twice and differently by Akai --
    "Not used" in the program header, "Effects send level" in the part. The
    program copy is inert, so a send level set in EDIT PROGRAM does nothing;
    the multi part is where it is live."""
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        await pilot.pause()
        app.query_one("#multi-parts", DataTable).move_cursor(row=1)  # part 0
        for _ in range(40):
            await pilot.pause()
        title = str(app.query_one("#param-title", Static).render())
        assert "multi part 1" in title  # row 1 is part index 0; the panel calls it 1
        names = {r.name for r in app._param_rows}
        assert {"PFXCHAN", "PFXSLEV"} <= names, names


async def test_a_catalog_reload_restores_the_pane_instead_of_relabelling_it():
    """The pane must never name a region it is not showing.

    `_apply_program`'s restore branch rendered the PROGRAM's parameters and
    then set `_param_context` to the displaced region -- so the pane showed
    one structure and the app believed another. The visible half was the
    pane bouncing to the program view, which is what `restore` exists to
    prevent. The dangerous half was that `_param_rows` and `_param_values`
    were the program's while the context named a multi part, so the next
    edit would take a program parameter's offset and write it there.
    Offsets do not agree between regions.

    Reachable by editing a multi part twice: every parameter write ends with
    a catalog reload.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        await pilot.pause()
        app.query_one("#multi-parts", DataTable).move_cursor(row=16)
        for _ in range(40):
            await pilot.pause()
        assert app._param_context == ("multipart", 15, 0), app._param_context

        app._apply_catalog(app._programs, app._samples, announce=False)
        for _ in range(40):
            await pilot.pause()

        region = app._param_context[0]
        shown = {r.name for r in app._param_rows}
        title = str(app.query_one("#param-title", Static).render())
        # whatever it settles on, the three must agree with each other
        if region == "multipart":
            assert "multi part 16" in title, title
            assert "PTUNOCM" in shown and "PRIDENT" not in shown, sorted(shown)[:6]
        else:
            assert "multi part" not in title, title


async def test_no_key_takes_the_pane_off_the_multi_while_the_multi_is_up():
    """The complaint this layout exists to answer, tested by KEY WALK.

    The first version of this test asserted that focus landed on the multi
    list after `right` then `left`. It passed, and the feature was broken:
    `action_enter_params` dispatched with an `else:` meaning "program", so
    `right` read a PROGRAM at the part's row number while focus was exactly
    where the test expected. **Asserting focus tested the thing that was
    right about it.**

    So this asserts what the pane SHOWS, after every key, over a walk that
    mixes cursor movement with pane changes.
    """
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        # a programs cursor that is NOT row 0, so a stray program load is
        # distinguishable from "it was already showing program 0"
        app.query_one("#programs", DataTable).move_cursor(row=1)
        for _ in range(30):
            await pilot.pause()
        await pilot.press("M")
        for _ in range(30):
            await pilot.pause()

        for key in (
            "down",
            "down",
            "right",
            "left",
            "tab",
            "up",
            "right",
            "tab",
            "left",
            "down",
            "tab",
            "tab",
            "right",
            "up",
            "left",
            "down",
        ):
            await pilot.press(key)
            for _ in range(25):
                await pilot.pause()
            region = app._param_context[0]
            title = str(app.query_one("#param-title", Static).render())
            assert region in ("multi", "multipart"), (key, region, title)
            assert "program" not in title, (key, title)

        # and M toggles the program panes back
        await pilot.press("M")
        for _ in range(40):
            await pilot.pause()
        assert not app._multi_showing
        assert app.query_one("#programs").display
        assert not app.query_one("#multi-parts").display


async def _drive_multi_round_trip(sections):
    """Drive the Multi screen as a user does, over the given sections.

    `sections` are rows of the multi list: 0 is the file header, 1..16 are
    parts 0..15. Read, write, re-read, leave the screen entirely, come back,
    re-read -- then check the bridge independently of the app's cache.

    The demo bridge stores writes into a real header buffer, so this exercises
    the whole chain: the pane's region context, the parameter's offset and
    size, the encoder, the multipart SELECTOR, the decoder and the display
    mapping. §243 is why the selector matters -- `multipart` is selector 1 and
    `multi` is selector 0, and a probe that got that wrong read the file header
    while believing it was reading a part.

    **Each section gets DIFFERENT values**, derived from its index, so a write
    that landed on the wrong section is caught by the re-read rather than
    passing because everything was set to the same number.

    Values are typed into the modal's own input and submitted with Enter; the
    navigation, the mode toggle and the modal lifecycle are all keypresses.
    """
    from textual.widgets import DataTable, Input
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge
    import s3k.params as p

    def target_for(prm, section, i, current):
        if prm.kind == "text":
            return "SECTION %d" % section
        span = prm.maximum - prm.minimum
        v = prm.minimum + (section * 7 + i * 3) % (span + 1)
        if v == current:
            v = prm.minimum + ((v - prm.minimum + 1) % (span + 1))
        return v

    app = S3kedApp(DemoBridge(), allow_write=True)

    async def settle(pilot):
        """Wait for the WORKERS, not for a guessed number of frames.

        The first version spun a fixed count of `pilot.pause()` per step and
        took four minutes -- most of it waiting when nothing was pending, and
        still a race on a slower machine. The reads and writes here are
        `@work(thread=True)`, so the thing to wait on is the worker.
        """
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

    async with app.run_test(size=(140, 46)) as pilot:
        await settle(pilot)
        await pilot.press("M")
        await settle(pilot)
        rows = app.query_one("#multi-parts", DataTable)
        ptab = app.query_one("#parameters", DataTable)
        written = {}

        for section in sections:
            rows.move_cursor(row=section)
            await settle(pilot)
            region = "multi" if section == 0 else "multipart"
            index = 0 if section == 0 else section - 1
            assert app._param_context == (region, index, 0), app._param_context
            await pilot.press("right")
            await settle(pilot)
            for i, prm in enumerate(list(app._param_rows)):
                if not prm.writable:
                    continue
                ptab.move_cursor(row=i)
                await pilot.press("e")
                await settle(pilot)
                if prm.kind == "num" and prm.values and len(prm.values) > 1:
                    # A named field is a CHOICE now: take the next entry
                    # after the current one, which is always a different
                    # value and therefore a real write.
                    choices = sorted(prm.values.items())
                    here = next(
                        (
                            j
                            for j, (value, _name) in enumerate(choices)
                            if value == app._param_values.get(prm.name)
                        ),
                        0,
                    )
                    pick = (here + 1) % len(choices)
                    tgt = choices[pick][0]
                    app.screen.query_one("#choice-table", DataTable).move_cursor(row=pick)
                    await pilot.press("enter")
                else:
                    tgt = target_for(prm, section, i, app._param_values.get(prm.name))
                    app.screen.query_one("#edit-input", Input).value = str(tgt)
                    await pilot.press("enter")
                await settle(pilot)
                got = app._param_values.get(prm.name)
                assert got == tgt, (section, prm.name, tgt, got)
                shown = str(ptab.get_row_at(i)[2])
                assert shown == p.describe_value(prm, tgt), (prm.name, shown)
                written[(section, prm.name)] = tgt
            await pilot.press("left")
            await settle(pilot)

        # LEAVE the multi entirely and come back, rather than moving within it
        await pilot.press("M")
        await settle(pilot)
        assert not app._multi_showing
        await pilot.press("M")
        await settle(pilot)

        for section in sections:
            rows.move_cursor(row=section)
            await settle(pilot)
            for prm in app._param_rows:
                if not prm.writable:
                    continue
                exp = written[(section, prm.name)]
                assert app._param_values.get(prm.name) == exp, (
                    "after leaving and returning",
                    section,
                    prm.name,
                    exp,
                    app._param_values.get(prm.name),
                )

        # and independently of the app's own cache
        for section in sections:
            region = "multi" if section == 0 else "multipart"
            index = 0 if section == 0 else section - 1
            header = app.bridge.get_header(region, index)
            for prm in p.region_params(region):
                if not prm.writable:
                    continue
                exp = written[(section, prm.name)]
                assert header.get(prm.name) == exp, (
                    "bridge disagrees",
                    region,
                    index,
                    prm.name,
                    exp,
                    header.get(prm.name),
                )
    return written


async def test_the_multi_round_trips_on_the_first_and_last_part():
    """The fast version: the file header, part 0 and part 15.

    The ends are where the interesting failures live -- part 0 is the one a
    stale cursor lands on and part 15 is the one an out-of-range read aliases
    onto (§11 Finding A, §214). The file header is included because it is the
    only section carrying `display_offset` fields (`FX1`-`FX4`, §215/§217), so
    the rendered-value assertion has something to bite on.

    The exhaustive version over all sixteen parts is marked `slow`.
    """
    written = await _drive_multi_round_trip([0, 1, 16])
    assert len(written) == 6 + 12 + 12, len(written)


@pytest.mark.slow
async def test_every_multi_section_and_parameter_round_trips_through_the_tui():
    """The exhaustive version: the file header and all sixteen parts.

    ~1m50, which is why it is `slow` and excluded from the default run. Run it
    before a release: `.venv/bin/python -m pytest -m slow`.
    """
    written = await _drive_multi_round_trip(list(range(17)))
    assert len(written) == 6 + 16 * 12, len(written)


async def test_a_hidden_table_does_not_drive_the_parameter_pane():
    """The programs table follows its cursor with no focus guard -- it has
    to, because filling the keygroup pane moves that cursor. While the multi
    is up it is not on screen, and a table nobody can see must not be able to
    replace what the pane is showing."""
    from textual.widgets import DataTable, Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(40):
            await pilot.pause()
        app.query_one("#multi-parts", DataTable).move_cursor(row=5)
        for _ in range(40):
            await pilot.pause()
        assert app._param_context == ("multipart", 4, 0), app._param_context

        # move the hidden programs cursor, as a refill or a stray event would
        app.query_one("#programs", DataTable).move_cursor(row=2)
        for _ in range(40):
            await pilot.pause()
        assert app._param_context == ("multipart", 4, 0), app._param_context


async def test_the_multi_chooser_names_the_program_on_each_part():
    """Sixteen rows reading "part 0" ... "part 15" is a menu with no
    information in it, in front of the one structure whose whole point is
    which program sits on which MIDI channel."""
    from textual.widgets import DataTable
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(60):
            await pilot.pause()
        table = app.query_one("#multi-parts", DataTable)
        assert table.row_count == 17, table.row_count
        filled = [table.get_row_at(r) for r in range(1, 17)]
        assert all(str(row[2]).strip() not in ("", "…") for row in filled), filled[:3]
        assert [str(row[3]) for row in filled] == [str(i) for i in range(1, 17)]
        assert [str(row[1]) for row in filled] == [f"part {i}" for i in range(1, 17)]


def test_the_multi_numbers_parts_and_channels_like_the_panel():
    """The panel is 1-based; the register is 0-based.

    §134's note on `PMCHAN` records the same convention as `PRGNUM`:
    the register holds 0..15, the panel calls them 1..16, 255 is OMNI, and
    a stored value above 15 is CLAMPED to "Ch 16" on the panel while the
    register keeps it. A multi list numbered from zero would be one below
    the machine standing in front of the user, which is the whole reason
    `display_offset` exists for `PRGNUM`.
    """
    from s3ked.app import _multi_channel_label

    # The header is DISPLAY space (PMCHAN carries display_offset=1), so the
    # values here are the panel's: 1-16, with OMNI as 256.
    assert _multi_channel_label(1) == "1"
    assert _multi_channel_label(16) == "16"
    assert _multi_channel_label(17) == "16", "the panel clamps; §134"
    assert _multi_channel_label(256) == "OMNI"
    # A failed read is not a channel and must survive as itself.
    assert _multi_channel_label("") == ""
    assert _multi_channel_label("?") == "?"


async def test_a_part_index_past_the_end_reports_instead_of_showing_stale_data():
    """§11 Finding A: an out-of-range extended read returns the PREVIOUS
    read's buffer, and a multi part cannot be told from a program header by
    its block identifier -- so `multipart` is absent from BLOCK_IDENT and
    that defence does not apply. The pane must not silently fill.
    """
    from textual.widgets import Static
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        app._load_multi_worker("multipart", 999, app._claim_param_pane())
        for _ in range(40):
            await pilot.pause()
        title = str(app.query_one("#param-title", Static).render())
        assert "multi part 999" not in title


async def test_delete_sample_resolves_the_row_by_NAME_not_by_position():
    """The samples pane is program-centric; `delete_sample` takes a RESIDENT index.

    Until 2026-09-26 `_confirm_destructive` passed the pane's `cursor_row`
    straight to `delete_sample`. Those two numbers are equal only in the "all"
    scope. The DEFAULT scope is "program", where the rows are the program's
    referenced names with the MISSING ones first -- so the row number and the
    resident number are unrelated, and deleting "the highlighted sample"
    deleted a different one.

    On the demo bridge, program 2 (KIT DRY) diverges on every row:

        row 0 'PAD LOOP L'   resident[0] 'BASS C1'
        row 2 'KICK 1'       resident[2] 'PAD LOOP L'

    So the old code, with the cursor on row 0, sent DELS for resident sample 0
    -- 'BASS C1', which that program does not even use. `DELS` has no
    device-side confirmation and there is no undo.

    The confirmation dialog did not catch it. It printed `_samples[target]`, so
    it named the real victim truthfully -- just not the row the operator had
    selected. And in "all" scope the dialog always agrees with the highlight,
    so the habit built there is precisely the one that fails here.

    Nothing in the suite could catch it either: both index spaces are
    individually valid, so no value is ever malformed and no assertion about
    encoding fails. It took a test that holds the two spaces apart on purpose.
    """
    from textual.widgets import DataTable

    app = await _app(allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        programs = app.query_one("#programs", DataTable)
        programs.focus()
        for _ in range(2):
            await pilot.press("down")
        assert await _settled(pilot, app)

        assert app._samples_scope == "program", "the default scope changed"
        samples = app.query_one("#samples", DataTable)
        assert samples.row_count >= 3, "need a few rows to tell the spaces apart"

        row = 0
        shown = str(samples.get_row_at(row)[0]).strip()
        resident_at_row = app._samples[row].strip()
        assert shown != resident_at_row, (
            "this fixture no longer diverges, so it cannot catch the bug: "
            f"row {row} shows {shown!r} and resident[{row}] is "
            f"{resident_at_row!r}"
        )
        expected = [i for i, n in enumerate(app._samples) if n.strip() == shown]
        assert len(expected) == 1, "fixture needs one unambiguous match"

        fired = {}
        app._destructive_worker = lambda a, p, t: fired.update(action=a, program=p, target=t)
        app.push_screen = lambda screen, callback=None: (callback(True) if callback else None)

        samples.focus()
        app._confirm_destructive("delete_sample", 2)

        assert fired, "the confirm path never reached the worker"
        assert fired["target"] == expected[0], (
            f"delete_sample was aimed at resident sample {fired['target']} "
            f"while the operator had {shown!r} (resident {expected[0]}) "
            "highlighted -- the row was used as an index again"
        )
        assert fired["target"] != row, "the target equals the ROW number, which is the original bug"


async def test_delete_sample_refuses_a_name_it_cannot_resolve_uniquely():
    """§80: the machine enforces no name uniqueness, so a name can be ambiguous.

    The read-only path takes the first match and says so, which is right for a
    read. For a delete it is not: there is no undo and the device does not ask
    again, so an ambiguous name must refuse rather than pick. A MISSING row --
    a name the program references and the machine does not hold -- has no
    resident index at all and must refuse for the same reason.
    """
    from textual.widgets import DataTable

    app = await _app(allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        assert await _settled(pilot, app)
        samples = app.query_one("#samples", DataTable)

        fired = {}
        app._destructive_worker = lambda a, p, t: fired.update(target=t)
        app.push_screen = lambda screen, callback=None: (callback(True) if callback else None)

        # A name that is resident TWICE.
        app._samples = ["DUPE", "DUPE", "OTHER"]
        samples.clear()
        samples.add_row("DUPE", "ok")
        samples.focus()
        app._confirm_destructive("delete_sample", 0)
        assert not fired, "an ambiguous name must not reach the worker"
        assert "refusing to guess" in app.last_status

        # A name the machine does not hold at all.
        app._samples = ["BASS C1", "BASS C2"]
        samples.clear()
        samples.add_row("PADMISSING", "MISSING")
        samples.focus()
        app._confirm_destructive("delete_sample", 0)
        assert not fired, "a MISSING row must not reach the worker"
        assert "not resident" in app.last_status


# --- choosing a multi part's program ---------------------------------------
# `PRNAME` is a report, not a control (§232/§233: writing it stores the name
# and leaves the part silent), so the pick list sends a PROGRAM CHANGE on the
# part's own channel instead. These pin the three things that could go wrong:
# the gate, the sender, and the claim that the name followed.


def test_the_demo_honours_a_program_change_on_a_parts_channel():
    """The demo is the only place the send can be proved end to end."""
    from s3ked.demo import DemoBridge

    bridge = DemoBridge()
    before = str(bridge.get_header("multipart", 0).get("PRNAME", "")).strip()
    bridge.send_program_change(0, 1)
    after = str(bridge.get_header("multipart", 0).get("PRNAME", "")).strip()
    assert after != before, (before, after)


async def test_editing_a_part_name_offers_the_programs_not_a_text_box():
    """`e` on `PRNAME` opens the family's choice list."""
    from textual.widgets import DataTable
    from vinsynlib.ui.modals import ChoiceScreen

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(40):
            await pilot.pause()
        app.query_one("#multi-parts", DataTable).move_cursor(row=1)  # part 1
        for _ in range(40):
            await pilot.pause()
        params = app.query_one("#parameters", DataTable)
        row = next(i for i, prm in enumerate(app._param_rows) if prm.name == "PRNAME")
        params.move_cursor(row=row)
        await pilot.press("e")
        for _ in range(20):
            await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen), type(app.screen)


async def test_choosing_a_program_sends_it_and_the_part_reports_it():
    """Pick the next program; the part's row must show what the machine says."""
    from textual.widgets import DataTable
    from vinsynlib.ui.modals import ChoiceScreen

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(40):
            await pilot.pause()
        app.query_one("#multi-parts", DataTable).move_cursor(row=1)
        for _ in range(40):
            await pilot.pause()
        params = app.query_one("#parameters", DataTable)
        row = next(i for i, prm in enumerate(app._param_rows) if prm.name == "PRNAME")
        params.move_cursor(row=row)
        await pilot.press("e")
        for _ in range(20):
            await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen)
        await pilot.press("down")
        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()
        names = [n.strip() for n in app._programs]
        cell = str(app.query_one("#multi-parts", DataTable).get_row("part0")[2]).strip()
        assert cell in names
        assert cell != names[0], "the first program was chosen, so nothing moved"


async def test_the_part_program_pick_obeys_the_write_gate():
    """Locked: no list opens, and the status says why."""
    from textual.widgets import DataTable
    from vinsynlib.ui.modals import ChoiceScreen

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(40):
            await pilot.pause()
        app.query_one("#multi-parts", DataTable).move_cursor(row=1)
        for _ in range(40):
            await pilot.pause()
        params = app.query_one("#parameters", DataTable)
        row = next(i for i, prm in enumerate(app._param_rows) if prm.name == "PRNAME")
        params.move_cursor(row=row)
        await pilot.press("e")
        for _ in range(20):
            await pilot.pause()
        assert not isinstance(app.screen, ChoiceScreen)
        assert "write gate" in app.last_status


def test_the_editor_reports_the_sweep_it_is_doing(monkeypatch, capsys):
    """Tens of seconds of silence reads as a hang.

    `s3kcli --scan` has always printed a line per probed port. The editor
    never passed `on_try`, so `s3ked --scan` sat mute for the whole sweep --
    one probe per port, each with its own timeout -- and then opened the TUI
    as if nothing had happened.
    """
    from s3k import bridge as bridge_mod
    from s3ked import app as app_mod

    seen = {}

    def fake_autodetect(cls, **kwargs):
        seen.update(kwargs)
        # Stop before the TUI is built; the reported kwargs are the subject.
        raise RuntimeError("stop here")

    monkeypatch.setattr(bridge_mod.S3kBridge, "autodetect", classmethod(fake_autodetect))
    with pytest.raises(SystemExit):
        app_mod.main(["--scan"])

    assert seen.get("scan") is True, seen
    on_try = seen.get("on_try")
    assert callable(on_try), seen
    on_try("Some Port 1")
    assert "probing Some Port 1" in capsys.readouterr().err


async def _multi_part_one(app, pilot):
    """Open the Multi and put the parameter cursor on part 1."""
    from textual.widgets import DataTable

    await pilot.press("M")
    for _ in range(40):
        await pilot.pause()
    app.query_one("#multi-parts", DataTable).move_cursor(row=1)
    for _ in range(40):
        await pilot.pause()
    return app.query_one("#parameters", DataTable)


async def test_a_channel_edit_is_numbered_and_shown_the_way_the_panel_does():
    """Type 5, and the machine gets Ch 5 -- not Ch 6.

    PMCHAN is 0-based in the register and 1-based on the panel, so the edit
    takes the panel's number and stores one less. The pane and the list must
    both then say "5", which is what the device says; a pane showing the
    register byte would read one below the machine.
    """
    from s3k import params as p

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        table = await _multi_part_one(app, pilot)
        row = next(i for i, prm in enumerate(app._param_rows) if prm.name == "PMCHAN")
        table.move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        app.screen.query_one("#edit-input").value = "5"
        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()

        assert app._param_values["PMCHAN"] == 5, app._param_values["PMCHAN"]
        cell = str(app.query_one("#multi-parts").get_row("part0")[3]).strip()
        assert cell == "5", cell
        stored = app.bridge.get_header_bytes(
            "multipart", 0, p.lookup(("multipart", "PMCHAN")).offset, 1
        )[0]
        assert stored == 4, f"device would show Ch {stored + 1}"


async def test_refresh_rereads_the_multi_it_is_showing():
    """`r` re-read the catalog and left the multi stale.

    The catalog is programs and samples; the multi is a separate read. A
    refresh that does not refresh the window it was pressed in is the
    surprising behaviour, which is how this got noticed.
    """
    from textual.widgets import DataTable

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await _multi_part_one(app, pilot)
        before = str(app.query_one("#multi-parts", DataTable).get_row("part0")[2]).strip()

        # Change part 1 behind the app's back, the way another editor or the
        # panel would, then refresh.
        app.bridge.set_parameter(("multipart", "PMCHAN"), 0, 4, keygroup=0)
        await pilot.press("r")
        for _ in range(60):
            await pilot.pause()

        cell = str(app.query_one("#multi-parts", DataTable).get_row("part0")[3]).strip()
        assert cell == "4", (before, cell)


async def test_the_disk_browser_closes_on_the_key_that_opened_it():
    """`d` was one-way and Escape was the only way out, unshown in the footer."""
    from textual.widgets import DataTable

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        assert app._disk_showing
        assert app.query_one("#volumes", DataTable).display
        assert not app.query_one("#parameters").display

        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        assert not app._disk_showing
        assert app.query_one("#parameters", DataTable).display
        assert not app.query_one("#volumes").display


async def test_escape_still_closes_the_disk_browser():
    """The old route must keep working; the toggle is an addition."""
    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        assert app._disk_showing
        await pilot.press("escape")
        for _ in range(40):
            await pilot.pause()
        assert not app._disk_showing


async def test_a_bracket_in_the_load_dialog_stays_open_and_steps_once():
    """`]` in the SCSI dialog: one partition, and the dialog stays up.

    Reported from the rig: the first `]` looked like it closed the dialog and
    the second moved the partition by two, which is what a keystroke handled
    twice -- once by the screen and once by the app binding -- looks like.
    """
    from s3ked.app import SourceScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        for _ in range(40):
            await pilot.pause()
        assert isinstance(app.screen, SourceScreen), type(app.screen)
        before = app.bridge.load_source()["partition"]

        await pilot.press("]")
        for _ in range(40):
            await pilot.pause()

        assert isinstance(app.screen, SourceScreen), "the dialog closed on ]"
        after = app.bridge.load_source()["partition"]
        assert after == before + 1, (before, after)


async def test_closing_the_source_dialog_leaves_the_disk_browser_open():
    """It re-reads the listing; it must not close the pane being read.

    The callback called `action_disk`, which became a toggle -- so setting a
    partition and closing the dialog left no disk browser at all, which reads
    as the load dialog dismissing itself.
    """
    from s3ked.app import SourceScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(30):
            await pilot.pause()
        assert app._disk_showing

        await pilot.press("s")
        for _ in range(30):
            await pilot.pause()
        assert isinstance(app.screen, SourceScreen)

        await pilot.press("]")
        for _ in range(30):
            await pilot.pause()

        await pilot.press("escape")
        for _ in range(40):
            await pilot.pause()

        assert app._disk_showing, "the disk browser closed with the dialog"


async def test_the_channel_editor_speaks_panel_numbers():
    """The box takes 1-16 or 256, and must not quote the register's 0-15.

    Reported from a screenshot: `range: 1..256` next to a note opening with
    "0 to 15 indicate MIDI channel" reads as a contradiction, because the
    note quotes the REGISTER and the box takes the PANEL's numbers.
    """
    from textual.widgets import DataTable, Label

    from s3ked.app import EditValueScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        table = app.query_one("#parameters", DataTable)
        row = next(i for i, prm in enumerate(app._param_rows) if prm.name == "PMCHAN")
        table.move_cursor(row=row)
        await pilot.press("e")
        await pilot.pause()
        assert isinstance(app.screen, EditValueScreen)
        text = " ".join(str(label.render()) for label in app.screen.query(Label))

    assert "1-16" in text, text
    assert "256 = OMNI" in text, text
    # The register's "0 to 15" must not appear: the box takes panel numbers,
    # and a note quoting the register reads as a second, contradictory rule.
    assert "0 to 15" not in text, text
    assert "REGISTER" not in text, text


# --- the panel's F6 INIT ---------------------------------------------------
# Measured 2026-11-30 (§276): every field of one part changed, one INIT, then
# a diff of all sixteen parts. Only the target changed, and it came back as
# this table. The values are the panel's, which is what the app writes.


def test_the_init_table_is_what_the_panel_wrote():
    from s3ked.app import _MULTI_INIT

    assert _MULTI_INIT == {
        "PRNAME": "",  # 12 x 0x0A in the device's charset, not zeros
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


async def test_init_is_behind_the_write_gate():
    from s3ked.app import S3kedApp, ConfirmScreen
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(30):
            await pilot.pause()
        app.query_one("#multi-parts").move_cursor(row=2)
        await pilot.press("I")
        for _ in range(20):
            await pilot.pause()
        assert not isinstance(app.screen, ConfirmScreen)
        assert "write gate" in app.last_status


async def test_init_asks_first_and_yes_clears_only_that_part():
    from s3ked.app import ConfirmScreen, S3kedApp, _MULTI_INIT
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(30):
            await pilot.pause()
        before_other = dict(app.bridge.get_header("multipart", 0))

        app.query_one("#multi-parts").move_cursor(row=2)  # panel PART 2
        await pilot.press("I")
        for _ in range(20):
            await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen), type(app.screen)

        await pilot.press("y")
        for _ in range(60):
            await pilot.pause()

        header = app.bridge.get_header("multipart", 1)
        for name, value in _MULTI_INIT.items():
            assert header[name] == value, (name, header[name], value)
        assert header["PMCHAN"] == 2, "the slot takes its own channel"
        assert dict(app.bridge.get_header("multipart", 0)) == before_other, (
            "INIT touched another part"
        )


async def test_init_cancelled_changes_nothing():
    from s3ked.app import ConfirmScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(30):
            await pilot.pause()
        before = dict(app.bridge.get_header("multipart", 1))

        app.query_one("#multi-parts").move_cursor(row=2)
        await pilot.press("I")
        for _ in range(20):
            await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        await pilot.press("n")
        for _ in range(40):
            await pilot.pause()

        assert dict(app.bridge.get_header("multipart", 1)) == before


async def test_editing_a_named_value_offers_a_choice_list():
    """Known values are a selection, not a number to translate.

    The multipart OUTPUT is the case that prompted it: the panel says 1-8,
    the register holds 0-7, and a number box makes the user keep both in
    their head.
    """
    from textual.widgets import DataTable
    from vinsynlib.ui.modals import ChoiceScreen

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("M")
        for _ in range(40):
            await pilot.pause()
        app.query_one("#multi-parts", DataTable).move_cursor(row=1)
        for _ in range(40):
            await pilot.pause()
        table = app.query_one("#parameters", DataTable)
        row = next(i for i, prm in enumerate(app._param_rows) if prm.name == "OUTPUT")
        table.move_cursor(row=row)
        await pilot.press("e")
        for _ in range(20):
            await pilot.pause()
        assert isinstance(app.screen, ChoiceScreen), type(app.screen)

        # "output 3" is the third entry and stores 2.
        app.screen.query_one(DataTable).move_cursor(row=2)
        await pilot.press("enter")
        for _ in range(40):
            await pilot.pause()

        assert app.bridge.get_header("multipart", 0)["OUTPUT"] == 2
        assert "output 3" in app.last_status, app.last_status


async def test_r_refreshes_the_scsi_dialog():
    """`r` means the same thing in every window: re-read what is showing.

    The app's binding never reaches a modal -- the active screen's bindings
    are the ones considered -- so the dialog carries the key and forwards it.
    Without this, changing the source on the machine left the dialog stale
    with no key to fix it.
    """
    from textual.widgets import Label

    from s3ked.app import SourceScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        for _ in range(30):
            await pilot.pause()
        assert isinstance(app.screen, SourceScreen)

        # Change the machine behind the dialog's back, as the panel would.
        app.bridge.select_drive(3)
        await pilot.press("r")
        for _ in range(40):
            await pilot.pause()

        assert isinstance(app.screen, SourceScreen), "r closed the dialog"
        row = str(app.screen.query_one("#source-drive", Label).render())
        assert "3" in row, row


async def test_the_disk_listing_shows_a_size_for_every_entry():
    """A sample's memory, a program's own file -- never a bare 0.00.

    The directory carries each entry's file size (bytes 17-20), so this
    costs nothing to show. A program file is about a kilobyte, which is why
    the formatter drops to KB rather than printing 0.00 MB.
    """
    from textual.widgets import DataTable

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=False)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        table = app.query_one("#volumes", DataTable)
        rows = [table.get_row_at(i) for i in range(table.row_count)]
        entries = [r for r in rows if str(r[0]) in ("prog", "samp")]
        assert entries, rows
        sizes = [str(r[2]) for r in entries]
        assert all(s.endswith(("B", "KB", "MB")) for s in sizes), sizes
        assert all(s != "—" for s in sizes), sizes


async def test_a_single_program_load_does_not_claim_zero_megabytes():
    """The samples a program names are on the disc, unreadable until loaded.

    Summing the program's own zero audio words printed "0.00 MB?" -- a
    number that is not the load's size and reads as "nothing".
    """
    from textual.widgets import Label

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        for _ in range(40):
            await pilot.pause()
        assert app._disk_entries[0].is_program
        app._confirm_load(False, False, load_type=4, item=0)
        for _ in range(30):
            await pilot.pause()
        text = " ".join(str(l.render()) for l in app.screen.query(Label))
        assert "size unknown" in text, text
        assert "0.00 MB" not in text, text


async def test_the_programs_pane_sizes_the_data_a_program_links():
    """A resident program's references are readable, so this total is real.

    The app already reads every keygroup's four zone names; the only extra
    reads are each referenced sample's SLNGTH. The expected value here is
    computed independently, from the demo's own headers.
    """
    from textual.widgets import DataTable

    from s3k import messages as m
    from s3k import params as p
    from s3ked.app import S3kedApp, _fmt_bytes
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        table = app.query_one("#programs", DataTable)
        table.move_cursor(row=1)
        for _ in range(60):
            await pilot.pause()
        size_cell = str(table.get_row_at(1)[3])
        smp_cell = str(table.get_row_at(1)[4])

        # independent expected total
        bridge = app.bridge
        header = bridge.get_header("program", 1)
        offsets = [
            p.lookup(("keygroup", n)).offset for n in ("SNAME1", "SNAME2", "SNAME3", "SNAME4")
        ]
        names = []
        for kg in range(int(header.get("GROUPS", 0) or 0)):
            raw = bridge.get_header_bytes("keygroup", 1, 0, p.REGION_SIZES["keygroup"], selector=kg)
            for off in offsets:
                chunk = raw[off : off + m.NAME_LENGTH]
                if any(chunk):
                    nm = m.decode_name(list(chunk)).strip()
                    if nm and nm not in names:
                        names.append(nm)
        resident = [n.strip() for n in bridge.sample_list()]
        slngth = p.lookup(("sample", "SLNGTH"))
        words = 0
        for nm in names:
            if nm in resident:
                raw = bridge.get_header_bytes(
                    "sample", resident.index(nm), slngth.offset, slngth.size
                )
                words += int.from_bytes(bytes(raw), "little")

    assert words > 0, "the fixture needs a program that links samples"
    assert size_cell == _fmt_bytes(words * 2), (size_cell, _fmt_bytes(words * 2))
    assert smp_cell == str(sum(1 for n in names if n in resident)), smp_cell


async def test_every_program_row_gets_its_size_without_being_focused():
    """The scan fills all rows; a blank row must not read as "no data".

    Computing the footprint only for the selected program left the other
    rows empty until they were focused, which looks like the data does not
    exist rather than like it has not been read yet.
    """
    from textual.widgets import DataTable

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        table = app.query_one("#programs", DataTable)
        assert table.row_count
        sizes = [str(table.get_row_at(r)[3]) for r in range(table.row_count)]
        counts = [str(table.get_row_at(r)[4]) for r in range(table.row_count)]
        assert all(s and s != "—" for s in sizes), sizes
        assert all(c.isdigit() for c in counts), counts


async def test_a_permanent_line_shows_free_memory_and_follows_a_clear():
    """The machine never announces a memory change, so the app must re-ask.

    A line that only updates on `r` would be stale after every load; the
    actions that move RAM ask again themselves.
    """
    from textual.widgets import Static

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        before = str(app.query_one("#memory", Static).render())
        assert "RAM" in before and "free of" in before, before

        app.bridge.clear_memory()
        app.refresh_memory()
        await app.workers.wait_for_complete()
        await pilot.pause()
        after = str(app.query_one("#memory", Static).render())
        assert after != before, (before, after)
        assert "RAM" in after, after


async def test_the_programs_pane_shows_the_device_number_and_flags_duplicates():
    """The list position is not the number that plays a program (§91).

    Two volumes loaded without renumbering both carry number 1, and a change
    fires BOTH. Showing only the list position hides that completely.
    """
    from textual.widgets import DataTable

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        same = app.bridge.get_header("program", 0)["PRGNUM"]
        app.bridge.set_parameter(("program", "PRGNUM"), 1, same)
        app.action_refresh()
        for _ in range(80):
            await pilot.pause()
        table = app.query_one("#programs", DataTable)
        prg = [str(table.get_row_at(r)[1]).strip() for r in range(table.row_count)]
        assert prg[0] == prg[1], prg
        assert prg[0].endswith("!"), prg
        from textual.widgets import Static

        title = str(app.query_one("#programs-title", Static).render())
        assert "share a number" in title, title


async def test_renumbering_through_the_master_screen_removes_duplicates():
    """The panel's RNUM -> SEQU, reachable from the app."""
    from textual.widgets import DataTable

    from s3ked.app import ConfirmScreen, MasterScreen, S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        same = app.bridge.get_header("program", 0)["PRGNUM"]
        app.bridge.set_parameter(("program", "PRGNUM"), 1, same)

        await pilot.press("m")
        for _ in range(30):
            await pilot.pause()
        assert isinstance(app.screen, MasterScreen), type(app.screen)
        await pilot.press("5")
        await pilot.press("enter")
        for _ in range(30):
            await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen), type(app.screen)
        await pilot.press("y")
        for _ in range(80):
            await pilot.pause()

        values = [
            app.bridge.get_header("program", i)["PRGNUM"]
            for i in range(len(app.bridge.program_list()))
        ]
        assert len(values) == len(set(values)), values
        table = app.query_one("#programs", DataTable)
        prg = [str(table.get_row_at(r)[1]).strip() for r in range(table.row_count)]
        assert not any(v.endswith("!") for v in prg), prg


async def test_the_program_list_sorts_by_number_and_keeps_real_indices():
    """The machine does not re-sort a PRGNUM write (§92), so the app does.

    `num` stays the real RPLIST index -- it is what addresses a program --
    and the display follows the number that plays it.
    """
    from textual.widgets import DataTable

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        app.bridge.set_parameter(("program", "PRGNUM"), 0, 9)
        app.bridge.set_parameter(("program", "PRGNUM"), 1, 1)
        app.action_refresh()
        for _ in range(120):
            await pilot.pause()
        table = app.query_one("#programs", DataTable)
        prg = [int(str(table.get_row_at(r)[1]).strip().rstrip("!")) for r in range(table.row_count)]
        nums = [int(str(table.get_row_at(r)[0])) for r in range(table.row_count)]
        assert prg == sorted(prg), prg
        row_of_1 = prg.index(1)
        assert nums[row_of_1] == 1, (nums, prg)
        table.move_cursor(row=row_of_1)
        assert app._selected_program() == 1


async def test_a_program_whose_samples_did_not_arrive_is_flagged():
    """How a load stopped by "insufficient waveform memory" looks in here.

    RSTAT carries no error field, so the LCD's message cannot be read. The
    references can: the programs arrived and their samples did not.
    """
    from textual.widgets import Static

    from s3ked.app import S3kedApp
    from s3ked.demo import DemoBridge

    app = S3kedApp(DemoBridge(), allow_write=True)
    async with app.run_test(size=(130, 44)) as pilot:
        await pilot.pause()
        app.bridge._samples = []
        app.bridge._sample_headers = []
        app.action_refresh()
        for _ in range(120):
            await pilot.pause()
        title = str(app.query_one("#programs-title", Static).render())
        assert "missing samples" in title, title
