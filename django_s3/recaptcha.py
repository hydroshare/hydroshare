"""reCAPTCHA Enterprise token verification for downloads after budget exhaustion."""

import logging
from dataclasses import dataclass
from typing import Optional

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from google.api_core.exceptions import GoogleAPICallError
from google.auth.exceptions import GoogleAuthError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecaptchaVerifyResult:
    """Result of a reCAPTCHA Enterprise token verification."""
    valid: bool
    reason: Optional[str] = None


def verify_recaptcha_token(token: str) -> RecaptchaVerifyResult:
    """
    Verify a reCAPTCHA Enterprise token and confirm it matches the download action.

    Returns RecaptchaVerifyResult with valid=True only if the token is fresh, unused,
    matches the download action, and was issued by reCAPTCHA for this site.

    Invalid, expired, or reused tokens return valid=False.
    """
    if not (
        settings.RECAPTCHA_ENTERPRISE_SITE_KEY
        and settings.RECAPTCHA_ENTERPRISE_PROJECT_ID
    ):
        logger.warning("reCAPTCHA Enterprise is not configured; cannot verify token")
        return RecaptchaVerifyResult(False, "reCAPTCHA Enterprise is not configured")

    if not token or not isinstance(token, str) or len(token) > 10000:
        return RecaptchaVerifyResult(False, "Invalid token format")

    min_score = settings.RECAPTCHA_ENTERPRISE_MIN_SCORE
    if isinstance(min_score, bool) or not isinstance(min_score, (int, float)) or not 0 <= min_score <= 1:
        raise ImproperlyConfigured("RECAPTCHA_ENTERPRISE_MIN_SCORE must be a number between 0 and 1.")

    try:
        from google.cloud import recaptchaenterprise_v1

        client = recaptchaenterprise_v1.RecaptchaEnterpriseServiceClient()
        project_name = client.common_project_path(settings.RECAPTCHA_ENTERPRISE_PROJECT_ID)

        assessment = recaptchaenterprise_v1.Assessment()
        assessment.event.token = token
        assessment.event.site_key = settings.RECAPTCHA_ENTERPRISE_SITE_KEY
        assessment.event.expected_action = "download"

        response = client.create_assessment(
            request={"parent": project_name, "assessment": assessment},
            timeout=15,
            retry=None,
        )

        # Checks for a valid token and assessment.
        if not response.token_properties.valid:
            reason = f"Token invalid: {response.token_properties.invalid_reason.name}"
            logger.debug(f"reCAPTCHA token verification failed: {reason}")
            return RecaptchaVerifyResult(False, reason)

        if response.token_properties.action != "download":
            logger.warning(f"Token action mismatch: expected 'download', got '{response.token_properties.action}'")
            return RecaptchaVerifyResult(False, "Action mismatch")

        if response.risk_analysis.score < min_score:
            logger.debug(f"reCAPTCHA score too low: {response.risk_analysis.score}")
            return RecaptchaVerifyResult(False, f"Score too low: {response.risk_analysis.score:.2f}")

        logger.debug(f"reCAPTCHA token verified: score={response.risk_analysis.score:.2f}")
        return RecaptchaVerifyResult(True)

    except ImportError:
        logger.error("google-cloud-recaptcha-enterprise package not installed")
        return RecaptchaVerifyResult(False, "reCAPTCHA library not available")
    except (GoogleAPICallError, GoogleAuthError, OSError, ValueError) as exc:
        logger.exception(f"reCAPTCHA verification failed: {exc}")
        return RecaptchaVerifyResult(False, f"Verification error: {type(exc).__name__}")
