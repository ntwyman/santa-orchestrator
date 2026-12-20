"""Reference enforcement boundary for remote workers. OFFLINE TEST HARNESS.

This is not Temporal, not a scheduler and not a deployment. Temporal stays the
only scheduler: the gateway would be an activity transport that relays one
already-approved permit to its assigned worker and stores what comes back.
It models, with the standard library only, the checks ORCH-006 proposes
(docs/remote-worker-security.md):

* transport: TLS 1.3 only, client certificate from one private CA, strict X.509
  and a CRL that must be present and current; per-request re-check of the
  certificate's expiry and of revocations loaded since the handshake; bounded
  connections, requests, frame size, idle time and session lifetime;
* identity: exactly one SPIFFE-style URI SAN, and the principal must be on a
  configured allowlist; roles come only from that allowlist and the URI;
* authorization: a closed per-role operation list; no remote approval signal;
* binding: every offer, claim and completion is tied to the exact permit
  (shared interface v3r1), its simulation flag and worker spec digest, and the
  registry principal of the assigned worker;
* ownership: a durable SQLite ledger with offer expiry, single-use claims with a
  fresh fence, lease expiry to hold (never back to offered), fail-closed startup
  reconciliation against controller history, quarantine of late completions and
  closure only through operator reconciliation;
* evidence: exact receipt bytes, digest and submitter are stored; integrity of
  the bytes is not proof of execution, and provider validation stays with the
  controller's registered validator.

Requests are JSON data. Nothing in a request is executed, opened or resolved.
"""
import base64
import binascii
from dataclasses import dataclass, field
import hashlib
import json
import re
import secrets
import socket
import socketserver
import sqlite3
import ssl
import threading
import time
from uuid import UUID

DOMAIN = "santa.test"
URI = re.compile(rf"spiffe://{re.escape(DOMAIN)}/(operator|controller|worker)/([a-z0-9][a-z0-9-]{{0,31}})")
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}")
WORKFLOW_ID = re.compile(r"[A-Za-z0-9._:-]{1,200}")
DIAGNOSTIC = re.compile(r"[a-z][a-z0-9_]{0,63}")

