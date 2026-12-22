"""django_s3 lists objects with ListObjectsV2, and decodes keys GCS leaves url-encoded."""
from unittest.mock import patch

from botocore.awsrequest import AWSResponse
from botocore.stub import Stubber
from django.test import SimpleTestCase

from django_s3.s3_backend import S3Storage, _decode_list_objects_v2
from django_s3.settings import ZoneConfig

BUCKET = "resource"
ZONE = "hydroshare"
PREFIX = "res1/data/contents/"

ZONE_CONFIG = ZoneConfig(
    aws_access_key_id="key",
    aws_secret_access_key="secret",
    aws_s3_endpoint_url="http://s3.invalid",
    aws_s3_endpoint_url_public="http://s3.invalid",
    bucket_name=BUCKET,
)


class TestListObjectsV2(SimpleTestCase):

    def setUp(self):
        patch("django_s3.s3_backend.get_zone_config", return_value=ZONE_CONFIG).start()
        patch("django_s3.s3_backend.bucket_and_zone", return_value=(BUCKET, ZONE)).start()
        self.addCleanup(patch.stopall)
        self.storage = S3Storage()
        # Stubber fails the test on any operation other than the stubbed list_objects_v2 calls
        self.stubber = Stubber(self.storage.connection(ZONE).meta.client)
        self.stubber.activate()
        self.addCleanup(self.stubber.deactivate)

    def test_iter_objects_flattens_contents_across_pages(self):
        pages = [
            {"Contents": [{"Key": "res1/a.txt"}, {"Key": "res1/b.txt"}]},
            {},  # a page with no objects has no Contents key
            {"Contents": [{"Key": "res1/c.txt"}]},
        ]
        with patch.object(S3Storage, "list_object_pages", return_value=iter(pages)) as pages_mock:
            keys = [entry["Key"] for entry in self.storage.iter_objects(BUCKET, ZONE, "res1/")]

        self.assertEqual(keys, ["res1/a.txt", "res1/b.txt", "res1/c.txt"])
        pages_mock.assert_called_once_with(BUCKET, ZONE, "res1/")

    def test_listdir_uses_list_objects_v2_and_skips_empty_directories(self):
        # the listing of the folder itself
        self.stubber.add_response(
            "list_objects_v2",
            {"Contents": [{"Key": f"{PREFIX}file.txt", "Size": 5}],
             "CommonPrefixes": [{"Prefix": f"{PREFIX}full/"}, {"Prefix": f"{PREFIX}empty/"}],
             "IsTruncated": False},
            {"Bucket": BUCKET, "Prefix": PREFIX, "Delimiter": "/"},
        )
        # listdir then checks each subdirectory for files marked for deletion but not deleted yet
        self.stubber.add_response(
            "list_objects_v2",
            {"Contents": [{"Key": f"{PREFIX}full/x.txt", "Size": 1}], "IsTruncated": False},
            {"Bucket": BUCKET, "Prefix": f"{PREFIX}full/", "Delimiter": "/"},
        )
        self.stubber.add_response(
            "list_objects_v2",
            {"IsTruncated": False},
            {"Bucket": BUCKET, "Prefix": f"{PREFIX}empty/", "Delimiter": "/"},
        )

        directories, files, sizes = self.storage.listdir(PREFIX.rstrip("/"))

        self.assertEqual(directories, ["full"])
        self.assertEqual(files, ["file.txt"])
        self.assertEqual(sizes, [5])
        self.stubber.assert_no_pending_responses()


def _list_xml(contents_keys):
    """A GCS-style list response: keys url-encoded, no EncodingType element echoed back."""
    contents = "".join("<Contents><Key>" + key + "</Key><Size>1</Size><ETag>e</ETag></Contents>"
                       for key in contents_keys)
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            "<Name>" + BUCKET + "</Name><IsTruncated>false</IsTruncated>"
            + contents + "</ListBucketResult>").encode()


class _RawBody:
    def __init__(self, body):
        self._body = body

    def stream(self, **kwargs):
        yield self._body


class TestListObjectsWireFormat(SimpleTestCase):
    """Runs real request serialization and XML parsing (which Stubber skips) against a fake backend."""

    def setUp(self):
        patch("django_s3.s3_backend.get_zone_config", return_value=ZONE_CONFIG).start()
        self.addCleanup(patch.stopall)
        self.storage = S3Storage()
        self.client = self.storage.connection(ZONE).meta.client
        self.sent_urls = []
        self.response_body = b""

        def fake_backend(request, **kwargs):
            self.sent_urls.append(request.url)
            return AWSResponse(request.url, 200, {}, _RawBody(self.response_body))

        self.client.meta.events.register("before-send.s3", fake_backend)

    def test_listing_sends_list_objects_v2_and_decodes_gcs_keys(self):
        self.response_body = _list_xml(["res1/my+file.txt"])

        keys = [entry["Key"] for entry in self.storage.iter_objects(BUCKET, ZONE, "res1/")]

        self.assertEqual(len(self.sent_urls), 1)
        self.assertIn("list-type=2", self.sent_urls[0])
        self.assertIn("encoding-type=url", self.sent_urls[0])
        self.assertEqual(keys, ["res1/my file.txt"])


class TestDecodeListObjectsV2(SimpleTestCase):
    """The decode hook alone, on plain parsed-response and context dicts."""

    AUTO_SET = {"encoding_type_auto_set": True}

    def test_decodes_gcs_response_that_does_not_echo_encoding_type(self):
        parsed = {
            "Contents": [{"Key": "res1/my+file%2B1.txt"}],
            "CommonPrefixes": [{"Prefix": "res1/sub+dir/"}],
            "Prefix": "res1/a+b/",
            "Delimiter": "%2F",
            "StartAfter": "res1/x+y.txt",
            "NextContinuationToken": "tok+en%3D",
        }

        _decode_list_objects_v2(parsed, dict(self.AUTO_SET))

        self.assertEqual(parsed["Contents"][0]["Key"], "res1/my file+1.txt")
        self.assertEqual(parsed["CommonPrefixes"][0]["Prefix"], "res1/sub dir/")
        self.assertEqual(parsed["Prefix"], "res1/a b/")
        self.assertEqual(parsed["Delimiter"], "/")
        self.assertEqual(parsed["StartAfter"], "res1/x y.txt")
        self.assertEqual(parsed["NextContinuationToken"], "tok+en%3D")

    def test_leaves_keys_alone_when_backend_echoes_encoding_type(self):
        """botocore has already decoded this response, so decoding again would corrupt keys like 100%25."""
        parsed = {"Contents": [{"Key": "res1/100%25.txt"}], "EncodingType": "url"}

        _decode_list_objects_v2(parsed, dict(self.AUTO_SET))

        self.assertEqual(parsed["Contents"][0]["Key"], "res1/100%25.txt")

    def test_leaves_keys_alone_when_caller_requested_the_encoding(self):
        """A caller that set EncodingType itself (so botocore did not auto-set it) asked for encoded keys."""
        parsed = {"Contents": [{"Key": "res1/my+file.txt"}]}

        _decode_list_objects_v2(parsed, {})

        self.assertEqual(parsed["Contents"][0]["Key"], "res1/my+file.txt")
