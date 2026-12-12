import base64
import concurrent.futures
import datetime
import uuid
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken
from redis.exceptions import ConnectionError, ResponseError
from rest_framework.exceptions import NotFound

from django_s3.download_budgets import _redis_client, charge_budget
from django_s3.views import download, rest_download, website_download


class BudgetTestMixin:
    def setUp(self):
        super().setUp()
        self.prefix = f"test:download-budgets:{uuid.uuid4().hex}"
        self.overrides = override_settings(
            ANONYMOUS_DOWNLOAD_BUDGET_KEY_PREFIX=self.prefix,
            ANONYMOUS_DOWNLOAD_BUDGETS={
                "requests": {"capacity": 2, "refill_rate": 0.000001},
                "bytes": {"capacity": 10, "refill_rate": 0.000001},
            },
        )
        self.overrides.enable()
        url = settings.ANONYMOUS_DOWNLOAD_REDIS_URL or settings.CACHES["default"]["LOCATION"]
        if isinstance(url, (list, tuple)):
            url = url[0]
        self.redis = _redis_client(url)

    def tearDown(self):
        try:
            self.redis.delete(f"{self.prefix}:requests", f"{self.prefix}:bytes")
        finally:
            self.overrides.disable()
            super().tearDown()


class TokenBucketTests(BudgetTestMixin, SimpleTestCase):
    def test_refill_rejection_and_oversize(self):
        self.assertEqual(charge_budget("bytes", 7).remaining, 3)
        rejected = charge_budget("bytes", 5)
        self.assertEqual(rejected.result, 1)
        self.assertAlmostEqual(rejected.retry_after, 2_000_000, delta=1)

        key = f"{self.prefix}:bytes"
        now = self.redis.time()[0]
        self.redis.hset(key, mapping={"tokens": 3, "last_updated": now - 3_000_000})
        refilled = charge_budget("bytes", 5)
        self.assertEqual(refilled.result, 0)
        self.assertAlmostEqual(refilled.remaining, 1, places=4)
        oversized = charge_budget("bytes", 11)
        self.assertEqual(oversized.result, 2)
        self.assertEqual(oversized.rejection().status_code, 429)
        self.assertNotIn("Retry-After", oversized.rejection())

    def test_concurrent_requests_cannot_overspend(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
            results = list(executor.map(lambda _: charge_budget("requests", 1), range(30)))
        self.assertEqual(sum(result.result == 0 for result in results), 2)
        self.assertEqual(sum(result.result == 1 for result in results), 28)

    def test_refill_is_capped_and_corrupt_state_fails_closed(self):
        key = f"{self.prefix}:bytes"
        now = self.redis.time()[0]
        self.redis.hset(key, mapping={"tokens": 0, "last_updated": now - 20_000_000})
        self.assertAlmostEqual(charge_budget("bytes", 1).remaining, 9, places=4)
        self.redis.hdel(key, "last_updated")
        with self.assertRaisesRegex(ResponseError, "Invalid anonymous download budget state"):
            charge_budget("bytes", 1)


class DownloadBudgetViewTests(BudgetTestMixin, SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.request = RequestFactory().get("/django_s3/rest_download/resource/data/contents/file")
        self.request.user = AnonymousUser()

    def test_exhausted_request_budget_stops_before_authorization(self):
        charge_budget("requests", 1)
        charge_budget("requests", 1)
        with patch("django_s3.views.authorize") as authorize:
            response = download(self.request, "resource/data/contents/file")
        self.assertEqual(response.status_code, 429)
        self.assertGreater(int(response["Retry-After"]), 0)
        self.assertEqual(response["RateLimit-Resource"], "requests")
        self.assertIn(b"Sign in", response.content)
        authorize.assert_not_called()

    @patch("django_s3.views.pre_download_file.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_byte_budget_blocks_signing_and_tracking(self, authorize, _resource_type, tracking):
        storage = Mock()
        storage.exists.return_value = True
        storage.size.return_value = 7
        storage.signed_url.return_value = "https://example.com/signed"
        resource = Mock(resource_type="CompositeResource")
        resource.get_s3_storage.return_value = storage
        resource.get_s3_path.return_value = "file"
        resource.is_folder.return_value = False
        authorize.return_value = (resource, True, None)

        first = download(self.request, "resource/data/contents/file")
        second = download(self.request, "resource/data/contents/file")

        self.assertEqual(first.status_code, 302)
        self.assertEqual(first["RateLimit-Resource"], "requests")
        self.assertEqual(first["RateLimit-Remaining"], "1")
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second["RateLimit-Resource"], "bytes")
        self.assertGreater(int(second["Retry-After"]), 0)
        self.assertEqual(storage.size.call_count, 2)
        self.assertAlmostEqual(float(self.redis.hget(f"{self.prefix}:bytes", "tokens")), 3, places=4)
        storage.signed_url.assert_called_once()
        tracking.assert_called_once()
        resource.update_download_count.assert_called_once()

    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_oversized_file_is_rejected_without_signing(self, authorize, _resource_type):
        storage = Mock()
        storage.exists.return_value = True
        storage.size.return_value = 11
        resource = Mock(resource_type="CompositeResource")
        resource.get_s3_storage.return_value = storage
        resource.get_s3_path.return_value = "file"
        resource.is_folder.return_value = False
        authorize.return_value = (resource, True, None)

        response = download(self.request, "resource/data/contents/file")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["RateLimit-Resource"], "bytes")
        self.assertNotIn("Retry-After", response)
        self.assertIn(b"Sign in", response.content)
        storage.signed_url.assert_not_called()
        resource.update_download_count.assert_not_called()

    def test_not_found_has_request_budget_headers(self):
        with patch("django_s3.views.authorize", side_effect=NotFound("Not found")):
            response = rest_download(self.request, "missing/data/contents/file")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response["RateLimit-Resource"], "requests")
        self.assertEqual(response["RateLimit-Remaining"], "1")

    @patch("django_s3.views.create_temp_zip.apply_async")
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_queued_zip_has_request_headers_but_no_byte_charge(
            self, authorize, _resource_type, _user_id, queue):
        storage = Mock()
        resource = Mock(resource_type="CompositeResource")
        resource.get_s3_storage.return_value = storage
        resource.get_s3_path.return_value = "folder"
        resource.is_folder.return_value = True
        authorize.return_value = (resource, True, None)
        queue.return_value.task_id = "task"

        response = download(self.request, "resource/data/contents/folder")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["RateLimit-Remaining"], "1")
        self.assertFalse(self.redis.exists(f"{self.prefix}:bytes"))
        storage.size.assert_not_called()
        queue.assert_called_once()

    def test_redis_failure_fails_closed_for_anonymous_only(self):
        with patch("django_s3.views.charge_budget", side_effect=ConnectionError("unavailable")), \
                patch("django_s3.download_budgets.logger.exception") as log_exception:
            response = download(self.request, "resource/data/contents/file")
        self.assertEqual(response.status_code, 503)
        log_exception.assert_called_once()

        self.request.user = Mock(is_authenticated=True)
        with patch("django_s3.views.charge_budget") as charge, \
                patch("django_s3.views._download") as inner:
            inner.return_value.status_code = 302
            response = download(self.request, "resource/data/contents/file")
        self.assertEqual(response.status_code, 302)
        charge.assert_not_called()


