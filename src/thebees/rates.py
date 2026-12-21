"""API list prices per million tokens, for comparing models and for seats that report tokens but no cost.

A subscription does not bill these prices, but they track how fast each model uses up a plan."""
import re
from typing import NamedTuple

AS_OF = "2026-12-18"
# Share of fresh input, cached input and output in a long-lived worker's tokens, from 42 turns of a real one
# (74.4M fresh, 7692M cached, 17.9M output).
AGENT_MIX = (0.0096, 0.9881, 0.0023)
EFFORT = re.compile(r"-(minimal|low|medium|high|xhigh|max)$")


class Rate(NamedTuple):
    input: float
    cached: float
    output: float


RATES = {
    "gpt-6.3-astra": Rate(8, 0.40, 40),
    "gpt-6.2-astra": Rate(8, 0.40, 40),
    "gpt-6.2-sol": Rate(2, 0.10, 10),
    "gpt-6-astra": Rate(10, 1.00, 50),
    "gpt-6.1-sol": Rate(2, 0.10, 10),
    "gpt-6.1-terra": Rate(1, 0.05, 5),
    "gpt-6-luna": Rate(0.10, 0.01, 0.50),
    "claude-fable-5-2": Rate(8, 0.20, 40),
    "claude-opus-5-6": Rate(4, 0.20, 20),
    "claude-opus-5-5": Rate(4, 0.20, 20),
    "claude-sonnet-5-6": Rate(2, 0.10, 10),
    "claude-sonnet-5-5": Rate(2, 0.10, 10),
    "claude-haiku-5-5": Rate(0.50, 0.05, 2.50),  # over 100k prompt tokens, where a long-lived worker sits; a fifth of this below
    "gemini-4-carbon": Rate(4, 0.20, 20),
    "gemini-4-neon": Rate(3, 0.15, 15),
    "gemini-4-hydrogen": Rate(1.50, 0.075, 7.50),
    "gemini-helium": Rate(1.50, 0.075, 7.50),
    "gemini-4-argon": Rate(4, 0.20, 20),
    "global.amazon.ergo-1.0": Rate(1.0, 0.03, 3.0),
}


def parse(entries):
    """The config's `rates`: {model: {input, cached, output}} in USD per million tokens."""
    if not isinstance(entries, dict):
        raise SystemExit("thebees config: rates must map a model to {input, cached, output}")
    found = {}
    for model, entry in entries.items():
        try:
            rate = Rate(*(float(entry[field]) for field in Rate._fields))
        except (KeyError, TypeError, ValueError):
            rate = None
        if rate is None or any(isinstance(entry[f], bool) for f in Rate._fields) or not all(0 <= p < float("inf") for p in rate):
            raise SystemExit(f"thebees config: rates.{model} needs numeric input, cached and output, got {entry!r}")
        found[str(model)] = rate
    return found


def lookup(model, overrides=()):
    """The rate of a model id, without its provider prefix or effort suffix, or None."""
    table = {**RATES, **dict(overrides)}
    bare = (model or "").rsplit("/", 1)[-1]
    for name in (model, bare, EFFORT.sub("", bare)):
        if name in table:
            return table[name]
    return None


def cost(rate, fresh, cached, output):
    return (fresh * rate.input + cached * rate.cached + output * rate.output) / 1_000_000


def agent_cost(rate, tokens=100_000_000):
    """What that many tokens cost in a long-lived worker, where nearly all input comes from the cache."""
    return cost(rate, *(tokens * share for share in AGENT_MIX))
