import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import raccoon_daily as rc  # noqa: E402


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


def claimable():
    return {"enabled": True, "status": "claimable", "points": 300,
            "business_date_timestamp": 1798473600000}


def claimed():
    return {"enabled": True, "status": "claimed", "points": 300,
            "business_date_timestamp": 1798473600000}


class DailyPointClaimParseTests(unittest.TestCase):
    def test_setting_info_parses_daily_point_claim(self):
        payload = {"code": 0, "data": {
            "daily_point_claim": {"enabled": True, "status": "claimable",
                                  "points": 300,
                                  "business_date_timestamp": 1798473600000},
            "point_grant_popups": [],
        }}
        with mock.patch.object(rc, "request", return_value=FakeResponse(payload)):
            info = rc.trigger_daily("token", {"office_identity": ""})
        self.assertEqual(claimable(), info["daily_point_claim"])
        self.assertEqual([], info["popups"])

    def test_missing_or_invalid_daily_point_claim_defaults_disabled(self):
        self.assertEqual(
            {"enabled": False, "status": "", "points": 0,
             "business_date_timestamp": None},
            rc.parse_daily_point_claim({}))
        parsed = rc.parse_daily_point_claim({"daily_point_claim": {
            "enabled": "true", "status": None, "points": True,
            "business_date_timestamp": "bad"}})
        self.assertFalse(parsed["enabled"])
        self.assertEqual("", parsed["status"])
        self.assertEqual(0, parsed["points"])
        self.assertIsNone(parsed["business_date_timestamp"])

    def test_prepare_daily_claim_posts_empty_body(self):
        payload = {"code": 0, "data": {
            "claim_token": "ct-1", "business_date": "2026-12-29",
            "points": 300, "registered_at": "2026-12-29T17:47:09+08:00"}}
        with mock.patch.object(rc, "request",
                               return_value=FakeResponse(payload)) as req:
            data = rc.prepare_daily_claim("token", {"office_identity": ""})
        self.assertEqual("ct-1", data["claim_token"])
        self.assertEqual("POST", req.call_args[0][0])
        self.assertTrue(req.call_args[0][1].endswith(
            "/api/web/points/v2/daily-claim/prepare"))
        self.assertEqual({}, req.call_args.kwargs["body"])

    def test_prepare_daily_claim_raises_on_missing_token(self):
        payload = {"code": 0, "data": {"points": 300}}
        with mock.patch.object(rc, "request",
                               return_value=FakeResponse(payload)):
            with self.assertRaisesRegex(RuntimeError, "claim_token"):
                rc.prepare_daily_claim("token", {"office_identity": ""})


