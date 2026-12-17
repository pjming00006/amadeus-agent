"""Per-turn LLM cost (host/lib/tracing/turn_cost.py): one provider-neutral step, prices from data."""

import datetime
import json
import pathlib
import re
import shutil
import tempfile
import unittest
from unittest import mock

from support import ROOT

from tracing import tracing, turn_cost  # after support: it puts host/lib on sys.path

HOST = ROOT / "host"
T = datetime.datetime(2026, 12, 16, 3, 0, tzinfo=datetime.timezone.utc)  # a weekday, DeepSeek peak
OFFPEAK = datetime.datetime(2026, 12, 19, 3, 0, tzinfo=datetime.timezone.utc)  # Saturday
USAGE = {"input_tokens": 1_500_000, "output_tokens": 100_000, "cache_read_input_tokens": 1_000_000,
         "cache_creation_input_tokens": None}


class FakeRoot(unittest.TestCase):
    """A host/ with one new provider directory and price data, no other code."""

    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "providers/newprov").mkdir(parents=True)
        (self.root / "providers/newprov/provider.sh").write_text("# a new provider\n")
        (self.root / "gateway").mkdir()
        self.prices({"new-model-1": {"cost_per_mtok": [2.0, 10.0], "cost_per_mtok_cache_hit": 0.5,
                                     "source": "https://example.com/pricing", "read": "2026-12-17"}})

    def prices(self, models):
        (self.root / "gateway/model_prices.json").write_text(json.dumps({"models": models}))

    def hook(self, text):
        (self.root / "providers/newprov/cost.py").write_text(text)

    def cost(self, model="new-model-1", usage=USAGE, provider="newprov", reported=None, t=T):
        return turn_cost.cost(provider, model, usage, t, reported, root=self.root)


class NewProviderTest(FakeRoot):
    def test_priced_from_data_without_a_hook(self):
        # 500K uncached * $2 + 1M cached * $0.5 + 100K out * $10 = $2.50
        self.assertEqual(self.cost(), {"total_cost_usd": 2.5, "cost_kind": "subscription_equivalent",
                                       "cost_status": "priced"})

    def test_turn_event_prices_it_with_no_shared_code_edit(self):
        with mock.patch.object(turn_cost, "ROOT", self.root):
            e = tracing.turn_event("t_0123456789abcdef", "telegram", "newprov", "ok",
                                   {"model": "new-model-1", "usage": USAGE}, t=T)
        self.assertEqual((e["model"], e["total_cost_usd"], e["cost_kind"], e["cost_status"]),
                         ("new-model-1", 2.5, "subscription_equivalent", "priced"))

    def test_turn_event_prices_the_turns_own_tokens(self):
        own = {"input_tokens": 1000, "output_tokens": 10, "cache_read_input_tokens": 0}
        with mock.patch.object(turn_cost, "ROOT", self.root):
            e = tracing.turn_event(None, "telegram", "newprov", "ok",
                                   {"model": "new-model-1", "usage": USAGE, "cost_usage": own}, t=T)
            self.assertEqual(e["usage"]["input_tokens"], 1_500_000, "usage stays as reported")
            self.assertEqual((e["total_cost_usd"], e["cost_usage"]),
                             (0.0021, dict(own, cache_creation_input_tokens=None)))
            e = tracing.turn_event(None, "telegram", "newprov", "ok",
                                   {"model": "new-model-1", "usage": USAGE, "cost_usage": None}, t=T)
            self.assertEqual((e["total_cost_usd"], e["cost_status"], e["cost_usage"]), (None, "no_usage", None))
            e = tracing.turn_event(None, "telegram", "newprov", "ok", {"model": "new-model-1", "usage": USAGE}, t=T)
            self.assertNotIn("cost_usage", e)

    def test_hook_declares_the_kind_and_token_meaning(self):
        self.hook('COST_KIND = "billed_estimate"\nINPUT_INCLUDES_CACHE_READS = False\n')
        # input excludes the cache reads: 1.5M uncached * $2 + 1M * $0.5 + 100K * $10 = $4.50
        self.assertEqual(self.cost(), {"total_cost_usd": 4.5, "cost_kind": "billed_estimate", "cost_status": "priced"})

    def test_hook_price_wins_and_can_defer_to_data(self):
        self.hook('def price(model, tokens, t):\n'
                  '    return tokens["input"] / 1e6 if model == "own-model" else None\n')
        self.assertEqual(self.cost("own-model")["total_cost_usd"], 1.5)
        self.assertEqual(self.cost()["total_cost_usd"], 2.5)

    def test_gateway_alias_is_a_billed_estimate(self):
        (self.root / "gateway/models.json").write_text(json.dumps({"aliases": {"gw-alias": {
            "backend": "x", "model": "m", "key": "k_key", "cost_per_mtok": [1.0, 2.0]}}}))
        self.assertEqual(self.cost("gw-alias"), {"total_cost_usd": 1.7, "cost_kind": "billed_estimate",
                                                 "cost_status": "priced"})

    def test_reasons_when_there_is_no_cost(self):
        self.assertEqual(self.cost("CLI-managed")["cost_status"], "unknown_model")
        self.assertEqual(self.cost(None)["cost_status"], "unknown_model")
        self.assertEqual(self.cost("other-model"), {"total_cost_usd": None, "cost_kind": None,
                                                    "cost_status": "unpriced_model"})
        self.assertEqual(self.cost(usage={"input_tokens": None})["cost_status"], "no_usage")
        (self.root / "providers/cost.py").write_text("COST_KIND = 'billed_estimate'\n")
        self.assertIsNone(turn_cost.hook("../providers", self.root), "no hook outside providers/<name>/")

    def test_broken_hook_or_data_never_raises(self):
        self.hook("def price(model, tokens, t):\n    raise RuntimeError('boom')\n")
        self.assertEqual(self.cost()["cost_status"], "price_error")
        self.hook("this is not python(\n")
        self.assertEqual(self.cost()["cost_status"], "price_error")
        (self.root / "providers/newprov/cost.py").unlink()
        (self.root / "gateway/model_prices.json").write_text("{not json")
        self.assertEqual(self.cost()["cost_status"], "unpriced_model")
        self.prices({"new-model-1": {"cost_per_mtok": ["x", 1]}})
        self.assertEqual(self.cost()["cost_status"], "price_error")

    def test_reported_cost_is_kept(self):
        self.assertEqual(self.cost(reported=0.42), {"total_cost_usd": 0.42, "cost_kind": "reported",
                                                    "cost_status": "reported"})


