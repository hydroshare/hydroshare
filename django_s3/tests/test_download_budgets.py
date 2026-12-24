import base64
import concurrent.futures
import datetime
import json
import uuid
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.contrib.auth.models import AnonymousUser, User
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.http import HttpResponse
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken
from redis.exceptions import ConnectionError, ResponseError
from rest_framework.exceptions import NotFound

from django_s3.download_budgets import BudgetResult, _redis_client, charge_budget
from django_s3.views import (_charge_build_byte_budget, _zip_input_size, download, download_verify,
                             rest_download, website_download)
from hs_core.models import ResourceFile


class BuildByteBudgetTests(SimpleTestCase):
    def setUp(self):
        self.request = RequestFactory().get("/")

    @override_settings(ANONYMOUS_DOWNLOAD_MAX_ESTIMATED_SIZE=50)
    @patch("django_s3.views.charge_budget")
    def test_estimate_uses_configured_size_cap(self, charge):
        charge.return_value.result = 0
        response = _charge_build_byte_budget(100, 1.02, self.request)
        self.assertIsNone(response)
        charge.assert_called_once_with("bytes", 50)

    @override_settings(
        ANONYMOUS_DOWNLOAD_ZIP_OVERHEAD_FACTOR=1.5,
        ANONYMOUS_DOWNLOAD_BAG_OVERHEAD_FACTOR=2,
    )
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.get_resource_bag_task", return_value=None)
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.charge_budget")
    @patch("django_s3.views._zip_input_size", return_value=100)
    def test_builds_use_configured_overhead(
            self, _zip_size, charge, authorize, _resource_type, _bag_task, _user_id, _pre_check):
        resource = Mock(resource_type="CompositeResource", size=100, bag_path="bags/resource.zip")
        resource.is_folder.return_value = True
        resource.getAVU.return_value = True
        authorize.return_value = (resource, True, None)
        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        for path, expected in [("resource/data/contents/folder", 150), ("bags/resource.zip", 200)]:
            for use_async in (True, False):
                with self.subTest(path=path, use_async=use_async):
                    charge.reset_mock()
                    charge.side_effect = [
                        BudgetResult("requests", 10, 1, 9, 1, 0),
                        BudgetResult("bytes", 100, 1, 0, expected, 2),
                    ]
                    response = download(request, path, use_async=use_async)
                    self.assertEqual(response.status_code, 429)
                    self.assertEqual(charge.call_count, 2)
                    charge.assert_called_with("bytes", expected)

    @override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY="test-key", RECAPTCHA_ENTERPRISE_PROJECT_ID="test-project")
    @patch("django_s3.views.create_bag_by_s3.apply_async")
    @patch("django_s3.views.create_temp_zip.apply_async")
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.get_resource_bag_task", return_value=None)
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.charge_budget")
    @patch("django_s3.views._zip_input_size", return_value=100)
    def test_build_rejections_follow_verification_policy(
            self, _zip_size, charge, authorize, _resource_type, _bag_task, _user_id, _pre_check, zip_task, bag_task):
        resource = Mock(resource_type="CompositeResource", size=100, bag_path="bags/resource.zip")
        resource.is_folder.return_value = True
        resource.getAVU.return_value = True
        authorize.return_value = (resource, True, None)
        for path in ["resource/data/contents/folder", "bags/resource.zip"]:
            for ajax in (False, True):
                for result in (1, 2):
                    with self.subTest(path=path, ajax=ajax, result=result):
                        headers = {"HTTP_ACCEPT": "text/html"}
                        if ajax:
                            headers["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
                        request = RequestFactory().get("/django_s3/download/" + path, **headers)
                        request.user = AnonymousUser()
                        charge.side_effect = [
                            BudgetResult("requests", 10, 1, 9, 1, 0),
                            BudgetResult("bytes", 100, 1, 0, 100, result),
                        ]
                        response = download(request, path)
                        self.assertEqual(response.status_code, 302 if result == 1 and not ajax else 429)
                        self.assertEqual(response["RateLimit-Resource"], "bytes")
                        if result == 1 and not ajax:
                            self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["next"],
                                             [request.get_full_path()])
                        elif result == 1:
                            self.assertIn("Retry-After", response)
                        else:
                            self.assertNotIn("Retry-After", response)
        zip_task.assert_not_called()
        bag_task.assert_not_called()

    @patch("django_s3.views.charge_budget")
    def test_charges_estimated_size_and_allows_build(self, charge):
        charge.return_value.result = 0
        for size, overhead, expected in [(100, 1.02, 102), (100, 1.08, 108), (None, 1.02, 0)]:
            with self.subTest(size=size, overhead=overhead):
                response = _charge_build_byte_budget(size, overhead, self.request)
                self.assertIsNone(response)
                charge.assert_called_with("bytes", expected)

    @patch("django_s3.views.charge_budget")
    def test_rejection_preserves_byte_budget_headers(self, charge):
        for result, status_code in [(1, 429), (2, 429)]:
            with self.subTest(result=result):
                charge.return_value = BudgetResult("bytes", 100, 1, 0, 108, result)
                response = _charge_build_byte_budget(100, 1.08, self.request)
                self.assertEqual(response.status_code, status_code)
                self.assertEqual(response["RateLimit-Resource"], "bytes")
                self.assertEqual(response["RateLimit-Remaining"], "0")
                self.assertEqual("Retry-After" in response, result == 1)

    @patch("django_s3.download_budgets.logger.exception")
    @patch("django_s3.views.charge_budget", side_effect=ConnectionError("unavailable"))
    def test_redis_failure_returns_unavailable(self, charge, log_exception):
        response = _charge_build_byte_budget(100, 1.02, self.request)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        log_exception.assert_called_once()


