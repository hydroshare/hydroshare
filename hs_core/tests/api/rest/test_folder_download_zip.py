import json
import os
import tempfile
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.urls import reverse
from rest_framework import status

from hs_core.hydroshare import resource
from .base import HSRESTTestCase
from datetime import date


class TestPublicZipEndpoint(HSRESTTestCase):
    def setUp(self):
        super(TestPublicZipEndpoint, self).setUp()

        self.tmp_dir = tempfile.mkdtemp()

        # Make a text file
        self.txt_file_name = 'text.txt'
        self.txt_file_path = os.path.join(self.tmp_dir, self.txt_file_name)
        txt = open(self.txt_file_path, 'w')
        txt.write("Hello World\n")
        txt.close()

        self.raster_file_name = 'cea.tif'
        self.raster_file_path = 'hs_core/tests/data/cea.tif'

        self.rtype = 'CompositeResource'
        self.title = 'My Test resource'
        res = resource.create_resource(self.rtype,
                                       self.user,
                                       self.title,
                                       unpack_file=False)

        self.pid = res.short_id
        self.resources_to_delete.append(self.pid)

        # create a folder 'foo'
        url = str.format('/hsapi/resource/{}/folders/foo/', self.pid)
        self.client.put(url, {})

        # put a file 'test.txt' into folder 'foo'
        url2 = str.format('/hsapi/resource/{}/files/foo/', self.pid)
        params = {'file': ('text.txt',
                           open(self.txt_file_path, 'rb'),
                           'text/plain')}
        self.client.post(url2, params)

        # put a file 'cea.tif' into folder 'foo'
        url3 = str.format('/hsapi/resource/{}/files/foo/', self.pid)
        params = {'file': (self.raster_file_name,
                           open(self.raster_file_path, 'rb'),
                           'image/tiff')}
        self.client.post(url3, params)

    def test_folder_download_rest(self):
        zip_download_url = "/django_s3/rest_download/{pid}/data/contents/foo"\
                           .format(pid=self.pid)

        response = self.client.get(zip_download_url, format="json", follow=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = json.loads(response.content.decode())
        task_id = response_json["task_id"]
        download_path = response_json["download_path"]
        self.assertTrue(len(task_id) > 0, msg='ensure a task_id is returned for async zipping')
        download_split = download_path.split("/")
        date_folder = (date.today()).strftime('%Y-%m-%d')
        self.assertEqual("django_s3", download_split[1])
        self.assertEqual("rest_download", download_split[2])
        self.assertEqual("zips", download_split[3])
        self.assertEqual(date_folder, download_split[4])
        # index 5 is the random folder
        self.assertEqual(self.pid, download_split[6])
        self.assertEqual("data", download_split[7])
        self.assertEqual("contents", download_split[8])
        self.assertEqual("foo.zip", download_split[9])
        response = self.client.get(zip_download_url, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response_json = json.loads(response.content.decode())
        self.assertNotEqual(response_json["download_path"].split("/")[5], download_split[5])

    def test_folder_download_resource_url(self):
        resource_file_url = "/resource/{}/data/contents/foo/".format(self.pid)

        response = self.client.get(resource_file_url, format="json", follow=True)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.redirect_chain), 1)
        redirect_location = urlsplit(response.redirect_chain[0][0])
        self.assertEqual(
            redirect_location.path,
            reverse(
                "rest_download",
                kwargs={"path": "{}/data/contents/foo".format(self.pid)},
            ),
        )

        response_json = json.loads(response.content.decode())
        self.assertTrue(response_json["task_id"])
        self.assertTrue(
            response_json["download_path"].startswith(
                "/django_s3/rest_download/zips/"
            )
        )

    def test_file_download_resource_url_redirects_to_rest_download(self):
        resource_file_url = "/resource/{}/data/contents/foo/text.txt/".format(
            self.pid
        )

        response = self.client.get(resource_file_url)

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        redirect_location = urlsplit(response["Location"])
        self.assertEqual(
            redirect_location.path,
            reverse(
                "rest_download",
                kwargs={"path": "{}/data/contents/foo/text.txt".format(self.pid)},
            ),
        )
        redirect_query = parse_qs(redirect_location.query)
        self.assertEqual(redirect_query["zipped"], ["False"])
        self.assertEqual(redirect_query["aggregation"], ["False"])

    def test_file_download_redirect_uses_direct_download_expiry(self):
        rest_download_url = reverse(
            "rest_download",
            kwargs={"path": "{}/data/contents/foo/text.txt".format(self.pid)},
        )

        response = self.client.get(rest_download_url)

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        query = parse_qs(urlsplit(response["Location"]).query)
        self.assertEqual(
            query["X-Amz-Expires"],
            [str(settings.DOWNLOAD_PRESIGNED_URL_EXPIRY_SECONDS)],
        )

    def test_unauthorized_resource_file_download_is_rejected_by_rest_download(self):
        resource_file_url = "/resource/{}/data/contents/foo/text.txt/".format(
            self.pid
        )
        self.client.force_authenticate(user=None)

        response = self.client.get(resource_file_url, follow=True)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(len(response.redirect_chain), 1)

    def test_missing_resource_returns_404_from_both_download_routes(self):
        resource_file_url = "/resource/missingresource/data/contents/file.txt/"
        rest_download_url = reverse(
            "rest_download",
            kwargs={"path": "missingresource/data/contents/file.txt"},
        )

        resource_response = self.client.get(resource_file_url, follow=True)
        rest_download_response = self.client.get(rest_download_url)

        self.assertEqual(resource_response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(len(resource_response.redirect_chain), 1)
        self.assertEqual(rest_download_response.status_code, status.HTTP_404_NOT_FOUND)
