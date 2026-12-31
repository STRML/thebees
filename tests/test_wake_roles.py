"""End-to-end: who a post wakes (--to, --cc, fyi/ack kinds, --wake-kinds), verdict supersede, send lint, the replay."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from thebees import store, worker
try:
    from tests import test_token_savings
except ImportError:
    import test_token_savings
try:
    from tests.test_cli_e2e import URL, CliE2E, redis_up
except ModuleNotFoundError:
    from test_cli_e2e import URL, CliE2E, redis_up

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
REPLAY = os.path.join(ROOT, "scripts", "replay_wakeups.py")
SHA = "0123456789abcdef0123456789abcdef01234567"


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class WakeRolesE2E(CliE2E):
    def setUp(self):
        super().setUp()
        for agent in ("boss", "owner", "watcher", "verifier"):
            self.join(agent)

    def wait_bodies(self, agent, *flags, timeout="0.3"):
        res = self.cli("--url", URL, "--room", self.room, "--json", "wait", "--as", agent, "--timeout", timeout, *flags)
        return [json.loads(line)["body"] for line in res.stdout.splitlines() if line.strip()], res

    # -- --cc ---------------------------------------------------------------

    def test_cc_is_stored_in_to_with_a_cc_marker_so_old_clients_still_deliver_it(self):
        self.send("report", "--to", "owner", "--cc", "watcher")
        [fields] = self.stored()
        self.assertEqual(fields["to"], "owner,watcher")
        self.assertEqual(fields["cc"], "watcher")
        self.assertTrue(store.addressed_to(fields["to"], "watcher"))

    def test_cc_does_not_wake_but_rides_along_with_the_next_real_wake(self):
        self.send("cc report", "--to", "owner", "--cc", "watcher")
        bodies, _ = self.wait_bodies("watcher")
        self.assertEqual(bodies, [])
        self.assertEqual(self.wait_bodies("owner")[0], ["cc report"])
        self.send("direct question", "--to", "watcher", "--kind", "question")
        self.assertEqual(self.wait_bodies("watcher")[0], ["cc report", "direct question"])
        self.assertEqual(self.wait_bodies("watcher")[0], [])

    def test_a_seat_named_in_to_and_cc_is_woken(self):
        self.send("both", "--to", "owner,watcher", "--cc", "watcher")
        self.assertEqual(self.wait_bodies("watcher")[0], ["both"])

    def test_cc_by_group_holds_every_member_not_named_in_to(self):
        self.run_thebees("join", "--as", "w1", "--group", "crew")
        self.run_thebees("join", "--as", "w2", "--group", "crew")
        self.send("crew note", "--to", "w1", "--cc", "@crew")
        self.assertEqual(self.wait_bodies("w1")[0], ["crew note"])
        self.assertEqual(self.wait_bodies("w2")[0], [])

    def test_poll_and_inbox_still_show_held_posts(self):
        self.send("held", "--to", "owner", "--cc", "watcher")
        self.assertEqual([m["body"] for m in self.json_lines("inbox", "--as", "watcher")], ["held"])
        self.assertEqual([m["body"] for m in self.json_lines("poll", "--as", "watcher")], ["held"])

    def test_old_style_multi_recipient_post_wakes_everyone_named(self):
        self.send("old style", "--to", "owner,watcher")
        self.assertEqual(self.wait_bodies("owner")[0], ["old style"])
        self.assertEqual(self.wait_bodies("watcher")[0], ["old style"])

    # -- kinds --------------------------------------------------------------

    def test_fyi_and_ack_never_wake_and_fold_into_the_next_wake(self):
        self.send("fyi note", "--to", "owner", "--kind", "fyi")
        self.send("ack note", "--to", "owner", "--kind", "ack")
        self.assertEqual(self.wait_bodies("owner")[0], [])
        self.send("real work", "--to", "owner")
        self.assertEqual(self.wait_bodies("owner")[0], ["fyi note", "ack note", "real work"])

    def test_unknown_kind_is_treated_as_msg_and_wakes(self):
        self.send("custom", "--to", "owner", "--kind", "compile-check")
        self.assertEqual(self.wait_bodies("owner")[0], ["custom"])

    def test_wake_kinds_holds_other_kinds_instead_of_dropping_them(self):
        self.send("chatter", "--to", "owner")
        self.assertEqual(self.wait_bodies("owner", "--wake-kinds", "question,done")[0], [])
        self.send("help?", "--to", "owner", "--kind", "question")
        self.assertEqual(self.wait_bodies("owner", "--wake-kinds", "question,done")[0], ["chatter", "help?"])

    def test_wait_kind_fyi_wakes_on_fyi(self):
        self.send("fyi note", "--to", "owner", "--kind", "fyi")
        self.assertEqual(self.wait_bodies("owner", "--kind", "fyi")[0], ["fyi note"])

    def test_wait_kind_with_a_custom_kind_wakes_on_it(self):
        self.send("crash report", "--to", "owner", "--kind", "system")
        self.assertEqual(self.wait_bodies("owner", "--kind", "system")[0], ["crash report"])

    def test_tail_marks_who_was_only_cc_d(self):
        self.send("report", "--to", "owner", "--cc", "watcher")
        self.assertIn("-> owner cc watcher", self.run_thebees("tail").stdout)

    def test_a_shutdown_wakes_even_a_cc_only_seat(self):
        self.run_thebees("stop", "watcher", "--from", "boss")
        self.assertEqual(self.wait_bodies("watcher")[0], [store.SHUTDOWN])

    def test_wait_caps_held_posts_by_count_and_warns_on_stderr(self):
        pipe = self.r.pipeline(transaction=False)
        for n in range(105):
            pipe.xadd(store.k_stream(self.room), store.make_fields("boss", "owner,watcher", f"cc-{n}", cc="watcher"))
        pipe.xadd(store.k_stream(self.room), store.make_fields("boss", "watcher", "wake-now"))
        pipe.execute()
        bodies, res = self.wait_bodies("watcher", timeout="2")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(bodies), 100)
        self.assertEqual(bodies[0], "cc-6")
        self.assertEqual(bodies[-2], "cc-104")
        self.assertEqual(bodies[-1], "wake-now")
        self.assertIn("omitted 6 older held post(s)", res.stderr)

    def test_wait_caps_held_posts_by_bytes_and_always_keeps_waking_post(self):
        pipe = self.r.pipeline(transaction=False)
        big = "x" * 35_000
        for n in range(10):
            pipe.xadd(store.k_stream(self.room), store.make_fields("boss", "owner,watcher", f"big-{n}:{big}", cc="watcher"))
        pipe.xadd(store.k_stream(self.room), store.make_fields("boss", "watcher", "wake-now"))
        pipe.execute()
        bodies, res = self.wait_bodies("watcher", timeout="2")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(bodies[-1], "wake-now")
        self.assertLess(len(bodies), 10)
        self.assertTrue(bodies[-2].startswith("big-9:"))
        self.assertIn("older held post(s)", res.stderr)

    def test_wait_newer_cc_verdict_supersedes_older_waking_verdict_in_same_batch(self):
        pipe = self.r.pipeline(transaction=False)
        for n in range(105):
            pipe.xadd(store.k_stream(self.room), store.make_fields("boss", "owner,watcher", f"cc-{n}", cc="watcher"))
        pipe.xadd(store.k_stream(self.room), store.make_fields(
            "verifier", "watcher", "stale PASS", kind="verdict", sha=SHA, status="PASS",
        ))
        pipe.xadd(store.k_stream(self.room), store.make_fields(
            "verifier", "owner,watcher", "newer CHANGES_NEEDED", kind="verdict", cc="watcher",
            sha=SHA, status="CHANGES_NEEDED",
        ))
        pipe.execute()
        bodies, res = self.wait_bodies("watcher", timeout="2")
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(bodies), 100)
        self.assertNotIn("stale PASS", bodies)
        self.assertEqual(bodies[-1], "newer CHANGES_NEEDED")

    def test_wait_timeout_after_trimming_held_posts_keeps_cursor_before_held(self):
        before = self.r.get(store.k_cursor(self.room, "watcher"))
        pipe = self.r.pipeline(transaction=False)
        for n in range(105):
            pipe.xadd(store.k_stream(self.room), store.make_fields("boss", "owner,watcher", f"cc-{n}", cc="watcher"))
        pipe.execute()
        bodies, res = self.wait_bodies("watcher", timeout="0.3")
        self.assertEqual(res.returncode, store.RC_NONE)
        self.assertEqual(bodies, [])
        self.assertEqual(self.r.get(store.k_cursor(self.room, "watcher")), before)

    # -- verdicts -----------------------------------------------------------

    def test_sha_and_status_go_together_and_only_on_a_verdict(self):
        base = ("--url", URL, "--room", self.room, "send", "--from", "verifier", "--to", "owner")
        for flags in (("--kind", "verdict", "--sha", SHA), ("--sha", SHA, "--status", "PASS")):
            res = self.cli(*base, *flags, "x")
            self.assertEqual(res.returncode, 2, flags)
            self.assertIn("--sha", res.stderr)
        self.assertEqual(self.cli(*base, "--kind", "verdict", "PASS, no sha").returncode, 0, "older verdict callers")

    def test_latest_verdict_per_verifier_and_sha_supersedes_earlier_ones_in_a_wake(self):
        self.run_thebees("join", "--as", "verifier2")
        for status, body in (("CHANGES_NEEDED", "fix the lock"), ("PASS", "lock fixed")):
            self.send(body, "--to", "owner", "--kind", "verdict", "--sha", SHA, "--status", status, frm="verifier")
        self.send("other verifier", "--to", "owner", "--kind", "verdict", "--sha", SHA, "--status", "PASS",
                  frm="verifier2")
        stored = self.stored()
        self.assertEqual((stored[0]["sha"], stored[0]["status"]), (SHA, "CHANGES_NEEDED"))
        self.assertEqual(self.wait_bodies("owner")[0], ["lock fixed", "other verifier"])

    # -- send lint ----------------------------------------------------------

    def test_more_than_two_to_recipients_warns_but_sends(self):
        res = self.run_thebees("send", "--from", "boss", "--to", "owner,watcher,verifier", "x" * 300)
        self.assertIn("--cc", res.stderr)
        self.assertEqual(len(self.stored()), 1)

    def test_bare_acknowledgment_warns_with_a_fyi_hint(self):
        res = self.run_thebees("send", "--from", "boss", "--to", "owner", "Recorded, thanks.")
        self.assertIn("--kind fyi", res.stderr)

    def test_acknowledgment_with_a_sha_or_path_does_not_warn(self):
        for body in (f"Recorded {SHA[:9]} as merged.", "Recorded the log at docs/run.md."):
            res = self.run_thebees("send", "--from", "boss", "--to", "owner", body)
            self.assertEqual(res.stderr, "", body)

    def test_acks_that_ask_for_something_are_not_bare(self):
        for body in ("Verified, please merge now", "ok, go ahead and rebase onto main",
                     "Confirmed: bob should rerun the suite", "Noted - but this blocks the release, fix first",
                     "Thanks, can you take the next one?"):
            self.assertFalse(store.looks_like_ack(body), body)
        for body in ("Recorded, thanks.", "Noted.", "Acknowledged", "Thanks!"):
            self.assertTrue(store.looks_like_ack(body), body)

    def test_fyi_acknowledgment_does_not_warn(self):
        res = self.run_thebees("send", "--from", "boss", "--to", "owner", "--kind", "fyi", "Recorded, thanks.")
        self.assertEqual(res.stderr, "")


class ReplayAcceptance(unittest.TestCase):
    """The replay script on a synthetic room shaped like heeler-cmux, posts spaced so every wake stands alone.

    Each round: a report to coordinator+verifier, a CHANGES_NEEDED review to coordinator+worker, a bare ack to
    worker+verifier, a status note to verifier+coordinator. As sent that is 8 wakes; rewritten, the report holds the
    verifier, the ack becomes fyi, and the status note holds the coordinator: 4 wakes. A closing question adds 1 to both.
    """

    ROUNDS = 20

    def write_room(self, tmp):
        posts, t = [], 1_800_000_000_000
        def post(frm, to, body, kind="msg"):
            nonlocal t
            t += 40 * 60_000  # past wakeups.MAX_TURN_MS, so no turn spans two posts
            posts.append({"id": f"{t}-0", "from": frm, "to": to, "topic": "", "reply_to": "", "kind": kind,
                          "body": body})
        for n in range(self.ROUNDS):
            post("worker", "coordinator,verifier", f"report {n} on {SHA[:9]}")
            post("verifier", "@coordinator,@worker", f"CHANGES_NEEDED on {SHA[:9]}: item {n}", kind="review")
            post("coordinator", "worker,verifier", "Recorded, thanks.")
            post("worker", "verifier,coordinator", f"status {n}: still building")
        post("worker", "coordinator", "can I merge?", kind="question")
        roster = [{"agent": a, "joined": "2026-01-01T00:00:00+00:00", "groups": [], "state": "working",
                   "role": a, "turns": "0"} for a in ("worker", "verifier", "coordinator")]
        history = os.path.join(tmp, "history.ndjson")
        with open(history, "w") as f:
            f.write("\n".join(json.dumps(p) for p in posts))
        roster_path = os.path.join(tmp, "roster.json")
        with open(roster_path, "w") as f:
            json.dump(roster, f)
        return history, roster_path

    def replay(self, *flags):
        with tempfile.TemporaryDirectory() as tmp:
            history, roster = self.write_room(tmp)
            return subprocess.run([sys.executable, REPLAY, history, roster, "--json", *flags],
                                  capture_output=True, text=True)

    def test_replay_halves_wakes_without_losing_a_verdict_or_question(self):
        res = self.replay("--min-cut", "0.45")
        self.assertEqual(res.returncode, 0, res.stderr)
        report = json.loads(res.stdout)
        self.assertEqual((report["wakes_before"], report["wakes_after"]), (8 * self.ROUNDS + 1, 4 * self.ROUNDS + 1))
        self.assertEqual(report["lost_verdicts_or_questions"], [])
        seats = report["seats"]
        self.assertEqual({a: s["after"]["wakes"] for a, s in seats.items()},
                         {"worker": self.ROUNDS, "verifier": self.ROUNDS, "coordinator": 2 * self.ROUNDS + 1})
        self.assertEqual(seats["worker"]["after"]["never_handed"], 1, "the last ack has no later wake for worker")

    def test_replay_exits_1_under_the_minimum_cut(self):
        self.assertEqual(self.replay("--min-cut", "0.6").returncode, 1)


@unittest.skipUnless(test_token_savings.redis_up(), "local Redis not reachable")
class WorkerHoldE2E(test_token_savings.TokenSavingsE2EBase, unittest.TestCase):
    """A spawned worker: held posts start no turn and arrive, marked, with the next real wake."""

    def ready(self):
        self.use_config("coalesce_seconds: 0\nseats:\n  cmd: {kind: cmd}\n")
        self.start_worker(THEBEES_WAIT_SECS="0.05")
        self.wait_for(lambda: self.member().get("state") == "waiting")

    def test_cc_and_fyi_posts_start_no_turn_and_ride_along_with_the_next_one(self):
        self.ready()
        self.thebees("send", "--from", "coord", "--to", "coord", "--cc", "w1", "cc-note")
        self.thebees("send", "--from", "coord", "--to", "w1", "--kind", "fyi", "fyi-note")
        time.sleep(0.3)
        self.assertEqual(self.seat_calls(), [])
        self.thebees("send", "--from", "coord", "--to", "w1", "real-work")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting")
        [call] = self.seat_calls()
        prompt = call["prompt"]
        self.assertLess(prompt.index("real-work"), prompt.index("no reply needed"))
        self.assertLess(prompt.index("no reply needed"), prompt.index("cc-note"))
        self.assertIn("fyi-note", prompt)

    def test_superseded_verdicts_are_left_out_of_the_wake(self):
        self.ready()
        self.thebees("send", "--from", "coord", "--to", "coord", "--cc", "w1", "--kind", "verdict", "--sha", SHA,
                   "--status", "CHANGES_NEEDED", "old-verdict")
        self.thebees("send", "--from", "coord", "--to", "w1", "--kind", "verdict", "--sha", SHA, "--status", "PASS",
                   "new-verdict")
        self.wait_for(lambda: self.member().get("turns") == "1" and self.member().get("state") == "waiting")
        prompt = self.seat_calls()[0]["prompt"]
        self.assertIn("new-verdict", prompt)
        self.assertNotIn("old-verdict", prompt)

    def test_a_held_post_stays_unread_until_the_wake_hands_it_over(self):
        self.ready()
        self.thebees("send", "--from", "coord", "--to", "w1", "--kind", "fyi", "fyi-note")
        time.sleep(0.3)
        inbox = self.thebees("--json", "inbox", "--as", "w1")
        self.assertIn("fyi-note", inbox.stdout)


class VerifierPromptTest(unittest.TestCase):
    def prompt_for(self, role):
        w = worker.Worker.__new__(worker.Worker)
        w.agent, w.room, w.coordinator = "v1", "room", "coord"
        w.seat = {"kind": "claude"}
        w.r = type("R", (), {"hget": lambda _self, key, field: role})()
        w.notes_command = lambda: "thebees notes"
        return w.system_prompt()

    def test_verifier_prompt_asks_for_verdicts_only(self):
        for role in ("verifier", "verifier-lite"):
            text = self.prompt_for(role)
            self.assertIn("--kind verdict --sha", text, role)
            self.assertIn("post verdicts only", text, role)

    def test_verifier_prompt_forbids_pass_over_a_failing_or_blocked_suite(self):
        text = self.prompt_for("verifier")
        self.assertIn(worker.VERIFIER_TEST_RULE, text)
        self.assertIn("send `--kind question` to the coordinator", text)
        self.assertIn("hold your verdict until you have that suite's output", text)
        self.assertIn("or `VERDICT: HELD <sha-or-plan-id>` when a suite was blocked", text)
        self.assertNotIn(worker.VERIFIER_TEST_RULE, self.prompt_for("worker"))

    def test_stdout_verifier_ends_with_held_for_a_blocked_suite(self):
        with mock.patch.object(worker.Worker, "replies_on_stdout", return_value=True):
            w = worker.Worker.__new__(worker.Worker)
            w.agent, w.room, w.coordinator = "v1", "room", "coord"
            w.r = type("R", (), {"hget": lambda _self, key, field: "verifier"})()
            guide = w.role_guide()
        self.assertIn(worker.VERIFIER_TEST_RULE, guide)
        self.assertIn("end with `VERDICT: HELD <sha-or-plan-id>`", guide)
        self.assertNotIn("--kind question", guide)

    def test_worker_prompt_has_no_verifier_rule_and_no_placeholder(self):
        text = self.prompt_for("worker")
        self.assertNotIn("post verdicts only", text)
        self.assertNotIn("{ROLE_GUIDE}", text)
        self.assertIn("--cc", text)


def load_tests(loader, tests, pattern):
    """Only the tests written here; WorkerHoldE2E borrows TokenSavingsE2E's fixtures, not its tests."""
    suite = unittest.TestSuite()
    for case in (WakeRolesE2E, ReplayAcceptance, WorkerHoldE2E, VerifierPromptTest):
        names = [n for n in loader.getTestCaseNames(case) if n in vars(case)]
        suite.addTests(case(n) for n in names)
    return suite