class ZipInputSizeTests(TestCase):
    def setUp(self):
        content_type = ContentType.objects.get_for_model(User)
        self.files = ResourceFile.objects.filter(content_type=content_type, object_id=987654321)
        self.resource = Mock(files=self.files)
        paths_and_sizes = [
            ("resource/data/contents/folder/a", 3),
            ("resource/data/contents/folder/sub/b", 5),
            ("resource/data/contents/folder-other/c", 7),
            ("resource/data/contents/other/file", 100),
        ]
        ResourceFile.objects.bulk_create([
            ResourceFile(content_type=content_type, object_id=987654321, resource_file=path, _size=size)
            for path, size in paths_and_sizes
        ])

    def test_prefix_matches_zip_task_and_excludes_unrelated_files(self):
        self.assertEqual(_zip_input_size(self.resource, "resource/data/contents/folder/", None, False), 8)
        self.assertEqual(_zip_input_size(self.resource, "resource/data/contents/folder", None, False), 15)
        self.assertEqual(_zip_input_size(self.resource, "resource/data/contents/missing", None, False), 0)

    def test_single_file_does_not_charge_unrelated_files(self):
        self.resource.get_aggregation_by_name.side_effect = ObjectDoesNotExist
        size = _zip_input_size(self.resource, "resource/data/contents/folder/a", None, True)
        self.assertEqual(size, 3)
        self.resource.get_aggregation_by_name.assert_called_once_with("folder/a")

    def test_aggregation_includes_member_prefixes_only_once(self):
        aggregation = Mock()
        aggregation.files = self.files.filter(resource_file__in=[
            "resource/data/contents/folder/a", "resource/data/contents/other/file",
        ])
        self.resource.get_aggregation_by_aggregation_name.return_value = aggregation
        size = _zip_input_size(self.resource, "resource/data/contents/folder/a", "folder/a", True)
        self.assertEqual(size, 103)

    def test_single_file_includes_implicit_aggregation_members(self):
        aggregation = Mock()
        aggregation.files = self.files.filter(resource_file__endswith="/file")
        self.resource.get_aggregation_by_name.return_value = aggregation
        size = _zip_input_size(self.resource, "resource/data/contents/folder/a", None, True)
        self.assertEqual(size, 103)

    def test_only_selected_uncached_sizes_are_calculated(self):
        self.files.filter(resource_file__endswith="/a").update(_size=-1)
        self.files.filter(resource_file__endswith="/file").update(_size=-1)

        def calculate_size(resource_file):
            resource_file._size = 3
            resource_file.save(update_fields=["_size"])

        with patch.object(ResourceFile, "calculate_size", autospec=True, side_effect=calculate_size) as calculate:
            size = _zip_input_size(self.resource, "resource/data/contents/folder/", None, False)
        self.assertEqual(size, 8)
        calculate.assert_called_once()
        self.assertEqual(self.files.get(resource_file__endswith="/file")._size, -1)

    @override_settings(ANONYMOUS_DOWNLOAD_ZIP_OVERHEAD_FACTOR=1)
    @patch("django_s3.views.create_temp_zip.apply_async")
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.charge_budget")
    def test_queue_charges_selected_prefix_not_whole_resource(
            self, charge, authorize, _resource_type, _user_id, queue):
        self.resource.resource_type = "CompositeResource"
        self.resource.size = 1000
        self.resource.is_folder.return_value = True
        self.resource.get_s3_path.side_effect = lambda path, **kwargs: path
        authorize.return_value = (self.resource, True, None)
        charge.side_effect = [
            BudgetResult("requests", 10, 1, 9, 1, 0),
            BudgetResult("bytes", 20, 1, 5, 15, 0),
        ]
        queue.return_value.task_id = "task"
        request = RequestFactory().get("/")
        request.user = AnonymousUser()

        response = download(request, "resource/data/contents/folder")

        self.assertEqual(response.status_code, 200)
        charge.assert_called_with("bytes", 15)
        queue.assert_called_once()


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
    @patch("django_s3.views._zip_input_size", return_value=5)
    def test_queued_zip_charges_byte_budget_on_queue(
            self, _zip_size, authorize, _resource_type, _user_id, queue):
        """Anonymous zip requests that queue new builds should charge byte budget."""
        storage = Mock()
        resource = Mock(resource_type="CompositeResource")
        resource.get_s3_storage.return_value = storage
        resource.get_s3_path.return_value = "folder"
        resource.is_folder.return_value = True
        authorize.return_value = (resource, True, None)
        queue.return_value.task_id = "task"

        response = download(self.request, "resource/data/contents/folder")
        self.assertEqual(response.status_code, 200)
        # The estimate is truncated to an integer.
        self.assertAlmostEqual(float(self.redis.hget(f"{self.prefix}:bytes", "tokens")), 5, places=4)
        queue.assert_called_once()

    @patch("django_s3.views.create_temp_zip.apply_async")
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views._zip_input_size", return_value=9)
    def test_queued_zip_returns_429_when_byte_budget_exhausted(
            self, _zip_size, authorize, _resource_type, _user_id, queue):
        """When byte budget is exhausted, zip queue request returns 429 without queueing."""
        charge_budget("bytes", 2)  # Leave fewer tokens than the build requires.

        storage = Mock()
        resource = Mock(resource_type="CompositeResource")
        resource.get_s3_storage.return_value = storage
        resource.get_s3_path.return_value = "folder"
        resource.is_folder.return_value = True
        authorize.return_value = (resource, True, None)

        response = download(self.request, "resource/data/contents/folder")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["RateLimit-Resource"], "bytes")
        self.assertGreater(int(response["Retry-After"]), 0)
        queue.assert_not_called()

    @patch("django_s3.views.create_temp_zip.apply_async")
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views._zip_input_size", return_value=20)
    def test_queued_zip_returns_429_when_oversized(
            self, _zip_size, authorize, _resource_type, _user_id, queue):
        """When a zip exceeds capacity, return 429 without queueing."""
        storage = Mock()
        resource = Mock(resource_type="CompositeResource")
        resource.get_s3_storage.return_value = storage
        resource.get_s3_path.return_value = "folder"
        resource.is_folder.return_value = True
        authorize.return_value = (resource, True, None)

        response = download(self.request, "resource/data/contents/folder")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["RateLimit-Resource"], "bytes")
        self.assertNotIn("Retry-After", response)
        queue.assert_not_called()

    @patch("django_s3.views.create_bag_by_s3.apply_async")
    @patch("django_s3.views.get_resource_bag_task", return_value=None)
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_queued_bag_charges_byte_budget_on_queue(
            self, authorize, _resource_type, _pre_check, _user_id, get_bag_task, queue):
        """Anonymous bag requests that queue new builds should charge byte budget."""
        storage = Mock()
        resource = Mock(resource_type="GenericResource")
        resource.size = 4  # Use resource.size property
        resource.get_s3_storage.return_value = storage
        resource.bag_path = "bags/resource.zip"
        resource.getAVU.side_effect = lambda k: True if k == "bag_modified" else None
        resource.update_relation_meta.return_value = None
        resource.update_download_count.return_value = None
        resource.bag_last_downloaded = None
        authorize.return_value = (resource, True, None)
        queue.return_value.task_id = "task"

        response = download(self.request, "bags/resource.zip")
        self.assertEqual(response.status_code, 200)
        # The estimate is truncated to an integer.
        self.assertAlmostEqual(float(self.redis.hget(f"{self.prefix}:bytes", "tokens")), 6, places=4)
        queue.assert_called_once()
        self.assertIsNotNone(resource.bag_last_downloaded)
        resource.save.assert_called_once_with(update_fields=["bag_last_downloaded"])

    @patch("django_s3.views.create_bag_by_s3.apply_async")
    @patch("django_s3.views.get_resource_bag_task", return_value=None)
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_queued_bag_not_charged_when_already_in_progress(
            self, authorize, _resource_type, _pre_check, _user_id, get_bag_task, queue):
        """Repeated bag requests while build in progress should not charge again."""
        storage = Mock()
        resource = Mock(resource_type="GenericResource")
        resource.size = 4  # Use resource.size property
        resource.get_s3_storage.return_value = storage
        resource.bag_path = "bags/resource.zip"
        resource.getAVU.side_effect = lambda k: True if k == "bag_modified" else None
        resource.update_relation_meta.return_value = None
        resource.update_download_count.return_value = None
        resource.bag_last_downloaded = None
        authorize.return_value = (resource, True, None)

        # Bag build already in progress
        get_bag_task.return_value = "existing-task-id"

        response = download(self.request, "bags/resource.zip")
        self.assertEqual(response.status_code, 200)
        # NO byte charge since build already in progress
        self.assertFalse(self.redis.exists(f"{self.prefix}:bytes"))
        queue.assert_not_called()
        self.assertIsNotNone(resource.bag_last_downloaded)
        resource.save.assert_called_once_with(update_fields=["bag_last_downloaded"])

    @patch("django_s3.views.create_bag_by_s3.apply_async")
    @patch("django_s3.views.get_resource_bag_task", return_value=None)
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_queued_bag_returns_429_when_byte_budget_exhausted(
            self, authorize, _resource_type, _pre_check, _user_id, get_bag_task, queue):
        """When byte budget is exhausted, bag queue request returns 429 without queueing."""
        charge_budget("bytes", 2)  # Leave fewer tokens than the build requires.

        storage = Mock()
        resource = Mock(resource_type="GenericResource")
        resource.size = 9
        resource.get_s3_storage.return_value = storage
        resource.bag_path = "bags/resource.zip"
        resource.getAVU.side_effect = lambda k: True if k == "bag_modified" else None
        resource.update_relation_meta.return_value = None
        resource.bag_last_downloaded = None
        authorize.return_value = (resource, True, None)

        response = download(self.request, "bags/resource.zip")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["RateLimit-Resource"], "bytes")
        self.assertGreater(int(response["Retry-After"]), 0)
        queue.assert_not_called()
        self.assertIsNone(resource.bag_last_downloaded)
        resource.save.assert_not_called()

    @patch("django_s3.views.pre_download_resource.send")
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_cached_bag_timestamp_updated_only_after_byte_budget_acceptance(
            self, authorize, _resource_type, _pre_check, _tracking):
        resource = Mock(resource_type="GenericResource", bag_path="bags/resource.zip")
        resource.bag_last_downloaded = None
        resource.getAVU.return_value = False
        storage = resource.get_s3_storage.return_value
        storage.exists.return_value = True
        storage.size.return_value = 7
        storage.signed_url.return_value = "https://example.com/signed"
        authorize.return_value = (resource, True, None)

        accepted = download(self.request, "bags/resource.zip")
        self.assertEqual(accepted.status_code, 302)
        self.assertIsNotNone(resource.bag_last_downloaded)
        resource.save.assert_called_once_with(update_fields=["bag_last_downloaded"])

        resource.bag_last_downloaded = None
        resource.save.reset_mock()
        rejected = download(self.request, "bags/resource.zip")
        self.assertEqual(rejected.status_code, 429)
        self.assertIsNone(resource.bag_last_downloaded)
        resource.save.assert_not_called()

    @patch("django_s3.views.create_bag_by_s3", return_value=False)
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_failed_synchronous_bag_build_does_not_update_timestamp(
            self, authorize, _resource_type, _pre_check, create_bag):
        resource = Mock(resource_type="GenericResource", bag_path="bags/resource.zip", size=4)
        resource.bag_last_downloaded = None
        resource.getAVU.return_value = True
        authorize.return_value = (resource, True, None)

        response = download(self.request, "bags/resource.zip", use_async=False)
        self.assertIn(b"Bag cannot be created", response.content)
        create_bag.assert_called_once_with("resource")
        self.assertIsNone(resource.bag_last_downloaded)
        resource.save.assert_not_called()

    @patch("django_s3.views.create_bag_by_s3", return_value=True)
    @patch("django_s3.views.pre_download_resource.send")
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_successful_synchronous_bag_build_updates_timestamp(
            self, authorize, _resource_type, _pre_check, _tracking, create_bag):
        resource = Mock(resource_type="GenericResource", bag_path="bags/resource.zip", size=4)
        resource.bag_last_downloaded = None
        resource.getAVU.return_value = True
        storage = resource.get_s3_storage.return_value
        storage.size.return_value = 5
        storage.signed_url.return_value = "https://example.com/signed"
        authorize.return_value = (resource, True, None)

        response = download(self.request, "bags/resource.zip", use_async=False)
        self.assertEqual(response.status_code, 302)
        create_bag.assert_called_once_with("resource")
        self.assertIsNotNone(resource.bag_last_downloaded)
        resource.save.assert_called_once_with(update_fields=["bag_last_downloaded"])

    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_cached_bag_ajax_acceptance_updates_timestamp(self, authorize, _resource_type, _pre_check):
        resource = Mock(resource_type="GenericResource", bag_path="bags/resource.zip", bag_url="/bags/resource.zip")
        resource.bag_last_downloaded = None
        resource.getAVU.return_value = False
        resource.get_s3_storage.return_value.exists.return_value = True
        authorize.return_value = (resource, True, None)
        self.request.META["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"

        response = download(self.request, "bags/resource.zip")
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(resource.bag_last_downloaded)
        resource.save.assert_called_once_with(update_fields=["bag_last_downloaded"])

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

    def _single_file_zip_patches(self, authorize, resource_type, create_zip, notification):
        resource = Mock(resource_type="GenericResource", size=5)
        resource.is_folder.return_value = False
        resource.get_s3_storage.return_value.exists.return_value = True
        authorize.return_value = (resource, True, None)
        resource_type.return_value = Mock()
        create_zip.apply_async.return_value.task_id = "task"
        notification.return_value = {"id": "task", "name": "zip download"}

    def _zipped_single_file_request(self, **headers):
        request = RequestFactory().get(
            "/django_s3/rest_download/resource/data/contents/file?zipped=true", **headers
        )
        request.user = AnonymousUser()
        return request

    @patch("django_s3.views._charge_build_byte_budget", return_value=None)
    @patch("django_s3.views._zip_input_size", return_value=5)
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.get_or_create_task_notification")
    @patch("django_s3.views.create_temp_zip")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_ajax_single_file_zip_returns_task_notification(
            self, authorize, resource_type, create_zip, notification, _user, _size, _charge):
        self._single_file_zip_patches(authorize, resource_type, create_zip, notification)
        request = self._zipped_single_file_request(HTTP_X_REQUESTED_WITH="XMLHttpRequest")

        response = download(request, "resource/data/contents/file")
        self.assertEqual(json.loads(response.content), {"id": "task", "name": "zip download"})
        notification.assert_called_once()

    @patch("django_s3.views._charge_build_byte_budget", return_value=None)
    @patch("django_s3.views._zip_input_size", return_value=5)
    @patch("django_s3.views.get_task_user_id", return_value=None)
    @patch("django_s3.views.get_or_create_task_notification")
    @patch("django_s3.views.create_temp_zip")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_non_ajax_rest_call_single_file_zip_returns_zip_status(
            self, authorize, resource_type, create_zip, notification, _user, _size, _charge):
        self._single_file_zip_patches(authorize, resource_type, create_zip, notification)
        request = self._zipped_single_file_request()

        response = rest_download(request, "resource/data/contents/file")
        payload = json.loads(response.content)
        self.assertEqual(payload["zip_status"], "Not ready")
        self.assertEqual(payload["task_id"], "task")
        notification.assert_not_called()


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


class DownloadUrlResponseTests(TestCase):
    @override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY="test-key", RECAPTCHA_ENTERPRISE_PROJECT_ID="test-project")
    @patch("django_s3.views.pre_download_file.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.verify_recaptcha_token")
    @patch("django_s3.views.charge_budget")
    def test_exhausted_file_retry_returns_signed_url(self, charge, verify, authorize, _resource_type, tracking):
        resource = Mock(resource_type="CompositeResource")
        resource.is_folder.return_value = False
        storage = resource.get_s3_storage.return_value
        storage.exists.return_value = True
        storage.size.return_value = 5
        storage.signed_url.return_value = "https://example.com/signed"
        authorize.return_value = (resource, True, None)
        charge.side_effect = [
            BudgetResult("requests", 10, 1, 9, 1, 0),
            BudgetResult("bytes", 10, 1, 0, 5, 1),
        ]
        verify.return_value.valid = True
        path = "/django_s3/rest_download/resource/data/contents/file"
        headers = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest", "HTTP_X_DOWNLOAD_RESPONSE": "url"}

        rejected = Client().get(path, **headers)
        self.assertEqual(rejected.status_code, 429)
        self.assertEqual(rejected["RateLimit-Resource"], "bytes")
        tracking.assert_not_called()
        response = Client().get(path, HTTP_X_RECAPTCHA_TOKEN="valid-token", **headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"download_url": "https://example.com/signed"})
        self.assertEqual(charge.call_count, 2)
        verify.assert_called_once_with("valid-token")
        tracking.assert_called_once()

    @patch("django_s3.views.pre_download_file.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.charge_budget")
    def test_file_url_response_and_browser_redirect(self, charge, authorize, _resource_type, tracking):
        resource = Mock(resource_type="CompositeResource")
        resource.is_folder.return_value = False
        storage = resource.get_s3_storage.return_value
        storage.exists.return_value = True
        storage.size.return_value = 5
        storage.signed_url.return_value = "https://example.com/signed"
        authorize.return_value = (resource, True, None)
        charge.side_effect = lambda name, cost: BudgetResult(name, 100, 1, 90, cost, 0)
        path = "resource/data/contents/file"

        for headers, expected_status in [
            ({"HTTP_X_REQUESTED_WITH": "XMLHttpRequest", "HTTP_X_DOWNLOAD_RESPONSE": "url"}, 200),
            ({}, 302),
            ({"HTTP_X_DOWNLOAD_RESPONSE": "url"}, 302),
        ]:
            with self.subTest(headers=headers):
                request = RequestFactory().get("/django_s3/rest_download/" + path, **headers)
                request.user = AnonymousUser()
                response = download(request, path)
                self.assertEqual(response.status_code, expected_status)
                if expected_status == 200:
                    self.assertEqual(json.loads(response.content), {"download_url": "https://example.com/signed"})
                    self.assertEqual(response["Cache-Control"], "private, no-store")
                else:
                    self.assertEqual(response["Location"], "https://example.com/signed")
        self.assertEqual(tracking.call_count, 3)

    @patch("django_s3.views.pre_download_resource.send")
    @patch("django_s3.views.pre_check_bag_flag.send")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.charge_budget")
    @patch("django_s3.views.verify_recaptcha_token")
    def test_verified_cached_bag_url_charges_no_budgets(
            self, verify, charge, authorize, _resource_type, _pre_check, tracking):
        resource = Mock(resource_type="CompositeResource", bag_path="bags/resource.zip")
        resource.getAVU.return_value = False
        storage = resource.get_s3_storage.return_value
        storage.exists.return_value = True
        storage.size.return_value = 5
        storage.signed_url.return_value = "https://example.com/signed"
        authorize.return_value = (resource, True, None)
        verify.return_value.valid = True
        request = RequestFactory().get(
            "/django_s3/rest_download/bags/resource.zip",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest", HTTP_X_DOWNLOAD_RESPONSE="url",
            HTTP_X_RECAPTCHA_TOKEN="valid-token",
        )
        request.user = AnonymousUser()

        response = download(request, "bags/resource.zip")

        self.assertEqual(json.loads(response.content), {"download_url": "https://example.com/signed"})
        verify.assert_called_once_with("valid-token")
        charge.assert_not_called()
        tracking.assert_called_once()


