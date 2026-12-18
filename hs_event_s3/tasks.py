import logging
import os
from typing import Optional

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
from django.db import transaction  # noqa: E402
from theme.models import UserQuota  # noqa: E402
from hs_tracking.models import Session, Variable, Visitor  # noqa: E402

from hs_event_s3.celery_app import celery_app  # noqa: E402

logger = logging.getLogger("hs_event_s3")

# One instance per worker process, so its per-zone boto3 connections are reused across tasks.
_storage = S3Storage()


def _link_s3_file_to_resource(resource, short_path: str):
    return link_s3_file_to_django(resource, short_path)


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
    name="hs_event_s3.tasks.record_s3_download",
    max_retries=3,
    default_retry_delay=10,
)
def record_s3_download(self, action: str, bucket: str, object_path: str, username: str,
                       user_id: Optional[int] = None, **kwargs):
    """Record one successful S3 content-file read in HydroShare activity tracking."""
    parts = object_path.split("/data/contents/", 1)
    if action != "s3:GetObject" or len(parts) != 2 or not parts[1]:
        logger.warning("Unexpected S3 download event, skipping: %s %s", action, object_path)
        return

    resource_id = parts[0]
    if len(resource_id) != 32 or any(char not in "0123456789abcdef" for char in resource_id):
        logger.warning("Unexpected resource ID in S3 download event, skipping: %s", object_path)
        return
    if user_id is None:
        logger.error("Cannot track S3 download without a user ID: %s", object_path)
        return

    try:
        with transaction.atomic():
            user = User.objects.get(pk=user_id)
            visitor, _ = Visitor.objects.get_or_create(user=user)
            session = Session.objects.create(visitor=visitor)
            value = Variable.format_kwargs(
                s3_action=action,
                resource_guid=resource_id,
                bucket=bucket,
            )
            session.record("s3", value=value, resource_id=resource_id)
        logger.info(
            "Recorded S3 download: user=%s (id=%s), bucket=%s, object=%s",
            username,
            user_id,
            bucket,
            object_path,
        )
    except Exception as exc:
        logger.error("Error tracking S3 download for %s: %s", resource_id, exc, exc_info=True)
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
