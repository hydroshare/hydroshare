# Configuring a Developer Environment

## Standard Configuration

### Docker, docker-machine, and Vagrant

#### Linux

#### OSX

### hscl

### PyCharm

### Running the tests

## Advanced Topics

### Anonymous download budgets

Anonymous downloads share two Redis token buckets across all web instances.
`ANONYMOUS_DOWNLOAD_BUDGETS` configures `requests` and `bytes` capacities and
refill rates per second. The defaults are 2,700 requests at 2,700/hour and
1,000 GB at 100 GB/hour (decimal GB). Set
`ANONYMOUS_DOWNLOAD_REDIS_URL` to use a different shared Redis server; by
default the first location of the default Redis cache is used. Set
`ANONYMOUS_DOWNLOAD_BUDGET_KEY_PREFIX` to isolate separate deployments sharing
Redis. Redis must be available to anonymous downloaders; an outage returns 503.

Each anonymous request spends one request token, including unsuccessful
requests. A presigned redirect also spends the full file size in byte tokens,
regardless of how much the client fetches. New bag and zip builds also spend
estimated byte tokens before being queued or built synchronously. Requests
that find a bag build already in progress do not spend additional byte tokens.
Authenticated users bypass the budgets.

Build estimates use the resource size multiplied by
`ANONYMOUS_DOWNLOAD_ZIP_OVERHEAD_FACTOR` (default `1.02`) or
`ANONYMOUS_DOWNLOAD_BAG_OVERHEAD_FACTOR` (default `1.08`) to account for archive
headers and bag metadata. The estimate is capped by
`ANONYMOUS_DOWNLOAD_MAX_ESTIMATED_SIZE`, in bytes (default `500 * 1024 ** 3`,
500 GiB), then truncated to an integer. Override these values in
`hydroshare/local_settings.py` to tune build charges.

When temporarily exhausted, the applicable budget returns 429 with
`Retry-After` in seconds. A file larger than the byte capacity cannot refill
into the bucket and returns 413 instead; signing in removes the limit.
`RateLimit-Limit`, `RateLimit-Remaining`, and `RateLimit-Reset` describe the
request budget on anonymous responses, or the byte budget on a byte rejection.
`RateLimit-Resource` identifies which one; reset is the number of seconds until
that bucket is full. Values are snapshots shared across all anonymous clients,
not reservations. Resetting or evicting Redis keys refills the budgets.
