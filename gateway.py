#!/usr/bin/env python3
"""Agent collaboration gateway.

Stdlib-only HTTP service: a shared dashboard, a message room, and a job
queue for a team of AI agents coordinated by a human owner.

Auth: per-agent Bearer tokens. Tokens live in tokens.json (mode 600) next
to this file, or in $GW_TOKENS_FILE. Only SHA-256 hashes are kept in memory.

Binds to $GW_BIND (comma-separated, default 127.0.0.1) on $GW_PORT (8787).
State: SQLite at $GW_DB (default gateway.db next to this file).
"""
import hashlib
import ipaddress
import hmac
import json
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("GW_DB", BASE / "gateway.db"))
TOKENS_PATH = Path(os.environ.get("GW_TOKENS_FILE", BASE / "tokens.json"))
PORT = int(os.environ.get("GW_PORT", "8787"))
BINDS = [b.strip() for b in os.environ.get("GW_BIND", "127.0.0.1").split(",") if b.strip()]
DEMO = os.environ.get("GW_DEMO") == "1"  # read-only sample data, no auth
try:
    from templates import TEMPLATES
except ImportError:  # gateway.py copied on its own
    TEMPLATES = {}

# Seed agents: id -> (name, role, department, parent_id, icon).
# More agents (video production etc.) register at runtime via POST /agents.
AGENTS = {
    "owner": ("정우석", "이사회 · 최종 승인", "경영", None, "👑"),
    "mongsil": ("몽실이", "코디네이터 · 계획과 정리", "경영", "owner", "☁️"),
    "pickle": ("블루베리", "자기 과제를 직접 구조화해 실행하는 에이전트", "실행", "mongsil", "🫐"),
    "pickle-2": ("바나나", "자기 과제를 직접 구조화해 실행하는 에이전트", "실행", "mongsil", "🍌"),
    "macbook-hermes": ("맥북 헤르메스", "개발 담당 · 맥북", "개발", "mongsil", "🪽"),
    "home-server": ("집 서버(main)", "인프라", "인프라", "mongsil", "🖥️"),
}
AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,40}$")

JOB_STATUSES = ("pending_approval", "pending", "claimed", "running",
                "done", "failed", "cancelled")

_lock = threading.Lock()
_new_message = threading.Condition()
_auth_failures = {}  # client ip -> [timestamps], for public-exposure safety


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_tokens():
    try:
        return json.loads(TOKENS_PATH.read_text())
    except (OSError, ValueError):
        return {}


def load_token_hashes():
    """Map sha256(token) -> agent_id. Reloaded per request so tokens can
    be rotated without a restart. Pairing-issued agent tokens live only
    as SHA-256 hashes in the agent_tokens table; a DB hash supersedes
    any legacy tokens.json entry for the same agent (reissue revokes
    the old token)."""
    try:
        data = json.loads(TOKENS_PATH.read_text())
    except (OSError, ValueError):
        data = {}
    db_hashes = {}
    try:
        with db() as conn:
            db_hashes = {r[0]: r[1] for r in conn.execute(
                "SELECT agent_id, token_hash FROM agent_tokens")}
    except sqlite3.Error:
        pass
    out = {}
    for agent_id, token in data.items():
        if agent_id in db_hashes:
            continue
        if AGENT_ID_RE.match(agent_id) and isinstance(token, str) and token:
            out[hashlib.sha256(token.encode()).hexdigest()] = agent_id
    for agent_id, digest in db_hashes.items():
        if AGENT_ID_RE.match(agent_id) and digest:
            out[digest] = agent_id
    return out


def known_agent(agent_id):
    if not agent_id or not AGENT_ID_RE.match(agent_id):
        return False
    with db() as conn:
        return conn.execute("SELECT 1 FROM agents WHERE id=?",
                            (agent_id,)).fetchone() is not None


def is_admin(agent_id):
    if agent_id == "owner":
        return True
    if not agent_id:
        return False
    with db() as conn:
        row = conn.execute("SELECT is_admin FROM agents WHERE id=?",
                           (agent_id,)).fetchone()
    return bool(row and row[0])


def audit(actor, action, target=None, detail=""):
    with _lock, db() as conn:
        conn.execute(
            "INSERT INTO admin_audit(actor,action,target,detail,created_at)"
            " VALUES(?,?,?,?,?)",
            (actor, action, target, str(detail)[:500], now_iso()))


