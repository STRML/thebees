"""Tests for worker-side verifier lenses, failover seam, Claude lockdown, agy budget, and verdict promotion."""
import os
import shutil
import tempfile
import types
import unittest
from unittest import mock

import fakeredis

from thebees import config as thebees_config
from thebees import spawn, store, worker


def _fake_worker(
    r=None,
    *,
    agent="v1",
    room="room",
    coordinator="coord",
    seat=None,
    cfg=None,
    state_dir=None,
    workspace="/tmp/ws",
    claude_flags=None,
    model="sonnet",
    effort=None,
):
    w = worker.Worker.__new__(worker.Worker)
    w.r = r
    w.agent = agent
    w.room = room
    w.coordinator = coordinator
    w.seat = seat or {"kind": "claude"}
    w.cfg = cfg if cfg is not None else {}
    w.workspace = workspace
    w.claude_flags = list(claude_flags) if claude_flags is not None else list(thebees_config.DEFAULT_CLAUDE_FLAGS)
    w.model = model
    w.effort = effort
    w.url = "redis://localhost:6379/0"
    w.harness = w.seat.get("kind", "claude")
    w.key = "seat"
    w.turn_started_at = None
    w.block_keys = ()
    w.block_cleared_before = 0.0
    w.resumed_session = False
    w.compact_tokens = 0
    w.idle_compact_tokens = 0
    w.idle_compact_seconds = 0
    w.failover_tried = None
    w.wake_omitted = None
    if state_dir is not None:
        w.state_dir = state_dir
    return w


