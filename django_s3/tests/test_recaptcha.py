"""Tests for reCAPTCHA Enterprise download verification."""

import runpy
import sys
from pathlib import Path
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from django.core.exceptions import ImproperlyConfigured
from google.api_core.exceptions import DeadlineExceeded, ServiceUnavailable

from django_s3.recaptcha import verify_recaptcha_token


@override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY="test-key", RECAPTCHA_ENTERPRISE_PROJECT_ID="test-project")
class RecaptchaVerifyTokenTests(SimpleTestCase):
    def test_invalid_token_format(self):
        for token in ("", None, "x" * 10001):
            with self.subTest(token_length=len(token) if token else 0):
                self.assertFalse(verify_recaptcha_token(token).valid)

    @override_settings(RECAPTCHA_ENTERPRISE_PROJECT_ID=None)
    def test_unconfigured_captcha_returns_invalid(self):
        self.assertFalse(verify_recaptcha_token("token").valid)

    @patch("google.cloud.recaptchaenterprise_v1.RecaptchaEnterpriseServiceClient")
    def test_assessment_checks_action_and_score(self, client):
        assessment = Mock()
        assessment.token_properties.valid = True
        assessment.token_properties.action = "download"
        assessment.risk_analysis.score = 0.8
        client.return_value.create_assessment.return_value = assessment
        self.assertTrue(verify_recaptcha_token("valid-token").valid)
        client.assert_called_once_with()
        request = client.return_value.create_assessment.call_args.kwargs["request"]
        self.assertEqual(request["assessment"].event.token, "valid-token")
        self.assertEqual(request["assessment"].event.expected_action, "download")
        self.assertEqual(client.return_value.create_assessment.call_args.kwargs["timeout"], 15)
        self.assertIsNone(client.return_value.create_assessment.call_args.kwargs["retry"])

        assessment.token_properties.action = "login"
        self.assertFalse(verify_recaptcha_token("token").valid)
        assessment.token_properties.action = "download"
        assessment.risk_analysis.score = 0.1
        self.assertFalse(verify_recaptcha_token("token").valid)

    @override_settings(RECAPTCHA_ENTERPRISE_MIN_SCORE=0.7)
    @patch("google.cloud.recaptchaenterprise_v1.RecaptchaEnterpriseServiceClient")
    def test_configured_score_threshold_includes_boundary(self, client):
        assessment = Mock()
        assessment.token_properties.valid = True
        assessment.token_properties.action = "download"
        client.return_value.create_assessment.return_value = assessment
        for score, expected in ((0.69, False), (0.7, True), (0.71, True)):
            with self.subTest(score=score):
                assessment.risk_analysis.score = score
                self.assertEqual(verify_recaptcha_token("token").valid, expected)

    def test_invalid_score_threshold_is_reported(self):
        for threshold in (-0.1, 1.1, float("nan"), "0.5", True):
            with self.subTest(threshold=threshold), \
                    override_settings(RECAPTCHA_ENTERPRISE_MIN_SCORE=threshold):
                with self.assertRaises(ImproperlyConfigured):
                    verify_recaptcha_token("token")

    @patch("google.cloud.recaptchaenterprise_v1.RecaptchaEnterpriseServiceClient")
    def test_invalid_expired_or_reused_token_is_rejected(self, client):
        assessment = Mock()
        assessment.token_properties.valid = False
        client.return_value.create_assessment.return_value = assessment
        for reason in ("INVALID", "EXPIRED", "DUPE"):
            assessment.token_properties.invalid_reason.name = reason
            with self.subTest(reason=reason):
                self.assertFalse(verify_recaptcha_token("token").valid)

    @patch("google.cloud.recaptchaenterprise_v1.RecaptchaEnterpriseServiceClient")
    def test_api_failure_is_rejected(self, client):
        for error in (ServiceUnavailable("unavailable"), DeadlineExceeded("deadline exceeded")):
            with self.subTest(error=type(error).__name__):
                client.return_value.create_assessment.side_effect = error
                with self.assertLogs("django_s3.recaptcha", level="ERROR"):
                    result = verify_recaptcha_token("token")
                self.assertFalse(result.valid)
                self.assertEqual(result.reason, f"Verification error: {type(error).__name__}")


class WsgiGeventTests(SimpleTestCase):
    def test_grpc_initialized_before_django_only_when_sockets_are_patched(self):
        wsgi_path = Path(__file__).resolve().parents[2] / "hydroshare" / "wsgi.py"
        for patched in (None, False, True):
            with self.subTest(patched=patched):
                monkey = None if patched is None else Mock()
                if monkey is not None:
                    monkey.is_module_patched.return_value = patched
                stages = []
                with patch("grpc.experimental.gevent.init_gevent",
                           side_effect=lambda: stages.append("grpc")) as init_gevent, \
                        patch("django.core.wsgi.get_wsgi_application",
                              side_effect=lambda: stages.append("django")), \
                        patch.dict(sys.modules, {"gevent.monkey": monkey}):
                    runpy.run_path(str(wsgi_path))
                self.assertEqual(stages, ["grpc", "django"] if patched else ["django"])
                if patched:
                    init_gevent.assert_called_once_with()
                else:
                    init_gevent.assert_not_called()
                if monkey is not None:
                    monkey.is_module_patched.assert_called_once_with("socket")
