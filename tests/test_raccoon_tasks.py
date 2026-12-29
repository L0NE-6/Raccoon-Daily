import sys
import unittest
from datetime import datetime, timedelta, timezone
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


class RaccoonTaskTests(unittest.TestCase):
    def account(self):
        return {"note": "主号", "token": "tok-1", "refresh": ""}

    def test_summarize_task_center(self):
        data = {
            "new_user_task_states": [
                {"key": "register_pack", "status": "completed"},
                {"key": "desktop_login", "status": "completed"},
                {"key": "mobile_login", "status": "unfinished"},
            ],
            "invitee_task_states": [
                {"key": "active_7d", "status": "in_progress"},
                {"key": "first_payment", "status": "unfinished"},
            ],
            "invite": {"invite_code": "INV-CODE", "granted_points": 0},
        }
        text, pending = rc.summarize_task_center(data)
        self.assertIn("积分任务 2/5", text)
        self.assertIn("待完成", text)
        self.assertIn("mobile_login", text)
        self.assertIn("active_7d", text)
        self.assertIn("邀请码 INV-CODE", text)
        self.assertEqual(3, len(pending))

    def test_winter_event_consent_makeup_and_reward_claim(self):
        today = rc.beijing_today()
        start = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=2)).strftime("%Y-%m-%d")
        end = (datetime.strptime(today, "%Y-%m-%d") + timedelta(days=4)).strftime("%Y-%m-%d")
        missed = [(datetime.strptime(today, "%Y-%m-%d") - timedelta(days=2)).strftime("%Y-%m-%d"),
                  (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")]
        calls = []

        def fake_community(method, path, token, body=None, timeout=20):
            calls.append((method, path, body))
            if path == rc.WINTER_CONSENT_PATH and method == "GET":
                return FakeResponse({"biz_code": "success", "data": {"accepted": False}})
            if path == rc.WINTER_CONSENT_PATH and method == "POST":
                return FakeResponse({"biz_code": "success", "data": {"accepted": True}})
            if path == rc.WINTER_CALENDAR_PATH:
                return FakeResponse({
                    "biz_code": "success",
                    "data": {
                        "activity_status": "active",
                        "cycles": [{
                            "cycle_index": 1,
                            "cycle_start": start,
                            "cycle_end": end,
                            "consecutive_days": 0,
                            "makeup_used": 0,
                            "makeup_limit": 2,
                            "days": [
                                {"date": missed[0], "status": "missed"},
                                {"date": missed[1], "status": "missed"},
                                {"date": today, "status": "today"},
                            ],
                        }],
                    },
                })
            if path == rc.WINTER_MAKEUP_PATH and method == "POST":
                return FakeResponse({
                    "biz_code": "success",
                    "data": {"activity_code": rc.WINTER_ACTIVITY, "target_date": body["target_date"], "result": "SUCCESS"},
                })
            if path == rc.WINTER_REWARDS_PATH:
                return FakeResponse({
                    "biz_code": "success",
                    "data": [
                        {"id": 34, "days": 3, "prize_name": "10 元会员优惠券", "available": True, "claimed": False},
                        {"id": 35, "days": 7, "prize_name": "坚果 ×40", "available": False, "claimed": False},
                    ],
                })
            if path == rc.WINTER_REWARD_CLAIM_PATH % 34 and method == "POST":
                return FakeResponse({"biz_code": "success", "data": {"reward_order_id": 1}})
            if path == rc.WINTER_ASSETS_PATH:
                return FakeResponse({"biz_code": "success", "data": {"draw_count": 1, "nut_balance": 88, "total_checkin_days": 3}})
            if path == rc.WINTER_LOTTERY_DRAW_PATH and method == "POST":
                return FakeResponse({"biz_code": "success", "data": {"prize_name": "坚果 ×8"}})
            raise AssertionError("unexpected %s %s" % (method, path))

        with mock.patch.object(rc, "community_request", side_effect=fake_community):
            summary = rc.run_winter_event("tok-1")
        self.assertTrue(summary["consent"])
        self.assertEqual(missed, summary["makeup"])
        self.assertEqual(["10 元会员优惠券"], summary["rewards_claimed"])
        self.assertEqual([], summary["errors"])
        self.assertTrue(any(c[0] == "POST" and c[1] == rc.WINTER_MAKEUP_PATH for c in calls))
        self.assertTrue(any(c[1] == rc.WINTER_REWARD_CLAIM_PATH % 34 for c in calls))
        self.assertEqual(1, summary["draw_count"])
        self.assertEqual(["坚果 ×8"], summary["lottery"])
        draw_calls = [c for c in calls if c[1] == rc.WINTER_LOTTERY_DRAW_PATH]
        self.assertEqual(1, len(draw_calls))
        self.assertTrue(draw_calls[0][2].get("request_id"))

    def test_do_checkin_runs_task_center_active_chat_and_winter(self):
        calls = []

        def fake_call(account, fn):
            return fn(account)

        task_data = {
            "new_user_task_states": [{"key": "register_pack", "status": "completed"}],
            "invitee_task_states": [{"key": "active_7d", "status": "in_progress"}],
            "invite": {"invite_code": "INV-CODE"},
        }
        with mock.patch.object(rc, "QUERY_ONLY", False), \
                mock.patch.object(rc, "ONBOARDING", False), \
                mock.patch.object(rc, "TASK_CENTER", True), \
                mock.patch.object(rc, "WINTER_EVENT", True), \
                mock.patch.object(rc, "ACTIVE_CHAT", True), \
                mock.patch.object(rc, "trigger_daily", return_value={"daily_point_claim": None}), \
                mock.patch.object(rc, "call_with_auth", side_effect=fake_call), \
                mock.patch.object(rc, "visit_page", side_effect=lambda *_: calls.append("visit")), \
                mock.patch.object(rc, "account_balance", return_value={"available_points": 300}), \
                mock.patch.object(rc, "bill_items", return_value=[]), \
                mock.patch.object(rc, "checkin_result", return_value={"ok": True, "message": "available", "retry_at": None}), \
                mock.patch.object(rc, "fetch_task_center", return_value=task_data), \
                mock.patch.object(rc, "send_active_chat", side_effect=lambda *_: calls.append("chat") or True), \
                mock.patch.object(rc, "run_winter_event", return_value={
                    "consent": True, "checked_days": 2, "makeup": ["2026-12-17"],
                    "rewards_claimed": ["10 元会员优惠券"], "errors": [],
                }), \
                mock.patch.object(rc, "log"):
            ok, message = rc.do_checkin(self.account())
        self.assertTrue(ok)
        self.assertIn("积分任务 1/2", message)
        self.assertIn("活跃对话已发送", message)
        self.assertIn("21天打卡：已打卡 2 天", message)
        self.assertIn("补签 2026-12-17", message)
        self.assertIn("打卡奖励 10 元会员优惠券", message)
        self.assertIn("chat", calls)


if __name__ == "__main__":
    unittest.main()
