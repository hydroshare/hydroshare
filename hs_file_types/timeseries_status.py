"""Progress of time series cache builds, shared between web and worker processes through the Django cache."""
import time

from django.core.cache import cache

STATUS_TTL = 24 * 3600
STALE_AFTER = 60


def _status_key(key):
    return f'tsbuild-status:{key}'


def lock_key(key):
    return f'tsbuild-lock:{key}'


def get_status(key):
    return cache.get(_status_key(key))


def set_status(key, **fields):
    status = cache.get(_status_key(key)) or {}
    status.update(fields)
    status['updated_at'] = time.time()
    cache.set(_status_key(key), status, STATUS_TTL)


def clear_status(key):
    cache.delete_many([_status_key(key), lock_key(key)])


def is_stale(status, now):
    return status.get('stage') != 'failed' and now - status.get('updated_at', 0) > STALE_AFTER
