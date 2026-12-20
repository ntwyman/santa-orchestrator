"""Reference enforcement boundary for remote workers. OFFLINE TEST HARNESS.

This is not Temporal and not a deployment. It models, with the standard
library only, the checks ORCH-006 proposes for the controller-side worker
gateway (docs/remote-worker-security.md):

* transport: TLS 1.3 only, client certificate required from one private CA,
  strict X.509 checks and a CRL that must be present and current;
* identity: exactly one SPIFFE-style URI SAN, spiffe://santa.test/<role>/<name>;
* authorization: a closed allowlist per role, so a worker certificate can
  never signal approvals, offer work, or touch another worker's attempts;
* ownership: a central attempt ledger with atomic single-use claims, a fresh
  fencing token per claim, lease expiry to hold (never back to offered) and
  replacement only through operator reconciliation under a new attempt ID.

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

DOMAIN = "santa.test"
URI = re.compile(rf"spiffe://{re.escape(DOMAIN)}/(operator|controller|worker)/([a-z0-9][a-z0-9-]{{0,31}})")
ATTEMPT = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
HEX32 = re.compile(r"[0-9a-f]{32}")
HEX64 = re.compile(r"[0-9a-f]{64}")
MAX_LINE = 16 * 1024
MAX_RECEIPT = 8 * 1024
DECISIONS = ("approve", "deny", "accept", "reject")

# Closed allowlist: op -> (roles allowed, exact request keys besides "op").
OPS = {
    "whoami": ({"operator", "controller", "worker"}, set()),
    "offer": ({"controller"}, {"attempt", "worker", "lease_seconds"}),
    "poll": ({"worker"}, {"queue"}),
    "claim": ({"worker"}, {"attempt"}),
    "heartbeat": ({"worker"}, {"attempt", "fence"}),
    "complete": ({"worker"}, {"attempt", "fence", "receipt", "receipt_sha256"}),
    "expire": ({"controller"}, {"attempt"}),
    "signal": ({"operator"}, {"workflow", "decision"}),
    "reconcile": ({"operator"}, {"attempt", "new_attempt"}),
    "status": ({"operator", "controller"}, {"attempt"}),
}


class Denied(Exception):
    """Refusal with a closed, sanitized code."""


def _unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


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


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Ledger:
    """Central attempt ownership. One SQLite writer transaction per transition."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.db = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
        self.lock = threading.Lock()
        self.db.execute("""CREATE TABLE attempt(id TEXT PRIMARY KEY, worker TEXT NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('offered','claimed','submitted','held','reconciled')),
            lease REAL NOT NULL, deadline REAL, fence_sha TEXT, receipt_sha256 TEXT, receipt TEXT,
            replaced_by TEXT)""")
        self.db.execute("CREATE TABLE audit(seq INTEGER PRIMARY KEY, attempt TEXT, event TEXT, actor TEXT)")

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

    @staticmethod
    def _audit(db, attempt, event, actor):
        db.execute("INSERT INTO audit(attempt, event, actor) VALUES (?,?,?)", (attempt, event, actor))

    def _row(self, db, attempt):
        row = db.execute("SELECT worker,state,deadline,fence_sha FROM attempt WHERE id=?",
                         (attempt,)).fetchone()
        if row is None:
            raise Denied("unknown_attempt")
        return row

    def offer(self, attempt, worker, lease, actor):
        def fn(db):
            if db.execute("SELECT 1 FROM attempt WHERE id=?", (attempt,)).fetchone():
                raise Denied("attempt_exists")
            db.execute("INSERT INTO attempt(id,worker,state,lease) VALUES (?,?,'offered',?)",
                       (attempt, worker, lease))
            self._audit(db, attempt, "offered", actor)
        return self._tx(fn)

    def poll(self, worker):
        with self.lock:
            rows = self.db.execute("SELECT id FROM attempt WHERE worker=? AND state='offered' ORDER BY id",
                                   (worker,)).fetchall()
        return [r[0] for r in rows]

    def claim(self, attempt, worker, actor):
        def fn(db):
            owner, state, _deadline, _fence = self._row(db, attempt)
            if owner != worker:
                self._audit(db, attempt, "claim_refused_wrong_worker", actor)
                raise Denied("not_assigned")
            if state != "offered":
                self._audit(db, attempt, "claim_refused_" + state, actor)
                raise Denied("not_claimable")
            fence = secrets.token_hex(16)
            lease = db.execute("SELECT lease FROM attempt WHERE id=?", (attempt,)).fetchone()[0]
            db.execute("UPDATE attempt SET state='claimed', fence_sha=?, deadline=? WHERE id=?",
                       (_sha(fence), self.clock() + lease, attempt))
            self._audit(db, attempt, "claimed", actor)
            return fence
        return self._tx(fn)

    def _owned(self, db, attempt, worker, fence, actor):
        owner, state, deadline, fence_sha = self._row(db, attempt)
        if owner != worker or state != "claimed" or fence_sha != _sha(fence):
            self._audit(db, attempt, "stale_or_foreign_write", actor)
            raise Denied("fenced")
        if self.clock() > deadline:
            db.execute("UPDATE attempt SET state='held' WHERE id=?", (attempt,))
            self._audit(db, attempt, "lease_expired_hold", actor)
            raise Denied("lease_expired")

    def heartbeat(self, attempt, worker, fence, actor):
        def fn(db):
            self._owned(db, attempt, worker, fence, actor)
            lease = db.execute("SELECT lease FROM attempt WHERE id=?", (attempt,)).fetchone()[0]
            db.execute("UPDATE attempt SET deadline=? WHERE id=?", (self.clock() + lease, attempt))
        # A lease_expired refusal must still commit the hold, so run the check in its own tx.
        return self._commit_even_if_denied(fn)

    def complete(self, attempt, worker, fence, receipt, receipt_sha256, actor):
        def fn(db):
            self._owned(db, attempt, worker, fence, actor)
            if hashlib.sha256(receipt.encode()).hexdigest() != receipt_sha256:
                db.execute("UPDATE attempt SET state='held' WHERE id=?", (attempt,))
                self._audit(db, attempt, "receipt_digest_mismatch_hold", actor)
                raise Denied("receipt_mismatch")
            db.execute("UPDATE attempt SET state='submitted', receipt=?, receipt_sha256=? WHERE id=?",
                       (receipt, receipt_sha256, attempt))
            self._audit(db, attempt, "submitted", actor)
        return self._commit_even_if_denied(fn)

    def _commit_even_if_denied(self, fn):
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

    def expire(self, attempt, actor):
        def fn(db):
            _owner, state, _d, _f = self._row(db, attempt)
            if state in ("offered", "claimed"):
                db.execute("UPDATE attempt SET state='held' WHERE id=?", (attempt,))
                self._audit(db, attempt, "expired_hold", actor)
        return self._tx(fn)

    def reconcile(self, attempt, new_attempt, actor):
        def fn(db):
            owner, state, _d, _f = self._row(db, attempt)
            if state != "held":
                raise Denied("not_held")
            if db.execute("SELECT 1 FROM attempt WHERE id=?", (new_attempt,)).fetchone():
                raise Denied("attempt_exists")
            lease = db.execute("SELECT lease FROM attempt WHERE id=?", (attempt,)).fetchone()[0]
            db.execute("UPDATE attempt SET state='reconciled', replaced_by=? WHERE id=?", (new_attempt, attempt))
            db.execute("INSERT INTO attempt(id,worker,state,lease) VALUES (?,?,'offered',?)",
                       (new_attempt, owner, lease))
            self._audit(db, attempt, "reconciled", actor)
            self._audit(db, new_attempt, "offered_by_reconciliation", actor)
        return self._tx(fn)

    def status(self, attempt):
        with self.lock:
            row = self.db.execute("SELECT worker,state,receipt_sha256,replaced_by FROM attempt WHERE id=?",
                                  (attempt,)).fetchone()
        if row is None:
            raise Denied("unknown_attempt")
        return dict(zip(("worker", "state", "receipt_sha256", "replaced_by"), row))

    def audit(self, attempt=None):
        with self.lock:
            rows = self.db.execute("SELECT attempt,event,actor FROM audit ORDER BY seq").fetchall()
        return [r for r in rows if attempt is None or r[0] == attempt]


