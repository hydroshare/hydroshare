# -*- coding: utf-8 -*-

"""
Prevent web-crawlers from crawling development sites via robots.txt

Note: This command is only called during local development setup (local-dev-first-start-only.sh).
Cloud deployments rely solely on the RobotsIndexMiddleware's X-Robots-Tag: noindex header.
"""

from django.core.management.base import BaseCommand
from django.contrib.sites.models import Site
from django.conf import settings
from robots.models import Url, Rule


class Command(BaseCommand):
    help = "Disallow crawling on development sites unless HTML noindex headers are enabled."

    def add_arguments(self, parser):

        # a list of urls to disable
        parser.add_argument('disallowed_urls', nargs='*', type=str)

    def handle(self, *args, **options):
        if not settings.ROBOTS_INDEX_HTML:
            # When NOT indexing (beta/dev environment), remove the blanket "Disallow: /"
            # This allows crawlers to visit pages so they can see the middleware's
            # X-Robots-Tag: noindex header, which prevents indexing while still allowing
            # crawlers to understand the site structure.
            root_urls = Url.objects.filter(pattern="/")
            rules = Rule.objects.filter(
                sites__in=Site.objects.all(), disallowed__in=root_urls
            ).distinct()
            for rule in rules:
                rule.disallowed.remove(*root_urls)
            return

        # django-robots model definitions:
        # https://github.com/jazzband/django-robots/blob/5.0/src/robots/models.py
        r = Rule()
        r.robot = "*"
        r.crawl_delay = 5
        r.save()  # extra save here is necessary to do r.disallowed later
        r.sites.set(Site.objects.all())

        if len(options['disallowed_urls']) > 0:  # an array of urls to disable.
            for url in options['disallowed_urls']:
                try:
                    u = Url()
                    u.pattern = url
                    u.save()
                    r.disallowed.add(u)
                except Exception:
                    print(f"Disallow url: {url} failed.")
                    raise
        else:
            u = Url()
            u.pattern = "/"
            u.save()
            r.disallowed.add(u)
        r.save()
