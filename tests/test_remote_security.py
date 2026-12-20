"""ORCH-006 negative checks against the reference gateway and a disposable PKI.

What these tests DEMONSTRATE: the TLS/X.509 behaviour of the system OpenSSL via
Python's ssl module, and the authorization, binding, attempt-fencing and
durable-ledger rules of the reference gateway in remote_security/gateway.py,
all on 127.0.0.1 with throwaway certificates and a temporary SQLite file.
What they do NOT demonstrate: Temporal frontend mTLS, a Temporal Authorizer or
ClaimMapper, SSH, a VPN or tunnel, real Temporal history, or any real host.
Those are planned checks in docs/remote-worker-security.md.
"""
import base64
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import ssl
import tempfile
import threading
import time
import unittest
import uuid

from remote_security import pki
from remote_security.gateway import (
    MAX_REQUESTS, RECEIPT_MAX, SESSION_SECONDS, Client, Denied, Gateway, Ledger, Server,
    StartupRefused, WorkerEntry, canonical, client_context, principal_of, server_context,
)

PAST = ("20200101000000Z", "20200102000000Z")
FUTURE = ("20990101000000Z", "20990102000000Z")
S = pki.spiffe
SPEC_FAKE, SPEC_LIVE, SPEC_LINUX = "a" * 64, "b" * 64, "c" * 64
REGISTRY = {
    "macbook-fixture": WorkerEntry("macbook-fixture", S("worker", "macbook"), True, SPEC_FAKE,
                                   "fixture-receipt-v1", frozenset({"multiply", "count"})),
    "macbook-live": WorkerEntry("macbook-live", S("worker", "macbook"), False, SPEC_LIVE,
                                "claude-receipt-v1", frozenset({"multiply"})),
    "linux-fixture": WorkerEntry("linux-fixture", S("worker", "linux-arm64"), True, SPEC_LINUX,
                                 "fixture-receipt-v1", frozenset({"multiply", "count"})),
}
PRINCIPALS = frozenset({"operator/nick", "controller/studio", "worker/macbook", "worker/linux-arm64"})
EXECUTION = {"elapsed_seconds": 0.1, "returncode": 0, "direct_child_reaped": True,
             "process_tree_proven_stopped": False,
             "streams": {"stdout": {"bytes": 3, "sha256": hashlib.sha256(b"42\n").hexdigest()},
                         "stderr": {"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest()}}}


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now


def make_permit(worker="macbook-fixture", kind="multiply", **changes):
    entry = REGISTRY.get(worker)
    data = b"[6,7]" if kind == "multiply" else b'["red","blue","red"]'
    p = {"task": {"version": 3, "kind": kind, "input_sha256": hashlib.sha256(data).hexdigest()},
         "workflow_id": "synthetic-v3-" + secrets.token_hex(4), "run_id": str(uuid.uuid4()),
         "attempt_id": secrets.token_hex(16), "worker": worker,
         "simulated": entry.simulated if entry else True,
         "worker_spec_sha256": entry.worker_spec_sha256 if entry else SPEC_FAKE,
         "arm_id": secrets.token_hex(16), "wall_seconds": 60, "capture_bytes": 262144,
         "receipt_max_bytes": 16384, "reserved_cpu_seconds": 5}
    p.update(changes)
    return p


def receipt(permit, state="awaiting_review", *, raw=None, fmt=None, **over):
    if raw is None:
        body = {"permit": permit, "state": state, "simulated": permit["simulated"],
                "result": {"answer": 42} if state == "awaiting_review" else None}
        body.update(over)
        raw = (json.dumps(body, sort_keys=True, indent=2) + "\n").encode()
    return {"format": fmt or REGISTRY[permit["worker"]].receipt_format,
            "sha256": hashlib.sha256(raw).hexdigest(), "b64": base64.b64encode(raw).decode()}


def success(permit, **kw):
    return {"permit": permit, "state": "awaiting_review", "answer": 42, "execution": EXECUTION,
            "receipt": receipt(permit, **kw)}


def hold(permit, reason, *, with_receipt=True, execution=None, diagnostic=None):
    return {"permit": permit, "state": "hold", "reason": reason, "diagnostic": diagnostic,
            "execution": execution, "receipt": receipt(permit, "hold") if with_receipt else None}


@unittest.skipUnless(pki.available(), "system openssl CLI required")
class RemoteSecurityHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.ca = ca = pki.TestCA(d, "santa-root")
        cls.rogue = rogue = pki.TestCA(d, "rogue-root")
        cls.server_leaf = ca.issue("controller", dns=["controller.santa.test"], eku="serverAuth")
        cls.impostor_server = ca.issue("impostor", dns=["other.santa.test"], eku="serverAuth")
        cls.operator = ca.issue("operator", uris=[S("operator", "nick")])
        cls.controller = ca.issue("controller-act", uris=[S("controller", "studio")])
        cls.other_controller = ca.issue("controller-laptop", uris=[S("controller", "laptop")])
        cls.macbook = ca.issue("macbook", uris=[S("worker", "macbook")])
        cls.linux = ca.issue("linux", uris=[S("worker", "linux-arm64")])
        cls.stranger = ca.issue("stranger", uris=[S("worker", "stranger")])
        cls.expired = ca.issue("expired", uris=[S("worker", "macbook")], not_before=PAST[0], not_after=PAST[1])
        cls.future = ca.issue("future", uris=[S("worker", "macbook")], not_before=FUTURE[0], not_after=FUTURE[1])
        cls.server_eku = ca.issue("wrong-eku", uris=[S("worker", "macbook")], eku="serverAuth")
        cls.no_uri = ca.issue("no-uri", dns=["macbook.santa.test"])
        cls.two_uris = ca.issue("two-uris", uris=[S("worker", "macbook"), S("operator", "nick")])
        cls.foreign_domain = ca.issue("foreign", uris=["spiffe://evil.test/operator/nick"])
        cls.rogue_operator = rogue.issue("rogue-op", uris=[S("operator", "nick")])
        cls.revoked = ca.issue("revoked", uris=[S("worker", "macbook")])
        ca.revoke(cls.revoked)
        cls.crl = ca.crl(d / "current.crl")
        cls.stale_crl = ca.crl(d / "stale.crl", last_update="20200101000000Z", next_update="20200102000000Z")
        cls.d = d

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.clock = Clock()
        self.dbdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dbdir.cleanup)
        self.dbpath = Path(self.dbdir.name) / "ledger.db"
        self.ledger = Ledger(self.dbpath, self.clock)
        self.addCleanup(self.ledger.close)
        self.ledger.startup({})
        self.gateway = Gateway(self.ledger, REGISTRY, PRINCIPALS, clock=self.clock)
        self.clients, self.sessions = [], {}
        self.addCleanup(lambda: [c.close() for c in self.clients])
        self.server = self.make_server()

    def make_server(self, **kw):
        server = Server(self.server_ctx(), self.gateway, **kw)
        self.port = server.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def server_ctx(self, crl=None, leaf=None):
        leaf = leaf or self.server_leaf
        return server_context(self.ca.cert, crl or self.crl, leaf.cert, leaf.key)

    def connect(self, leaf=None, *, ca=None, minimum=ssl.TLSVersion.TLSv1_3, server_name=None):
        ctx = client_context(ca or self.ca.cert, leaf.cert if leaf else None, leaf.key if leaf else None,
                             minimum=minimum)
        client = Client(self.port, ctx, **({"server_name": server_name} if server_name else {}))
        self.clients.append(client)
        return client

    def session(self, leaf):
        """One cached session per identity, so helpers stay under the connection cap."""
        if leaf.cert not in self.sessions:
            self.sessions[leaf.cert] = self.connect(leaf)
        return self.sessions[leaf.cert]

    def refused(self, leaf=None, **kw):
        """The handshake (or the first exchange, for TLS 1.3 client auth) must fail."""
        with self.assertRaises((ssl.SSLError, ConnectionError, OSError)):
            self.connect(leaf, **kw).call(op="whoami")
        self.server.shutdown()  # join the handler so its event is recorded
        self.server.server_close()
        return [e for e in self.gateway.events if e[0] == "handshake_refused"]

    def offer(self, permit=None, *, offer_seconds=60, lease=60):
        permit = permit or make_permit()
        r = self.session(self.controller).call(op="offer", permit=permit, offer_seconds=offer_seconds,
                                               lease_seconds=lease)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["permit_sha256"], hashlib.sha256(canonical(permit)).hexdigest())
        return permit, r["permit_sha256"]

    def claimed(self, permit=None, leaf=None, **kw):
        permit, digest = self.offer(permit, **kw)
        w = self.session(leaf or self.macbook)
        r = w.call(op="claim", attempt_id=permit["attempt_id"], permit_sha256=digest)
        self.assertTrue(r["ok"], r)
        return permit, digest, w, r["fence"]

    def status(self, permit):
        return self.session(self.operator).call(op="status", attempt_id=permit["attempt_id"])

    # ---- transport and identity (demonstrated) ----

    def test_valid_identities_map_to_roles(self):
        self.assertEqual(self.connect(self.macbook).call(op="whoami"),
                         {"ok": True, "role": "worker", "name": "macbook"})
        self.assertEqual(self.connect(self.operator).call(op="whoami")["role"], "operator")

    def test_no_client_certificate(self):
        self.assertIn("PEER_DID_NOT_RETURN_A_CERTIFICATE", str(self.refused(None)))

    def test_untrusted_ca(self):
        self.assertIn("unable to get local issuer certificate", str(self.refused(self.rogue_operator)))

    def test_expired(self):
        self.assertIn("certificate has expired", str(self.refused(self.expired)))

    def test_not_yet_valid(self):
        self.assertIn("certificate is not yet valid", str(self.refused(self.future)))

    def test_revoked_certificate(self):
        self.assertIn("certificate revoked", str(self.refused(self.revoked)))

    def test_server_only_eku_cannot_authenticate_a_client(self):
        self.assertIn("unsuitable certificate purpose", str(self.refused(self.server_eku)))

    def test_stale_crl_fails_closed_for_everyone(self):
        self.server.context = self.server_ctx(crl=self.stale_crl)
        self.assertIn("CRL has expired", str(self.refused(self.operator)))

    def test_missing_crl_refuses_to_start(self):
        with self.assertRaises((FileNotFoundError, ssl.SSLError, OSError)):
            server_context(self.ca.cert, self.d / "absent.crl", self.server_leaf.cert, self.server_leaf.key)

    def test_tls12_only_client_refused(self):
        ctx = client_context(self.ca.cert, self.macbook.cert, self.macbook.key, minimum=ssl.TLSVersion.TLSv1_2)
        ctx.maximum_version = ssl.TLSVersion.TLSv1_2
        with self.assertRaises((ssl.SSLError, ConnectionError, OSError)):
            Client(self.port, ctx).call(op="whoami")
        self.server.shutdown()
        self.server.server_close()
        self.assertTrue(any(e[0] == "handshake_refused" for e in self.gateway.events))

    def test_worker_rejects_impostor_controller(self):
        self.server.context = self.server_ctx(leaf=self.impostor_server)
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.connect(self.macbook)
        with self.assertRaises(ssl.SSLCertVerificationError):  # right name, wrong CA pinned by worker
            self.connect(self.macbook, ca=self.rogue.cert)

    def test_identity_shape_rejected_after_handshake(self):
        for leaf in (self.no_uri, self.two_uris, self.foreign_domain):
            with self.subTest(leaf.cert.name):
                with self.assertRaises(ConnectionError):  # refused, then the session is closed
                    c = self.connect(leaf)
                    self.assertEqual(c.call(op="whoami"), {"ok": False, "error": "identity_rejected"})
                    c.call(op="whoami")

    def test_valid_certificate_outside_the_allowlist_is_refused(self):
        for leaf in (self.stranger, self.other_controller):
            with self.subTest(leaf.cert.name):
                self.assertEqual(self.connect(leaf).call(op="whoami"), {"ok": False, "error": "unknown_principal"})
        events = [e for _a, e, actor in self.ledger.audit() if actor in ("worker/stranger", "controller/laptop")]
        self.assertEqual(events, ["refused:whoami:unknown_principal"] * 2)

    # ---- live sessions and resource limits (demonstrated) ----

    def test_revocation_reaches_live_sessions(self):
        w = self.connect(self.linux)
        self.assertTrue(w.call(op="whoami")["ok"])
        self.ca.revoke(self.linux)
        crl2 = self.ca.crl(self.d / "after-linux.crl")
        self.server.reload(self.server_ctx(crl=crl2), denied_serials=[self.linux.serial])
        self.assertEqual(w.call(op="whoami"), {"ok": False, "error": "revoked"})  # existing session
        with self.assertRaises(ConnectionError):                                  # then closed
            w.call(op="whoami")
        self.assertIn("certificate revoked", str(self.refused(self.linux)))       # new session

    def test_certificate_expiry_ends_a_live_session(self):
        w = self.connect(self.macbook)
        self.assertTrue(w.call(op="whoami")["ok"])
        self.clock.now += 2 * 86400                       # leaves are valid for one day
        self.assertEqual(w.call(op="whoami"), {"ok": False, "error": "credential_expired"})
        with self.assertRaises(ConnectionError):
            w.call(op="whoami")

    def test_session_lifetime_forces_a_new_handshake(self):
        w = self.connect(self.macbook)
        self.assertTrue(w.call(op="whoami")["ok"])        # the server has recorded the session start
        self.clock.now += SESSION_SECONDS + 1
        self.assertEqual(w.call(op="whoami"), {"ok": False, "error": "session_expired"})
        with self.assertRaises(ConnectionError):
            w.call(op="whoami")
        self.assertTrue(self.connect(self.macbook).call(op="whoami")["ok"])

    def test_connection_cap(self):
        self.server = self.make_server(max_connections=2)
        held = [self.connect(self.macbook) for _ in range(2)]
        for c in held:
            self.assertTrue(c.call(op="whoami")["ok"])
        with self.assertRaises((ssl.SSLError, ConnectionError, OSError)):
            self.connect(self.macbook).call(op="whoami")
        self.assertIn(("connection_limit", None), self.gateway.events)

    def test_idle_session_is_closed(self):
        self.server = self.make_server(idle_seconds=0.3)
        w = self.connect(self.macbook)
        time.sleep(0.8)
        with self.assertRaises((ConnectionError, OSError)):
            w.call(op="whoami")

    def test_request_count_per_session_is_bounded(self):
        w = self.connect(self.macbook)
        for _ in range(MAX_REQUESTS):
            self.assertTrue(w.call(op="whoami")["ok"])
        with self.assertRaises((ConnectionError, OSError)):
            w.call(op="whoami")

    def test_requests_are_strict_data(self):
        w = self.connect(self.macbook)
        for raw, code in ((b'{"op":"whoami","op":"whoami"}\n', "bad_request"),
                          (b'{"op":"whoami","extra":1}\n', "bad_request"),
                          (b'{"op":"shell","cmd":"id"}\n', "unknown_op"),
                          (b'{"op":"whoami","x":NaN}\n', "bad_request"),
                          (b'[' * 5000 + b'\n', "bad_request"),
                          (b'\xff\xfe\n', "bad_request")):
            with self.subTest(raw[:20]):
                self.assertEqual(w.send_raw(raw), {"ok": False, "error": code})
        self.assertEqual(w.send_raw(b"x" * (70 * 1024) + b"\n"), {"ok": False, "error": "too_large"})

    # ---- authorization (demonstrated on the reference gateway) ----

    def test_no_remote_approval_path_exists(self):
        for leaf in (self.operator, self.controller, self.macbook):
            with self.subTest(leaf.cert.name):
                self.assertEqual(self.connect(leaf).call(op="signal", workflow="w1", decision="approve"),
                                 {"ok": False, "error": "unknown_op"})

    def test_worker_cannot_offer_expire_collect_reconcile_or_read_status(self):
        w, a = self.connect(self.macbook), secrets.token_hex(16)
        for req in (dict(op="offer", permit=make_permit(), offer_seconds=60, lease_seconds=60),
                    dict(op="expire", attempt_id=a), dict(op="collect", attempt_id=a),
                    dict(op="reconcile", attempt_id=a, replaced_by=None), dict(op="status", attempt_id=a)):
            with self.subTest(req["op"]):
                self.assertEqual(w.call(**req), {"ok": False, "error": "forbidden"})

    def test_operator_and_controller_have_disjoint_powers(self):
        op, ctl = self.connect(self.operator), self.connect(self.controller)
        a = secrets.token_hex(16)
        self.assertEqual(op.call(op="offer", permit=make_permit(), offer_seconds=60, lease_seconds=60)["error"],
                         "forbidden")
        self.assertEqual(op.call(op="claim", attempt_id=a, permit_sha256="0" * 64)["error"], "forbidden")
        self.assertEqual(ctl.call(op="reconcile", attempt_id=a, replaced_by=None)["error"], "forbidden")
        self.assertEqual(ctl.call(op="claim", attempt_id=a, permit_sha256="0" * 64)["error"], "forbidden")

    def test_refusals_are_audited_and_survive_the_refusal(self):
        permit, digest = self.offer()
        r = self.connect(self.linux).call(op="claim", attempt_id=permit["attempt_id"], permit_sha256=digest)
        self.assertEqual(r["error"], "not_assigned")
        self.connect(self.macbook).call(op="status", attempt_id=permit["attempt_id"])
        raw = sqlite3.connect(self.dbpath)                 # a separate connection sees committed rows
        self.addCleanup(raw.close)
        rows = raw.execute("SELECT event, actor FROM audit WHERE attempt=?", (permit["attempt_id"],)).fetchall()
        self.assertEqual(rows, [("offered", "controller/studio"),
                                ("refused:claim:not_assigned", "worker/linux-arm64"),
                                ("refused:status:forbidden", "worker/macbook")])

    # ---- binding to the exact permit, mode, spec and principal ----

    def test_offer_requires_a_permit_matching_the_registry(self):
        ctl = self.connect(self.controller)
        cases = {
            "registry_mismatch": [make_permit(simulated=False), make_permit(worker_spec_sha256=SPEC_LIVE),
                                  make_permit("macbook-live", simulated=True),
                                  make_permit("macbook-live", worker_spec_sha256=SPEC_FAKE),
                                  make_permit("macbook-live", kind="count")],
            "unregistered_worker": [make_permit("nobody")],
            "bad_permit": [dict(make_permit(), extra=1), {k: v for k, v in make_permit().items() if k != "arm_id"},
                           make_permit(capture_bytes=1), make_permit(receipt_max_bytes=99999),
                           make_permit(run_id=str(uuid.UUID(int=0))), make_permit(run_id="X"),
                           make_permit(attempt_id="../../etc"), make_permit(simulated=1),
                           make_permit(wall_seconds=True), make_permit(task={"version": 3, "kind": "multiply"})],
        }
        for code, permits in cases.items():
            for p in permits:
                with self.subTest(code=code, p=str(p)[:80]):
                    self.assertEqual(ctl.call(op="offer", permit=p, offer_seconds=60, lease_seconds=60),
                                     {"ok": False, "error": code})

    def test_claim_binds_permit_digest_and_principal(self):
        permit, digest = self.offer()
        a = permit["attempt_id"]
        self.assertEqual(self.connect(self.linux).call(op="claim", attempt_id=a, permit_sha256=digest)["error"],
                         "not_assigned")
        w = self.connect(self.macbook)
        self.assertEqual(w.call(op="claim", attempt_id=a, permit_sha256="0" * 64)["error"], "permit_mismatch")
        self.assertTrue(w.call(op="claim", attempt_id=a, permit_sha256=digest)["ok"])

    def test_polls_show_only_the_principals_own_registry_entries(self):
        fake, _ = self.offer(make_permit("macbook-fixture"))
        live, _ = self.offer(make_permit("macbook-live"))
        self.offer(make_permit("linux-fixture"))
        seen = {o["attempt_id"]: o["permit"] for o in self.connect(self.macbook).call(op="poll")["offered"]}
        self.assertEqual(seen, {fake["attempt_id"]: fake, live["attempt_id"]: live})
        self.assertEqual(len(self.connect(self.linux).call(op="poll")["offered"]), 1)

    def test_two_attempts_of_the_same_kind_are_independent(self):
        p1, d1, w, f1 = self.claimed(make_permit(kind="multiply"))
        p2, d2, _w2, f2 = self.claimed(make_permit(kind="multiply"))
        self.assertNotEqual(p1["attempt_id"], p2["attempt_id"])
        self.assertNotEqual(f1, f2)
        self.assertEqual(w.call(op="complete", attempt_id=p1["attempt_id"], fence=f2, permit_sha256=d1,
                                result=success(p1))["error"], "fenced")     # fences do not cross
        for p, d, f in ((p1, d1, f1), (p2, d2, f2)):
            self.assertTrue(w.call(op="complete", attempt_id=p["attempt_id"], fence=f, permit_sha256=d,
                                   result=success(p))["ok"])

    def test_single_claim_even_under_a_race(self):
        permit, digest = self.offer()
        clients = [self.connect(self.macbook) for _ in range(8)]
        barrier, results = threading.Barrier(8), []

        def go(c):
            barrier.wait()
            results.append(c.call(op="claim", attempt_id=permit["attempt_id"], permit_sha256=digest))
        threads = [threading.Thread(target=go, args=(c,)) for c in clients]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertEqual(sorted(r.get("error") for r in results if not r["ok"]), ["not_claimable"] * 7)

    # ---- receipts: exact bytes, digest integrity, evidence rules ----

    def test_success_stores_exact_bytes_and_submitter(self):
        permit, digest, w, fence = self.claimed()
        result = success(permit)
        self.assertTrue(w.call(op="complete", attempt_id=permit["attempt_id"], fence=fence, permit_sha256=digest,
                               result=result)["ok"])
        got = self.connect(self.controller).call(op="collect", attempt_id=permit["attempt_id"])
        self.assertEqual(got["receipt_b64"], result["receipt"]["b64"])
        self.assertEqual(got["submitter"], S("worker", "macbook"))
        self.assertEqual(got["result"], result)
        st = self.status(permit)
        self.assertEqual((st["state"], st["receipt_sha256"]), ("submitted", result["receipt"]["sha256"]))
        # Replay of the same completion, and a conflicting one, are both refused; the first stands.
        for again in (result, success(permit, raw=b'{"other":1}')):
            self.assertEqual(w.call(op="complete", attempt_id=permit["attempt_id"], fence=fence,
                                    permit_sha256=digest, result=again)["error"], "fenced")
        self.assertEqual(self.connect(self.controller).call(op="collect", attempt_id=permit["attempt_id"])
                         ["receipt_b64"], result["receipt"]["b64"])

    def test_tampered_or_malformed_receipts_hold_the_attempt(self):
        def other(p):
            return dict(p, arm_id="f" * 32)
        good = lambda p: receipt(p)  # noqa: E731
        cases = [
            ("invalid_receipt", lambda p: dict(success(p), receipt=dict(good(p), b64="!!!!"))),
            ("invalid_receipt", lambda p: dict(success(p), receipt=dict(good(p), b64=good(p)["b64"].rstrip("=") + " "))),
            ("invalid_receipt", lambda p: success(p, raw=b" " * (RECEIPT_MAX + 1))),
            ("receipt_digest_mismatch", lambda p: dict(success(p), receipt=dict(good(p), sha256="0" * 64))),
            ("invalid_receipt", lambda p: success(p, raw=b'{"state":"awaiting_review","state":"hold"}')),
            ("invalid_receipt", lambda p: success(p, raw=b'{"x": NaN}')),
            ("invalid_receipt", lambda p: success(p, raw=b'\xff\xfe')),
            ("invalid_receipt", lambda p: success(p, raw=json.dumps(
                {"permit": other(p), "state": "awaiting_review", "simulated": True}).encode())),
            ("invalid_receipt", lambda p: success(p, state="hold")),
            ("invalid_receipt", lambda p: success(p, simulated=False)),
            ("invalid_receipt", lambda p: success(p, fmt="claude-receipt-v1")),
            ("permit_mismatch", lambda p: dict(success(p), permit=other(p))),
            ("invalid_receipt", lambda p: dict(success(p), answer=True)),
            ("invalid_receipt", lambda p: dict(success(p), extra=1)),
        ]
        for code, build in cases:
            with self.subTest(code=code, case=cases.index((code, build))):
                permit, digest, w, fence = self.claimed()
                r = w.call(op="complete", attempt_id=permit["attempt_id"], fence=fence, permit_sha256=digest,
                           result=build(permit))
                self.assertEqual(r, {"ok": False, "error": code})
                st = self.status(permit)
                self.assertEqual((st["state"], st["hold_reason"]), ("held", code))

    def test_fake_receipt_cannot_complete_a_live_attempt(self):
        permit, digest, w, fence = self.claimed(make_permit("macbook-live"))
        fake = success(permit, simulated=True, fmt="claude-receipt-v1")
        self.assertEqual(w.call(op="complete", attempt_id=permit["attempt_id"], fence=fence, permit_sha256=digest,
                                result=fake)["error"], "invalid_receipt")
        self.assertEqual(self.status(permit)["state"], "held")

    def test_strangers_cannot_hold_or_fill_someone_elses_attempt(self):
        permit, digest, _w, fence = self.claimed()
        for leaf in (self.linux, self.macbook):           # wrong worker, and right worker with a wrong fence
            f = fence if leaf is self.linux else "0" * 32
            r = self.connect(leaf).call(op="complete", attempt_id=permit["attempt_id"], fence=f,
                                        permit_sha256=digest, result={"garbage": True})
            self.assertEqual(r["error"], "fenced")
        self.assertEqual(self.status(permit)["state"], "claimed")

    def test_provider_holds_and_evidence_rules(self):
        accepted = [hold(make_permit(), "wall_timeout", execution=EXECUTION, diagnostic="wall_timeout"),
                    hold(make_permit(), "permit_mismatch", with_receipt=False),
                    hold(make_permit(), "receipt_read_failed", with_receipt=False),
                    hold(make_permit(), "preflight_failed", diagnostic="missing_flags")]
        rejected = [hold(make_permit(), "already_reserved"),                        # pre with evidence
                    hold(make_permit(), "permit_mismatch", with_receipt=False, execution=EXECUTION),
                    hold(make_permit(), "wall_timeout", with_receipt=False),         # post without receipt
                    hold(make_permit(), "not_a_reason"),
                    hold(make_permit(), "wall_timeout", diagnostic="Bad Diag")]
        for result, ok in [(r, True) for r in accepted] + [(r, False) for r in rejected]:
            with self.subTest(reason=result["reason"], ok=ok):
                permit, digest, w, fence = self.claimed(result["permit"])
                r = w.call(op="complete", attempt_id=permit["attempt_id"], fence=fence, permit_sha256=digest,
                           result=result)
                self.assertEqual(r, {"ok": True} if ok else {"ok": False, "error": "invalid_receipt"})
                self.assertEqual(self.status(permit)["state"], "submitted" if ok else "held")

    # ---- expiry, leases and reconciliation ----

    def test_offer_expires_and_is_never_reoffered(self):
        p1, d1 = self.offer(offer_seconds=10)
        p2, d2 = self.offer(offer_seconds=10)
        self.clock.now += 11
        w = self.connect(self.macbook)
        self.assertEqual(w.call(op="claim", attempt_id=p1["attempt_id"], permit_sha256=d1)["error"], "offer_expired")
        self.assertEqual(w.call(op="poll")["offered"], [])
        self.assertEqual(w.call(op="claim", attempt_id=p2["attempt_id"], permit_sha256=d2)["error"], "not_claimable")
        for p in (p1, p2):
            st = self.status(p)
            self.assertEqual((st["state"], st["hold_reason"]), ("held", "offer_expired"))

    def test_lease_expiry_holds_and_late_completion_is_quarantined(self):
        permit, digest, w, fence = self.claimed(lease=30)
        a = permit["attempt_id"]
        self.clock.now += 10
        self.assertTrue(w.call(op="heartbeat", attempt_id=a, fence=fence)["ok"])
        self.clock.now += 31
        self.assertEqual(w.call(op="heartbeat", attempt_id=a, fence=fence)["error"], "lease_expired")
        self.assertEqual(w.call(op="poll")["offered"], [])
        self.assertEqual(w.call(op="claim", attempt_id=a, permit_sha256=digest)["error"], "not_claimable")
        for _ in range(6):                                # bounded quarantine, attempt stays held
            self.assertEqual(w.call(op="complete", attempt_id=a, fence=fence, permit_sha256=digest,
                                    result=success(permit))["error"], "not_claimed")
        st = self.status(permit)
        self.assertEqual((st["state"], st["hold_reason"], st["late_submissions"]), ("held", "lease_expired", 4))
        self.assertEqual(self.connect(self.controller).call(op="collect", attempt_id=a)["error"], "not_submitted")

    def test_closure_only_by_operator_reconciliation(self):
        permit, _d, _w, _f = self.claimed()
        a = permit["attempt_id"]
        ctl, op = self.connect(self.controller), self.connect(self.operator)
        self.assertEqual(op.call(op="reconcile", attempt_id=a, replaced_by=None)["error"], "not_held")
        self.assertTrue(ctl.call(op="expire", attempt_id=a)["ok"])
        self.assertEqual(op.call(op="reconcile", attempt_id=a, replaced_by=a)["error"], "bad_replacement")
        self.assertEqual(op.call(op="reconcile", attempt_id=a, replaced_by=secrets.token_hex(16))["error"],
                         "bad_replacement")
        other, _ = self.offer(make_permit("linux-fixture"))
        self.assertEqual(op.call(op="reconcile", attempt_id=a, replaced_by=other["attempt_id"])["error"],
                         "bad_replacement")
        new, _ = self.offer()                          # a new workflow's attempt, offered by the controller
        self.assertTrue(op.call(op="reconcile", attempt_id=a, replaced_by=new["attempt_id"])["ok"])
        self.assertEqual(self.status(permit)["replaced_by"], new["attempt_id"])
        self.assertEqual(op.call(op="reconcile", attempt_id=a, replaced_by=None)["error"], "not_held")
        events = [e for _a, e, _actor in self.ledger.audit(a) if not e.startswith("refused:")]
        self.assertEqual(events, ["offered", "claimed", "hold:expired_by_controller", "reconciled"])

    # ---- durability and restart ----

    def restart(self, history):
        """Simulate a gateway restart: drop the live server and ledger, reopen the file."""
        self.server.shutdown()
        self.server.server_close()
        self.ledger.close()
        self.ledger = Ledger(self.dbpath, self.clock)
        self.addCleanup(self.ledger.close)
        self.gateway = Gateway(self.ledger, REGISTRY, PRINCIPALS, clock=self.clock)
        with self.assertRaises(Denied):
            self.ledger.offer(make_permit(), 60, 60.0, "controller/studio")   # not ready before startup
        self.ledger.startup(history)
        self.server = self.make_server()

    def test_restart_holds_in_flight_attempts_and_preserves_late_evidence(self):
        claimed, dc, _w, fence = self.claimed()
        offered, do = self.offer()
        done, dd, w2, f2 = self.claimed()
        self.assertTrue(w2.call(op="complete", attempt_id=done["attempt_id"], fence=f2, permit_sha256=dd,
                                result=success(done))["ok"])
        history = {p["attempt_id"]: {"permit_sha256": d, "offered": True}
                   for p, d in ((claimed, dc), (offered, do), (done, dd))}
        self.restart(history)
        w = self.connect(self.macbook)
        self.assertEqual(w.call(op="poll")["offered"], [])                       # nothing re-offered
        self.assertEqual(w.call(op="claim", attempt_id=offered["attempt_id"], permit_sha256=do)["error"],
                         "not_claimable")
        self.assertEqual(w.call(op="complete", attempt_id=claimed["attempt_id"], fence=fence, permit_sha256=dc,
                                result=success(claimed))["error"], "not_claimed")  # late, ambiguous
        for p, state, reason, late in ((claimed, "held", "restart", 1), (offered, "held", "restart", 0),
                                       (done, "submitted", None, 0)):
            st = self.status(p)
            self.assertEqual((st["state"], st["hold_reason"], st["late_submissions"]), (state, reason, late))
        self.assertEqual(self.connect(self.controller).call(op="collect", attempt_id=done["attempt_id"])
                         ["receipt_b64"], success(done)["receipt"]["b64"])

    def test_startup_refuses_when_ledger_and_history_disagree(self):
        permit, digest = self.offer()
        self.ledger.close()
        stray = secrets.token_hex(16)
        for history, code in (({}, "ledger_history_mismatch"),
                              ({permit["attempt_id"]: {"permit_sha256": "0" * 64, "offered": True}},
                               "ledger_history_mismatch"),
                              ({permit["attempt_id"]: {"permit_sha256": digest, "offered": True},
                                stray: {"permit_sha256": "1" * 64, "offered": True}}, "ledger_missing_attempts")):
            with self.subTest(code=code, n=len(history)):
                ledger = Ledger(self.dbpath, self.clock)
                with self.assertRaises(StartupRefused) as cm:
                    ledger.startup(history)
                self.assertEqual(str(cm.exception), code)
                with self.assertRaises(Denied):
                    ledger.poll({"macbook-fixture"}, "worker/macbook")
                ledger.close()
        ledger = Ledger(self.dbpath, self.clock)       # nothing was changed by the refused startups
        self.addCleanup(ledger.close)
        ledger.startup({permit["attempt_id"]: {"permit_sha256": digest, "offered": True}})
        self.assertEqual(ledger.status(permit["attempt_id"])["state"], "held")

    def test_unreadable_or_foreign_ledger_files_refuse_to_open(self):
        junk = Path(self.dbdir.name) / "junk.db"
        junk.write_bytes(b"not a database" * 100)
        foreign = Path(self.dbdir.name) / "foreign.db"
        con = sqlite3.connect(foreign)
        con.execute("CREATE TABLE attempt(x)")
        con.commit()
        con.close()
        for path, code in ((junk, "ledger_unreadable"), (foreign, "ledger_schema_mismatch")):
            with self.subTest(code):
                with self.assertRaises(StartupRefused) as cm:
                    Ledger(path, self.clock)
                self.assertEqual(str(cm.exception), code)


class PrincipalUnit(unittest.TestCase):
    def test_mapping_fails_closed(self):
        ok = {"subjectAltName": (("URI", "spiffe://santa.test/worker/macbook"),)}
        self.assertEqual(principal_of(ok), ("worker", "macbook"))
        for bad in (None, {}, {"subjectAltName": ()},
                    {"subjectAltName": (("URI", "spiffe://santa.test/admin/x"),)},
                    {"subjectAltName": (("URI", "spiffe://santa.test/worker/Mac"),)},
                    {"subjectAltName": (("URI", "spiffe://santa.test/worker/macbook/extra"),)},
                    {"subjectAltName": (("URI", "spiffe://santa.test/worker/macbook"), ("DNS", "x"))}):
            with self.subTest(bad):
                with self.assertRaises(Denied):
                    principal_of(bad)


if __name__ == "__main__":
    unittest.main()
