"""The hive: layout and drawing on plain state, then keys, clicks and settings through the real board."""
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from unittest import mock

try:
    import fakeredis
except ImportError:  # pragma: no cover
    fakeredis = None

from thebees import board, cli, hive, settings, store
try:
    from tests.test_board import ROOM, SIZE, BoardCase, text_of
except ModuleNotFoundError:
    from test_board import ROOM, SIZE, BoardCase, text_of

TRACKS = {"Oracle fixtures": ("oracle", "seam"), "Planner": ("plan",), "Shared kernels": ("kernel", "prims", "cooler")}


def make_state(tracks=TRACKS, **changes):
    st = board.BoardState("r")
    st.members = {"boss": {"role": "coordinator", "state": "working", "present": True}}
    for title, names in tracks.items():
        for name in names:
            st.members[name] = {"role": "worker", "track": title, "state": "working", "present": True, **changes.get(name, {})}
    st.loaded = True
    st.assign_colors()
    return st


def words(rows):
    return "\n".join("".join(segment.text for segment in row) for row in rows)


def plain(scene, st, now=1000.0):
    return words(scene.frame(st, now))


def widths(scene, st):
    return [sum(segment.cell_length for segment in row) for row in scene.frame(st, 1000.0)]


def roster_of(app):
    pane = app.query_one("#roster")
    return text_of(pane) if pane.pixels is None else words(pane.pixels)


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class HiveDrawingTests(unittest.TestCase):
    def test_every_size_draws_exactly_its_own_rows_and_columns(self):
        for count in range(0, 9):
            st = make_state({f"Track {i}": (f"a{i}", f"b{i}") for i in range(count)})
            for cols, rows in ((60, 12), (118, 18), (118, 44), (200, 60)):
                scene = hive.build(st, cols, rows)
                if scene is None:
                    continue
                self.assertEqual(widths(scene, st), [cols] * rows, (count, cols, rows))

    def test_cells_stay_inside_the_canvas_and_never_overlap(self):
        for count in range(1, 12):
            for size in ((118, 36), (118, 88), (200, 120), (60, 90)):
                radius, centers = hive.layout(count, *size)
                self.assertEqual(len(centers), count)
                for x, y in centers:
                    self.assertGreaterEqual(min(x - radius, size[0] - x - radius), -0.01)
                    self.assertGreaterEqual(min(y, size[1] - y) - radius * hive.S3 / 2, -0.01)
                for i, (ax, ay) in enumerate(centers):
                    for bx, by in centers[i + 1:]:
                        self.assertGreaterEqual(((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5, radius * hive.S3 - 0.01)

    def test_a_window_too_small_has_no_hive(self):
        self.assertIsNone(hive.build(make_state(), 30, 8))

    def test_tracks_that_do_not_fit_merge_into_one_cell_and_lose_no_member(self):
        st = make_state({f"Track {i:02}": (f"m{i}",) for i in range(30)})
        queen, tracks = hive.group_tracks(st)
        fitted = hive.fit_tracks(tracks, 118, 44)
        self.assertLess(len(fitted), 30)
        self.assertIn("more", fitted[-1].title)
        self.assertEqual(sorted(n for t in fitted for n in t.members), sorted(f"m{i}" for i in range(30)))

    def test_merged_tracks_still_count_for_the_coordinator(self):
        st = make_state({f"Track {i:02}": (f"m{i}",) for i in range(30)}, m29={"verified": "x"})
        self.assertIn("1/30", plain(hive.build(st, 118, 44), st))

    def test_counts_come_from_verified_members_and_a_retired_one_needs_the_mark_to_stay(self):
        st = make_state(
            prims={"verified": "2026-12-01"}, kernel={"state": "retired"}, cooler={"state": "retired", "verified": "x"},
        )
        _, tracks = hive.group_tracks(st)
        shared = next(t for t in tracks if t.title == "Shared kernels")
        self.assertEqual(shared.members, ("prims", "cooler"))
        shown = plain(hive.build(st, 118, 44), st)
        self.assertIn("2/2", shown)
        self.assertIn("0/2", shown)
        self.assertIn("2 of 5 done", shown)

    def test_members_without_a_track_group_by_role_and_are_not_counted_as_undone(self):
        st = make_state({})
        st.members = {**st.members, **{
            "v": {"role": "verifier", "state": "waiting", "present": True}, "op": {"present": True},
            "boss2": {"role": "coordinator", "state": "working", "present": True},
        }}
        queen, tracks = hive.group_tracks(st)
        self.assertEqual(queen, "boss")
        self.assertEqual([(t.title, t.counted) for t in tracks], [("coordinator", False), ("guests", False), ("verifier", False)])
        shown = plain(hive.build(st, 118, 44), st)
        self.assertNotIn("0/", shown)
        self.assertIn("3 members", shown)

    def test_a_selected_member_past_the_room_in_its_cell_is_shown(self):
        st = make_state({"Busy": tuple(f"w{i:02}" for i in range(40))})
        st.member = "w39"
        scene = hive.build(st, 118, 18)
        self.assertIn("hidden", plain(scene, st))
        self.assertIn("w39", scene.spot_of)
        self.assertEqual(len(scene.spot_of), len(scene.spots))

    def test_clicks_land_on_the_bee_that_was_drawn_there(self):
        st = make_state()
        scene = hive.build(st, 118, 44)
        for spot in scene.spots:
            self.assertEqual(scene.member_at(spot.x, spot.y // 2 + 2), spot.name)
        self.assertIsNone(scene.member_at(0, 0))

    def test_a_still_member_does_not_move_and_a_working_one_does(self):
        def frames(status):
            st = make_state({"T": ("w",)}, w={"state": status})
            st.members["boss"]["state"] = "waiting"
            drawn = set()
            for st.frame in range(8):
                drawn.add(str(hive.build(st, 80, 24).frame(st, 1000.0)))
            return len(drawn)

        self.assertEqual(frames("waiting"), 1)
        self.assertGreater(frames("working"), 4)

    def test_recent_posts_draw_arcs_to_a_member_a_group_and_everyone_then_fade_away(self):
        st = make_state(plan={"groups": ["pair"]}, seam={"groups": ["pair"]})
        st.posts = [board.Post(i, f"{i}-0", 0, "oracle", to, "x", "msg") for i, to in ((1, "@kernel"), (2, "@pair"), (3, "all"))]
        st.recent_posts = {1: 999.5, 2: 999.5, 3: 999.5}
        scene = hive.build(st, 118, 44)
        arcs = [(a, b) for a, b, _, _ in hive.beams(st, 1000.0, scene.spot_of)]
        self.assertIn(("oracle", "kernel"), arcs)
        self.assertIn(("oracle", "plan"), arcs)
        self.assertIn(("oracle", "seam"), arcs)
        self.assertLessEqual(len(arcs), hive.MAX_BEAMS)
        self.assertNotIn(("oracle", "oracle"), arcs)
        self.assertEqual(hive.beams(st, 1000.0 + hive.BEAM_SECONDS, scene.spot_of), [])
        quiet = make_state(plan={"groups": ["pair"]}, seam={"groups": ["pair"]})
        self.assertNotEqual(scene.frame(st, 1000.0), hive.build(quiet, 118, 44).frame(quiet, 1000.0))

    def test_rows_nothing_moves_on_are_reused(self):
        st = make_state()
        scene = hive.build(st, 118, 44)
        first = scene.frame(st, 1000.0)
        st.frame += 5
        second = scene.frame(st, 1000.0)
        reused = sum(a is b for a, b in zip(first, second))
        self.assertGreater(reused, 15)
        self.assertLess(reused, 44)

    def test_wide_titles_and_odd_text_keep_the_grid(self):
        st = make_state({"設計 と 実装 の トラック": ("w",), "a" * 90: ("x",), "two\nlines": ("y",)})
        for rows in (18, 44):
            self.assertEqual(widths(hive.build(st, 118, rows), st), [118] * rows)


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class HiveBoardTests(BoardCase):
    def setUp(self):
        super().setUp()
        self.r.hset(store.k_member(ROOM, "w1"), "track", "Board work")

    def make(self, hive_full=False, **values):
        return board.ThebeesBoard(self.r, ROOM, interval=0, settings=settings.Settings(**values), hive_full=hive_full)

    async def test_v_switches_the_roster_and_back(self):
        app = self.make()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("v")
            await pilot.pause()
            self.assertTrue(text_of(app.query_one("#roster-label")).startswith("Hive · 3 members"))
            self.assertIn("Board work", roster_of(app))
            self.assertGreaterEqual(app.query_one("#posts").size.height, board.MIN_POST_ROWS)
            self.assertIn("coordinator", text_of(app.query_one("#detail")))
            await pilot.press("v")
            await pilot.pause()
            self.assertIn("● working", roster_of(app))
            self.assertTrue(text_of(app.query_one("#roster-label")).startswith("Roster"))

    async def test_a_short_window_keeps_the_cards_and_says_so(self):
        for i in range(2, 9):
            self.member(f"w{i}", role="worker", state="working")
        app = self.make(view="hive")
        async with app.run_test(size=(80, 24)) as pilot:
            await self.load(app, pilot)
            self.assertIn("window too small for the hive", text_of(app.query_one("#roster-label")))
            self.assertIn("● working", roster_of(app))
            for height in (24, 28, 30):
                with self.subTest(height=height):
                    await pilot.resize_terminal(80, height)
                    await pilot.pause()
                    self.assert_panes_above_footer(app)

    async def test_full_hive_fits_above_the_footer_with_or_without_a_log(self):
        for i in range(2, 9):
            self.member(f"w{i}", role="worker", state="working")
        app = self.make(hive_full=True, view="hive")
        async with app.run_test(size=(80, 24)) as pilot:
            await self.load(app, pilot)
            self.assert_panes_above_footer(app)
            self.assertFalse(app.query_one("#posts-sec").display)
            await pilot.press("l")
            await pilot.pause()
            self.assert_panes_above_footer(app)
            self.assertGreater(app.query_one("#message").region.height, 0)

    async def test_the_full_hive_fills_the_screen_and_esc_brings_the_posts_back(self):
        app = self.make(hive_full=True, view="hive")
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            self.assertFalse(app.query_one("#posts-sec").display)
            self.assertFalse(app.query_one("#msg-sec").display)
            self.assertGreater(app.query_one("#roster").size.height, 35)
            await pilot.press("tab")
            self.assertEqual(app.state.focus, "roster")
            await pilot.press("l")
            await pilot.pause()
            self.assertTrue(app.query_one("#msg-sec").display)
            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.query_one("#msg-sec").display)
            await pilot.press("escape")
            await pilot.pause()
            self.assertTrue(app.query_one("#posts-sec").display)
            self.assertTrue(app.state.hive_shown)
            await pilot.press("z")
            await pilot.pause()
            self.assertFalse(app.query_one("#posts-sec").display)

    async def test_arrows_numbers_and_clicks_select_members(self):
        app = self.make(hive_full=True, view="hive")
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            seen = [app.state.member_name()]
            for _ in range(2):
                await pilot.press("right")
                seen.append(app.state.member_name())
            self.assertEqual(sorted(seen), ["coordinator", "verifier", "w1"])
            await pilot.press("up", "up", "up")
            self.assertEqual(app.state.member_name(), "coordinator")
            await pilot.press("3")
            await pilot.pause()
            chosen = app.state.member_name()
            self.assertEqual(chosen, app.state.active()[2])
            target = next(s for s in app.state.hive_scene[1].spots if s.name != chosen)
            app.board.click_pane("roster", mock.Mock(x=target.x, y=target.y // 2 + 2))
            self.assertEqual(app.state.member_name(), target.name)

    async def test_the_hive_animates_on_the_board_clock_without_changing_height(self):
        app = self.make(view="hive")
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            height = app.query_one("#roster").size.height
            drawn = set()
            for _ in range(12):
                self.tick(app, 1)
                await pilot.pause()
                drawn.add(str(app.query_one("#roster").pixels))
                self.assertEqual(app.query_one("#roster").size.height, height)
            self.assertGreater(len(drawn), 2)

    async def test_settings_change_the_board_at_once_and_are_saved(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "sub", "board.json")
            app = board.ThebeesBoard(self.r, ROOM, interval=0, settings=settings.Settings(path))
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                await pilot.press("comma")
                await pilot.pause()
                await pilot.press("right", "down", "right", "down", "right")
                await pilot.press("escape")
                await pilot.pause()
                self.assertEqual((app.state.view, app.state.bell, app.state.show_message), ("hive", True, False))
                self.assertTrue(app.state.hive_shown)
            with open(path) as f:
                self.assertEqual(json.load(f), {"view": "hive", "bell": True, "message": False})
            again = board.ThebeesBoard(self.r, ROOM, interval=0, settings=settings.Settings(path))
            async with again.run_test(size=SIZE) as pilot:
                await self.load(again, pilot)
                self.assertTrue(again.state.hive_shown)
                self.assertFalse(again.state.show_message)

    async def test_hiding_the_message_pane_works_from_the_full_hive_and_the_comms_map(self):
        for opened in ((), ("g",)):
            app = self.make(hive_full=True, view="hive")
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                await pilot.press(*opened, "comma")
                await pilot.pause()
                await pilot.press("down", "down", "right", "escape")
                await pilot.pause()
                self.assertFalse(app.state.show_message)
                self.assertTrue(app.state.hive_full)
                self.assertEqual(app.state.show_graph, bool(opened))

    async def test_search_and_filter_bring_the_posts_back_from_the_full_hive(self):
        for key in ("slash", "p"):
            app = self.make(hive_full=True, view="hive")
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                await pilot.press(key)
                await pilot.pause()
                self.assertTrue(app.query_one("#posts-sec").display, key)

    async def test_z_zooms_an_open_log_rather_than_leaving_the_hive(self):
        app = self.make(hive_full=True, view="hive")
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("l", "tab", "z")
            await pilot.pause()
            self.assertTrue(app.state.zoom and app.state.hive_full)

    async def test_a_setting_that_cannot_be_saved_still_applies_and_says_why(self):
        with tempfile.TemporaryDirectory() as folder:
            blocker = os.path.join(folder, "file")
            open(blocker, "w").close()
            app = board.ThebeesBoard(self.r, ROOM, interval=0, settings=settings.Settings(os.path.join(blocker, "board.json")))
            async with app.run_test(size=SIZE) as pilot:
                await self.load(app, pilot)
                await pilot.press("comma")
                await pilot.pause()
                await pilot.press("right")
                await pilot.pause()
                self.assertIn("not saved", text_of(app.screen.query_one("#settings-box")))
                self.assertEqual(app.state.view, "hive")

    async def test_the_picker_opens_settings_and_hands_them_to_the_next_board(self):
        app = board.ThebeesApp(self.r, picker_interval=0, board_interval=0)
        async with app.run_test(size=SIZE) as pilot:
            await pilot.pause(0.3)
            await pilot.press("comma")
            await pilot.pause()
            self.assertIsInstance(app.screen, board.SettingsModal)
            await pilot.press("right", "escape")
            await pilot.pause()
            app.open_room(ROOM)
            await pilot.pause(0.5)
            self.assertEqual(app.screen.state.view, "hive")

    async def test_typing_a_message_does_not_trigger_the_view_or_settings_keys(self):
        app = self.make()
        async with app.run_test(size=SIZE) as pilot:
            await self.load(app, pilot)
            await pilot.press("m")
            await pilot.pause()
            await pilot.press("v", "comma")
            await pilot.pause()
            self.assertEqual(app.query_one("#compose-input").value, "v,")
            self.assertEqual(app.state.view, "cards")


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "board.json")

    def put(self, text):
        with open(self.path, "w") as f:
            f.write(text)

    def test_a_missing_file_gives_defaults_and_is_not_created_by_reading(self):
        loaded = settings.Settings(self.path)
        self.assertEqual(
            (loaded.values, loaded.problem),
            ({"view": "cards", "overview": "auto", "bell": False, "message": True}, ""),
        )
        self.assertFalse(os.path.exists(self.path))

    def test_a_broken_file_gives_defaults_and_a_reason(self):
        for text in ("{oops", "[1, 2]", "\"hive\""):
            self.put(text)
            loaded = settings.Settings(self.path)
            self.assertEqual(loaded["view"], "cards")
            self.assertIn("using defaults", loaded.problem)

    def test_unknown_values_fall_back_one_key_at_a_time(self):
        self.put(json.dumps({"view": "spiral", "bell": 1, "message": False}))
        self.assertEqual(
            settings.Settings(self.path).values,
            {"view": "cards", "overview": "auto", "bell": False, "message": False},
        )

    def test_saving_one_key_keeps_the_rest_of_the_file(self):
        self.put(json.dumps({"bell": True, "later": 3}))
        mine = settings.Settings(self.path, view="hive")
        other = settings.Settings(self.path)
        other.step("message", 1)
        mine.step("bell", 1)
        with open(self.path) as f:
            self.assertEqual(json.load(f), {"bell": False, "later": 3, "message": False})

    def test_without_a_path_nothing_is_saved(self):
        with mock.patch.object(settings, "write") as write:
            self.assertEqual(settings.Settings().step("view", 1), "")
        write.assert_not_called()


@unittest.skipIf(fakeredis is None, "fakeredis/textual not installed")
class ViewCommandTests(unittest.TestCase):
    def run_view(self, *argv):
        with mock.patch.object(board, "browse") as browse, mock.patch.object(store, "connect"), \
                mock.patch.object(board, "default_path", return_value=None), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(list(argv)), 0)
        return browse.call_args

    def test_view_hive_opens_the_room_with_a_full_hive_for_this_run(self):
        call = self.run_view("view", "hive", "--room", "r1")
        self.assertEqual(call.args[1], "r1")
        self.assertTrue(call.kwargs["hive_full"])
        self.assertEqual(call.kwargs["settings"]["view"], "hive")

    def test_view_cards_and_board_do_not_fill_the_screen(self):
        self.assertFalse(self.run_view("view", "cards").kwargs["hive_full"])
        self.assertFalse(self.run_view("board").kwargs["hive_full"])


if __name__ == "__main__":
    unittest.main()
