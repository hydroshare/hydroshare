from django.test import TestCase, override_settings


class TestRobotsTxt(TestCase):

    @override_settings(ALLOW_WEB_CRAWLING=False)
    def test_disallows_everything_when_crawling_not_allowed(self):
        response = self.client.get("/robots.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain")
        self.assertEqual(
            response.content.decode(),
            "User-agent: *\nDisallow: /\nCrawl-delay: 5\n",
        )

    @override_settings(ALLOW_WEB_CRAWLING=True)
    def test_default_group_leaves_downloads_and_api_open(self):
        response = self.client.get("/robots.txt")
        self.assertEqual(response.status_code, 200)
        default_group = response.content.decode().split("\n\n")[0]
        self.assertIn("User-agent: *", default_group)
        self.assertIn("Disallow: /django_irods/download/", default_group)
        self.assertNotIn("Disallow: /hsapi", default_group)
        self.assertNotIn("/resource/*/data/contents/", default_group)
        self.assertNotIn("Disallow: /django_s3/", default_group)

    @override_settings(ALLOW_WEB_CRAWLING=True)
    def test_bulk_crawlers_are_disallowed_from_downloads_and_api(self):
        response = self.client.get("/robots.txt")
        bulk_group = response.content.decode().split("\n\n")[1]
        for agent in ("GPTBot", "ClaudeBot", "CCBot", "Bytespider", "RyeBot"):
            self.assertIn(f"User-agent: {agent}\n", bulk_group)
        for agent in ("Claude-Agent", "Google-Agent", "Claude-User", "ChatGPT-User", "PerplexityBot"):
            self.assertNotIn(f"User-agent: {agent}\n", bulk_group)
        for path in ("/hsapi", "/resource/*/data/contents/", "/django_s3/", "/django_irods/"):
            self.assertIn(f"Disallow: {path}\n", bulk_group)
        # the bulk crawlers are no more permissive than the default group
        self.assertIn("Disallow: /accounts/login/\n", bulk_group)

    @override_settings(ALLOW_WEB_CRAWLING=True)
    def test_includes_host_and_sitemap(self):
        content = self.client.get("/robots.txt").content.decode()
        self.assertIn("\nHost: ", content)
        self.assertIn("/sitemap.xml\n", content)

    @override_settings(ALLOW_WEB_CRAWLING=True)
    def test_sitemap_uses_the_scheme_of_the_request(self):
        secure = self.client.get("/robots.txt", secure=True).content.decode()
        self.assertRegex(secure, r"\nSitemap: https://\S+/sitemap\.xml\n")
        insecure = self.client.get("/robots.txt").content.decode()
        self.assertRegex(insecure, r"\nSitemap: http://\S+/sitemap\.xml\n")

    def test_post_not_allowed(self):
        self.assertEqual(self.client.post("/robots.txt").status_code, 405)
