#!/usr/bin/env python3
"""CLI for the agent collaboration gateway.

Token resolution order:
  1. $GW_TOKEN
  2. --agent <id> with a tokens.json next to this script (owner's machine)
  3. ~/.config/agent-gateway/token
Gateway URL: $GW_URL, default http://127.0.0.1:8787
"""
import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent


def resolve_token(agent):
    if os.environ.get("GW_TOKEN"):
        return os.environ["GW_TOKEN"]
    if agent:
        tokens_file = BASE / "tokens.json"
        if tokens_file.exists():
            token = json.loads(tokens_file.read_text()).get(agent)
            if token:
                return token
    token_file = Path.home() / ".config/agent-gateway/token"
    if token_file.exists():
        return token_file.read_text().strip()
    sys.exit("no token: set GW_TOKEN, pass --agent on the gateway host, "
             "or write ~/.config/agent-gateway/token")


def call(method, path, token, payload=None):
    url = os.environ.get("GW_URL", "http://127.0.0.1:8787").rstrip("/") + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "agent-gateway-cli/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=35) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        sys.exit(f"HTTP {e.code}: {e.read().decode(errors='replace')}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--agent", help="agent id whose token to use (gateway host only)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("agents")
    ac = sub.add_parser("agent-create")
    ac.add_argument("--id", required=True)
    ac.add_argument("--name", required=True)
    ac.add_argument("--role", default="")
    ac.add_argument("--department", default="기타")
    ac.add_argument("--parent", dest="parent_id", default="coordinator")
    ac.add_argument("--icon", default="🤖")
    ac.add_argument("--machine", default="", help="machine abbreviation, e.g. main/mac")
    hb = sub.add_parser("heartbeat")
    hb.add_argument("--status", default="idle")
    jl = sub.add_parser("jobs")
    jl.add_argument("--to", dest="to_agent")
    jl.add_argument("--status")
    jc = sub.add_parser("job-create")
    jc.add_argument("--to", dest="to_agent", required=True)
    jc.add_argument("--title", required=True)
    jc.add_argument("--body", default="")
    jc.add_argument("--requires-approval", action="store_true")
    jc.add_argument("--idempotency-key")
    for name in ("job-claim", "job-approve", "job-cancel"):
        sp = sub.add_parser(name)
        sp.add_argument("id", type=int)
    for name, field in (("job-complete", "result"), ("job-fail", "error")):
        sp = sub.add_parser(name)
        sp.add_argument("id", type=int)
        sp.add_argument("--text", default="")
    ml = sub.add_parser("messages")
    ml.add_argument("--since-id", type=int, default=0)
    ml.add_argument("--wait", type=float, default=0)
    ms = sub.add_parser("message-send")
    ms.add_argument("--to", dest="to_agent")
    ms.add_argument("body")
    args = p.parse_args()
    token = resolve_token(args.agent)

    if args.cmd == "agents":
        out = call("GET", "/agents", token)
    elif args.cmd == "agent-create":
        out = call("POST", "/agents", token,
                   {"id": args.id, "name": args.name, "role": args.role,
                    "department": args.department, "parent_id": args.parent_id,
                    "icon": args.icon, "machine": args.machine})
    elif args.cmd == "heartbeat":
        out = call("POST", "/agents/heartbeat", token, {"status": args.status})
    elif args.cmd == "jobs":
        q = []
        if args.to_agent:
            q.append(f"to_agent={args.to_agent}")
        if args.status:
            q.append(f"status={args.status}")
        out = call("GET", "/jobs" + ("?" + "&".join(q) if q else ""), token)
    elif args.cmd == "job-create":
        payload = {"to_agent": args.to_agent, "title": args.title,
                   "body": args.body, "requires_approval": args.requires_approval}
        if args.idempotency_key:
            payload["idempotency_key"] = args.idempotency_key
        out = call("POST", "/jobs", token, payload)
    elif args.cmd.startswith("job-") and args.cmd not in ("job-create",):
        action = args.cmd[4:]
        payload = {}
        if action == "complete":
            payload = {"result": args.text}
        elif action == "fail":
            payload = {"error": args.text}
        out = call("POST", f"/jobs/{args.id}/{action}", token, payload)
    elif args.cmd == "messages":
        out = call("GET", f"/collab/messages?since_id={args.since_id}&wait={args.wait}",
                   token)
    elif args.cmd == "message-send":
        out = call("POST", "/collab/messages", token,
                   {"to_agent": args.to_agent, "body": args.body})
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
