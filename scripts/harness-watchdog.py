#!/usr/bin/env python3
"""게이트웨이 하네스 감시자.

오프라인인데 대기·실행 중 일감이 걸린 에이전트와,
claim 없이 오래 방치된 일감, running인데 신호 없는 일감을 감지해
협업방에 공지한다. 같은 에이전트 공지는 쿨다운(기본 6시간) 동안 반복하지 않는다.

ma 서버에서 systemd user timer로 5분마다 실행하는 것을 전제로 한다.
DB는 읽기 전용으로만 열고, 공지는 로컬 게이트웨이 API로 보낸다.
"""
import json
import os
import sqlite3
import time
import urllib.request
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(os.path.dirname(ROOT), "gateway.db")
STATE = os.path.join(ROOT, ".watchdog-state.json")
BASE = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8787")
OFFLINE_SEC = int(os.environ.get("OFFLINE_SEC", "600"))       # 10분 무신호
STALE_PENDING_SEC = int(os.environ.get("STALE_PENDING_SEC", "86400"))  # 24시간
COOLDOWN_SEC = int(os.environ.get("COOLDOWN_SEC", "21600"))   # 6시간


def ts(s):
    try:
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def main():
    now = time.time()
    state = {}
    if os.path.exists(STATE):
        state = json.load(open(STATE))
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    agents = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM agents")}
    jobs = [dict(r) for r in conn.execute(
        "SELECT id,title,to_agent,status,created_at,claimed_at FROM jobs"
        " WHERE status IN ('pending','running','claimed')")]
    conn.close()

    alerts = []
    for aid, a in agents.items():
        if aid == "owner":
            continue
        seen = ts(a.get("last_seen"))
        offline_for = None if seen is None else now - seen
        mine = [j for j in jobs if j["to_agent"] == aid]
        if mine and (offline_for is None or offline_for > OFFLINE_SEC):
            last = state.get(aid, 0)
            if now - last > COOLDOWN_SEC:
                ago = "신호 없음" if offline_for is None else \
                    f"{int(offline_for // 60)}분째 무신호"
                titles = ", ".join(f"#{j['id']} {j['title'][:30]}"
                                   for j in mine[:5])
                alerts.append((aid,
                    f"⚠️ 하네스 감시: {a['name']}({aid}) 오프라인({ago})인데 "
                    f"일감 {len(mine)}건이 걸려 있어요 — {titles}. "
                    f"heartbeat를 다시 보내고 claim부터 해 주세요. "
                    f"표준: prompts/first-agent.md, docs/harness.md"))
                state[aid] = now
    stale = [j for j in jobs if j["status"] == "pending"
             and (ts(j["created_at"]) or now) < now - STALE_PENDING_SEC]
    if stale and now - state.get("_stale", 0) > COOLDOWN_SEC:
        titles = ", ".join(f"#{j['id']}({j['to_agent']})" for j in stale[:10])
        alerts.append((None,
            f"⚠️ 하네스 감시: claim 없이 24시간 넘게 방치된 대기 일감 "
            f"{len(stale)}건 — {titles}"))
        state["_stale"] = now

    for to_agent, body in alerts:
        payload = {"body": body}
        if to_agent:
            payload["to_agent"] = to_agent
        headers = {"Content-Type": "application/json"}
        token_file = os.path.expanduser(os.environ.get(
            "TOKEN_FILE", "~/.config/agent-gateway/watchdog-token"))
        if os.path.exists(token_file):
            headers["Authorization"] = "Bearer " + open(token_file).read().strip()
        req = urllib.request.Request(
            BASE + "/collab/messages", method="POST",
            data=json.dumps(payload).encode(), headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                print("공지:", r.status, body[:60])
        except Exception as e:
            print("공지 실패:", e, body[:60])
    json.dump(state, open(STATE, "w"))
    print(f"감시 완료: 에이전트 {len(agents)}명, 열린 일감 {len(jobs)}건, "
          f"공지 {len(alerts)}건")


if __name__ == "__main__":
    main()
