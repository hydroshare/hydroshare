import hashlib
import io
import os
import tempfile
import zipfile
import logging

from django_s3.exceptions import SessionException
from django.urls import reverse
from urllib.parse import urlencode
from django.conf import settings

from smart_open import open

from hs_core.exceptions import QuotaException
from . import models as m
from .settings import get_zone_config
from .utils import (
    bucket_and_zone,
    is_metadata_xml_file,
    is_metadata_json_file,
    is_schema_json_file,
    is_schema_json_values_file,
    quota_holder_bucket_and_zone,
)

from uuid import uuid4

from django.utils.deconstruct import deconstructible
from .s3_backend import S3Storage
from django.core.exceptions import ImproperlyConfigured

try:
    from boto3.s3.transfer import TransferConfig
    from botocore.exceptions import ClientError
except ImportError as e:
    raise ImproperlyConfigured("Could not load Boto3's S3 bindings. %s" % e)

folder_delimiter = "|||||||"
# largest copy source AWS accepts in a single CopyObject (5GiB)
COPY_OBJECT_MAX_SIZE = 5 * 1024 ** 3
logger = logging.getLogger(__name__)


class _MD5Writer:
    """Pass-through file writer that computes the MD5 of everything written through it."""

    def __init__(self, file_obj):
        self._file_obj = file_obj
        self.md5 = hashlib.md5()

    def write(self, data):
        self.md5.update(data)
        return self._file_obj.write(data)

    def seekable(self):
        return False

    def seek(self, *args):
        # unseekable (as the S3 multipart writer is), so zipfile never rewrites bytes already hashed
        raise io.UnsupportedOperation("seek")

    def __getattr__(self, name):
        return getattr(self._file_obj, name)


