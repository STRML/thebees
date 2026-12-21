"""Model prices: lookup, config overrides and the `thebees rates` table."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from thebees import cli, rates
from thebees import config as thebees_config

CONFIG = """
seats:
  claude: {kind: claude}
  codex: {kind: codex}
  gpu: {kind: cmd, local: true, probe: "http://127.0.0.1:1/health", launcher: [x]}
models:
  - {model: gpt-6.2-astra, index: 62, seats: [codex]}
  - {model: gpt-6.2-sol, index: 57, seats: [codex]}
  - {model: claude-sonnet-5-5, index: 55, seats: [claude]}
  - {model: house/secret-model, index: 56, seats: [claude]}
  - {model: gpu-box/deepseek-v4, index: 54, seats: [gpu]}
roles:
  worker: {min: 54, max: 58}
rates:
  claude-sonnet-5-5: {input: 3, cached: 0.3, output: 15}
"""


class LookupTests(unittest.TestCase):
    def test_a_provider_prefix_and_an_effort_suffix_do_not_hide_the_model(self):
        sonnet = rates.RATES["claude-sonnet-5-5"]
        for model in ("claude-sonnet-5-5", "some-provider/claude-sonnet-5-5", "claude-sonnet-5-5-high"):
            self.assertEqual(rates.lookup(model), sonnet, model)
        for model in (None, "", "sonnet", "gpt-6.2", "claude-sonnet-5", "gpt-*-sol"):
            self.assertIsNone(rates.lookup(model), model)

    def test_an_override_wins_and_can_add_a_model(self):
        mine = rates.parse({"claude-sonnet-5-5": {"input": 1, "cached": 0.5, "output": 2}, "new": {"input": 0, "cached": 0, "output": 0}})
        self.assertEqual(rates.lookup("x/claude-sonnet-5-5-max", mine).output, 2)
        self.assertEqual(rates.lookup("new", mine), rates.Rate(0, 0, 0))

    def test_bad_overrides_name_the_model(self):
        good = {"input": 1, "cached": 1, "output": 1}
        for bad in ({}, 3, None, {**good, "output": "x"}, {**good, "input": -1}, {**good, "cached": float("nan")}, {**good, "cached": float("inf")}, {**good, "input": True}):
            with self.assertRaisesRegex(SystemExit, "rates.m "):
                rates.parse({"m": bad})
        with self.assertRaisesRegex(SystemExit, "rates must map"):
            rates.parse([1])

    def test_cost_prices_each_kind_of_token(self):
        self.assertAlmostEqual(rates.cost(rates.Rate(8, 0.4, 40), 1_000_000, 10_000_000, 100_000), 8 + 4 + 4)

    def test_gpt_6_3_astra_rate_is_known(self):
        self.assertEqual(rates.lookup("gpt-6.3-astra"), rates.Rate(8, 0.40, 40))

    def test_gemini_helium_rate_is_known(self):
        expected = rates.Rate(1.50, 0.075, 7.50)
        for model in ("gemini-helium", "gemini-helium-high", "gemini-helium-xhigh", "agy/gemini-helium-medium"):
            self.assertEqual(rates.lookup(model), expected, model)

    def test_claude_5_6_rates_are_known(self):
        opus = rates.Rate(4, 0.20, 20)
        sonnet = rates.Rate(2, 0.10, 10)
        for model in ("claude-opus-5-6", "claude-opus-5-6-high", "anthropic/claude-opus-5-6-medium"):
            self.assertEqual(rates.lookup(model), opus, model)
        for model in ("claude-sonnet-5-6", "claude-sonnet-5-6-high", "anthropic/claude-sonnet-5-6-medium"):
            self.assertEqual(rates.lookup(model), sonnet, model)

    def test_the_agent_mix_adds_up(self):
        self.assertAlmostEqual(sum(rates.AGENT_MIX), 1.0)


class RatesCommandTests(unittest.TestCase):
    def run_rates(self, *argv, config=CONFIG):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "config.yaml")
            with open(path, "w") as f:
                f.write(config)
            out = io.StringIO()
            with mock.patch.dict(os.environ, {"THEBEES_CONFIG": path, "THEBEES_RATINGS": os.path.join(folder, "none.json")}), contextlib.redirect_stdout(out):
                self.assertEqual(cli.main([*argv]), 0)
        return out.getvalue()

    def test_a_role_lists_its_band_cheapest_first_with_unknown_prices_last(self):
        rows = [line.split("\t") for line in self.run_rates("rates", "--role", "worker").splitlines()[3:]]
        self.assertEqual(
            [row[0] for row in rows], ["gpu-box/deepseek-v4", "gpt-6.2-sol", "claude-sonnet-5-5", "house/secret-model"],
        )
        self.assertEqual(rows[0][8], "local")
        self.assertEqual(rows[2][5:8], ["3", "0.3", "15"])
        self.assertEqual(rows[3][5:9], ["?", "?", "?", "?"])

    def test_without_a_role_every_known_model_is_listed_once(self):
        listed = [row["model"] for row in json.loads(self.run_rates("--json", "rates"))["rates"]]
        self.assertEqual(len(listed), len(set(listed)))
        self.assertLessEqual(set(rates.RATES), set(listed))

    def test_a_star_model_is_listed_even_without_a_catalog(self):
        config = CONFIG.replace("gpt-6.2-sol", "gpt-*-sol")
        with mock.patch.dict(os.environ, {"CODEX_HOME": "/nonexistent"}):
            self.assertIn("gpt-*-sol\t-\t57\t-\t-\t?", self.run_rates("rates", "--role", "worker", config=config))

    def test_odd_model_entries_are_listed_rather_than_crash(self):
        config = """
seats: {claude: {kind: claude}}
models:
  - {model: gpt-6.2-sol, index: 57, seats: []}
  - {model: claude-opus-5-5, index: 59}
  - {model: claude-sonnet-5-5, seats: [claude]}
  - {model: gpt-6.2-astra, index: 62, seats: [missing]}
roles: {worker: {min: 1}, open: {min: 0, max: 99}}
"""
        rows = {row["model"]: row for row in json.loads(self.run_rates("--json", "rates", config=config))["rates"]}
        self.assertEqual((rows["gpt-6.2-sol"]["local"], rows["gpt-6.2-sol"]["input"]), (False, 2))
        self.assertEqual(rows["claude-opus-5-5"]["seats"], [])
        self.assertIsNone(rows["claude-sonnet-5-5"]["index"])
        self.assertIn("gpt-6.2-astra", self.run_rates("rates", "--role", "open", config=config))
        with self.assertRaisesRegex(SystemExit, "roles.worker needs numeric min and max"):
            self.run_rates("rates", "--role", "worker", config=config)

    def test_an_unknown_role_is_a_clear_error(self):
        with self.assertRaisesRegex(SystemExit, "no band for role 'nope'"):
            self.run_rates("rates", "--role", "nope")

    def test_config_without_rates_loads(self):
        self.assertEqual(thebees_config.load("/nonexistent.yaml")["rates"], {})


if __name__ == "__main__":
    unittest.main()
