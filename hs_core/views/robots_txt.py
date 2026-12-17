from django.conf import settings
from django.contrib.sites.models import Site
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_safe

from hs_core.hydroshare.utils import request_site_url

CRAWL_DELAY = 5

# Disallowed for every crawler.
DEFAULT_DISALLOWED = [
    "/o/",
    "/accounts/login/",
    "/django_irods/download/",
    "/sign-up/",
    "/tracking/applaunch/",
]

# Disallowed, in addition to DEFAULT_DISALLOWED, for the bulk crawlers below. User-initiated
# agents are not listed, so they can still use the API and download files.
BULK_CRAWLER_DISALLOWED = [
    "/hsapi",
    "/resource/*/data/contents/",
    "/django_s3/",
    "/django_irods/",
]

# Training, resale and undisclosed-purpose crawlers, plus commerce agents, from
# https://botpolicy.org (list version 2.2, 7 December 2026). AI search crawlers, live fetchers
# and general-purpose agents (Claude-Agent, Google-Agent, GrokAgent) are intentionally absent.
BULK_CRAWLERS = [
    # Training
    "AI2Bot",
    "Amazonbot",
    "Applebot-Extended",
    "BeansLLM-CorpusBot",
    "Bytespider",
    "CCBot",
    "ClaudeBot",
    "CogBot",
    "Cotoyogi",
    "ElevenlabsCrawler",
    "FacebookBot",
    "Google-CloudVertexBot",
    "Google-Extended",
    "GPTBot",
    "Grok",
    "ICC-Crawler",
    "KimiBot",
    "Meta-ExternalAgent",
    "MistralAI-Training",
    "PrompsitCrawler",
    "Reflectionbot",
    "SBIntuitionsBot",
    "Seznam-Extended",
    "Timpibot",
    "YandexAdditional",
    "YandexAdditionalBot",
    # Resale and crawlers for hire
    "AgentDataBot",
    "ApifyWebsiteContentCrawler",
    "BixelBot",
    "BreezaroBot",
    "ChathiveCrawler",
    "Cloudflare-AI-Search-External",
    "CloudflareBrowserRenderingCrawler",
    "DataEnricher",
    "Diffbot",
    "DigitalOceanGradientAICrawler",
    "Element451Bot",
    "Enivei-Build",
    "FirecrawlAgent",
    "ImagesiftBot",
    "LCC",
    "omgili",
    "panscient.com",
    "SemrushBot-OCOB",
    "SemrushBot-SWA",
    "VelenPublicWebCrawler",
    "voltron",
    "webzio",
    "Webzio-Extended",
    "ZanistaBot",
    # Commerce agents
    "AmazonBuyForMe",
    "HarkBot",
    "Nava",
    "RyeBot",
    # Purpose not disclosed
    "cohere-ai",
    "iaskspider",
]


@require_safe
def robots_txt(request):
    site_url = request_site_url(request)
    context = {
        "allow_crawling": settings.ALLOW_WEB_CRAWLING,
        "crawl_delay": CRAWL_DELAY,
        "default_disallowed": DEFAULT_DISALLOWED,
        "bulk_crawlers": BULK_CRAWLERS,
        "bulk_crawler_disallowed": DEFAULT_DISALLOWED + BULK_CRAWLER_DISALLOWED,
        "site_domain": Site.objects.get_current().domain,
        "sitemap_url": site_url + "/sitemap.xml",
        "llms_url": site_url + "/llms.txt",
    }
    content = render_to_string("robots.txt", context).strip() + "\n"
    return HttpResponse(content, content_type="text/plain")
