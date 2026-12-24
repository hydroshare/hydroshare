"""
WSGI config for HydroShare project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/1.8/howto/deployment/wsgi/
"""

import os
import sys

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "hydroshare.settings")

# Gunicorn's gevent worker patches sockets before loading this module.
gevent_monkey = sys.modules.get("gevent.monkey")
if gevent_monkey is not None and gevent_monkey.is_module_patched("socket"):
    from grpc.experimental import gevent as grpc_gevent

    grpc_gevent.init_gevent()

application = get_wsgi_application()
