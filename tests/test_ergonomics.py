"""End-to-end: `--room .`, `done`, `stop`, `logs` and `init` as real subprocesses against local Redis db 15."""
import json
import os
import pty
import shutil
import signal
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from thebees import config as thebees_config
from thebees import codex_rule, store
try:
    from tests.test_cli_e2e import DEAD_URL, DEADLINE, CliE2E, LineStream
    from tests.test_worker_e2e import ROOT, SRC, URL, redis_up
except ModuleNotFoundError:
    from test_cli_e2e import DEAD_URL, DEADLINE, CliE2E, LineStream
    from test_worker_e2e import ROOT, SRC, URL, redis_up


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class RoomDotE2E(CliE2E):
    def setUp(self):
        super().setUp()
        self.env = {k: v for k, v in self.env.items() if not k.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_CEILING_DIRECTORIES=self.tmp)
        self.env.pop("THEBEES_ROOM")

    def git(self, cwd, *args):
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        subprocess.run(["git", *identity, *args], cwd=cwd, env=self.env, check=True, capture_output=True)

    def directory(self, *parts):
        path = os.path.join(self.tmp, *parts)
        os.makedirs(path, exist_ok=True)
        return path

    def repo(self, name):
        path = self.directory(name)
        self.git(path, "init", "-q")
        self.git(path, "commit", "-q", "--allow-empty", "-m", "init")
        return path

    def at(self, cwd, *argv, rc=0, **env):
        try:
            from tests.inproc_cli import run_cli_inproc
        except ModuleNotFoundError:
            from inproc_cli import run_cli_inproc
        res = run_cli_inproc(("--url", URL, *argv), cwd=cwd, stdin="", env={**self.env, **env}, timeout=DEADLINE)
        self.assertEqual(res.returncode, rc, f"thebees {' '.join(argv)}\n{res.stdout}{res.stderr}")
        return res

    def sent_room(self, cwd, *flags, **env):
        res = self.at(cwd, *flags, "send", "--from", "a", "--json", "hi", **env)
        return json.loads(res.stdout)["room"]

    def test_explicit_room_works_without_room_env(self):
        result = self.at(self.tmp, "send", "--room", self.room, "--from", "w1", "--json", "hi", THEBEES_AGENT="w1")
        self.assertEqual(json.loads(result.stdout)["room"], self.room)

    def test_repo_and_its_subdirectory_resolve_to_the_repo_basename(self):
        repo = self.repo(self.room)
        for cwd in (repo, self.directory(self.room, "deep", "er")):
            with self.subTest(cwd=cwd):
                self.assertEqual(self.sent_room(cwd, "--room", "."), self.room)

    def test_worktree_resolves_to_the_main_repo_basename(self):
        repo = self.repo(self.room)
        worktree = os.path.join(self.tmp, "elsewhere")
        self.git(repo, "worktree", "add", "-q", worktree, "-b", "side")
        res = self.at(worktree, "send", "--room", ".", "--from", "a", "--json", "from the worktree")
        self.assertEqual(json.loads(res.stdout)["room"], self.room)
        self.assertEqual([m["body"] for m in self.stored()], ["from the worktree"])

    def test_bare_repository_resolves_to_its_name_without_the_git_suffix(self):
        bare = self.directory(f"{self.room}.git")
        self.git(bare, "init", "-q", "--bare")
        self.assertEqual(self.sent_room(bare, "--room", "."), self.room)

    def test_outside_git_falls_back_to_the_sanitised_directory_name(self):
        cwd = self.directory(f"{self.room} my app!")
        self.assertEqual(self.sent_room(cwd, "--room", "."), f"{self.room}-my-app")

    def test_names_that_sanitise_to_nothing_or_to_dot_dot_become_main(self):
        for name in ("~~~", ".. "):
            with self.subTest(name=name):
                self.assertEqual(store.sanitize_room(name), "main")

    def test_thebees_room_environment_dot_resolves_too(self):
        repo = self.repo(self.room)
        result = self.at(repo, "send", "--from", "w1", "--json", "hi", THEBEES_ROOM=".", THEBEES_AGENT="w1")
        self.assertEqual(json.loads(result.stdout)["room"], self.room)

    def test_unsafe_thebees_room_environment_exits_2_and_touches_no_file_or_stream(self):
        state = os.path.join(self.tmp, "outer", "state")
        outside = self.directory("outside")
        with open(os.path.join(outside, "w1.log"), "w") as f:
            f.write("not yours\n")
        for value in ("..", "../../outside", outside, "a/b", "a b", "a:b", "..\n", "a\n"):
            for argv in (("stop", "w1"), ("logs", "w1"), ("send", "--from", "a", "x")):
                with self.subTest(value=value, argv=argv):
                    res = self.at(self.tmp, *argv, rc=2, THEBEES_ROOM=value, THEBEES_STATE_DIR=state)
                    self.assertIn("THEBEES_ROOM", res.stderr)
                    self.assertEqual(res.stdout, "")
                    self.assertFalse(self.r.exists(store.k_stream(value)))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "outer")))
        self.assertEqual(os.listdir(outside), ["w1.log"])

    def test_names_with_a_trailing_newline_exit_2(self):
        for argv in (
            ("--room", "a\n", "send", "--from", "a", "x"),
            ("--room", self.room, "send", "--from", "a\n", "x"),
            ("--room", self.room, "send", "--from", "a", "--to", "b\n", "x"),
        ):
            with self.subTest(argv=argv):
                self.at(self.tmp, *argv, rc=2)
        self.at(self.tmp, "--room", self.room, "tail", rc=2, THEBEES_KEY_PREFIX="thebees\n")
        self.assertEqual(list(self.r.scan_iter(match=f"*{self.room}*")), [])

    def test_explicit_room_ignores_an_unsafe_thebees_room_environment(self):
        self.assertEqual(self.sent_room(self.tmp, "--room", self.room, THEBEES_ROOM=".."), self.room)

    def test_dot_counts_as_an_explicit_room_for_guarded_commands(self):
        repo = self.repo(self.room)
        for name, argv in (("before", ("--room", ".", "archive")), ("after", ("archive", "--room", "."))):
            with self.subTest(name):
                self.sent_room(repo, "--room", ".")
                self.r.delete(store.k_presence(self.room, "a"))
                res = self.at(repo, *argv, "--json")
                self.assertEqual(json.loads(res.stdout)["room"], self.room)
                archive_id = json.loads(res.stdout)["archive_id"]
                self.at(repo, "unarchive", archive_id)
                self.at(repo, "clear", "--room", ".", "--force")

    def test_invalid_and_traversing_room_names_exit_2_and_write_nothing(self):
        for value in ("..", "foo/bar", "a b", "a:b", ""):
            for argv in (("--room", value, "send", "--from", "a", "x"), ("send", "--room", value, "--from", "a", "x")):
                with self.subTest(value=value, argv=argv):
                    self.at(self.tmp, *argv, rc=2)
                    self.assertFalse(value and self.r.exists(store.k_stream(value)))
        self.assertEqual(list(self.r.scan_iter(match=f"*{self.room}*")), [])


