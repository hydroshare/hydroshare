from django.test import TestCase

DOWNLOAD_ENDPOINTS = (
    "/resource/{id}/",
    "/resource/{id}/files/{pathname}/",
    "/resource/{id}/scimeta/",
    "/scimeta/{id}/",
    "/resource/{id}/map/",
)


class TestApiDocsDownloadRateLimit(TestCase):

    def setUp(self):
        response = self.client.get("/hsapi/.json")
        self.assertEqual(response.status_code, 200)
        self.paths = response.json()["paths"]

    def test_download_endpoints_document_429(self):
        for path in DOWNLOAD_ENDPOINTS:
            operation = self.paths[path]["get"]
            self.assertIn("429", operation["responses"], path)
            description_429 = operation["responses"]["429"]["description"]
            self.assertIn("Retry-After", description_429, path)
            self.assertIn("sign in", description_429, path)

    def test_download_endpoints_explain_where_the_429_comes_from(self):
        for path in DOWNLOAD_ENDPOINTS:
            description = self.paths[path]["get"]["description"]
            self.assertIn("redirects to the download", description, path)
            self.assertIn("may return HTTP 429", description, path)

    def test_endpoints_that_do_not_download_do_not_document_429(self):
        for path in ("/resource/{id}/files/", "/resource/{id}/sysmeta/"):
            self.assertNotIn("429", self.paths[path]["get"]["responses"], path)
