import sys
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from mlb_asset_contract_v1 import decode_logo_payload, validate_graphic_assets


def _png_bytes(size=(96, 96), color=(10, 90, 180, 255)):
    output = BytesIO()
    Image.new("RGBA", size, color).save(output, format="PNG")
    return output.getvalue()


class AssetContractTests(unittest.TestCase):
    def test_verified_image_produces_pass_receipt(self):
        image, receipt = decode_logo_payload(
            _png_bytes(), team_id=147, expected_abbr="NYY",
            source="espn_canonical", source_url="https://example.test/nyy.png",
            identity_verified=True, content_type="image/png",
        )
        self.assertIsNotNone(image)
        self.assertEqual(receipt["status"], "pass")
        self.assertEqual(receipt["width"], 96)
        self.assertEqual(len(receipt["payload_sha256"]), 64)

    def test_unverified_image_is_rejected(self):
        _, receipt = decode_logo_payload(
            _png_bytes(), team_id=147, expected_abbr="NYY",
            source="supabase_unverified", source_url="supabase:mlb_team_assets:147",
            identity_verified=False,
        )
        self.assertEqual(receipt["status"], "fail")
        self.assertIn("identity_not_verified", receipt["errors"])

    def test_game_preflight_catches_wrong_team_asset(self):
        game = {"gamePk": 123, "away_team_id": 147, "home_team_id": 111,
                "away_abbr": "NYY", "home_abbr": "BOS"}

        def receipts(team_id):
            return {"team_id": 111 if team_id == 147 else team_id, "status": "pass"}

        result = validate_graphic_assets(
            game, monitor="lineup", expected_abbrs={147: "NYY", 111: "BOS"},
            receipt_getter=receipts,
        )
        self.assertEqual(result["status"], "fail")
        self.assertIn("asset_team_id_mismatch", result["checks"][0]["errors"])

    def test_raw_schedule_shape_is_supported(self):
        game = {"gamePk": 456, "teams": {
            "away": {"team": {"id": 159, "name": "American League All-Stars"}},
            "home": {"team": {"id": 160, "name": "National League All-Stars"}},
        }}
        result = validate_graphic_assets(
            [game], monitor="schedule", expected_abbrs={159: "AL", 160: "NL"},
            receipt_getter=lambda team_id: {"team_id": team_id, "status": "pass"},
        )
        self.assertEqual(result["status"], "pass")
        self.assertEqual(result["teams_checked"], 2)


if __name__ == "__main__":
    unittest.main()