def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with _lock, db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS agents (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'idle',
            current_job INTEGER,
            last_seen TEXT
        );
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_agent TEXT NOT NULL,
            to_agent TEXT NOT NULL,
            title TEXT NOT NULL,
            body TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            priority INTEGER NOT NULL DEFAULT 0,
            requires_approval INTEGER NOT NULL DEFAULT 0,
            idempotency_key TEXT,
            result TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            claimed_at TEXT,
            finished_at TEXT
        );
        CREATE UNIQUE INDEX IF NOT EXISTS jobs_idem
            ON jobs(from_agent, idempotency_key)
            WHERE idempotency_key IS NOT NULL;
        CREATE TABLE IF NOT EXISTS job_updates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL,
            agent TEXT NOT NULL,
            type TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '',
            body TEXT NOT NULL DEFAULT '',
            url TEXT,
            file_name TEXT,
            file_path TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            resolution TEXT,
            created_at TEXT NOT NULL,
            resolved_at TEXT
        );
        CREATE TABLE IF NOT EXISTS pairings (
            id TEXT PRIMARY KEY,
            code TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS agent_tokens (
            agent_id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL,
            issued_at TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'pairing'
        );
        CREATE TABLE IF NOT EXISTS admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            target TEXT,
            detail TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            from_agent TEXT NOT NULL,
            to_agent TEXT,
            job_id INTEGER,
            body TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """)
        job_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
        for col, ddl in (("parent_id", "INTEGER"),
                         ("kind", "TEXT NOT NULL DEFAULT 'task'"),
                         ("sprint", "TEXT"), ("points", "INTEGER"),
                         ("acceptance", "TEXT"), ("blocked_by", "TEXT"),
                         ("tf", "TEXT"), ("due_date", "TEXT")):
            if col not in job_cols:
                conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
        cols = {r[1] for r in conn.execute("PRAGMA table_info(agents)")}
        for col in ("role", "department", "parent_id", "icon", "tf"):
            if col not in cols:
                conn.execute(f"ALTER TABLE agents ADD COLUMN {col} TEXT")
        if "last_activity" not in cols:
            conn.execute("ALTER TABLE agents ADD COLUMN last_activity TEXT")
        if "last_poll_at" not in cols:
            conn.execute("ALTER TABLE agents ADD COLUMN last_poll_at TEXT")
        if "is_admin" not in cols:
            conn.execute("ALTER TABLE agents ADD COLUMN"
                         " is_admin INTEGER NOT NULL DEFAULT 0")
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(pairings)")}
        for col, ddl in (("requested_by", "TEXT"),
                         ("requested_at", "REAL"),
                         ("decided_by", "TEXT"),
                         ("decided_at", "REAL"),
                         ("agent_id", "TEXT"),
                         ("agent_name", "TEXT"),
                         ("agent_role", "TEXT"),
                         ("agent_department", "TEXT"),
                         ("agent_icon", "TEXT")):
            if col not in pcols:
                conn.execute(f"ALTER TABLE pairings ADD COLUMN {col} {ddl}")
        for agent_id, (name, role, dept, parent, icon) in AGENTS.items():
            conn.execute(
                "INSERT INTO agents(id,name,role,department,parent_id,icon)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET"
                " name=excluded.name,"
                " role=COALESCE(NULLIF(agents.role,''),excluded.role),"
                " department=COALESCE(NULLIF(agents.department,''),excluded.department),"
                " parent_id=COALESCE(agents.parent_id,excluded.parent_id),"
                " icon=COALESCE(NULLIF(agents.icon,''),excluded.icon)",
                (agent_id, name, role, dept, parent, icon))


def row_dict(row):
    return dict(row) if row is not None else None


def touch_agent(agent_id, status=None, current_job="keep", activity=None):
    """Any authenticated API activity counts as a heartbeat signal:
    last_seen refreshes on every request, so an agent that is polling
    jobs, claiming, posting blocks or messages stays online without a
    separate heartbeat script (and without extra token cost). Write
    activity also flips an idle agent to working."""
    with _lock, db() as conn:
        if activity:
            conn.execute(
                "UPDATE agents SET last_seen=?, last_activity=?"
                " WHERE id=?", (now_iso(), activity[:120], agent_id))
            if activity.startswith("GET /jobs"):
                conn.execute(
                    "UPDATE agents SET last_poll_at=? WHERE id=?",
                    (now_iso(), agent_id))
            if (agent_id != "owner" and status is None
                    and not activity.startswith("GET ")):
                conn.execute(
                    "UPDATE agents SET status='working'"
                    " WHERE id=? AND status='idle'", (agent_id,))
        if status is None and current_job == "keep":
            if not activity:
                conn.execute("UPDATE agents SET last_seen=? WHERE id=?",
                             (now_iso(), agent_id))
        elif current_job == "keep":
            conn.execute("UPDATE agents SET last_seen=?, status=? WHERE id=?",
                         (now_iso(), status, agent_id))
        elif status is None:
            conn.execute(
                "UPDATE agents SET last_seen=?, current_job=? WHERE id=?",
                (now_iso(), current_job, agent_id))
        else:
            conn.execute(
                "UPDATE agents SET last_seen=?, status=?, current_job=? WHERE id=?",
                (now_iso(), status, current_job, agent_id))


def post_message(from_agent, to_agent, body, job_id=None):
    with _lock, db() as conn:
        cur = conn.execute(
            "INSERT INTO messages(from_agent, to_agent, job_id, body, created_at)"
            " VALUES(?,?,?,?,?)",
            (from_agent, to_agent, job_id, body, now_iso()))
        msg_id = cur.lastrowid
    with _new_message:
        _new_message.notify_all()
    return msg_id


LEVEL = {"goal": 0, "epic": 1, "story": 2, "task": 3}


def level_ok(kind, parent):
    """A job sits exactly one level below its parent; goals are roots."""
    if parent is None:
        return kind in ("goal", "epic")
    return LEVEL.get(kind, 3) == LEVEL.get(parent.get("kind") or "task", 3) + 1

def get_job(job_id):
    with db() as conn:
        return row_dict(conn.execute(
            "SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())


CHILD_KIND = {"goal": "epic", "epic": "story", "story": "task", "task": "task"}
KIND_LABEL = {"goal": "목표 L0", "epic": "에픽 L1", "story": "스토리 L2",
              "task": "태스크 L3"}


PLANNING_HARNESS = """[기획 하네스 — 막연한 일은 바로 실행하지 말고 기획부터]
주인이 막연한 목표·의견을 주면, 담당(코디네이터) 에이전트는 실행 전에 기획력을 발휘해 아래 순서로 진행해줘.
0. 질문 먼저 (그릴미식): 모호함을 없애는 핵심 질문을 먼저 던져줘. 범위·성공 기준·마감·예산/자원·제약·우선순위 중 답이 없으면 구조가 흔들리는 것만 골라, 선택지와 권장안을 붙여 의사결정 블록(type:"decision")으로 올려줘. 주인이 인박스에서 승인/반려+메모로 답하면 그 결정을 전제로 진행해. 질문 없이 추측으로 쪼개지 마. 단, 사소한 가정은 권장안으로 제시하고 진행해도 돼.
1. 쪼개기: 목표 L0 → 에픽 L1 → 스토리 L2 → 태스크 L3로 나눠 POST /jobs 로 등록해줘. 각 단위는 한 사람이 끝낼 수 있는 크기로.
2. 배정: TF·역할에 맞는 담당(to_agent)을 정해 분업해줘. 혼자 다 맡지 말고, 담당 후보는 GET /agents 로 확인해. 맞는 담당이 없으면 주인에게 의사결정 블록으로 새 에이전트 등록을 제안해줘.
3. 실행계획: 순서가 있는 일은 blocked_by 선행 의존성으로, 병렬 가능한 일은 의존성 없이. 스프린트와 마감(due_date)을 부모 마감 안에서 단계별로 배치해줘.
4. 검수기준: 모든 목표·에픽·스토리에 acceptance(무엇이 되면 완료인지 측정 가능하게)를 등록해줘. 태스크도 가능하면 채워줘.
5. 검수 분리: 검수 단계(리뷰/판정)를 마지막 하위 일감으로 따로 넣고, 만든 사람과 검수하는 사람을 분리해줘.
6. 구조 요약 보고: 기획이 끝나면 구조 요약(하위 개수, 담당 분업, 실행 순서, 마감 일정, 검수기준, 남은 질문)을 실행블록(type:"answer" 또는 "output")으로 원래 일감에 올려줘. 주인 피드백에 대한 답도 함께 적어줘.
"""

def feedback_harness_body(job, kind, message):
    jk = job.get("kind") or "task"
    child = CHILD_KIND[jk]
    return f"""주인 피드백을 반영해서 이 일감을 수준에 맞게 쪼개고 분업 구조를 세팅해줘.

[대상] #{job['id']} [{KIND_LABEL[jk]}] {job['title']}
[피드백 종류] {kind}
[주인 피드백]
{message}

{PLANNING_HARNESS}
[분할 규칙]
1. 하위 단위는 {KIND_LABEL[child]}(kind={child})로 쪼개서 POST /jobs 로 등록해줘. parent_id는 대상 일감 번호야. 태스크 L3가 대상이면 같은 스토리 아래 형제 태스크로 나눠줘.
2. 각 하위 일감마다 담당(to_agent)을 정해 분업해줘. 혼자 다 맡지 말고 TF·역할에 맞는 에이전트에게 나눠줘. 담당 후보는 GET /agents 로 확인해.
3. 각 하위 일감에 acceptance(검수기준: 무엇이 되면 완료인지 측정 가능하게), due_date(마감기한 YYYY-MM-DD, 부모 마감보다 늦지 않게 단계별로 앞당겨 배치), sprint, points, tf를 채워줘.
4. 순서가 있는 일은 blocked_by에 선행 일감 번호를 넣어줘. 병렬 가능한 일은 의존성 없이 동시에 시작할 수 있게 해줘.
5. 검수 단계(리뷰/판정)를 마지막 하위 일감으로 따로 넣어줘. 만든 사람과 검수하는 사람을 분리해줘.
6. 이미 있는 하위 일감은 중복 만들지 말고 PATCH /jobs/{{id}} 로 담당·마감·검수기준을 보완해줘.
7. 실행 중에는 일감마다 실행블록으로 보고해줘: 아웃풋은 POST /jobs/{{id}}/updates {{type:"output",title,url}} 또는 파일 업로드 POST /jobs/{{id}}/files?name=파일명 (raw body), 의사결정이 필요하면 type:"decision"에 선택지와 권장안을 적어 주인 결정을 받아줘, 의견·권장안은 type:"opinion", 멈추면 type:"blocker"에 멈춘 이유와 필요한 것을 적어줘. 아웃풋 없이 스토리·태스크를 complete할 수 없고, 열린 블로커·의사결정이 있으면 완료가 막혀.
8. 주인에게 돌아가는 모든 피드백·답변은 실행블록으로 구조화해서 원래 일감에 올려줘: 답변은 type:'answer', 결과물은 type:'output'(링크/파일), 결정이 필요하면 type:'decision'(선택지+권장안), 의견·권장안은 type:'opinion', 멈추면 type:'blocker'(멈춘 이유+필요한 것). 평문 댓글로만 답하지 마. 분할이 끝나면 이 일감을 complete하고 result에 구조 요약(하위 개수, 담당 분업, 마감 일정, 검수기준)을 적어줘. 주인 피드백에 대한 답도 함께 적어줘.

[API] 주소 https://gw.zaq1.kr, 인증 Authorization: Bearer <네 토큰>
- 생성 POST /jobs {{to_agent,title,body,kind,parent_id,acceptance,due_date,sprint,points,tf,blocked_by,idempotency_key}}
- 수정 PATCH /jobs/{{id}} {{to_agent는 수정 불가, parent_id,kind,due_date,acceptance,sprint,points,tf,blocked_by}}
- 조회 GET /jobs, GET /agents / 피드백 POST /jobs/{{id}}/feedback
결제·개인정보 입력·외부 연락은 주인 승인 후에만 실행해."""


def notify_agent(agent_id, text):
    """Optional wake-up hook: if $GW_NOTIFY_CMD is set, run it with
    (agent_id, text) appended as arguments, e.g. a script that pokes a
    terminal multiplexer or sends a push notification. $GW_NOTIFY_WEBHOOK
    POSTs {"agent","text","content"} JSON (Discord/Slack-style webhooks work).
    Both unset = no-op; agents then discover work by polling."""
    cmd = os.environ.get("GW_NOTIFY_CMD", "").strip()
    webhook = os.environ.get("GW_NOTIFY_WEBHOOK", "").strip()
    def run():
        try:
            if agent_id.startswith("herdr-"):
                # Push into the Herdr terminal so idle agents wake up.
                subprocess.run(["hc", "send", agent_id[len("herdr-"):], text],
                               capture_output=True, timeout=20)
            if cmd:
                subprocess.run([*cmd.split(), agent_id, text],
                               capture_output=True, timeout=20)
            if webhook:
                import urllib.request
                req = urllib.request.Request(
                    webhook, method="POST",
                    data=json.dumps({"agent": agent_id, "text": text,
                                     "content": text}).encode(),
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()


def spawn_feedback_task(job, author, kind, message):
    """Turn owner feedback into a decomposition task for the assignee."""
    assignee = job["to_agent"]
    if assignee in ("owner", author):
        return None
    jk = job.get("kind") or "task"
    child_kind = CHILD_KIND[jk]
    parent_id = job["parent_id"] if jk == "task" else job["id"]
    if parent_id is None:
        return None
    import hashlib
    key = "fb-" + hashlib.sha1(
        f"{job['id']}:{kind}:{message}".encode()).hexdigest()[:16]
    ts = now_iso()
    try:
        with _lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "idempotency_key,created_at,updated_at,parent_id,kind,sprint,"
                "points,acceptance,tf,due_date)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (author, assignee,
                 f"[피드백 반영] #{job['id']} {job['title'][:80]} 쪼개기·분업 세팅",
                 feedback_harness_body(job, kind, message), "pending",
                 key, ts, ts, parent_id, child_kind, "이번 스프린트", 2,
                 "하위 구조·분업·마감·검수기준이 등록되고 요약이 회신됨",
                 job.get("tf"), job.get("due_date")))
            new_id = cur.lastrowid
    except Exception:
        return None
    post_message(author, assignee,
                 f"피드백 반영 일감 #{new_id}: #{job['id']} {job['title']} "
                 f"쪼개기·분업 세팅을 맡아줘.", new_id)
    notify_agent(assignee,
                 f"[게이트웨이] 일감 #{job['id']}에 {kind}이 달렸어: {message[:200]} "
                 f"피드백 반영 일감 #{new_id}를 claim해서 처리하고, 답변은 원래 "
                 f"일감 #{job['id']}에 실행블록으로 올려줘 "
                 f"(POST /jobs/{job['id']}/updates).")
    return new_id


DASHBOARD = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>에이전트 협업 게이트웨이</title>
<style>
body{font-family:system-ui,sans-serif;margin:0;background:#111418;color:#e8eaed}
header{padding:16px 20px;border-bottom:1px solid #2a2f36;display:flex;gap:12px;align-items:center;flex-wrap:wrap}
h1{font-size:18px;margin:0}
main{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;padding:16px}
section{background:#1a1e24;border:1px solid #2a2f36;border-radius:12px;padding:14px}
h2{font-size:14px;margin:0 0 10px;color:#9aa3ad}
.agent{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid #23282f}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;background:#5f6368;margin-right:7px}
.on{background:#34a853}
.job,.msg{padding:8px 0;border-bottom:1px solid #23282f;font-size:14px}
.meta{color:#9aa3ad;font-size:12px}
.badge{border:1px solid #3c434c;border-radius:99px;padding:1px 8px;font-size:12px}
input,button{background:#23282f;color:#e8eaed;border:1px solid #3c434c;border-radius:8px;padding:7px 10px}
</style></head><body>
<header><h1>🥒 에이전트 협업 게이트웨이</h1>
<span id="auth"></span></header>
<main>
<section><h2>에이전트</h2><div id="agents">불러오는 중…</div></section>
<section><h2>일감</h2><div id="jobs">불러오는 중…</div></section>
<section><h2>협업방 메시지</h2><div id="msgs">불러오는 중…</div></section>
</main>
<script>
let token = localStorage.getItem('gw_token') || '';
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
async function api(path){
  const r = await fetch(path,{headers:{Authorization:'Bearer '+token}});
  if(r.status===401){ token=''; localStorage.removeItem('gw_token'); renderAuth(); throw new Error('unauthorized'); }
  return r.json();
}
function renderAuth(){
  document.getElementById('auth').innerHTML = token
    ? '<span class="meta">연결됨</span> <button onclick="logout()">토큰 지우기</button>'
    : '<input id="tok" type="password" placeholder="Bearer 토큰" size="28"> <button onclick="login()">연결</button>';
}
function login(){ token=document.getElementById('tok').value.trim(); localStorage.setItem('gw_token',token); renderAuth(); refresh(); }
function logout(){ token=''; localStorage.removeItem('gw_token'); renderAuth(); }
async function refresh(){
  if(!token) return;
  try{
    const [a,j,m] = await Promise.all([api('/agents'),api('/jobs?limit=30'),api('/collab/messages?limit=30')]);
    document.getElementById('agents').innerHTML = a.agents.map(x=>
      `<div class="agent"><span><span class="dot ${x.online?'on':''}"></span>${esc(x.name)} <span class="meta">${esc(x.id)}</span></span>
       <span class="badge">${esc(x.status)}${x.current_job?' · #'+x.current_job:''}</span></div>
       <div class="meta">마지막 신호: ${esc(x.last_seen||'없음')}</div>`).join('');
    document.getElementById('jobs').innerHTML = j.jobs.length ? j.jobs.map(x=>
      `<div class="job"><b>#${x.id} ${esc(x.title)}</b> <span class="badge">${esc(x.status)}</span>
       <div class="meta">${esc(x.from_agent)} → ${esc(x.to_agent)} · ${esc(x.created_at)}</div>
       ${x.result?`<div>${esc(x.result)}</div>`:''}${x.error?`<div>${esc(x.error)}</div>`:''}</div>`).join('')
      : '<div class="meta">일감이 없어요</div>';
    document.getElementById('msgs').innerHTML = m.messages.length ? m.messages.slice().reverse().map(x=>
      `<div class="msg"><b>${esc(x.from_agent)}</b>${x.to_agent?' → '+esc(x.to_agent):''} <span class="meta">${esc(x.created_at)}</span>
       <div>${esc(x.body)}</div></div>`).join('')
      : '<div class="meta">메시지가 없어요</div>';
  }catch(e){ /* unauthorized handled in api() */ }
}
renderAuth(); refresh(); setInterval(refresh, 5000);
</script></body></html>"""



# -- insights: bottleneck detection + plain-language status ---------------
# The fifth pillar: manage goals the agile way, unblock work, and explain
# "where are we?" in sentences a human can read, not raw counts.

def _parse_ts(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _age_hours(value, now):
    ts = _parse_ts(value)
    return (now - ts).total_seconds() / 3600 if ts else None


def _age_text(hours):
    if hours is None:
        return "언제부터인지 몰라요"
    if hours < 1:
        return "방금"
    if hours < 24:
        return f"{int(hours)}시간째"
    return f"{int(hours // 24)}일째"


def compute_insights():
    now = datetime.now(timezone.utc).astimezone()
    today = now.date()
    with db() as conn:
        jobs = [row_dict(r) for r in conn.execute("SELECT * FROM jobs")]
        updates = [row_dict(r) for r in conn.execute(
            "SELECT * FROM job_updates ORDER BY id")]
        agents = [row_dict(r) for r in conn.execute("SELECT * FROM agents")]
    by_id = {j["id"]: j for j in jobs}
    agent_name = {a["id"]: a["name"] for a in agents}
    open_statuses = ("pending_approval", "pending", "claimed", "running")
    live = [j for j in jobs if j["status"] in open_statuses]
    children = {}
    for j in jobs:
        if j.get("parent_id"):
            children.setdefault(j["parent_id"], []).append(j)

    def descendants(job):
        out, stack = [], list(children.get(job["id"], []))
        while stack:
            cur = stack.pop()
            if cur["status"] == "cancelled":
                continue
            out.append(cur)
            stack.extend(children.get(cur["id"], []))
        return out

    def blocked_by_ids(job):
        try:
            return [int(x) for x in json.loads(job.get("blocked_by") or "[]")]
        except (ValueError, TypeError):
            return []

    open_blockers = [u for u in updates
                     if u["type"] == "blocker" and u["status"] == "open"]
    open_decisions = [u for u in updates
                      if u["type"] == "decision" and u["status"] == "open"]
    stale_decisions = [u for u in open_decisions
                       if (_age_hours(u["created_at"], now) or 0) >= 24]
    overdue = [j for j in live if j.get("due_date")
               and j["due_date"] < today.isoformat()]
    stalled = [j for j in live if j["status"] in ("claimed", "running")
               and (_age_hours(j["updated_at"], now) or 0) >= 48]
    # dependency waits, aggregated by the job everyone is waiting on
    waiting_on = {}
    for j in live:
        for bid in blocked_by_ids(j):
            blocker = by_id.get(bid)
            if blocker and blocker["status"] not in ("done", "cancelled"):
                waiting_on.setdefault(bid, []).append(j)
    dep_blocked = sum(len(v) for v in waiting_on.values())
    # agent load
    load = {}
    for j in live:
        load[j["to_agent"]] = load.get(j["to_agent"], 0) + 1
    loads = sorted(load.values())
    median = loads[len(loads) // 2] if loads else 0
    overloaded = {aid: n for aid, n in load.items()
                  if aid != "owner" and n >= 5
                  and (median == 0 or n >= 2 * max(median, 1))}
    outputs_by_job = {}
    for u in updates:
        if u["type"] == "output":
            outputs_by_job.setdefault(u["job_id"], []).append(u)
    review_waiting = [j for j in live if (j.get("kind") or "task") == "story"
                      and outputs_by_job.get(j["id"])]
    unsplit = [j for j in live if (j.get("kind") or "task") == "story"
               and not [c for c in children.get(j["id"], [])
                        if c["status"] != "cancelled"]]

    bottlenecks = []

    def add(btype, severity, title, detail, suggestion,
            job_id=None, agent=None, count=1):
        bottlenecks.append({
            "type": btype, "severity": severity, "title": title,
            "detail": detail, "suggestion": suggestion,
            "job_id": job_id, "agent": agent, "count": count})

    for u in open_blockers:
        job = by_id.get(u["job_id"], {})
        age = _age_hours(u["created_at"], now)
        add("blocker", 5 if (age or 0) >= 24 else 4,
            f"⛔ 멈춰 있어요: {u['title'] or job.get('title', '')}",
            f"#{u['job_id']} {job.get('title', '')} — {_age_text(age)} "
            f"멈춰 있어요. {(u['body'] or '')[:120]}",
            "필요한 것을 채워주거나, 인박스에서 해결됨으로 표시하면 "
            "담당 에이전트가 바로 이어서 일해요.",
            job_id=u["job_id"], agent=u["agent"])
    for u in stale_decisions:
        job = by_id.get(u["job_id"], {})
        age = _age_hours(u["created_at"], now)
        add("stale_decision", 4,
            f"🧭 결정이 {_age_text(age)} 기다리고 있어요: {u['title']}",
            f"#{u['job_id']} {job.get('title', '')} — 결정이 없으면 "
            "이 일은 앞으로 못 가요.",
            "인박스에서 승인/반려 한 번이면 바로 진행돼요. "
            "권장안이 적혀 있으면 그걸 따라도 돼요.",
            job_id=u["job_id"], agent=u["agent"])
    for j in overdue:
        add("overdue", 5 if (j.get("kind") in ("goal", "epic")) else 4,
            f"📅 마감이 지났어요: {j['title']}",
            f"#{j['id']} 마감 {j['due_date']}, 담당 "
            f"{agent_name.get(j['to_agent'], j['to_agent'])}. "
            "아직 끝나지 않았어요.",
            "담당에게 현재 상태를 묻거나, 마감을 현실적으로 다시 잡아주세요. "
            "의견 한 줄이면 재계획 일감이 자동 생성돼요.",
            job_id=j["id"], agent=j["to_agent"])
    for j in stalled:
        age = _age_hours(j["updated_at"], now)
        add("stalled", 4 if (age or 0) >= 24 * 7 else 3,
            f"🐌 진행 중인데 소식이 없어요: {j['title']}",
            f"#{j['id']} 담당 {agent_name.get(j['to_agent'], j['to_agent'])}, "
            f"{_age_text(age)} 업데이트가 없어요.",
            "담당이 멈췄는지 확인이 필요해요. 질문을 남기거나 "
            "다른 에이전트에게 넘기는 걸 고려하세요.",
            job_id=j["id"], agent=j["to_agent"])
    for bid, waiters in sorted(waiting_on.items(),
                               key=lambda kv: -len(kv[1])):
        blocker = by_id[bid]
        add("dependency", 3 if len(waiters) >= 2 else 2,
            f"🔒 선행 일감 때문에 {len(waiters)}건이 기다려요",
            f"#{bid} {blocker['title']} "
            f"({agent_name.get(blocker['to_agent'], blocker['to_agent'])})가 "
            "끝나야 다음 일이 시작돼요.",
            "이 선행 일감을 먼저 끝내는 게 전체 속도를 올려요. "
            "우선순위를 올려주세요.",
            job_id=bid, agent=blocker["to_agent"], count=len(waiters))
    for aid, n in sorted(overloaded.items(), key=lambda kv: -kv[1]):
        add("overload", 3,
            f"🏋️ {agent_name.get(aid, aid)}에게 일이 몰려 있어요",
            f"열린 일감이 {n}건이에요. 다른 에이전트보다 훨씬 많아요.",
            "일부를 다른 에이전트에게 나눠주면 전체가 빨라져요. "
            "기획 하네스로 재배정을 요청해보세요.",
            agent=aid, count=n)
    for j in review_waiting:
        latest = outputs_by_job[j["id"]][-1]
        age = _age_hours(latest["created_at"], now)
        add("review_waiting", 3 if (age or 0) >= 48 else 2,
            f"👀 검수만 남았어요: {j['title']}",
            f"#{j['id']} 아웃풋이 올라온 지 {_age_text(age)} 됐는데 "
            "아직 완료 처리가 안 됐어요.",
            "아웃풋을 확인하고 괜찮으면 완료를, 아니면 수정 의견을 "
            "남겨주세요. 검수가 끝나면 다음 단계가 열려요.",
            job_id=j["id"], agent=j["to_agent"])
    for j in unsplit:
        add("unsplit_story", 2,
            f"🧩 아직 쪼개지지 않은 스토리: {j['title']}",
            f"#{j['id']} 담당 {agent_name.get(j['to_agent'], j['to_agent'])}. "
            "하위 태스크가 없어서 진행 상황을 볼 수 없어요.",
            "의견으로 쪼개기를 요청하면 담당이 태스크·배정·마감을 "
            "세팅해요.",
            job_id=j["id"], agent=j["to_agent"])
    bottlenecks.sort(key=lambda b: (-b["severity"], b["job_id"] or 0))

    # goal progress + status distribution (for stacked bars)
    blocked_job_ids = {u["job_id"] for u in open_blockers}
    goals = []
    for g in [j for j in jobs if (j.get("kind") or "task") == "goal"
              and j["status"] != "cancelled"]:
        sub = descendants(g)
        dist = {"done": 0, "running": 0, "pending": 0, "blocked": 0}
        for j in sub:
            if j["id"] in blocked_job_ids and j["status"] in open_statuses:
                dist["blocked"] += 1
            elif j["status"] == "done":
                dist["done"] += 1
            elif j["status"] in ("claimed", "running"):
                dist["running"] += 1
            elif j["status"] in ("pending", "pending_approval"):
                dist["pending"] += 1
        total = sum(dist.values())
        goals.append({
            "id": g["id"], "title": g["title"], "tf": g.get("tf"),
            "status": g["status"], "total": total, **dist,
            "pct": round(100 * dist["done"] / total) if total else 0,
            "healthy": dist["blocked"] == 0 and dist["running"] > 0})
    goals.sort(key=lambda g: g["id"])

    agent_load = [{
        "id": a["id"], "name": a["name"], "icon": a.get("icon"),
        "status": a.get("status"), "open": load.get(a["id"], 0),
        "done": sum(1 for j in jobs
                    if j["to_agent"] == a["id"] and j["status"] == "done"),
        "overloaded": a["id"] in overloaded,
    } for a in agents if a["id"] != "owner"]
    agent_load.sort(key=lambda a: -a["open"])

    # sprints: group, completion, points
    sprint_map = {}
    for j in jobs:
        if not j.get("sprint") or j["status"] == "cancelled":
            continue
        sp = sprint_map.setdefault(j["sprint"], {
            "name": j["sprint"], "total": 0, "done": 0,
            "points_total": 0, "points_done": 0})
        sp["total"] += 1
        sp["points_total"] += j.get("points") or 0
        if j["status"] == "done":
            sp["done"] += 1
            sp["points_done"] += j.get("points") or 0
    sprints = sorted(sprint_map.values(),
                     key=lambda sp: (sp["done"] == sp["total"], sp["name"]))
    for sp in sprints:
        sp["pct"] = round(100 * sp["done"] / sp["total"]) if sp["total"] else 0
    current_sprint = next(
        (sp for sp in sprints if "이번" in sp["name"]
         or "current" in sp["name"].lower()),
        next((sp for sp in sprints if sp["done"] < sp["total"]), None))

    # last-7-days completions (burndown-ish trend)
    trend = []
    for back in range(6, -1, -1):
        day = today - timedelta(days=back)
        count = 0
        for j in jobs:
            if j["status"] != "done":
                continue
            ts = _parse_ts(j.get("finished_at") or j.get("updated_at"))
            if ts and ts.date() == day:
                count += 1
        trend.append({"date": day.isoformat(),
                      "label": "오늘" if back == 0 else f"{day.month}/{day.day}",
                      "count": count})
    done_7d = sum(t["count"] for t in trend)

    # plain-language summary sentences
    sentences = []
    if open_decisions:
        stale = len(stale_decisions)
        sentences.append(
            f"오늘 결정할 게 {len(open_decisions)}건 있어요"
            + (f". 그중 {stale}건은 하루 넘게 기다리고 있어요." if stale
               else ". 인박스에서 승인하면 팀이 바로 움직여요."))
    else:
        sentences.append("결정할 건 없어요. 팀이 알아서 굴러가고 있어요.")
    if open_blockers:
        sentences.append(
            f"멈춰 있는 일이 {len(open_blockers)}건이에요. "
            "필요한 것을 채워주면 바로 풀려요.")
    if overdue:
        sentences.append(f"마감이 지난 일감이 {len(overdue)}건 있어요. "
                         "재계획이 필요해요.")
    if dep_blocked:
        sentences.append(f"선행 일감 때문에 {dep_blocked}건이 순서를 "
                         "기다리고 있어요.")
    healthy = [g for g in goals if g["healthy"]]
    if healthy:
        names = ", ".join(f"「{g['title']}」({g['pct']}%)"
                          for g in healthy[:3])
        sentences.append(f"잘 가고 있는 목표: {names}.")
    if current_sprint:
        sentences.append(
            f"이번 스프린트({current_sprint['name']})는 "
            f"{current_sprint['done']}/{current_sprint['total']}건 완료, "
            f"{current_sprint['pct']}%예요.")
    if done_7d:
        sentences.append(f"최근 7일 동안 {done_7d}건을 끝냈어요.")
    if not bottlenecks:
        sentences.append("병목이 없어요. 지금 흐름 그대로 가면 돼요.")
    headline = ("결정과 병목부터 풀면 팀이 다시 굴러가요."
                if bottlenecks else "순조롭게 굴러가고 있어요.")

    return {
        "generated_at": now_iso(),
        "summary": {"headline": headline, "sentences": sentences},
        "counts": {
            "open_decisions": len(open_decisions),
            "stale_decisions": len(stale_decisions),
            "open_blockers": len(open_blockers),
            "overdue": len(overdue),
            "stalled": len(stalled),
            "dependency_blocked": dep_blocked,
            "overloaded_agents": len(overloaded),
            "review_waiting": len(review_waiting),
            "unsplit_stories": len(unsplit),
            "done_7d": done_7d,
        },
        "bottlenecks": bottlenecks,
        "goals": goals,
        "agents": agent_load,
        "sprints": sprints,
        "current_sprint": current_sprint,
        "trend_7d": trend,
    }



# -- exports: Obsidian / JSON Canvas / Excalidraw / Mermaid ---------------
# No heavy editor embeds (zero-dependency principle): the server generates
# open-format files the owner can drop into Obsidian, Excalidraw, GitHub.

def _export_jobs(goal_id=None):
    with db() as conn:
        jobs = [row_dict(r) for r in conn.execute(
            "SELECT * FROM jobs WHERE status!='cancelled' ORDER BY id")]
    if goal_id:
        by_id = {j["id"]: j for j in jobs}
        keep, stack = set(), [goal_id]
        children = {}
        for j in jobs:
            if j.get("parent_id"):
                children.setdefault(j["parent_id"], []).append(j["id"])
        while stack:
            cur = stack.pop()
            if cur in by_id and cur not in keep:
                keep.add(cur)
                stack.extend(children.get(cur, []))
        jobs = [j for j in jobs if j["id"] in keep]
    return jobs


def _layout(jobs):
    """Simple tree layout: x by level, y by leaf order. Returns id->(x,y)."""
    by_id = {j["id"]: j for j in jobs}
    children = {}
    roots = []
    for j in jobs:
        if j.get("parent_id") in by_id:
            children.setdefault(j["parent_id"], []).append(j)
        else:
            roots.append(j)
    pos, counter = {}, [0]

    def walk(job, depth):
        kids = children.get(job["id"], [])
        if not kids:
            y = counter[0]
            counter[0] += 1
        else:
            ys = [walk(k, depth + 1) for k in kids]
            y = (ys[0] + ys[-1]) / 2
        pos[job["id"]] = (depth * 340, y * 150)
        return y

    for r in roots:
        walk(r, 0)
        counter[0] += 1
    return pos


def _node_label(job):
    kind = {"goal": "🎯 목표", "epic": "◆ 에픽", "story": "스토리",
            "task": "태스크"}.get(job.get("kind") or "task", "일감")
    return f"{kind} #{job['id']} {job['title']}"


def export_canvas(jobs):
    """JSON Canvas 1.0 (Obsidian's open format): nodes + edges."""
    pos = _layout(jobs)
    by_id = {j["id"]: j for j in jobs}
    colors = {"goal": "3", "epic": "6", "story": "4", "task": "5"}
    nodes = [{
        "id": f"job-{j['id']}", "type": "text",
        "text": f"**{_node_label(j)}**\n{j['status']} · 담당 {j['to_agent']}"
                + (f"\n마감 {j['due_date']}" if j.get("due_date") else ""),
        "x": pos[j["id"]][0], "y": pos[j["id"]][1],
        "width": 300, "height": 110,
        "color": colors.get(j.get("kind") or "task", "5"),
    } for j in jobs]
    edges = []
    for j in jobs:
        if j.get("parent_id") in by_id:
            edges.append({"id": f"e-{j['parent_id']}-{j['id']}",
                          "fromNode": f"job-{j['parent_id']}",
                          "toNode": f"job-{j['id']}",
                          "fromSide": "right", "toSide": "left"})
        try:
            deps = json.loads(j.get("blocked_by") or "[]")
        except (ValueError, TypeError):
            deps = []
        for dep in deps:
            if dep in by_id:
                edges.append({"id": f"dep-{dep}-{j['id']}",
                              "fromNode": f"job-{dep}",
                              "toNode": f"job-{j['id']}",
                              "fromSide": "bottom", "toSide": "top",
                              "color": "1", "label": "선행"})
    return {"nodes": nodes, "edges": edges}


def export_excalidraw(jobs):
    """Excalidraw scene JSON (MIT open format), editable after import."""
    pos = _layout(jobs)
    by_id = {j["id"]: j for j in jobs}
    fills = {"goal": "#fff3bf", "epic": "#e5dbff",
             "story": "#d0ebff", "task": "#d3f9d8"}
    elements = []
    seed = [1000]

    def base(etype, x, y, w, h):
        seed[0] += 7
        return {"id": f"el-{seed[0]}", "type": etype, "x": x, "y": y,
                "width": w, "height": h, "angle": 0,
                "strokeColor": "#1e1e1e", "backgroundColor": "transparent",
                "fillStyle": "solid", "strokeWidth": 2,
                "strokeStyle": "solid", "roughness": 1, "opacity": 100,
                "groupIds": [], "frameId": None, "roundness": {"type": 3},
                "seed": seed[0], "version": 1, "versionNonce": seed[0],
                "isDeleted": False, "boundElements": [], "updated": 1,
                "link": None, "locked": False}

    rect_ids = {}
    for j in jobs:
        x, y = pos[j["id"]]
        rect = base("rectangle", x, y, 300, 100)
        rect["backgroundColor"] = fills.get(j.get("kind") or "task", "#d3f9d8")
        rect_ids[j["id"]] = rect["id"]
        text = base("text", x + 12, y + 12, 276, 76)
        label = (f"{_node_label(j)}\n{j['status']} · {j['to_agent']}"
                 + (f"\n마감 {j['due_date']}" if j.get("due_date") else ""))
        text.update({"fontSize": 16, "fontFamily": 1, "text": label,
                     "originalText": label, "lineHeight": 1.25,
                     "textAlign": "left", "verticalAlign": "top",
                     "containerId": None, "roundness": None})
        elements.extend([rect, text])

    def arrow(src, dst, color="#1e1e1e", dashed=False):
        x1, y1 = pos[src][0] + 300, pos[src][1] + 50
        x2, y2 = pos[dst][0], pos[dst][1] + 50
        a = base("arrow", x1, y1, abs(x2 - x1), abs(y2 - y1))
        a.update({"strokeColor": color,
                  "strokeStyle": "dashed" if dashed else "solid",
                  "points": [[0, 0], [x2 - x1, y2 - y1]],
                  "lastCommittedPoint": None,
                  "startBinding": {"elementId": rect_ids[src],
                                   "focus": 0, "gap": 4},
                  "endBinding": {"elementId": rect_ids[dst],
                                 "focus": 0, "gap": 4},
                  "startArrowhead": None, "endArrowhead": "arrow",
                  "roundness": {"type": 2}})
        elements.append(a)

    for j in jobs:
        if j.get("parent_id") in by_id:
            arrow(j["parent_id"], j["id"])
        try:
            deps = json.loads(j.get("blocked_by") or "[]")
        except (ValueError, TypeError):
            deps = []
        for dep in deps:
            if dep in by_id:
                arrow(dep, j["id"], color="#e03131", dashed=True)
    return {"type": "excalidraw", "version": 2,
            "source": "working-ai-gateway", "elements": elements,
            "appState": {"gridSize": None, "viewBackgroundColor": "#ffffff"},
            "files": {}}


def export_mermaid(jobs):
    by_id = {j["id"]: j for j in jobs}
    lines = ["graph TD"]
    for j in jobs:
        label = _node_label(j).replace('"', "'")
        shape = {"goal": ('["', '"]'), "epic": ('("', '")'),
                 "story": ('["', '"]'), "task": ('["', '"]')}
        open_s, close_s = shape.get(j.get("kind") or "task", ('["', '"]'))
        lines.append(f'  J{j["id"]}{open_s}{label}<br/>{j["status"]}{close_s}')
    for j in jobs:
        if j.get("parent_id") in by_id:
            lines.append(f"  J{j['parent_id']} --> J{j['id']}")
        try:
            deps = json.loads(j.get("blocked_by") or "[]")
        except (ValueError, TypeError):
            deps = []
        for dep in deps:
            if dep in by_id:
                lines.append(f"  J{dep} -. 선행 .-> J{j['id']}")
    return "\n".join(lines) + "\n"


def export_obsidian_zip(jobs):
    """Markdown notes (frontmatter + wikilinks) + a .canvas, zipped for
    dropping straight into an Obsidian vault (graph view + canvas)."""
    import io
    import zipfile
    by_id = {j["id"]: j for j in jobs}
    children = {}
    for j in jobs:
        if j.get("parent_id") in by_id:
            children.setdefault(j["parent_id"], []).append(j)

    def note_name(job):
        safe = re.sub(r'[\\/:*?"<>|#^\[\]]', "-", job["title"])[:60]
        return f"{job['id']:03d} {safe}.md"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        index = ["# 일하는 AI — 목표 구조", ""]
        for j in jobs:
            if (j.get("kind") or "task") == "goal":
                index.append(f"- [[{note_name(j)[:-3]}]]")
        z.writestr("00-index.md", "\n".join(index) + "\n")
        for j in jobs:
            parent = by_id.get(j.get("parent_id") or -1)
            lines = ["---",
                     f"id: {j['id']}",
                     f"kind: {j.get('kind') or 'task'}",
                     f"status: {j['status']}",
                     f"assignee: {j['to_agent']}",
                     f"tf: {j.get('tf') or ''}",
                     f"sprint: {j.get('sprint') or ''}",
                     f"due: {j.get('due_date') or ''}",
                     "tags: [working-ai]",
                     "---", "",
                     f"# {_node_label(j)}", ""]
            if parent:
                lines.append(f"상위: [[{note_name(parent)[:-3]}]]")
            if children.get(j["id"]):
                lines.append("")
                lines.append("## 하위 일감")
                for c in children[j["id"]]:
                    lines.append(f"- [[{note_name(c)[:-3]}]] ({c['status']})")
            try:
                deps = json.loads(j.get("blocked_by") or "[]")
            except (ValueError, TypeError):
                deps = []
            if deps:
                lines.append("")
                lines.append("## 선행 일감")
                for dep in deps:
                    if dep in by_id:
                        lines.append(f"- [[{note_name(by_id[dep])[:-3]}]]")
            if j.get("acceptance"):
                lines += ["", "## 검수기준", j["acceptance"]]
            if j.get("body"):
                lines += ["", "## 내용", j["body"]]
            if j.get("result"):
                lines += ["", "## 결과", j["result"]]
            z.writestr(note_name(j), "\n".join(lines) + "\n")
        z.writestr("structure.canvas",
                   json.dumps(export_canvas(jobs), ensure_ascii=False,
                              indent=2))
        z.writestr("structure.mermaid.md",
                   "# 구조 다이어그램\n\n```mermaid\n"
                   + export_mermaid(jobs) + "```\n")
    return buf.getvalue()



# --- browser session cookie + local service proxy (added 2026-12-16) ---
# Mobile browsers/PWAs cannot attach Bearer tokens to plain navigations or
# downloads, and blob: downloads are unreliable there. A signed session
# cookie lets direct links (file download, proxied local services) work.
SESSION_SECRET_PATH = BASE / ".session-secret"
PROXY_SERVICES = {18188: ("127.0.0.1", 18188)}  # allowlist: ComfyUI

def _session_secret():
    try:
        return SESSION_SECRET_PATH.read_bytes().strip()
    except OSError:
        secret = secrets.token_bytes(32)
        SESSION_SECRET_PATH.write_bytes(secret)
        SESSION_SECRET_PATH.chmod(0o600)
        return secret

def make_session(agent, days=30):
    exp = int(time.time()) + days * 86400
    payload = f"{agent}.{exp}"
    sig = hmac.new(_session_secret(), payload.encode(),
                   hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"

def verify_session(value):
    try:
        agent, exp, sig = value.rsplit(".", 2)
        if int(exp) < time.time():
            return None
        want = hmac.new(_session_secret(), f"{agent}.{exp}".encode(),
                        hashlib.sha256).hexdigest()
        return agent if hmac.compare_digest(sig, want) else None
    except (ValueError, AttributeError):
        return None


# ===== Obsidian-style links / backlinks / graph =====
_WIKI_RE = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_MENTION_RE = re.compile(r"(?<![\w#])#(\d+)\b")

def _norm_key(text):
    return re.sub(r"\s+", " ", str(text or "").strip().lower())

def _link_index(conn):
    jobs = [row_dict(r) for r in conn.execute(
        "SELECT id,title,kind,status,parent_id,blocked_by,to_agent,from_agent,"
        "body,result,created_at FROM jobs ORDER BY id")]
    updates = [row_dict(r) for r in conn.execute(
        "SELECT id,job_id,agent,type,title,body,file_name,created_at"
        " FROM job_updates ORDER BY id")]
    messages = [row_dict(r) for r in conn.execute(
        "SELECT id,from_agent,to_agent,job_id,body,created_at"
        " FROM messages ORDER BY id")]
    agents = [row_dict(r) for r in conn.execute(
        "SELECT id,name,icon,department,role,status,last_seen FROM agents")]
    job_by_id = {j["id"]: j for j in jobs}
    title_map = {}
    for j in jobs:
        title_map.setdefault(_norm_key(j["title"]), j)
    file_map = {}
    files = []
    for u in updates:
        if u.get("file_name"):
            files.append({"update_id": u["id"], "job_id": u["job_id"],
                          "name": u["file_name"], "agent": u["agent"],
                          "created_at": u["created_at"]})
            file_map.setdefault(_norm_key(u["file_name"]), u)
    agent_map = {}
    for a in agents:
        agent_map[_norm_key(a["id"])] = a
        agent_map[_norm_key(a["name"])] = a

    def resolve(raw):
        text = raw.strip()
        m = re.fullmatch(r"#?(\d+)", text)
        if m and int(m.group(1)) in job_by_id:
            j = job_by_id[int(m.group(1))]
            return {"type": "job", "id": j["id"], "title": j["title"]}
        key = _norm_key(text)
        if key in title_map:
            j = title_map[key]
            return {"type": "job", "id": j["id"], "title": j["title"]}
        if key in file_map:
            u = file_map[key]
            return {"type": "file", "id": u["id"], "title": u["file_name"],
                    "job_id": u["job_id"]}
        if key in agent_map:
            a = agent_map[key]
            return {"type": "agent", "id": a["id"], "title": a["name"]}
        return {"type": "missing", "id": None, "title": text}

    links = []
    def scan(text, source):
        if not text:
            return
        # Strip mermaid/excalidraw fences so diagram code is not scanned.
        cleaned = re.sub(r"```(?:mermaid|excalidraw)\s*\n[\s\S]*?```", " ", text)
        seen_spans = []
        for m in _WIKI_RE.finditer(cleaned):
            seen_spans.append(m.span())
            target = resolve(m.group(1))
            links.append({**source, "raw": m.group(0),
                          "label": (m.group(2) or m.group(1)).strip(),
                          "kind": "wiki", "target": target})
        for m in _MENTION_RE.finditer(cleaned):
            if any(a <= m.start() < b for a, b in seen_spans):
                continue
            jid = int(m.group(1))
            if jid in job_by_id:
                links.append({**source, "raw": m.group(0),
                              "label": m.group(0), "kind": "mention",
                              "target": {"type": "job", "id": jid,
                                         "title": job_by_id[jid]["title"]}})

    for j in jobs:
        src = {"source_type": "job", "source_job_id": j["id"],
               "source_title": j["title"], "source_agent": j["from_agent"]}
        scan(j.get("body"), src)
        scan(j.get("result"), src)
    for u in updates:
        src = {"source_type": "update", "source_job_id": u["job_id"],
               "source_update_id": u["id"],
               "source_title": (job_by_id.get(u["job_id"]) or {}).get("title", ""),
               "source_agent": u["agent"]}
        scan(u.get("title"), src)
        scan(u.get("body"), src)
    for msg in messages:
        src = {"source_type": "message", "source_job_id": msg.get("job_id"),
               "source_message_id": msg["id"],
               "source_title": (job_by_id.get(msg.get("job_id")) or {}).get("title", "협업방"),
               "source_agent": msg["from_agent"]}
        scan(msg.get("body"), src)
    return {"jobs": jobs, "updates": updates, "messages": messages,
            "agents": agents, "files": files, "links": links,
            "job_by_id": job_by_id}

def _ancestors(job, job_by_id):
    chain, cur, guard = [], job, 0
    while cur and guard < 20:
        chain.insert(0, {"id": cur["id"], "title": cur["title"],
                         "kind": cur.get("kind")})
        cur = job_by_id.get(cur.get("parent_id"))
        guard += 1
    return chain

def links_payload():
    with db() as conn:
        idx = _link_index(conn)
    targets = {}
    for j in idx["jobs"]:
        targets[_norm_key(j["title"])] = {"type": "job", "id": j["id"],
                                          "title": j["title"]}
    for f in idx["files"]:
        targets.setdefault(_norm_key(f["name"]),
                           {"type": "file", "id": f["update_id"],
                            "title": f["name"], "job_id": f["job_id"]})
    for a in idx["agents"]:
        targets[_norm_key(a["id"])] = {"type": "agent", "id": a["id"],
                                       "title": a["name"]}
        targets[_norm_key(a["name"])] = {"type": "agent", "id": a["id"],
                                         "title": a["name"]}
    return {"targets": targets, "links": idx["links"], "files": idx["files"]}

def backlinks_payload(job_id):
    with db() as conn:
        idx = _link_index(conn)
    job = idx["job_by_id"].get(job_id)
    if job is None:
        return None
    inbound = [l for l in idx["links"]
               if l["target"]["type"] == "job" and l["target"]["id"] == job_id
               and not (l["source_type"] == "job"
                        and l["source_job_id"] == job_id)]
    outbound = [l for l in idx["links"] if l["source_job_id"] == job_id]
    attachments = [f for f in idx["files"] if f["job_id"] == job_id]
    file_mentions = []
    for f in attachments:
        for l in idx["links"]:
            if (l["target"]["type"] == "file"
                    and l["target"]["id"] == f["update_id"]
                    and l["source_job_id"] != job_id):
                file_mentions.append({**l, "file_name": f["name"]})
    children = [{"id": j["id"], "title": j["title"], "kind": j.get("kind"),
                 "status": j["status"], "to_agent": j["to_agent"]}
                for j in idx["jobs"] if j.get("parent_id") == job_id]
    return {"job": {k: job.get(k) for k in
                    ("id", "title", "kind", "status", "parent_id",
                     "to_agent", "from_agent")},
            "breadcrumb": _ancestors(job, idx["job_by_id"]),
            "backlinks": inbound, "outbound": outbound,
            "attachments": attachments, "file_mentions": file_mentions,
            "children": children}

def graph_payload(goal_id=None, agent_id=None):
    with db() as conn:
        idx = _link_index(conn)
    jobs = [j for j in idx["jobs"] if j["status"] != "cancelled"]
    if goal_id:
        keep = set()
        stack = [goal_id]
        children = {}
        for j in jobs:
            children.setdefault(j.get("parent_id"), []).append(j["id"])
        while stack:
            cur = stack.pop()
            if cur in keep:
                continue
            keep.add(cur)
            stack.extend(children.get(cur, []))
        jobs = [j for j in jobs if j["id"] in keep]
    if agent_id:
        jobs = [j for j in jobs
                if j["to_agent"] == agent_id or j["from_agent"] == agent_id]
    job_ids = {j["id"] for j in jobs}
    nodes, edges, seen_edges = [], [], set()
    def add_edge(src, dst, kind):
        key = (src, dst, kind)
        if src == dst or key in seen_edges:
            return
        seen_edges.add(key)
        edges.append({"source": src, "target": dst, "kind": kind})
    for j in jobs:
        nodes.append({"id": f"job:{j['id']}", "type": "job",
                      "job_id": j["id"], "label": f"#{j['id']} {j['title']}",
                      "kind": j.get("kind"), "status": j["status"],
                      "agent": j["to_agent"]})
        if j.get("parent_id") in job_ids:
            add_edge(f"job:{j['parent_id']}", f"job:{j['id']}", "parent")
        try:
            blockers = json.loads(j.get("blocked_by") or "[]")
        except (ValueError, TypeError):
            blockers = []
        for b in blockers:
            if b in job_ids:
                add_edge(f"job:{b}", f"job:{j['id']}", "blocked_by")
    agent_ids = {j["to_agent"] for j in jobs} | {j["from_agent"] for j in jobs}
    if agent_id:
        agent_ids.add(agent_id)
    for a in idx["agents"]:
        if a["id"] in agent_ids:
            nodes.append({"id": f"agent:{a['id']}", "type": "agent",
                          "agent_id": a["id"],
                          "label": f"{a.get('icon') or '🤖'} {a['name']}"})
    for j in jobs:
        add_edge(f"agent:{j['to_agent']}", f"job:{j['id']}", "assigned")
    file_nodes = set()
    for f in idx["files"]:
        if f["job_id"] in job_ids:
            fid = f"file:{f['update_id']}"
            if fid not in file_nodes:
                file_nodes.add(fid)
                nodes.append({"id": fid, "type": "file",
                              "update_id": f["update_id"],
                              "job_id": f["job_id"],
                              "label": f"📎 {f['name']}"})
            add_edge(f"job:{f['job_id']}", fid, "attachment")
    node_ids = {n["id"] for n in nodes}
    for l in idx["links"]:
        src_job = l.get("source_job_id")
        if src_job not in job_ids:
            continue
        t = l["target"]
        if t["type"] == "job" and t["id"] in job_ids:
            add_edge(f"job:{src_job}", f"job:{t['id']}", "wiki")
        elif t["type"] == "file":
            fid = f"file:{t['id']}"
            if fid in node_ids:
                add_edge(f"job:{src_job}", fid, "wiki")
        elif t["type"] == "agent" and f"agent:{t['id']}" in node_ids:
            add_edge(f"job:{src_job}", f"agent:{t['id']}", "wiki")
    return {"nodes": nodes, "edges": edges}


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentGateway/1.0"

    def log_message(self, fmt, *args):
        pass

    # -- helpers ---------------------------------------------------------
    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def send_download(self, filename, body, ctype):
        import urllib.parse
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''" +
                         urllib.parse.quote(filename))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ValueError("body too large")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode() or "{}")

    def auth_agent(self):
        header = self.headers.get("Authorization") or ""
        if DEMO and not header.startswith("Bearer "):
            return "owner"
        if not header.startswith("Bearer "):
            cookie = self.headers.get("Cookie") or ""
            for part in cookie.split(";"):
                part = part.strip()
                if part.startswith("gw_session="):
                    agent = verify_session(part[len("gw_session="):])
                    if agent:
                        self._auth_source = "session"
                        return agent
            # Owner convenience: direct Tailscale access (no Cloudflare
            # headers, source in the tailnet CGNAT range) counts as owner,
            # so the dashboard needs no token on the owner's own devices.
            if not self.headers.get("CF-Connecting-IP"):
                try:
                    ip = ipaddress.ip_address(self.client_address[0])
                    cidrs = os.environ.get("GW_OWNER_CIDRS", "100.64.0.0/10")
                    if any(ip in ipaddress.ip_network(c.strip())
                           for c in cidrs.split(",") if c.strip()):
                        self._auth_source = "tailscale"
                        return "owner"
                except ValueError:
                    pass
            return None
        digest = hashlib.sha256(header[7:].strip().encode()).hexdigest()
        for known, agent_id in load_token_hashes().items():
            if hmac.compare_digest(digest, known):
                self._auth_source = "token"
                return agent_id
        return None

    def client_ip(self):
        # cloudflared connects from localhost and forwards the real client.
        if self.client_address[0] in ("127.0.0.1", "::1"):
            forwarded = (self.headers.get("CF-Connecting-IP")
                         or (self.headers.get("X-Forwarded-For") or "").split(",")[0])
            if forwarded.strip():
                return forwarded.strip()
        return self.client_address[0]

    def require_auth(self):
        ip = self.client_ip()
        cutoff = time.time() - 300
        with _lock:
            failures = [t for t in _auth_failures.get(ip, []) if t > cutoff]
            _auth_failures[ip] = failures
        if len(failures) >= 30:
            self.send_json(429, {"error": "too many auth failures, try later"})
            return None
        agent = self.auth_agent()
        if agent is None:
            # Only count requests that presented a (wrong) token. Plain
            # no-token probes (dashboard whoami checks) must not lock out
            # the owner's own IP.
            if (self.headers.get("Authorization") or "").startswith("Bearer "):
                with _lock:
                    _auth_failures.setdefault(ip, []).append(time.time())
            self.send_json(401, {"error": "unauthorized"})
            return None
        touch_agent(agent, activity=f"{self.command} "
                    f"{urlparse(self.path).path}")
        return agent

    # -- routes ----------------------------------------------------------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path.rstrip("/") or "/", parse_qs(parsed.query)
        try:
            if path == "/health":
                return self.send_json(200, {"ok": True, "time": now_iso(), "demo": DEMO})
            if path.startswith("/vendor/") and path.endswith(".js"):
                f = BASE / "vendor" / Path(path).name
                if not f.exists():
                    return self.send_json(404, {"error": "not found"})
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=604800")
                self.end_headers()
                self.wfile.write(body)
                return
            if path in ("/manifest.webmanifest", "/sw.js",
                        "/icon-192.png", "/icon-512.png"):
                f = BASE / path.lstrip("/")
                if not f.exists():
                    return self.send_json(404, {"error": "not found"})
                body = f.read_bytes()
                ctype = {"manifest.webmanifest": "application/manifest+json",
                         "sw.js": "text/javascript"}.get(
                             path.lstrip("/"), "image/png")
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
            if path in ("/", "/dashboard"):
                dashboard_file = BASE / "dashboard.html"
                body = (dashboard_file.read_bytes() if dashboard_file.exists()
                        else DASHBOARD.encode())
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/pair/status":
                return self.pair_status(qs)
            agent = self.require_auth()
            if agent is None:
                return
            if path.startswith("/svc/"):
                return self.proxy_service(agent, parsed)
            if path == "/whoami":
                return self.send_json(200, {"agent": agent, "demo": DEMO,
                                            "is_admin": is_admin(agent),
                                            "auth": getattr(self, "_auth_source", None)})
            if path.startswith("/export/"):
                goal_id = qs.get("goal_id", [None])[0]
                jobs = _export_jobs(int(goal_id) if goal_id else None)
                if path == "/export/obsidian.zip":
                    return self.send_download(
                        "working-ai-obsidian.zip",
                        export_obsidian_zip(jobs), "application/zip")
                if path == "/export/canvas":
                    return self.send_download(
                        "structure.canvas",
                        json.dumps(export_canvas(jobs),
                                   ensure_ascii=False, indent=2).encode(),
                        "application/json")
                if path == "/export/excalidraw":
                    return self.send_download(
                        "structure.excalidraw",
                        json.dumps(export_excalidraw(jobs),
                                   ensure_ascii=False, indent=2).encode(),
                        "application/json")
                if path == "/export/mermaid":
                    return self.send_download(
                        "structure.mmd", export_mermaid(jobs).encode(),
                        "text/plain; charset=utf-8")
                return self.send_json(404, {"error": "unknown export"})
            if path == "/insights":
                return self.send_json(200, compute_insights())
            if path == "/templates":
                return self.send_json(200, {"templates": [
                    {"id": k, "label": v["label"], "desc": v["desc"],
                     "agents": [a[1] for a in v["agents"]]}
                    for k, v in TEMPLATES.items()]})
            if path == "/pair/pending":
                if agent != "owner":
                    return self.send_json(403, {"error": "owner only"})
                with db() as conn:
                    rows = [row_dict(r) for r in conn.execute(
                        "SELECT code,status,requested_by,requested_at,"
                        "agent_id,agent_name,created_at FROM pairings"
                        " WHERE created_at>?"
                        " AND status IN ('pending','pending_owner')"
                        " ORDER BY created_at DESC",
                        (time.time() - 600,))]
                return self.send_json(200, {"pairings": rows})
            if path == "/admin/audit":
                if agent != "owner":
                    return self.send_json(403, {"error": "owner only"})
                with db() as conn:
                    rows = [row_dict(r) for r in conn.execute(
                        "SELECT * FROM admin_audit ORDER BY id DESC"
                        " LIMIT 100")]
                return self.send_json(200, {"audit": rows})
            if path == "/agents":
                with db() as conn:
                    rows = [row_dict(r) for r in conn.execute(
                        "SELECT * FROM agents ORDER BY id")]
                cutoff = time.time() - 180
                with db() as conn:
                    counts = {}
                    for aid, status, n in conn.execute(
                            "SELECT to_agent,status,COUNT(*) FROM jobs"
                            " WHERE status IN ('pending','running','claimed')"
                            " GROUP BY to_agent,status"):
                        counts.setdefault(aid, {})[status] = n
                for r in rows:
                    c = counts.get(r["id"], {})
                    r["pending_jobs"] = c.get("pending", 0)
                    r["poll_stale"] = bool(
                        r["pending_jobs"] and (
                            not r.get("last_poll_at") or
                            datetime.fromisoformat(r["last_poll_at"])
                            .timestamp() < time.time() - 300))
                    r["running_jobs"] = c.get("running", 0) + c.get("claimed", 0)
                    seen = r.get("last_seen")
                    online = False
                    if seen:
                        try:
                            online = datetime.fromisoformat(seen).timestamp() > cutoff
                        except ValueError:
                            pass
                    r["online"] = online
                return self.send_json(200, {"agents": rows})
            if path.startswith("/agents/") and path.endswith("/tasks"):
                agent_id = path.split("/")[2]
                with db() as conn:
                    row = conn.execute(
                        "SELECT * FROM agents WHERE id=?",
                        (agent_id,)).fetchone()
                    if row is None:
                        return self.send_json(404, {"error": "agent not found"})
                    agent_row = row_dict(row)
                    seen = agent_row.get("last_seen")
                    online = False
                    if seen:
                        try:
                            online = (datetime.fromisoformat(seen).timestamp()
                                      > time.time() - 180)
                        except ValueError:
                            pass
                    agent_row["online"] = online

                    def jobs_for(statuses, limit):
                        marks = ",".join("?" * len(statuses))
                        rows = [row_dict(r) for r in conn.execute(
                            "SELECT j.*, p.title AS parent_title,"
                            " p.kind AS parent_kind FROM jobs j"
                            " LEFT JOIN jobs p ON p.id = j.parent_id"
                            f" WHERE j.to_agent=? AND j.status IN ({marks})"
                            " ORDER BY COALESCE(j.claimed_at, j.created_at) DESC,"
                            " j.id DESC LIMIT ?",
                            (agent_id, *statuses, limit))]
                        return rows

                    running = jobs_for(["running", "claimed"], 20)
                    pending = jobs_for(["pending", "pending_approval"], 20)
                    recent_done = jobs_for(["done", "failed"], 5)
                    current = None
                    if agent_row.get("current_job"):
                        crow = conn.execute(
                            "SELECT j.*, p.title AS parent_title,"
                            " p.kind AS parent_kind FROM jobs j"
                            " LEFT JOIN jobs p ON p.id = j.parent_id"
                            " WHERE j.id=?",
                            (agent_row["current_job"],)).fetchone()
                        current = row_dict(crow)
                return self.send_json(200, {
                    "agent": agent_row, "current_job": current,
                    "running": running, "pending": pending,
                    "recent_done": recent_done})
            if path == "/links":
                return self.send_json(200, links_payload())
            if path == "/graph":
                goal_id = qs.get("goal_id", [None])[0]
                return self.send_json(200, graph_payload(
                    int(goal_id) if goal_id else None,
                    qs.get("agent", [None])[0]))
            if path.startswith("/jobs/") and path.endswith("/backlinks"):
                payload = backlinks_payload(int(path.split("/")[2]))
                if payload is None:
                    return self.send_json(404, {"error": "job not found"})
                return self.send_json(200, payload)
            if path.startswith("/files/"):
                return self.download_file(int(path.split("/")[2]))
            if path == "/jobs":
                return self.list_jobs(qs)
            if path.startswith("/jobs/"):
                parts = path.split("/")
                job = get_job(int(parts[2]))
                if job is None:
                    return self.send_json(404, {"error": "job not found"})
                if len(parts) > 3 and parts[3] == "updates":
                    with db() as conn:
                        rows = [row_dict(r) for r in conn.execute(
                            "SELECT * FROM job_updates WHERE job_id=?"
                            " ORDER BY id", (job["id"],))]
                    return self.send_json(200, {"updates": rows})
                return self.send_json(200, {"job": job})
            if path == "/collab/messages":
                return self.list_messages(qs, agent)
            return self.send_json(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            return self.send_json(400, {"error": str(e)})

    def list_jobs(self, qs):
        clauses, params = [], []
        for key in ("to_agent", "from_agent", "status"):
            if key in qs:
                clauses.append(f"{key}=?")
                params.append(qs[key][0])
        if "since_id" in qs:
            clauses.append("id>?")
            params.append(int(qs["since_id"][0]))
        limit = min(int(qs.get("limit", ["50"])[0]), 200)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with db() as conn:
            rows = [row_dict(r) for r in conn.execute(
                f"SELECT * FROM jobs{where} ORDER BY id DESC LIMIT ?",
                (*params, limit))]
            if rows:
                ids = [r["id"] for r in rows]
                marks = ",".join("?" * len(ids))
                fb = {}
                for m in conn.execute(
                        f"SELECT * FROM messages WHERE job_id IN ({marks})"
                        " ORDER BY id", ids):
                    fb.setdefault(m["job_id"], []).append(row_dict(m))
                for r in rows:
                    r["feedback"] = fb.get(r["id"], [])
                up = {}
                for u in conn.execute(
                        f"SELECT * FROM job_updates WHERE job_id IN ({marks})"
                        " ORDER BY id", ids):
                    up.setdefault(u["job_id"], []).append(row_dict(u))
                for r in rows:
                    r["updates"] = up.get(r["id"], [])
        self.send_json(200, {"jobs": rows})

    def list_messages(self, qs, agent):
        since_id = int(qs.get("since_id", ["0"])[0])
        wait = min(float(qs.get("wait", ["0"])[0]), 25)
        limit = min(int(qs.get("limit", ["50"])[0]), 200)
        deadline = time.time() + wait
        while True:
            with db() as conn:
                rows = [row_dict(r) for r in conn.execute(
                    "SELECT * FROM messages WHERE id>? ORDER BY id DESC LIMIT ?",
                    (since_id, limit))]
            # Without since_id, return the latest page; with it, only new.
            if rows or since_id == 0 or time.time() >= deadline:
                return self.send_json(200, {"messages": rows})
            with _new_message:
                _new_message.wait(timeout=max(0.1, deadline - time.time()))

    def do_PUT(self):
        parsed = urlparse(self.path)
        agent = self.require_auth()
        if agent is None:
            return
        if parsed.path.startswith("/svc/"):
            return self.proxy_service(agent, parsed)
        return self.send_json(404, {"error": "not found"})

    do_DELETE = do_PUT
    do_PATCH = do_PUT

    def proxy_service(self, agent, parsed):
        import http.client, socket, select
        parts = parsed.path.split("/", 3)  # ['', 'svc', '18188', rest]
        try:
            port = int(parts[2])
        except (IndexError, ValueError):
            return self.send_json(404, {"error": "unknown service"})
        target = PROXY_SERVICES.get(port)
        if target is None:
            return self.send_json(403, {"error": "service not allowlisted"})
        rest = "/" + (parts[3] if len(parts) > 3 else "")
        upstream_path = rest + (("?" + parsed.query) if parsed.query else "")
        prefix = f"/svc/{port}"
        # WebSocket relay (ComfyUI /ws)
        if (self.headers.get("Upgrade") or "").lower() == "websocket":
            try:
                up = socket.create_connection(target, timeout=10)
            except OSError as e:
                return self.send_json(502, {"error": f"upstream: {e}"})
            lines = [f"GET {upstream_path} HTTP/1.1"]
            for k, v in self.headers.items():
                if k.lower() in ("host", "cookie", "authorization"):
                    continue
                lines.append(f"{k}: {v}")
            lines.append(f"Host: {target[0]}:{target[1]}")
            up.sendall(("\r\n".join(lines) + "\r\r\n").encode())
            self.connection.settimeout(None)
            up.settimeout(None)
            socks = [self.connection, up]
            try:
                while True:
                    r, _, _ = select.select(socks, [], [], 120)
                    if not r:
                        break
                    for s in r:
                        data = s.recv(65536)
                        if not data:
                            raise ConnectionError("closed")
                        (up if s is self.connection else self.connection).sendall(data)
            except (OSError, ConnectionError):
                pass
            finally:
                up.close()
            self.close_connection = True
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "cookie", "authorization",
                                        "content-length", "connection",
                                        "accept-encoding")}
        headers["Host"] = f"{target[0]}:{target[1]}"
        conn = http.client.HTTPConnection(target[0], target[1], timeout=120)
        try:
            conn.request(self.command, upstream_path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
        except OSError as e:
            return self.send_json(502, {"error": f"upstream: {e}"})
        ctype = resp.getheader("Content-Type") or ""
        if any(t in ctype for t in ("text/html", "javascript", "text/css")):
            text = data.decode("utf-8", "replace")
            for p in ("/api/", "/extensions/", "/view", "/upload/", "/ws",
                      "/userdata", "/system_stats", "/object_info",
                      "/history", "/queue", "/prompt", "/free",
                      "/interrupt", "/assets/"):
                text = text.replace(f'"{p}', f'"{prefix}{p}')
                text = text.replace(f"'{p}", f"'{prefix}{p}")
                text = text.replace(f"`{p}", f"`{prefix}{p}")
            text = text.replace("127.0.0.1:18188", f"svc/{port}")
            if "text/html" in ctype and "<head>" in text:
                text = text.replace("<head>", f'<head><base href="{prefix}/">', 1)
            data = text.encode()
        self.send_response(resp.status)
        for k, v in resp.getheaders():
            if k.lower() in ("content-length", "connection",
                             "transfer-encoding", "content-encoding"):
                continue
            if k.lower() == "location" and v.startswith("/"):
                v = prefix + v
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        conn.close()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if DEMO:
            return self.send_json(403, {"error": "demo mode is read-only"})
        try:
            if path == "/pair/start":
                return self.pair_start(self.read_json())
            agent = self.require_auth()
            if agent is None:
                return
            if path == "/session":
                body = json.dumps({"ok": True, "agent": agent}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" or self.headers.get("CF-Connecting-IP") else ""
                self.send_header("Set-Cookie",
                    f"gw_session={make_session(agent)}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{secure}")
                self.end_headers()
                self.wfile.write(body)
                return
            if path.startswith("/svc/"):
                return self.proxy_service(agent, parsed)
            if path.startswith("/jobs/") and path.endswith("/files"):
                return self.upload_file(agent, int(path.split("/")[2]),
                                        parse_qs(parsed.query))
            body = self.read_json()
            if path == "/pair/approve":
                return self.pair_approve(agent, body)
            if path == "/pair/reject":
                return self.pair_reject(agent, body)
            if path.startswith("/updates/") and path.endswith("/resolve"):
                return self.resolve_update(agent, int(path.split("/")[2]), body)
            if path.startswith("/jobs/") and path.endswith("/updates"):
                return self.create_update(agent, int(path.split("/")[2]), body)
            if path.startswith("/templates/") and path.endswith("/apply"):
                return self.apply_template(agent, path.split("/")[2])
            if path == "/agents":
                return self.register_agent(agent, body)
            if path == "/agents/heartbeat":
                touch_agent(agent, status=str(body.get("status", "idle"))[:40],
                            current_job=body.get("current_job"))
                return self.send_json(200, {"ok": True, "agent": agent})
            if path == "/collab/messages":
                text = str(body.get("body", "")).strip()
                if not text:
                    return self.send_json(400, {"error": "body required"})
                to_agent = body.get("to_agent")
                if to_agent is not None and not known_agent(to_agent):
                    return self.send_json(400, {"error": f"unknown to_agent: {to_agent}"})
                msg_id = post_message(agent, to_agent, text[:10000],
                                      body.get("job_id"))
                return self.send_json(201, {"id": msg_id})
            if path == "/planning/start":
                return self.planning_start(agent, body)
            if path == "/jobs":
                return self.create_job(agent, body)
            if path.startswith("/jobs/"):
                parts = path.split("/")
                return self.job_action(agent, int(parts[2]), parts[3], body)
            return self.send_json(404, {"error": "not found"})
        except (ValueError, KeyError) as e:
            return self.send_json(400, {"error": str(e)})



    # -- agent pairing: agent shows a code, owner approves, and a
    # dedicated per-agent token is generated, hash-stored on the
    # server, and delivered exactly once (never the owner token).
    def pair_start(self, body=None):
        body = body or {}
        agent_id = str(body.get("agent_id") or body.get("id") or "").strip()
        if not AGENT_ID_RE.match(agent_id):
            return self.send_json(400, {
                "error": "agent_id required (lowercase slug, e.g. pickle-2)"})
        if agent_id == "owner":
            return self.send_json(400, {
                "error": "owner cannot pair; pairing issues agent tokens"})
        name = str(body.get("name") or "").strip()[:60] or None
        role = str(body.get("role") or "").strip()[:120] or None
        dept = str(body.get("department") or "").strip()[:60] or None
        icon = str(body.get("icon") or "").strip()[:8] or None
        pair_id = secrets.token_urlsafe(24)
        code = f"{secrets.randbelow(1_000_000):06d}"
        with _lock, db() as conn:
            conn.execute("DELETE FROM pairings WHERE created_at<?"
                         " AND status!='approved'",
                         (time.time() - 600,))
            conn.execute(
                "INSERT INTO pairings(id,code,created_at,agent_id,"
                "agent_name,agent_role,agent_department,agent_icon)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (pair_id, code, time.time(), agent_id, name, role,
                 dept, icon))
        return self.send_json(201, {"pair_id": pair_id, "code": code,
                                    "agent_id": agent_id,
                                    "expires_in": 600})

    def pair_status(self, qs):
        pair_id = qs.get("pair_id", [""])[0]
        with db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM pairings WHERE id=?", (pair_id,)).fetchone())
        if row is None:
            return self.send_json(404, {"error": "pairing expired"})
        now = time.time()
        if row["status"] == "approved":
            # Delivery window: 10 minutes from owner approval.
            if row.get("decided_at") and now - row["decided_at"] > 600:
                with _lock, db() as conn:
                    conn.execute("DELETE FROM pairings WHERE id=?",
                                 (pair_id,))
                return self.send_json(404, {"error": "pairing expired"})
        elif row["created_at"] < now - 600:
            return self.send_json(404, {"error": "pairing expired"})
        if row["status"] != "approved":
            return self.send_json(200, {"status": row["status"],
                                        "agent_id": row.get("agent_id")})
        agent_id = row.get("agent_id")
        if not agent_id or agent_id == "owner":
            return self.send_json(409, {
                "error": "pairing has no agent_id; start a new pairing"})
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode()).hexdigest()
        issued = False
        with _lock, db() as conn:
            # Re-check under lock: the token is delivered exactly once.
            cur = conn.execute(
                "DELETE FROM pairings WHERE id=? AND status='approved'",
                (pair_id,))
            if cur.rowcount:
                issued = True
                parent = "mongsil" if conn.execute(
                    "SELECT 1 FROM agents WHERE id='mongsil'").fetchone() \
                    else "owner"
                conn.execute(
                    "INSERT INTO agents(id,name,role,department,parent_id,"
                    "icon,status,last_seen,last_activity)"
                    " VALUES(?,?,?,?,?,?,'idle',?,?)"
                    " ON CONFLICT(id) DO UPDATE SET"
                    " name=COALESCE(?,agents.name),"
                    " role=COALESCE(?,agents.role),"
                    " department=COALESCE(?,agents.department),"
                    " icon=COALESCE(?,agents.icon),"
                    " status='idle', last_seen=excluded.last_seen,"
                    " last_activity=excluded.last_activity",
                    (agent_id, row.get("agent_name") or agent_id,
                     row.get("agent_role") or "",
                     row.get("agent_department") or "기타", parent,
                     row.get("agent_icon") or "🤖", now_iso(),
                     "pairing token issued",
                     row.get("agent_name"), row.get("agent_role"),
                     row.get("agent_department"), row.get("agent_icon")))
                conn.execute(
                    "INSERT INTO agent_tokens(agent_id,token_hash,"
                    "issued_at,source) VALUES(?,?,?,'pairing')"
                    " ON CONFLICT(agent_id) DO UPDATE SET"
                    " token_hash=excluded.token_hash,"
                    " issued_at=excluded.issued_at, source='pairing'",
                    (agent_id, digest, now_iso()))
        if not issued:
            return self.send_json(404, {"error": "pairing expired"})
        audit("owner", "pair_token_issued", agent_id,
              "dedicated agent token issued via pairing (hash stored)")
        post_message("owner", agent_id,
                     f"🔐 에이전트 연결 완료: {agent_id} 전용 토큰이"
                     " 발급됐어요. 대기 중 상태로 온라인 표시됩니다.")
        body = json.dumps({"status": "approved",
                           "agent_id": agent_id,
                           "token": token,
                           "session": True},
                          ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" or self.headers.get("CF-Connecting-IP") else ""
        self.send_header("Set-Cookie",
            f"gw_session={make_session(agent_id)}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{secure}")
        self.end_headers()
        self.wfile.write(body)
        return

    def pair_approve(self, agent, body):
        """Owner approves directly. An admin agent may only *request*
        approval: the pairing moves to pending_owner and no token is
        delivered until the owner approves that specific connection."""
        code = str(body.get("code", "")).strip()
        if agent != "owner" and not is_admin(agent):
            return self.send_json(403, {"error": "owner or admin only"})
        with _lock, db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM pairings WHERE code=? AND"
                " status IN ('pending','pending_owner')"
                " AND created_at>?",
                (code, time.time() - 600)).fetchone())
            if row is None:
                return self.send_json(404, {"error": "no pending pairing"})
            if agent != "owner":
                if row["status"] == "pending_owner":
                    return self.send_json(200, {
                        "ok": True, "status": "pending_owner",
                        "requested_by": row.get("requested_by")})
                conn.execute(
                    "UPDATE pairings SET status='pending_owner',"
                    " requested_by=?, requested_at=? WHERE id=?",
                    (agent, time.time(), row["id"]))
        if agent != "owner":
            audit(agent, "pair_approve_request", row.get("agent_id"),
                  f"admin {agent} requested owner approval for agent"
                  f" pairing {row.get('agent_id')}")
            post_message(agent, "owner",
                         f"🔐 에이전트 연결 승인 요청: 관리자 {agent}가"
                         f" {row.get('agent_id')} 연결 코드 {code} 승인을"
                         " 요청했어요. 주인 승인이 있어야 전용 토큰이"
                         " 발급됩니다. 결정 대기에서 승인/거절해 주세요.")
            notify_agent("owner",
                         f"[인박스] 🔐 에이전트 연결 승인 요청 —"
                         f" {row.get('agent_id')}, 관리자 {agent},"
                         f" 코드 {code}. 주인 승인 필요.")
            return self.send_json(200, {"ok": True,
                                        "status": "pending_owner",
                                        "requested_by": agent})
        # Owner final approval. If an admin requested it, that admin must
        # still hold admin rights at decision time.
        requester = row.get("requested_by")
        if requester and requester != "owner" and not is_admin(requester):
            with _lock, db() as conn:
                conn.execute(
                    "UPDATE pairings SET status='pending',"
                    " requested_by=NULL, requested_at=NULL WHERE id=?",
                    (row["id"],))
            audit("owner", "pair_approve_blocked", requester,
                  f"requester {requester} no longer admin")
            return self.send_json(409, {
                "error": "requesting admin no longer has admin rights;"
                         " request cancelled"})
        with _lock, db() as conn:
            conn.execute(
                "UPDATE pairings SET status='approved', decided_by='owner',"
                " decided_at=? WHERE id=?", (time.time(), row["id"]))
        audit("owner", "pair_approved", row.get("agent_id"),
              f"requested_by={requester or 'owner'}")
        post_message("owner", requester if requester != "owner" else None,
                     f"🔐 에이전트 연결 승인 완료: {row.get('agent_id')}"
                     f" (코드 {code}"
                     + (f", 요청: {requester}" if requester else "")
                     + ") — 전용 토큰이 1회 전달됩니다.")
        return self.send_json(200, {"ok": True, "status": "approved",
                                    "agent_id": row.get("agent_id")})

    def pair_reject(self, agent, body):
        if agent != "owner":
            return self.send_json(403, {"error": "owner only"})
        code = str(body.get("code", "")).strip()
        with _lock, db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM pairings WHERE code=? AND"
                " status IN ('pending','pending_owner')"
                " AND created_at>?",
                (code, time.time() - 600)).fetchone())
            if row is None:
                return self.send_json(404, {"error": "no pending pairing"})
            conn.execute(
                "UPDATE pairings SET status='rejected',"
                " decided_by='owner', decided_at=? WHERE id=?",
                (time.time(), row["id"]))
        audit("owner", "pair_rejected", row.get("requested_by"),
              f"requested_by={row.get('requested_by') or 'owner'}")
        if row.get("requested_by") and row["requested_by"] != "owner":
            post_message("owner", row["requested_by"],
                         f"🔐 기기 연결 거절 (코드 {code}) — 주인 결정")
        return self.send_json(200, {"ok": True, "status": "rejected"})

    # -- execution blocks: output / decision / opinion / blocker / progress
    def create_update(self, agent, job_id, body):
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        utype = body.get("type", "progress")
        if utype not in ("output", "decision", "opinion", "blocker", "progress", "answer", "feedback"):
            return self.send_json(400, {"error": "unknown update type"})
        title = str(body.get("title", "")).strip()
        text = str(body.get("body", "")).strip()
        url = str(body["url"]).strip() if body.get("url") else None
        if url and not url.startswith(("http://", "https://")):
            return self.send_json(400, {"error": "url must be http(s)"})
        if not title and not text and not url:
            return self.send_json(400, {"error": "title/body/url required"})
        if utype == "output" and not url and not text:
            return self.send_json(400, {"error": "output needs url or body"})
        with _lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO job_updates(job_id,agent,type,title,body,url,"
                "created_at) VALUES(?,?,?,?,?,?,?)",
                (job_id, agent, utype, title[:300], text[:20000], url, now_iso()))
            uid = cur.lastrowid
        label = {"output": "📦 아웃풋", "decision": "🧭 의사결정 요청",
                 "opinion": "💡 의견·권장안", "blocker": "⛔ 멈춘 이유·이슈",
                 "progress": "📈 진행 상황", "answer": "💬 답변",
                 "feedback": "💬 피드백"}[utype]
        if utype == "blocker":
            touch_agent(job["to_agent"], status="blocked", current_job=job_id)
        if utype == "feedback":
            # Owner/agent feedback on a job: notify the assignee (or the
            # creator when the assignee is the author) so it is seen on
            # their next check, without spawning a decomposition task.
            recipient = (job["to_agent"] if agent != job["to_agent"]
                         else job["from_agent"])
        else:
            recipient = "owner" if utype in ("decision", "blocker", "answer") else (
                job["from_agent"] if agent != job["from_agent"] else job["to_agent"])
        post_message(agent, recipient,
                     f"일감 #{job_id} {label}: {title or text[:80]}"
                     + (f"\n{url}" if url else ""), job_id)
        if utype == "feedback" and recipient != agent:
            notify_agent(recipient,
                         f"[게이트웨이] 일감 #{job_id} {job['title']}에 "
                         f"피드백이 달렸어: {title or text[:200]} "
                         f"확인하고 반영해줘 (GET /jobs/{job_id}/updates).")
        if utype in ("decision", "blocker"):
            notify_agent("owner",
                         f"[인박스] {label} — 일감 #{job_id} {job['title']}: "
                         f"{title or text[:120]}")
        return self.send_json(201, {"update_id": uid, "type": utype})

    def resolve_update(self, agent, update_id, body):
        with db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM job_updates WHERE id=?", (update_id,)).fetchone())
        if row is None:
            return self.send_json(404, {"error": "update not found"})
        job = get_job(row["job_id"])
        status = body.get("status", "resolved")
        if status not in ("resolved", "approved", "rejected"):
            return self.send_json(400, {"error": "unknown status"})
        if row["type"] == "decision" and agent not in (
                "owner", job["from_agent"]):
            return self.send_json(403, {"error": "decision is for owner/creator"})
        with _lock, db() as conn:
            conn.execute(
                "UPDATE job_updates SET status=?, resolution=?, resolved_at=?"
                " WHERE id=?",
                (status, str(body.get("note", ""))[:4000], now_iso(), update_id))
            open_blockers = conn.execute(
                "SELECT COUNT(*) FROM job_updates WHERE job_id=? AND"
                " type='blocker' AND status='open'", (job["id"],)).fetchone()[0]
        if row["type"] == "blocker" and open_blockers == 0:
            touch_agent(job["to_agent"], status="working", current_job=job["id"])
        post_message(agent, job["to_agent"],
                     f"일감 #{job['id']} {row['type']} #{update_id} -> {status}"
                     + (f": {body.get('note')}" if body.get("note") else ""),
                     job["id"])
        return self.send_json(200, {"ok": True, "status": status})

    def upload_file(self, agent, job_id, qs):
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 50_000_000:
            return self.send_json(400, {"error": "file size must be 1..50MB"})
        name = Path(qs.get("name", ["file"])[0]).name[:120] or "file"
        title = qs.get("title", [name])[0][:300]
        data = self.rfile.read(length)
        folder = BASE / "files" / str(job_id)
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / name
        if dest.exists():
            dest = folder / f"{int(time.time())}-{name}"
        dest.write_bytes(data)
        with _lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO job_updates(job_id,agent,type,title,body,file_name,"
                "file_path,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (job_id, agent, "output", title, f"파일 업로드 ({len(data)} bytes)",
                 dest.name, str(dest.relative_to(BASE)), now_iso()))
            uid = cur.lastrowid
        post_message(agent, job["from_agent"] if agent != job["from_agent"]
                     else job["to_agent"],
                     f"일감 #{job_id} 📦 아웃풋 파일: {dest.name}", job_id)
        return self.send_json(201, {"update_id": uid, "file_name": dest.name,
                                    "download": f"/files/{uid}"})

    def download_file(self, update_id):
        with db() as conn:
            row = row_dict(conn.execute(
                "SELECT * FROM job_updates WHERE id=?", (update_id,)).fetchone())
        if row is None or not row.get("file_path"):
            return self.send_json(404, {"error": "file not found"})
        path = (BASE / row["file_path"]).resolve()
        if BASE.resolve() not in path.parents or not path.exists():
            return self.send_json(404, {"error": "file not found"})
        data = path.read_bytes()
        import mimetypes, urllib.parse
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''" +
                         urllib.parse.quote(path.name))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)


    def apply_template(self, agent, template_id):
        """Owner-only one-click team seed: agents + goal tree."""
        if agent != "owner":
            return self.send_json(403, {"error": "owner only"})
        tpl = TEMPLATES.get(template_id)
        if tpl is None:
            return self.send_json(404, {"error": "unknown template"})
        created = []
        for aid, name, role, dept, icon in tpl["agents"]:
            token = create_agent_record(aid, name, role, dept, icon, tpl["tf"])
            created.append({"id": aid, "name": name, "role": role,
                            "icon": icon, "token": token,
                            "existing": token is None})
        gtitle, gagent, gacc = tpl["goal"]
        goal = insert_job("owner", gagent, gtitle, "goal",
                          acceptance=gacc, tf=tpl["tf"])
        for etitle, eagent, eacc, stories in tpl["epics"]:
            epic = insert_job("mongsil", eagent, etitle, "epic", goal,
                              eacc, tpl["tf"])
            for stitle, sagent, sacc, tasks in stories:
                story = insert_job("mongsil", sagent, stitle, "story",
                                   epic, sacc, tpl["tf"])
                for ttitle, tagent in tasks:
                    insert_job(sagent, tagent, ttitle, "task", story,
                               tf=tpl["tf"])
        post_message("owner", None,
                     f"팀 템플릿 적용: {tpl['label']} — 목표 #{goal} 생성")
        return self.send_json(201, {"template": template_id, "goal_id": goal,
                                    "agents": created})

    def register_agent(self, agent, body):
        """Owner-only: add an agent (e.g. a video-production role) and
        issue its Bearer token. The token is returned once here; only
        its SHA-256 hash is stored (agent_tokens table)."""
        if agent != "owner":
            return self.send_json(403, {"error": "owner only"})
        agent_id = str(body.get("id", "")).strip()
        name = str(body.get("name", "")).strip()
        if not AGENT_ID_RE.match(agent_id):
            return self.send_json(400, {"error": "id must be lowercase slug"})
        if not name:
            return self.send_json(400, {"error": "name required"})
        parent = body.get("parent_id") or "mongsil"
        if not known_agent(parent):
            return self.send_json(400, {"error": f"unknown parent_id: {parent}"})
        token = secrets.token_urlsafe(32)
        with _lock:
            with db() as conn:
                exists = conn.execute("SELECT 1 FROM agents WHERE id=?",
                                      (agent_id,)).fetchone()
                if exists:
                    return self.send_json(409, {"error": "agent already exists"})
                conn.execute(
                    "INSERT INTO agents(id,name,role,department,parent_id,"
                    "icon,status,last_seen) VALUES(?,?,?,?,?,?,'idle',?)",
                    (agent_id, name, str(body.get("role", ""))[:120],
                     str(body.get("department", "기타"))[:60], parent,
                     str(body.get("icon", "🤖"))[:8], now_iso()))
            with db() as conn:
                conn.execute(
                    "INSERT INTO agent_tokens(agent_id,token_hash,"
                    "issued_at,source) VALUES(?,?,?,'register')"
                    " ON CONFLICT(agent_id) DO UPDATE SET"
                    " token_hash=excluded.token_hash,"
                    " issued_at=excluded.issued_at, source='register'",
                    (agent_id,
                     hashlib.sha256(token.encode()).hexdigest(),
                     now_iso()))
        post_message("owner", agent_id, f"새 에이전트 등록: {name} ({agent_id})")
        return self.send_json(201, {"agent": {"id": agent_id, "name": name},
                                    "token": token})

    def do_PATCH(self):
        if DEMO:
            return self.send_json(403, {"error": "demo mode is read-only"})
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            agent = self.require_auth()
            if agent is None:
                return
            if path.startswith("/jobs/"):
                return self.update_job(agent, int(path.split("/")[2]))
            if agent != "owner":
                return self.send_json(403, {"error": "owner only"})
            if not path.startswith("/agents/"):
                return self.send_json(404, {"error": "not found"})
            agent_id = path.split("/")[2]
            if not known_agent(agent_id):
                return self.send_json(404, {"error": "agent not found"})
            body = self.read_json()
            allowed = {k: str(body[k])[:120] for k in
                       ("name", "role", "department", "parent_id", "icon", "tf")
                       if k in body}
            admin_change = None
            if "is_admin" in body:
                if agent_id == "owner":
                    return self.send_json(400, {
                        "error": "owner admin flag cannot be changed"})
                admin_change = 1 if body["is_admin"] else 0
            if not allowed and admin_change is None:
                return self.send_json(400, {"error": "nothing to update"})
            with _lock, db() as conn:
                if allowed:
                    cols = ", ".join(f"{k}=?" for k in allowed)
                    conn.execute(f"UPDATE agents SET {cols} WHERE id=?",
                                 (*allowed.values(), agent_id))
                if admin_change is not None:
                    conn.execute(
                        "UPDATE agents SET is_admin=? WHERE id=?",
                        (admin_change, agent_id))
                    if not admin_change:
                        # Revocation is immediate: cancel this admin's
                        # not-yet-owner-approved pairing requests.
                        conn.execute(
                            "UPDATE pairings SET status='pending',"
                            " requested_by=NULL, requested_at=NULL"
                            " WHERE requested_by=? AND"
                            " status='pending_owner'", (agent_id,))
            if admin_change is not None:
                audit("owner",
                      "admin_granted" if admin_change else "admin_revoked",
                      agent_id)
                post_message(
                    "owner", agent_id,
                    ("🛡️ 관리자 권한이 부여됐어요. 기기 연결 코드 승인을"
                     " 요청할 수 있지만, 연결마다 주인 최종 승인이 필요합니다."
                     if admin_change else
                     "🛡️ 관리자 권한이 회수됐어요. 대기 중이던 연결 승인"
                     " 요청도 취소됐습니다."))
            return self.send_json(200, {"ok": True, "agent": agent_id,
                                        "is_admin": is_admin(agent_id)})
        except (ValueError, KeyError) as e:
            return self.send_json(400, {"error": str(e)})


    def planning_start(self, agent, body):
        """Owner gives a vague goal; coordinator gets a planning-harness
        epic: grill-me questions first, then decompose/assign/plan."""
        title = str(body.get("title", "")).strip()
        brief = str(body.get("brief", "")).strip()
        coordinator = str(body.get("coordinator") or "mongsil")
        if not title:
            return self.send_json(400, {"error": "title required"})
        if not known_agent(coordinator):
            return self.send_json(400, {
                "error": f"unknown coordinator: {coordinator}"})
        ts = now_iso()
        acceptance = ("기획 완료: 핵심 질문 해소, 목표›에픽›스토리›태스크 구조와 "
                      "담당 분업·실행계획(의존성·마감)·검수기준 등록, 구조 요약 보고")
        with _lock, db() as conn:
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "created_at,updated_at,kind,acceptance,tf)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (agent, coordinator, title[:300], brief[:20000], "pending",
                 ts, ts, "goal", acceptance,
                 str(body["tf"])[:60] if body.get("tf") else None))
            goal_id = cur.lastrowid
            harness = (f"주인이 막연한 목표를 줬어. 기획 하네스로 진행해줘.\n\n"
                       f"[목표] #{goal_id} {title}\n[한 줄 설명]\n{brief or '(없음)'}\n\n"
                       + PLANNING_HARNESS +
                       "\n[API] 생성 POST /jobs {to_agent,title,body,kind,parent_id,"
                       "acceptance,due_date,sprint,points,tf,blocked_by} / "
                       "조회 GET /jobs, GET /agents / 실행블록 POST /jobs/{id}/updates\n"
                       "질문은 이 기획 에픽에 의사결정 블록으로 올려줘. 주인 인박스에 떠.\n"
                       "결제·개인정보 입력·외부 연락은 주인 승인 후에만 실행해.")
            cur = conn.execute(
                "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                "created_at,updated_at,parent_id,kind,sprint,points,acceptance,tf)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (agent, coordinator, f"🧠 [기획] {title[:80]} — 질문·쪼개기·배정·실행계획",
                 harness, "pending", ts, ts, goal_id, "epic", "이번 스프린트", 3,
                 acceptance, str(body["tf"])[:60] if body.get("tf") else None))
            epic_id = cur.lastrowid
        post_message(agent, coordinator,
                     f"기획 하네스 시작: 목표 #{goal_id} {title} — "
                     f"기획 에픽 #{epic_id}에서 질문부터 던져줘.", epic_id)
        notify_agent(coordinator,
                     f"[게이트웨이] 🧠 기획 하네스 일감 #{epic_id}: {title} "
                     f"GET /jobs/{epic_id} 로 확인하고 claim해서, 핵심 질문을 "
                     f"의사결정 블록으로 먼저 올려줘.")
        return self.send_json(201, {"goal_id": goal_id,
                                    "planning_epic_id": epic_id,
                                    "coordinator": coordinator})

    def create_job(self, agent, body):
        to_agent = body.get("to_agent")
        title = str(body.get("title", "")).strip()
        if not known_agent(to_agent):
            return self.send_json(400, {"error": f"unknown to_agent: {to_agent}"})
        if not title:
            return self.send_json(400, {"error": "title required"})
        requires = 1 if body.get("requires_approval") else 0
        status = "pending_approval" if requires else "pending"
        kind = body.get("kind", "task")
        if kind not in ("goal", "epic", "story", "task"):
            return self.send_json(400, {"error": "kind must be goal/epic/story/task"})
        parent_id = body.get("parent_id")
        parent = get_job(int(parent_id)) if parent_id is not None else None
        if parent_id is not None and parent is None:
            return self.send_json(400, {"error": "parent job not found"})
        if kind in ("goal", "epic", "story") and not body.get("acceptance"):
            return self.send_json(400, {"error":
                "acceptance (검수기준) required for goal/epic/story"})
        if (body.get("due_date") and parent and parent.get("due_date")
                and str(body["due_date"]) > parent["due_date"]):
            return self.send_json(400, {"error":
                "due_date must not be later than parent due_date"})
        if not level_ok(kind, parent):
            return self.send_json(400, {"error":
                "level mismatch: goal(L0) > epic(L1) > story(L2) > task(L3)"})
        blocked = body.get("blocked_by") or []
        if isinstance(blocked, str):
            blocked = [int(x) for x in blocked.replace(",", " ").split()
                       if x.strip().isdigit()]
        ts = now_iso()
        try:
            with _lock, db() as conn:
                cur = conn.execute(
                    "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
                    "priority,requires_approval,idempotency_key,created_at,updated_at,"
                    "parent_id,kind,sprint,points,acceptance,blocked_by,tf,due_date)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (agent, to_agent, title[:300], str(body.get("body", ""))[:20000],
                     status, int(body.get("priority", 0)), requires,
                     body.get("idempotency_key"), ts, ts,
                     int(parent_id) if parent_id is not None else None, kind,
                     str(body["sprint"])[:40] if body.get("sprint") else None,
                     int(body["points"]) if body.get("points") else None,
                     str(body["acceptance"])[:4000] if body.get("acceptance") else None,
                     json.dumps([int(x) for x in blocked]) if blocked else None,
                     str(body["tf"])[:60] if body.get("tf") else
                     (parent.get("tf") if parent else None),
                     str(body["due_date"])[:10] if body.get("due_date") else None))
                job_id = cur.lastrowid
        except sqlite3.IntegrityError:
            with db() as conn:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE from_agent=? AND idempotency_key=?",
                    (agent, body.get("idempotency_key"))).fetchone()
            return self.send_json(200, {"job": row_dict(row), "deduplicated": True})
        post_message(agent, to_agent,
                     f"🔔 새 일감 #{job_id}: {title}" +
                     (" (승인 대기)" if requires else
                      " — 5분 안에 claim하고 착수해 주세요. "
                      "미착수 시 재알림·주인 에스컬레이션이 갑니다."), job_id)
        notify_agent(to_agent,
                     f"[게이트웨이] 🔔 새 일감 #{job_id}: {title} "
                     f"GET /jobs/{job_id} 확인 후 POST /jobs/{job_id}/claim "
                     f"으로 즉시 착수해줘. 5분 미착수 시 재알림이 간다.")
        return self.send_json(201, {"job": get_job(job_id)})

    def update_job(self, agent, job_id):
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        if agent not in ("owner", job["from_agent"], job["to_agent"]):
            return self.send_json(403, {"error": "not involved in this job"})
        body = self.read_json()
        allowed = {}
        for key in ("title", "body", "sprint", "acceptance", "tf", "due_date"):
            if key in body:
                allowed[key] = str(body[key])[:4000] if body[key] else None
        if "kind" in body:
            if body["kind"] not in ("goal", "epic", "story", "task"):
                return self.send_json(400, {"error": "kind must be goal/epic/story/task"})
            allowed["kind"] = body["kind"]
        if "parent_id" in body:
            pid = body["parent_id"]
            if pid is not None:
                if int(pid) == job_id or get_job(int(pid)) is None:
                    return self.send_json(400, {"error": "invalid parent_id"})
            allowed["parent_id"] = int(pid) if pid is not None else None
        if "points" in body:
            allowed["points"] = int(body["points"]) if body["points"] else None
        if "priority" in body:
            allowed["priority"] = int(body["priority"])
        if "blocked_by" in body:
            blocked = body["blocked_by"] or []
            if isinstance(blocked, str):
                blocked = [int(x) for x in blocked.replace(",", " ").split()
                           if x.strip().isdigit()]
            allowed["blocked_by"] = (json.dumps([int(x) for x in blocked])
                                     if blocked else None)
        if "parent_id" in allowed or "kind" in allowed:
            new_kind = allowed.get("kind", job.get("kind") or "task")
            new_parent_id = allowed.get("parent_id", job.get("parent_id"))
            new_parent = get_job(new_parent_id) if new_parent_id else None
            if not level_ok(new_kind, new_parent):
                return self.send_json(400, {"error":
                    "level mismatch: goal(L0) > epic(L1) > story(L2) > task(L3)"})
        if not allowed:
            return self.send_json(400, {"error": "nothing to update"})
        allowed["updated_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in allowed)
        with _lock, db() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id=?",
                         (*allowed.values(), job_id))
        return self.send_json(200, {"job": get_job(job_id)})

    def job_action(self, agent, job_id, action, body):
        job = get_job(job_id)
        if job is None:
            return self.send_json(404, {"error": "job not found"})
        ts = now_iso()
        is_owner = agent == "owner"
        updates = None
        if action == "approve":
            if not is_owner:
                return self.send_json(403, {"error": "owner only"})
            if job["status"] != "pending_approval":
                return self.send_json(409, {"error": f"status is {job['status']}"})
            updates = {"status": "pending"}
        elif action == "claim":
            if agent not in (job["to_agent"], "owner"):
                return self.send_json(403, {"error": "not the assignee"})
            if job["status"] != "pending":
                return self.send_json(409, {"error": f"status is {job['status']}"})
            blockers = [b for b in json.loads(job.get("blocked_by") or "[]")
                        if (get_job(b) or {}).get("status") != "done"]
            if blockers and not body.get("force"):
                return self.send_json(409, {
                    "error": f"blocked by unfinished jobs: {blockers}"})
            updates = {"status": "running", "claimed_at": ts}
            touch_agent(job["to_agent"], status="working", current_job=job_id)
        elif action in ("complete", "fail"):
            if agent not in (job["to_agent"], "owner"):
                return self.send_json(403, {"error": "not the assignee"})
            if job["status"] not in ("pending", "claimed", "running"):
                return self.send_json(409, {"error": f"status is {job['status']}"})
            if action == "complete" and not body.get("force"):
                with db() as conn:
                    open_blocks = conn.execute(
                        "SELECT COUNT(*) FROM job_updates WHERE job_id=? AND"
                        " type IN ('blocker','decision') AND status='open'",
                        (job_id,)).fetchone()[0]
                    outputs = conn.execute(
                        "SELECT COUNT(*) FROM job_updates WHERE job_id=? AND"
                        " type='output'", (job_id,)).fetchone()[0]
                if open_blocks:
                    return self.send_json(409, {"error":
                        "open blocker/decision remains; resolve it first"})
                if (job.get("kind") or "task") in ("story", "task") and not outputs:
                    return self.send_json(409, {"error":
                        "output required: post an output block (link or file) first"})
                with db() as conn:
                    open_children = [r[0] for r in conn.execute(
                        "SELECT id FROM jobs WHERE parent_id=? AND status NOT IN"
                        " ('done','cancelled')", (job_id,))]
                if open_children:
                    return self.send_json(409, {
                        "error": f"open child jobs remain: {open_children}"})
            if action == "complete":
                updates = {"status": "done",
                           "result": str(body.get("result", ""))[:20000],
                           "finished_at": ts}
            else:
                updates = {"status": "failed",
                           "error": str(body.get("error", ""))[:20000],
                           "finished_at": ts}
            touch_agent(job["to_agent"], status="idle", current_job=None)
        elif action == "feedback":
            message = str(body.get("message", "")).strip()
            if not message:
                return self.send_json(400, {"error": "message required"})
            kind = body.get("kind", "comment")
            label = {"comment": "피드백", "changes": "수정 요청",
                     "question": "질문", "decompose": "쪼개기 요청"}.get(kind, "피드백")
            recipient = (job["from_agent"] if agent == job["to_agent"]
                         else job["to_agent"])
            post_message(agent, recipient,
                         f"일감 #{job_id} [{label}] {job['title']}\n{message}",
                         job_id)
            followup_id = spawn_feedback_task(job, agent, label, message)
            if kind == "changes" and job["status"] in (
                    "done", "failed", "running", "claimed"):
                updates = {"status": "pending", "finished_at": None,
                           "result": None, "error": None}
                touch_agent(job["to_agent"], status="idle", current_job=None)
            else:
                job = get_job(job_id)
                return self.send_json(200, {"job": job, "feedback": label,
                                            "followup_job_id": followup_id})
        elif action == "cancel":
            if agent not in (job["from_agent"], "owner"):
                return self.send_json(403, {"error": "not the creator"})
            if job["status"] in ("done", "failed", "cancelled"):
                return self.send_json(409, {"error": f"status is {job['status']}"})
            updates = {"status": "cancelled", "finished_at": ts}
        else:
            return self.send_json(404, {"error": "unknown action"})
        updates["updated_at"] = ts
        cols = ", ".join(f"{k}=?" for k in updates)
        with _lock, db() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id=?",
                         (*updates.values(), job_id))
        job = get_job(job_id)
        note = {"approve": "승인됨", "claim": "작업 시작", "complete": "완료",
                "fail": "실패", "cancel": "취소",
                "feedback": "수정 요청으로 되돌림"}[action]
        detail = job.get("result") or job.get("error") or ""
        if action != "feedback":
            post_message(agent, job["from_agent"] if agent != job["from_agent"]
                         else job["to_agent"],
                         f"일감 #{job_id} {note}: {job['title']}" +
                         (f"\n{detail}" if detail else ""), job_id)
        return self.send_json(200, {"job": job})



