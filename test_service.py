import os
import tempfile
import unittest
import hashlib
import hmac
import json
from unittest.mock import patch

test_directory = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = os.path.join(test_directory.name, "vip.sqlite3")

import app as service
import calibration
import scouting
from combo_builder import build_target_coupons, select_top12_options
from data_fetcher import FootyStatsFetcher
from matchup_analyzer import MatchupAnalyzer


class ServiceTest(unittest.TestCase):
    def setUp(self):
        with service.database() as db:
            for table in ("invoices", "crypto_invoices", "crypto_invoice_links", "members",
                          "matches", "deliveries", "vip_messages",
                          "preferences", "predictions", "match_material"):
                db.execute(f"DELETE FROM {table}")
        self.environment = patch.dict(os.environ, {
            "TELEGRAM_WEBHOOK_SECRET": "test-hook", "JOB_TOKEN": "test-job",
            "BOT_USERNAME": "donatello_footy_bot", "FREE_CHAT_ID": "-123456",
            "OWNER_CHAT_ID": "89", "VIP_STARS_PRICE": "350", "STARS_CHECKOUT_ENABLED": "1",
            "BOT_TIMEZONE": "Europe/Istanbul", "AUTOMATION_ENABLED": "1",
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

    def callback(self, action, last_text="AI Futbol VIP (24 Saat)"):
        return self.telegram_update(callback_query={
            "id": "menu_button", "data": action, "from": {"id": 10},
            "message": {"message_id": 4, "chat": {"type": "private", "id": 10}, "text": last_text},
        })

    def job(self, name):
        return self.client.post(f"/jobs/{name}", headers={"X-Job-Token": "test-job"})

    def test_payment_renewal_and_cleanup(self):
        self.assertEqual(self.client.post("/jobs/expire").status_code, 401)
        self.command(text="/start vip")
        self.assertEqual(self.telegram.call_args.args, ("sendMessage",))
        self.assertEqual(self.telegram.call_args.kwargs["parse_mode"], "HTML")
        menu = self.telegram.call_args.kwargs["reply_markup"]["inline_keyboard"]
        self.assertEqual([button["callback_data"] for button in menu[-1]],
                         ["vip:lang:tr", "vip:lang:ru", "vip:lang:en"])
        self.callback("vip:lang:ru")
        self.assertEqual(self.telegram.call_args.args, ("editMessageText",))
        self.assertEqual(self.telegram.call_args.kwargs["message_id"], 4)
        self.assertIn("Футбол VIP", self.telegram.call_args.kwargs["text"])
        self.callback("vip:stars")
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
            service, "grounded_context", return_value=({"tr": "Context", "ru": "Context"}, [])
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

    def test_free_pause_preserves_other_jobs(self):
        with patch.dict(os.environ, {"FREE_PUBLICATION_ENABLED": "0"}):
            for job in ("free", "poll"):
                self.assertEqual(self.job(job).json["status"], "waiting_for_free_group_format")
            self.assertTrue(self.job("report").json["sent"])

    def test_crypto_signed_payment_checks_amount_and_is_idempotent(self):
        with patch.dict(os.environ, {"CRYPTO_PAY_API_TOKEN": "test-crypto-key"}):
            with patch.object(service.crypto_pay, "create_invoice", return_value={
                "invoice_id": 101, "web_app_invoice_url": "https://app.cr.bot/checkout/example",
            }):
                response = self.client.post("/jobs/crypto-invoice", headers={"X-Job-Token": "test-job"},
                                            json={"user_id": 10})
            self.assertEqual(response.json["amount"], "5.00")
            with service.database() as db:
                payload = db.execute("SELECT payload FROM crypto_invoices").fetchone()["payload"]
            event = {"update_type": "invoice_paid", "payload": {
                "invoice_id": 101, "payload": payload, "status": "paid",
                "currency_type": "fiat", "fiat": "USD", "amount": "2.00",
            }}

            def webhook(valid=True):
                body = json.dumps(event).encode()
                key = hashlib.sha256(b"test-crypto-key").digest()
                signature = hmac.new(key, body, hashlib.sha256).hexdigest() if valid else "invalid"
                return self.client.post("/crypto/webhook", data=body, content_type="application/json",
                                        headers={"Crypto-Pay-API-Signature": signature})

            self.assertEqual(webhook(False).status_code, 401)
            self.assertFalse(webhook().json["credited"])
            event["payload"]["amount"] = "5"
            self.assertTrue(webhook().json["credited"])
            self.assertFalse(webhook().json["credited"])
            with service.database() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM members").fetchone()[0], 1)
                until = db.execute("SELECT expires_at FROM members WHERE user_id = 10").fetchone()[0]
            self.assertAlmostEqual(until, service.now() + service.DAY, delta=2)

    def test_free_formatted_pick_private_pick_and_final_score(self):
        base = 1796904000
        self.match["kickoff_unix"] = base + 1200
        with service.database() as db:
            db.execute("INSERT INTO members VALUES (?, ?)", (10, base + 86400))
        with patch.object(service, "now", return_value=base), patch.object(
            service, "source_matches", return_value=[self.match]
        ), patch.object(service, "grounded_context", return_value=({}, [])):
            self.assertTrue(self.job("free").json["published"])
            self.assertEqual(self.telegram.call_args.args, ("sendMessage",))
            self.assertEqual(self.telegram.call_args.kwargs["parse_mode"], "HTML")
            self.assertIn("📊 <b>Tahmin:</b>", self.telegram.call_args.kwargs["text"])
            self.assertEqual(self.job("matches").json["vip_messages"], 1)
        result = {"status": "complete", "home_name": "Home", "away_name": "Away",
                  "homeGoalCount": 2, "awayGoalCount": 1}
        with patch.object(service, "now", return_value=base + 6000), patch.object(
            scouting, "result_data", return_value={7: result}
        ):
            self.assertEqual(self.job("results").json, {"resolved": 2, "score_messages": 2})
            self.assertEqual(self.job("results").json, {"resolved": 0, "score_messages": 0})
            self.assertEqual(self.job("report").json, {"sent": True, "vip_summaries": 1})

    def test_sources_and_match_data_are_safe_telegram_html(self):
        match = {**self.match, "league_name": "Iran Persian Pro League", "home_name": "A & B", "country": "Iran"}
        match["best_options"][0]["odd"] = 1.66
        review = service.prepare_analysis(match, "en", (
            {"en": "Evidence <confirmed>."}, ["https://example.com/reference?q=a&b=2"],
        ))
        self.assertIn("🇮🇷 <b>Iran — Persian Pro League</b>", review)
        self.assertIn("<b>Odds:</b> 1.66", review)
        self.assertIn("A &amp; B", review)
        self.assertIn('Sources: <a href="https://example.com/reference?q=a&amp;b=2">1</a>', review)
        self.assertNotIn("Evidence <confirmed>", review)

    def test_settlement_handles_missing_stats_and_abandonment(self):
        data = {"status": "complete", "homeGoalCount": 2, "awayGoalCount": 1}
        self.assertEqual(scouting.settle_pick("over_25", data), "won")
        self.assertEqual(scouting.settle_pick("away_win", data), "lost")
        self.assertIsNone(scouting.settle_pick("corners_over_95", data))
        self.assertEqual(scouting.settle_pick("away_win", {"status": "cancelled"}), "void")

    def test_model_and_combo_from_footystats_fixture(self):
        fetcher = FootyStatsFetcher(api_key="test-only")
        history = []
        upcoming = []
        for pair, (strong, weak) in enumerate(((11, 12), (21, 22)), 1):
            for offset in range(16):
                home, away = (strong, weak) if offset % 2 else (weak, strong)
                home_wins = home == strong
                history.append({
                    "id": pair * 100 + offset, "competition_id": 1,
                    "date_unix": service.now() - (offset + 1) * 86400, "status": "complete",
                    "homeID": home, "awayID": away, "homeGoalCount": 3 if home_wins else 0,
                    "awayGoalCount": 0 if home_wins else 3, "team_a_xg": 2.5 if home_wins else .4,
                    "team_b_xg": .4 if home_wins else 2.5, "team_a_corners": 6,
                    "team_b_corners": 4, "team_a_yellow_cards": 2, "team_b_yellow_cards": 1,
                })
            upcoming.append({
                "id": pair, "competition_id": 1, "date_unix": service.now() + 3400 + 120 * pair,
                "homeID": strong, "awayID": weak, "home_name": f"Home-{strong}",
                "away_name": f"Away-{weak}", "odds_ft_1": 1.80, "odds_ft_x": 3.5, "odds_ft_2": 4.60,
                "odds_ft_over25": 1.65,
            })
        with patch.object(fetcher, "get_league_matches", return_value=history), patch.object(
            fetcher, "get_league_meta", return_value={"name": "Fixture League", "class_code": "A"}
        ):
            analyses = MatchupAnalyzer(fetcher).analyze_matches_batch(upcoming)
        self.assertEqual(len(analyses), 2)
        first = scouting.match_data(analyses[0])
        self.assertGreater(first["math_projections"]["lam_home"], 1)
        self.assertTrue(first["best_options"])
        coupon = build_target_coupons(select_top12_options(analyses), targets=(2.5,))[2.5]
        self.assertEqual(len(coupon.legs), 2)
        self.assertEqual({leg.primary.match_id for leg in coupon.legs}, {1, 2})

    def test_corner_tuning_uses_only_past_matches_and_two_folds(self):
        matches = [{"status": "complete", "date_unix": index + 1,
                    "team_a_corners": 5, "team_b_corners": 6 if index % 2 else 4}
                   for index in range(80)]

        def estimate(match, history, season, meta, window):
            self.assertTrue(all(previous["date_unix"] < match["date_unix"] for previous in history))
            if window == 5:
                return .8 if match["team_b_corners"] == 6 else .2
            return .5

        with patch.object(calibration, "probability", side_effect=estimate):
            evidence = calibration.audit_corners(matches, 1, {})
        self.assertGreaterEqual(evidence["matches"], 40)
        self.assertEqual(evidence["recommended_window"], 5)
        self.assertIsNone(calibration.audit_corners(matches[:12], 1, {})["recommended_window"])


if __name__ == "__main__":
    unittest.main()