class LensPromptAndMigrationTest(unittest.TestCase):
    def test_system_prompt_appends_lens_after_template_expansion_and_ignores_redis_lens(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="claude", model="sonnet")
        secret_file = os.path.join(tmp, "secret.txt")
        with open(secret_file, "w", encoding="utf-8") as f:
            f.write("DO NOT READ THIS")
        # Even if Redis `lens` looks like a path, system_prompt must NEVER open it.
        r.hset(store.k_member("room", "v1"), "lens", secret_file)

        state_dir = os.path.join(tmp, "state", "room")
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, "v1.lens"), "w", encoding="utf-8") as f:
            f.write("Check {REPLY} and {BODY_GUIDE} literally.")

        w = _fake_worker(r, state_dir=state_dir)
        prompt = w.system_prompt()
        self.assertIn("Check {REPLY} and {BODY_GUIDE} literally.", prompt)
        self.assertNotIn("DO NOT READ THIS", prompt)

    def test_system_prompt_without_state_dir_works_for_worker_new(self):
        w = _fake_worker(r=None, state_dir=None)
        w.role = "worker"
        prompt = w.system_prompt()
        self.assertIn("Pass the body on stdin.", prompt)

    def test_stdout_system_prompt_and_render_omit_thebees_send(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")
        w = _fake_worker(r, seat={"kind": "agy", "writes": False})
        sys_prompt = w.system_prompt()
        self.assertNotIn("thebees send", sys_prompt)
        self.assertNotIn("Pass the body on stdin", sys_prompt)
        self.assertIn("VERDICT: PASS <sha-or-plan-id>", sys_prompt)
        self.assertIn("NO_REPLY", sys_prompt)
        rendered = w.render([{"id": "1-0", "from": "coord", "to": "v1", "kind": "msg", "topic": "", "body": "hi"}])
        self.assertNotIn("Reply on the board:", rendered)

    def test_own_state_names_and_migrate_state_dir_moves_lens(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        old_dir = os.path.join(tmp, "room1")
        os.makedirs(old_dir, exist_ok=True)
        with open(os.path.join(old_dir, "v1.lens"), "w", encoding="utf-8") as f:
            f.write("pentester lens")

        w = _fake_worker(state_dir=old_dir, room="room1")
        self.assertIn("v1.lens", w._own_state_names())

        with mock.patch.object(worker.store, "state_root", return_value=tmp):
            w._migrate_state_dir("room2")

        new_lens = os.path.join(tmp, "room2", "v1.lens")
        self.assertTrue(os.path.exists(new_lens))
        self.assertFalse(os.path.exists(os.path.join(old_dir, "v1.lens")))
        with open(new_lens, encoding="utf-8") as f:
            self.assertEqual(f.read(), "pentester lens")


class FailoverLensSeamTest(unittest.TestCase):
    def test_failover_preserves_lens_needs_tools_and_no_snapshot(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="claude", model="sonnet")
        r.hset(
            store.k_member("room", "v1"),
            mapping={
                "auto_seat": "1",
                "lens": "user:custom",
                "lens_needs_tools": "1",
                "no_snapshot": "1",
            },
        )
        w = _fake_worker(r)
        captured = {}

        def fake_failover(cfg, spawn_args, redis_conn, now, harness):
            captured["args"] = spawn_args
            return None, None

        with mock.patch.object(spawn, "failover_pick_and_join", side_effect=fake_failover):
            result = w.attempt_failover([])

        self.assertFalse(result)
        args = captured["args"]
        self.assertIsNone(args.lens)
        self.assertEqual(args.lens_label, "user:custom")
        self.assertTrue(args.lens_needs_tools)
        self.assertTrue(args.no_snapshot)


class ClaudeLockdownTest(unittest.TestCase):
    def test_claude_verifier_strips_write_and_gh_tools_across_forms(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="claude", model="sonnet")
        cases = [
            (["--allowedTools", "Edit", "Write", "Read", "Bash(gh:*)", "Bash(thebees:*)", "--verbose"], ["Read", "Bash(thebees:*)"]),
            (["--allowedTools", "Edit,Write,Read,Bash(gh:*)", "--verbose"], ["Read"]),
            (["--allowedTools=Edit,Write,Read,Bash(gh:*)"], ["--allowedTools=Read"]),
            (["--allowedTools", "Edit", "Write", "Bash(gh:*)", "--verbose"], []),
            (["--allowedTools=Edit,Write,Bash(gh:*)"], []),
        ]
        for flags, expected_kept in cases:
            with self.subTest(flags=flags):
                w = _fake_worker(r, cfg={}, claude_flags=flags)
                argv, _, _ = worker.claude_seat(w, "hi", "")
                for forbidden in ("Edit", "Write", "Bash(gh:*)"):
                    # Must not appear in --allowedTools values.
                    for idx, tok in enumerate(argv):
                        if tok.startswith("--allowedTools="):
                            self.assertNotIn(forbidden, tok.split("=", 1)[1].split(","))
                        elif tok == "--allowedTools":
                            j = idx + 1
                            while j < len(argv) and not argv[j].startswith("-"):
                                self.assertNotIn(forbidden, argv[j].split(","))
                                j += 1
                if not expected_kept:
                    self.assertNotIn("--allowedTools", argv)
                    self.assertFalse(any(a.startswith("--allowedTools=") for a in argv))
                else:
                    for item in expected_kept:
                        self.assertTrue(any(item in a for a in argv), argv)
                self.assertIn("--disallowedTools", argv)
                dis_idx = argv.index("--disallowedTools")
                self.assertEqual(argv[dis_idx + 1 : dis_idx + 4], ["Edit", "Write", "Bash(gh:*)"])

    def test_claude_verifier_works_without_config_yaml_and_avoids_duplicate_disallowed(self):
        w = _fake_worker(
            r=None,
            cfg=None,
            claude_flags=["--allowedTools", "Edit", "--disallowedTools", "Edit", "Write", "Bash(gh:*)"],
        )
        w.role = "verifier-lite"
        argv, _, _ = worker.claude_seat(w, "hi", "")
        self.assertNotIn("--allowedTools", argv)
        self.assertEqual(argv.count("--disallowedTools"), 1)


class VerdictParserAndPromotionTest(unittest.TestCase):
    def test_verdict_parser_strict_rules(self):
        self.assertEqual(worker.parse_verdict_line("Looks good.\nVERDICT: PASS abc1234"), ("PASS", "abc1234"))
        self.assertEqual(worker.parse_verdict_line("Issues.\n**VERDICT: CHANGES_NEEDED plan-0123456789ab**"), ("CHANGES_NEEDED", "plan-0123456789ab"))
        self.assertEqual(worker.parse_verdict_line("Done.\n`VERDICT: PASS deadbeef`"), ("PASS", "deadbeef"))
        # Fenced blocks ignored
        fenced = "Review:\n```\nVERDICT: PASS abc1234\n```\n"
        self.assertIsNone(worker.parse_verdict_line(fenced))
        tilde_fenced = "Review:\n~~~\nVERDICT: PASS abc1234\n~~~\n"
        self.assertIsNone(worker.parse_verdict_line(tilde_fenced))
        # Trailing punctuation rejected
        self.assertIsNone(worker.parse_verdict_line("VERDICT: PASS abc1234."))
        self.assertIsNone(worker.parse_verdict_line("VERDICT: PASS abc1234,"))
        self.assertIsNone(worker.parse_verdict_line("VERDICT: PASS abc1234)"))
        # Non-final line rejected
        self.assertIsNone(worker.parse_verdict_line("VERDICT: PASS abc1234\nOne more note."))

    def _run_wake_with_reply(self, r, w, msgs, reply_text):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        w.state_dir = tmp
        w.follow_move = lambda: False
        w.any_wakes = lambda m: True
        w.render = lambda m: "prompt"
        w.stream_head = lambda: "0-0"
        w.set_state = lambda *a, **kw: None
        w.start_quota_refresh = lambda: None
        w.pause_quota_refresh = lambda: None
        w.heartbeat = lambda stop: None
        w.fatal = lambda res: None
        w.record_turn = lambda out, res, save=True: {"session": "s1", "text": reply_text}
        w.posted_since = lambda head, skip_carried=False: False
        w.clear_failover_note = lambda: None
        w.run_seat = lambda prompt, **kw: types.SimpleNamespace(returncode=0, stdout=reply_text, stderr="")
        w.wake(msgs)
        return r.xrange(store.k_stream(w.room), "-", "+")

    def test_agy_verdict_changes_needed_cc_delivery_and_ping_pong_guard(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "coord", role="coordinator")
        store.join_member(r, "room", "w1", role="worker")
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")
        store.join_member(r, "room", "v2", role="verifier", harness="claude", model="sonnet")
        store.join_member(r, "room", "bystander", role="worker")

        w = _fake_worker(r, agent="v1", coordinator="coord", seat={"kind": "agy", "writes": False})
        msgs = [
            {"id": "1-0", "from": "bystander", "to": "v1", "kind": "fyi", "body": "fyi note"},
            {"id": "2-0", "from": "bystander", "to": "coord,v1", "cc": "v1", "kind": "msg", "body": "cc note"},
            {"id": "3-0", "from": "w1", "to": "v1", "kind": "msg", "body": "check abc1234"},
            {"id": "4-0", "from": "v2", "to": "v1", "kind": "msg", "body": "peer question"},
        ]
        entries = self._run_wake_with_reply(r, w, msgs, "Found bug.\nVERDICT: CHANGES_NEEDED abc1234")
        self.assertEqual(len(entries), 1)
        _, fields = entries[0]
        self.assertEqual(fields["kind"], store.VERDICT)
        self.assertEqual(fields["status"], "CHANGES_NEEDED")
        self.assertEqual(fields["sha"], "abc1234")
        self.assertEqual(fields["auto"], "1")
        self.assertEqual(fields["to"], "w1,coord,v2")
        self.assertEqual(fields["cc"], "coord,v2")
        self.assertNotIn("bystander", fields["to"])

        # Peer verifier waking on that auto-generated verdict must NOT loop (auto_kind -> ECHO).
        w2 = _fake_worker(r, agent="v2", coordinator="coord", seat={"kind": "agy", "writes": False})
        verdict_msg = dict(fields, id=entries[0][0])
        entries2 = self._run_wake_with_reply(r, w2, [verdict_msg], "VERDICT: PASS abc1234")
        self.assertEqual(len(entries2), 2)
        _, fields2 = entries2[1]
        self.assertEqual(fields2["kind"], worker.ECHO)
        self.assertEqual(fields2["auto"], "1")

    def test_held_verdict_wakes_the_coordinator_as_a_question_and_leaves_the_commit_pending(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "coord", role="coordinator")
        store.join_member(r, "room", "w1", role="worker")
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")

        w = _fake_worker(r, agent="v1", coordinator="coord", seat={"kind": "agy", "writes": False})
        msgs = [{"id": "1-0", "from": "w1", "to": "v1", "kind": "msg", "body": "check abc1234"}]
        entries = self._run_wake_with_reply(r, w, msgs, "sock suite: bind refused.\nVERDICT: HELD abc1234")
        self.assertEqual(len(entries), 1)
        _, fields = entries[0]
        self.assertEqual((fields["kind"], fields["to"]), ("question", "coord"))
        self.assertNotIn("status", fields)
        self.assertIn("bind refused", fields["body"])

    def test_agy_verdict_pass_addresses_coordinator_and_ccs_waking_senders(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "coord", role="coordinator")
        store.join_member(r, "room", "w1", role="worker")
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")

        w = _fake_worker(r, agent="v1", coordinator="coord", seat={"kind": "agy", "writes": False})
        msgs = [{"id": "1-0", "from": "w1", "to": "v1", "kind": "msg", "body": "check abc1234"}]
        entries = self._run_wake_with_reply(r, w, msgs, "LGTM.\nVERDICT: PASS abc1234")
        _, fields = entries[0]
        self.assertEqual(fields["kind"], store.VERDICT)
        self.assertEqual(fields["status"], "PASS")
        self.assertEqual(fields["to"], "coord,w1")
        self.assertEqual(fields["cc"], "w1")

    def test_codex_sandboxed_auto_reply_promotes_verdict_and_role_guide_has_fallback(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "coord", role="coordinator")
        store.join_member(r, "room", "w1", role="worker")
        store.join_member(r, "room", "v1", role="verifier", harness="codex", model="gpt-5")

        w = _fake_worker(r, agent="v1", coordinator="coord", seat={"kind": "codex"})
        guide = w.role_guide()
        self.assertIn("sandbox restrictions", guide)
        self.assertIn("VERDICT: PASS <sha-or-plan-id>", guide)

        msgs = [{"id": "1-0", "from": "w1", "to": "v1", "kind": "msg", "body": "check plan-1234567890ab"}]
        entries = self._run_wake_with_reply(r, w, msgs, "Looks solid.\nVERDICT: PASS plan-1234567890ab")
        _, fields = entries[0]
        self.assertEqual(fields["kind"], store.VERDICT)
        self.assertEqual(fields["sha"], "plan-1234567890ab")
        self.assertEqual(fields["status"], "PASS")


class AgyBudgetAndNoSnapshotTest(unittest.TestCase):
    def test_no_snapshot_skips_workspace_snapshot_and_uses_plan_note(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier", harness="agy", model="gemini")
        r.hset(store.k_member("room", "v1"), "no_snapshot", "1")
        w = _fake_worker(r, agent="v1", seat={"kind": "agy", "writes": False})
        with mock.patch.object(worker, "workspace_snapshot", side_effect=AssertionError("must not snapshot")):
            argv, _, _ = worker.agy_seat(w, "review plan", "")
        body = argv[-1][len("--print="):]
        self.assertIn(worker.AGY_PLAN_NOTE, body)
        self.assertNotIn("workspace snapshot at the end", body)

    def test_agy_budget_truncates_below_argv_limit_in_both_modes(self):
        huge = ("中" * 60_000) + ("x" * 60_000)
        for writes in (False, True):
            with self.subTest(writes=writes):
                w = _fake_worker(r=None, seat={"kind": "agy", "writes": writes}, workspace=None)
                argv, _, _ = worker.agy_seat(w, huge, "")
                arg = argv[-1]
                self.assertTrue(arg.startswith("--print="))
                self.assertLessEqual(len(arg.encode("utf-8")), worker.AGY_ARGV_LIMIT)
                self.assertIn("[truncated to fit agy argv limit]", arg)

    def test_render_budgets_riding_posts_for_agy(self):
        w = _fake_worker(r=None, seat={"kind": "agy", "writes": False})
        w.role = "verifier"
        riding = [
            {"id": f"{i}-0", "from": "other", "to": "all", "kind": "fyi", "topic": "", "body": "y" * 25_000}
            for i in range(1, 5)
        ]
        waking = [{"id": "5-0", "from": "coord", "to": "v1", "kind": "msg", "topic": "", "body": "wake-target"}]
        rendered = w.render([*riding, *waking])
        self.assertIn("wake-target", rendered)
        self.assertIn("omitted to fit agy prompt budget", rendered)
        self.assertLess(len(rendered.encode("utf-8")), worker.AGY_ARGV_LIMIT)


class WriterRubricAndBlindVerifierTest(unittest.TestCase):
    def _post(self, r, room, frm, to, body, **kw):
        return store.append_post(r, room, store.make_fields(frm, to, body, **kw))

    def test_writer_rubric_injected_only_for_writers_and_composes_with_ultra(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "dev", role="worker", harness="claude", model="sonnet")
        store.join_member(r, "room", "v1", role="verifier", harness="claude", model="sonnet")

        w_dev = _fake_worker(r, agent="dev")
        dev_prompt = w_dev.system_prompt()
        self.assertIn("## Engineering Standard", dev_prompt)
        self.assertIn("Terse proof in `--kind done`", dev_prompt)

        w_ver = _fake_worker(r, agent="v1")
        ver_prompt = w_ver.system_prompt()
        self.assertNotIn("## Engineering Standard", ver_prompt)

        r.hset(store.k_member("room", "dev"), "ultra", "1")
        ultra_prompt = w_dev.system_prompt()
        self.assertIn("## Engineering Standard", ultra_prompt)
        self.assertIn("ULTRA COOK + MEGA SWARM Mode", ultra_prompt)
        self.assertLess(ultra_prompt.index("## Engineering Standard"), ultra_prompt.index("ULTRA COOK + MEGA SWARM Mode"))

    def test_blind_delivery_filters_broadcasts_and_all_cc_keeps_direct_and_stops(self):
        from thebees import wakeups

        r = fakeredis.FakeRedis(decode_responses=True)
        self._post(r, "room", "dev", "all", "pre-join pitch", kind="msg")
        self._post(r, "room", "dev", "all", "worker done report", kind="done", done_report=True)
        store.join_member(r, "room", "v1", replay=True, backlog=store.SPAWN_BACKLOG, groups=["verifiers"], role="verifier")
        r.hset(store.k_member("room", "v1"), "blind", "1")
        self._post(r, "room", "dev", "all", "post-join all chatter", kind="msg")
        self._post(r, "room", "dev", "@verifiers", "group chatter", kind="msg")
        self._post(r, "room", "dev", "all,v1", "all cc pitch", kind="msg", cc="v1")
        self._post(r, "room", "coord", "v1", "direct review brief", kind="msg")
        self._post(r, "room", "v2", "coord,v1", "cc peer note", kind="msg", cc="v1")
        self._post(r, "room", "coord", "all", "run finished", kind="done")

        msgs, _ = store.read_from_cursor(r, "room", "v1")
        bodies = [m["body"] for m in msgs]
        self.assertEqual(bodies, ["direct review brief", "cc peer note", "run finished"])

        roster = store.list_roster(r, "room")
        v1_entry = next(m for m in roster if m["agent"] == "v1")
        self.assertNotIn("blind", v1_entry)

        all_posts = [store.fields_to_msg(*e) for e in r.xrange(store.k_stream("room"))]
        seat = wakeups.Seat("v1", groups=("verifiers",), blind=True)
        self.assertEqual(wakeups.count_seat(all_posts, seat).deliveries, 3)

        import contextlib, io, json
        from thebees import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.cmd_stats(r, types.SimpleNamespace(room="room", hours=24, json=True))
        self.assertEqual(rc, 0)
        stats = json.loads(buf.getvalue())
        self.assertEqual(stats["seats"]["v1"]["deliveries"], 3)

    def test_blind_member_context_wake_collector_and_roll_room_never_leak_broadcasts(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        self._post(r, "room", "coord", "all", "broadcast fake brief", topic="brief")
        self._post(r, "room", "coord", "@verifiers", "group brief", topic="brief")
        store.join_member(r, "room", "v1", replay=True, groups=["verifiers"], role="verifier")
        r.hset(store.k_member("room", "v1"), "blind", "1")
        brief, _ = store.member_context(r, "room", "v1", {"verifiers"}, blind=True)
        self.assertIsNone(brief)

        w = _fake_worker(r, agent="v1")
        collector = worker.WakeCollector(w, max_posts=2, max_bytes=1024)
        collector.add_many([
            {"id": f"{10 + i}-0", "from": "coord", "to": "v1", "kind": "msg", "topic": "", "body": f"dm-{i}"}
            for i in range(4)
        ])
        kept, _ = collector.finish()
        self.assertFalse(any("brief" in m["body"] for m in kept), kept)

        self._post(r, "room", "dev", "all", "noisy broadcast")
        self._post(r, "room", "coord", "v1", "direct task")
        store.roll_room(r, "room", "room2", 3600)
        self.assertEqual(r.hget(store.k_member("room2", "v1"), "blind"), "1")
        msgs, _ = store.read_from_cursor(r, "room2", "v1")
        self.assertEqual([m["body"] for m in msgs], ["direct task"])

    def test_blind_prompts_notes_truncation_and_lifecycle_preserve_flag(self):
        r = fakeredis.FakeRedis(decode_responses=True)
        cfg = {"roles": {"verifier": {"writes": False}, "worker": {"writes": True}}}
        seat = {"harness": "claude", "model": "sonnet", "effort": ""}
        args = types.SimpleNamespace(
            room="room", agent="v1", role="verifier", track="", group=None,
            workspace="/tmp/ws", lens=None, no_snapshot=False, blind=True, ultra=False,
            harness="claude", model="sonnet", base="", frm="coordinator",
        )
        self.assertIsNone(spawn._resolve_spawn_options(cfg, args, r))
        self.assertTrue(args.blind)
        spawn.join_or_rejoin(r, args, seat)
        self.assertEqual(r.hget(store.k_member("room", "v1"), "blind"), "1")

        rejoin_args = types.SimpleNamespace(
            room="room", agent="v1", role=None, track="", group=None,
            workspace="/tmp/ws", lens=None, no_snapshot=False, blind=False, ultra=False,
            harness="claude", model="sonnet", base="", frm="coordinator",
        )
        self.assertIsNone(spawn._resolve_spawn_options(cfg, rejoin_args, r))
        self.assertTrue(rejoin_args.blind)
        spawn.join_or_rejoin(r, rejoin_args, seat)
        self.assertEqual(r.hget(store.k_member("room", "v1"), "blind"), "1")

        r.hset(store.k_member("room", "v1"), "auto_seat", "1")
        for seat_cfg in ({"kind": "claude"}, {"kind": "agy", "writes": False}):
            w = _fake_worker(r, agent="v1", seat=seat_cfg)
            prompt = w.system_prompt()
            self.assertIn("Blind review mode", prompt)
            self.assertNotIn("thebees tail --room", prompt)
            self.assertNotIn("Find earlier posts with", prompt)
            self.assertNotIn("newest 20", prompt)

        w_shell = _fake_worker(r, agent="v1")
        self.assertNotIn("thebees tail", w_shell.catch_up_note("restarted"))
        self.assertNotIn("thebees search", w_shell.memory_note())
        self.assertNotIn("thebees thread", w_shell.memory_note())
        cold = w_shell.cold_context_prefix("rotated")
        self.assertNotIn("thebees history", cold)
        self.assertNotIn("thebees tail", cold)
        w_shell.wake_omitted = (5, "1-0")
        rendered = w_shell.render([{"id": "2-0", "from": "coord", "to": "v1", "kind": "msg", "topic": "", "body": "check"}])
        self.assertNotIn("thebees tail", rendered)

        captured = {}

        def fake_failover(cfg_arg, spawn_args, redis_conn, now, harness):
            captured["args"] = spawn_args
            return None, None

        with mock.patch.object(spawn, "failover_pick_and_join", side_effect=fake_failover):
            w_shell.attempt_failover([])
        self.assertTrue(captured["args"].blind)

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        restart_args = types.SimpleNamespace(
            url="redis://127.0.0.1:6379/0", room="room", agent="v1", force=False,
            timeout=1.0, confirm_timeout=1.0, json=True,
        )
        r.hset(store.k_member("room", "v1"), mapping={"state": "waiting", "harness": "claude", "model": "sonnet", "blind": "1"})
        import contextlib, io
        with mock.patch.object(spawn, "refuse_if_worker", return_value=None), \
                mock.patch.object(spawn, "refuse_if_sandboxed"), \
                mock.patch.object(store, "connect", return_value=r), \
                mock.patch.object(spawn, "_read_pid_file", return_value=(4242, os.path.join(tmp, "v1.pid"), None)), \
                mock.patch.object(spawn, "_verify_worker_pid", return_value=(True, {}, None)), \
                mock.patch.object(spawn.thebees_config, "load", return_value={}), \
                mock.patch.object(spawn.thebees_config, "seat", return_value={"harness": "claude", "kind": "claude"}), \
                mock.patch.object(spawn.local, "get_mode", return_value="off"), \
                mock.patch.object(spawn, "launch_worker", return_value=(mock.Mock(pid=4243), "log")), \
                mock.patch.object(spawn, "_wait_for_restart_confirm", return_value=(True, "waiting", None)), \
                mock.patch.object(spawn, "state_dir", return_value=tmp), \
                mock.patch.object(spawn.os, "kill"), \
                mock.patch.object(spawn, "_wait_for_exit", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(spawn.run_restart(restart_args), 0)
        self.assertEqual(r.hget(store.k_member("room", "v1"), "blind"), "1")

    def test_cli_blocks_chatter_logs_board_archive_and_cross_agent_inbox_for_blind_verifier(self):
        import io
        from thebees import cli

        r = fakeredis.FakeRedis(decode_responses=True)
        store.join_member(r, "room", "v1", role="verifier")
        r.hset(store.k_member("room", "v1"), "blind", "1")
        store.join_member(r, "room", "dev", role="worker")
        self._post(r, "room", "dev", "all", "secret pitch")
        post_id = r.xrevrange(store.k_stream("room"), count=1)[0][0]
        r.set(store.k_moved("oldroom"), "room")

        with mock.patch.object(cli.store, "connect", return_value=r):
            for argv in (
                ["--room", "room", "tail"],
                ["--room", "room", "history"],
                ["--room", "room", "search", "pitch"],
                ["--room", "room", "thread", post_id],
                ["--room", "room", "watch"],
                ["--room", "room", "logs", "dev"],
                ["--room", "room", "board"],
                ["--room", "room", "view", "hive"],
                ["--room", "other", "tail"],
                ["--room", "oldroom", "tail"],
                ["--room", "other", "tail", "--archive", "room:12345"],
            ):
                err = io.StringIO()
                env = {"THEBEES_AGENT": "v1", "THEBEES_ROOM": "other" if "--archive" in argv else "room"}
                with mock.patch.dict(os.environ, env, clear=False):
                    with mock.patch("sys.stderr", err):
                        rc = cli.main(argv)
                self.assertEqual(rc, 2, argv)
                self.assertIn("blind review mode", err.getvalue(), argv)

            err_inbox = io.StringIO()
            with mock.patch.dict(os.environ, {"THEBEES_AGENT": "v1", "THEBEES_ROOM": "room"}, clear=False):
                with mock.patch("sys.stderr", err_inbox):
                    rc = cli.main(["--room", "room", "inbox", "--as", "dev"])
            self.assertEqual(rc, 2)
            self.assertIn("THEBEES_AGENT", err_inbox.getvalue())

            out = io.StringIO()
            with mock.patch.dict(os.environ, {"THEBEES_AGENT": "dev", "THEBEES_ROOM": "room"}, clear=False):
                with mock.patch("sys.stdout", out):
                    rc = cli.main(["--room", "room", "tail"])
            self.assertEqual(rc, 0)
            self.assertIn("secret pitch", out.getvalue())

        with mock.patch.object(cli.store, "connect", side_effect=RuntimeError("down")):
            err_down = io.StringIO()
            with mock.patch.dict(os.environ, {"THEBEES_AGENT": "v1", "THEBEES_ROOM": "room"}, clear=False):
                with mock.patch("sys.stderr", err_down):
                    rc = cli.main(["--room", "room", "logs", "dev"])
            self.assertEqual(rc, 3)

    def test_panel_spawn_marks_blind_and_chaos_lens_mandates_probes(self):
        from thebees import lenses, panel_cmd

        captured = {}

        def fake_spawn(args):
            captured["args"] = args
            return 0

        ctx = types.SimpleNamespace(url="redis://x", room="r", track="", frm="coordinator")
        with mock.patch.object(panel_cmd.spawn, "run_spawn", side_effect=fake_spawn):
            panel_cmd._spawn_verifier(ctx, "chaos", "chaos", "b" * 40, "/tmp/wt", "a" * 40, "brief")
        self.assertTrue(captured["args"].blind)

        chaos = lenses.resolve_lens("chaos")
        self.assertIn("Fault injection", chaos.body)
        self.assertIn("Differential / property fuzzing", chaos.body)
        self.assertIn("Probe | Result", chaos.body)


if __name__ == "__main__":
    unittest.main()