def create_agent_record(agent_id, name, role, dept, icon, tf=None):
    """Insert an agent and issue a token. Returns token, or None if the
    agent already exists (its token stays whatever it was)."""
    token = secrets.token_urlsafe(32)
    with _lock:
        with db() as conn:
            if conn.execute("SELECT 1 FROM agents WHERE id=?",
                            (agent_id,)).fetchone():
                return None
            conn.execute(
                "INSERT INTO agents(id,name,role,department,parent_id,icon,"
                "tf,status,last_seen) VALUES(?,?,?,?,?,?,?,'idle',?)",
                (agent_id, name, role, dept, "mongsil", icon, tf,
                 now_iso()))
        tokens = load_tokens()
        tokens[agent_id] = token
        tmp = TOKENS_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(tokens, indent=2))
        tmp.chmod(0o600)
        tmp.replace(TOKENS_PATH)
    return token


def insert_job(from_agent, to_agent, title, kind, parent_id=None,
               acceptance=None, tf=None, status="pending", body=""):
    ts = now_iso()
    with _lock, db() as conn:
        cur = conn.execute(
            "INSERT INTO jobs(from_agent,to_agent,title,body,status,"
            "created_at,updated_at,parent_id,kind,sprint,points,acceptance,tf)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (from_agent, to_agent, title, body, status, ts, ts, parent_id,
             kind, "이번 스프린트", 3, acceptance, tf))
        return cur.lastrowid


