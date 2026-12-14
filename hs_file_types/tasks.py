import logging
import os
import time

from django.conf import settings
from django.core.cache import cache

from hs_core.hydroshare.utils import get_resource_by_shortkey
from hydroshare.hydrocelery import app as celery_app

from hs_file_types.timeseries_cache import cache_dir, cache_key, evict, install, is_ready
from hs_file_types.timeseries_status import (STATUS_TTL, clear_status, get_status, is_stale, lock_key,
                                             set_status)

logger = logging.getLogger(__name__)

PROGRESS_INTERVAL = 0.25
TICK_INTERVAL = 5


def key_for(resource, sqlite_res_file):
    version = sqlite_res_file.checksum or sqlite_res_file.modified_time
    return cache_key(resource.short_id, sqlite_res_file.storage_path, version)


def ensure_build(resource, sqlite_res_file, retry=False):
    """Return (cache key, build status); status is None once the cache entry is ready."""
    key = key_for(resource, sqlite_res_file)
    if is_ready(key):
        return key, None

    status = get_status(key)
    if status and (is_stale(status, time.time()) or (retry and status.get('stage') == 'failed')):
        clear_status(key)
        status = None

    if status is None and cache.add(lock_key(key), 1, STATUS_TTL):
        size = sqlite_res_file.size
        set_status(key, stage='queued', bytes_done=0, bytes_total=size, value_count=None,
                   started_at=time.time(), error=None)
        build_timeseries_cache.apply_async(args=[resource.short_id, sqlite_res_file.storage_path, key, size])
    return key, get_status(key) or {'stage': 'queued'}


class _Throttled:
    """Calls fn at most once per interval; flush() forces the last call."""

    def __init__(self, fn, interval):
        self.fn = fn
        self.interval = interval
        self.last = 0

    def __call__(self, force=False):
        now = time.monotonic()
        if force or now - self.last >= self.interval:
            self.last = now
            self.fn()


@celery_app.task(ignore_result=True)
def build_timeseries_cache(resource_id, storage_path, key, size):
    try:
        resource = get_resource_by_shortkey(resource_id)
        os.makedirs(cache_dir(key), exist_ok=True)
        part = os.path.join(cache_dir(key), 'download.part')

        copied = [0]
        report = _Throttled(lambda: set_status(key, stage='copying', bytes_done=copied[0], bytes_total=size),
                            PROGRESS_INTERVAL)

        def on_bytes(n):
            copied[0] += n
            report()

        report(force=True)
        resource.get_s3_storage().download_file(storage_path, part, callback=on_bytes)
        report(force=True)

        tick = _Throttled(lambda: set_status(key), TICK_INTERVAL)
        install(part, key, lambda stage, **fields: set_status(key, stage=stage, **fields), on_tick=tick)
        clear_status(key)
        evict(settings.TIMESERIES_CACHE_MAX_BYTES, keep=key)
    except Exception as ex:
        logger.exception('Time series cache build failed for %s', storage_path)
        set_status(key, stage='failed', error=str(ex)[:300] or ex.__class__.__name__)