class RecaptchaBypassTests(BudgetTestMixin, SimpleTestCase):
    """Tests for reCAPTCHA token bypass of budget checks."""

    def setUp(self):
        super().setUp()
        self.request = RequestFactory().get("/django_s3/rest_download/resource/data/contents/file")
        self.request.user = AnonymousUser()

    @patch("django_s3.views.verify_recaptcha_token")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.check_resource_type")
    def test_valid_recaptcha_token_bypasses_request_budget(self, _resource_type, authorize, verify_token):
        """A valid reCAPTCHA token should skip budget checks."""
        storage = Mock()
        storage.exists.return_value = True
        storage.size.return_value = 5
        storage.signed_url.return_value = "https://example.com/signed"
        resource = Mock(resource_type="CompositeResource")
        resource.get_s3_storage.return_value = storage
        resource.get_s3_path.return_value = "file"
        resource.is_folder.return_value = False
        authorize.return_value = (resource, True, None)
        verify_token.return_value = Mock(valid=True)

        # Exhaust request budget
        charge_budget("requests", 2)

        # Request with valid token should still succeed
        self.request.META["HTTP_X_RECAPTCHA_TOKEN"] = "valid-token"
        response = download(self.request, "resource/data/contents/file")
        self.assertEqual(response.status_code, 302)
        verify_token.assert_called_once_with("valid-token")

    @patch("django_s3.views.verify_recaptcha_token")
    @patch("django_s3.views.authorize")
    def test_invalid_recaptcha_token_does_not_bypass(self, authorize, verify_token):
        """An invalid reCAPTCHA token should not bypass budget checks."""
        storage = Mock()
        resource = Mock(resource_type="CompositeResource")
        resource.get_s3_storage.return_value = storage
        authorize.return_value = (resource, True, None)
        verify_token.return_value = Mock(valid=False)

        # Exhaust request budget
        charge_budget("requests", 2)

        # Request with invalid token should still be rejected
        self.request.META["HTTP_X_RECAPTCHA_TOKEN"] = "invalid-token"
        response = download(self.request, "resource/data/contents/file")
        self.assertEqual(response.status_code, 429)

    @patch("django_s3.views.create_temp_zip.apply_async")
    @patch("django_s3.views.get_or_create_task_notification")
    @patch("django_s3.views.get_task_user_id", return_value="")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.charge_budget")
    @patch("django_s3.views.verify_recaptcha_token")
    @patch("django_s3.views._zip_input_size")
    def test_verified_zip_retry_skips_budgets(
            self, zip_size, verify, charge, authorize, _resource_type, _user, notification, queue):
        resource = Mock(resource_type="CompositeResource", size=5)
        resource.is_folder.return_value = True
        resource.get_s3_path.return_value = "folder"
        authorize.return_value = (resource, True, None)
        verify.return_value.valid = True
        queue.return_value.task_id = "task"
        notification.return_value = {"id": "task"}
        self.request.META["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
        self.request.META["HTTP_X_RECAPTCHA_TOKEN"] = "valid-token"
        response = download(self.request, "resource/data/contents/folder")
        self.assertEqual(json.loads(response.content)["id"], "task")
        charge.assert_not_called()
        zip_size.assert_not_called()
        queue.assert_called_once()

    @patch("django_s3.views.verify_recaptcha_token")
    def test_token_from_header_takes_priority(self, verify_token):
        """X-Recaptcha-Token header should be checked first."""
        from django_s3.views import _get_recaptcha_token

        request = RequestFactory().get("/path?recaptcha_token=query-token")
        request.META["HTTP_X_RECAPTCHA_TOKEN"] = "header-token"

        token = _get_recaptcha_token(request)
        self.assertEqual(token, "header-token")

    @patch("django_s3.views.verify_recaptcha_token")
    def test_token_from_query_param_fallback(self, verify_token):
        """recaptcha_token query parameter should be used if no header."""
        from django_s3.views import _get_recaptcha_token

        request = RequestFactory().get("/path?recaptcha_token=query-token")

        token = _get_recaptcha_token(request)
        self.assertEqual(token, "query-token")

    def test_browser_request_detection(self):
        """Browser navigation does not require a CSRF cookie."""
        from django_s3.views import _is_browser_request

        # A first-time visitor may not have a CSRF cookie.
        browser_request = RequestFactory().get("/path", HTTP_ACCEPT="text/html,*/*")
        self.assertTrue(_is_browser_request(browser_request))

        # AJAX is not a browser navigation even when it accepts HTML.
        ajax_request = RequestFactory().get("/path", HTTP_ACCEPT="text/html", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertFalse(_is_browser_request(ajax_request))

        api_request = RequestFactory().get("/path", HTTP_ACCEPT="application/json")
        self.assertFalse(_is_browser_request(api_request))


class DownloadVerifyPageTests(BudgetTestMixin, TestCase):
    """Tests for the download verification page."""

    def test_verify_page_validates_next_url(self):
        """The verify page should only accept safe download URLs."""
        from django_s3.views import _validate_download_next_url

        # Safe URLs
        self.assertTrue(_validate_download_next_url("/resource/abc/data/contents/file.txt"))
        self.assertTrue(_validate_download_next_url("/resource/abc/data/contents/file%2520name%25.txt"))
        self.assertTrue(_validate_download_next_url("/django_s3/rest_download/abc/file.txt"))
        self.assertTrue(_validate_download_next_url("/django_irods/rest_download/abc/file.txt"))

        # Unsafe URLs
        self.assertFalse(_validate_download_next_url("https://evil.com/phishing"))
        self.assertFalse(_validate_download_next_url("//evil.com/attack"))
        self.assertFalse(_validate_download_next_url("javascript:alert('xss')"))
        self.assertFalse(_validate_download_next_url("data:text/html,<script>"))
        self.assertFalse(_validate_download_next_url("/django_s3/download/../tus/"))
        self.assertFalse(_validate_download_next_url("/django_s3/download/%252e%252e/tus/"))
        self.assertFalse(_validate_download_next_url("/django_s3/download/verify"))
        self.assertFalse(_validate_download_next_url("/django_s3/tus/"))
        self.assertFalse(_validate_download_next_url("/resource/abc/other/data/contents/file"))
        self.assertFalse(_validate_download_next_url(""))
        self.assertFalse(_validate_download_next_url(None))

    @patch("django_s3.views.render")
    def test_verify_page_requires_configuration(self, mock_render):
        """Verify page should return 503 if reCAPTCHA is not configured."""
        with override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY=None):
            response = download_verify(RequestFactory().get(
                "/django_s3/download/verify?next=/resource/abc/data/contents/file.txt"))
        self.assertEqual(response.status_code, 503)
        mock_render.assert_not_called()

    @patch("django_s3.views.render")
    def test_verify_page_rejects_unsafe_next_url(self, mock_render):
        """Verify page should reject unsafe redirect URLs."""
        with override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY="test-key"):
            response = download_verify(RequestFactory().get("/django_s3/download/verify?next=https://evil.com"))
        self.assertEqual(response.status_code, 400)
        mock_render.assert_not_called()

    @override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY="test-key", RECAPTCHA_ENTERPRISE_PROJECT_ID="test-project")
    @patch("django_s3.views.render")
    def test_verify_page_renders_with_safe_url(self, mock_render):
        """Verify page should render with safe next URL and site key."""
        mock_render.return_value = HttpResponse("rendered")

        request = RequestFactory().get("/django_s3/download/verify?next=/resource/abc/data/contents/file.txt")
        download_verify(request)

        mock_render.assert_called_once()
        call_args = mock_render.call_args
        self.assertEqual(call_args[0][0], request)
        self.assertEqual(call_args[0][1], "django_s3/download_verify.html")
        self.assertEqual(call_args[0][2]["site_key"], "test-key")
        self.assertEqual(call_args[0][2]["next_url"], "/resource/abc/data/contents/file.txt")

    @override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY="test-key", RECAPTCHA_ENTERPRISE_PROJECT_ID="test-project")
    @patch("django_s3.views.charge_budget")
    def test_browser_redirect_reaches_verification_and_preserves_query(self, charge):
        charge.return_value = BudgetResult("requests", 1, 1, 0, 1, 1)
        original = "/django_s3/download/resource/data/contents/file.txt?version=1"
        response = Client().get(original, HTTP_ACCEPT="text/html")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["next"], [original])
        verify = Client().get(response["Location"])
        self.assertEqual(verify.status_code, 200)
        self.assertContains(verify, 'class="g-recaptcha"')
        self.assertEqual(verify["X-Frame-Options"], "SAMEORIGIN")

    @override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY="test-key", RECAPTCHA_ENTERPRISE_PROJECT_ID="test-project")
    @patch("django_s3.views.charge_budget")
    def test_ajax_receives_retry_after_not_redirect(self, charge):
        charge.return_value = BudgetResult("requests", 1, 1, 0, 1, 1)
        response = Client().get(
            "/django_s3/download/resource/data/contents/file.txt",
            HTTP_ACCEPT="text/html", HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["Retry-After"], "1")

    @override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY=None, RECAPTCHA_ENTERPRISE_PROJECT_ID=None)
    @patch("django_s3.views.charge_budget")
    def test_unconfigured_browser_receives_budget_rejection(self, charge):
        charge.return_value = BudgetResult("requests", 1, 1, 0, 1, 1)
        response = Client().get("/django_s3/download/resource/data/contents/file", HTTP_ACCEPT="text/html")
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response["X-Download-Verification"], "unavailable")

    @override_settings(RECAPTCHA_ENTERPRISE_SITE_KEY="test-key", RECAPTCHA_ENTERPRISE_PROJECT_ID="test-project")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    @patch("django_s3.views.charge_budget")
    def test_browser_byte_budget_redirects_but_oversized_file_does_not(self, charge, authorize, _resource_type):
        resource = Mock(resource_type="CompositeResource")
        resource.is_folder.return_value = False
        resource.get_s3_storage.return_value.size.return_value = 5
        authorize.return_value = (resource, True, None)
        path = "/django_s3/download/resource/data/contents/file"
        request_budget = BudgetResult("requests", 10, 1, 9, 1, 0)
        for result, status in ((1, 302), (2, 429)):
            with self.subTest(result=result):
                charge.side_effect = [request_budget, BudgetResult("bytes", 10, 1, 0, 5, result)]
                response = Client().get(path, HTTP_ACCEPT="text/html")
                self.assertEqual(response.status_code, status)
                self.assertEqual(response["RateLimit-Resource"], "bytes")

    @patch("django_s3.views.pre_download_resource.send")
    @patch("django_s3.views.verify_recaptcha_token")
    @patch("django_s3.views.check_resource_type")
    @patch("django_s3.views.authorize")
    def test_verified_cached_bag_returns_signed_url(self, authorize, _resource_type, verify, tracking):
        resource = Mock(resource_type="CompositeResource", bag_path="bags/resource.zip")
        resource.getAVU.return_value = False
        resource.get_s3_storage.return_value.exists.return_value = True
        resource.get_s3_storage.return_value.signed_url.return_value = "https://example.com/signed"
        authorize.return_value = (resource, True, None)
        verify.return_value.valid = True
        request = RequestFactory().get(
            "/django_s3/download/bags/resource.zip",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest", HTTP_X_RECAPTCHA_TOKEN="valid-token",
        )
        request.user = AnonymousUser()
        response = download(request, "bags/resource.zip")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["payload"], "https://example.com/signed")
        tracking.assert_called_once()
