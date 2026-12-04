
from unittest import TestCase

from django.contrib.sites.models import Site
from django.core.management import call_command
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase as DjangoTestCase, override_settings
from robots.models import Rule, Url

from hs_core.middleware import RobotsNoIndexMiddleware
from hs_core.robots import RobotFilter


class MockRequest(object):
    def __init__(self):
        self.data = {}
        self.META = {}

    def __get__(self, obj):
        return self.data[obj]

    def __set__(self, obj, value):
        self.data[obj] = value


class TestRobots(TestCase):

    def setUp(self):

        # define a set of webcrawler and browser user-agents
        self.agents = [
            ('Mozilla/5.0 (compatible; bingbot/2.0; '
             '+http://www.bing.com/bingbot.htm)', False),
            ('Googlebot/2.1 (+http://www.googlebot.com/bot.html)', False),
            ('Mozilla/5.0 (compatible; Yahoo! Slurp; '
             'http://help.yahoo.com/help/us/ysearch/slurp)', False),
            ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_7_2) '
             'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/27.0.1453.93 Safari/537.36', True),
            ('Mozilla/5.0 (Macintosh; U; Intel Mac OS X 10_6_6; en-US) '
             'AppleWebKit/533.20.25 (KHTML, like Gecko) Version/5.0.4 Safari/533.20.27', True),
            ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10.8; rv:21.0) Gecko/20100101 '
             'Firefox/21.0', True),
            ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
             'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/46.0.2486.0 Safari/537.36 '
             'Edge/13.10586', True)
        ]

    def test_is_human(self):
        request = MockRequest()
        self.robot = RobotFilter(request)
        for agent, is_human in self.agents:
            request.headers = {'user-agent': agent}
            self.robot.process_request(request)
            self.assertTrue(request.is_human == is_human)


class TestRobotsNoIndexMiddleware(SimpleTestCase):

    @override_settings(ROBOTS_NOINDEX_HTML=True)
    def test_adds_noindex_to_html_pages(self):
        request = RequestFactory().get("/resource/example/")
        response = HttpResponse()
        middleware = RobotsNoIndexMiddleware(lambda request: response)

        result = middleware.process_response(request, response)

        self.assertEqual(result["X-Robots-Tag"], "noindex")

    @override_settings(ROBOTS_NOINDEX_HTML=True)
    def test_leaves_api_and_non_html_responses_unchanged(self):
        middleware = RobotsNoIndexMiddleware(lambda request: HttpResponse())
        cases = [
            ("/hsapi/resource/", "text/html"),
            ("/hsapi2/resource/", "text/html"),
            ("/django_s3/rest_download/file/", "text/html"),
            ("/resource/example/download/", "application/zip"),
        ]

        for path, content_type in cases:
            with self.subTest(path=path):
                request = RequestFactory().get(path)
                response = HttpResponse(content_type=content_type)
                result = middleware.process_response(request, response)
                self.assertNotIn("X-Robots-Tag", result)

    @override_settings(ROBOTS_NOINDEX_HTML=False)
    def test_does_not_add_noindex_when_disabled(self):
        request = RequestFactory().get("/resource/example/")
        response = HttpResponse()
        middleware = RobotsNoIndexMiddleware(lambda request: response)

        result = middleware.process_response(request, response)

        self.assertNotIn("X-Robots-Tag", result)


class TestPreventWebCrawlingCommand(DjangoTestCase):

    @override_settings(ROBOTS_USE_SITEMAP=False)
    def test_robots_txt_does_not_advertise_sitemap_when_disabled(self):
        response = self.client.get("/robots.txt")

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Sitemap:")

    @override_settings(ROBOTS_USE_SITEMAP=True)
    def test_robots_txt_advertises_sitemap_when_enabled(self):
        response = self.client.get("/robots.txt")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Sitemap:")

    @override_settings(ROBOTS_NOINDEX_HTML=True)
    def test_removes_root_disallow_and_keeps_specific_rules(self):
        site = Site.objects.create(domain="beta.example.org", name="Beta")
        root_url = Url.objects.create(pattern="/")
        api_url = Url.objects.create(pattern="/hsapi/")
        rule = Rule(robot="*", crawl_delay=5)
        rule.save()
        rule.sites.add(site)
        rule.disallowed.add(root_url, api_url)

        call_command("prevent_web_crawling")

        self.assertFalse(rule.disallowed.filter(pattern="/").exists())
        self.assertTrue(rule.disallowed.filter(pattern="/hsapi/").exists())
