import logging
import os
import time

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "hydroshare.settings")
django.setup()

# Django imports must come after django.setup()
from hs_core.models import BaseResource  # noqa: E402
from hs_core.hydroshare.resource import delete_resource_file  # noqa: E402
from hs_core.hydroshare.utils import resource_modified  # noqa: E402
from hs_core.hydroshare_atlas_discovery_collection import (  # noqa: E402
    delete_file_from_catalog,
    sync_resource_in_catalog,
)
from hs_core.views.utils import link_s3_file_to_django  # noqa: E402
from django_s3.storage import S3Storage  # noqa: E402
from django.contrib.auth.models import User  # noqa: E402
from django.core.cache import cache  # noqa: E402
from theme.models import UserQuota  # noqa: E402

from hs_event_s3.celery_app import celery_app  # noqa: E402

logger = logging.getLogger("hs_event_s3")

# One instance per worker process, so its per-zone boto3 connections are reused across tasks.
_storage = S3Storage()


def _link_s3_file_to_resource(resource, short_path: str):
    link_s3_file_to_django(resource, short_path)


# A resource's system_metadata.json is rewritten once file uploads to it have been quiet for
# SYSTEM_METADATA_WRITE_DELAY seconds (each upload resets the wait). This matters for bulk uploads made
# directly to S3 (e.g. hsclient, aws cli) bypassing Django, which fire one event per object:
# system_metadata.json rewrite (and the downstream discovery reindex it triggers) happens once per batch
# rather than one per file. To keep a long-running upload from postponing the write indefinitely,
# it happens at most SYSTEM_METADATA_WRITE_MAX_DELAY seconds after the first upload of the batch.
SYSTEM_METADATA_WRITE_DELAY = 10
SYSTEM_METADATA_WRITE_MAX_DELAY = 300
# the timeout only guards against a lost task leaving the keys behind
_SYSTEM_METADATA_WRITE_KEY_TIMEOUT = SYSTEM_METADATA_WRITE_MAX_DELAY + SYSTEM_METADATA_WRITE_DELAY * 6


def _system_metadata_write_pending_key(resource_id: str) -> str:
    """Cache key holding the time of the batch's first upload, present while a write task is pending."""
    return f"hs_event_s3.system_metadata_write_pending.{resource_id}"


def _system_metadata_last_upload_key(resource_id: str) -> str:
    """Cache key holding the time of the most recent upload to the resource."""
    return f"hs_event_s3.system_metadata_last_upload.{resource_id}"


def schedule_system_metadata_write(resource_id: str):
    """Schedule a delayed rewrite of the resource's system_metadata.json, or postpone the pending one."""
    now = time.time()
    # record the upload first: a pending task that sees it reschedules itself instead of writing
    cache.set(_system_metadata_last_upload_key(resource_id), now, timeout=_SYSTEM_METADATA_WRITE_KEY_TIMEOUT)
    # cache.add is atomic (Redis SET NX), so only the batch's first upload queues a task
    pending_key = _system_metadata_write_pending_key(resource_id)
    if cache.add(pending_key, now, timeout=_SYSTEM_METADATA_WRITE_KEY_TIMEOUT):
        try:
            write_system_metadata.apply_async(args=[resource_id], countdown=SYSTEM_METADATA_WRITE_DELAY)
        except Exception:
            # don't leave the flag behind, or the retried event would skip scheduling the write
            cache.delete(pending_key)
            raise


@celery_app.task(name="hs_event_s3.tasks.write_system_metadata")
def write_system_metadata(resource_id: str):
    """Rewrite the resource's system_metadata.json (scheduled by schedule_system_metadata_write).

    If files were uploaded within the last SYSTEM_METADATA_WRITE_DELAY seconds, the write is postponed
    (up to SYSTEM_METADATA_WRITE_MAX_DELAY seconds after the batch's first upload).
    """
    pending_key = _system_metadata_write_pending_key(resource_id)
    first_upload = cache.get(pending_key)
    last_upload = cache.get(_system_metadata_last_upload_key(resource_id))
    if first_upload is not None and last_upload is not None:
        write_at = min(last_upload + SYSTEM_METADATA_WRITE_DELAY, first_upload + SYSTEM_METADATA_WRITE_MAX_DELAY)
        wait = write_at - time.time()
        if wait > 0:
            try:
                write_system_metadata.apply_async(args=[resource_id], countdown=wait)
                return
            except Exception:
                # couldn't postpone; write now rather than leave the batch without a pending write
                logger.exception(f"Failed to postpone system metadata write for resource {resource_id}")

    # clear the pending flag before writing: files linked from now on schedule a new write, and files
    # linked before now are included in this one
    cache.delete(pending_key)
    try:
        resource = BaseResource.objects.get(short_id=resource_id)
    except BaseResource.DoesNotExist:
        logger.info(f"Resource {resource_id} no longer exists, skipping system metadata write")
        return
    resource.write_system_metadata_json_file()


