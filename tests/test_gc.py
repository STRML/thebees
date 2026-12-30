import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

try:
    import fakeredis
except ImportError:
    fakeredis = None

from thebees import build_cache, cli, gc, panel_cmd, store


def _git(repo, *args):
    res = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, check=True)
    return res.stdout.strip()


def _init_repo(path):
    os.makedirs(path, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    with open(os.path.join(path, "app.py"), "w", encoding="utf-8") as handle:
        handle.write("x = 1\n")
    _git(path, "add", "app.py")
    _git(path, "commit", "-q", "-m", "init")
    return _git(path, "rev-parse", "HEAD")


def _age_path(path, seconds):
    ts = time.time() - seconds
    os.utime(path, (ts, ts))


@unittest.skipIf(fakeredis is None, "fakeredis not installed")
class ThebeesGcTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="thebees-gc-"))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.tmp], check=False))
        self.state = os.path.join(self.tmp, "state")
        self.cache = os.path.join(self.tmp, "cache")
        self.repo = os.path.join(self.tmp, "repo")
        self.cfg_path = os.path.join(self.tmp, "config.yaml")
        os.makedirs(self.state, exist_ok=True)
        os.makedirs(self.cache, exist_ok=True)
        with open(os.path.join(self.cache, build_cache.CACHE_ROOT_MARKER), "wb"):
            pass
        with open(self.cfg_path, "w", encoding="utf-8") as handle:
            handle.write(f"build_cache:\n  enabled: true\n  dir: {self.cache}\n  max_age_days: 7\n")
        self.head = _init_repo(self.repo)
        self.r = fakeredis.FakeRedis(decode_responses=True)
        self.env_patch = mock.patch.dict(os.environ, {
            "THEBEES_STATE_DIR": self.state,
            "THEBEES_BUILD_CACHE_DIR": self.cache,
            "THEBEES_CONFIG": self.cfg_path,
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        os.environ.pop("THEBEES_AGENT", None)
        os.environ.pop("SWARM_AGENT", None)

    def run_gc(self, *argv, redis_obj=None):
        target_r = self.r if redis_obj is None else redis_obj
        out, err = io.StringIO(), io.StringIO()
        connect_mock = (
            mock.patch.object(store, "connect", side_effect=ConnectionError("no redis"))
            if target_r == "FAIL"
            else mock.patch.object(store, "connect", return_value=target_r)
        )
        with connect_mock, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["--json", "gc", *argv])
        parsed = json.loads(out.getvalue()) if out.getvalue().strip().startswith("{") else None
        return code, parsed, out.getvalue(), err.getvalue()

    def test_gc_refuses_worker_invocation(self):
        for var in ("THEBEES_AGENT", "SWARM_AGENT"):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: "worker-1"}):
                code, _, _, err = self.run_gc("--dry-run")
                self.assertEqual(code, 2)
                self.assertIn("worker", err.lower())

    def test_gc_rejects_invalid_max_age(self):
        for bad in ("-1", "nan", "inf"):
            with self.subTest(max_age=bad):
                code, _, _, err = self.run_gc("--dry-run", "--max-age", bad)
                self.assertEqual(code, 2)
                self.assertIn("--max-age", err)

    def test_gc_removes_inactive_and_orphan_panels_protects_active_recent_locked_and_updates_redis(self):
        active_wt = os.path.join(self.state, "room-live", f"{panel_cmd.WORKTREE_PREFIX}t1-{self.head[:12]}")
        stale_wt = os.path.join(self.state, "room-done", f"{panel_cmd.WORKTREE_PREFIX}t2-{self.head[:12]}")
        recent_wt = os.path.join(self.state, "room-done", f"{panel_cmd.WORKTREE_PREFIX}recent-{self.head[:12]}")
        locked_wt = os.path.join(self.state, "room-done", f"{panel_cmd.WORKTREE_PREFIX}locked-{self.head[:12]}")
        orphan_wt = os.path.join(self.state, "room-dead", f"{panel_cmd.WORKTREE_PREFIX}orphan-deadbeef")
        empty_orphan_wt = os.path.join(self.state, "room-dead", f"{panel_cmd.WORKTREE_PREFIX}empty-deadbeef")
        for d in (os.path.dirname(active_wt), os.path.dirname(stale_wt), orphan_wt, empty_orphan_wt):
            os.makedirs(d, exist_ok=True)
        for wt in (active_wt, stale_wt, recent_wt, locked_wt):
            _git(self.repo, "worktree", "add", "-q", "--detach", wt, self.head)
        _git(self.repo, "worktree", "lock", locked_wt)
        with open(os.path.join(orphan_wt, "junk.bin"), "wb") as handle:
            handle.write(b"0" * 4096)
        for old_wt in (stale_wt, locked_wt, orphan_wt, empty_orphan_wt):
            _age_path(old_wt, 600)

        store.join_member(
            self.r, "room-live", "v-exec", role="verifier", workspace=active_wt, harness="claude", model="m",
        )
        store.touch_presence(self.r, "room-live", "v-exec")
        store.join_member(
            self.r, "room-done", "v-old", role="verifier", workspace=stale_wt, harness="claude", model="m",
        )
        self.r.hset(store.k_member("room-done", "v-old"), "state", "retired")
        other_sha = "f" * 40
        self.r.hset(
            store.k_meta("room-done"),
            store.panel_state_field("t2"),
            json.dumps({
                "expected_lenses": ["executor"], "base_sha": self.head, "head_sha": other_sha,
                "repo_root": self.repo, "sha_wts": {self.head.upper(): stale_wt, other_sha: "/tmp/keep"},
            }),
        )

        code, data, _, err = self.run_gc("--dry-run", "--panels")
        self.assertEqual(code, 0, err)
        self.assertEqual({x["path"] for x in data["removed"]}, {stale_wt, empty_orphan_wt})
        self.assertTrue(os.path.isdir(stale_wt) and os.path.isdir(orphan_wt) and os.path.isdir(active_wt))

        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.lexists(stale_wt))
        self.assertFalse(os.path.lexists(empty_orphan_wt))
        self.assertTrue(os.path.isdir(orphan_wt), "non-empty unverifiable orphan dir must survive non-force gc")
        self.assertTrue(os.path.isdir(active_wt))
        self.assertTrue(os.path.isdir(recent_wt), "brand-new worktree must be kept during grace window")
        self.assertTrue(os.path.isdir(locked_wt), "locked worktree must survive")
        state_after = store.parse_panel_state(self.r.hget(store.k_meta("room-done"), store.panel_state_field("t2")))
        self.assertEqual(state_after["sha_wts"], {other_sha: "/tmp/keep"})
        listed = _git(self.repo, "worktree", "list", "--porcelain")
        self.assertNotIn(os.path.realpath(stale_wt), listed)
        self.assertIn(os.path.realpath(active_wt), listed)

        # --force removes non-empty orphan directory.
        code, data, _, err = self.run_gc("--panels", "--force")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.lexists(orphan_wt))
        _git(self.repo, "worktree", "unlock", locked_wt)

    def test_gc_fails_closed_on_redis_scan_errors_and_protects_online_pids_not_present_and_panel_heads(self):
        live_pid_wt = os.path.join(self.state, "room-pid", f"{panel_cmd.WORKTREE_PREFIX}pid-{self.head[:12]}")
        not_present_wt = os.path.join(self.state, "room-np", f"{panel_cmd.WORKTREE_PREFIX}np-{self.head[:12]}")
        inflight_wt = os.path.join(self.state, "room-inflight", f"{panel_cmd.WORKTREE_PREFIX}inf-{self.head[:12]}")
        for wt in (live_pid_wt, not_present_wt, inflight_wt):
            os.makedirs(os.path.dirname(wt), exist_ok=True)
            _git(self.repo, "worktree", "add", "-q", "--detach", wt, self.head)
            _age_path(wt, 600)

        with open(os.path.join(self.state, "room-pid", "v-chaos.pid"), "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
        with open(os.path.join(self.state, "room-np", "corrupt.pid"), "w", encoding="utf-8") as handle:
            handle.write("999999999999999999999999\n")
        store.join_member(
            self.r, "room-np", "v-np", role="verifier", workspace=not_present_wt, harness="claude", model="m",
        )
        self.r.xadd(store.k_stream("room-inflight"), store.make_fields("coord", "all", "open"))
        self.r.hset(
            store.k_meta("room-inflight"),
            store.panel_state_field("t1"),
            json.dumps({
                "expected_lenses": ["chaos"], "base_sha": self.head, "head_sha": self.head,
                "repo_root": self.repo, "sha_wts": {self.head: inflight_wt},
            }),
        )

        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertEqual(data["removed"], [])
        for wt in (live_pid_wt, not_present_wt, inflight_wt):
            self.assertTrue(os.path.isdir(wt), f"{wt} must be protected")

        stale_cache = os.path.join(self.cache, "cargo", "stale-repo-1111111111")
        os.makedirs(stale_cache, exist_ok=True)
        stamp = os.path.join(stale_cache, build_cache.STAMP_FILE)
        with open(stamp, "wb"):
            pass
        _age_path(stamp, 20 * 86400)

        with mock.patch.object(store, "list_rooms", side_effect=RuntimeError("timeout")):
            code, data, _, _ = self.run_gc()
        self.assertEqual(code, 0)
        self.assertFalse(data["redis_connected"])
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(stale_cache))

        # Per-room list_roster failure protects that room AND skips caches without --force.
        self.r.xadd(store.k_stream("room-err"), store.make_fields("coord", "all", "open"))
        err_wt = os.path.join(self.state, "room-err", f"{panel_cmd.WORKTREE_PREFIX}err-{self.head[:12]}")
        os.makedirs(os.path.dirname(err_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", err_wt, self.head)
        _age_path(err_wt, 600)
        real_roster = store.list_roster

        def fail_room_err(r, room, *a, **kw):
            if room == "room-err":
                raise RuntimeError("roster timeout")
            return real_roster(r, room, *a, **kw)

        with mock.patch.object(store, "list_roster", side_effect=fail_room_err):
            code, data, _, _ = self.run_gc()
        self.assertEqual(code, 0)
        self.assertTrue(os.path.isdir(err_wt), "unreadable room worktree must survive")
        self.assertTrue(os.path.isdir(stale_cache), "incomplete scan must skip cache GC without --force")

    def test_gc_prunes_old_stamped_caches_honors_marker_custom_templates_and_offline_guard(self):
        old_cache = os.path.join(self.cache, "cargo", "old-repo-1111111111")
        recent_cache = os.path.join(self.cache, "cargo", "recent-repo-2222222222")
        foreign_dir = os.path.join(self.cache, "foreign", "unrelated-app")
        active_id, active_slug = build_cache.repo_identity(self.repo)
        active_cache = os.path.join(self.cache, "cargo", active_id)

        for d in (old_cache, recent_cache, active_cache):
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "artifact.rlib"), "wb") as handle:
                handle.write(b"x" * 2048)
            with open(os.path.join(d, build_cache.STAMP_FILE), "wb"):
                pass
        os.makedirs(foreign_dir, exist_ok=True)
        with open(os.path.join(foreign_dir, "precious.dat"), "wb") as handle:
            handle.write(b"keep")
        _age_path(foreign_dir, 30 * 86400)

        # Custom templates: 1-level shared sccache, 2-level repo_slug, 3-level go/mod/{repo_id}.
        with open(self.cfg_path, "w", encoding="utf-8") as handle:
            handle.write(
                f"build_cache:\n  enabled: true\n  dir: {self.cache}\n  max_age_days: 7\n"
                "  env:\n"
                "    SCCACHE_DIR: '{cache_dir}/sccache'\n"
                "    UV_CACHE_DIR: '{cache_dir}/uv/{repo_slug}'\n"
                "    GOMODCACHE: '{cache_dir}/go/mod/{repo_id}'\n"
            )
        cfg = {"build_cache": build_cache.parse_config({
            "enabled": True, "dir": self.cache, "max_age_days": 7,
            "env": {
                "SCCACHE_DIR": "{cache_dir}/sccache",
                "UV_CACHE_DIR": "{cache_dir}/uv/{repo_slug}",
                "GOMODCACHE": "{cache_dir}/go/mod/{repo_id}",
            },
        })}
        build_cache.env_for_workspace(cfg, self.repo, base_env={})
        os.makedirs(os.path.join(self.cache, "sccache", "0"), exist_ok=True)

        old_ts = time.time() - 20 * 86400
        for p in (
            os.path.join(old_cache, build_cache.STAMP_FILE),
            os.path.join(active_cache, build_cache.STAMP_FILE),
            os.path.join(self.cache, "uv", active_slug, build_cache.STAMP_FILE),
            os.path.join(self.cache, "go", "mod", active_id, build_cache.STAMP_FILE),
        ):
            os.utime(p, (old_ts, old_ts))

        store.join_member(
            self.r, "room-live", "builder", role="builder", workspace=self.repo, harness="codex", model="m",
        )
        store.touch_presence(self.r, "room-live", "builder")

        # Offline Redis refuses cache GC without --force.
        code, data, _, _ = self.run_gc("--caches", "--all-caches", redis_obj="FAIL")
        self.assertEqual(code, 0)
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(old_cache))

        # Missing root marker refuses cache GC even when Redis is up.
        marker = os.path.join(self.cache, build_cache.CACHE_ROOT_MARKER)
        os.unlink(marker)
        code, data, _, _ = self.run_gc("--caches", "--all-caches")
        self.assertEqual(code, 0)
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(old_cache))
        with open(marker, "wb"):
            pass

        # Real run removes old_cache only; keeps recent, active cargo, active custom templates, and unstamped foreign dir.
        code, data, _, err = self.run_gc("--caches", "--max-age", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["path"] for x in data["removed"]], [old_cache])
        self.assertFalse(os.path.lexists(old_cache))
        self.assertTrue(os.path.isdir(recent_cache))
        self.assertTrue(os.path.isdir(active_cache))
        self.assertTrue(os.path.isdir(os.path.join(self.cache, "sccache", "0")))
        self.assertTrue(os.path.isdir(os.path.join(self.cache, "uv", active_slug)))
        self.assertTrue(os.path.isdir(os.path.join(self.cache, "go", "mod", active_id)))
        self.assertTrue(os.path.isfile(os.path.join(foreign_dir, "precious.dat")), "unstamped foreign dir must survive")

        # --all-caches removes recent_cache too, still keeping active caches and unstamped foreign dir.
        code, data, _, err = self.run_gc("--caches", "--all-caches")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["path"] for x in data["removed"]], [recent_cache])
        self.assertFalse(os.path.lexists(recent_cache))
        self.assertTrue(os.path.isdir(active_cache))
        self.assertTrue(os.path.isdir(os.path.join(self.cache, "uv", active_slug)))
        self.assertTrue(os.path.isfile(os.path.join(foreign_dir, "precious.dat")))

    def test_gc_bare_repo_worktree_and_offline_force_and_safe_rmtree_guards(self):
        bare = os.path.join(self.tmp, "bare.git")
        _git(self.tmp, "clone", "-q", "--bare", self.repo, bare)
        bare_wt = os.path.join(self.state, "room-bare", f"{panel_cmd.WORKTREE_PREFIX}bare-{self.head[:12]}")
        os.makedirs(os.path.dirname(bare_wt), exist_ok=True)
        _git(bare, "worktree", "add", "-q", "--detach", bare_wt, self.head)
        _age_path(bare_wt, 600)

        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["path"] for x in data["removed"]], [bare_wt])
        self.assertFalse(os.path.lexists(bare_wt))
        self.assertNotIn("prunable", _git(bare, "worktree", "list", "--porcelain"))

        # Offline without --force skips; with --force removes unless live PID is present.
        offline_wt = os.path.join(self.state, "room-off", f"{panel_cmd.WORKTREE_PREFIX}offline-123456")
        os.makedirs(offline_wt, exist_ok=True)
        _age_path(offline_wt, 600)
        code, data, _, _ = self.run_gc("--panels", redis_obj="FAIL")
        self.assertEqual(code, 0)
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(offline_wt))

        code, data, _, _ = self.run_gc("--panels", "--force", redis_obj="FAIL")
        self.assertEqual(code, 0)
        self.assertEqual([x["path"] for x in data["removed"]], [offline_wt])
        self.assertFalse(os.path.lexists(offline_wt))

        # Direct _safe_rmtree_inside safety boundary tests.
        outside = os.path.join(self.tmp, "outside-keep")
        os.makedirs(outside, exist_ok=True)
        link = os.path.join(self.state, "sym-dir")
        os.symlink(outside, link)
        with self.assertRaises(ValueError):
            gc._safe_rmtree_inside(link, self.state)
        with self.assertRaises(ValueError):
            gc._safe_rmtree_inside(outside, self.state)
        self.assertTrue(os.path.isdir(outside))

    def test_gc_logs_prunes_only_old_inactive_rooms_and_protects_reserved_active_panel_and_offline(self):
        old_room = os.path.join(self.state, "old-room")
        active_room = os.path.join(self.state, "active-room")
        panel_room = os.path.join(self.state, "panel-room")
        live_pid_room = os.path.join(self.state, "pid-room")
        blocked_dir = os.path.join(self.state, "blocked")
        headroom_dir = os.path.join(self.state, ".headroom")
        for d in (old_room, active_room, panel_room, live_pid_room, blocked_dir, headroom_dir):
            os.makedirs(d, exist_ok=True)
        os.makedirs(os.path.join(panel_room, f"{panel_cmd.WORKTREE_PREFIX}leftover"), exist_ok=True)
        self.r.xadd(store.k_stream("active-room"), store.make_fields("coord", "all", "open"))

        old_log = os.path.join(old_room, "worker.log")
        with open(old_log, "w", encoding="utf-8") as handle:
            handle.write("done\n")
        pid_file = os.path.join(live_pid_room, "worker.pid")
        with open(pid_file, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
        old_ts = time.time() - 30 * 86400
        for p in (old_log, old_room, active_room, panel_room, pid_file, live_pid_room, blocked_dir, headroom_dir):
            os.utime(p, (old_ts, old_ts))

        # Offline refuses logs without --force.
        code, data, _, _ = self.run_gc("--logs", "--max-age", "7", redis_obj="FAIL")
        self.assertEqual(code, 0)
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(old_room))

        # Default no-flag `thebees gc` cleans panels+caches, NOT logs.
        code, data, _, err = self.run_gc()
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(old_room), "bare gc must not delete room logs without --logs")

        code, data, _, err = self.run_gc("--logs", "--max-age", "7")
        self.assertEqual(code, 0, err)
        self.assertEqual([x["path"] for x in data["removed"]], [old_room])
        self.assertFalse(os.path.lexists(old_room))
        self.assertTrue(os.path.isdir(active_room), "active Redis room must survive")
        self.assertTrue(os.path.isdir(panel_room), "room with panel-wt-* must survive")
        self.assertTrue(os.path.isdir(live_pid_room), "live PID room must survive")
        self.assertTrue(os.path.isdir(blocked_dir), "reserved blocked/ directory must never be pruned")
        self.assertTrue(os.path.isdir(headroom_dir), "reserved .headroom/ directory must never be pruned")

    def test_gc_preserves_dirty_panel_worktrees_without_force_and_respects_panel_track_lock(self):
        dirty_wt = os.path.join(self.state, "room-dirty", f"{panel_cmd.WORKTREE_PREFIX}t1-{self.head[:12]}")
        os.makedirs(os.path.dirname(dirty_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", dirty_wt, self.head)
        with open(os.path.join(dirty_wt, "notes.tmp"), "w", encoding="utf-8") as handle:
            handle.write("unsaved\n")
        _age_path(dirty_wt, 600)

        code, dry, _, err = self.run_gc("--dry-run", "--panels")
        self.assertEqual(code, 0, err)
        self.assertEqual(dry["removed"], [])
        self.assertTrue(any("local changes" in s["reason"] for s in dry["skipped"]))

        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(dirty_wt), "dirty worktree must survive non-force gc")

        # Held panel track lock skips cleaning that track's worktree.
        clean_wt = os.path.join(self.state, "room-lock", f"{panel_cmd.WORKTREE_PREFIX}lk-{self.head[:12]}")
        os.makedirs(os.path.dirname(clean_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", clean_wt, self.head)
        _age_path(clean_wt, 600)
        other_sha = "e" * 40
        self.r.hset(
            store.k_meta("room-lock"),
            store.panel_state_field("lk"),
            json.dumps({
                "expected_lenses": ["executor"], "base_sha": self.head, "head_sha": other_sha,
                "repo_root": self.repo, "sha_wts": {self.head: clean_wt, other_sha: "/tmp/keep"},
            }),
        )
        with panel_cmd._track_lock(self.r, "room-lock", "lk", self.repo):
            code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(clean_wt), "worktree under active panel track lock must survive")

        # --force removes the dirty worktree cleanly.
        code, data, _, err = self.run_gc("--panels", "--force")
        self.assertEqual(code, 0, err)
        self.assertIn(dirty_wt, {x["path"] for x in data["removed"]})
        self.assertFalse(os.path.lexists(dirty_wt))

    def test_gc_guards_malformed_dot_git_rolled_rooms_retired_live_pid_caller_env_and_concurrent_stamp(self):
        # 1. Malformed .git file must not be treated as a plain orphan without --force.
        bad_git_wt = os.path.join(self.state, "room-badgit", f"{panel_cmd.WORKTREE_PREFIX}bad-111111")
        os.makedirs(bad_git_wt, exist_ok=True)
        with open(os.path.join(bad_git_wt, ".git"), "w", encoding="utf-8") as handle:
            handle.write("corrupted\n")
        with open(os.path.join(bad_git_wt, "unsaved.txt"), "w", encoding="utf-8") as handle:
            handle.write("keep\n")
        _age_path(bad_git_wt, 600)

        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertEqual(data["removed"], [])
        self.assertTrue(os.path.isdir(bad_git_wt), "malformed .git worktree must not be deleted without --force")

        # 2. Rolled room: live PID in successor protects old-room checkout even after member retires,
        # and once idle, cleaning old-room checkout uses successor's track lock and prunes successor sha_wts.
        old_room, new_room = "roll-old", "roll-new"
        old_wt = os.path.join(self.state, old_room, f"{panel_cmd.WORKTREE_PREFIX}t1-{self.head[:12]}")
        os.makedirs(os.path.dirname(old_wt), exist_ok=True)
        os.makedirs(os.path.join(self.state, new_room), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", old_wt, self.head)
        _age_path(old_wt, 600)
        other_sha = "d" * 40
        self.r.xadd(store.k_stream(new_room), store.make_fields("coord", "all", "rolled"))
        self.r.sadd(store.k_ancestors(new_room), old_room)
        store.join_member(self.r, new_room, "v-ret", role="verifier", workspace=old_wt, harness="claude", model="m")
        self.r.hset(store.k_member(new_room, "v-ret"), "state", "retired")
        self.r.hset(
            store.k_meta(new_room),
            store.panel_state_field("t1"),
            json.dumps({
                "expected_lenses": ["executor"], "base_sha": self.head, "head_sha": other_sha,
                "repo_root": self.repo, "sha_wts": {self.head: old_wt, other_sha: "/tmp/keep"},
            }),
        )
        succ_pid = os.path.join(self.state, new_room, "v-ret.pid")
        with open(succ_pid, "w", encoding="utf-8") as handle:
            handle.write(f"{os.getpid()}\n")
        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(old_wt), "live PID in successor must protect retiring worker's old-room checkout")
        os.unlink(succ_pid)

        with panel_cmd._track_lock(self.r, new_room, "t1", self.repo):
            code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(old_wt), "successor track lock must block cleaning ancestor checkout")

        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertIn(old_wt, {x["path"] for x in data["removed"]})
        self.assertFalse(os.path.lexists(old_wt))
        succ_state = store.parse_panel_state(self.r.hget(store.k_meta(new_room), store.panel_state_field("t1")))
        self.assertEqual(succ_state["sha_wts"], {other_sha: "/tmp/keep"})

        # 3. Caller's exported UV_CACHE_DIR must not blind GC to active worker's configured cache,
        # and a concurrent stamp update during sizing skips cache removal.
        _, slug = build_cache.repo_identity(self.repo)
        with open(self.cfg_path, "w", encoding="utf-8") as handle:
            handle.write(
                f"build_cache:\n  enabled: true\n  dir: {self.cache}\n  max_age_days: 7\n"
                "  env:\n"
                "    UV_CACHE_DIR: '{cache_dir}/uv/{repo_slug}'\n"
            )
        cfg = {"build_cache": build_cache.parse_config({
            "enabled": True, "dir": self.cache, "max_age_days": 7,
            "env": {"UV_CACHE_DIR": "{cache_dir}/uv/{repo_slug}"},
        })}
        build_cache.env_for_workspace(cfg, self.repo, base_env={})
        uv_dir = os.path.join(self.cache, "uv", slug)
        uv_stamp = os.path.join(uv_dir, build_cache.STAMP_FILE)
        old_ts = time.time() - 20 * 86400
        os.utime(uv_stamp, (old_ts, old_ts))
        store.join_member(self.r, new_room, "w-uv", role="worker", workspace=self.repo, harness="claude", model="m")
        with mock.patch.dict(os.environ, {"UV_CACHE_DIR": "/unrelated/shell/uv"}):
            code, data, _, err = self.run_gc("--caches", "--all-caches")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(uv_dir), "unrelated caller UV_CACHE_DIR must not cause active worker cache deletion")

        raced_cache = os.path.join(self.cache, "cargo", "raced-1111111111")
        os.makedirs(raced_cache, exist_ok=True)
        raced_stamp = os.path.join(raced_cache, build_cache.STAMP_FILE)
        with open(raced_stamp, "wb"):
            pass
        os.utime(raced_stamp, (old_ts, old_ts))
        orig_dir_bytes = gc._dir_bytes

        def stamp_during_size(path):
            if os.path.realpath(path) == os.path.realpath(raced_cache):
                os.utime(raced_stamp, None)
            return orig_dir_bytes(path)

        with mock.patch.object(gc, "_dir_bytes", side_effect=stamp_during_size):
            code, data, _, err = self.run_gc("--caches", "--all-caches")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(raced_cache), "concurrently stamped cache must survive gc")

    def test_gc_round1_guards_detached_commit_streamless_member_cache_lock_unrecorded_lock_git_err_corrupt_state(self):
        # 1. Unrecorded panel worktree with a local detached commit must survive non-force gc.
        det_wt = os.path.join(self.state, "room-det", f"{panel_cmd.WORKTREE_PREFIX}main-{self.head[:12]}")
        os.makedirs(os.path.dirname(det_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", det_wt, self.head)
        with open(os.path.join(det_wt, "local.txt"), "w", encoding="utf-8") as handle:
            handle.write("detached work\n")
        _git(det_wt, "add", "local.txt")
        _git(det_wt, "commit", "-q", "-m", "local detached work")
        _age_path(det_wt, 600)
        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(det_wt), "detached local commit on unrecorded worktree must not be pruned")

        # 2. Unrecorded panel worktree still respects the panel track lock inferred from its basename.
        unrec_wt = os.path.join(self.state, "room-unrec", f"{panel_cmd.WORKTREE_PREFIX}main-{self.head[:12]}")
        os.makedirs(os.path.dirname(unrec_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", unrec_wt, self.head)
        _age_path(unrec_wt, 600)
        with panel_cmd._track_lock(self.r, "room-unrec", "", self.repo):
            code, dry_lk, _, err = self.run_gc("--dry-run", "--panels")
            self.assertEqual(code, 0, err)
            self.assertNotIn(unrec_wt, {x["path"] for x in dry_lk["removed"]}, "dry-run must also respect held track lock")
            code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(unrec_wt), "unrecorded worktree under held panel track lock must survive")

        # 3. Non-retired member in a room with NO stream and NO presence still protects its workspace.
        store.join_member(
            self.r, "room-streamless", "v-np", role="verifier", workspace=unrec_wt, harness="claude", model="m",
        )
        self.r.delete(store.k_presence("room-streamless", "v-np"))
        self.r.delete(store.k_stream("room-streamless"))
        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(unrec_wt), "streamless room member must still protect its workspace")
        self.r.hset(store.k_member("room-streamless", "v-np"), "state", "retired")

        # 4. Corrupt panel_state fails closed and protects its worktree.
        self.r.hset(
            store.k_meta("room-corrupt"),
            store.panel_state_field("t1"),
            json.dumps({"expected_lenses": "not-a-list", "head_sha": self.head, "sha_wts": {self.head: unrec_wt}}),
        )
        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(unrec_wt), "corrupt panel_state must mark scan incomplete and protect worktree")
        self.r.delete(store.k_meta("room-corrupt"))

        # 5. Live cache lock (LOCK_SH) protects a cache even under --force offline, and deep templates are discovered.
        deep_cache = os.path.join(self.cache, "a", "b", "c", "d", "deep-repo-1111111111")
        locked_cache = os.path.join(self.cache, "cargo", "locked-repo-2222222222")
        old_ts = time.time() - 20 * 86400
        for d in (deep_cache, locked_cache):
            os.makedirs(d, exist_ok=True)
            st = os.path.join(d, build_cache.STAMP_FILE)
            with open(st, "wb"):
                pass
            os.utime(st, (old_ts, old_ts))
        fds = build_cache.acquire_cache_locks([locked_cache], root=self.cache)
        try:
            code, data, _, err = self.run_gc("--caches", "--all-caches", "--force", redis_obj="FAIL")
            self.assertEqual(code, 0, err)
            self.assertTrue(os.path.isdir(locked_cache), "cache held by LOCK_SH must survive even --force offline")
            self.assertFalse(os.path.lexists(deep_cache), "deep nested cache template must be discovered and pruned")
        finally:
            build_cache.release_cache_locks(fds)

        # 6. Transient git failure during repo_identity marks scan incomplete and skips cache deletion.
        stale_cache = os.path.join(self.cache, "cargo", "git-err-3333333333")
        os.makedirs(stale_cache, exist_ok=True)
        st = os.path.join(stale_cache, build_cache.STAMP_FILE)
        with open(st, "wb"):
            pass
        os.utime(st, (old_ts, old_ts))
        store.join_member(self.r, "room-giterr", "w1", role="worker", workspace=self.repo, harness="claude", model="m")
        with mock.patch.object(gc.panel, "hardened_git", side_effect=OSError("git spawn failed")):
            code, data, _, err = self.run_gc("--caches", "--all-caches")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(stale_cache), "transient git error must fail closed instead of substituting hash")

    def test_gc_external_locks_survive_cargo_clean_and_roll_quarantine_and_uppercase_head_sha(self):
        # 1. Matching-name unreachable detached commit exercises _commit_is_referenced and survives non-force gc.
        tmp_wt = os.path.join(self.tmp, "make-detached")
        _git(self.repo, "worktree", "add", "-q", "--detach", tmp_wt, self.head)
        with open(os.path.join(tmp_wt, "unreferenced.txt"), "w", encoding="utf-8") as handle:
            handle.write("unreachable\n")
        _git(tmp_wt, "add", "unreferenced.txt")
        _git(tmp_wt, "commit", "-q", "-m", "unreachable commit")
        unreach_sha = _git(tmp_wt, "rev-parse", "HEAD")
        _git(self.repo, "worktree", "remove", "--force", tmp_wt)
        unreach_wt = os.path.join(self.state, "room-unreach", f"{panel_cmd.WORKTREE_PREFIX}main-{unreach_sha[:12]}")
        os.makedirs(os.path.dirname(unreach_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", unreach_wt, unreach_sha)
        _age_path(unreach_wt, 600)
        code, _, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(unreach_wt), "matching-name unreachable detached commit must survive non-force gc")

        # 2. Local worktree lock pins a checkout across offline --force gc even with no Redis link.
        pinned_wt = os.path.join(self.state, "room-pinned", f"{panel_cmd.WORKTREE_PREFIX}main-{self.head[:12]}")
        os.makedirs(os.path.dirname(pinned_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", pinned_wt, self.head)
        _age_path(pinned_wt, 600)
        wt_fd = build_cache.lock_panel_worktree(pinned_wt, self.state)
        self.assertIsNotNone(wt_fd)
        try:
            code, _, _, err = self.run_gc("--panels", "--force", redis_obj="FAIL")
            self.assertEqual(code, 0, err)
            self.assertTrue(os.path.isdir(pinned_wt), "locally locked panel worktree must survive offline --force gc")
        finally:
            build_cache.release_cache_locks([wt_fd])

        # 3. External cache lock survives wiping the target directory (like `cargo clean`).
        clean_target = os.path.join(self.cache, "cargo", "cleaned-repo-4444444444")
        os.makedirs(clean_target, exist_ok=True)
        st = os.path.join(clean_target, build_cache.STAMP_FILE)
        with open(st, "wb"):
            pass
        old_ts = time.time() - 20 * 86400
        os.utime(st, (old_ts, old_ts))
        fds = build_cache.acquire_cache_locks([clean_target], root=self.cache)
        try:
            gc.shutil.rmtree(clean_target)
            os.makedirs(clean_target, exist_ok=True)
            with open(st, "wb"):
                pass
            os.utime(st, (old_ts, old_ts))
            code, _, _, err = self.run_gc("--caches", "--all-caches", "--force", redis_obj="FAIL")
            self.assertEqual(code, 0, err)
            self.assertTrue(os.path.isdir(clean_target), "external cache lock must survive wiping target contents")
        finally:
            build_cache.release_cache_locks(fds)

        # 3b. Nested child cache lock protects stamped parent AND still prunes unused nested sibling inside parent.
        parent_cache = os.path.join(self.cache, "nested-parent")
        child_cache = os.path.join(parent_cache, "mod", "live-repo-5555555555")
        nested_sibling = os.path.join(parent_cache, "unused-nested")
        sibling_cache = os.path.join(self.cache, "unused-sibling", "old-repo-6666666666")
        for d in (parent_cache, child_cache, nested_sibling, sibling_cache):
            os.makedirs(d, exist_ok=True)
            st = os.path.join(d, build_cache.STAMP_FILE)
            with open(st, "wb"):
                pass
            os.utime(st, (old_ts, old_ts))
        nested_fds = build_cache.acquire_cache_locks([child_cache], root=self.cache)
        try:
            code, _, _, err = self.run_gc("--caches", "--all-caches", "--force", redis_obj="FAIL")
            self.assertEqual(code, 0, err)
            self.assertTrue(os.path.isdir(child_cache), "nested live cache must protect its stamped parent")
            self.assertFalse(os.path.lexists(nested_sibling), "unused nested sibling inside locked parent must be pruned")
            self.assertFalse(os.path.lexists(sibling_cache), "unrelated sibling cache must still be pruned")
        finally:
            build_cache.release_cache_locks(nested_fds)

        # 3c. Recently-stamped parent protects older nested cache inside it (do not descend into recent caches).
        recent_parent = os.path.join(self.cache, "recent-parent")
        old_nested = os.path.join(recent_parent, "old-inner")
        os.makedirs(old_nested, exist_ok=True)
        with open(os.path.join(recent_parent, build_cache.STAMP_FILE), "wb"):
            pass
        old_inner_stamp = os.path.join(old_nested, build_cache.STAMP_FILE)
        with open(old_inner_stamp, "wb"):
            pass
        os.utime(old_inner_stamp, (old_ts, old_ts))
        code, _, _, err = self.run_gc("--caches", "--max-age", "7", "--force", redis_obj="FAIL")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(old_nested), "old nested dir inside a recently used cache must survive")

        # 3d. Stamped parent with an active Redis nested cache still reclaims unused stale sibling under --all-caches.
        _, slug = build_cache.repo_identity(self.repo)
        with open(self.cfg_path, "w", encoding="utf-8") as handle:
            handle.write(
                f"build_cache:\n  enabled: true\n  dir: {self.cache}\n  max_age_days: 7\n"
                "  env:\n"
                "    UV_CACHE_DIR: '{cache_dir}/snap-parent/{repo_slug}'\n"
            )
        snap_parent = os.path.join(self.cache, "snap-parent")
        snap_live = os.path.join(snap_parent, slug)
        snap_old = os.path.join(snap_parent, "unused-old-sibling")
        for d in (snap_parent, snap_live, snap_old):
            os.makedirs(d, exist_ok=True)
            st = os.path.join(d, build_cache.STAMP_FILE)
            with open(st, "wb"):
                pass
            os.utime(st, (old_ts, old_ts))
        store.join_member(self.r, "room-snap-sib", "w-live", role="worker", workspace=self.repo, harness="claude", model="m")
        code, _, _, err = self.run_gc("--caches", "--all-caches")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(snap_live), "active nested Redis cache must survive")
        self.assertFalse(os.path.lexists(snap_old), "unused stale sibling under Redis-active parent must be pruned")

        # 4. Quarantine .pruning-panel-wt-* dir prevents `gc --logs` from wiping room directory.
        quar_room = os.path.join(self.state, "room-quarantine")
        quar_dir = os.path.join(quar_room, ".pruning-panel-wt-main-123456789abc")
        os.makedirs(quar_dir, exist_ok=True)
        with open(os.path.join(quar_dir, "draft.txt"), "w", encoding="utf-8") as handle:
            handle.write("keep\n")
        _age_path(quar_dir, 20 * 86400)
        _age_path(quar_room, 20 * 86400)
        code, _, _, err = self.run_gc("--logs", "--max-age", "0")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(quar_dir), "quarantine dir must protect room from gc --logs")

        # 4b. Unexpired .pruning-quarantine entry protects room; expired entry is purged and room deleted.
        q_room_live = os.path.join(self.state, "room-q-live")
        q_live_entry = os.path.join(q_room_live, panel_cmd.QUARANTINE_DIRNAME, f"{int(time.time())}-live")
        os.makedirs(q_live_entry, exist_ok=True)
        _age_path(q_live_entry, 20 * 86400)
        _age_path(os.path.dirname(q_live_entry), 20 * 86400)
        _age_path(q_room_live, 20 * 86400)
        q_room_exp = os.path.join(self.state, "room-q-exp")
        q_exp_entry = os.path.join(
            q_room_exp, panel_cmd.QUARANTINE_DIRNAME,
            f"{int(time.time()) - panel_cmd.QUARANTINE_TTL_SECS - 60}-old",
        )
        os.makedirs(q_exp_entry, exist_ok=True)
        _age_path(q_exp_entry, 20 * 86400)
        _age_path(os.path.dirname(q_exp_entry), 20 * 86400)
        _age_path(q_room_exp, 20 * 86400)
        code, _, _, err = self.run_gc("--logs", "--max-age", "0")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(q_live_entry), "unexpired quarantine entry must protect room from gc --logs")
        self.assertFalse(os.path.lexists(q_room_exp), "expired-only quarantine room must be deleted by gc --logs")

        # 5. Uppercase head_sha protects lowercase sha_wts key, and list-valued sha_wts fails closed.
        upper_wt = os.path.join(self.state, "room-upper", f"{panel_cmd.WORKTREE_PREFIX}t1-{self.head[:12]}")
        os.makedirs(os.path.dirname(upper_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", upper_wt, self.head)
        _age_path(upper_wt, 600)
        self.r.hset(
            store.k_meta("room-upper"),
            store.panel_state_field("t1"),
            json.dumps({
                "expected_lenses": ["executor"], "base_sha": self.head, "head_sha": self.head.upper(),
                "repo_root": self.repo, "sha_wts": {self.head.lower(): upper_wt},
            }),
        )
        code, _, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(upper_wt), "uppercase head_sha must protect lowercase sha_wts entry")

        self.r.hset(
            store.k_meta("room-upper"),
            store.panel_state_field("t1"),
            json.dumps({
                "expected_lenses": ["executor"], "base_sha": self.head, "head_sha": self.head,
                "repo_root": self.repo, "sha_wts": [upper_wt],
            }),
        )
        code, _, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(upper_wt), "list-valued sha_wts must fail closed")


        # Missing/null sha_wts also fails closed.
        self.r.hset(
            store.k_meta("room-upper"),
            store.panel_state_field("t1"),
            json.dumps({
                "expected_lenses": ["executor"], "base_sha": self.head, "head_sha": self.head,
                "repo_root": self.repo, "sha_wts": None,
            }),
        )
        code, _, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertTrue(os.path.isdir(upper_wt), "null sha_wts must fail closed")

    def test_gc_purges_expired_quarantine_sibling_sweeps_and_dead_streamless_ghost_members(self):
        # 1. Default `gc --panels` purges expired .pruning-quarantine entries across rooms while keeping unexpired ones.
        exp_dir = os.path.join(
            self.state, "room-q-default", panel_cmd.QUARANTINE_DIRNAME,
            f"{int(time.time()) - panel_cmd.QUARANTINE_TTL_SECS - 120}-exp",
        )
        live_dir = os.path.join(
            self.state, "room-q-default", panel_cmd.QUARANTINE_DIRNAME,
            f"{int(time.time())}-fresh",
        )
        for d in (exp_dir, live_dir):
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "blob.bin"), "wb") as handle:
                handle.write(b"x" * 1024)

        code, dry, _, err = self.run_gc("--dry-run", "--panels")
        self.assertEqual(code, 0, err)
        self.assertIn(exp_dir, {x["path"] for x in dry["removed"]})
        self.assertTrue(os.path.isdir(exp_dir), "dry-run must not delete quarantine")

        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.lexists(exp_dir), "expired quarantine entry must be purged by default gc --panels")
        self.assertTrue(os.path.isdir(live_dir), "unexpired quarantine entry must survive gc --panels")

        # 2. _quarantine_backup_dir sweeps expired quarantine in sibling rooms.
        sib_exp = os.path.join(
            self.state, "room-sib", panel_cmd.QUARANTINE_DIRNAME,
            f"{int(time.time()) - panel_cmd.QUARANTINE_TTL_SECS - 120}-sib",
        )
        os.makedirs(sib_exp, exist_ok=True)
        bak_src = os.path.join(self.state, "room-cur", ".pruning-bak-test")
        os.makedirs(bak_src, exist_ok=True)
        panel_cmd._quarantine_backup_dir(bak_src, os.path.join(self.state, "room-cur"), "n1")
        self.assertFalse(os.path.lexists(sib_exp), "sibling room expired quarantine must be swept")

        # 3. Post-archive ghost member hash (no stream, no meta, no joined, old state_at, dead PID) does NOT block gc
        #    and gets cleared from Redis; freshly joined streamless member still protects its worktree.
        ghost_wt = os.path.join(self.state, "room-ghost", f"{panel_cmd.WORKTREE_PREFIX}t1-{self.head[:12]}")
        os.makedirs(os.path.dirname(ghost_wt), exist_ok=True)
        _git(self.repo, "worktree", "add", "-q", "--detach", ghost_wt, self.head)
        _age_path(ghost_wt, 600)
        self.r.hset(
            store.k_member("room-ghost", "v-ghost"),
            mapping={
                "state": "waiting",
                "state_at": "2026-12-01T00:00:00+00:00",
                "workspace": ghost_wt,
            },
        )
        code, data, _, err = self.run_gc("--panels")
        self.assertEqual(code, 0, err)
        self.assertFalse(os.path.lexists(ghost_wt), "dead ghost member must not block panel worktree gc")
        self.assertEqual(self.r.exists(store.k_member("room-ghost", "v-ghost")), 0, "dead ghost key must be cleared")

    def test_auto_gc_spawns_once_per_interval_and_respects_guards(self):
        spawned = []

        def fake_popen(cmd, **kwargs):
            spawned.append((cmd, kwargs))
            return mock.MagicMock()

        base_now = 2_000_000_000.0
        with mock.patch.object(gc.subprocess, "Popen", side_effect=fake_popen):
            # 1. Missing stamp -> spawns once and creates stamp.
            ok = gc.maybe_spawn_auto_gc(
                url="redis://127.0.0.1:6379/0", state_root=self.state, now=base_now, allow_in_test=True,
            )
            self.assertTrue(ok)
            self.assertEqual(len(spawned), 1)
            cmd, kwargs = spawned[0]
            self.assertEqual(cmd[-4:], ["gc", "--panels", "--caches", "--logs"])
            self.assertEqual(kwargs["env"][gc.AUTO_GC_ENV_GUARD], "1")
            self.assertTrue(kwargs["start_new_session"])

            # 2. Within 24h -> skipped without spawning.
            ok2 = gc.maybe_spawn_auto_gc(
                state_root=self.state, now=base_now + 3600, allow_in_test=True,
            )
            self.assertFalse(ok2)
            self.assertEqual(len(spawned), 1)

            # 3. After 24h -> spawns again.
            ok3 = gc.maybe_spawn_auto_gc(
                state_root=self.state, now=base_now + gc.AUTO_GC_INTERVAL_SECS + 1, allow_in_test=True,
            )
            self.assertTrue(ok3)
            self.assertEqual(len(spawned), 2)

            # 4. Env opt-out and recursion guard prevent spawning even when overdue.
            with mock.patch.dict(os.environ, {"THEBEES_AUTO_GC": "0"}):
                self.assertFalse(
                    gc.maybe_spawn_auto_gc(
                        state_root=self.state, now=base_now + 3 * gc.AUTO_GC_INTERVAL_SECS, allow_in_test=True,
                    )
                )
            with mock.patch.dict(os.environ, {gc.AUTO_GC_ENV_GUARD: "1"}):
                self.assertFalse(
                    gc.maybe_spawn_auto_gc(
                        state_root=self.state, now=base_now + 3 * gc.AUTO_GC_INTERVAL_SECS, allow_in_test=True,
                    )
                )
            self.assertEqual(len(spawned), 2)


if __name__ == "__main__":
    unittest.main()
