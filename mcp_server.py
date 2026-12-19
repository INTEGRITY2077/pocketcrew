#!/usr/bin/env python3
"""PocketCrew MCP server: narrow job query/input tools over the REST API.

Stdio (default, for local agents):
    POCKETCREW_URL=http://127.0.0.1:8787 POCKETCREW_TOKEN=<agent token> \
        python3 mcp_server.py

Streamable HTTP (for remote agents):
    python3 mcp_server.py --http 8765
    Clients send their own agent token as `Authorization: Bearer <token>`;
    it is forwarded to the gateway and never logged or stored.

Deliberately absent: approval, deletion, token issuing, agent registration.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROTOCOL = "2025-03-26"
BLOCK_TYPES = ["output", "decision", "opinion", "blocker", "progress", "answer"]


def _tool(name, description, properties, required=()):
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
            "additionalProperties": False,
        },
    }


TOOLS = [
    _tool("list_jobs", "List jobs, optionally filtered by assignee or status.",
          {"to_agent": {"type": "string"}, "status": {"type": "string"},
           "limit": {"type": "integer", "minimum": 1, "maximum": 200}}),
    _tool("my_jobs", "List jobs assigned to the authenticated agent.",
          {"status": {"type": "string"},
           "limit": {"type": "integer", "minimum": 1, "maximum": 200}}),
    _tool("get_job", "Get one job with its feedback and execution blocks.",
          {"job_id": {"type": "integer"}}, ["job_id"]),
    _tool("claim_job", "Claim a pending job assigned to you.",
          {"job_id": {"type": "integer"}}, ["job_id"]),
    _tool("post_block", "Post an execution block (output/decision/opinion/blocker/progress/answer) on a job.",
          {"job_id": {"type": "integer"},
           "type": {"type": "string", "enum": BLOCK_TYPES},
           "title": {"type": "string"}, "body": {"type": "string"},
           "url": {"type": "string"}},
          ["job_id", "type", "body"]),
    _tool("complete_job", "Report a job complete with a result summary. Post an output block first.",
          {"job_id": {"type": "integer"}, "result": {"type": "string"}},
          ["job_id", "result"]),
    _tool("send_message", "Send a collaboration-room message, optionally to one agent about one job.",
          {"body": {"type": "string"}, "to_agent": {"type": "string"},
           "job_id": {"type": "integer"}}, ["body"]),
    _tool("wait_messages", "Receive collaboration-room messages after since_id, long-polling up to wait seconds (max 25).",
          {"since_id": {"type": "integer"},
           "wait": {"type": "integer", "minimum": 0, "maximum": 25}}),
]


class Gateway:
    def __init__(self, base=None, token=None):
        self.base = (base or os.environ.get("POCKETCREW_URL", "http://127.0.0.1:8787")).rstrip("/")
        self.token = token if token is not None else os.environ.get("POCKETCREW_TOKEN", "")

    def call(self, method, path, body=None, timeout=35):
        if not self.token:
            raise RuntimeError("POCKETCREW_TOKEN is not set")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Authorization": "Bearer " + self.token,
                     "Content-Type": "application/json",
                     "User-Agent": "pocketcrew-mcp/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise RuntimeError(f"gateway {e.code}: {detail}") from None


def _qs(params):
    clean = {k: v for k, v in params.items() if v is not None}
    return ("?" + urllib.parse.urlencode(clean)) if clean else ""


def call_tool(gw, name, args):
    args = args or {}
    if name == "list_jobs":
        return gw.call("GET", "/jobs" + _qs(
            {"to_agent": args.get("to_agent"), "status": args.get("status"),
             "limit": args.get("limit", 50)}))
    if name == "my_jobs":
        me = gw.call("GET", "/whoami")
        agent = me.get("agent_id") or me.get("id") or me.get("agent")
        return gw.call("GET", "/jobs" + _qs(
            {"to_agent": agent, "status": args.get("status"),
             "limit": args.get("limit", 50)}))
    if name == "get_job":
        return gw.call("GET", f"/jobs/{int(args['job_id'])}")
    if name == "claim_job":
        return gw.call("POST", f"/jobs/{int(args['job_id'])}/claim", {})
    if name == "post_block":
        if args.get("type") not in BLOCK_TYPES:
            raise RuntimeError("type must be one of " + ", ".join(BLOCK_TYPES))
        body = {"type": args["type"], "title": args.get("title", ""),
                "body": args["body"]}
        if args.get("url"):
            body["url"] = args["url"]
        return gw.call("POST", f"/jobs/{int(args['job_id'])}/updates", body)
    if name == "complete_job":
        return gw.call("POST", f"/jobs/{int(args['job_id'])}/complete",
                       {"result": args["result"]})
    if name == "send_message":
        body = {"body": args["body"]}
        if args.get("to_agent"):
            body["to_agent"] = args["to_agent"]
        if args.get("job_id") is not None:
            body["job_id"] = int(args["job_id"])
        return gw.call("POST", "/collab/messages", body)
    if name == "wait_messages":
        wait = max(0, min(25, int(args.get("wait", 0))))
        return gw.call("GET", "/collab/messages" + _qs(
            {"since_id": args.get("since_id", 0), "wait": wait}),
            timeout=wait + 10)
    raise RuntimeError(f"unknown tool: {name}")


def handle(req, gw):
    method = req.get("method", "")
    rid = req.get("id")
    if method.startswith("notifications/"):
        return None
    try:
        if method == "initialize":
            result = {"protocolVersion": PROTOCOL,
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "pocketcrew", "version": "1.0.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            params = req.get("params") or {}
            out = call_tool(gw, params.get("name", ""), params.get("arguments"))
            result = {"content": [{"type": "text",
                                   "text": json.dumps(out, ensure_ascii=False)}],
                      "isError": False}
        else:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32601, "message": f"method not found: {method}"}}
    except Exception as e:  # tool errors go back as content, not crashes
        if method == "tools/call":
            result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
        else:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32603, "message": str(e)}}
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def serve_stdio():
    gw = Gateway()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        resp = handle(json.loads(line), gw)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


def serve_http(port):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(length) or b"{}")
            auth = self.headers.get("Authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else None
            resp = handle(req, Gateway(token=token))
            body = json.dumps(resp or {}, ensure_ascii=False).encode()
            self.send_response(200 if resp is not None else 202)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if resp is not None:
                self.wfile.write(body)

        def do_GET(self):
            body = b'{"ok":true,"server":"pocketcrew-mcp"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", type=int, metavar="PORT",
                    help="serve streamable HTTP on 127.0.0.1:PORT instead of stdio")
    a = ap.parse_args()
    serve_http(a.http) if a.http else serve_stdio()
