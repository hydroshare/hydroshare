import os
import posixpath
import logging
import boto3
from celery import current_app as celery_app
from datetime import datetime
from datetime import timedelta
from urllib.parse import unquote, unquote_plus, urlencode

from hs_core.exceptions import QuotaException
from .utils import bucket_and_zone
from .settings import get_zone_config, get_resource_s3_zones_config

from django.core.exceptions import ImproperlyConfigured
from django.utils.deconstruct import deconstructible
from django.utils.encoding import filepath_to_uri
from django.utils.timezone import make_naive

from storages.backends import s3
from storages.utils import ReadBytesWrapper
from storages.utils import clean_name
from storages.utils import is_seekable
from storages.utils import setting

try:
    from botocore.config import Config as BotocoreConfig
    from botocore.exceptions import ClientError
except ImportError as e:
    raise ImproperlyConfigured("Could not load Boto3's S3 bindings. %s" % e)


logger = logging.getLogger(__name__)


def _zone_for_bucket(bucket, default):
    """Return the zone that owns bucket, or default when no configured zone uses it."""
    for zone, zone_config in get_resource_s3_zones_config().resource_s3_zones_config.items():
        if zone_config.bucket_name == bucket:
            return zone
    return default


def _copy_source_path(copy_source):
    """Return the CopySource param of a CopyObject call (dict or "bucket/key" string) as "bucket/key"."""
    if isinstance(copy_source, dict):
        bucket = copy_source.get("Bucket")
        key = copy_source.get("Key")
        return f"{bucket}/{key}" if bucket and key else None
    if isinstance(copy_source, str):
        return unquote(copy_source.split("?versionId=", 1)[0].lstrip("/")) or None
    return None


def _decode_list_objects_v2(parsed, context, **kwargs):
    """Decode URL-encoded fields in ListObjectsV2 responses.

    When botocore automatically sets EncodingType=url, it only decodes the response if the backend echoes
    EncodingType=url. GCS's S3-compatible API can return URL-encoded keys without echoing this field,
    leaving object keys and prefixes encoded. This handler compensates by decoding the affected response
    fields.
    """
    if not context.get("encoding_type_auto_set"):
        return
    if parsed.get("EncodingType") == "url":
        return  # backend echoed it, so botocore already decoded
    for entry in parsed.get("Contents", ()):
        if "Key" in entry:
            entry["Key"] = unquote_plus(entry["Key"])
    for entry in parsed.get("CommonPrefixes", ()):
        if "Prefix" in entry:
            entry["Prefix"] = unquote_plus(entry["Prefix"])
    # ContinuationToken/NextContinuationToken are opaque, so not decoded
    for field in ("Prefix", "Delimiter", "StartAfter"):
        if parsed.get(field):
            parsed[field] = unquote_plus(parsed[field])


@deconstructible
class S3File(s3.S3File):
    """
    Extends storages.backends.s3.S3File to support files across buckets
    """

    def __init__(self, name, mode, storage, buffer_size=None):
        if "r" in mode and "w" in mode:
            raise ValueError("Can't combine 'r' and 'w' in mode.")
        self._storage = storage
        bucket, zone = bucket_and_zone(name)
        # self.name = name[len(self._storage.location) :].lstrip("/")
        self.name = name
        self._mode = mode
        self.obj = storage.bucket(bucket, zone).Object(name)
        if "w" not in mode:
            # Force early RAII-style exception if object does not exist
            params = s3._filter_download_params(
                self._storage.get_object_parameters(self.name)
            )
            self.obj.load(**params)
        self._closed = False
        self._file = None
        self._parts = None
        # 5 MB is the minimum part size (if there is more than one part).
        # Amazon allows up to 10,000 parts.  The default supports uploads
        # up to roughly 50 GB.  Increase the part size to accommodate
        # for files larger than this.
        self.buffer_size = buffer_size or setting("AWS_S3_FILE_BUFFER_SIZE", 5242880)
        self._reset_file_properties()


