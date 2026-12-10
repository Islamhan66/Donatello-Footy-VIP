import os
import tempfile
import unittest
from unittest.mock import patch

test_directory = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = os.path.join(test_directory.name, "vip.sqlite3")

import app as service
import scouting


class ServiceTest(unittest.TestCase):
    def setUp(self):
        with service.database() as db:
            for table in ("invoices", "members", "matches", "deliveries", "vip_messages",
                          "preferences", "predictions"):
                db.execute(f"DELETE FROM {table}")
        self.environment = patch.dict(os.environ, {
            "TELEGRAM_WEBHOOK_SECRET": "test-hook", "JOB_TOKEN": "test-job",
            "BOT_USERNAME": "donatello_footy_bot", "FREE_CHAT_ID": "-123456",
            "OWNER_CHAT_ID": "89", "VIP_STARS_PRICE": "350", "STARS_CHECKOUT_ENABLED": "1",
            "BOT_TIMEZONE": "Europe/Istanbul",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.telegram = patch.object(service, "telegram", side_effect=self.send).start()
        self.addCleanup(patch.stopall)
        self.client = service.app.test_client()
        self.sent_messages = 0
        self.match = {
            "match_id": 7, "kickoff_unix": service.now() + 600, "home_name": "Home",
            "away_name": "Away", "league_name": "League", "math_projections": {},
            "best_options": [{"key": "over_25", "labels": {"tr": "2,5 üst"}, "prob": .66}],
        }

    def send(self, method, **values):
        if method == "sendMessage":
            self.sent_messages += 1
            return {"message_id": self.sent_messages}
        return True

    def telegram_update(self, **update):
        return self.client.post("/telegram", json=update,
                                headers={"X-Telegram-Bot-Api-Secret-Token": "test-hook"})

    def command(self, **content):
        return self.telegram_update(message={"chat": {"type": "private", "id": 10}, **content})

    def job(self, name):
        return self.client.post(f"/jobs/{name}", headers={"X-Job-Token": "test-job"})

    def test_payment_renewal_and_cleanup(self):
        self.assertEqual(self.client.post("/jobs/expire").status_code, 401)
        self.command(text="/start vip")
        invoice = self.telegram.call_args.kwargs
        self.assertEqual(invoice["prices"][0]["amount"], 350)
        data = {"invoice_payload": invoice["payload"], "currency": "XTR", "total_amount": 350}
        self.telegram_update(pre_checkout_query={"id": "q", "from": {"id": 11}, **data})
        self.assertFalse(self.telegram.call_args.kwargs["ok"])
        self.telegram_update(pre_checkout_query={"id": "q", "from": {"id": 10}, **data})
        self.assertTrue(self.telegram.call_args.kwargs["ok"])
        payment = {**data, "telegram_payment_charge_id": "receipt"}
        self.command(successful_payment=payment)
        original = self.telegram.call_count
        self.command(successful_payment=payment)
        self.assertEqual(self.telegram.call_count, original)
        with service.database() as db:
            expiry = db.execute("SELECT expires_at FROM members").fetchone()[0]
        self.assertAlmostEqual(expiry, service.now() + 86400, delta=2)
        with patch.object(service, "source_matches", return_value=[self.match]), patch.object(
            service, "grounded_context", return_value="Context"
        ):
            self.assertEqual(self.job("matches").json, {"prepared": 1, "vip_messages": 1})
            self.assertEqual(self.job("matches").json, {"prepared": 0, "vip_messages": 0})
        self.command(text="/start match_7")
        self.assertIn("Context", self.telegram.call_args.kwargs["text"])
        with service.database() as db:
            db.execute("UPDATE members SET expires_at = ?", (service.now() - 1,))
        self.assertEqual(self.job("expire").json["messages_removed"], 2)
        self.assertEqual(self.job("expire").json["renewal_notices"], 0)
        self.command(text="/start match_7")
        self.assertNotIn("Context", self.telegram.call_args.kwargs["text"])

    def test_report_uses_director_token(self):
        self.assertTrue(self.job("report").json["sent"])
        self.assertEqual(self.telegram.call_args.kwargs["token_env"], "DIRECTOR_BOT_TOKEN")

    def test_settlement_handles_missing_stats_and_abandonment(self):
        data = {"status": "complete", "homeGoalCount": 2, "awayGoalCount": 1}
        self.assertEqual(scouting.settle_pick("over_25", data), "won")
        self.assertEqual(scouting.settle_pick("away_win", data), "lost")
        self.assertIsNone(scouting.settle_pick("corners_over_95", data))
        self.assertEqual(scouting.settle_pick("away_win", {"status": "cancelled"}), "void")


if __name__ == "__main__":
    unittest.main()
