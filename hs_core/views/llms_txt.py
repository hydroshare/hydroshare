from django.conf import settings
from django.http import Http404, HttpResponse
from django.template.loader import render_to_string
from django.views.decorators.http import require_safe

from hs_core.hydroshare.utils import request_site_url


@require_safe
def llms_txt(request):
    if not settings.ALLOW_WEB_CRAWLING:
        raise Http404
    content = render_to_string("llms.txt", {"site_url": request_site_url(request)}).strip() + "\n"
    return HttpResponse(content, content_type="text/plain; charset=utf-8")