@celery_app.task(
    bind=True,
    name="hs_event_s3.tasks.process_s3_event",
    max_retries=3,
    default_retry_delay=10,
)
def process_s3_event(self, action: str, bucket: str, object_path: str, username: str, user_id: int, **kwargs):
    """Process a completed S3 write or delete event from hs-s3-proxy.

    Updates Django resource metadata to reflect the S3 change.
    """
    logger.info(
        f"Processing S3 event: action={action}, bucket={bucket}, "
        f"object={object_path}, user={username} (id={user_id})"
    )

    # object_path is expected as "{resource_id}/data/contents/{relative_path}"
    parts = object_path.split("/data/contents/", 1)
    if len(parts) != 2:
        logger.warning(f"Unexpected object_path format, skipping: {object_path}")
        return

    resource_id, short_path = parts

    if username == "cuahsi":
        logger.info("Ignoring event from admin account cuahsi")
        return

    file_created = action in ("s3:PutObject", "s3:CompleteMultipartUpload", "s3:CopyObject")

    try:
        if file_created:
            resource = BaseResource.objects.get(short_id=resource_id)
            _link_s3_file_to_resource(resource, short_path)
            # a direct S3 upload changes the resource content the same way a Django upload does
            resource_modified(resource, username, overwrite_bag=False)
            UserQuota.objects.get(user=resource.quota_holder).data_zone_value
            # keep the schema.org distribution (content size) in system metadata current. Deletes don't
            # need this: delete_resource_file -> resource_modified already rewrites the metadata files.
            schedule_system_metadata_write(resource_id)
        else:
            user = User.objects.get(pk=user_id)
            logger.info(f"Deleting file {short_path} for resource {resource_id}")
            delete_resource_file(resource_id, short_path, user)
            logger.info(f"Deleted file {short_path} for resource {resource_id}")
            resource = BaseResource.objects.get(short_id=resource_id)
            UserQuota.objects.get(user=resource.quota_holder).data_zone_value
    except Exception as exc:
        logger.error(f"Error processing S3 event for {resource_id}/{short_path}: {exc}", exc_info=True)
        raise self.retry(exc=exc)


@celery_app.task(
    bind=True,
    name="hs_event_s3.tasks.sync_discovery_collection",
    max_retries=3,
    default_retry_delay=10,
)
def sync_discovery_collection(self, action: str, bucket: str, object_path: str, **kwargs):
    """Sync the Atlas discovery catalog when dataset_metadata.json changes.

    Only fires for keys matching {resource_id}/.hsjsonld/dataset_metadata.json.
    """
    # object_path is {resource_id}/.hsjsonld/dataset_metadata.json
    parts = object_path.split("/", 1)
    if len(parts) != 2:
        logger.warning(f"Unexpected object_path for discovery event, skipping: {object_path}")
        return

    resource_id = parts[0]
    # Reconstruct the full MinIO key the catalog functions expect: {bucket}/{object_path}
    key = f"{bucket}/{object_path}"
    file_created = action in ("s3:PutObject", "s3:CompleteMultipartUpload", "s3:CopyObject")

    logger.info(
        f"Processing discovery collection event: action={action}, key={key}"
    )

    try:
        if file_created:
            res = BaseResource.objects.get(short_id=resource_id)
            sync_resource_in_catalog(key, res.raccess.discoverable)
        else:
            # The doc is keyed by object_path only, so a delete from the old bucket during a
            # cross-zone move (e.g. quota holder change) must not remove the doc of the new copy.
            # Errors other than not-found propagate, so the task retries rather than wrongly deleting the doc.
            live_key = _storage.find_object_in_other_zone_buckets(object_path, exclude_bucket=bucket)
            if live_key is None:
                logger.info(f"No live copy of {object_path} in other buckets, deleting discovery doc")
                delete_file_from_catalog(key)
            else:
                res = BaseResource.objects.filter(short_id=resource_id).first()
                if res is not None and res.raccess.discoverable:
                    logger.info(f"Stale-location delete for {key}, live copy at {live_key}, re-collecting")
                    sync_resource_in_catalog(live_key, res.raccess.discoverable)
                else:
                    logger.info(f"Stale-location delete for {key}, live copy at {live_key} is not "
                                f"discoverable, deleting discovery doc")
                    delete_file_from_catalog(key)
    except Exception as exc:
        logger.error(f"Error syncing discovery catalog for {key}: {exc}", exc_info=True)
        raise self.retry(exc=exc)
