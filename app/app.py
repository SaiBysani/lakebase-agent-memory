"""Lakebase Memory Assistant.

A minimal AI assistant whose long-term memory lives in Databricks Lakebase Postgres.
The server keeps NO chat history in memory: every request reads saved facts from
Lakebase, and the browser sends only the current message.
"""
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone

import psycopg
from databricks.sdk import WorkspaceClient
from databricks.sdk.service.serving import ChatMessage, ChatMessageRole
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("memory-assistant")

SCHEMA = "agent_memory"
TABLE = f"{SCHEMA}.memories"
DEMO_USER = "demo_user"  # synthetic demo identity; no real user data is stored
ENDPOINT_NAME = os.environ.get("SERVING_ENDPOINT", "databricks-meta-llama-3-3-70b-instruct")

BOOT_ID = uuid.uuid4().hex[:8]
BOOT_TIME = datetime.now(timezone.utc)
PID = os.getpid()

w = WorkspaceClient()  # app service principal in Databricks Apps; CLI profile locally


# ---------------------------------------------------------------- Lakebase ---
class Lakebase:
    """Opens Lakebase connections with a short-lived OAuth token (refreshed every 30 min)."""

    def __init__(self):
        self.endpoint = os.environ.get("LAKEBASE_ENDPOINT")
        self.host = os.environ.get("PGHOST")
        self.dbname = os.environ.get("PGDATABASE", "databricks_postgres")
        self.user = os.environ.get("PGUSER")
        self.port = int(os.environ.get("PGPORT", "5432"))
        self._token = None
        self._token_time = 0.0
        self._lock = threading.Lock()
        if not self.endpoint and self.host:
            self.endpoint = self._find_endpoint_for_host(self.host)
        if not self.user:
            self.user = w.current_user.me().user_name
        log.info("Lakebase target: endpoint=%s db=%s", self.endpoint, self.dbname)

    @staticmethod
    def _find_endpoint_for_host(host):
        for project in w.postgres.list_projects():
            for branch in w.postgres.list_branches(parent=project.name):
                for ep in w.postgres.list_endpoints(parent=branch.name):
                    if ep.status and ep.status.hosts and host in (
                        ep.status.hosts.host, getattr(ep.status.hosts, "read_write_pooled_host", None)
                    ):
                        return ep.name
        raise RuntimeError("Could not resolve the Lakebase endpoint for PGHOST")

    def _password(self):
        with self._lock:
            if self._token is None or time.time() - self._token_time > 1800:
                self._token = w.postgres.generate_database_credential(endpoint=self.endpoint).token
                self._token_time = time.time()
            return self._token

    def connect(self):
        last = None
        for attempt in range(4):  # retry: compute may be waking from scale-to-zero
            try:
                return psycopg.connect(
                    host=self.host, port=self.port, dbname=self.dbname, user=self.user,
                    password=self._password(), sslmode="require", connect_timeout=15,
                    autocommit=True,
                )
            except psycopg.OperationalError as e:
                last = e
                log.warning("Lakebase connect attempt %d failed: %s", attempt + 1, type(e).__name__)
                time.sleep(1.5 * (attempt + 1))
        raise last


db = None
db_error = None


def init_db():
    global db, db_error
    try:
        db = Lakebase()
        with db.connect() as conn:
            conn.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
            conn.execute(
                f"""CREATE TABLE IF NOT EXISTS {TABLE} (
                        id          BIGSERIAL PRIMARY KEY,
                        user_id     TEXT        NOT NULL,
                        fact        TEXT        NOT NULL,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                    )"""
            )
            # Let workspace admins / the project owner read the table in the Lakebase SQL Editor.
            try:
                conn.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO databricks_superuser")
                conn.execute(f"GRANT SELECT, DELETE ON {TABLE} TO databricks_superuser")
            except Exception as e:  # non-fatal
                log.warning("Grant to databricks_superuser skipped: %s", e)
            n = conn.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0]
        db_error = None
        log.info("Connected to Lakebase. %s has %d row(s). boot_id=%s pid=%s", TABLE, n, BOOT_ID, PID)
    except Exception as e:
        db_error = f"{type(e).__name__}: {e}"
        log.exception("Lakebase initialisation failed")


def save_memory(fact):
    with db.connect() as conn:
        # Skip exact duplicates so repeated takes don't pile up identical rows.
        row = conn.execute(
            f"SELECT id, created_at FROM {TABLE} WHERE user_id = %s AND fact = %s", (DEMO_USER, fact)
        ).fetchone() or conn.execute(
            f"INSERT INTO {TABLE} (user_id, fact) VALUES (%s, %s) RETURNING id, created_at",
            (DEMO_USER, fact),
        ).fetchone()
    log.info("SAVE %s id=%s fact=%r", TABLE, row[0], fact)
    return row[0]


