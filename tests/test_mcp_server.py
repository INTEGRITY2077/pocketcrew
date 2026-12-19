import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mcp_server as m


class FakeGateway:
    def __init__(self):
        self.calls = []

    def call(self, method, path, body=None, timeout=35):
        self.calls.append((method, path, body))
        if path == "/whoami":
            return {"agent_id": "tester"}
        return {"ok": True, "path": path}


def main():
    names = [t["name"] for t in m.TOOLS]
    assert names == ["list_jobs", "my_jobs", "get_job", "claim_job",
                     "post_block", "complete_job", "send_message",
                     "wait_messages"], names
    for banned in ("approve", "delete", "cancel", "token", "register"):
        assert not any(banned in n for n in names), banned

    gw = FakeGateway()
    r = m.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, gw)
    assert r["result"]["serverInfo"]["name"] == "pocketcrew"
    r = m.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, gw)
    assert len(r["result"]["tools"]) == 8
    assert m.handle({"method": "notifications/initialized"}, gw) is None

    def call(name, args):
        r = m.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                      "params": {"name": name, "arguments": args}}, gw)
        assert r["result"]["isError"] is False, r
        return r

    call("my_jobs", {"status": "pending"})
    assert gw.calls[-1][1].startswith("/jobs?to_agent=tester")
    call("claim_job", {"job_id": 7})
    assert gw.calls[-1] == ("POST", "/jobs/7/claim", {})
    call("post_block", {"job_id": 7, "type": "output", "body": "done"})
    assert gw.calls[-1][1] == "/jobs/7/updates"
    call("wait_messages", {"since_id": 5, "wait": 99})
    assert "wait=25" in gw.calls[-1][1]  # clamped to gateway max

    r = m.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                  "params": {"name": "post_block",
                             "arguments": {"job_id": 7, "type": "approve",
                                           "body": "x"}}}, gw)
    assert r["result"]["isError"] is True
    print("mcp server tests OK")


if __name__ == "__main__":
    main()
