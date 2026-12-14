import re

from django.http import HttpResponse
from django.conf import settings
from django.utils.deprecation import MiddlewareMixin


class HSClientMiddleware(MiddlewareMixin):
    """Default middleware for checking if a request is made from deprecated versions of hsclient

    HS>3.0 is only compatible with hsclient>=1.1.6
    The version of hsclient is passed in the user agent request header
    """

    def process_response(self, request, response):
        # https://github.com/hydroshare/hsclient/blob/1.1.6/hsclient/hydroshare.py#L1331
        # if a request is made from hsclient, it should contain a user-agent header like '... (hsclient 1.1.6)'
        if 'hsclient' in request.META.get('HTTP_USER_AGENT', ''):
            # parse the version number from the user-agent header
            request_version_string = '0.0.0'
            try:
                # extract the version number from the user-agent header
                request_version_string = request.META.get('HTTP_USER_AGENT', '').split('hsclient ')[1].split(')')[0]
            except IndexError:
                pass
            # check if the version is less than allowed version
            min_version_string = getattr(settings, 'HSCLIENT_MIN_VERSION', '1.1.6')
            min_version = tuple(map(int, min_version_string.split('.')))
            request_version = tuple(map(int, request_version_string.split('.')))
            if request_version < min_version:
                response = HttpResponse(status=400)
                message = f'Version {request_version_string} is deprecated. \
                    Please upgrade hsclient to version {min_version_string} or later'
                response.content = message
        return response


class RobotsIndexMiddleware(MiddlewareMixin):
    """Keep HTML pages out of search indexes unless indexing is enabled by deployment config."""

    def process_response(self, request, response):
        if settings.ROBOTS_INDEX_HTML:
            return response

        if request.path.startswith(settings.ROBOTS_EXCLUDED_PATHS):
            return response

        content_type = response.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if content_type == "text/html":
            response["X-Robots-Tag"] = "noindex"

        return response


class CrossOriginIsolationMiddleware:
    """Cross-origin isolate resource landing pages so the time series viewer can use SharedArrayBuffer."""

    LANDING_PAGE = re.compile(r'^/resource/[A-Za-z0-9]+/?$')
    # Embedded in the landing page, so it must opt into the same embedder policy.
    EMBEDDED_PAGE = re.compile(r'^/publication-agreement/?$')

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if self.LANDING_PAGE.match(request.path):
            response.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
            response.setdefault('Cross-Origin-Embedder-Policy', 'credentialless')
        elif self.EMBEDDED_PAGE.match(request.path):
            response.setdefault('Cross-Origin-Embedder-Policy', 'credentialless')
        return response