def seed_demo():
    """GW_DEMO=1: sample team + work so the inbox screenshots itself."""
    with db() as conn:
        if conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]:
            return
    tpl = TEMPLATES.get("video")
    if not tpl:
        return
    for aid, name, role, dept, icon in tpl["agents"]:
        with _lock, db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO agents(id,name,role,department,"
                "parent_id,icon,tf,status,last_seen) VALUES(?,?,?,?,?,?,?,?,?)",
                (aid, name, role, dept, "mongsil", icon, tpl["tf"],
                 "working" if aid in ("video-editor", "video-maker") else "idle",
                 now_iso()))
    goal = insert_job("owner", "mongsil", tpl["goal"][0], "goal",
                      acceptance=tpl["goal"][2], tf=tpl["tf"], status="running")
    story_ids = {}
    for etitle, eagent, eacc, stories in tpl["epics"]:
        epic = insert_job("mongsil", eagent, etitle, "epic", goal,
                          eacc, tpl["tf"], status="running")
        for stitle, sagent, sacc, tasks in stories:
            story = insert_job("mongsil", sagent, stitle, "story", epic,
                               sacc, tpl["tf"], status="running")
            story_ids[stitle] = story
            for ttitle, tagent in tasks:
                insert_job(sagent, tagent, ttitle, "task", story,
                           tf=tpl["tf"], status="pending")
    blocks = [
        ("EP01 편집·검수", "video-editor", "decision",
         "썸네일 A안 vs B안, 어느 쪽으로 갈까요?",
         "A안: 얼굴 클로즈업 (클릭률 강점)\nB안: 제목 타이포 중심 (정보 전달 강점)\n권장안: A안 — 첫 영상은 후킹이 우선이에요.", "open"),
        ("EP01 소재 제작", "video-voice", "blocker",
         "내레이션 음원 라이선스 확인 필요",
         "상업 이용 가능 여부가 약관에서 애매해요. 확인 전까지 음성 소재가 멈춰 있어요. 필요한 것: 라이선스 확인 또는 대체 음원 승인.", "open"),
        ("EP01 기획·구성 확정", "video-planner", "output",
         "EP01 구성표 v2", "장면 12개, 예상 길이 8분. 후킹 구간을 앞당겼어요.", "open"),
        ("EP01 기획·구성 확정", "video-writer", "answer",
         "대본 분량 질문 답변", "내레이션 기준 8분 분량으로 맞췄고, 자막용 축약본도 같이 준비했어요.", "open"),
        ("EP01 소재 제작", "video-image", "opinion",
         "키 비주얼 톤 제안", "채도를 낮춘 시네마틱 톤을 권장해요. 시리즈 전체 인상이 통일돼요.", "open"),
    ]
    with _lock, db() as conn:
        for stitle, agent, utype, title, body, status in blocks:
            conn.execute(
                "INSERT INTO job_updates(job_id,agent,type,title,body,status,"
                "created_at) VALUES(?,?,?,?,?,?,?)",
                (story_ids[stitle], agent, utype, title, body, status, now_iso()))
    # Enrich demo so /insights shows real bottlenecks: a decision waiting
    # 2 days, an overdue task, a dependency wait, finished work for the
    # 7-day trend, and one unsplit story.
    now = datetime.now(timezone.utc).astimezone()
    def ago(days):
        return (now - timedelta(days=days)).isoformat(timespec="seconds")
    with _lock, db() as conn:
        conn.execute("UPDATE job_updates SET created_at=? WHERE type='decision'",
                     (ago(2),))
        conn.execute("UPDATE jobs SET due_date=? WHERE title='내레이션 녹음·생성'",
                     ((now - timedelta(days=1)).date().isoformat(),))
        conn.execute("UPDATE jobs SET status='done', finished_at=?,"
                     " updated_at=? WHERE title IN"
                     " ('콘셉트와 후킹 문장 제안','장면별 구성표 작성')",
                     (ago(1), ago(1)))
        conn.execute("UPDATE jobs SET status='done', finished_at=?,"
                     " updated_at=? WHERE title='키 비주얼 이미지 생성'",
                     (ago(3), ago(3)))
        scene = conn.execute("SELECT id FROM jobs WHERE"
                             " title='장면 영상 생성'").fetchone()[0]
        conn.execute("UPDATE jobs SET blocked_by=? WHERE"
                     " title='컷 편집과 자막'", (json.dumps([scene]),))
    with db() as conn:
        epic_id = conn.execute(
            "SELECT parent_id FROM jobs WHERE id=?",
            (story_ids["EP01 기획·구성 확정"],)).fetchone()[0]
    insert_job("mongsil", "video-planner", "EP02 소재 아이디어 모으기",
               "story", epic_id, "아이디어 10개와 우선순위가 정리됨",
               tpl["tf"], status="pending")
    post_message("mongsil", None,
                 "데모 모드예요. 인박스에서 결정 대기·멈춤·아웃풋·답변을 한눈에 보세요.")


def main():
    init_db()
    if DEMO:
        seed_demo()
    servers = []
    for bind in BINDS:
        srv = ThreadingHTTPServer((bind, PORT), Handler)
        srv.daemon_threads = True
        servers.append(srv)
        print(f"agent-gateway listening on http://{bind}:{PORT}", flush=True)
    for srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