@deconstructible
class S3Storage(S3Storage):
    def __init__(self, **settings):
        super().__init__(**settings)

    @property
    def getUniqueTmpPath(self):
        # return a unique temporary path under temporary bucket
        bucket_name = "tmp"
        unique_bucket_path = os.path.join(bucket_name, uuid4().hex)
        return unique_bucket_path

    def download(self, name):
        return self.open(name, mode="rb")

    def listdir(self, path, remove_metadata=False):
        """
        list the contents of the directory
        :param path: the directory path to list
        :param remove_metadata: if True, remove metadata files from the list
        :return: a list of files in the directory
        """
        path = path.strip("/") + "/"  # ensure a folder is matched
        directories, files, file_sizes = super().listdir(path)
        directories = [d for d in directories if d != os.path.basename(path)]

        resource_id = "/".join(path.split("/")[:1])
        additional_directories = self._empty_folders(resource_id, path)
        if not directories and not files and not additional_directories:
            raise SessionException(f"Path {path} does not exist")
        path = path.strip("/")
        additional_directories = [d[len(path):].strip("/").split("/")[0]
                                  for d in additional_directories
                                  if d[len(path):].strip("/")]
        directories = list(set(directories + additional_directories))

        if remove_metadata:
            # remove .xml metadata, json metadata, json schema and json schema values files from the list
            def is_metadata_file(file_path: str) -> bool:
                """
                Check if a file is a metadata or schema file that should be excluded.
                """
                return any([
                    is_metadata_xml_file(file_path),
                    is_metadata_json_file(file_path),
                    is_schema_json_file(file_path),
                    is_schema_json_values_file(file_path)
                ])

            # filter out metadata files from the list and corresponding file sizes
            filtered_files = []
            filtered_file_sizes = []
            for i, f in enumerate(files):
                if not is_metadata_file(f):
                    filtered_files.append(f)
                    # Only add file size if it exists (in case of length mismatch)
                    if i < len(file_sizes):
                        filtered_file_sizes.append(file_sizes[i])
            files = filtered_files
            file_sizes = filtered_file_sizes

        return (directories, files, file_sizes)

    def zipup(self, out_name, *in_names, in_prefix=None, compute_md5=False):
        """
        run command to generate zip file for the bag
        :param out_name: the output zipped file name
        :param in_names: input parameters to indicate one or more collection paths to generate zip
        :param in_prefix: the prefix of the input files to be zipped
        :param compute_md5: if True, compute the MD5 of the zip file while it is written
        :return: the MD5 hex digest of the zip file if compute_md5 is True, otherwise None. (The zip is
            uploaded in parts, so its S3 ETag is not an MD5.)
        """
        def chunk_request(zip_archive_file, bucket, key, zone):
            chunk_size = getattr(settings, "S3_STREAM_ZIP_CHUNKING_SIZE", 1024 * 1024 * 256)  # 256MB
            # head_object, not get_object_attributes: GCS's S3-compat API ignores
            # ?attributes and returns the object body, which botocore can't parse.
            object_head = self.connection(zone).meta.client.head_object(Bucket=bucket, Key=key)
            object_size = object_head.get("ContentLength")
            if object_size is None:
                # could not get object size, read the entire file
                logger.warning(f"Could not get object size for {key}")
                file = self.connection(zone).meta.client.get_object(Bucket=bucket, Key=key)
                zip_archive_file.write(file.get("Body").read())
            else:
                chunk_start = 0
                chunk_end = chunk_start + chunk_size - 1

                while chunk_start < object_size:
                    # Read specific byte range from file as a chunk. We do this because AWS server times out and sends
                    # empty chunks when streaming the entire file.
                    if body := self.connection(zone).meta.client.get_object(
                        Bucket=bucket, Key=key, Range=f"bytes={chunk_start}-{chunk_end}"
                    ).get("Body"):
                        chunk = body.read()
                        zip_archive_file.write(chunk)
                        chunk_start += chunk_size
                        chunk_end += chunk_size
                        chunk_end = min(chunk_end, object_size)

        out_bucket, out_zone = bucket_and_zone(out_name)

        try:
            with open(f's3://{out_bucket}/{out_name}', 'wb',
                      transport_params={'client': self.connection(out_zone).meta.client}) as s3_out_file:
                out_file = _MD5Writer(s3_out_file) if compute_md5 else s3_out_file
                with zipfile.ZipFile(out_file, 'w', zipfile.ZIP_DEFLATED) as zip_archive:
                    for in_name in in_names:
                        # TODO: check if zip file location will always be in the same bucket as the output file.
                        # If so, we do can save a database lookup for the output zone
                        in_bucket_name, in_zone = bucket_and_zone(in_name)
                        resource_id = in_name.split('/')[0]
                        in_bucket = self.connection(in_zone).Bucket(in_bucket_name)
                        filesCollection = in_bucket.objects.filter(Prefix=in_name).all()
                        if not in_prefix:
                            in_prefix = os.path.dirname(in_name) if self.isDir(in_name) else in_name
                        for file_key in filesCollection:
                            if file_key.key.startswith(f"{resource_id}/.hsmetadata/") or \
                               file_key.key.startswith(f"{resource_id}/.hsjsonld/"):
                                continue
                            relative_path = file_key.key[len(in_prefix):].strip("/")
                            with zip_archive.open(relative_path, 'w', force_zip64=True) as zip_archive_file:
                                chunk_request(zip_archive_file, in_bucket_name, file_key.key, in_zone)
            return out_file.md5.hexdigest() if compute_md5 else None
        except ClientError as e:
            if "An error occurred (InvalidRequest) when calling the CompleteMultipartUpload operation:" in str(e):
                raise QuotaException("Bucket quota exceeded. Please contact your system administrator.")
            if "XMinioAdminBucketQuotaExceeded" in str(e):
                raise QuotaException("Bucket quota exceeded. Please contact your system administrator.")
            raise e

    def unzip(self, zip_file_path, unzipped_folder=""):
        """
        run command to unzip files into a new folder
        :param zip_file_path: path of the zipped file to be unzipped
        :param unzipped_folder: Optional defaults to the basename of zip_file_path when not
        provided.  The folder to unzip to.
        :return: the folder files were unzipped to
        """

        zip_bucket, zip_zone = bucket_and_zone(zip_file_path)
        unzipped_bucket, unzipped_zone = bucket_and_zone(unzipped_folder)
        with zipfile.ZipFile(open(f's3://{zip_bucket}/{zip_file_path}', 'rb',
                                  transport_params={'client': self.connection(zip_zone).meta.client})) as zip_ref:
            for file_info in zip_ref.infolist():
                if not file_info.is_dir():
                    file_name = file_info.filename
                    s3_key = os.path.join(unzipped_folder, file_name)
                    with zip_ref.open(file_name, 'r') as data:
                        try:
                            self.connection(unzipped_zone).meta.client.upload_fileobj(Fileobj=data,
                                                                                      Bucket=unzipped_bucket,
                                                                                      Key=s3_key)
                        except ClientError as e:
                            if "XMinioAdminBucketQuotaExceeded" in str(e):
                                raise QuotaException(
                                    "Bucket quota exceeded. Please contact your system administrator."
                                )
                            raise e
        return unzipped_folder

    def setAVU(self, name, attName, attVal):
        """
        set AVU in database - this is used for on-demand bagging by indicating
        whether the resource has been modified via AVU pairs

        Parameters:
        :param
        name: the resource collection name to set AVU.
        attName: the attribute name to set
        attVal: the attribute value to set
        """
        m.AVU.objects.update_or_create(name=name, attName=attName, defaults={'attVal': attVal})

    def getAVU(self, name, attName):
        """
        set AVU in database - this is used for on-demand bagging by indicating
        whether the resource has been modified via AVU pairs

        Parameters:
        :param
        name: the resource collection name to set AVU.
        attName: the attribute name to set
        attVal: the attribute value to set
        """
        try:
            return m.AVU.objects.get(name=name, attName=attName).attVal
        except m.AVU.DoesNotExist:
            return None

    def _empty_folders(self, resource_id, filter=None):
        folders = self.getAVU(resource_id, "empty_folders")
        if not folders:
            return []
        folders = folders.split(folder_delimiter)
        if filter:
            if not filter.endswith("/"):
                filter += "/"
            # folders = [f for f in folders if f.startswith(filter) and filter.split("/")[-1] in f.split("/")]
            folders = [f for f in folders if f"{f}/".startswith(filter)]
        return folders

    def exists(self, name):
        if super().exists(name):
            return True
        bucket_name, zone = bucket_and_zone(name)
        bucket = self.connection(zone).Bucket(bucket_name)
        for f in bucket.objects.filter(Prefix=name):
            if f.key == name:
                return True
            elif f.key.startswith(name.strip("/") + "/"):
                return True

        resource_id_and_relative_path = name.split("/data/contents/")
        resource_id = resource_id_and_relative_path[0]
        empty_dirs = self._empty_folders(resource_id)
        if name in empty_dirs:
            return True

        return False

    def create_folder(self, coll_path, path):
        folders = self._empty_folders(coll_path)
        folders.append(path.strip("/"))
        # remove duplicates
        folders = list(set(folders))
        self.setAVU(coll_path, "empty_folders", folder_delimiter.join(folders))

    def remove_folder(self, res_id, path, AVU_only=False):
        folders = self._empty_folders(res_id)
        for folder in folders:
            if folder.startswith(path):
                folders.remove(folder)
        self.setAVU(res_id, "empty_folders", folder_delimiter.join(folders))
        if not AVU_only:
            src_bucket, src_zone = bucket_and_zone(path)
            src_name = path.strip("/") + "/"
            for file in self.connection(src_zone).Bucket(src_bucket).objects.filter(Prefix=src_name):
                self.connection(src_zone).Object(src_bucket, file.key).delete()

    def copyFiles(self, src_path, dest_path, delete_src=False):
        """
        copies an S3 object (file) or files matching a prefix (directory)
        to another data-object or collection

        Parameters:
        :param
        src_path: the object or prefix name to be copied from.
        dest_path: the object or prefix name to be copied to
        delete_src: delete the source file after copying when set to True. Default is False
        """
        src_bucket, src_zone = bucket_and_zone(src_path)
        dst_bucket, dest_zone = bucket_and_zone(dest_path)
        bucket = self.connection(src_zone).Bucket(src_bucket)

        if self.isFile(src_path):
            self._streaming_copy(
                src_path,
                dest_path,
                src_bucket=src_bucket,
                src_zone=src_zone,
                dst_bucket=dst_bucket,
                dest_zone=dest_zone,
            )

            if delete_src:
                self.connection(src_zone).Object(src_bucket, src_path).delete()
        else:
            # copy files
            for file in bucket.objects.filter(Prefix=src_path):
                src_file_path = file.key
                dst_file_path = file.key.replace(src_path, dest_path)
                self._streaming_copy(
                    src_file_path,
                    dst_file_path,
                    src_bucket=src_bucket,
                    src_zone=src_zone,
                    dst_bucket=dst_bucket,
                    dest_zone=dest_zone,
                )
                if delete_src:
                    self.connection(src_zone).Object(src_bucket, src_file_path).delete()

            # update empty_folders AVU
            res_id = "/".join(dest_path.split("/")[:1])
            for empty_folder in self._empty_folders(res_id, filter=src_path):
                new_folder = empty_folder.replace(src_path, dest_path)
                self.remove_folder(res_id, empty_folder, AVU_only=True)
                self.create_folder(res_id, new_folder)

    def moveFile(self, src_path, dest_path):
        """
        Parameters:
        :param
        src_path: the object or prefix name to be moved from.
        dest_path: the object or prefix name to be moved to
        moveFile() moves/renames an S3 object (file) or prefix (directory) to another object or prefix
        """
        self.copyFiles(src_path, dest_path, delete_src=True)

    def save_md5_manifest(self, resource_id):
        """
        save md5 manifest file for the resource
        :param resource_id: the resource id
        """
        bucket_name, zone = bucket_and_zone(resource_id)
        bucket = self.connection(zone).Bucket(bucket_name)
        checksums = []
        strip_length = len(resource_id + "/")
        for file in bucket.objects.filter(Prefix=os.path.join(resource_id, "data")):
            checksums.append({file.key[strip_length:]: file.e_tag.strip('"')})
        with tempfile.NamedTemporaryFile() as f:
            for checksum in checksums:
                f.write(f"{list(checksum.values())[0]}    {list(checksum.keys())[0]}\n".encode())
            f.flush()
            self.saveFile(f.name, f"{resource_id}/manifest-md5.txt")

    def saveFile(self, src_local_file, dest_s3_bucket_path):
        """
        Parameters:
        :param
        src_local_file: the temporary file name in local disk to be uploaded from.
        dest_s3_bucket_path: the data object path in S3 to be uploaded to
        """
        dst_bucket, dst_zone = bucket_and_zone(dest_s3_bucket_path)
        try:
            self.connection(dst_zone).Bucket(dst_bucket).upload_file(src_local_file, dest_s3_bucket_path)
        except ClientError as e:
            if "XMinioAdminBucketQuotaExceeded" in str(e):
                raise QuotaException(
                    "Bucket quota exceeded. Please contact your system administrator."
                )
            raise e

    def checksum(self, s3_bucket_name):
        """
        Compute/Update checksum of file object and return the checksum
        :param s3_bucket_name: the data object name with full collection path in order to locate
        data object from current working directory
        :return: checksum of the file object
        """
        bucket, zone = bucket_and_zone(s3_bucket_name)
        s3_object = self.connection(zone).Object(bucket, s3_bucket_name)
        return s3_object.e_tag.strip('"')

    def download_file(self, s3_bucket_name, local_file_path):
        """
        Download file from S3 bucket to local file path
        :param s3_bucket_name: the data object name with full collection path in order to locate data object from
        current working directory
        :param local_file_path: the local file path to download the file to
        """
        bucket, zone = bucket_and_zone(s3_bucket_name)
        self.connection(zone).Bucket(bucket).download_file(s3_bucket_name, local_file_path)

    def signed_url(self, name, **kwargs):
        return super().url(name.strip("/"), kwargs)

    def url(self, name, url_download=False, zipped=False, aggregation=False):
        reverse_url = reverse("rest_download", kwargs={"path": name})
        query_params = {
            "url_download": url_download,
            "zipped": zipped,
            "aggregation": aggregation,
        }
        return reverse_url + "?" + urlencode(query_params)

    def isDir(self, path):
        try:
            self.listdir(path)
        except SessionException:
            return False
        return True

    def isFile(self, path):
        src_bucket, src_zone = bucket_and_zone(path)
        try:
            self.connection(src_zone).Object(src_bucket, path).load()
            return True
        except Exception:
            # TODO check if something went wrong vs not found
            return False

    def new_quota_holder(self, resource_id, new_quota_holder_id):
        """
        Moves data across zones if necessary.
        :param resource_id: the resource id
        :param new_quota_holder_id: the id of the new quota holder
        :return: None
        """
        src_bucket, src_zone = bucket_and_zone(resource_id)
        dst_bucket, dest_zone = quota_holder_bucket_and_zone(new_quota_holder_id)

        if src_zone == dest_zone:
            # Nothing to move if in the same zone
            return

        bucket = self.connection(src_zone).Bucket(src_bucket)
        files_to_delete = []
        for file in bucket.objects.filter(Prefix=resource_id):
            self._copy_object(file.key, file.key, src_bucket, src_zone, dst_bucket, dest_zone)
            files_to_delete.append(file.key)

        for src_file_path in files_to_delete:
            self.connection(src_zone).Object(src_bucket, src_file_path).delete()

    def _streaming_copy(
        self,
        src_path,
        dest_path,
        src_bucket,
        src_zone,
        dst_bucket,
        dest_zone,
    ):
        """Copy an object from src_path to dest_path."""
        self._copy_object(src_path, dest_path, src_bucket, src_zone, dst_bucket, dest_zone)

    @staticmethod
    def _same_endpoint(src_zone, dest_zone):
        """True when both zones are served by the same endpoint with the same credentials, so the source-zone
        client can copy server side into the destination bucket."""
        if src_zone == dest_zone:
            return True
        src_config = get_zone_config(src_zone)
        dest_config = get_zone_config(dest_zone)
        return (src_config.aws_s3_endpoint_url.rstrip("/") == dest_config.aws_s3_endpoint_url.rstrip("/")
                and src_config.aws_access_key_id == dest_config.aws_access_key_id)

    @staticmethod
    def _managed_copy(client, copy_source, dst_bucket, dest_path, multipart_threshold):
        """Copy server side via boto3 client.copy(), which switches to multipart UploadPartCopy for objects of
        multipart_threshold bytes or more."""
        client.copy(
            copy_source,
            dst_bucket,
            dest_path,
            SourceClient=client,
            Config=TransferConfig(multipart_threshold=multipart_threshold),
        )

    @staticmethod
    def _is_copy_size_cap_error(error):
        """True when CopyObject was rejected for exceeding the AWS 5GB copy source cap."""
        details = error.response.get("Error", {})
        return (details.get("Code") == "InvalidRequest"
                and "maximum allowable size for a copy source" in details.get("Message", ""))

    def _copy_object(self, src_path, dest_path, src_bucket, src_zone, dst_bucket, dest_zone):
        """
        Copy an object from src_bucket/src_path to dst_bucket/dest_path.

        Zones on the same endpoint copy server side, using the destination zone's copy_method:
        "copy_object" issues a single CopyObject (GCS has no 5GB cap and does not implement UploadPartCopy);
        "managed_copy" uses boto3 client.copy(), which switches to multipart UploadPartCopy at
        multipart_copy_threshold (AWS caps CopyObject at 5GB). AWS-backed zones should be configured to
        set "copy_method" to "managed_copy"; if one is left at "copy_object" and a copy is rejected
        with AWS's size-cap error, it is retried as a managed multipart copy as a safety net
        (other S3-compatible stores may word that error differently).
        Zones on different endpoints (e.g. GCS <-> AWS) cannot copy server side, so the object is streamed
        from the source to the destination.
        """
        copy_source = {"Bucket": src_bucket, "Key": src_path}
        try:
            if self._same_endpoint(src_zone, dest_zone):
                client = self.connection(src_zone).meta.client
                dest_config = get_zone_config(dest_zone)
                if dest_config.copy_method == "managed_copy":
                    self._managed_copy(client, copy_source, dst_bucket, dest_path,
                                       dest_config.multipart_copy_threshold)
                else:
                    try:
                        client.copy_object(Bucket=dst_bucket, Key=dest_path, CopySource=copy_source)
                    except ClientError as e:
                        if not self._is_copy_size_cap_error(e):
                            raise
                        # AWS caps CopyObject at 5GB; GCS has no cap, so this error only occurs on AWS-like
                        # backends, which implement UploadPartCopy. Fall back to a managed multipart copy, with
                        # the threshold capped so the retry cannot be a single CopyObject that fails again.
                        logger.warning(
                            "CopyObject size cap hit copying into zone '%s', retrying with a managed multipart "
                            "copy. Set copy_method='managed_copy' in the zone config to skip the failed attempt.",
                            dest_zone,
                        )
                        self._managed_copy(client, copy_source, dst_bucket, dest_path,
                                           min(dest_config.multipart_copy_threshold, COPY_OBJECT_MAX_SIZE))
            else:
                src_obj = self.connection(src_zone).Object(src_bucket, src_path)
                dst_bucket_obj = self.connection(dest_zone).Bucket(dst_bucket)
                with src_obj.get()['Body'] as body:
                    dst_bucket_obj.upload_fileobj(body, dest_path)
        except ClientError as e:
            if "XMinioAdminBucketQuotaExceeded" in str(e):
                raise QuotaException(
                    "Bucket quota exceeded. Please contact your system administrator."
                )
            raise e
