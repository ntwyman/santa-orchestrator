"""SQLite control plane. No model calls, network operations or shell execution."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS workers(
  id TEXT PRIMARY KEY, provider TEXT NOT NULL, capabilities TEXT NOT NULL,
  quarantined INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions(
  id TEXT PRIMARY KEY, expires REAL NOT NULL,
  max_attempts INTEGER NOT NULL, max_cpu INTEGER NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, reserved_cpu INTEGER NOT NULL DEFAULT 0,
  paused INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks(
  id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL,
  session_id TEXT REFERENCES sessions(id), attempt INTEGER NOT NULL DEFAULT 0,
  worker TEXT REFERENCES workers(id), token_hash TEXT, lease_until REAL,
  deadline REAL, result TEXT, review TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS dependencies(
  task_id TEXT REFERENCES tasks(id), dependency TEXT REFERENCES tasks(id),
  PRIMARY KEY(task_id,dependency)
);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, time REAL NOT NULL,
  task_id TEXT, kind TEXT NOT NULL, actor TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_running_per_worker
  ON tasks(worker) WHERE state='running';
"""

class LedgerError(ValueError):
    pass

def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)

def required_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise LedgerError(f"{name} must be nonempty text")
    return value

def positive_int(value, name):
    if type(value) is not int or value <= 0:
        raise LedgerError(f"{name} must be a positive integer")
    return value

def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()

def validate_spec(spec):
    if not isinstance(spec, dict):
        raise LedgerError("task spec must be an object")
    for key in ("id", "title", "objective", "acceptance", "capability", "input_ref"):
        required_text(spec.get(key), key)
    positive_int(spec.get("cpu_seconds"), "cpu_seconds")
    positive_int(spec.get("wall_seconds"), "wall_seconds")
    if type(spec.get("priority", 0)) is not int:
        raise LedgerError("priority must be an integer")
    deps = spec.get("depends_on", [])
    if not isinstance(deps, list) or any(not isinstance(d, str) or not d for d in deps):
        raise LedgerError("depends_on must be a list of task IDs")
    if len(set(deps)) != len(deps) or spec["id"] in deps:
        raise LedgerError("duplicate or self dependency")
    return {**spec, "priority": spec.get("priority", 0), "depends_on": deps}

def validate_result(result):
    if not isinstance(result, dict):
        raise LedgerError("result must be an object")
    for key in ("summary", "reproduce"):
        required_text(result.get(key), key)
    if result.get("outcome") not in ("gain", "no_gain", "inconclusive"):
        raise LedgerError("invalid outcome")
    cpu = result.get("cpu_seconds")
    if type(cpu) is not int or cpu < 0:
        raise LedgerError("reported CPU seconds must be a nonnegative integer")
    artifacts = result.get("artifacts")
    if not isinstance(artifacts, list) or not artifacts:
        raise LedgerError("at least one evidence reference required")
    for ref in artifacts:
        required_text(ref, "artifact reference")
    return result

