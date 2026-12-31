import os
import sys
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import raccoon_login as rl  # noqa: E402


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class IamQrCreateTests(unittest.TestCase):
    def test_create_qr_uses_iam_endpoint_and_keeps_server_code(self):
        response = FakeResponse({
            "code": "OK",
            "message": "success",
            "request_id": "reqiam-test",
            "data": {
                "qrcode_code": "qr-01a2c9d6-6db6-7f1a-9ad1-4b611b831ad5",
                "scan_path": "/login/mp",
                "expires_in": 300,
                "poll_interval": 2,
                "status": "pending",
            },
        })
        with mock.patch.object(rl, "request", return_value=response) as request:
            qr = rl.create_qr_code()

        self.assertEqual(
            "qr-01a2c9d6-6db6-7f1a-9ad1-4b611b831ad5", qr["qrcode_code"])
        self.assertEqual("/login/mp", qr["scan_path"])
        self.assertEqual(300, qr["expires_in"])
        self.assertEqual(2, qr["poll_interval"])

        args, kwargs = request.call_args
        self.assertEqual("POST", args[0])
        self.assertTrue(args[1].endswith("/api/iam/v1/auth/mp/qrcode"))
        self.assertEqual({}, kwargs["body"])
        self.assertEqual("application/json", kwargs["headers"]["Accept"])

    def test_create_qr_passes_product_code_when_configured(self):
        response = FakeResponse({
            "code": "OK",
            "data": {
                "qrcode_code": "qr-1",
                "scan_path": "/login/mp",
                "expires_in": 300,
                "poll_interval": 2,
            },
        })
        with mock.patch.dict(
                os.environ, {"RACCOON_QR_PRODUCT_CODE": "work"}, clear=False):
            with mock.patch.object(
                    rl, "request", return_value=response) as request:
                rl.create_qr_code()

        self.assertEqual(
            {"product_codes": ["work"]}, request.call_args.kwargs["body"])

    def test_create_qr_missing_endpoint_raises_unavailable(self):
        with mock.patch.object(
                rl, "request",
                return_value=FakeResponse({}, status_code=404)):
            with self.assertRaises(rl.QrEndpointUnavailable):
                rl.create_qr_code()

    def test_create_qr_business_error_is_reported(self):
        response = FakeResponse(
            {"code": "COMMON_INVALID_ARGUMENT", "message": "bad request"},
            status_code=400)
        with mock.patch.object(rl, "request", return_value=response):
            with self.assertRaises(RuntimeError) as caught:
                rl.create_qr_code()

        self.assertIn("bad request", str(caught.exception))


class QrUrlTests(unittest.TestCase):
    def test_build_qr_url_matches_official_format(self):
        url = rl.build_qr_url("/login/mp", "qr-abc")
        query = urllib.parse.urlencode({
            "code": "qr-abc",
            "appname": rl.QR_APP_NAME,
            "source": "platform",
        })
        self.assertEqual(
            "https://xiaohuanxiong.com/login/mp?" + query, url)
        self.assertIn("source=platform", url)
        self.assertIn("appname=", url)

    def test_build_qr_url_rejects_foreign_or_malformed_scan_path(self):
        cases = (
            "//evil.example/login",
            "http://evil.example/login",
            "/login mp",
            "/login#frag",
            "/login\\path",
            "/%2f%2fevil.example",
        )
        for scan_path in cases:
            with self.subTest(scan_path=scan_path):
                with self.assertRaises(ValueError):
                    rl.build_qr_url(scan_path, "qr-abc")


