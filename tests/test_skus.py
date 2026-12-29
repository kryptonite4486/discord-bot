"""bot/utils/skus.json: the store listing matches the tiers and Discord's limits."""

from __future__ import annotations

import copy
import re
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot.utils import skus  # noqa: E402
from bot.utils.tiers import FULL, MID  # noqa: E402


PRODUCTION = 1554267047918047252
TESTING = 1587522132349554690


def _manifest() -> dict:
    return copy.deepcopy(skus.load_manifest())


class ManifestTests(unittest.TestCase):
    def test_manifest_is_consistent(self) -> None:
        self.assertEqual(skus.validate(skus.load_manifest()), [])

    def test_lookups(self) -> None:
        for app_id in (PRODUCTION, TESTING):
            for tier in ("mid", "full"):
                sku_id = skus.sku_id_for(tier, app_id)
                self.assertTrue(sku_id)
                self.assertEqual(skus.tier_for_sku(sku_id), tier)
                self.assertEqual(skus.tier_for_sku(int(sku_id)), tier)
            self.assertIsNone(skus.sku_id_for("free", app_id))
        self.assertNotEqual(skus.sku_id_for("mid", PRODUCTION), skus.sku_id_for("mid", TESTING))
        self.assertIsNone(skus.tier_for_sku("1"))

    def test_unknown_app_sells_nothing(self) -> None:
        for app_id in (42, None):
            self.assertIsNone(skus.sku_id_for("mid", app_id))
            client = SimpleNamespace(
                application_id=app_id, settings=SimpleNamespace(billing_enabled=True)
            )
            self.assertIsNone(skus.subscribe_view(client, (MID, FULL)))

    def test_site_prices_match(self) -> None:
        html = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
        prices = {s["tier"]: s["price_usd"] for s in skus.load_manifest()["skus"]}
        for policy in (MID, FULL):
            found = re.search(rf'<h3>{policy.name}</h3>\s*<p class="price">\$([\d.]+)', html)
            self.assertIsNotNone(found, policy.name)
            self.assertEqual(float(found.group(1)), prices[policy.key], policy.name)


class ValidationTests(unittest.TestCase):
    def test_benefit_promising_wrong_limit(self) -> None:
        m = _manifest()
        m["skus"][0]["benefits"][0]["limits"]["ocr_images_per_week"] = MID.ocr_images_per_week + 1
        self.assertTrue(any("ocr_images_per_week" in p for p in skus.validate(m)))

    def test_benefit_promising_missing_feature(self) -> None:
        m = _manifest()
        mid = next(s for s in m["skus"] if s["tier"] == "mid")
        mid["benefits"][0]["features"] = ["multi_channel_reports"]
        self.assertTrue(any("multi_channel_reports" in p for p in skus.validate(m)))

    def test_discord_limits(self) -> None:
        m = _manifest()
        m["skus"][0]["description"] = "x" * 161
        m["skus"][1]["benefits"] *= 2
        problems = skus.validate(m)
        self.assertTrue(any("description is 161" in p for p in problems))
        self.assertTrue(any("benefits (has 12)" in p for p in problems))

    def test_apps(self) -> None:
        m = _manifest()
        production, testing = m["apps"][str(PRODUCTION)], m["apps"][str(TESTING)]
        testing["sku_ids"]["mid"] = production["sku_ids"]["mid"]
        del testing["sku_ids"]["full"]
        production["group_id"] = "group"
        problems = skus.validate(m)
        self.assertTrue(any("used twice" in p for p in problems))
        self.assertTrue(any("Testing: sku_ids needs exactly" in p for p in problems))
        self.assertTrue(any("snowflake" in p for p in problems))
        self.assertIn("no apps listed", skus.validate({**m, "apps": {}}))

    def test_names_and_tiers(self) -> None:
        m = _manifest()
        m["skus"][0]["name"] = "Premium Alliance"
        del m["skus"][1]
        problems = skus.validate(m)
        self.assertTrue(any("tier name" in p for p in problems))
        self.assertTrue(any("'full' needs exactly one" in p for p in problems))


if __name__ == "__main__":
    unittest.main()
