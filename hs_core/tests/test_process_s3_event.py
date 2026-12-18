import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils.timezone import now

from hydroshare.hydrocelery import app as hydroshare_celery_app
from hs_access_control.models import PrivilegeCodes
from hs_core import hydroshare
from hs_core.models import BaseResource, ResourceFile
from hs_event_s3.tasks import process_s3_event

# Importing hs_event_s3.tasks creates a second Celery app that becomes the current app for the whole test run,
# which detaches Django's shared tasks from the eager-mode config set by the test runner. Restore the hydroshare app.
hydroshare_celery_app.set_current()

ZONE = "hydroshare"
BUCKET = settings.RESOURCE_S3_ZONES_CONFIG[ZONE]["bucket_name"]
EXISTING_FILE = "existing.txt"
_USER_ID = object()  # _run default: the id of the user passed in


class TestProcessS3EventMarksResourceModified(TestCase):
    """A file written straight to S3 through hs_s3_proxy must update the resource's modified date, `updated` and
    `last_changed_by`, the same way a Django-side upload does."""

    def setUp(self):
        super().setUp()
        # Django's own S3 writes (e.g. the metadata JSON files) enqueue hs_event_s3/hs_extract tasks by name with
        # send_task, which ignores CELERY_ALWAYS_EAGER and always publishes to the broker; mock it so these test
        # events never reach Redis, where the running hs_event_s3/hs_extract workers would process them.
        patch("django_s3.s3_backend.celery_app").start()
        self.addCleanup(patch.stopall)

        group, _ = Group.objects.get_or_create(name='Hydroshare Author')
        self.owner = self._create_user('s3event_owner', group)
        self.editor = self._create_user('s3event_editor', group)
        # an admin other than cuahsi: S3 auth allows its writes, but it holds no privilege on the resource
        self.admin = self._create_user('s3event_admin', group, superuser=True)

        self.res = hydroshare.create_resource('CompositeResource', self.owner, 'Process S3 Event Test')
        self.client = self.res.get_s3_storage().connection(ZONE).meta.client
        # a cleanup, unlike tearDown, still runs if setUp fails after this point
        self.addCleanup(self._delete_resource_objects)
        self.owner.uaccess.share_resource_with_user(self.res, self.editor, PrivilegeCodes.CHANGE)

        # a .txt file uploaded through Django, so text/plain is already a format of the resource: linking another
        # .txt then creates no format element, which is the case where nothing bumped the modified date before
        hydroshare.add_resource_files(
            self.res.short_id, SimpleUploadedFile(EXISTING_FILE, b"uploaded through django")
        )
        self.old = now() - timedelta(days=1)
        self._backdate()

    def _delete_resource_objects(self):
        listing = self.client.list_objects_v2(Bucket=BUCKET, Prefix=f"{self.res.short_id}/")
        for obj in listing.get("Contents", []):
            self.client.delete_object(Bucket=BUCKET, Key=obj["Key"])

    def _create_user(self, name, group, superuser=False):
        return hydroshare.create_account(
            f'{name}@email.com',
            username=name + uuid.uuid4().hex,
            first_name=f'{name}_first',
            last_name=f'{name}_last',
            superuser=superuser,
            groups=[group],
        )

    def _backdate(self):
        """Set the modified date, cached modified, updated and last_changed_by to old values without signals."""
        self.res.metadata.dates.filter(type='modified').update(start_date=self.old)
        self.res.refresh_from_db()
        cached = dict(self.res.cached_metadata)
        cached['modified'] = self.old.isoformat()
        BaseResource.objects.filter(pk=self.res.pk).update(
            updated=self.old, last_changed_by=self.owner, cached_metadata=cached
        )
        self.res.refresh_from_db()

    def _put_object(self, name, body=b"uploaded straight to s3"):
        self.client.put_object(Bucket=BUCKET, Key=self._key(name), Body=body)

    def _key(self, name):
        return f"{self.res.short_id}/data/contents/{name}"

    def _run(self, name, user=None, action="s3:PutObject", username=None, user_id=_USER_ID):
        process_s3_event.run(
            action=action,
            bucket=BUCKET,
            object_path=self._key(name),
            username=user.username if username is None else username,
            user_id=user.id if user_id is _USER_ID else user_id,
            zone=ZONE,
        )
        self.res.refresh_from_db()

    def _modified_date(self):
        return self.res.metadata.dates.get(type='modified').start_date

    def _cached_modified(self):
        return datetime.fromisoformat(self.res.cached_metadata['modified'])

    def _assert_marked_modified_by(self, user):
        self.assertGreater(self._modified_date(), self.old)
        self.assertGreater(self._cached_modified(), self.old)
        self.assertGreater(self.res.updated, self.old)
        self.assertEqual(self.res.last_changed_by, user)

    def _assert_not_marked_modified(self):
        self.assertEqual(self._modified_date(), self.old)
        self.assertEqual(self._cached_modified(), self.old)
        self.assertEqual(self.res.last_changed_by, self.owner)

    def _assert_linked(self, name):
        self.assertTrue(ResourceFile.objects.filter(object_id=self.res.id, resource_file=self._key(name)).exists())

    def test_put_object_of_known_mime_type_marks_resource_modified(self):
        formats_before = self.res.metadata.formats.count()
        self._put_object("new.txt")
        self._run("new.txt", self.editor)
        self._assert_linked("new.txt")
        self.assertEqual(self.res.metadata.formats.count(), formats_before)
        self._assert_marked_modified_by(self.editor)

    def test_multipart_upload_marks_resource_modified(self):
        self._put_object("multipart.txt")
        self._run("multipart.txt", self.editor, action="s3:CompleteMultipartUpload")
        self._assert_linked("multipart.txt")
        self._assert_marked_modified_by(self.editor)

    def test_overwrite_of_linked_file_marks_resource_modified(self):
        self._put_object(EXISTING_FILE, body=b"overwritten straight to s3")
        self._run(EXISTING_FILE, self.editor)
        self.assertEqual(ResourceFile.objects.filter(object_id=self.res.id).count(), 1)
        self._assert_marked_modified_by(self.editor)

    def test_upload_by_admin_links_file_without_marking_modified(self):
        self._put_object("by_admin.txt")
        with patch.object(process_s3_event, "retry", side_effect=AssertionError("task retried")):
            self._run("by_admin.txt", self.admin)
        self._assert_linked("by_admin.txt")
        self._assert_not_marked_modified()

    def test_event_from_admin_account_is_ignored(self):
        self._put_object("by_cuahsi.txt")
        self._run("by_cuahsi.txt", self.editor, username="cuahsi", user_id=None)
        self.assertFalse(
            ResourceFile.objects.filter(object_id=self.res.id, resource_file=self._key("by_cuahsi.txt")).exists()
        )
        self._assert_not_marked_modified()
        self.assertEqual(self.res.updated, self.old)

    def test_delete_marks_resource_modified(self):
        self.client.delete_object(Bucket=BUCKET, Key=self._key(EXISTING_FILE))
        self._run(EXISTING_FILE, self.editor, action="s3:DeleteObject")
        self.assertEqual(ResourceFile.objects.filter(object_id=self.res.id).count(), 0)
        self._assert_marked_modified_by(self.editor)