@dataclass
class Gateway:
    ledger: Ledger
    denied_serials: set = field(default_factory=set)
    signals: list = field(default_factory=list)
    events: list = field(default_factory=list)

    def handle(self, peercert, request):
        role, name = principal_of(peercert)
        if peercert.get("serialNumber", "").upper().lstrip("0") in self.denied_serials:
            raise Denied("revoked")
        if type(request) is not dict or type(request.get("op")) is not str or request["op"] not in OPS:
            raise Denied("unknown_op")
        roles, keys = OPS[request["op"]]
        if role not in roles:
            raise Denied("forbidden")
        if request.keys() != keys | {"op"}:
            raise Denied("bad_request")
        actor = f"{role}/{name}"
        op = request["op"]
        if op == "whoami":
            return {"role": role, "name": name}
        if op == "poll":
            if request["queue"] != f"worker/{name}":
                raise Denied("forbidden")
            return {"offered": self.ledger.poll(name)}
        if op == "signal":
            wf, decision = request["workflow"], request["decision"]
            if type(wf) is not str or not ATTEMPT.fullmatch(wf) or decision not in DECISIONS:
                raise Denied("bad_request")
            self.signals.append((actor, wf, decision))
            return {}
        attempt = request["attempt"]
        if type(attempt) is not str or not ATTEMPT.fullmatch(attempt):
            raise Denied("bad_request")
        if op == "offer":
            worker, lease = request["worker"], request["lease_seconds"]
            if (type(worker) is not str or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", worker)
                    or type(lease) not in (int, float) or not 0 < lease <= 3600):
                raise Denied("bad_request")
            self.ledger.offer(attempt, worker, float(lease), actor)
            return {}
        if op == "claim":
            return {"fence": self.ledger.claim(attempt, name, actor)}
        if op in ("heartbeat", "complete"):
            fence = request["fence"]
            if type(fence) is not str or not HEX32.fullmatch(fence):
                raise Denied("bad_request")
            if op == "heartbeat":
                self.ledger.heartbeat(attempt, name, fence, actor)
                return {}
            receipt, digest = request["receipt"], request["receipt_sha256"]
            if (type(receipt) is not str or len(receipt.encode()) > MAX_RECEIPT
                    or type(digest) is not str or not HEX64.fullmatch(digest)):
                raise Denied("bad_request")
            self.ledger.complete(attempt, name, fence, receipt, digest, actor)
            return {}
        if op == "expire":
            self.ledger.expire(attempt, actor)
            return {}
        if op == "reconcile":
            new = request["new_attempt"]
            if type(new) is not str or not ATTEMPT.fullmatch(new):
                raise Denied("bad_request")
            self.ledger.reconcile(attempt, new, actor)
            return {}
        return self.ledger.status(attempt)  # status


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        server = self.server
        raw = self.request
        raw.settimeout(5)
        try:
            tls = server.context.wrap_socket(raw, server_side=True)
        except (ssl.SSLError, OSError) as exc:
            server.gateway.events.append(("handshake_refused", getattr(exc, "verify_message", None)
                                          or getattr(exc, "reason", None) or type(exc).__name__))
            raw.close()
            return
        with tls, tls.makefile("rb") as reader:
            while True:
                try:
                    line = reader.readline(MAX_LINE + 1)
                except (ssl.SSLError, OSError):
                    return
                if not line:
                    return
                try:
                    if len(line) > MAX_LINE:
                        raise Denied("too_large")
                    try:
                        request = json.loads(line, object_pairs_hook=_unique)
                    except (ValueError, RecursionError):
                        raise Denied("bad_request")
                    reply = {"ok": True, **server.gateway.handle(tls.getpeercert(), request)}
                except Denied as exc:
                    reply = {"ok": False, "error": str(exc)}
                    server.gateway.events.append(("denied", str(exc)))
                try:
                    tls.sendall(json.dumps(reply).encode() + b"\n")
                except OSError:
                    return
                if len(line) > MAX_LINE:
                    return


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, context, gateway):
        super().__init__(("127.0.0.1", 0), _Handler)  # loopback only, ephemeral port
        self.context, self.gateway = context, gateway

    def reload(self, context, denied_serials=()):
        """New handshakes use the new context; live connections are re-checked per request."""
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