@deconstructible
class S3Storage(s3.S3Storage):
    """
    Extends storages.backends.s3.S3torage to support files across buckets
    """

    def _create_session(self, zone):
        """
        If a user specifies a profile name and this class obtains access keys
        from another source such as environment variables,we want the profile
        name to take precedence.
        """
        zone_config = get_zone_config(zone)
        access_key = zone_config.aws_access_key_id
        secret_key = zone_config.aws_secret_access_key
        session = boto3.Session(
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key
        )
        return session

    def connection(self, zone):
        connection = getattr(self._connections, "connection", {})
        if zone not in connection:
            session = self._create_session(zone)
            zone_config = get_zone_config(zone)
            # Keep upload/download request signing consistent across providers (GCS, MinIO, AWS).
            # Path-style + SigV4 avoids host/header mismatches that can break multipart UploadPart signing.
            client_config = BotocoreConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            )
            if self.client_config:
                client_config = self.client_config.merge(client_config)
            resource = session.resource(
                "s3",
                region_name=self.region_name or "auto",
                use_ssl=self.use_ssl,
                endpoint_url=zone_config.aws_s3_endpoint_url,
                config=client_config,
                verify=self.verify,
            )
            self._register_mutation_hooks(resource, zone)
            connection[zone] = resource
        self._connections.connection = connection
        return connection[zone]

    def _register_mutation_hooks(self, resource, zone):
        events = resource.meta.client.meta.events
        if getattr(events, "_hs_mutation_hooks_registered", False):
            return

        events._hs_mutation_hooks_registered = True

        def _put_object_file_size(params):
            content_length = params.get("ContentLength")
            if content_length is not None:
                try:
                    return int(content_length)
                except (TypeError, ValueError):
                    return 0

            body = params.get("Body")
            if body is None:
                return 0

            if isinstance(body, (bytes, bytearray, memoryview)):
                return len(body)

            if hasattr(body, "seek") and hasattr(body, "tell"):
                try:
                    current_position = body.tell()
                    body.seek(0, os.SEEK_END)
                    size = body.tell()
                    body.seek(current_position, os.SEEK_SET)
                    return int(size)
                except Exception:
                    return 0

            return 0

        def _complete_multipart_file_size(bucket, object_path):
            try:
                head_response = resource.meta.client.head_object(Bucket=bucket, Key=object_path)
                return int(head_response.get("ContentLength", 0) or 0)
            except Exception:
                logger.warning(
                    "Unable to determine file_size for CompleteMultipartUpload on %s/%s",
                    bucket,
                    object_path,
                    exc_info=True,
                )
                return 0

        # UploadId -> copy source of in-progress multipart copies (boto3 client.copy() above its threshold issues
        # UploadPartCopy + CompleteMultipartUpload instead of CopyObject). Shared across calls and s3transfer
        # worker threads, but only a single dict set/pop is ever done on it, which is atomic.
        pending_copies = {}

        def track_multipart_copy(params, model, context, **kwargs):
            """Remember which in-progress multipart uploads are really copies, keyed by UploadId.

            Registered for UploadPartCopy and AbortMultipartUpload. A server-side copy goes through boto3's
            client.copy() when the destination zone has copy_method="managed_copy", or when a "copy_object" zone's
            CopyObject is rejected with AWS's 5GB size-cap error. Above its threshold, client.copy() issues
            CreateMultipartUpload + UploadPartCopy (per part) + CompleteMultipartUpload instead of one CopyObject.
            Only the final CompleteMultipartUpload is reported as an S3 event, and it carries no CopySource, so on
            its own it looks like an ordinary upload. Recording the copy source here lets before_parameter_build
            report that completion as an s3:CopyObject with its source, like a single-request copy. hs_extract
            relies on that: when a copy keeps the file's path within the resource (e.g. a quota holder move to
            another bucket), it refreshes the sidecar metadata that was copied along instead of re-extracting the
            file as a new upload. An aborted copy is dropped so its entry is not kept.
            """
            operation = getattr(model, "name", "")
            upload_id = params.get("UploadId")
            if not upload_id:
                return
            if operation == "UploadPartCopy":
                pending_copies[upload_id] = _copy_source_path(params.get("CopySource"))
            elif operation == "AbortMultipartUpload":
                pending_copies.pop(upload_id, None)

        def before_parameter_build(params, model, context, **kwargs):
            operation = getattr(model, "name", "")
            if operation not in ("PutObject", "DeleteObject", "CompleteMultipartUpload", "CopyObject"):
                return
            context["_hs_bucket"] = params.get("Bucket")
            context["_hs_key"] = params.get("Key")
            context["_hs_zone"] = zone
            context["_hs_action"] = {
                "PutObject": "s3:PutObject",
                "DeleteObject": "s3:DeleteObjects",
                "CompleteMultipartUpload": "s3:CompleteMultipartUpload",
                "CopyObject": "s3:CopyObject",
            }.get(operation)
            if operation == "CompleteMultipartUpload":
                copy_source = pending_copies.pop(params.get("UploadId"), None)
                if copy_source:
                    # completes a multipart copy: report it like the single CopyObject it replaces
                    context["_hs_action"] = "s3:CopyObject"
                    context["_hs_copy_source"] = copy_source
            elif operation == "CopyObject":
                # lets extraction tell a whole resource move (same path within the resource) from a rename
                context["_hs_copy_source"] = _copy_source_path(params.get("CopySource"))
            if operation in ("CopyObject", "CompleteMultipartUpload"):
                # a cross-bucket copy (e.g. quota holder change) is issued with the source-zone client,
                # so report the zone of the destination bucket
                context["_hs_zone"] = _zone_for_bucket(params.get("Bucket"), zone)
            if operation == "DeleteObject":
                context["_hs_file_size"] = 0
            elif operation == "PutObject":
                context["_hs_file_size"] = _put_object_file_size(params)

        def after_call(http_response, parsed, model, context, **kwargs):
            action = context.get("_hs_action")
            bucket = context.get("_hs_bucket")
            object_path = context.get("_hs_key")
            zone = context.get("_hs_zone")
            file_size = int(context.get("_hs_file_size", 0) or 0)
            status_code = getattr(http_response, "status_code", None)

            if not action or not bucket or not object_path or not zone:
                return
            if status_code not in (200, 204):
                return
            if action in ("s3:CompleteMultipartUpload", "s3:CopyObject"):
                file_size = _complete_multipart_file_size(bucket, object_path)
            elif action == "s3:DeleteObjects":
                file_size = 0

            self._dispatch_s3_mutation_hook(
                action=action,
                bucket=bucket,
                object_path=object_path,
                zone=zone,
                file_size=file_size,
                copy_source=context.get("_hs_copy_source"),
            )

        events.register("before-parameter-build.s3.PutObject", before_parameter_build)
        events.register("before-parameter-build.s3.DeleteObject", before_parameter_build)
        events.register("before-parameter-build.s3.CompleteMultipartUpload", before_parameter_build)
        events.register("before-parameter-build.s3.CopyObject", before_parameter_build)
        events.register("before-parameter-build.s3.UploadPartCopy", track_multipart_copy)
        events.register("before-parameter-build.s3.AbortMultipartUpload", track_multipart_copy)
        events.register("after-call.s3.PutObject", after_call)
        events.register("after-call.s3.DeleteObject", after_call)
        events.register("after-call.s3.CompleteMultipartUpload", after_call)
        events.register("after-call.s3.CopyObject", after_call)
        events.register("after-call.s3.ListObjectsV2", _decode_list_objects_v2)

    def _dispatch_s3_mutation_hook(self, action, bucket, object_path, zone, file_size=0, copy_source=None):
        username = setting("S3_AUTH_EVENT_USERNAME", "cuahsi")

        payload = {
            "action": action,
            "bucket": bucket,
            "object_path": object_path,
            "zone": zone,
            "username": username,
            "user_id": None,
            "file_size": int(file_size or 0),
        }
        if copy_source:
            payload["copy_source"] = copy_source

        try:
            celery_app.send_task(
                "hs_event_s3.tasks.process_s3_event",
                kwargs=payload,
                queue="s3_events",
            )

            # Dispatch discovery catalog sync when the jsonld metadata file changes
            if object_path.endswith("/.hsjsonld/dataset_metadata.json"):
                celery_app.send_task(
                    "hs_event_s3.tasks.sync_discovery_collection",
                    kwargs=payload,
                    queue="s3_events",
                )

            # Dispatch metadata extraction for data file events
            _path_lower = object_path.lower()
            if not _path_lower.endswith(".hsjsonld/dataset_metadata.json"):
                celery_app.send_task(
                    "hs_extract.tasks.extract_metadata",
                    kwargs=payload,
                    queue="extract",
                )
        except Exception:
            logger.exception(
                "Failed to enqueue S3 event task for action=%s bucket=%s object=%s zone=%s",
                action,
                bucket,
                object_path,
                zone,
            )

    def bucket(self, name, zone):
        """
        Get a bucket by name.
        """
        return self.connection(zone).Bucket(name)

    def list_object_pages(self, bucket, zone, prefix="", delimiter=None):
        """Yield the ListObjectsV2 response pages for prefix in bucket.

        Use this (or iter_objects) for all listing instead of boto3's resource collection
        bucket.objects.filter(), which still calls the legacy ListObjects (v1) API. AWS recommends
        ListObjectsV2 for new code and keeps v1 only for backward compatibility.
        """
        params = {"Bucket": bucket, "Prefix": prefix}
        if delimiter:
            params["Delimiter"] = delimiter
        paginator = self.connection(zone).meta.client.get_paginator("list_objects_v2")
        yield from paginator.paginate(**params)

    def iter_objects(self, bucket, zone, prefix=""):
        """Yield the ListObjectsV2 entries (dicts with Key, Size, ETag, ...) of every object under prefix."""
        for page in self.list_object_pages(bucket, zone, prefix):
            yield from page.get("Contents", ())

    def _normalize_name(self, name):
        """
        Normalizes the name so that paths like /path/to/ignored/../something.txt
        work. We check to make sure that the path pointed to is not outside
        the directory specified by the LOCATION setting.
        """
        return name

    def _open(self, name, mode="rb"):
        name = self._normalize_name(clean_name(name))
        try:
            f = S3File(name, mode, self)
        except ClientError as err:
            if err.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                raise FileNotFoundError("File does not exist: %s" % name)
            raise  # Let it bubble up if it was some other error
        return f

    def _save(self, name, content):
        bucket, zone = bucket_and_zone(name)
        cleaned_name = clean_name(name)
        name = self._normalize_name(cleaned_name)
        params = self._get_write_parameters(name, content)

        if is_seekable(content):
            content.seek(0, os.SEEK_SET)

        # wrap content so read() always returns bytes. This is required for passing it
        # to obj.upload_fileobj() or self._compress_content()
        content = ReadBytesWrapper(content)

        if (
            self.gzip
            and params["ContentType"] in self.gzip_content_types
            and "ContentEncoding" not in params
        ):
            content = self._compress_content(content)
            params["ContentEncoding"] = "gzip"

        obj = self.bucket(bucket, zone).Object(name)

        # Workaround file being closed errantly see: https://github.com/boto/s3transfer/issues/80
        original_close = content.close
        content.close = lambda: None
        try:
            obj.upload_fileobj(content, ExtraArgs=params, Config=self.transfer_config)
        except ClientError as e:
            if "XMinioAdminBucketQuotaExceeded" in str(e):
                raise QuotaException(
                    "Bucket quota exceeded. Please contact your system administrator."
                )
            raise
        finally:
            content.close = original_close
        return cleaned_name

    def delete(self, name):
        try:
            bucket, zone = bucket_and_zone(name)
            bucket_obj = self.bucket(bucket, zone)
            bucket_obj.Object(name).delete()
        except ClientError as err:
            if err.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                # Not an error to delete something that does not exist
                return

            # Some other error was encountered. Re-raise it
            raise

    def delete_resource_in_zone(self, resource_id, zone):
        bucket_name = get_zone_config(zone).bucket_name
        prefix = f"{resource_id}/"
        bucket_obj = self.bucket(bucket_name, zone)
        for entry in self.iter_objects(bucket_name, zone, prefix):
            bucket_obj.Object(entry["Key"]).delete()

    def exists(self, name):
        bucket, zone = bucket_and_zone(name)
        name = self._normalize_name(clean_name(name))
        try:
            self.connection(zone).meta.client.head_object(Bucket=bucket, Key=name)
            return True
        except ClientError as err:
            if err.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                return False

            # Some other error was encountered. Re-raise it.
            raise

    def find_object_in_other_zone_buckets(self, object_key, exclude_bucket):
        """Return "{bucket}/{object_key}" for the first configured zone bucket other than exclude_bucket that
        holds object_key, else None.

        Each bucket is checked with its own zone's connection. Errors other than not-found are raised, so a
        caller can't mistake an access or server error for the object being absent.
        """
        for zone, zone_config in get_resource_s3_zones_config().resource_s3_zones_config.items():
            bucket_name = zone_config.bucket_name
            if not bucket_name or bucket_name == exclude_bucket:
                continue
            try:
                self.connection(zone).meta.client.head_object(Bucket=bucket_name, Key=object_key)
            except ClientError as err:
                if err.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                    continue
                raise
            return f"{bucket_name}/{object_key}"
        return None

    def _directory_empty(self, name):
        """
        Check if a directory is empty. This is a workaround folders with files marked for deletion but not deleted yet
        """
        bucket, zone = bucket_and_zone(name)
        name = self._normalize_name(clean_name(name))
        path = self._normalize_name(name)
        if path and not path.endswith("/"):
            path += "/"

        for page in self.list_object_pages(bucket, zone, prefix=path, delimiter="/"):
            if page.get("Contents"):
                return False
            if page.get("CommonPrefixes"):
                directories = [
                    posixpath.relpath(entry["Prefix"], path)
                    for entry in page.get("CommonPrefixes", ())]
                for directory in directories:
                    if not self._directory_empty(name + "/" + directory):
                        return False
        return True

    def listdir(self, name):
        original_name = name.strip()
        bucket, zone = bucket_and_zone(original_name)
        path = self._normalize_name(clean_name(name))
        # The path needs to end with a slash, but if the root is empty, leave it.
        if path and not path.endswith("/"):
            path += "/"

        directories = []
        files = []
        file_sizes = []
        for page in self.list_object_pages(bucket, zone, prefix=path, delimiter="/"):
            directories += [
                posixpath.relpath(entry["Prefix"], path)
                for entry in page.get("CommonPrefixes", ())
            ]
            for entry in page.get("Contents", ()):
                key = entry["Key"]
                if key != path:
                    files.append(posixpath.relpath(key, path))
                    file_sizes.append(entry["Size"])
        if bucket not in ['tmp', 'zips', 'bags']:
            # check for directories with files marked for deletion for file listing on landing page
            empty_directories = []
            for directory in directories:
                if self._directory_empty(os.path.join(original_name, directory)):
                    empty_directories.append(directory)
            directories = [d for d in directories if d not in empty_directories]
        return directories, files, file_sizes

    def size(self, name):
        bucket, zone = bucket_and_zone(name)
        name = self._normalize_name(clean_name(name))
        try:
            size_attempt = self.bucket(bucket, zone).Object(name).content_length
            if not size_attempt:
                # the content_length is empty for .tar.gz files
                # so we need to calculate the size manually
                logger = logging.getLogger(__name__)
                logger.error(f"s3 content_length is empty for {name}")
                size_attempt = len(self.bucket(bucket, zone).Object(name).get()["Body"].read())
            return size_attempt
        except ClientError as err:
            if err.response["ResponseMetadata"]["HTTPStatusCode"] == 404:
                raise FileNotFoundError("File does not exist: %s" % name)
            raise  # Let it bubble up if it was some other error

    def get_modified_time(self, name):
        """
        Returns an (aware) datetime object containing the last modified time if
        USE_TZ is True, otherwise returns a naive datetime in the local timezone.
        """
        bucket, zone = bucket_and_zone(name)
        name = self._normalize_name(clean_name(name))
        entry = self.bucket(bucket, zone).Object(name)
        if setting("USE_TZ"):
            # boto3 returns TZ aware timestamps
            return entry.last_modified
        else:
            return make_naive(entry.last_modified)

    def url(self, name, parameters=None, expire=None, http_method=None):
        # Preserve the trailing slash after normalizing the path.

        bucket, zone = bucket_and_zone(name)
        name = self._normalize_name(clean_name(name))
        params = parameters.copy() if parameters else {}
        if expire is None:
            expire = self.querystring_expire

        if self.custom_domain:
            url = "{}//{}/{}{}".format(
                self.url_protocol,
                self.custom_domain,
                filepath_to_uri(name),
                "?{}".format(urlencode(params)) if params else "",
            )

            if self.querystring_auth and self.cloudfront_signer:
                expiration = datetime.utcnow() + timedelta(seconds=expire)
                return self.cloudfront_signer.generate_presigned_url(
                    url, date_less_than=expiration
                )

            return url

        params["Bucket"] = bucket
        params["Key"] = name

        if self.querystring_auth:
            session = self._create_session(zone)
            zone_config = get_zone_config(zone)
            presign_endpoint = zone_config.aws_s3_endpoint_url
            # Force path-style addressing and s3v4 for GCS S3-compat presigned URLs.
            # Virtual-hosted style changes the string-to-sign host component, causing
            # SignatureDoesNotMatch on GCS even with otherwise correct credentials.
            presign_config = BotocoreConfig(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
            )
            presign_client = session.client(
                "s3",
                region_name=self.region_name or "auto",
                use_ssl=self.use_ssl,
                endpoint_url=presign_endpoint,
                config=presign_config,
                verify=self.verify,
            )
            url = presign_client.generate_presigned_url(
                "get_object", Params=params, ExpiresIn=expire, HttpMethod=http_method
            )
        else:
            url = self.unsigned_connection.meta.client.generate_presigned_url(
                "get_object", Params=params, ExpiresIn=expire, HttpMethod=http_method
            )
        return url