# Shared interface v3r1 sizes (coordination/shared-interface-v3r1-proposal.md).
CAPTURE_BYTES = 262144
RECEIPT_MAX = 16384
RECEIPT_B64_MAX = 4 * ((RECEIPT_MAX + 2) // 3)      # 21848
MAX_LINE = 64 * 1024
# Connection and storage limits (docs/remote-worker-security.md, section 7).
MAX_CONNECTIONS = 16
HANDSHAKE_SECONDS = 5.0
IDLE_SECONDS = 30.0
MAX_REQUESTS = 256
SESSION_SECONDS = 300.0
MAX_LATE = 4

PERMIT_KEYS = {"task", "workflow_id", "run_id", "attempt_id", "worker", "simulated",
               "worker_spec_sha256", "arm_id", "wall_seconds", "capture_bytes",
               "receipt_max_bytes", "reserved_cpu_seconds"}
SUCCESS_KEYS = {"permit", "state", "answer", "execution", "receipt"}
HOLD_KEYS = {"permit", "state", "reason", "diagnostic", "execution", "receipt"}
PRE_RESERVATION = {"permit_mismatch", "wrong_delivery", "already_reserved", "unsafe_state_root"}
POST_RESERVATION = {"cancelled", "preflight_failed", "wall_timeout", "output_limit",
                    "invalid_output", "launch_or_io_failure", "cleanup_overrun",
                    "storage_failure", "receipt_read_failed"}
NEEDS_RECEIPT = {"preflight_failed", "wall_timeout", "output_limit", "invalid_output",
                 "launch_or_io_failure", "cleanup_overrun"}
CLOSES_SESSION = {"revoked", "credential_expired", "session_expired", "identity_rejected",
                  "unknown_principal", "too_large"}

# Closed allowlist: op -> (roles allowed, exact request keys besides "op").
# There is deliberately no approval or signal operation: approvals stay local.
OPS = {
    "whoami": ({"operator", "controller", "worker"}, set()),
    "offer": ({"controller"}, {"permit", "offer_seconds", "lease_seconds"}),
    "poll": ({"worker"}, set()),
    "claim": ({"worker"}, {"attempt_id", "permit_sha256"}),
    "heartbeat": ({"worker"}, {"attempt_id", "fence"}),
    "complete": ({"worker"}, {"attempt_id", "fence", "permit_sha256", "result"}),
    "expire": ({"controller"}, {"attempt_id"}),
    "collect": ({"controller"}, {"attempt_id"}),
    "status": ({"operator", "controller"}, {"attempt_id"}),
    "reconcile": ({"operator"}, {"attempt_id", "replaced_by"}),
}


class Denied(Exception):
    """Refusal with a closed, sanitized code."""


class StartupRefused(Exception):
    """The ledger cannot be trusted; the gateway must not serve."""


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def _unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def _no_constants(name):
    raise ValueError("non-finite number")


def strict_json(data):
    return json.loads(data, object_pairs_hook=_unique, parse_constant=_no_constants)


@dataclass(frozen=True)
class WorkerEntry:
    """Controller-side registry entry. The only source of worker, mode and spec."""
    name: str
    principal: str            # authenticated identity, spiffe://santa.test/worker/<name>
    simulated: bool
    worker_spec_sha256: str
    receipt_format: str
    kinds: frozenset


def principal_of(peercert):
    """Map a verified peer certificate to (role, name). Fails closed."""
    sans = (peercert or {}).get("subjectAltName", ())
    uris = [v for k, v in sans if k == "URI"]
    if len(uris) != 1 or len(sans) != 1:
        raise Denied("identity_rejected")
    m = URI.fullmatch(uris[0])
    if not m:
        raise Denied("identity_rejected")
    return m.group(1), m.group(2)


def server_context(ca_file, crl_file, cert_file, key_file):
    """Fail closed: a missing CA, CRL, or cert raises; the CRL must be current."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_cert_chain(cert_file, key_file)
    ctx.load_verify_locations(cafile=str(ca_file))
    ctx.load_verify_locations(cafile=str(crl_file))
    ctx.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF | ssl.VERIFY_X509_STRICT
    return ctx


def client_context(ca_file, cert_file=None, key_file=None, *, minimum=ssl.TLSVersion.TLSv1_3):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)  # check_hostname and CERT_REQUIRED by default
    ctx.minimum_version = minimum
    ctx.load_verify_locations(cafile=str(ca_file))
    if cert_file:
        ctx.load_cert_chain(cert_file, key_file)
    return ctx


# ---- shared interface v3r1 checks (structure and binding only) ----

def check_permit(p, registry):
    """Return the WorkerEntry if p is a well-formed v3r1 permit for a registered worker."""
    if type(p) is not dict or p.keys() != PERMIT_KEYS:
        raise Denied("bad_permit")
    t = p["task"]
    if (type(t) is not dict or t.keys() != {"version", "kind", "input_sha256"}
            or type(t["version"]) is not int or t["version"] != 3 or type(t["kind"]) is not str
            or type(t["input_sha256"]) is not str or not HEX64.fullmatch(t["input_sha256"])):
        raise Denied("bad_permit")
    try:
        run = UUID(p["run_id"]) if type(p["run_id"]) is str else None
    except ValueError:
        run = None
    ints = ("wall_seconds", "capture_bytes", "receipt_max_bytes", "reserved_cpu_seconds")
    if (run is None or str(run) != p["run_id"] or not run.int
            or type(p["workflow_id"]) is not str or not WORKFLOW_ID.fullmatch(p["workflow_id"])
            or any(type(p[k]) is not str or not HEX32.fullmatch(p[k]) for k in ("attempt_id", "arm_id"))
            or type(p["worker_spec_sha256"]) is not str or not HEX64.fullmatch(p["worker_spec_sha256"])
            or type(p["simulated"]) is not bool or type(p["worker"]) is not str
            or any(type(p[k]) is not int for k in ints)
            or not 1 <= p["wall_seconds"] <= 600 or not 0 <= p["reserved_cpu_seconds"] <= 3600
            or p["capture_bytes"] != CAPTURE_BYTES or p["receipt_max_bytes"] != RECEIPT_MAX):
        raise Denied("bad_permit")
    entry = registry.get(p["worker"])
    if entry is None:
        raise Denied("unregistered_worker")
    if (p["simulated"] is not entry.simulated or p["worker_spec_sha256"] != entry.worker_spec_sha256
            or t["kind"] not in entry.kinds):
        raise Denied("registry_mismatch")
    return entry


def open_receipt(r, entry):
    """Decode a Receipt object into its exact bytes and parsed JSON object."""
    if (type(r) is not dict or r.keys() != {"format", "sha256", "b64"}
            or r["format"] != entry.receipt_format or type(r["sha256"]) is not str
            or not HEX64.fullmatch(r["sha256"]) or type(r["b64"]) is not str
            or len(r["b64"]) > RECEIPT_B64_MAX):
        raise Denied("invalid_receipt")
    try:
        raw = binascii.a2b_base64(r["b64"], strict_mode=True)
    except (binascii.Error, ValueError):
        raise Denied("invalid_receipt")
    if not raw or len(raw) > RECEIPT_MAX or base64.b64encode(raw).decode("ascii") != r["b64"]:
        raise Denied("invalid_receipt")
    if sha256(raw) != r["sha256"]:
        raise Denied("receipt_digest_mismatch")
    try:
        obj = strict_json(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise Denied("invalid_receipt")
    if type(obj) is not dict:
        raise Denied("invalid_receipt")
    return raw, obj


def check_result(res, permit, entry):
    """Check a Success/Hold envelope against the stored permit. Returns receipt bytes or None.

    Structural and binding checks only. The controller still runs the provider's
    registered validator on the stored bytes; nothing here proves execution.
    """
    if type(res) is not dict or res.get("state") not in ("awaiting_review", "hold"):
        raise Denied("invalid_receipt")
    hold = res["state"] == "hold"
    if res.keys() != (HOLD_KEYS if hold else SUCCESS_KEYS):
        raise Denied("invalid_receipt")
    if type(res["permit"]) is not dict or canonical(res["permit"]) != canonical(permit):
        raise Denied("permit_mismatch")
    if res["execution"] is not None and type(res["execution"]) is not dict:
        raise Denied("invalid_receipt")
    if hold:
        reason, diag = res["reason"], res["diagnostic"]
        if type(reason) is not str or reason not in PRE_RESERVATION | POST_RESERVATION:
            raise Denied("invalid_receipt")
        if diag is not None and (type(diag) is not str or not DIAGNOSTIC.fullmatch(diag)):
            raise Denied("invalid_receipt")
        evidence = res["receipt"] is not None or res["execution"] is not None
        if reason in PRE_RESERVATION and evidence:
            raise Denied("invalid_receipt")
        if reason in NEEDS_RECEIPT and res["receipt"] is None:
            raise Denied("invalid_receipt")
        if res["receipt"] is None:
            return None
    elif type(res["answer"]) is not int or type(res["execution"]) is not dict:
        raise Denied("invalid_receipt")
    raw, obj = open_receipt(res["receipt"], entry)
    if (type(obj.get("permit")) is not dict or canonical(obj["permit"]) != canonical(permit)
            or obj.get("state") != res["state"] or obj.get("simulated") is not permit["simulated"]):
        raise Denied("invalid_receipt")
    return raw


# ---- durable attempt ledger ----

SCHEMA_VERSION = "orch006-ledger-2"
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE attempt(id TEXT PRIMARY KEY, worker TEXT NOT NULL, permit TEXT NOT NULL,
  permit_sha256 TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('offered','claimed','submitted','held','reconciled')),
  hold_reason TEXT, offer_deadline REAL NOT NULL, lease REAL NOT NULL, lease_deadline REAL,
  fence_sha TEXT, result TEXT, receipt BLOB, receipt_sha256 TEXT, submitter TEXT,
  received_at REAL, replaced_by TEXT);
CREATE TABLE late(seq INTEGER PRIMARY KEY, attempt TEXT NOT NULL, submitter TEXT NOT NULL,
  received_at REAL NOT NULL, result TEXT NOT NULL, receipt BLOB, receipt_sha256 TEXT);
CREATE TABLE audit(seq INTEGER PRIMARY KEY, at REAL NOT NULL, attempt TEXT, event TEXT NOT NULL,
  actor TEXT NOT NULL);
"""


class Ledger:
    """Central attempt ownership, durable across restarts.

    Deadlines are wall-clock (time.time) because monotonic time does not survive
    a restart; a backwards clock step can only extend a deadline, never revive a
    held attempt. Every transition is one BEGIN IMMEDIATE transaction with
    synchronous=FULL. Opening a file is not enough to serve: startup() must
    first reconcile it against controller history.
    """

    def __init__(self, path, clock=time.time):
        self.clock, self.path, self.ready = clock, str(path), False
        self.lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            if self.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise StartupRefused("ledger_corrupt")
            tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                self.db.executescript(SCHEMA)
                self.db.execute("INSERT INTO meta VALUES ('schema', ?)", (SCHEMA_VERSION,))
            elif tables != {"meta", "attempt", "late", "audit"} or self.db.execute(
                    "SELECT value FROM meta WHERE key='schema'").fetchone() != (SCHEMA_VERSION,):
                raise StartupRefused("ledger_schema_mismatch")
        except sqlite3.DatabaseError:
            self.db.close()
            raise StartupRefused("ledger_unreadable")
        except StartupRefused:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def _tx(self, fn):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                out = fn(self.db)
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")
            return out

    def _commit_even_if_denied(self, fn):
        """Run fn in one transaction; a Denied raised inside still commits its writes."""
        denied = []

        def wrapped(db):
            try:
                return fn(db)
            except Denied as exc:
                denied.append(exc)
        out = self._tx(wrapped)
        if denied:
            raise denied[0]
        return out

    def _audit(self, db, attempt, event, actor):
        db.execute("INSERT INTO audit(at, attempt, event, actor) VALUES (?,?,?,?)",
                   (self.clock(), attempt, event, actor))

    def _hold(self, db, attempt, reason, actor):
        db.execute("UPDATE attempt SET state='held', hold_reason=?, fence_sha=NULL WHERE id=?",
                   (reason, attempt))
        self._audit(db, attempt, "hold:" + reason, actor)

    @staticmethod
    def _row(db, attempt):
        row = db.execute("SELECT worker,state,offer_deadline,lease,lease_deadline,fence_sha,permit_sha256 "
                         "FROM attempt WHERE id=?", (attempt,)).fetchone()
        if row is None:
            raise Denied("unknown_attempt")
        return row

    def _serving(self):
        if not self.ready:
            raise Denied("not_ready")

    def startup(self, history):
        """Fail-closed reconciliation against controller (Temporal) history.

        history maps attempt_id -> {"permit_sha256": str, "offered": bool}, read
        from the workflows the controller owns. Rules:
          * a ledger attempt unknown to history, or with a different permit
            digest, refuses startup (operator inspection; nothing is guessed);
          * an attempt history says was offered but the ledger lacks refuses
            startup (a lost or replaced ledger file);
          * every offered or claimed attempt becomes held ("restart"): a worker
            may still be running, so nothing is re-offered and old fences die.
        """
        def fn(db):
            rows = db.execute("SELECT id, permit_sha256, state FROM attempt").fetchall()
            for attempt, digest, _state in rows:
                h = history.get(attempt)
                if type(h) is not dict or h.get("permit_sha256") != digest:
                    raise StartupRefused("ledger_history_mismatch")
            known = {r[0] for r in rows}
            if any(type(h) is not dict or (h.get("offered") and a not in known) for a, h in history.items()):
                raise StartupRefused("ledger_missing_attempts")
            for attempt, _digest, state in rows:
                if state in ("offered", "claimed"):
                    self._hold(db, attempt, "restart", "gateway/startup")
            self._audit(db, None, "startup_reconciled", "gateway/startup")
        self._tx(fn)
        self.ready = True

    def refusal(self, attempt, op, code, actor):
        """Persist a refusal in its own transaction, independent of the refused request."""
        self._tx(lambda db: self._audit(db, attempt, f"refused:{op}:{code}", actor))

    def offer(self, permit, offer_seconds, lease, actor):
        self._serving()
        attempt, body = permit["attempt_id"], canonical(permit)

        def fn(db):
            if db.execute("SELECT 1 FROM attempt WHERE id=?", (attempt,)).fetchone():
                raise Denied("attempt_exists")
            db.execute("INSERT INTO attempt(id,worker,permit,permit_sha256,state,offer_deadline,lease) "
                       "VALUES (?,?,?,?,'offered',?,?)",
                       (attempt, permit["worker"], body.decode(), sha256(body),
                        self.clock() + offer_seconds, lease))
            self._audit(db, attempt, "offered", actor)
        self._tx(fn)
        return sha256(body)

    def poll(self, workers, actor):
        """Offers for these registry workers. Expired offers become held here, never re-offered."""
        self._serving()

        def fn(db):
            now, live = self.clock(), []
            for attempt, worker, permit, deadline in db.execute(
                    "SELECT id, worker, permit, offer_deadline FROM attempt WHERE state='offered' "
                    "ORDER BY id").fetchall():
                if worker not in workers:
                    continue
                if now >= deadline:
                    self._hold(db, attempt, "offer_expired", actor)
                else:
                    live.append({"attempt_id": attempt, "permit": json.loads(permit)})
            return live
        return self._tx(fn)

    def claim(self, attempt, workers, permit_sha256, actor):
        self._serving()

        def fn(db):
            owner, state, offer_deadline, lease, _ld, _f, digest = self._row(db, attempt)
            if owner not in workers:
                raise Denied("not_assigned")
            if digest != permit_sha256:
                raise Denied("permit_mismatch")
            if state != "offered":
                raise Denied("not_claimable")
            if self.clock() >= offer_deadline:
                self._hold(db, attempt, "offer_expired", actor)
                raise Denied("offer_expired")
            fence = secrets.token_hex(16)
            db.execute("UPDATE attempt SET state='claimed', fence_sha=?, lease_deadline=? WHERE id=?",
                       (sha256(fence.encode()), self.clock() + lease, attempt))
            self._audit(db, attempt, "claimed", actor)
            return fence
        return self._commit_even_if_denied(fn)

    def _owned(self, db, attempt, workers, fence, actor):
        owner, state, _od, _lease, deadline, fence_sha, _d = self._row(db, attempt)
        if owner not in workers or state != "claimed" or fence_sha != sha256(fence.encode()):
            raise Denied("fenced")
        if self.clock() > deadline:
            self._hold(db, attempt, "lease_expired", actor)
            raise Denied("lease_expired")

    def heartbeat(self, attempt, workers, fence, actor):
        self._serving()

        def fn(db):
            self._owned(db, attempt, workers, fence, actor)
            lease = self._row(db, attempt)[3]
            db.execute("UPDATE attempt SET lease_deadline=? WHERE id=?", (self.clock() + lease, attempt))
        return self._commit_even_if_denied(fn)

    def complete(self, attempt, workers, fence, permit_sha256, verdict, submitter, actor):
        """verdict is (canonical_result, receipt_bytes_or_None) or the Denied from check_result.

        Ownership is checked first so a stranger's garbage cannot hold someone
        else's attempt. A bad envelope from the fenced owner holds the attempt.
        A well-formed completion for a held attempt from the assigned worker with
        the right permit is quarantined with its bytes (bounded), and the attempt
        stays held: late evidence is preserved, never accepted, never re-offered.
        """
        self._serving()

        def fn(db):
            owner, state, _od, _l, _ld, _f, digest = self._row(db, attempt)
            if (state == "held" and owner in workers and digest == permit_sha256
                    and not isinstance(verdict, Denied)):
                if db.execute("SELECT COUNT(*) FROM late WHERE attempt=?", (attempt,)).fetchone()[0] < MAX_LATE:
                    result, raw = verdict
                    db.execute("INSERT INTO late(attempt,submitter,received_at,result,receipt,receipt_sha256) "
                               "VALUES (?,?,?,?,?,?)",
                               (attempt, submitter, self.clock(), result.decode(), raw,
                                sha256(raw) if raw is not None else None))
                    self._audit(db, attempt, "late_completion_quarantined", actor)
                raise Denied("not_claimed")
            self._owned(db, attempt, workers, fence, actor)
            if digest != permit_sha256:
                self._hold(db, attempt, "permit_mismatch", actor)
                raise Denied("permit_mismatch")
            if isinstance(verdict, Denied):
                self._hold(db, attempt, str(verdict), actor)
                raise verdict
            result, raw = verdict
            db.execute("UPDATE attempt SET state='submitted', fence_sha=NULL, result=?, receipt=?, "
                       "receipt_sha256=?, submitter=?, received_at=? WHERE id=?",
                       (result.decode(), raw, sha256(raw) if raw is not None else None, submitter,
                        self.clock(), attempt))
            self._audit(db, attempt, "submitted", actor)
        return self._commit_even_if_denied(fn)

    def expire(self, attempt, actor):
        self._serving()

        def fn(db):
            if self._row(db, attempt)[1] in ("offered", "claimed"):
                self._hold(db, attempt, "expired_by_controller", actor)
        return self._tx(fn)

    def permit(self, attempt):
        with self.lock:
            row = self.db.execute("SELECT permit FROM attempt WHERE id=?", (attempt,)).fetchone()
        if row is None:
            raise Denied("unknown_attempt")
        return json.loads(row[0])

    def collect(self, attempt):
        with self.lock:
            row = self.db.execute("SELECT state, result, receipt, submitter FROM attempt WHERE id=?",
                                  (attempt,)).fetchone()
        if row is None:
            raise Denied("unknown_attempt")
        if row[0] != "submitted":
            raise Denied("not_submitted")
        return {"result": json.loads(row[1]), "submitter": row[3],
                "receipt_b64": base64.b64encode(row[2]).decode() if row[2] is not None else None}

    def reconcile(self, attempt, replaced_by, actor):
        """Operator closes a held attempt, optionally naming an already-offered replacement."""
        self._serving()

        def fn(db):
            owner, state, *_ = self._row(db, attempt)
            if state != "held":
                raise Denied("not_held")
            if replaced_by is not None:
                new = db.execute("SELECT worker, state FROM attempt WHERE id=?", (replaced_by,)).fetchone()
                if replaced_by == attempt or new is None or new[0] != owner or new[1] != "offered":
                    raise Denied("bad_replacement")
            db.execute("UPDATE attempt SET state='reconciled', replaced_by=? WHERE id=?", (replaced_by, attempt))
            self._audit(db, attempt, "reconciled", actor)
        return self._tx(fn)

    def status(self, attempt):
        with self.lock:
            row = self.db.execute("SELECT worker,state,hold_reason,permit_sha256,receipt_sha256,submitter,"
                                  "replaced_by FROM attempt WHERE id=?", (attempt,)).fetchone()
            late = self.db.execute("SELECT COUNT(*) FROM late WHERE attempt=?", (attempt,)).fetchone()[0]
        if row is None:
            raise Denied("unknown_attempt")
        keys = ("worker", "state", "hold_reason", "permit_sha256", "receipt_sha256", "submitter", "replaced_by")
        return {**dict(zip(keys, row)), "late_submissions": late}

    def audit(self, attempt=None):
        with self.lock:
            rows = self.db.execute("SELECT attempt,event,actor FROM audit ORDER BY seq").fetchall()
        return [r for r in rows if attempt is None or r[0] == attempt]


# ---- request authorization ----

@dataclass
class Gateway:
    ledger: Ledger
    registry: dict                                    # worker name -> WorkerEntry
    principals: frozenset                             # allowlist of "role/name"
    clock: object = time.time
    denied_serials: set = field(default_factory=set)
    events: list = field(default_factory=list)

    def handle(self, peercert, request, session_started=None):
        """Authorize and run one request. Every refusal is persisted to the audit log."""
        actor, attempt, op = "unknown", None, "-"
        if type(request) is dict:
            if type(request.get("attempt_id")) is str and HEX32.fullmatch(request["attempt_id"]):
                attempt = request["attempt_id"]
            if request.get("op") in OPS:
                op = request["op"]
        try:
            role, name = principal_of(peercert)
            actor = f"{role}/{name}"
            return self._handle(role, name, actor, peercert, request, session_started)
        except Denied as exc:
            self.events.append(("denied", str(exc)))
            self.ledger.refusal(attempt, op, str(exc), actor)
            raise

    def _credential_live(self, peercert, session_started):
        """Re-checked on every request, so a live session cannot outlast its credential."""
        if peercert.get("serialNumber", "").upper().lstrip("0") in self.denied_serials:
            raise Denied("revoked")
        if self.clock() >= ssl.cert_time_to_seconds(peercert["notAfter"]):
            raise Denied("credential_expired")
        if session_started is not None and self.clock() - session_started > SESSION_SECONDS:
            raise Denied("session_expired")

    def _handle(self, role, name, actor, peercert, request, session_started):
        if actor not in self.principals:
            raise Denied("unknown_principal")
        self._credential_live(peercert, session_started)
        if type(request) is not dict or type(request.get("op")) is not str or request["op"] not in OPS:
            raise Denied("unknown_op")
        roles, keys = OPS[request["op"]]
        if role not in roles:
            raise Denied("forbidden")
        if request.keys() != keys | {"op"}:
            raise Denied("bad_request")
        op = request["op"]
        if op == "whoami":
            return {"role": role, "name": name}
        if op == "offer":
            entry = check_permit(request["permit"], self.registry)
            o, lease = request["offer_seconds"], request["lease_seconds"]
            if type(o) is not int or not 1 <= o <= 3600 or type(lease) is not int or not 1 <= lease <= 3600:
                raise Denied("bad_request")
            if "worker/" + entry.principal.rsplit("/", 1)[1] not in self.principals:
                raise Denied("unknown_principal")
            return {"permit_sha256": self.ledger.offer(request["permit"], o, float(lease), actor)}
        if op == "poll":
            return {"offered": self.ledger.poll(self._workers(name), actor)}
        attempt = request["attempt_id"]
        if type(attempt) is not str or not HEX32.fullmatch(attempt):
            raise Denied("bad_request")
        if op == "claim":
            digest = request["permit_sha256"]
            if type(digest) is not str or not HEX64.fullmatch(digest):
                raise Denied("bad_request")
            return {"fence": self.ledger.claim(attempt, self._workers(name), digest, actor)}
        if op in ("heartbeat", "complete"):
            fence = request["fence"]
            if type(fence) is not str or not HEX32.fullmatch(fence):
                raise Denied("bad_request")
            workers = self._workers(name)
            if op == "heartbeat":
                self.ledger.heartbeat(attempt, workers, fence, actor)
                return {}
            digest = request["permit_sha256"]
            if type(digest) is not str or not HEX64.fullmatch(digest):
                raise Denied("bad_request")
            permit = self.ledger.permit(attempt)
            try:
                raw = check_result(request["result"], permit, self.registry[permit["worker"]])
                verdict = (canonical(request["result"]), raw)
            except Denied as exc:
                verdict = exc
            self.ledger.complete(attempt, workers, fence, digest, verdict,
                                 f"spiffe://{DOMAIN}/worker/{name}", actor)
            return {}
        if op == "expire":
            self.ledger.expire(attempt, actor)
            return {}
        if op == "collect":
            return self.ledger.collect(attempt)
        if op == "reconcile":
            new = request["replaced_by"]
            if new is not None and (type(new) is not str or not HEX32.fullmatch(new)):
                raise Denied("bad_request")
            self.ledger.reconcile(attempt, new, actor)
            return {}
        return self.ledger.status(attempt)

    def _workers(self, principal_name):
        """Registry entries whose principal is this certificate. Labels are never trusted."""
        uri = f"spiffe://{DOMAIN}/worker/{principal_name}"
        names = frozenset(e.name for e in self.registry.values() if e.principal == uri)
        if not names:
            raise Denied("unknown_principal")
        return names


# ---- transport ----

class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        server, raw = self.server, self.request
        raw.settimeout(HANDSHAKE_SECONDS)
        try:
            tls = server.context.wrap_socket(raw, server_side=True)
        except (ssl.SSLError, OSError) as exc:
            server.gateway.events.append(("handshake_refused", getattr(exc, "verify_message", None)
                                          or getattr(exc, "reason", None) or type(exc).__name__))
            raw.close()
            return
        tls.settimeout(server.idle_seconds)
        started = server.gateway.clock()
        with tls, tls.makefile("rb") as reader:
            for count in range(1, MAX_REQUESTS + 1):
                try:
                    line = reader.readline(MAX_LINE + 1)
                except (ssl.SSLError, OSError):            # includes the idle timeout
                    server.gateway.events.append(("closed", "idle_or_io"))
                    return
                if not line:
                    return
                close = count == MAX_REQUESTS
                try:
                    if len(line) > MAX_LINE:
                        raise Denied("too_large")
                    try:
                        request = strict_json(line)
                    except (ValueError, RecursionError, UnicodeDecodeError):
                        raise Denied("bad_request")
                    reply = {"ok": True, **server.gateway.handle(tls.getpeercert(), request, started)}
                except Denied as exc:
                    reply = {"ok": False, "error": str(exc)}
                    close = close or str(exc) in CLOSES_SESSION
                try:
                    tls.sendall(json.dumps(reply).encode() + b"\n")
                except OSError:
                    return
                if close:
                    return


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, context, gateway, *, max_connections=MAX_CONNECTIONS, idle_seconds=IDLE_SECONDS):
        super().__init__(("127.0.0.1", 0), _Handler)  # loopback only, ephemeral port
        self.context, self.gateway, self.idle_seconds = context, gateway, idle_seconds
        self.slots = threading.BoundedSemaphore(max_connections)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.gateway.events.append(("connection_limit", None))
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def reload(self, context, denied_serials=()):
        """New handshakes use the new context; live sessions are re-checked on every request."""
        self.context = context
        self.gateway.denied_serials |= {s.upper().lstrip("0") for s in denied_serials}

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self.server_address[1]


class Client:
    """Test client. server_name is what the client verifies in the controller certificate."""

    def __init__(self, port, context, server_name="controller." + DOMAIN):
        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.tls = context.wrap_socket(sock, server_hostname=server_name)
        self.reader = self.tls.makefile("rb")

    def call(self, **request):
        return self.send_raw(json.dumps(request).encode() + b"\n")

    def send_raw(self, data):
        self.tls.sendall(data)
        line = self.reader.readline(MAX_LINE + 1)
        if not line:
            raise ConnectionError("closed by gateway")
        return json.loads(line)

    def close(self):
        self.reader.close()
        self.tls.close()
