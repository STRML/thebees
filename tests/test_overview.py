import asyncio
import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import fakeredis

from thebees import board, cli, settings, store

ROOM = "overview-room"
BASE_MS = 1_795_902_722_000


def _fake_redis():
    return fakeredis.FakeRedis(decode_responses=True)


def _text_of(widget):
    renderable = widget.render()
    return renderable.plain if hasattr(renderable, "plain") else str(renderable)


class GoalStoreAndCLITests(unittest.TestCase):
    def setUp(self):
        self._orig_env = {k: os.environ.get(k) for k in ("THEBEES_AGENT", "SWARM_AGENT")}
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)
        self.r = _fake_redis()

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_goal_cli_set_read_update_clear_and_worker_guard(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli.cmd_goal(self.r, SimpleNamespace(room=ROOM, text=None, subtitle=None, clear=False, json=True))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue()), {"room": ROOM, "goal": "", "subtitle": ""})

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli.cmd_goal(
                self.r,
                SimpleNamespace(
                    room=ROOM,
                    text="Promote Stable, build Video QA",
                    subtitle="Qualify Wave 25, add continuous video QA.",
                    clear=False,
                    json=False,
                ),
            )
        self.assertEqual(rc, 0)
        self.assertIn("Promote Stable, build Video QA", buf.getvalue())
        self.assertIn("Qualify Wave 25", buf.getvalue())

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli.cmd_goal(
                self.r,
                SimpleNamespace(room=ROOM, text=None, subtitle="New summary.", clear=False, json=True),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(buf.getvalue()),
            {"room": ROOM, "goal": "Promote Stable, build Video QA", "subtitle": "New summary."},
        )

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli.cmd_goal(
                self.r,
                SimpleNamespace(room=ROOM, text="Wave 27", subtitle=None, clear=False, json=True),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue()), {"room": ROOM, "goal": "Wave 27", "subtitle": ""})

        os.environ["THEBEES_AGENT"] = "w1"
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc = cli.cmd_goal(
                self.r,
                SimpleNamespace(room=ROOM, text="Hijack", subtitle=None, clear=False, json=False),
            )
        self.assertEqual(rc, 2)
        self.assertEqual(store.get_goal(self.r, ROOM), ("Wave 27", ""))
        os.environ.pop("THEBEES_AGENT", None)

        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            rc = cli.cmd_goal(
                self.r,
                SimpleNamespace(room=ROOM, text="Oops", subtitle=None, clear=True, json=False),
            )
        self.assertEqual(rc, 2)

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli.cmd_goal(self.r, SimpleNamespace(room=ROOM, text=None, subtitle=None, clear=True, json=False))
        self.assertEqual(rc, 0)
        self.assertIn("no goal set", buf.getvalue())
        self.assertEqual(store.get_goal(self.r, ROOM), ("", ""))

    def test_roll_room_and_archive_carry_goal_metadata(self):
        store.join_member(self.r, "old", "coordinator", role="coordinator")
        self.r.xadd(store.k_stream("old"), store.make_fields("coordinator", "all", "go"))
        store.set_goal(self.r, "old", "Ship Wave 27", "Six live fixes and 10-bit HEVC.")
        status, aid = store.roll_room(self.r, "old", "new", 3600)
        self.assertEqual(status, "ok")
        self.assertEqual(store.get_goal(self.r, "new"), ("Ship Wave 27", "Six live fixes and 10-bit HEVC."))
        self.assertEqual(
            store.get_goal(self.r, "old", archive_id=aid),
            ("Ship Wave 27", "Six live fixes and 10-bit HEVC."),
        )
        snap = board.fetch(self.r, "old", "-", 0, archive_id=aid)
        self.assertEqual((snap.goal, snap.goal_subtitle), ("Ship Wave 27", "Six live fixes and 10-bit HEVC."))


