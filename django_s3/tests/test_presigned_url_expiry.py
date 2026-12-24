from unittest.mock import patch

from django.test import SimpleTestCase

from django_s3 import s3_backend
from django_s3.storage import S3Storage


class SignedUrlExpiryTests(SimpleTestCase):
    def setUp(self):
        self.storage = S3Storage()
        patcher = patch.object(s3_backend.S3Storage, "url", return_value="https://signed.example/")
        self.mock_backend_url = patcher.start()
        self.addCleanup(patcher.stop)

    def test_signed_url_passes_explicit_expire_to_backend(self):
        self.storage.signed_url("/bags/abc.zip", expire=30)

        self.mock_backend_url.assert_called_once_with("bags/abc.zip", {}, expire=30)

    def test_signed_url_defaults_expire_to_none(self):
        self.storage.signed_url("bags/abc.zip")

        self.mock_backend_url.assert_called_once_with("bags/abc.zip", {}, expire=None)

    def test_signed_url_forwards_kwargs_as_parameters(self):
        self.storage.signed_url(
            "abc/file.txt",
            expire=30,
            ResponseContentDisposition='attachment; filename="file.txt"',
        )

        self.mock_backend_url.assert_called_once_with(
            "abc/file.txt",
            {"ResponseContentDisposition": 'attachment; filename="file.txt"'},
            expire=30,
        )