class WorkerRoomE2E(CliE2E):
    def sentinel(self, agent):
        return os.path.join(self.env["THEBEES_STATE_DIR"], self.room, f"stop-{agent}")

    def retired(self, proc, agent):
        self.assertEqual(proc.wait(timeout=DEADLINE), 0)
        self.assertEqual(self.member(agent)["state"], "retired")

    def waiting(self, agent):
        self.wait_for(lambda: self.member(agent).get("state") == "waiting")


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class DoneE2E(WorkerRoomE2E):
    def lead(self):
        self.join("coordinator", "--role", "coordinator")

    def test_default_summary_goes_to_all_as_kind_done(self):
        self.lead()
        res = self.run_thebees("done")
        [(msg_id, fields)] = self.r.xrange(store.k_stream(self.room))
        self.assertEqual(fields, store.make_fields("coordinator", "all", "thebees finished.", kind="done"))
        self.assertEqual(res.stdout, f"sent {msg_id} to room={self.room} to=all (done)\n")
        self.assertEqual(res.stderr, "")

    def test_terminal_stdin_uses_the_default_without_reading(self):
        self.lead()
        try:
            leader, follower = pty.openpty()
        except OSError as exc:
            self.skipTest(f"no pty available: {exc}")
        try:
            res = subprocess.run(
                [sys.executable, "-m", "thebees", "--url", URL, "--room", self.room, "done"],
                stdin=follower, capture_output=True, text=True, env=self.env, timeout=DEADLINE,
            )
        finally:
            os.close(leader)
            os.close(follower)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual([m["body"] for m in self.stored()], ["thebees finished."])

    def test_body_comes_from_argument_dash_or_pipe(self):
        self.lead()
        self.run_thebees("done", "shipped it", stdin="ignored")
        self.run_thebees("done", "-", stdin="\ndash body\n")
        self.run_thebees("done", stdin="piped body\n")
        self.assertEqual([m["body"] for m in self.stored()], ["shipped it", "dash body", "piped body"])

    def test_explicit_empty_body_exits_2_and_writes_nothing(self):
        for name, args, stdin in (("empty argument", ("",), ""), ("dash", ("-",), "  \n")):
            with self.subTest(name):
                res = self.run_thebees("done", *args, stdin=stdin, rc=2)
                self.assertIn("empty body", res.stderr)
                self.assertEqual(self.stored(), [])

    def test_json_and_flags_work_before_and_after_the_subcommand(self):
        self.lead()
        flags = ("--room", self.room, "--json")
        for argv in ((*flags, "done", "before"), ("done", "after", *flags)):
            with self.subTest(argv=argv):
                res = self.cli("--url", URL, *argv, THEBEES_REDIS_URL=DEAD_URL)
                self.assertEqual(res.returncode, 0, res.stderr)
                last_id = self.r.xrevrange(store.k_stream(self.room), count=1)[0][0]
                self.assertEqual(json.loads(res.stdout), {"id": last_id, "room": self.room, "kind": "done"})

    def test_warns_when_the_sender_cannot_end_the_thebees(self):
        self.join("coord", "--role", "coordinator")
        res = self.run_thebees("done")
        self.assertIn("'coordinator' does not have the coordinator role", res.stderr)
        self.assertIn("--from", res.stderr)
        self.assertEqual(len(self.stored()), 1)

    def test_retires_a_real_worker(self):
        worker = self.start_worker()
        self.waiting("w1")
        self.run_thebees("done", "--from", "coord", "all merged")
        self.retired(worker, "w1")
        self.assertEqual(self.member("w1")["doing"], "all merged")


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class StopE2E(WorkerRoomE2E):
    def test_posts_shutdown_to_one_agent_and_writes_its_sentinel(self):
        self.join("w1")
        res = self.run_thebees("stop", "w1", "scope changed")
        [(msg_id, fields)] = self.r.xrange(store.k_stream(self.room))
        self.assertEqual(fields, store.make_fields("coordinator", "w1", store.SHUTDOWN))
        self.assertEqual(res.stdout, f"stopped w1 in room={self.room} (sent {msg_id})\n")
        self.assertEqual(res.stderr, "")
        with open(self.sentinel("w1")) as f:
            self.assertEqual(f.read(), "scope changed\n")
        self.assertEqual(os.listdir(os.path.dirname(self.sentinel("w1"))), ["stop-w1"])

    def test_json_from_and_flags_after_the_subcommand(self):
        self.join("w1")
        res = self.cli("--url", URL, "stop", "w1", "--from", "lead", "--json", "--room", self.room)
        self.assertEqual(res.returncode, 0, res.stderr)
        [(msg_id, fields)] = self.r.xrange(store.k_stream(self.room))
        self.assertEqual(json.loads(res.stdout), {"stopped": "w1", "room": self.room, "id": msg_id})
        self.assertEqual(fields["from"], "lead")

    def test_retires_only_the_target_worker_and_leaves_the_room_running(self):
        first = self.start_worker("w1")
        second = self.start_worker("w2")
        self.waiting("w1")
        self.waiting("w2")
        self.run_thebees("stop", "w1")
        self.retired(first, "w1")
        self.run_thebees("send", "--from", "coord", "--to", "w2", "still there?")
        self.wait_for(lambda: any(p["from"] == "w2" for p in self.posts()))
        self.assertIsNone(second.poll())
        self.assertFalse(os.path.exists(self.sentinel("w2")))
        self.assertFalse(os.path.exists(self.sentinel("all")))
        self.assertNotIn("done", [p["kind"] for p in self.posts()])

    def test_all_is_refused_because_it_would_retire_every_worker(self):
        res = self.run_thebees("stop", "all", rc=2)
        self.assertIn("thebees done", res.stderr)
        self.assertEqual(self.stored(), [])
        self.assertFalse(os.path.exists(self.sentinel("all")))

    def test_malformed_agent_ids_exit_2(self):
        for agent in ("@api", "a/b", "w1,w2"):
            with self.subTest(agent):
                self.run_thebees("stop", agent, rc=2)
        self.assertEqual(self.stored(), [])

    def test_unknown_agent_warns_and_still_stops(self):
        res = self.run_thebees("stop", "ghost")
        self.assertIn(f"warning: no agent 'ghost' in room={self.room}", res.stderr)
        self.assertTrue(os.path.exists(self.sentinel("ghost")))

    def test_unwritable_state_dir_exits_1_after_the_shutdown_was_sent(self):
        self.join("w1")
        blocker = os.path.join(self.tmp, "blocker")
        open(blocker, "w").close()
        res = self.cli("--url", URL, "--room", self.room, "stop", "w1", THEBEES_STATE_DIR=blocker)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("shutdown was sent", res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        self.assertEqual([m["body"] for m in self.stored()], [store.SHUTDOWN])


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class LogsE2E(CliE2E):
    def write_log(self, data, agent="w1", mode="wb"):
        directory = os.path.join(self.env["THEBEES_STATE_DIR"], self.room)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, f"{agent}.log"), mode) as f:
            f.write(data)

    def logs(self, *args, rc=0):
        res = self.cli("--url", DEAD_URL, "--room", self.room, "logs", *args)
        self.assertEqual(res.returncode, rc, res.stdout + res.stderr)
        return res

    def numbered(self, first, last):
        return "".join(f"line {i}\n" for i in range(first, last + 1))

    def test_prints_the_last_50_lines_by_default_without_redis(self):
        self.write_log(self.numbered(1, 60).encode())
        self.assertEqual(self.logs("w1").stdout, self.numbered(11, 60))

    def test_n_limits_the_tail(self):
        self.write_log(self.numbered(1, 5).encode())
        self.assertEqual(self.logs("w1", "-n", "2").stdout, self.numbered(4, 5))
        self.assertEqual(self.logs("w1", "-n", "0").stdout, "")
        self.assertEqual(self.logs("w1", "-n", "99").stdout, self.numbered(1, 5))
        self.logs("w1", "-n", "-1", rc=2)

    def test_untrusted_bytes_are_made_safe_to_print(self):
        self.write_log(b"\x1b[31mred\x07 \xff tail")
        self.assertEqual(self.logs("w1").stdout, "\\x1b[31mred\\x07 � tail")

    def test_missing_log_exits_1_and_names_the_path(self):
        for flags in ((), ("-f",)):
            with self.subTest(flags=flags):
                res = self.logs("nobody", *flags, rc=1)
                self.assertIn(os.path.join(self.env["THEBEES_STATE_DIR"], self.room, "nobody.log"), res.stderr)
                self.assertEqual(res.stdout, "")
        self.assertFalse(os.path.exists(self.env["THEBEES_STATE_DIR"]))

    def test_unreadable_log_exits_1_without_a_traceback(self):
        os.makedirs(os.path.join(self.env["THEBEES_STATE_DIR"], self.room, "w1.log"))
        res = self.logs("w1", rc=1)
        self.assertIn("cannot read", res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_follow_streams_appended_lines_until_interrupted(self):
        self.write_log(self.numbered(1, 3).encode())
        proc = subprocess.Popen(
            [sys.executable, "-m", "thebees", "--room", self.room, "logs", "w1", "-n", "1", "--follow"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
            env=self.env, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )
        self.procs.append(proc)
        stream = LineStream(proc)
        self.streams.append(stream)
        self.assertEqual(stream.take(1), ["line 3"])
        self.write_log(b"line 4\nline 5\n", mode="ab")
        self.assertEqual(stream.take(2), ["line 4", "line 5"])
        check = "café\n".encode()
        self.write_log(check[:4], mode="ab")
        self.write_log(check[4:], mode="ab")
        self.assertEqual(stream.take(1), ["café"])
        proc.send_signal(signal.SIGINT)
        self.assertEqual(proc.wait(timeout=DEADLINE), 0)
        self.assertEqual(proc.stderr.read(), "")
        proc.stderr.close()

    def test_logs_without_agent_lists_available_logs_and_explains_tail(self):
        self.write_log(b"hello\n", agent="w1")
        self.write_log(b"world\n", agent="verifier")
        res = self.logs()
        self.assertIn("w1", res.stdout)
        self.assertIn("verifier", res.stdout)
        self.assertIn(f"thebees logs --room {self.room} <agent>", res.stdout)
        self.assertIn(f"thebees tail --room {self.room}", res.stdout)
        items = json.loads(self.logs("--json").stdout)
        self.assertEqual({item["agent"] for item in items}, {"w1", "verifier"})

    def test_log_alias_and_empty_room_shows_other_rooms_with_logs(self):
        self.write_log(b"hello\n", agent="w1")
        res = self.cli("--url", DEAD_URL, "--room", self.room, "log", "w1")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, "hello\n")
        empty = self.cli("--url", DEAD_URL, "--room", f"{self.room}-empty", "logs")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertIn("No worker logs", empty.stdout)
        self.assertIn("thebees tail --room", empty.stdout)
        self.assertIn(self.room, empty.stdout)
        self.assertIn("w1", empty.stdout)

    def test_logs_follow_without_agent_and_room_name_hint(self):
        self.write_log(b"hello\n", agent="w1")
        res = self.logs("-f", rc=2)
        self.assertIn("needs an agent id", res.stderr)
        env = {k: v for k, v in self.env.items() if k != "THEBEES_ROOM"}
        hint = subprocess.run(
            [sys.executable, "-m", "thebees", "--url", DEAD_URL, "logs", self.room],
            input="", capture_output=True, text=True, env=env, timeout=DEADLINE,
        )
        self.assertEqual(hint.returncode, 1)
        self.assertIn(f"thebees logs --room {self.room} <agent>", hint.stderr)
        dotdot = self.logs("..", rc=2)
        self.assertIn("not a valid agent id", dotdot.stderr)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class ArchiveInspectE2E(CliE2E):
    def test_tail_history_and_roster_can_read_archived_rooms(self):
        self.join("coord", "--role", "coordinator", "--model", "claude-opus-5-5")
        self.join("w1", "--role", "worker", "--group", "dev")
        self.run_thebees("send", "--from", "coord", "first")
        self.run_thebees("send", "--from", "w1", "second")
        self.r.delete(store.k_presence(self.room, "coord"), store.k_presence(self.room, "w1"))
        aid = json.loads(self.run_thebees("archive", "--json").stdout)["archive_id"]

        tail = self.run_thebees("tail", "--archive", aid, "-n", "1", "--json")
        self.assertEqual(json.loads(tail.stdout)["body"], "second")

        hist = self.run_thebees("history", "--archive", aid, "--json")
        self.assertEqual([json.loads(line)["body"] for line in hist.stdout.splitlines()], ["first", "second"])

        roster = json.loads(self.run_thebees("roster", "--archive", aid, "--json").stdout)
        self.assertEqual([m["agent"] for m in roster], ["coord", "w1"])
        self.assertTrue(all(not m["present"] for m in roster))
        self.assertEqual(roster[1]["groups"], ["dev"])

        missing = self.run_thebees("tail", "--archive", f"{self.room}:99999", rc=1)
        self.assertIn("no archive", missing.stderr)


@unittest.skipUnless(redis_up(), "local Redis not reachable")
class InitE2E(CliE2E):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "home")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.home)
        os.makedirs(self.bin)
        self.config = os.path.join(self.tmp, "nested", "dir", "config.yaml")
        self.env.update(HOME=self.home, THEBEES_CONFIG=self.config, PATH=self.bin)
        self.env["THEBEES_RATINGS"] = os.path.join(self.tmp, "no-ratings.json")
        self.env.pop("THEBEES_HOME", None)
        self.rules = Path(self.env["CODEX_HOME"]) / "rules" / "default.rules"
        self.install("thebees")

    def write_codex_catalog(self):
        self.write(
            os.path.join(self.env["CODEX_HOME"], "models_cache.json"),
            json.dumps({"models": [{"slug": s} for s in ("gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra")]}),
        )

    def install(self, *names):
        for name in names:
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(path, 0o755)

    def init(self, *args, rc=0, url=URL, **env):
        res = self.cli("--url", url, "init", *args, **env)
        self.assertEqual(res.returncode, rc, res.stdout + res.stderr)
        return res

    def report(self, *args, **kw):
        return json.loads(self.init("--json", *args, **kw).stdout)

    def read(self, path):
        with open(path) as f:
            return f.read()

    def write(self, path, text):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def test_writes_only_detected_seats_plus_cmd(self):
        self.install("claude", "codex")
        res = self.init()
        cfg = thebees_config.load(self.config)
        self.assertEqual(list(cfg["seats"]), ["claude", "codex", "cmd"])
        self.assertEqual({seat for model in cfg["models"] for seat in model["seats"]}, {"claude", "codex"})
        self.assertEqual(cfg["claude_flags"], thebees_config.load(os.path.join(self.tmp, "none"))["claude_flags"])
        self.assertIn("\n# ", self.read(self.config))
        self.assertIn(self.config, res.stdout)
        self.assertIn("claude, codex, cmd", res.stdout)
        self.assertRegex(res.stdout, r"redis: +ok")

    def starter_pick(self, role):
        with mock.patch.dict(os.environ, {"THEBEES_RATINGS": os.path.join(self.tmp, "no-ratings.json")}):
            return thebees_config.choose(thebees_config.load(self.config), role, {})

    def test_every_detected_writer_can_fill_the_worker_deep_and_verifier_bands(self):
        self.write_codex_catalog()
        cases = {
            ("claude",): ("claude", "claude", "claude", "claude-opus-5-6"),
            ("codex",): ("codex", "codex", "codex", "gpt-*-astra"),
            ("claude", "codex", "agy"): ("codex", "codex", "codex", "gpt-*-astra"),
        }
        for binaries, (worker, deep, verifier, verifier_model) in cases.items():
            with self.subTest(binaries=binaries):
                shutil.rmtree(self.bin)
                os.makedirs(self.bin)
                self.install("thebees", *binaries)
                self.init("--force")
                self.assertEqual(self.starter_pick("worker")["harness"], worker)
                self.assertEqual(self.starter_pick("deep")["harness"], deep)
                chosen = self.starter_pick("verifier")
                self.assertEqual((chosen["harness"], chosen["model"]), (verifier, verifier_model))

    def test_a_lone_claude_codex_or_agy_can_fill_verifier_lite(self):
        self.write_codex_catalog()
        for binary, model in (("claude", "claude-sonnet-5-6"), ("codex", "gpt-*-sol"), ("agy", "gemini-helium-high")):
            with self.subTest(binary=binary):
                shutil.rmtree(self.bin)
                os.makedirs(self.bin)
                self.install("thebees", binary)
                self.init("--force")
                self.assertEqual(self.starter_pick("verifier-lite")["model"], model)

    def test_all_three_harnesses_fill_verifier_lite_with_a_model_below_the_deep_band(self):
        self.write_codex_catalog()
        self.install("claude", "codex", "agy")
        self.init()
        self.assertIn(self.starter_pick("verifier-lite")["model"], ("gpt-*-sol", "claude-sonnet-5-6", "gemini-helium-high"))

    def test_a_lone_agy_fills_the_verifier_band_with_neon(self):
        self.install("agy")
        self.init()
        self.assertEqual(self.starter_pick("verifier")["model"], "gemini-4-neon-high")

    def test_a_lone_claude_or_codex_can_take_simple_work(self):
        self.write_codex_catalog()
        for binary, model in (("claude", "claude-haiku-5-5"), ("codex", "gpt-*-terra")):
            with self.subTest(binary=binary):
                shutil.rmtree(self.bin)
                os.makedirs(self.bin)
                self.install("thebees", binary)
                self.init("--force")
                self.assertEqual(self.starter_pick("simple")["model"], model)

    def test_the_starter_has_the_five_default_roles_with_api_default_efforts_and_never_xhigh_or_max(self):
        self.write_codex_catalog()
        self.install("claude", "codex", "agy")
        self.init()
        cfg = thebees_config.load(self.config)
        self.assertEqual(cfg["roles"], {
            "simple": {"min": 24, "max": 40}, "worker": {"min": 41, "max": 55},
            "deep": {"min": 56, "max": 62}, "verifier": {"min": 56, "max": 62, "writes": False},
            "verifier-lite": {"min": 48, "max": 55, "writes": False},
        })
        efforts = {m["model"]: m.get("effort") for m in cfg["models"]}
        self.assertEqual(efforts["claude-sonnet-5-6"], "medium")
        self.assertEqual(efforts["gpt-*-sol"], "medium")
        self.assertNotIn("claude-fable-5-2", efforts)
        self.assertFalse({"xhigh", "max"} & set(efforts.values()))

    def test_a_seat_without_a_starter_model_still_yields_a_loadable_config(self):
        self.install("omp")
        self.init()
        cfg = thebees_config.load(self.config)
        self.assertEqual(list(cfg["seats"]), ["omp", "cmd"])
        self.assertEqual(cfg["models"], [])

    def test_nothing_detected_writes_every_default_seat(self):
        report = self.report()
        self.assertEqual(report["detected"], [])
        self.assertEqual(list(thebees_config.load(self.config)["seats"]), list(thebees_config.DEFAULT_SEATS))

    def test_json_report(self):
        self.install("agy")
        self.assertEqual(
            self.report(),
            {"config": self.config, "detected": ["agy"], "seats": ["agy", "cmd"],
             "redis": {"url": URL, "ok": True}, "skills": [], "notes": [], "swarm_alias": None},
        )

    def test_unreachable_redis_is_reported_and_the_config_still_written(self):
        report = self.report(url=DEAD_URL)
        self.assertFalse(report["redis"]["ok"])
        self.assertTrue(report["redis"]["error"])
        self.assertTrue(os.path.exists(self.config))

    def test_refuses_to_overwrite_without_force(self):
        self.write(self.config, "mine: true\n")
        self.install("claude")
        res = self.init(rc=1)
        self.assertIn("--force", res.stderr)
        self.assertIn(self.config, res.stderr)
        self.assertEqual(self.read(self.config), "mine: true\n")
        self.assertEqual(os.listdir(self.home), [])
        self.init("--force")
        self.assertIn("claude", thebees_config.load(self.config)["seats"])

    def test_codex_rule_is_opt_in_and_creates_missing_rules(self):
        self.install("codex")
        self.assertIn("thebees init --codex-rule", self.init().stdout)
        self.assertFalse(self.rules.parent.exists())
        res = self.init("--codex-rule")
        line, = (line for line in res.stdout.splitlines() if str(self.rules) in line)
        self.assertIn("without review", line)
        self.assertIn("every live and archived room", line)
        self.assertIn("every Codex session", line)
        self.assertIn("without THEBEES_AGENT", line)
        self.assertEqual(
            self.rules.read_text(),
            'prefix_rule(pattern=["thebees", ["send", "poll", "state", "tail", "roster", "wait", "search", "notes"]], '
            'decision="allow")\n',
        )

    def test_init_note_treats_outside_links_and_oversized_rules_as_missing(self):
        self.install("codex")
        outside = Path(self.tmp) / "outside"
        outside.mkdir()
        rule = codex_rule.RULE + b"\n"
        target = outside / "default.rules"
        target.write_bytes(rule)
        self.rules.parent.parent.mkdir()
        self.rules.parent.symlink_to(outside, target_is_directory=True)
        self.assertIn("thebees init --codex-rule", self.init().stdout)
        self.rules.parent.unlink()
        self.rules.parent.mkdir()
        self.rules.symlink_to(target)
        self.assertIn("thebees init --codex-rule", self.init("--force").stdout)
        self.rules.unlink()
        with self.rules.open("wb") as output:
            output.write(rule)
            output.truncate(2 * 1024 * 1024)
        self.assertIn("thebees init --codex-rule", self.init("--force").stdout)
        self.assertEqual(target.read_bytes(), rule)

    def test_concurrent_first_rule_installs_report_the_same_config(self):
        barrier = Path(self.tmp) / "install-barrier"
        barrier.mkdir()
        script = """
import pathlib, sys, time
from thebees import cli, setup
barrier = pathlib.Path(sys.argv[1])
install = setup.codex_rule.install
def synchronized_install():
    (barrier / sys.argv[2]).touch()
    deadline = time.monotonic() + 10
    while len(list(barrier.iterdir())) < 2:
        if time.monotonic() >= deadline:
            raise RuntimeError("test did not reach the install barrier")
        time.sleep(.01)
    return install()
setup.codex_rule.install = synchronized_install
sys.exit(cli.main(["init", "--codex-rule", "--json"]))
"""
        commands = [
            subprocess.Popen(
                [sys.executable, "-c", script, str(barrier), str(i)],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for i in range(2)
        ]
        self.procs.extend(commands)
        reports = []
        for command in commands:
            out, err = command.communicate(timeout=DEADLINE)
            self.assertEqual(command.returncode, 0, out + err)
            reports.append(json.loads(out))
        self.assertEqual([report["config"] for report in reports], [self.config, self.config])
        self.assertEqual(sum("seats" in report for report in reports), 1)
        self.assertEqual(self.rules.read_bytes().count(b"prefix_rule("), 1)

    def test_codex_rule_append_preserves_bytes_and_mode_across_retries(self):
        self.write(self.config, "mine: true\n")
        self.rules.parent.mkdir(parents=True)
        for original in (b"# existing\r\n# no final newline", b"# unicode \xc3\xa9\n", b""):
            with self.subTest(original=original):
                self.rules.write_bytes(original)
                self.rules.chmod(0o640)
                self.init("--codex-rule")
                after_first = self.rules.read_bytes()
                self.assertTrue(after_first.startswith(original))
                self.assertNotEqual(after_first, original)
                self.init("--codex-rule")
                self.assertEqual(self.rules.read_bytes(), after_first)
                self.assertEqual(stat.S_IMODE(self.rules.stat().st_mode), 0o640)
                self.assertEqual(self.read(self.config), "mine: true\n")

    def test_codex_rule_rejects_file_or_directory_links_outside_codex_home(self):
        self.write(self.config, "mine: true\n")
        outside = Path(self.tmp) / "outside"
        outside.mkdir()
        other = outside / "default.rules"
        other.write_bytes(b"# leave this alone")
        self.rules.parent.mkdir(parents=True)
        self.rules.symlink_to(other)
        for link in (self.rules, self.rules.parent):
            with self.subTest(link=str(link)):
                res = self.init("--codex-rule", rc=1)
                self.assertIn("outside CODEX_HOME", res.stderr)
                self.assertTrue(link.is_symlink())
                self.assertEqual(other.read_bytes(), b"# leave this alone")
            if link == self.rules:
                self.rules.unlink()
                self.rules.parent.rmdir()
                self.rules.parent.symlink_to(outside, target_is_directory=True)

    def test_unwritable_config_path_exits_1_without_a_traceback(self):
        os.makedirs(self.config)
        res = self.init("--force", rc=1)
        self.assertIn(self.config, res.stderr)
        self.assertNotIn("Traceback", res.stderr)

    def test_default_path_is_the_primary_config_under_home(self):
        self.env.pop("THEBEES_CONFIG")
        primary = os.path.join(self.home, ".config", "thebees", "config.yaml")
        self.assertEqual(self.report()["config"], primary)
        self.assertTrue(os.path.exists(primary))

    def test_force_never_overwrites_the_legacy_messagebus_config(self):
        self.env.pop("THEBEES_CONFIG")
        legacy = os.path.join(self.home, ".config", "messagebus", "swarm.yaml")
        primary = os.path.join(self.home, ".config", "thebees", "config.yaml")
        self.write(legacy, "legacy: true\n")
        res = self.init(rc=1)
        self.assertIn(legacy, res.stderr)
        self.assertFalse(os.path.exists(primary))
        report = self.report("--force")
        self.assertEqual(report["config"], primary)
        self.assertIn(legacy, " ".join(report["notes"]))
        self.assertEqual(self.read(legacy), "legacy: true\n")

    def test_link_skills_keeps_legacy_and_existing_config_untouched(self):
        self.env.pop("THEBEES_CONFIG")
        legacy = os.path.join(self.home, ".config", "swarm", "config.yaml")
        primary = os.path.join(self.home, ".config", "thebees", "config.yaml")
        self.write(legacy, "mine: true\n")
        self.install("claude")
        report = self.report("--link-skills")
        self.assertEqual(report["config"], legacy)
        self.assertNotIn("seats", report)
        self.assertFalse(os.path.exists(primary))
        self.assertEqual(self.read(legacy), "mine: true\n")
        self.assert_linked(".claude")
        self.assertEqual([s["status"] for s in report["skills"]], ["linked", "linked", "linked", "linked", "linked"])

    def skill_link(self, harness, name, home=None):
        return os.path.join(home or self.home, harness, "skills", name)

    def assert_linked(self, harness, home=None):
        for name, source in (("thebees", "thebees"), ("thebees-rooms", "rooms"), ("thebees-headroom", "headroom"), ("thebees-queens", "queens"), ("thebees-climb", "climb")):
            link = self.skill_link(harness, name, home)
            self.assertTrue(os.path.islink(link), link)
            self.assertEqual(os.path.realpath(link), os.path.realpath(os.path.join(ROOT, "skills", source)))

    def test_link_skills_defaults_to_claude_when_no_harness_home_exists(self):
        report = self.report("--link-skills")
        self.assert_linked(".claude")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".gemini")))
        self.assertEqual([s["status"] for s in report["skills"]], ["linked", "linked", "linked", "linked", "linked"])

    def test_link_skills_covers_each_harness_present_and_is_repeatable(self):
        os.makedirs(os.path.join(self.home, ".gemini"))
        self.install("claude")
        self.report("--link-skills")
        report = self.report("--link-skills", "--force")
        self.assert_linked(".claude")
        self.assert_linked(".gemini")
        self.assertEqual({s["status"] for s in report["skills"]}, {"already linked"})

    def test_link_skills_never_deletes_a_real_directory(self):
        keep = os.path.join(self.skill_link(".claude", "thebees"), "SKILL.md")
        self.write(keep, "hand written\n")
        report = self.report("--link-skills", "--force")
        self.assertEqual(self.read(keep), "hand written\n")
        self.assertEqual([s["status"] for s in report["skills"]], ["skipped: not a symlink", "linked", "linked", "linked", "linked"])

    def test_link_skills_replaces_a_foreign_symlink_only_with_force(self):
        other = os.path.join(self.tmp, "other-skill")
        os.makedirs(other)
        link = self.skill_link(".claude", "thebees")
        os.makedirs(os.path.dirname(link))
        os.symlink(other, link)
        kept = self.report("--link-skills")
        self.assertEqual(os.readlink(link), other)
        self.assertEqual(kept["skills"][0]["status"], "skipped: links elsewhere (--force replaces it)")
        replaced = self.report("--link-skills", "--force")
        self.assertEqual(replaced["skills"][0]["status"], "replaced")
        self.assert_linked(".claude")
        self.assertTrue(os.path.isdir(other))

    def test_thebees_home_overrides_home_for_skill_links(self):
        other = os.path.join(self.tmp, "thebees-home")
        self.report("--link-skills", THEBEES_HOME=other)
        self.assert_linked(".claude", home=other)
        self.assertEqual(os.listdir(self.home), [])

    def test_link_failure_is_reported_and_exits_1(self):
        self.write(os.path.join(self.home, ".claude"), "a file where a directory belongs")
        report = self.report("--link-skills", rc=1)
        self.assertTrue(all(s["status"].startswith("failed: ") for s in report["skills"]), report)

    def test_install_without_bundled_skills_prints_a_note(self):
        lib = os.path.join(self.tmp, "wheel", "lib")
        shutil.copytree(os.path.join(SRC, "thebees"), os.path.join(lib, "thebees"))
        report = self.report("--link-skills", rc=1, PYTHONPATH=lib)
        self.assertEqual(report["skills"], [])
        self.assertIn("no bundled skills", " ".join(report["notes"]))
        self.assertEqual(os.listdir(self.home), [])


if __name__ == "__main__":
    unittest.main()