class ProviderHooksTest(unittest.TestCase):
    """The bundled providers' hooks (host/providers/*/cost.py) on the real price data."""

    def test_codex_turn_is_a_subscription_equivalent(self):
        out = turn_cost.cost("codex", "gpt-6.2-sol", USAGE, T)
        self.assertEqual(out["cost_kind"], "subscription_equivalent")
        self.assertEqual(out["total_cost_usd"], 2.1)  # 500K * $2 + 1M * $0.10 + 100K * $10
        self.assertEqual(turn_cost.cost("codex", "CLI-managed", USAGE, T),
                         {"total_cost_usd": None, "cost_kind": "subscription_equivalent",
                          "cost_status": "unknown_model"})

    def test_deepseek_uses_its_own_price(self):
        usage_mod = turn_cost.hook("deepseek")._usage
        for t in (T, OFFPEAK):
            with self.subTest(t=t):
                out = turn_cost.cost("deepseek", "deepseek-flash", USAGE, t)
                want, _ = usage_mod.price("deepseek-flash", t, 1_500_000, 100_000, 1_000_000)
                self.assertEqual(out, {"total_cost_usd": round(want, 8), "cost_kind": "billed_estimate",
                                       "cost_status": "priced"})
        self.assertLess(turn_cost.cost("deepseek", "deepseek-flash", USAGE, OFFPEAK)["total_cost_usd"],
                        turn_cost.cost("deepseek", "deepseek-flash", USAGE, T)["total_cost_usd"])

    def test_claude_reports_its_own(self):
        self.assertEqual(turn_cost.cost("claude", "any-model", USAGE, T, 0.05)["cost_kind"], "reported")
        self.assertIs(turn_cost.hook("claude").INPUT_INCLUDES_CACHE_READS, False)


class PriceDataTest(unittest.TestCase):
    """Prices live in data with a source and a read date; the gateway's rates and these stay in step."""

    def setUp(self):
        self.prices = json.loads((HOST / "gateway/model_prices.json").read_text())["models"]
        self.aliases = json.loads((HOST / "gateway/models.json").read_text())["aliases"]

    def assert_rate(self, v):
        self.assertTrue(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0, v)

    def test_every_price_has_a_source_and_read_date(self):
        for model, entry in self.prices.items():
            with self.subTest(model=model):
                self.assertRegex(entry["source"], r"^https://")
                datetime.date.fromisoformat(entry["read"])
                self.assertEqual(len(entry["cost_per_mtok"]), 2)
                for v in entry["cost_per_mtok"] + [entry.get("cost_per_mtok_cache_hit", 0)]:
                    self.assert_rate(v)
                self.assertLessEqual(set(entry), {"cost_per_mtok", "cost_per_mtok_cache_hit", "discount_schedule",
                                                  "source", "read"})
        for alias, spec in self.aliases.items():
            if any(spec["cost_per_mtok"]):
                with self.subTest(alias=alias):
                    self.assertRegex(spec["price_source"], r"^https://")
                    datetime.date.fromisoformat(spec["price_read"])

    def test_gateway_models_have_the_same_rates(self):
        for alias, spec in self.aliases.items():
            entry = self.prices.get(spec["model"])
            if entry is None:
                continue
            with self.subTest(alias=alias):
                self.assertEqual(spec["cost_per_mtok"], entry["cost_per_mtok"])
                if "cost_per_mtok_cache_hit" in spec:
                    self.assertEqual(spec["cost_per_mtok_cache_hit"], entry.get("cost_per_mtok_cache_hit"))
        self.assertFalse(set(self.prices) & set(self.aliases), "a model id is priced in one file only")

    def test_shared_code_names_no_provider_or_model(self):
        text = (HOST / "lib/tracing/turn_cost.py").read_text().lower()
        names = [p.parent.name for p in (HOST / "providers").glob("*/provider.sh")]
        for word in names + list(self.prices) + list(self.aliases):
            self.assertIsNone(re.search(rf"\b{re.escape(word.lower())}\b", text), word)


if __name__ == "__main__":
    unittest.main()
