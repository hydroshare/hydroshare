"""HTTP-level tests for concurrent S3 mutation notifications."""

import asyncio
import json
import unittest
from unittest.mock import patch

import httpx
from fastapi import Response

from api.lib.event_service import MutationEventLimiter
from api.main import app


AUTHORIZATION = (
    "AWS4-HMAC-SHA256 Credential=test-user:test-key/20260101/auto/s3/aws4_request, "
    "SignedHeaders=host, Signature=test-signature"
)


class MutationNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await app.router.startup()
        self.received = []
        self.active = set()
        self.maximum_active = 0
        self.changed = asyncio.Event()
        self.release = asyncio.Event()
        for boundary in (
            patch("api.routes.external.verify_signature_sync", return_value={"allow": True, "user_id": 42}),
            patch("api.routes.external.check_s3_authorization", return_value=True),
            patch("api.routes.external.s3_proxy.is_configured_bucket", return_value=False),
            patch("api.routes.external.s3_proxy.zone_for_bucket", return_value="hydroshare"),
            patch("api.routes.external.s3_proxy.proxy_request", return_value=Response(status_code=200)),
            patch("api.lib.event_service.EVENT_SERVICE_CLIENT.post", side_effect=self.post_event),
        ):
            boundary.start()
            self.addCleanup(boundary.stop)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://proxy.test",
            headers={"Authorization": AUTHORIZATION},
        )
        self.addAsyncCleanup(self.client.aclose)

    async def post_event(self, url, json):
        path = json["object_path"]
        self.received.append(json)
        self.active.add(path)
        self.maximum_active = max(self.maximum_active, len(self.active))
        self.changed.set()
        try:
            await self.release.wait()
        finally:
            self.active.remove(path)
        if path == "bad":
            return httpx.Response(503, text="unavailable")
        if path == "slow":
            raise httpx.ReadTimeout("auth timed out")
        return httpx.Response(204)

    async def wait_for_received(self, count):
        async def wait():
            while len(self.received) < count:
                self.changed.clear()
                await self.changed.wait()
        await asyncio.wait_for(wait(), timeout=3)

    async def delete_objects(self, keys):
        body = "<Delete>" + "".join(f"<Object><Key>{key}</Key></Object>" for key in keys) + "</Delete>"
        return await self.client.post("/resource?delete", content=body)

    async def test_bulk_limits_leave_room_for_other_mutations_and_await_all_events(self):
        groups = [[f"bulk-{group}-{i}" for i in range(3)] for group in range(4)]
        tasks = [asyncio.create_task(self.delete_objects(keys)) for keys in groups]
        try:
            await self.wait_for_received(8)
            self.assertEqual(len(self.active), 8)
            for group in range(4):
                self.assertEqual(sum(path.startswith(f"bulk-{group}-") for path in self.active), 2)
            self.assertTrue(all(not task.done() for task in tasks))

            tasks.append(asyncio.create_task(self.client.put("/resource/upload", content=b"a")))
            await self.wait_for_received(9)
            self.assertIn("upload", self.active)
            self.assertTrue(all(not task.done() for task in tasks))
        finally:
            self.release.set()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=3)

        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertCountEqual(
            [payload["object_path"] for payload in self.received],
            [path for group in groups for path in group] + ["upload"],
        )
        self.assertEqual(self.maximum_active, 9)
        for payload in self.received:
            self.assertEqual(payload["bucket"], "resource")
            self.assertEqual(payload["username"], "test-user")
            self.assertEqual(payload["user_id"], 42)
            self.assertEqual(payload["zone"], "hydroshare")
            expected_action = "s3:PutObject" if payload["object_path"] == "upload" else "s3:DeleteObjects"
            self.assertEqual(payload["action"], expected_action)

    async def test_five_bulk_requests_share_eight_slots(self):
        groups = [[f"bulk-{group}-{i}" for i in range(3)] for group in range(5)]
        tasks = [asyncio.create_task(self.delete_objects(keys)) for keys in groups]
        try:
            await self.wait_for_received(8)
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.received), 8)
            self.assertTrue(all(not task.done() for task in tasks))
        finally:
            self.release.set()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=3)
        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertCountEqual(
            [payload["object_path"] for payload in self.received],
            [path for group in groups for path in group],
        )
        self.assertEqual(self.maximum_active, 8)

    async def test_mutations_share_a_small_connection_pool(self):
        app.state.mutation_event_limiter = MutationEventLimiter(2)
        tasks = [asyncio.create_task(self.delete_objects(["bulk-0", "bulk-1"]))]
        try:
            await self.wait_for_received(1)
            tasks.append(asyncio.create_task(self.client.delete("/resource/single-delete")))
            await self.wait_for_received(2)
            tasks.append(asyncio.create_task(self.client.put("/resource/upload", content=b"a")))
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.received), 2)
            self.assertTrue(all(not task.done() for task in tasks))
        finally:
            self.release.set()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=3)
        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertCountEqual(
            [payload["object_path"] for payload in self.received],
            ["bulk-0", "bulk-1", "single-delete", "upload"],
        )
        self.assertEqual(self.maximum_active, 2)

    async def test_notification_errors_do_not_change_storage_response(self):
        self.release.set()
        with self.assertLogs("hs_s3_proxy", level="ERROR") as logs:
            response = await self.delete_objects(["ok", "bad", "slow"])
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual([event["object_path"] for event in self.received], ["ok", "bad", "slow"])
        self.assertTrue(any("Event service returned 503" in entry and "/bad" in entry for entry in logs.output))
        self.assertTrue(any("Event service timeout posting" in entry and "/slow" in entry for entry in logs.output))

    async def test_failed_storage_mutations_do_not_send_notifications(self):
        with patch("api.routes.external.s3_proxy.proxy_request", return_value=Response(status_code=503)):
            for method, path, body in (
                ("PUT", "/resource/upload", b"data"),
                ("DELETE", "/resource/single-delete", b""),
                ("POST", "/resource?delete", b"<Delete><Object><Key>bulk</Key></Object></Delete>"),
            ):
                with self.subTest(method=method):
                    response = await self.client.request(method, path, content=body)
                    self.assertEqual(response.status_code, 503)
        self.assertEqual(self.received, [])

    async def test_cancellation_releases_slots_with_one_connection(self):
        app.state.mutation_event_limiter = MutationEventLimiter(1)
        bulk = asyncio.create_task(self.delete_objects(["bulk-0", "bulk-1"]))
        try:
            await self.wait_for_received(1)
            bulk.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await bulk
            upload = asyncio.create_task(self.client.put("/resource/upload", content=b"a"))
            try:
                await self.wait_for_received(2)
                self.assertEqual(self.active, {"upload"})
            finally:
                self.release.set()
                response = await asyncio.wait_for(upload, timeout=3)
            self.assertEqual(response.status_code, 200)
        finally:
            self.release.set()
            if not bulk.done():
                bulk.cancel()
                await asyncio.gather(bulk, return_exceptions=True)

    async def test_real_http_pool_with_five_requests_and_slow_auth(self):
        async def handle_auth(reader, writer):
            try:
                headers = (await reader.readuntil(b"\r\n\r\n")).decode("ascii").split("\r\n")
                length = next(int(line.split(":", 1)[1]) for line in headers
                              if line.lower().startswith("content-length:"))
                self.received.append(json.loads(await reader.readexactly(length)))
                self.changed.set()
                await self.release.wait()
                writer.write(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(handle_auth, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        auth_url = "http://127.0.0.1:{}".format(port)
        http_client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=10),
            timeout=httpx.Timeout(connect=1, read=3, write=1, pool=0.05),
            trust_env=False,
        )
        groups = [[f"bulk-{group}-{i}" for i in range(25)] for group in range(4)]
        tasks = []
        try:
            with patch("api.lib.event_service.EVENT_SERVICE_CLIENT", http_client), \
                    patch("api.lib.event_service.AUTH_SERVICE_URL", auth_url), \
                    patch("api.lib.event_service.logger.error") as errors:
                tasks = [asyncio.create_task(self.delete_objects(keys)) for keys in groups]
                await self.wait_for_received(8)
                tasks.append(asyncio.create_task(self.client.put("/resource/upload", content=b"a")))
                await self.wait_for_received(9)
                await asyncio.sleep(0.15)
                self.assertEqual(len(self.received), 9)
                self.assertTrue(all(not task.done() for task in tasks))
                self.release.set()
                responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
                errors.assert_not_called()
            self.assertTrue(all(response.status_code == 200 for response in responses))
            self.assertCountEqual(
                [payload["object_path"] for payload in self.received],
                [path for group in groups for path in group] + ["upload"],
            )
        finally:
            self.release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await http_client.aclose()
            server.close()
            await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