class DownloadAuthenticationTests(BudgetTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(
            username="budget-user", email="budget-user@example.com", password="test-password"
        )
        charge_budget("requests", 1)
        charge_budget("requests", 1)

    def test_exhausted_budget_applies_to_all_download_routes(self):
        paths = [
            "/django_s3/rest_download/resource/data/contents/file",
            "/django_irods/rest_download/resource/data/contents/file",
            "/django_s3/download/resource/data/contents/file",
            "/django_irods/download/resource/data/contents/file",
            "/resource/resource/data/contents/file/",
        ]
        with patch("django_s3.views._download") as inner:
            for path in paths:
                with self.subTest(path=path):
                    response = Client().get(path, follow=True)
                    self.assertEqual(response.status_code, 429)
                    self.assertEqual(response["RateLimit-Resource"], "requests")
                    self.assertGreater(int(response["Retry-After"]), 0)
            inner.assert_not_called()

    def test_session_basic_oauth_and_keycloak_bypass_exhausted_budget(self):
        token = AccessToken.objects.create(
            user=self.user, token="test-oauth-token", scope="read",
            expires=timezone.now() + datetime.timedelta(hours=1),
        )
        session_client = Client()
        session_client.force_login(self.user)
        basic = base64.b64encode(b"budget-user:test-password").decode("ascii")
        clients = [
            (session_client, {}),
            (Client(), {"HTTP_AUTHORIZATION": f"Basic {basic}"}),
            (Client(), {"HTTP_AUTHORIZATION": f"Bearer {token.token}"}),
        ]
        paths = [
            "/django_s3/rest_download/resource/data/contents/file",
            "/django_irods/rest_download/resource/data/contents/file",
            "/django_s3/download/resource/data/contents/file",
            "/django_irods/download/resource/data/contents/file",
        ]
        with patch("django_s3.views._download", return_value=HttpResponse(status=204)) as inner:
            for client, headers in clients:
                for path in paths:
                    with self.subTest(path=path, credentials=headers):
                        self.assertEqual(client.get(path, **headers).status_code, 204)

            from mozilla_django_oidc.contrib.drf import OIDCAuthentication
            backend = Mock()
            backend.get_or_create_user.return_value = self.user
            with patch("mozilla_django_oidc.contrib.drf.get_oidc_backend", return_value=backend), \
                    patch.object(rest_download.cls, "authentication_classes",
                                 [*rest_download.cls.authentication_classes, OIDCAuthentication]), \
                    patch.object(website_download.cls, "authentication_classes",
                                 [*website_download.cls.authentication_classes, OIDCAuthentication]):
                for path in paths:
                    with self.subTest(path=path, credentials="Keycloak bearer"):
                        response = Client().get(path, HTTP_AUTHORIZATION="Bearer keycloak-token")
                        self.assertEqual(response.status_code, 204)
            self.assertEqual(inner.call_count, 16)
        backend.get_or_create_user.assert_called_with("keycloak-token", None, None)
