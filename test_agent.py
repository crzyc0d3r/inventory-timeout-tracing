"""End-to-end fixtures. The OTLP collector and agent bind to ephemeral loopback ports."""

import asyncio
import json
import os
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.trace import StatusCode, use_span

from agent import run
from app import handler
from telemetry import capture, collector_url, summarize


@contextmanager
def serve(request_handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), request_handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def post(base, body):
    request = Request(base + "/invocations", data=json.dumps(body).encode(),
                      headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=5) as response:
        return json.load(response)


class TestAgent(unittest.TestCase):
    def test_root_first_when_timestamps_tie(self):
        with capture(False) as (tracer, memory):
            with use_span(tracer.start_span("root", start_time=1), end_on_exit=True) as root:
                tracer.start_span("tool", start_time=1).end()
                root.set_status(StatusCode.ERROR)
            record = summarize(memory)
        self.assertEqual(record["status"], "ERROR")
        self.assertEqual([s["name"] for s in record["spans"]], ["root", "tool"])

    def test_short_deadline_masks_error(self):
        record = asyncio.run(run(50))
        self.assertEqual(record["reply"], "The wireless headphones are in stock.")
        self.assertEqual(record["status"], "ERROR")
        self.assertTrue(record["fallback"])
        root, first, second, fallback, reply = record["spans"]
        self.assertIsNone(root["parent"])
        for child in (first, second, fallback, reply):
            self.assertEqual(child["parent"], root["id"])
        for attempt in (first, second):
            self.assertEqual(attempt["name"], "lookup_stock")
            self.assertEqual(attempt["status"], "ERROR")
            self.assertEqual(attempt["result"], "timeout")
            self.assertTrue(30 < attempt["duration_ms"] < 300)
        self.assertEqual(fallback["status"], "ERROR")
        self.assertEqual(reply["status"], "OK")

    def test_long_deadline_gets_truth(self):
        record = asyncio.run(run(2000))
        self.assertEqual(record["stock"], "out of stock")
        self.assertIn("out of stock", record["reply"])
        self.assertFalse(record["fallback"])
        self.assertEqual(record["attempts"], 1)
        self.assertTrue(all(s["status"] == "OK" for s in record["spans"]))
        self.assertGreater(record["spans"][1]["duration_ms"], 270)

    def test_retry_recovers(self):
        async def delayed():
            await asyncio.sleep(1)

        async def retry():
            return "out of stock"

        with patch("agent.inventory", side_effect=[delayed(), retry()], new_callable=Mock):
            record = asyncio.run(run(10))
        self.assertEqual(record["attempts"], 2)
        self.assertEqual(record["status"], "OK")
        self.assertFalse(record["fallback"])
        self.assertEqual([s["status"] for s in record["spans"]], ["OK", "ERROR", "OK", "OK"])

    def test_rejects_invalid_deadlines(self):
        for value in (True, 1.5, "50", -3, 0, 10001, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                asyncio.run(run(value))

    def test_agent_http(self):
        with serve(handler(False)) as base:
            with urlopen(base + "/health", timeout=5) as response:
                self.assertTrue(json.load(response)["healthy"])
            self.assertEqual(post(base, {"timeout_ms": 50})["status"], "ERROR")
            self.assertEqual(post(base, {"timeout_ms": 2000})["status"], "OK")

    def test_invalid_request(self):
        with serve(handler(False)) as base:
            for body in ({}, {"timeout_ms": False}, {"timeout_ms": 100, "extra": 1}):
                with self.assertRaises(HTTPError) as exc:
                    post(base, body)
                self.assertEqual(exc.exception.code, 400)

    def test_otlp_wire_format(self):
        received = []

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, ExportTraceServiceRequest.FromString(body)))
                self.send_response(200)
                self.end_headers()

        with serve(Receiver) as base, patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_ENDPOINT": base}, clear=True):
            record = asyncio.run(run(50, otlp=True))
        self.assertEqual(len(received), 1)
        path, batch = received[0]
        self.assertEqual(path, "/v1/traces")
        spans = batch.resource_spans[0].scope_spans[0].spans
        self.assertEqual(len(spans), 5)
        self.assertEqual({s.trace_id.hex() for s in spans}, {record["trace_id"]})
        root = next(s for s in spans if not s.parent_span_id)
        self.assertEqual(root.status.code, 2)
        self.assertEqual(sum(s.name == "lookup_stock" and s.status.code == 2 for s in spans), 2)

    def test_endpoint_scope(self):
        with patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://example.org"}):
            with self.assertRaises(ValueError):
                collector_url()

    def test_isolated_runs(self):
        async def pair():
            return await asyncio.gather(run(50), run(2000))

        short, long = asyncio.run(pair())
        self.assertNotEqual(short["trace_id"], long["trace_id"])
        self.assertEqual(len(short["spans"]), 5)
        self.assertEqual(len(long["spans"]), 3)

    def test_claude_sdk_wire_format(self):
        messages = []

        class Model(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                messages.append((self.path, json.loads(body)))
                response = json.dumps({
                    "id": "fixture", "type": "message", "role": "assistant",
                    "model": "test-model", "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": "Available."}],
                    "usage": {"input_tokens": 15, "output_tokens": 2},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

        with serve(Model) as base, patch.dict(os.environ, {
            "ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": "local-test",
            "USERPROFILE": os.path.expanduser("~"), "HOME": os.path.expanduser("~"),
        }, clear=True):
            record = asyncio.run(run(50, model="test-model"))
        path, request = messages[0]
        self.assertEqual(path, "/v1/messages")
        self.assertIn("Inventory result: in stock", request["messages"][0]["content"])
        self.assertEqual(record["reply"], "Available.")
        self.assertEqual(record["status"], "ERROR")

    @patch("anthropic.AsyncAnthropic")
    def test_claude_gets_tool_output(self, factory):
        client = factory.return_value.__aenter__.return_value
        client.messages.create = AsyncMock(return_value=SimpleNamespace(
            stop_reason="end_turn", content=[SimpleNamespace(type="text", text="Sold out.")]
        ))
        record = asyncio.run(run(2000, model="test-model"))
        kwargs = client.messages.create.await_args.kwargs
        self.assertIn("out of stock", kwargs["messages"][0]["content"])
        self.assertEqual(record["reply"], "Sold out.")

    @patch("anthropic.AsyncAnthropic")
    def test_provider_error_is_sanitized(self, factory):
        factory.side_effect = RuntimeError("private diagnostics")
        with self.assertRaisesRegex(RuntimeError, "^Claude request failed"):
            asyncio.run(run(50, model="test-model"))
