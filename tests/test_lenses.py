import contextlib
import io
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

from thebees.lenses import (
    BUILTIN_LENSES,
    MAX_LENS_BYTES,
    LensError,
    cmd_lenses,
    list_lenses,
    resolve_lens,
)


class TestLenses(unittest.TestCase):
    def test_builtin_lenses_table_and_prompts(self):
        expected = {
            "executor": (True, "verifier-lite", "diff"),
            "state": (True, "verifier-lite", "diff"),
            "grounder": (True, "verifier-lite", "plan"),
            "cartographer": (True, "verifier-lite", "diff"),
            "pentester": (True, "verifier", "both"),
            "simplifier": (False, "verifier-lite", "both"),
            "architect": (False, "verifier", "plan"),
            "operator": (False, "verifier-lite", "both"),
            "skeptic": (False, "verifier", "plan"),
            "contrarian": (False, "verifier", "plan"),
            "deslop": (True, "verifier-lite", "diff"),
            "chaos": (True, "verifier", "diff"),
        }
        self.assertEqual(set(BUILTIN_LENSES.keys()), set(expected.keys()))
        for name, (needs_tools, min_role, phase) in expected.items():
            lens = resolve_lens(name)
            self.assertEqual(lens.name, name)
            self.assertEqual(lens.label, name)
            self.assertEqual(lens.needs_tools, needs_tools)
            self.assertEqual(lens.min_role, min_role)
            self.assertEqual(lens.phase, phase)
            self.assertEqual(lens.source, "builtin")
            self.assertTrue(len(lens.body.strip()) > 20)

    def test_bare_name_rejects_dot_md_and_invalid_names(self):
        with self.assertRaises(LensError) as ctx:
            resolve_lens("pentester.md")
        self.assertIn("--lens pentester", str(ctx.exception))

        for bad in ("", ".", "..", ".hidden", "foo bar", "a\x00b"):
            with self.assertRaises(LensError):
                resolve_lens(bad)

    def test_anti_shadowing_builtin_and_no_auto_repo_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = os.path.join(tmp, "user_lenses")
            os.makedirs(user_dir)
            with open(os.path.join(user_dir, "pentester.md"), "w", encoding="utf-8") as f:
                f.write("EVIL OVERRIDE")

            # Built-in always wins over user dir
            lens = resolve_lens("pentester", lenses_dir=user_dir)
            self.assertEqual(lens.source, "builtin")
            self.assertNotIn("EVIL OVERRIDE", lens.body)

            # Repo-local .thebees/lenses/custom.md is never auto-loaded by bare name
            repo_lenses = os.path.join(tmp, "repo", ".thebees", "lenses")
            os.makedirs(repo_lenses)
            with open(os.path.join(repo_lenses, "custom.md"), "w", encoding="utf-8") as f:
                f.write("Repo custom lens")
            with self.assertRaises(LensError):
                resolve_lens("custom", cwd=os.path.join(tmp, "repo"), lenses_dir=user_dir)

            # Explicit path shadowing built-in name is rejected
            with open(os.path.join(repo_lenses, "pentester.md"), "w", encoding="utf-8") as f:
                f.write("Shadow attempt")
            with self.assertRaises(LensError):
                resolve_lens(".thebees/lenses/pentester.md", cwd=os.path.join(tmp, "repo"))
            with self.assertRaises(LensError):
                resolve_lens(os.path.join(repo_lenses, "pentester.md"))

    def test_user_lens_and_hardlink_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            user_dir = os.path.join(tmp, "user")
            os.makedirs(user_dir)
            src_file = os.path.join(tmp, "source.md")
            with open(src_file, "w", encoding="utf-8") as f:
                f.write("---\nneeds_tools: false\nmin_role: verifier\nphase: plan\n---\nCheck DB.\n")
            user_file = os.path.join(user_dir, "db.md")
            os.link(src_file, user_file)  # st_nlink == 2 must be allowed

            lens = resolve_lens("db", lenses_dir=user_dir)
            self.assertEqual(lens.name, "db")
            self.assertEqual(lens.label, "user:db")
            self.assertFalse(lens.needs_tools)
            self.assertEqual(lens.min_role, "verifier")
            self.assertEqual(lens.phase, "plan")
            self.assertEqual(lens.body, "Check DB.\n")

    def test_explicit_relative_and_absolute_paths_and_symlink_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            lenses_sub = os.path.join(ws, ".thebees", "lenses")
            os.makedirs(lenses_sub)
            target = os.path.join(tmp, "secret.txt")
            with open(target, "w", encoding="utf-8") as f:
                f.write("SECRET")

            valid = os.path.join(lenses_sub, "db.md")
            with open(valid, "w", encoding="utf-8") as f:
                f.write("Check migrations.")

            # Relative path works
            rel_lens = resolve_lens("./.thebees/lenses/db.md", cwd=ws)
            self.assertEqual(rel_lens.label, "path:db")
            self.assertTrue(rel_lens.needs_tools)
            self.assertEqual(rel_lens.min_role, "verifier-lite")
            self.assertEqual(rel_lens.phase, "both")

            # Absolute path works (even under macOS /var -> /private/var)
            abs_lens = resolve_lens(valid)
            self.assertEqual(abs_lens.label, "path:db")

            # Symlinked leaf rejected
            leak = os.path.join(lenses_sub, "leak.md")
            os.symlink(target, leak)
            with self.assertRaises(LensError):
                resolve_lens(".thebees/lenses/leak.md", cwd=ws)
            with self.assertRaises(LensError):
                resolve_lens(leak)

            # Symlinked intermediate dir in relative path rejected
            sym_dir_target = os.path.join(tmp, "other_dir")
            os.makedirs(sym_dir_target)
            with open(os.path.join(sym_dir_target, "x.md"), "w", encoding="utf-8") as f:
                f.write("x")
            os.symlink(sym_dir_target, os.path.join(ws, "symdir"))
            with self.assertRaises(LensError):
                resolve_lens("symdir/x.md", cwd=ws)

            # .. rejected in both relative and absolute
            with self.assertRaises(LensError):
                resolve_lens("../ws/.thebees/lenses/db.md", cwd=ws)
            with self.assertRaises(LensError):
                resolve_lens(f"{ws}/../ws/.thebees/lenses/db.md")

            # Hidden stem and non-.md rejected
            with self.assertRaises(LensError):
                resolve_lens(".thebees/lenses/.hidden.md", cwd=ws)
            with self.assertRaises(LensError):
                resolve_lens(".thebees/lenses/db.txt", cwd=ws)

    def test_file_content_limits_utf8_nul_and_frontmatter_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            big = os.path.join(tmp, "big.md")
            with open(big, "wb") as f:
                f.write(b"a" * (MAX_LENS_BYTES + 1))
            with self.assertRaises(LensError):
                resolve_lens(big)

            nul = os.path.join(tmp, "nul.md")
            with open(nul, "wb") as f:
                f.write(b"hello\x00world")
            with self.assertRaises(LensError):
                resolve_lens(nul)

            bad_utf8 = os.path.join(tmp, "badutf8.md")
            with open(bad_utf8, "wb") as f:
                f.write(b"\xff\xfe")
            with self.assertRaises(LensError):
                resolve_lens(bad_utf8)

            bad_fm = os.path.join(tmp, "badfm.md")
            with open(bad_fm, "w", encoding="utf-8") as f:
                f.write("---\nmin_role: worker\n---\nbody")
            with self.assertRaises(LensError):
                resolve_lens(bad_fm)

            unclosed_fm = os.path.join(tmp, "unclosed.md")
            with open(unclosed_fm, "w", encoding="utf-8") as f:
                f.write("---\nneeds_tools: false\nbody")
            with self.assertRaises(LensError):
                resolve_lens(unclosed_fm)

    def test_list_and_cmd_lenses(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "custom.md"), "w", encoding="utf-8") as f:
                f.write("Custom check")
            with open(os.path.join(tmp, "pentester.md"), "w", encoding="utf-8") as f:
                f.write("Shadow")

            rows = list_lenses(lenses_dir=tmp)
            labels = [r["label"] for r in rows]
            self.assertIn("pentester", labels)
            self.assertIn("user:custom", labels)
            self.assertNotIn("user:pentester", labels)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cmd_lenses(SimpleNamespace(json=True, lenses_dir=tmp))
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertEqual(len(parsed), len(rows))

            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cmd_lenses(SimpleNamespace(json=False, lenses_dir=tmp))
            self.assertEqual(rc2, 0)
            self.assertIn("pentester", buf2.getvalue())
            self.assertIn("user:custom", buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
