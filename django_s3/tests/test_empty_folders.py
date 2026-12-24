from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from django_s3.storage import S3Storage, folder_delimiter

FOLDER = "res1/data/contents/data"


class TestEmptyFolders(SimpleTestCase):
    def setUp(self):
        self.storage = S3Storage.__new__(S3Storage)
        self.avu = {}
        self.storage.getAVU = lambda res_id, name: self.avu.get(name)
        self.storage.setAVU = lambda res_id, name, value: self.avu.__setitem__(name, value)

    def _set(self, *folders):
        self.storage.setAVU("res1", "empty_folders", folder_delimiter.join(folders))

    def test_remove_folder_removes_all_descendants(self):
        self._set(FOLDER, FOLDER + "/a", FOLDER + "/b", FOLDER + "/a/c")
        self.storage.remove_folder("res1", FOLDER, AVU_only=True)
        self.assertEqual(self.storage._empty_folders("res1"), [])

    def test_remove_folder_keeps_sibling_with_same_prefix(self):
        self._set(FOLDER, FOLDER + "/a", FOLDER + "2")
        self.storage.remove_folder("res1", FOLDER, AVU_only=True)
        self.assertEqual(self.storage._empty_folders("res1"), [FOLDER + "2"])

    @patch("django_s3.storage.bucket_and_zone", return_value=("bucket", "zone"))
    def test_move_folder_keeps_sibling_with_same_prefix(self, _):
        self._set(FOLDER + "/a", FOLDER + "/a/b", FOLDER + "/ab")
        self.storage.connection = MagicMock()
        self.storage.connection.return_value.Bucket.return_value.objects.filter.return_value = []
        self.storage.isFile = lambda path: False
        self.storage.moveFile(FOLDER + "/a", FOLDER + "/x")
        self.assertEqual(sorted(self.storage._empty_folders("res1")), [FOLDER + "/ab", FOLDER + "/x", FOLDER + "/x/b"])