class OverviewRenderUnitTests(unittest.TestCase):
    def _seed_state(self):
        r = _fake_redis()
        store.set_goal(
            r,
            ROOM,
            "Promote Stable, build Video QA, cook Wave 26",
            "Qualify Wave 25, add continuous video QA, mine Wave 26 wins.",
        )
        store.join_member(r, ROOM, "coordinator", role="coordinator")
        for i in range(1, 5):
            name = f"w25-{i}"
            store.join_member(r, ROOM, name, role="worker", track="Wave 25 verification and compliance")
            r.hset(store.k_member(ROOM, name), mapping={"state": "retired", "verified": "2026-12-25T18:00:00+00:00"})
        for i in range(1, 3):
            name = f"vtv-{i}"
            store.join_member(r, ROOM, name, role="worker", track="VictoryTV polish, lift architecture")
            r.hset(store.k_member(ROOM, name), mapping={"state": "retired", "verified": "2026-12-25T18:10:00+00:00"})
        for name in ("o1", "o2", "o4", "o6"):
            store.join_member(r, ROOM, name, role="worker")
            r.hset(store.k_member(ROOM, name), mapping={"state": "retired", "verified": "2026-12-25T18:20:00+00:00"})
        for name in ("w27-metal-gfx-serial", "w27-phone-detective"):
            store.join_member(r, ROOM, name, role="worker")
            r.hset(store.k_member(ROOM, name), "state", "working")
        store.join_member(r, ROOM, "v-chaos", role="verifier", track="Wave 25 verification and compliance")
        store.join_member(r, ROOM, "v-deslop", role="verifier-lite")
        store.join_member(r, ROOM, "cancelled-worker", role="worker", track="Wave 25 verification and compliance")
        r.hset(store.k_member(ROOM, "cancelled-worker"), "state", "retired")
        r.xadd(store.k_stream(ROOM), store.make_fields("coordinator", "all", "start"))

        state = board.BoardState(ROOM)
        state.ingest(board.fetch(r, ROOM, "-", 0))
        return state

    def test_overview_groups_counts_and_rendering(self):
        state = self._seed_state()
        groups = state.overview_groups()
        self.assertEqual([g.title for g in groups], [
            "VictoryTV polish, lift architecture",
            "Wave 25 verification and compliance",
            "Other",
        ])
        self.assertTrue(groups[-1].is_other)
        self.assertEqual([len(g.members) for g in groups], [2, 4, 6])

        rendered, targets = board.overview_view(state, 110)
        plain = rendered.plain
        lines = plain.splitlines()
        self.assertEqual(len(lines), 5)  # header + goal + 3 groups
        self.assertEqual(len(targets), 5)
        self.assertIsNone(targets[0])
        self.assertIsNone(targets[1])
        self.assertIn("Overview · 10 of 12 tasks done", lines[0])
        self.assertIn("Promote Stable, build Video QA, cook Wave 26", lines[1])
        self.assertIn("Qualify Wave 25", lines[1])
        self.assertIn("2/2", lines[2])
        self.assertIn("done", lines[2])
        self.assertIn("4/4", lines[3])
        self.assertIn("done", lines[3])
        self.assertIn("Other", lines[4])
        self.assertIn("4/6", lines[4])
        self.assertIn("w27-metal-gfx-serial, w27-phone-detective working", lines[4])
        for line in lines:
            self.assertLessEqual(len(line), 110)

    def test_overview_large_group_bar_and_overflow_and_narrow_width(self):
        r = _fake_redis()
        store.join_member(r, ROOM, "coordinator", role="coordinator")
        # 18 members in one track -> proportionally scaled into OVERVIEW_MAX_BAR (12) cells
        for i in range(18):
            name = f"m{i:02d}"
            store.join_member(r, ROOM, name, role="worker", track="Mega Track")
            if i < 10:
                r.hset(store.k_member(ROOM, name), "verified", "2026-12-25T18:00:00+00:00")
            elif i < 14:
                r.hset(store.k_member(ROOM, name), "state", "working")
            elif i < 16:
                r.hset(store.k_member(ROOM, name), "state", "blocked")
            else:
                r.hset(store.k_member(ROOM, name), "state", "waiting")
        for extra in range(5):
            store.join_member(r, ROOM, f"x{extra}", role="worker", track=f"Track {extra}")
        state = board.BoardState(ROOM)
        state.ingest(board.fetch(r, ROOM, "-", 0))

        bar = board.overview_bar(state, state.overview_groups()[0].members, board.OVERVIEW_MAX_BAR)
        self.assertEqual(bar.cell_len, board.OVERVIEW_MAX_BAR)
        self.assertEqual(bar.plain, board.OVERVIEW_BAR_CHAR * board.OVERVIEW_MAX_BAR)
        # Every active bucket (green, blue, blocked, idle) gets at least one cell
        colors = {span.style for span in bar.spans}
        self.assertTrue({board.GREEN, board.BLUE, board.hive.BLOCKED_HEX}.issubset(colors))

        # Overflow cap keeps lines <= max_rows and summarizes hidden tracks
        capped, targets = board.overview_view(state, 90, max_rows=4)
        self.assertEqual(len(capped.plain.splitlines()), 4)
        self.assertEqual(len(targets), 4)
        self.assertIsNone(targets[-1])
        self.assertIn("+4 more tracks", capped.plain.splitlines()[-1])

        # Narrow terminal fits every line cleanly
        narrow, _ = board.overview_view(state, 40)
        for line in narrow.plain.splitlines():
            self.assertLessEqual(board.cell_len(line), 40)

    def test_overview_untrusted_markup_is_literal_and_ultra_renders(self):
        r = _fake_redis()
        store.set_ultra(r, ROOM, True)
        store.set_goal(r, ROOM, "[bold red]Ship[/bold red]", "[blink]fast[/blink]")
        store.join_member(r, ROOM, "w1", role="deep", track="[italic]Track[/italic]")
        r.hset(store.k_member(ROOM, "w1"), "state", "working")
        state = board.BoardState(ROOM)
        state.ingest(board.fetch(r, ROOM, "-", 0))
        rendered, _ = board.overview_view(state, 100)
        plain = rendered.plain
        self.assertIn("[bold red]Ship[/bold red]", plain)
        self.assertIn("[blink]fast[/blink]", plain)
        self.assertIn("[italic]Track[/italic]", plain)
        self.assertIn("🔥 Overview", plain)
        self.assertIn("w1 cooking", plain)


class OverviewBoardScreenTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.r = _fake_redis()
        store.join_member(self.r, ROOM, "coordinator", role="coordinator", harness="claude", model="opus")
        self.r.xadd(
            store.k_stream(ROOM),
            {"from": "coordinator", "to": "all", "body": "kickoff", "kind": "msg"},
            id=f"{BASE_MS}-0",
        )

    def _add_tracked_workers(self):
        store.set_goal(self.r, ROOM, "Ship Overview", "Grouped progress bars on the board.")
        store.join_member(self.r, ROOM, "w1", role="worker", track="Track A", harness="claude", model="opus")
        self.r.hset(store.k_member(ROOM, "w1"), mapping={"state": "retired", "verified": "2026-12-25T18:00:00+00:00"})
        store.join_member(self.r, ROOM, "w2", role="worker", track="Track B", harness="codex", model="gpt-5")
        self.r.hset(store.k_member(ROOM, "w2"), "state", "working")
        store.join_member(self.r, ROOM, "w3", role="worker", harness="agy", model="gemini-helium-high")
        self.r.hset(store.k_member(ROOM, "w3"), "state", "waiting")

    async def test_overview_auto_shows_toggles_with_O_and_clicks_select_member(self):
        self._add_tracked_workers()
        app = board.ThebeesBoard(self.r, ROOM, interval=0)
        async with app.run_test(size=(120, 48)) as pilot:
            app.apply(board.fetch(self.r, ROOM, "-", 0))
            await pilot.pause()
            ov = app.query_one("#overview")
            self.assertTrue(ov.display)
            self.assertTrue(app.query_one("#overview-rule").display)
            text = _text_of(ov)
            self.assertIn("Overview · 1 of 3 tasks done", text)
            self.assertIn("Ship Overview", text)
            self.assertIn("Track A", text)
            self.assertIn("Track B", text)
            self.assertIn("Other", text)

            # Click Track B row (line 3: header=0, goal=1, Track A=2, Track B=3) -> selects w2
            await pilot.click("#overview", offset=(4, 3))
            await pilot.pause()
            self.assertEqual(app.state.member_name(), "w2")
            self.assertEqual(app.state.focus, "roster")

            # Pressing O hides Overview; pressing O again restores it
            await pilot.press("O")
            await pilot.pause()
            self.assertFalse(ov.display)
            self.assertFalse(app.query_one("#overview-rule").display)
            await pilot.press("O")
            await pilot.pause()
            self.assertTrue(ov.display)

            # Typing O in compose types literally and does not toggle Overview
            await pilot.press("m", "O")
            await pilot.pause()
            self.assertEqual(app.query_one("#compose-input").value, "O")
            self.assertTrue(ov.display)
            await pilot.press("escape")
            await pilot.pause()

            # Zoom hides #top (including #overview); esc restores
            await pilot.press("z")
            await pilot.pause()
            self.assertFalse(app.query_one("#top").display)
            await pilot.press("escape")
            await pilot.pause()
            self.assertTrue(ov.display)

    async def test_overview_auto_hides_without_tracks_or_goal_and_never_overflows_footer(self):
        store.join_member(self.r, ROOM, "w1", role="worker")
        app = board.ThebeesBoard(self.r, ROOM, interval=0)
        async with app.run_test(size=(100, 40)) as pilot:
            app.apply(board.fetch(self.r, ROOM, "-", 0))
            await pilot.pause()
            self.assertFalse(app.query_one("#overview").display)
            # Pressing O forces Overview on for untracked room
            await pilot.press("O")
            await pilot.pause()
            self.assertTrue(app.query_one("#overview").display)
            self.assertIn("Other", _text_of(app.query_one("#overview")))

        # With many tracks across tight/tiny sizes, footer is never overlapped
        self._add_tracked_workers()
        for i in range(8):
            store.join_member(self.r, ROOM, f"t{i}", role="worker", track=f"Extra Track {i}")
            self.r.hset(store.k_member(ROOM, f"t{i}"), "state", "working")
        app2 = board.ThebeesBoard(self.r, ROOM, interval=0)
        async with app2.run_test(size=(100, 48)) as pilot:
            app2.apply(board.fetch(self.r, ROOM, "-", 0))
            await pilot.pause()
            for size in ((100, 48), (80, 30), (80, 22), (60, 14), (40, 8)):
                await pilot.resize_terminal(*size)
                await pilot.pause()
                foot_top = app2.query_one("#bottom").region.y
                for wid in ("#header", "#overview", "#roster", "#posts", "#message"):
                    widget = app2.query_one(wid)
                    if widget.display and widget.region.height:
                        self.assertLessEqual(widget.region.bottom, foot_top, f"{wid} overflowed at {size}")

    async def test_settings_modal_cycles_overview_mode_and_persists(self):
        self._add_tracked_workers()
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "board.json")
            app = board.ThebeesBoard(self.r, ROOM, interval=0, settings=settings.Settings(path))
            async with app.run_test(size=(120, 48)) as pilot:
                app.apply(board.fetch(self.r, ROOM, "-", 0))
                await pilot.pause()
                self.assertEqual(app.state.overview_mode, "auto")
                await pilot.press("comma")
                await pilot.pause()
                # Overview is index 3 (after view, bell, message)
                await pilot.press("down", "down", "down", "right", "right", "escape")
                await pilot.pause()
                self.assertEqual(app.state.overview_mode, "off")
                self.assertFalse(app.query_one("#overview").display)
            with open(path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh), {"overview": "off"})


if __name__ == "__main__":
    unittest.main()