def load_memories():
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT id, fact FROM {TABLE} WHERE user_id = %s ORDER BY created_at, id",
            (DEMO_USER,),
        ).fetchall()
    log.info("SELECT %s -> %d row(s)", TABLE, len(rows))
    return rows


# --------------------------------------------------------------------- LLM ---
EXTRACT_PROMPT = (
    "You decide whether the user's message explicitly asks the assistant to remember a fact "
    "about them. Respond with JSON only, no prose: {\"remember\": <string or null>}. "
    "If it does, set remember to one concise third-person sentence that starts with 'The user', "
    "for example 'The user is working on a customer churn project.' Otherwise set remember to null."
)


def chat_llm(system, user, max_tokens=200):
    resp = w.serving_endpoints.query(
        name=ENDPOINT_NAME,
        messages=[
            ChatMessage(role=ChatMessageRole.SYSTEM, content=system),
            ChatMessage(role=ChatMessageRole.USER, content=user),
        ],
        temperature=0.0,
        max_tokens=max_tokens,
    )
    return (resp.choices[0].message.content or "").strip()


def extract_fact(message):
    raw = chat_llm(EXTRACT_PROMPT, message, max_tokens=120)
    m = re.search(r"\{.*\}", raw, re.S)
    try:
        val = json.loads(m.group(0)).get("remember") if m else None
    except json.JSONDecodeError:
        val = None
    return val.strip() if isinstance(val, str) and val.strip() else None


def answer(message, facts, just_saved):
    memory_block = "\n".join(f"- {f}" for f in facts) if facts else "(no saved memories)"
    system = (
        "You are a friendly, concise AI assistant. You do not remember earlier conversations on "
        "your own. Your only long-term memory is the list of facts below, which was just loaded "
        "from the Lakebase Postgres memory table.\n\n"
        f"Saved memories:\n{memory_block}\n\n"
        "Rules: Reply in one short sentence, speaking to the user as 'you'. "
        "When the user asks about themselves, answer only from the saved memories, phrased like "
        "\"You're working on a customer churn project.\" "
        "If the saved memories don't contain the answer, reply exactly: \"I don't have that saved in my memory yet.\""
    )
    if just_saved:
        system += (
            f"\n\nYou just saved this new memory to Lakebase: \"{just_saved}\". "
            "Confirm in this exact style: \"Got it! I'll remember that you're working on a "
            "customer churn project.\""
        )
    return chat_llm(system, message)


# --------------------------------------------------------------------- API ---
app = FastAPI(title="Lakebase Memory Assistant")
STATIC = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.on_event("startup")
def _startup():
    init_db()


class ChatIn(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


@app.get("/api/health")
def health():
    if db is None or db_error:
        init_db()
    ok = db is not None and db_error is None
    return JSONResponse(
        {
            "lakebase": "connected" if ok else "error",
            "error": None if ok else "Could not connect to Lakebase. Check app logs.",
            "model": ENDPOINT_NAME,
            "table": TABLE,
            "boot_id": BOOT_ID,
            "pid": PID,
            "process_started": BOOT_TIME.isoformat(),
        },
        status_code=200 if ok else 503,
    )


@app.post("/api/chat")
def chat(body: ChatIn):
    if db is None or db_error:
        init_db()
        if db_error:
            raise HTTPException(503, "Lakebase is not reachable right now. Please try again.")
    msg = body.message.strip()
    try:
        fact = extract_fact(msg)
        saved_id = save_memory(fact) if fact else None
        t0 = time.perf_counter()
        rows = load_memories()  # fresh database read on every turn
        read_ms = round((time.perf_counter() - t0) * 1000)
        reply = answer(msg, [r[1] for r in rows], fact)
    except psycopg.Error as e:
        log.exception("Database error")
        raise HTTPException(503, f"Database error: {type(e).__name__}")
    except Exception as e:
        log.exception("Chat failed")
        raise HTTPException(502, f"Assistant error: {type(e).__name__}")
    log.info("chat boot_id=%s saved_id=%s memories_read=%d", BOOT_ID, saved_id, len(rows))
    return {
        "reply": reply,
        "saved": {"id": saved_id, "fact": fact} if saved_id else None,
        "memories_read": len(rows),
        "read_ms": read_ms,
        "boot_id": BOOT_ID,
    }
