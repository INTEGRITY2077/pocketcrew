#!/usr/bin/env python3
"""Example seed: register two demo agents and a small goal hierarchy.

Usage (gateway running, tokens.json next to gateway.py):
    python3 examples/seed.py
Reads the owner token from ../tokens.json and talks to $GW_URL
(default http://127.0.0.1:8787). Safe to re-run: idempotency keys
prevent duplicate jobs; existing agents are skipped.
"""
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
URL = os.environ.get("GW_URL", "http://127.0.0.1:8787").rstrip("/")
owner_token = json.loads((BASE / "tokens.json").read_text())["owner"]


def call(method, path, payload=None, token=owner_token):
    req = urllib.request.Request(
        URL + path, method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {token}",
                 "Content-Type": "application/json",
                 "User-Agent": "pocketcrew-seed/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


for agent in [
    {"id": "researcher", "name": "Researcher", "role": "조사와 요약",
     "department": "실행", "parent_id": "coordinator", "icon": "🔎"},
    {"id": "writer", "name": "Writer", "role": "글쓰기와 편집",
     "department": "실행", "parent_id": "coordinator", "icon": "✍️"},
]:
    code, r = call("POST", "/agents", agent)
    print("agent", agent["id"], code,
          "(token issued once, store it now)" if code == 201 else r)

_, goal = call("POST", "/jobs", {
    "to_agent": "coordinator", "kind": "goal", "title": "예시 목표: 주간 리포트 자동화",
    "acceptance": "리포트가 매주 자동으로 생성되고 주인이 승인함",
    "tf": "예시 TF", "idempotency_key": "example-goal"})
gid = goal["job"]["id"]
_, epic = call("POST", "/jobs", {
    "to_agent": "coordinator", "kind": "epic", "parent_id": gid,
    "title": "예시 에픽: 자료 수집 파이프라인",
    "acceptance": "자료가 매일 수집되어 요약 블록으로 공유됨",
    "tf": "예시 TF", "idempotency_key": "example-epic"})
eid = epic["job"]["id"]
_, story = call("POST", "/jobs", {
    "to_agent": "researcher", "kind": "story", "parent_id": eid,
    "title": "예시 스토리: 이번 주 자료 조사",
    "acceptance": "출처 링크가 포함된 요약 아웃풋이 등록됨",
    "sprint": "이번 스프린트", "points": 3, "tf": "예시 TF",
    "idempotency_key": "example-story"})
print("goal/epic/story:", gid, eid, story["job"]["id"])
print("dashboard:", URL + "/dashboard")