class DailyPointClaimFlowTests(unittest.TestCase):
    def account(self):
        return {"token": "token", "refresh": "refresh", "note": "test",
                "office_identity": ""}

    def test_claimable_runs_browser_claim(self):
        browser_result = {"ok": True, "status": "claimed", "code": 0,
                          "granted_points": 300, "message": "浏览器领取成功"}
        with mock.patch.object(rc, "BROWSER_CLAIM", True), \
                mock.patch.object(rc, "claim_daily_with_browser",
                                  return_value=browser_result) as browser:
            ok, message, result = rc.handle_daily_point_claim(
                self.account(), claimable())
        self.assertTrue(ok)
        self.assertEqual("claimed", result["status"])
        self.assertEqual("浏览器领取成功", message)
        browser.assert_called_once()

    def test_claimed_skips_browser_claim(self):
        with mock.patch.object(rc, "BROWSER_CLAIM", True), \
                mock.patch.object(rc, "claim_daily_with_browser") as browser:
            ok, message, result = rc.handle_daily_point_claim(
                self.account(), claimed())
        self.assertTrue(ok)
        browser.assert_not_called()
        self.assertIn("已领", message)
        self.assertEqual("already_claimed", result["status"])

    def test_disabled_or_other_status_skips_browser(self):
        with mock.patch.object(rc, "claim_daily_with_browser") as browser:
            self.assertIsNone(rc.handle_daily_point_claim(
                self.account(), {"enabled": False, "status": "claimable"}))
            ok, message, result = rc.handle_daily_point_claim(
                self.account(), {"enabled": True, "status": "not_started"})
            self.assertFalse(ok)
            self.assertEqual("not_started", result["status"])
            self.assertIn("not_started", message)
            self.assertIsNone(rc.handle_daily_point_claim(
                self.account(), {"enabled": True, "status": ""}))
        browser.assert_not_called()

    def test_no_browser_claim_flag_skips_browser(self):
        with mock.patch.object(rc, "BROWSER_CLAIM", False), \
                mock.patch.object(rc, "claim_daily_with_browser") as browser:
            ok, message, result = rc.handle_daily_point_claim(
                self.account(), claimable())
        self.assertFalse(ok)
        self.assertEqual("skipped", result["status"])
        self.assertIn("--no-browser-claim", message)
        browser.assert_not_called()

    def test_missing_playwright_degrades_without_crash(self):
        with mock.patch.object(
                rc, "load_sync_playwright",
                side_effect=ImportError("No module named 'playwright'")):
            result = rc.claim_daily_with_browser(
                "token", {"office_identity": ""}, timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual("unavailable", result["status"])
        self.assertIn("playwright", result["message"])


class DailyClaimErrorTests(unittest.TestCase):
    def account(self):
        return {"token": "token", "refresh": "", "note": "test",
                "office_identity": ""}

    def test_1000204_is_already_claimed(self):
        outcome = rc.interpret_daily_claim_response(1000204)
        self.assertTrue(outcome["ok"])
        self.assertEqual("already_claimed", outcome["status"])
        self.assertIn("已领", outcome["message"])

    def test_1000201_is_captcha_invalid(self):
        outcome = rc.interpret_daily_claim_response(
            1000201, {"status": None}, "POINTS_DAILY_CLAIM_CAPTCHA_INVALID",
            "captcha_invalid")
        self.assertFalse(outcome["ok"])
        self.assertEqual("captcha_invalid", outcome["status"])
        self.assertIn("1000201", outcome["message"])

    def test_1000205_is_processing(self):
        outcome = rc.interpret_daily_claim_response(1000205)
        self.assertFalse(outcome["ok"])
        self.assertEqual("processing", outcome["status"])

    def test_1000207_is_expired(self):
        outcome = rc.interpret_daily_claim_response(1000207)
        self.assertFalse(outcome["ok"])
        self.assertEqual("expired", outcome["status"])

    def test_claim_success_requires_claimed_status_or_points(self):
        ok_outcome = rc.interpret_daily_claim_response(
            0, {"status": "claimed", "granted_points": 300})
        self.assertTrue(ok_outcome["ok"])
        self.assertEqual(300, ok_outcome["granted_points"])
        bad = rc.interpret_daily_claim_response(
            0, {"status": "pending"})
        self.assertFalse(bad["ok"])

    def test_browser_1000201_result_propagates(self):
        browser_result = {"ok": False, "status": "captcha_invalid",
                          "code": 1000201,
                          "message": "阿里云滑块验证未通过（1000201），请稍后重试或手动领取"}
        with mock.patch.object(rc, "BROWSER_CLAIM", True), \
                mock.patch.object(rc, "claim_daily_with_browser",
                                  return_value=browser_result):
            ok, message, result = rc.handle_daily_point_claim(
                self.account(), claimable())
        self.assertFalse(ok)
        self.assertEqual("captcha_invalid", result["status"])
        self.assertIn("1000201", message)

    def test_browser_1000204_result_is_ok(self):
        browser_result = {"ok": True, "status": "already_claimed",
                          "code": 1000204, "granted_points": 0,
                          "message": "今日每日积分已领"}
        with mock.patch.object(rc, "BROWSER_CLAIM", True), \
                mock.patch.object(rc, "claim_daily_with_browser",
                                  return_value=browser_result):
            ok, message, result = rc.handle_daily_point_claim(
                self.account(), claimable())
        self.assertTrue(ok)
        self.assertEqual("already_claimed", result["status"])
        self.assertIn("已领", message)


class DailyClaimDoCheckinTests(unittest.TestCase):
    def account(self):
        return {"token": "token", "refresh": "", "note": "test",
                "office_identity": ""}

    def base_patches(self, account, settings):
        return [
            mock.patch.object(rc, "QUERY_ONLY", False),
            mock.patch.object(rc, "ONBOARDING", False),
            mock.patch.object(rc, "TASK_CENTER", False),
            mock.patch.object(rc, "WINTER_EVENT", False),
            mock.patch.object(rc, "BROWSER_CLAIM", True),
            mock.patch.object(rc, "call_with_auth",
                              side_effect=lambda _a, fn: fn(account)),
            mock.patch.object(rc, "visit_page"),
            mock.patch.object(rc, "account_balance",
                              return_value={"available_points": 100}),
            mock.patch.object(rc, "trigger_daily", return_value=settings),
            mock.patch.object(rc, "bill_items", return_value=[]),
            mock.patch.object(rc, "log"),
        ]

    def run_with(self, patches, fn):
        with ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            return fn()

    def test_claimable_calls_browser_and_marks_success(self):
        account = self.account()
        settings = {"daily_point_claim": claimable()}
        browser_result = {"ok": True, "status": "claimed", "code": 0,
                          "granted_points": 300, "message": "浏览器领取成功"}
        patches = self.base_patches(account, settings)
        with mock.patch.object(rc, "claim_daily_with_browser",
                               return_value=browser_result) as browser:
            ok, message = self.run_with(patches,
                                        lambda: rc.do_checkin(account))
        self.assertTrue(ok)
        browser.assert_called_once()
        self.assertIn("300", message)

    def test_claimed_status_does_not_call_browser(self):
        account = self.account()
        settings = {"daily_point_claim": claimed()}
        patches = self.base_patches(account, settings)
        with mock.patch.object(rc, "claim_daily_with_browser") as browser:
            ok, message = self.run_with(patches,
                                        lambda: rc.do_checkin(account))
        self.assertTrue(ok)
        browser.assert_not_called()
        self.assertIn("已领", message)

    def test_playwright_missing_does_not_crash_do_checkin(self):
        account = self.account()
        settings = {"daily_point_claim": claimable()}
        patches = self.base_patches(account, settings)
        patches.append(mock.patch.object(
            rc, "load_sync_playwright",
            side_effect=ImportError("no playwright")))
        ok, message = self.run_with(patches, lambda: rc.do_checkin(account))
        self.assertFalse(ok)
        self.assertIn("playwright", message)


if __name__ == "__main__":
    unittest.main()
