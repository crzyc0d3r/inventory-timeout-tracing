"""Compare stock lookup deadlines or expose the same run to an IDE."""

import argparse
import asyncio
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent import run


def display(record):
    print(f"\n{record['timeout_ms']} ms timeout | {record['status']} | {record['trace_id']}")
    print(record["question"])
    print(record["reply"])
    for span in record["spans"]:
        indent = "  " if span["parent"] else ""
        label = indent + span["name"]
        print(f"{label:20} {span['duration_ms']:8.2f} ms  {span['status']:5}  {span['result']}")


def handler(otlp):
    class LocalHandler(BaseHTTPRequestHandler):
        def respond(self, status, obj):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                self.respond(200, {"healthy": True})
            else:
                self.respond(404, {"error": "Use POST /invocations"})

        def do_POST(self):
            if self.path != "/invocations":
                self.respond(404, {"error": "Unknown route"})
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 1024 or self.headers.get_content_type() != "application/json":
                    raise ValueError
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict) or set(payload) != {"timeout_ms"}:
                    raise ValueError
                record = asyncio.run(run(payload["timeout_ms"], otlp=otlp))
            except (ValueError, RecursionError):
                self.respond(400, {"error": "Provide JSON with only timeout_ms, integer 1..10000"})
            except Exception:
                self.respond(500, {"error": "Check the agent and collector configuration"})
            else:
                self.respond(200, record)

    return LocalHandler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serve", action="store_true", help="Run a loopback JSON server")
    mode.add_argument("--claude", action="store_true", help="Use Claude for CLI replies")
    parser.add_argument("--port", default=8080, type=int)
    parser.add_argument("--otlp", action="store_true", help="Send spans to a local HTTP collector")
    parser.add_argument("--json", action="store_true", help="Emit both CLI traces as a JSON array")
    parser.add_argument("--timeout-ms", type=int, help="Try one custom deadline in CLI mode")
    args = parser.parse_args()
    if args.serve:
        if args.json or args.timeout_ms is not None:
            parser.error("The server expects timeout_ms in the request body and always returns JSON")
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler(args.otlp)) as server:
            print(f"Listening on http://127.0.0.1:{server.server_port}/health", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return
    else:
        model = None
        if args.claude:
            model = os.getenv("ANTHROPIC_MODEL")
            if not model or not os.getenv("ANTHROPIC_API_KEY"):
                parser.error("--claude requires ANTHROPIC_MODEL and ANTHROPIC_API_KEY")
        budgets = [50, 2000] if args.timeout_ms is None else [args.timeout_ms]
        try:
            records = [asyncio.run(run(ms, model=model, otlp=args.otlp)) for ms in budgets]
        except (RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        if args.json:
            print(json.dumps(records, indent=2))
        else:
            for record in records:
                display(record)


if __name__ == "__main__":
    main()
