import logging
import math
from dataclasses import dataclass
from functools import lru_cache

import redis
from django.conf import settings
from django.http import HttpResponse

logger = logging.getLogger(__name__)

_TOKEN_BUCKET_SCRIPT = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) + tonumber(now_parts[2]) / 1000000
local values = redis.call('HMGET', KEYS[1], 'tokens', 'last_updated')
local tokens = tonumber(values[1])
local last = tonumber(values[2])
if not values[1] and not values[2] then
    tokens = capacity
    last = now
elseif not tokens or not last then
    return redis.error_reply('Invalid anonymous download budget state')
end
now = math.max(now, last)
tokens = math.min(capacity, tokens + (now - last) * rate)

local result = 0
if cost > capacity then
    result = 2
elseif tokens < cost then
    result = 1
else
    tokens = tokens - cost
end
redis.call('HSET', KEYS[1], 'tokens', string.format('%.17g', tokens),
           'last_updated', string.format('%.17g', now))
return {result, string.format('%.17g', tokens)}
"""


@dataclass(frozen=True)
class BudgetResult:
    resource: str
    capacity: float
    refill_rate: float
    remaining: float
    cost: float
    result: int

    @property
    def reset(self):
        return math.ceil(max(0, self.capacity - self.remaining) / self.refill_rate)

    @property
    def retry_after(self):
        return math.ceil(max(0, self.cost - self.remaining) / self.refill_rate)

    def add_headers(self, response):
        response["RateLimit-Limit"] = str(math.floor(self.capacity))
        response["RateLimit-Remaining"] = str(math.floor(self.remaining))
        response["RateLimit-Reset"] = str(self.reset)
        response["RateLimit-Resource"] = self.resource
        response["Cache-Control"] = "private, no-store"
        return response

    def rejection(self):
        if self.result == 2:
            response = HttpResponse(
                "This file exceeds the anonymous download limit. Sign in to download it.",
                status=413,
                content_type="text/plain",
            )
        else:
            response = HttpResponse(
                "The anonymous download limit has been reached. Sign in to remove the limit.",
                status=429,
                content_type="text/plain",
            )
            response["Retry-After"] = str(self.retry_after)
        return self.add_headers(response)


@lru_cache(maxsize=4)
def _redis_client(url):
    return redis.Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)


def charge_budget(resource, cost):
    config = settings.ANONYMOUS_DOWNLOAD_BUDGETS[resource]
    capacity = config["capacity"]
    refill_rate = config["refill_rate"]
    if (not math.isfinite(capacity) or capacity <= 0
            or (resource == "requests" and capacity < 1)
            or not math.isfinite(refill_rate) or refill_rate <= 0
            or not math.isfinite(cost) or cost < 0):
        raise ValueError("Anonymous download budget capacity, refill rate, or cost is invalid")

    url = settings.ANONYMOUS_DOWNLOAD_REDIS_URL
    if url is None:
        url = settings.CACHES["default"]["LOCATION"]
        if isinstance(url, (list, tuple)):
            url = url[0]
    key = f"{settings.ANONYMOUS_DOWNLOAD_BUDGET_KEY_PREFIX}:{resource}"
    result, remaining = _redis_client(url).eval(
        _TOKEN_BUCKET_SCRIPT, 1, key, capacity, refill_rate, cost
    )
    return BudgetResult(resource, capacity, refill_rate, float(remaining), cost, result)


def unavailable_response():
    logger.exception("Anonymous download budget Redis is unavailable")
    response = HttpResponse(
        "Anonymous downloads are temporarily unavailable. Sign in to download.",
        status=503,
        content_type="text/plain",
    )
    response["Cache-Control"] = "private, no-store"
    return response