class IamQrPollTests(unittest.TestCase):
    def test_poll_qr_success_uses_iam_login_endpoint(self):
        response = FakeResponse({
            "code": "OK",
            "data": {
                "status": "success",
                "access_token": "IAM-ACCESS",
                "token_type": "bearer",
            },
        })
        with mock.patch.object(rl, "request", return_value=response) as request:
            state = rl.poll_qr("qr-1")

        self.assertEqual("success", state["status"])
        self.assertEqual("IAM-ACCESS", state["access"])
        self.assertEqual("", state["refresh"])
        args, kwargs = request.call_args
        self.assertEqual("POST", args[0])
        self.assertTrue(args[1].endswith("/api/iam/v1/auth/mp/qrcode/login"))
        self.assertEqual({"qrcode_code": "qr-1"}, kwargs["body"])

    def test_poll_qr_expired_response_marks_expired(self):
        response = FakeResponse(
            {"code": "AUTH_QRCODE_EXPIRED",
             "message": "mini-program QR code expired"},
            status_code=410)
        with mock.patch.object(rl, "request", return_value=response):
            state = rl.poll_qr("qr-old")

        self.assertEqual("expired", state["status"])

    def test_poll_qr_canceled_status_is_passed_through(self):
        response = FakeResponse({
            "code": "OK",
            "data": {"status": "canceled", "expires_in": 299,
                     "poll_interval": 2},
        })
        with mock.patch.object(rl, "request", return_value=response):
            state = rl.poll_qr("qr-1")

        self.assertEqual("canceled", state["status"])


class QrLoginFlowTests(unittest.TestCase):
    def test_qr_login_refreshes_expired_qr_and_returns_token(self):
        created = [
            {"qrcode_code": "qr-1", "scan_path": "/login/mp",
             "expires_in": 300, "poll_interval": 2},
            {"qrcode_code": "qr-2", "scan_path": "/login/mp",
             "expires_in": 300, "poll_interval": 2},
        ]
        states = [
            {"status": "expired"},
            {"status": "logging"},
            {"status": "success", "access": "IAM-ACCESS", "refresh": "",
             "office_identity": ""},
        ]
        with mock.patch.object(
                rl, "create_qr_code", side_effect=created), \
                mock.patch.object(rl, "poll_qr", side_effect=states), \
                mock.patch.object(rl, "show_qr", return_value=True), \
                mock.patch.object(rl, "cancel_qr") as cancel, \
                mock.patch.object(rl, "confirm_iam_session") as confirm, \
                mock.patch.object(rl.time, "sleep"):
            credentials = rl.qr_login()

        self.assertEqual("IAM-ACCESS", credentials["token"])
        self.assertEqual("", credentials["refresh_token"])
        cancel.assert_called_once_with("qr-1")
        confirm.assert_called_once_with("IAM-ACCESS")

    def test_qr_login_falls_back_to_legacy_when_endpoint_unavailable(self):
        with mock.patch.object(
                rl, "create_qr_code",
                side_effect=rl.QrEndpointUnavailable("HTTP 404")), \
                mock.patch.object(
                    rl, "_qr_login_legacy",
                    return_value={"token": "LEGACY", "refresh_token": "",
                                  "office_identity": ""}) as legacy:
            credentials = rl.qr_login()

        self.assertEqual("LEGACY", credentials["token"])
        legacy.assert_called_once()

    def test_legacy_flag_skips_new_flow(self):
        with mock.patch.object(rl, "create_qr_code") as create, \
                mock.patch.object(
                    rl, "_qr_login_legacy",
                    return_value={"token": "LEGACY", "refresh_token": "",
                                  "office_identity": ""}) as legacy:
            credentials = rl.qr_login(legacy=True)

        create.assert_not_called()
        legacy.assert_called_once()
        self.assertEqual("LEGACY", credentials["token"])

    def test_confirm_iam_session_sends_bearer_token(self):
        response = FakeResponse({"biz_code": "OK", "code": 0,
                                 "message": "success"})
        with mock.patch.object(rl, "request", return_value=response) as request:
            ok = rl.confirm_iam_session("IAM-ACCESS")

        self.assertTrue(ok)
        args, kwargs = request.call_args
        self.assertEqual("POST", args[0])
        self.assertTrue(args[1].endswith("/api/web/auth/v1/iam/confirm"))
        self.assertEqual("Bearer IAM-ACCESS",
                         kwargs["headers"]["Authorization"])


if __name__ == "__main__":
    unittest.main()
