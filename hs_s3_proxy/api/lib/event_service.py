import asyncio
import logging
import os

import httpx
from fastapi import BackgroundTasks, Request

from api.lib.s3_auth import RESOURCE_ID_RE

logger = logging.getLogger("hs_s3_proxy")

AUTH_SERVICE_URL = os.environ.get("AUTH_SERVICE_URL", "http://localhost:8001")
EVENT_SERVICE_TIMEOUT = float(os.environ.get("EVENT_SERVICE_TIMEOUT", "5.0"))
DOWNLOAD_EVENT_DEADLINE = 0.3
EVENT_SERVICE_POOL_MAX_CONNECTIONS = int(os.environ.get("EVENT_SERVICE_POOL_MAX_CONNECTIONS", "10"))
EVENT_SERVICE_POOL_MAX_KEEPALIVE_CONNECTIONS = int(
    os.environ.get("EVENT_SERVICE_POOL_MAX_KEEPALIVE_CONNECTIONS", "5")
)
EVENT_SERVICE_LIMITS = httpx.Limits(
    max_connections=EVENT_SERVICE_POOL_MAX_CONNECTIONS,
    max_keepalive_connections=EVENT_SERVICE_POOL_MAX_KEEPALIVE_CONNECTIONS,
)
EVENT_SERVICE_CLIENT = httpx.AsyncClient(
    timeout=EVENT_SERVICE_TIMEOUT,
    limits=EVENT_SERVICE_LIMITS,
)
DOWNLOAD_EVENT_CLIENT = httpx.AsyncClient(limits=EVENT_SERVICE_LIMITS)


class MutationEventLimiter:
    def __init__(self, max_connections: int):
        if max_connections < 1:
            raise ValueError("EVENT_SERVICE_POOL_MAX_CONNECTIONS must be at least 1")
        self.mutations = asyncio.Semaphore(max_connections)
        self.bulk = asyncio.Semaphore(min(8, max(1, max_connections - 2)))


async def close_event_service_clients() -> None:
    await EVENT_SERVICE_CLIENT.aclose()
    await DOWNLOAD_EVENT_CLIENT.aclose()


async def post_s3_event(
    action: str,
    bucket: str,
    object_path: str,
    username: str,
    user_id: int,
    file_size: int = 0,
    *,
    zone: str,
    limiter: MutationEventLimiter,
) -> bool:
    """Notify hs-s3-auth of a completed S3 operation.

    Returns True if the event was accepted, False otherwise.
    Failures are logged but do not change the S3 operation response.
    """
    url = f"{AUTH_SERVICE_URL}/s3/event/"
    payload = {
        "action": action,
        "bucket": bucket,
        "object_path": object_path or "",
        "username": username,
        "user_id": user_id,
        "file_size": file_size,
        "zone": (zone or "").strip(),
    }

    if not payload["zone"]:
        logger.warning(
            "Unable to resolve zone for bucket=%s object=%s; sending event with empty zone",
            bucket,
            object_path,
        )

    try:
        async with limiter.mutations:
            response = await EVENT_SERVICE_CLIENT.post(url, json=payload)
        if response.status_code not in (200, 204):
            logger.error(
                f"Event service returned {response.status_code} for {action} "
                f"on {bucket}/{object_path}: {response.text}"
            )
            return False
        logger.debug(f"S3 event posted: action={action}, bucket={bucket}, object={object_path}")
        return True
    except httpx.TimeoutException:
        logger.error(f"Event service timeout posting {action} on {bucket}/{object_path}")
        return False
    except httpx.RequestError as e:
        logger.error(f"Event service request error: {e}")
        return False
    except Exception as e:
        logger.error(f"Unexpected error posting S3 event: {e}", exc_info=True)
        return False


async def post_s3_download_event(
    bucket: str, object_path: str, username: str, user_id: int, zone: str,
) -> None:
    """Notify the auth service after the proxy sends the file response."""
    try:
        async with asyncio.timeout(DOWNLOAD_EVENT_DEADLINE):
            response = await DOWNLOAD_EVENT_CLIENT.post(
                f"{AUTH_SERVICE_URL}/s3/event/",
                json={
                    "action": "s3:GetObject",
                    "bucket": bucket,
                    "object_path": object_path,
                    "username": username,
                    "user_id": user_id,
                    "zone": zone,
                },
            )
    except (TimeoutError, httpx.TimeoutException):
        logger.warning("S3 download tracking timed out for %s/%s", bucket, object_path)
    except httpx.RequestError as exc:
        logger.warning(
            "S3 download tracking request failed for %s/%s (%s)",
            bucket, object_path, type(exc).__name__,
        )
    else:
        if response.status_code != 204:
            logger.warning(
                "S3 download tracking returned HTTP %s for %s/%s",
                response.status_code, bucket, object_path,
            )


async def notify_s3_operation(
    action: str,
    status_code: int,
    bucket: str,
    object_path: str,
    prefixes: list[str] | None,
    username: str,
    user_id: int,
    zone: str,
    request: Request,
    background_tasks: BackgroundTasks,
) -> None:
    if action == "s3:GetObject" and status_code in (200, 206):
        content_path = object_path.split("/data/contents/", 1)
        if len(content_path) == 2 and RESOURCE_ID_RE.fullmatch(content_path[0]) and content_path[1]:
            background_tasks.add_task(
                post_s3_download_event, bucket=bucket, object_path=object_path,
                username=username, user_id=user_id, zone=zone,
            )
        return

    if status_code not in (200, 204):
        return
    if action in ("s3:PutObject", "s3:CompleteMultipartUpload"):
        raw_size = request.headers.get("x-amz-decoded-content-length") or request.headers.get("content-length") or "0"
        try:
            file_size = int(raw_size)
        except (ValueError, TypeError):
            file_size = 0
        await post_s3_event(
            action=action, bucket=bucket, object_path=object_path,
            username=username, user_id=user_id, file_size=file_size, zone=zone,
            limiter=request.app.state.mutation_event_limiter,
        )
    elif action in ("s3:DeleteObject", "s3:DeleteObjects"):
        limiter = request.app.state.mutation_event_limiter

        async def post_delete(event_path: str) -> None:
            await post_s3_event(
                action=action, bucket=bucket, object_path=event_path,
                username=username, user_id=user_id, zone=zone, limiter=limiter,
            )

        if action == "s3:DeleteObjects":
            request_slots = asyncio.Semaphore(2)

            async def post_bulk_delete(event_path: str) -> None:
                async with request_slots:
                    async with limiter.bulk:
                        await post_delete(event_path)

            await asyncio.gather(*(post_bulk_delete(path) for path in (prefixes or [object_path])))
        else:
            await post_delete(object_path)
        logger.info("Successfully proxied %s for user %s on %s/%s", action, username, bucket, object_path)
