"""
Tests for the metadata JSON files written to a resource's .hsmetadata folder in S3.

This test module covers:
write_system_metadata_json_file and the contents of system_metadata.json.
"""

import json
import uuid
from datetime import datetime, timezone
from unittest import mock

from django.contrib.auth.models import Group
from django.test import TestCase

from hs_core import hydroshare

GET_S3_STORAGE = 'hs_core.models.BaseResource.get_s3_storage'


class TestWriteSystemMetadataJsonFile(TestCase):
    """Test the contents of the system_metadata.json file."""

    def setUp(self):
        self.group, _ = Group.objects.get_or_create(name='Hydroshare Author')
        self.user = hydroshare.create_account(
            'test_user@email.com',
            username='testuser' + uuid.uuid4().hex,
            first_name='Test',
            last_name='User',
            superuser=False,
            groups=[self.group]
        )
        self.resource = hydroshare.create_resource(
            resource_type='CompositeResource',
            owner=self.user,
            title='Test Resource'
        )

        # Storage double that records the JSON handed to saveFile. The local temp file is
        # deleted once the method returns, so its content has to be read during the call.
        self.written = {}

        def capture_save_file(src_local_file, dest_s3_path):
            with open(src_local_file) as f:
                self.written = json.load(f)

        self.mock_storage = mock.MagicMock()
        self.mock_storage.saveFile.side_effect = capture_save_file

    def tearDown(self):
        self.resource.delete()
        self.user.delete()
        self.group.delete()

    def _set_updated(self, updated):
        """Set the resource's updated column without triggering save()."""
        type(self.resource).objects.filter(id=self.resource.id).update(updated=updated)

    def test_written_to_system_metadata_path(self):
        """The file is saved under the resource's .hsmetadata folder."""
        with mock.patch(GET_S3_STORAGE, return_value=self.mock_storage):
            self.resource.write_system_metadata_json_file()

        self.mock_storage.saveFile.assert_called_once_with(
            mock.ANY, f"{self.resource.short_id}/.hsmetadata/system_metadata.json")

    def test_basic_fields(self):
        """The resource id, doi and status flags are written."""
        self.resource.refresh_from_db()
        with mock.patch(GET_S3_STORAGE, return_value=self.mock_storage):
            self.resource.write_system_metadata_json_file()

        self.assertEqual(self.written['resource_id'], self.resource.short_id)
        self.assertEqual(self.written['doi'], self.resource.doi)
        self.assertEqual(self.written['dateCreated'], self.resource.created.isoformat())
        self.assertIsNone(self.written['datePublished'])
        self.assertEqual(self.written['status'], {
            "public": self.resource.raccess.public,
            "discoverable": self.resource.raccess.discoverable,
            "published": self.resource.raccess.published,
            "shareable": self.resource.raccess.shareable,
        })

    def test_date_modified_matches_cached_metadata(self):
        """dateModified is the same value stored in cached_metadata['modified']."""
        self.resource.metadata.create_element('creator', name='John Doe', email='john@example.com')
        self.resource.refresh_from_db()

        with mock.patch(GET_S3_STORAGE, return_value=self.mock_storage):
            self.resource.write_system_metadata_json_file()

        self.assertEqual(
            datetime.fromisoformat(self.written['dateModified']),
            datetime.fromisoformat(self.resource.cached_metadata['modified']),
        )

    def test_date_modified_matches_last_updated(self):
        """dateModified is the same value that the landing page gets from last_updated."""
        self.resource.refresh_from_db()

        with mock.patch(GET_S3_STORAGE, return_value=self.mock_storage):
            self.resource.write_system_metadata_json_file()

        self.assertEqual(
            datetime.fromisoformat(self.written['dateModified']),
            self.resource.last_updated,
        )

    def test_date_modified_ignores_resource_updated_column(self):
        """A resource row whose updated column differs from the metadata modified date
        does not change dateModified."""
        self.resource.refresh_from_db()
        old_updated = datetime(2000, 1, 1, tzinfo=timezone.utc)
        self._set_updated(old_updated)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.updated, old_updated)

        with mock.patch(GET_S3_STORAGE, return_value=self.mock_storage):
            self.resource.write_system_metadata_json_file()

        date_modified = datetime.fromisoformat(self.written['dateModified'])
        self.assertNotEqual(date_modified, old_updated)
        self.assertEqual(date_modified, datetime.fromisoformat(self.resource.cached_metadata['modified']))

    def test_date_modified_uses_current_cached_metadata_for_stale_instance(self):
        """An instance loaded before cached_metadata changed still writes the current value."""
        stale_resource = type(self.resource).objects.get(id=self.resource.id)

        new_modified = datetime(2030, 6, 1, 12, 0, 0, tzinfo=timezone.utc).isoformat()
        cached_metadata = dict(stale_resource.cached_metadata)
        cached_metadata['modified'] = new_modified
        type(self.resource).objects.filter(id=self.resource.id).update(cached_metadata=cached_metadata)
        self.assertNotEqual(stale_resource.cached_metadata['modified'], new_modified)

        with mock.patch(GET_S3_STORAGE, return_value=self.mock_storage):
            stale_resource.write_system_metadata_json_file()

        self.assertEqual(
            datetime.fromisoformat(self.written['dateModified']),
            datetime.fromisoformat(new_modified),
        )
