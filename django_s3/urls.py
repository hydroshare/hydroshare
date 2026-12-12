from django.urls import re_path, path

from django_s3.views import website_download, rest_check_task_status, rest_download, download_verify, CustomTusUpload

urlpatterns = [
    # Keep this before the catch-all download route.
    path('download/verify', download_verify, name='download_verify'),
    # for download request from resource landing page
    re_path(r'^download/(?P<path>.*)$', website_download, name='django_s3_download'),
    # for download request from REST API
    re_path(r'^rest_download/(?P<path>.*)$', rest_download, name='rest_download'),
    # for REST API poll
    re_path(r'^rest_check_task_status/(?P<task_id>[A-z0-9\-]+)$',
            rest_check_task_status,
            name='rest_check_task_status'),

    path("tus/", CustomTusUpload.as_view(), name='tus_upload'),
    path("tus/<uuid:resource_id>", CustomTusUpload.as_view(), name='tus_upload_chunks'),
]
