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
* binding: every offer, claim and completion is tied to the exact permit of
  the frozen ORCH-004 R1 contract (temporal_spike/task_contract.py at
  a574e06), its simulation flag and worker spec digest, and the registry
  principal of the assigned worker. The contract's own permit(), decode_receipt()
  and validate() are called; this module defines no competing schema;
* ownership: a durable SQLite ledger with offer expiry, single-use claims with a
  fresh fence, lease expiry to hold (never back to offered), fail-closed startup
  reconciliation against controller history, quarantine of late completions and
  closure only through operator reconciliation;
* evidence: the exact canonical receipt bytes (at most 8192), their digest and
  the authenticated submitter are stored; integrity of the bytes is not proof
  of execution.

Requests are JSON data. Nothing in a request is executed, opened or resolved.
"""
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

from temporal_spike import task_contract as contract

DOMAIN = "santa.test"
URI = re.compile(rf"spiffe://{re.escape(DOMAIN)}/(operator|controller|worker)/([a-z0-9][a-z0-9-]{{0,31}})")
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_LINE = 64 * 1024
# Connection and storage limits (docs/remote-worker-security.md, section 7).
MAX_CONNECTIONS = 16
HANDSHAKE_SECONDS = 5.0
IDLE_SECONDS = 30.0
MAX_REQUESTS = 256
SESSION_SECONDS = 300.0
MAX_LATE = 4

CLOSES_SESSION = {"revoked", "credential_expired", "session_expired", "identity_rejected",
                  "unknown_principal", "too_large"}

# Closed allowlist: op -> (roles allowed, exact request keys besides "op").
# There is deliberately no approval or signal operation: approvals stay local.
OPS = {
    "whoami": ({"operator", "controller", "worker"}, set()),
    "offer": ({"controller"}, {"permit", "offer_seconds", "lease_seconds"}),
    "poll": ({"worker"}, set()),
    "claim": ({"worker"}, {"attempt", "permit_sha256"}),
    "heartbeat": ({"worker"}, {"attempt", "fence"}),
    "complete": ({"worker"}, {"attempt", "fence", "permit_sha256", "receipt"}),
    "expire": ({"controller"}, {"attempt"}),
    "collect": ({"controller"}, {"attempt"}),
    "status": ({"operator", "controller"}, {"attempt"}),
    "reconcile": ({"operator"}, {"attempt", "replaced_by"}),
}


class Denied(Exception):
    """Refusal with a closed, sanitized code."""


class StartupRefused(Exception):
    """The ledger cannot be trusted; the gateway must not serve."""


canonical = contract.canonical          # the frozen contract's encoding, for permit_sha256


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


# ---- binding to the frozen ORCH-004 R1 contract ----

def valid_attempt(value):
    try:
        contract.check_attempt(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return True


def check_permit(p, registry):
    """Accept p only if the contract re-derives exactly this permit from its own registry."""
    if type(p) is not dict or type(p.get("task")) is not dict:
        raise Denied("bad_permit")
    if type(p.get("worker")) is not str or p["worker"] not in registry:
        raise Denied("unregistered_worker")
    try:
        pinned = contract.permit(p["task"], p["run_id"], p["arm_id"], p["attempt"], p["worker"], registry)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Denied("bad_permit")
    if not contract.same(p, pinned):
        raise Denied("registry_mismatch")   # simulated, spec digest, limits or extra keys differ
    return pinned


def check_receipt(receipt, permit, registry):
    """Exact canonical receipt bytes -> (bytes, result) only if the contract validates them.

    decode_receipt() enforces canonical form, size (8192) and no duplicate keys;
    validate() re-pins the permit and runs the registered worker verifier. The
    digest shows only that these are the bytes received; contents are worker
    assertions, not proof of execution.
    """
    if type(receipt) is not str:
        raise Denied("invalid_receipt")
    try:
        raw = receipt.encode("ascii")
        result = contract.decode_receipt(raw)
    except (UnicodeEncodeError, ValueError):
        raise Denied("invalid_receipt")
    if (result.get("state") == "hold" and result.get("evidence") is None
            and result.get("execution") is None):
        # A receiptless hold has receipt_sha256 null in the contract, but
        # decode_receipt always sets it. Restore null so validate() applies
        # the receiptless rule; the transported bytes are still stored and
        # hashed. Flagged on #5 for Codex to confirm.
        result = dict(result, receipt_sha256=None)
    if contract.validate(result, permit, registry) is not result:
        raise Denied("invalid_receipt")
    return raw


# ---- durable attempt ledger ----

SCHEMA_VERSION = "orch006-ledger-3"
SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE attempt(id TEXT PRIMARY KEY, worker TEXT NOT NULL, permit TEXT NOT NULL,
  permit_sha256 TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('offered','claimed','submitted','held','reconciled')),
  hold_reason TEXT, offer_deadline REAL NOT NULL, lease REAL NOT NULL, lease_deadline REAL,
  fence_sha TEXT, receipt BLOB, receipt_sha256 TEXT, submitter TEXT, received_at REAL,
  replaced_by TEXT);
CREATE TABLE late(seq INTEGER PRIMARY KEY, attempt TEXT NOT NULL, submitter TEXT NOT NULL,
  received_at REAL NOT NULL, receipt BLOB NOT NULL, receipt_sha256 TEXT NOT NULL);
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

        history maps attempt (UUIDv4) -> {"permit_sha256": str, "offered": bool}, read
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
        attempt, body = permit["attempt"], canonical(permit)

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
                    live.append({"attempt": attempt, "permit": json.loads(permit)})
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
        """verdict is the exact receipt bytes, or the Denied from check_receipt.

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
                    db.execute("INSERT INTO late(attempt,submitter,received_at,receipt,receipt_sha256) "
                               "VALUES (?,?,?,?,?)", (attempt, submitter, self.clock(), verdict, sha256(verdict)))
                    self._audit(db, attempt, "late_completion_quarantined", actor)
                raise Denied("not_claimed")
            self._owned(db, attempt, workers, fence, actor)
            if digest != permit_sha256:
                self._hold(db, attempt, "permit_mismatch", actor)
                raise Denied("permit_mismatch")
            if isinstance(verdict, Denied):
                self._hold(db, attempt, str(verdict), actor)
                raise verdict
            db.execute("UPDATE attempt SET state='submitted', fence_sha=NULL, receipt=?, receipt_sha256=?, "
                       "submitter=?, received_at=? WHERE id=?",
                       (verdict, sha256(verdict), submitter, self.clock(), attempt))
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
            row = self.db.execute("SELECT state, receipt, receipt_sha256, submitter FROM attempt WHERE id=?",
                                  (attempt,)).fetchone()
        if row is None:
            raise Denied("unknown_attempt")
        if row[0] != "submitted":
            raise Denied("not_submitted")
        return {"receipt": row[1].decode("ascii"), "receipt_sha256": row[2], "submitter": row[3]}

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
    registry: dict                                    # contract registry: worker name -> WorkerSpec
    owners: dict                                      # worker name -> principal URI (gateway config)
    principals: frozenset                             # allowlist of "role/name"
    clock: object = time.time
    denied_serials: set = field(default_factory=set)
    events: list = field(default_factory=list)

    def handle(self, peercert, request, session_started=None):
        """Authorize and run one request. Every refusal is persisted to the audit log."""
        actor, attempt, op = "unknown", None, "-"
        if type(request) is dict:
            if valid_attempt(request.get("attempt")):
                attempt = request["attempt"]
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
            permit = check_permit(request["permit"], self.registry)
            o, lease = request["offer_seconds"], request["lease_seconds"]
            if type(o) is not int or not 1 <= o <= 3600 or type(lease) is not int or not 1 <= lease <= 3600:
                raise Denied("bad_request")
            owner = self.owners.get(permit["worker"])
            m = URI.fullmatch(owner) if type(owner) is str else None
            if not m or m.group(1) != "worker" or f"worker/{m.group(2)}" not in self.principals:
                raise Denied("unknown_principal")   # every registered worker needs one allowlisted owner
            return {"permit_sha256": self.ledger.offer(permit, o, float(lease), actor)}
        if op == "poll":
            return {"offered": self.ledger.poll(self._workers(name), actor)}
        attempt = request["attempt"]
        if not valid_attempt(attempt):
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
            try:
                verdict = check_receipt(request["receipt"], self.ledger.permit(attempt), self.registry)
            except Denied as exc:
                if str(exc) == "unknown_attempt":
                    raise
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
            if new is not None and not valid_attempt(new):
                raise Denied("bad_request")
            self.ledger.reconcile(attempt, new, actor)
            return {}
        return self.ledger.status(attempt)

    def _workers(self, principal_name):
        """Registry entries whose principal is this certificate. Labels are never trusted."""
        uri = f"spiffe://{DOMAIN}/worker/{principal_name}"
        names = frozenset(name for name, owner in self.owners.items() if owner == uri and name in self.registry)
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
