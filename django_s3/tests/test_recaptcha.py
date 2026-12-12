"""Tests for reCAPTCHA Enterprise download verification."""

from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings
from google.api_core.exceptions import ServiceUnavailable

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
        request = client.return_value.create_assessment.call_args.kwargs["request"]
        self.assertEqual(request["assessment"].event.token, "valid-token")
        self.assertEqual(request["assessment"].event.expected_action, "download")

        assessment.token_properties.action = "login"
        self.assertFalse(verify_recaptcha_token("token").valid)
        assessment.token_properties.action = "download"
        assessment.risk_analysis.score = 0.1
        self.assertFalse(verify_recaptcha_token("token").valid)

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
        client.return_value.create_assessment.side_effect = ServiceUnavailable("unavailable")
        self.assertFalse(verify_recaptcha_token("token").valid)