class Ledger:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _event(self, task, kind, actor, **payload):
        self.db.execute(
            "INSERT INTO events(time,task_id,kind,actor,payload) VALUES(?,?,?,?,?)",
            (self.clock(), task, kind, actor, canonical(payload)),
        )

    def _task(self, task):
        row = self.db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
        if row is None:
            raise LedgerError("unknown task")
        return row

    def _worker(self, worker):
        row = self.db.execute("SELECT * FROM workers WHERE id=?", (worker,)).fetchone()
        if row is None:
            raise LedgerError("unknown worker")
        return row

    def _session(self, session):
        row = self.db.execute("SELECT * FROM sessions WHERE id=?", (session,)).fetchone()
        if row is None:
            raise LedgerError("unknown session")
        return row

    def register_worker(self, worker, provider, capabilities):
        required_text(worker, "worker")
        required_text(provider, "provider")
        if not capabilities or any(not isinstance(c, str) or not c for c in capabilities):
            raise LedgerError("at least one valid capability required")
        caps = canonical(sorted(set(capabilities)))
        with self.transaction():
            old = self.db.execute("SELECT * FROM workers WHERE id=?", (worker,)).fetchone()
            if old:
                if old["provider"] != provider or old["capabilities"] != caps:
                    raise LedgerError("worker identity already registered differently")
                return
            self.db.execute("INSERT INTO workers(id,provider,capabilities) VALUES(?,?,?)",
                            (worker, provider, caps))
            self._event(None, "worker_registered", worker, provider=provider, capabilities=json.loads(caps))

    def open_session(self, session, *, duration_seconds, max_attempts, max_cpu_seconds, actor):
        required_text(session, "session")
        required_text(actor, "actor")
        for key, value in (("duration_seconds", duration_seconds), ("max_attempts", max_attempts),
                           ("max_cpu_seconds", max_cpu_seconds)):
            positive_int(value, key)
        with self.transaction():
            if self.db.execute("SELECT 1 FROM sessions WHERE id=?", (session,)).fetchone():
                raise LedgerError("session ID already used; cannot renew")
            self.db.execute("INSERT INTO sessions(id,expires,max_attempts,max_cpu) VALUES(?,?,?,?)",
                            (session, self.clock()+duration_seconds, max_attempts, max_cpu_seconds))
            self._event(None, "session_opened", actor, session=session,
                        duration_seconds=duration_seconds,max_attempts=max_attempts,max_cpu_seconds=max_cpu_seconds)

    def pause_session(self, session, actor):
        required_text(actor, "actor")
        with self.transaction():
            self._session(session)
            self.db.execute("UPDATE sessions SET paused=1 WHERE id=?", (session,))
            self._event(None, "session_paused", actor, session=session)
            # Existing workers must stop and report; no automatic process kills or retries.
            for row in self.db.execute("SELECT * FROM tasks WHERE session_id=? AND state='running'", (session,)).fetchall():
                self._hold(row, "session paused; reconcile external worker", actor)

    def propose(self, spec, actor):
        spec = validate_spec(spec)
        required_text(actor, "actor")
        task = spec["id"]
        with self.transaction():
            old = self.db.execute("SELECT spec FROM tasks WHERE id=?", (task,)).fetchone()
            if old:
                if old["spec"] != canonical(spec):
                    raise LedgerError("task ID already exists with different spec")
                return task
            # Dependencies must already exist. This also enforces acyclicity.
            for dep in spec["depends_on"]:
                self._task(dep)
            self.db.execute("INSERT INTO tasks(id,spec,state) VALUES(?,?,'proposed')", (task, canonical(spec)))
            self.db.executemany("INSERT INTO dependencies VALUES(?,?)",
                                ((task, dep) for dep in spec["depends_on"]))
            self._event(task, "proposed", actor)
        return task

    def approve(self, task, session, actor):
        required_text(actor, "actor")
        with self.transaction():
            row, sess = self._task(task), self._session(session)
            if row["state"] != "proposed":
                raise LedgerError("only proposed tasks can be approved")
            if sess["paused"] or sess["expires"] <= self.clock():
                raise LedgerError("session is not active")
            spec = json.loads(row["spec"])
            if spec["cpu_seconds"] > sess["max_cpu"] or spec["wall_seconds"] > sess["expires"]-self.clock():
                raise LedgerError("task exceeds session authorization")
            self.db.execute("UPDATE tasks SET state='queued',session_id=? WHERE id=?", (session,task))
            self._event(task,"approved",actor,session=session)

    def withdraw(self, task, actor, reason, *, cancel=False):
        required_text(actor, "actor"); required_text(reason, "reason")
        with self.transaction():
            row = self._task(task)
            if row["state"] not in ("proposed", "queued"):
                raise LedgerError("only unstarted proposed or queued tasks can be withdrawn")
            state = "cancelled" if cancel else "proposed"
            self.db.execute("UPDATE tasks SET state=?,session_id=NULL,reason=? WHERE id=?",
                            (state,reason,task))
            self._event(task,"withdrawn",actor,reason=reason,disposition=state)

    def _hold(self, row, reason, actor):
        self.db.execute("UPDATE tasks SET state='hold',reason=?,token_hash=NULL,lease_until=NULL WHERE id=?",
                        (reason,row["id"]))
        if row["worker"]:
            self.db.execute("UPDATE workers SET quarantined=1 WHERE id=?", (row["worker"],))
        self._event(row["id"],"hold",actor,reason=reason,attempt=row["attempt"],worker=row["worker"])

    def _expire(self):
        for row in self.db.execute(
            "SELECT * FROM tasks WHERE state='running' AND (lease_until<=? OR deadline<=?)",
            (self.clock(), self.clock()),
        ).fetchall():
            self._hold(row, "lease or wall deadline expired; external process may still be alive", "system")

    def sweep(self):
        with self.transaction():
            self._expire()

    def claim(self, worker, lease_seconds=30):
        positive_int(lease_seconds, "lease_seconds")
        self.sweep()
        with self.transaction():
            w = self._worker(worker)
            if w["quarantined"]:
                raise LedgerError("worker quarantined; operator reconciliation required")
            if self.db.execute("SELECT 1 FROM tasks WHERE worker=? AND state='running'", (worker,)).fetchone():
                raise LedgerError("worker already has a running task")
            now = self.clock()
            caps = set(json.loads(w["capabilities"]))
            candidates = self.db.execute("""
                SELECT t.* FROM tasks t JOIN sessions s ON s.id=t.session_id
                WHERE t.state='queued' AND s.paused=0 AND s.expires>?
                AND NOT EXISTS(
                    SELECT 1 FROM dependencies d JOIN tasks p ON p.id=d.dependency
                    WHERE d.task_id=t.id AND p.state!='accepted'
                )
                """, (now,)).fetchall()
            candidates = sorted(candidates, key=lambda r: (-json.loads(r["spec"])["priority"], r["id"]))
            for row in candidates:
                spec, sess = json.loads(row["spec"]), self._session(row["session_id"])
                if spec["capability"] not in caps:
                    continue
                if (sess["attempts"] >= sess["max_attempts"]
                    or sess["reserved_cpu"] + spec["cpu_seconds"] > sess["max_cpu"]
                    or now + spec["wall_seconds"] > sess["expires"]):
                    continue
                token = secrets.token_urlsafe(32)
                deadline = now+spec["wall_seconds"]
                lease = min(deadline, now+lease_seconds)
                attempt = row["attempt"]+1
                self.db.execute("UPDATE sessions SET attempts=attempts+1,reserved_cpu=reserved_cpu+? WHERE id=?",
                                (spec["cpu_seconds"],sess["id"]))
                self.db.execute("""UPDATE tasks SET state='running',worker=?,attempt=?,token_hash=?,
                    lease_until=?,deadline=?,result=NULL,review=NULL,reason=NULL WHERE id=?""",
                    (worker,attempt,digest(token),lease,deadline,row["id"]))
                self._event(row["id"],"claimed",worker,attempt=attempt,deadline=deadline,
                            reserved_cpu=spec["cpu_seconds"])
                return {"task":spec,"attempt":attempt,"token":token,"deadline":deadline,"lease_until":lease}
            return None

    def _check_lease(self, task, worker, token):
        row = self._task(task)
        if (row["state"] != "running" or row["worker"] != worker
            or not isinstance(token,str) or not secrets.compare_digest(row["token_hash"] or "",digest(token))
            or min(row["lease_until"],row["deadline"]) <= self.clock()):
            raise LedgerError("invalid, stale or expired lease")
        return row

    def heartbeat(self, task, worker, token, lease_seconds=30):
        positive_int(lease_seconds,"lease_seconds")
        self.sweep()
        with self.transaction():
            row = self._check_lease(task,worker,token)
            until = min(row["deadline"], self.clock()+lease_seconds)
            self.db.execute("UPDATE tasks SET lease_until=? WHERE id=?", (until,task))
            self._event(task,"heartbeat",worker,attempt=row["attempt"],lease_until=until)
        return until

    def submit(self, task, worker, token, result):
        result = validate_result(result)
        self.sweep()
        with self.transaction():
            row = self._check_lease(task,worker,token)
            spec = json.loads(row["spec"])
            if result["cpu_seconds"] > spec["cpu_seconds"]:
                self._hold(row,"reported CPU exceeded authorized cap",worker)
                self._event(task,"over_budget_result",worker,result=result)
                return "hold"
            self.db.execute("""UPDATE tasks SET state='review',result=?,token_hash=NULL,
                lease_until=NULL WHERE id=?""",(canonical(result),task))
            self._event(task,"submitted",worker,attempt=row["attempt"],result=result)
            return "review"

    def block(self, task, worker, token, reason):
        required_text(reason,"reason")
        self.sweep()
        with self.transaction():
            row = self._check_lease(task,worker,token)
            self._hold(row,reason,worker)

    def reconcile(self, task, *, actor, reason, confirmed_stopped, disposition):
        required_text(actor,"actor"); required_text(reason,"reason")
        if confirmed_stopped is not True or disposition not in ("cancel","requeue"):
            raise LedgerError("confirm external process stopped; choose cancel or requeue")
        with self.transaction():
            row = self._task(task)
            if row["state"] != "hold":
                raise LedgerError("only held tasks can be reconciled")
            # Requeue removes authorization. A new approval and a fresh reserved attempt are needed.
            state = "cancelled" if disposition == "cancel" else "proposed"
            self.db.execute("""UPDATE tasks SET state=?,worker=NULL,session_id=NULL,token_hash=NULL,
                lease_until=NULL,deadline=NULL,reason=? WHERE id=?""",(state,reason,task))
            self._event(task,"reconciled",actor,disposition=disposition,reason=reason,attempt=row["attempt"])
            if row["worker"] and not self.db.execute(
                "SELECT 1 FROM tasks WHERE worker=? AND state='hold'",(row["worker"],)).fetchone():
                self.db.execute("UPDATE workers SET quarantined=0 WHERE id=?",(row["worker"],))

    def review(self, task, reviewer, *, decision, evidence, reason):
        required_text(evidence,"review evidence"); required_text(reason,"review reason")
        if decision not in ("accept","reject"):
            raise LedgerError("decision must be accept or reject")
        with self.transaction():
            row, worker = self._task(task), self._worker(reviewer)
            if row["state"] != "review" or row["worker"] == reviewer:
                raise LedgerError("requires a submitted result and a different reviewer")
            if worker["quarantined"] or "review" not in json.loads(worker["capabilities"]):
                raise LedgerError("reviewer unavailable or not review-capable")
            if self.db.execute("SELECT 1 FROM tasks WHERE worker=? AND state='running'",(reviewer,)).fetchone():
                raise LedgerError("reviewer busy")
            data = {"reviewer":reviewer,"decision":decision,"evidence":evidence,"reason":reason}
            state = "accepted" if decision == "accept" else "rejected"
            self.db.execute("UPDATE tasks SET state=?,review=? WHERE id=?",(state,canonical(data),task))
            self._event(task,state,reviewer,**data)

    def snapshot(self):
        # A single read transaction gives a consistent snapshot across all tables.
        self.db.execute("BEGIN")
        try:
            tasks = []
            for row in self.db.execute("SELECT * FROM tasks ORDER BY id"):
                data = dict(row)
                data.pop("token_hash")
                for key in ("spec","result","review"):
                    if data[key] is not None:
                        data[key] = json.loads(data[key])
                tasks.append(data)
            workers = [dict(row) for row in self.db.execute("SELECT * FROM workers ORDER BY id")]
            for w in workers:
                w["capabilities"] = json.loads(w["capabilities"])
            sessions = [dict(row) for row in self.db.execute("SELECT * FROM sessions ORDER BY id")]
            result = {"tasks":tasks,"workers":workers,"sessions":sessions}
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def events(self):
        return [{**dict(r),"payload":json.loads(r["payload"])}
                for r in self.db.execute("SELECT * FROM events ORDER BY seq")]
