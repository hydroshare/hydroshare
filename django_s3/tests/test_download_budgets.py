import base64
import concurrent.futures
import datetime
import uuid
from unittest.mock import Mock, patch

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
from django_s3.views import _charge_build_byte_budget, _zip_input_size, download, rest_download, website_download
from hs_core.models import ResourceFile


class BuildByteBudgetTests(SimpleTestCase):
    @override_settings(ANONYMOUS_DOWNLOAD_MAX_ESTIMATED_SIZE=50)
    @patch("django_s3.views.charge_budget")
    def test_estimate_uses_configured_size_cap(self, charge):
        charge.return_value.result = 0
        response = _charge_build_byte_budget(100, 1.02)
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

    @patch("django_s3.views.charge_budget")
    def test_charges_estimated_size_and_allows_build(self, charge):
        charge.return_value.result = 0
        for size, overhead, expected in [(100, 1.02, 102), (100, 1.08, 108), (None, 1.02, 0)]:
            with self.subTest(size=size, overhead=overhead):
                response = _charge_build_byte_budget(size, overhead)
                self.assertIsNone(response)
                charge.assert_called_with("bytes", expected)

    @patch("django_s3.views.charge_budget")
    def test_rejection_preserves_byte_budget_headers(self, charge):
        for result, status_code in [(1, 429), (2, 429)]:
            with self.subTest(result=result):
                charge.return_value = BudgetResult("bytes", 100, 1, 0, 108, result)
                response = _charge_build_byte_budget(100, 1.08)
                self.assertEqual(response.status_code, status_code)
                self.assertEqual(response["RateLimit-Resource"], "bytes")
                self.assertEqual(response["RateLimit-Remaining"], "0")
                self.assertEqual("Retry-After" in response, result == 1)

    @patch("django_s3.download_budgets.logger.exception")
    @patch("django_s3.views.charge_budget", side_effect=ConnectionError("unavailable"))
    def test_redis_failure_returns_unavailable(self, charge, log_exception):
        response = _charge_build_byte_budget(100, 1.02)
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
