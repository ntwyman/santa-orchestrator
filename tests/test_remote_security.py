"""ORCH-006 negative checks against the reference gateway and a disposable PKI.

What these tests DEMONSTRATE: the TLS/X.509 behaviour of the system OpenSSL via
Python's ssl module, and the authorization, binding, attempt-fencing and
durable-ledger rules of the reference gateway in remote_security/gateway.py,
all on 127.0.0.1 with throwaway certificates and a temporary SQLite file.
Permits and receipts are built and checked with the frozen ORCH-004 R1
contract (temporal_spike/task_contract.py at a574e06) and a test-only
registry extension. What they do NOT demonstrate: Temporal frontend mTLS, a
Temporal Authorizer or ClaimMapper, SSH, a VPN or tunnel, real Temporal
history, or any real host. Those are planned checks in
docs/remote-worker-security.md.
"""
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
    MAX_REQUESTS, SESSION_SECONDS, Client, Denied, Gateway, Ledger, Server, StartupRefused,
    canonical, client_context, principal_of, server_context,
)
from temporal_spike import task_contract as contract

PAST = ("20200101000000Z", "20200102000000Z")
FUTURE = ("20990101000000Z", "20990102000000Z")
S = pki.spiffe
LOCAL = contract.LOCAL
# Test-only registry extension: two more fixture specs with distinct digests.
REGISTRY = dict(contract.REGISTRY, **{
    "macbook-alt-v3": contract.WorkerSpec("d" * 64, frozenset({"multiply"}), frozenset(),
                                          contract.verify_fixture),
    "linux-fixture-v3": contract.WorkerSpec("e" * 64, frozenset({"multiply", "count"}), frozenset(),
                                            contract.verify_fixture),
})
OWNERS = {LOCAL: S("worker", "macbook"), "macbook-alt-v3": S("worker", "macbook"),
          "linux-fixture-v3": S("worker", "linux-arm64")}
PRINCIPALS = frozenset({"operator/nick", "controller/studio", "worker/macbook", "worker/linux-arm64"})
STDOUT = b"42\n"
EXECUTION = {"elapsed_seconds": 0.1, "returncode": 0, "direct_child_reaped": True,
             "process_tree_proven_stopped": False,
             "streams": {"stdout": {"bytes": len(STDOUT), "sha256": hashlib.sha256(STDOUT).hexdigest()},
                         "stderr": {"bytes": 0, "sha256": hashlib.sha256(b"").hexdigest()}}}
HELD_EXECUTION = dict(EXECUTION, returncode=None, direct_child_reaped=True)


class Clock:
    def __init__(self):
        self.now = time.time()

    def __call__(self):
        return self.now


def new_attempt():
    return str(uuid.uuid4())


def make_permit(worker=LOCAL, kind="multiply", **changes):
    p = contract.permit(contract.task(kind), str(uuid.uuid4()), secrets.token_hex(16), new_attempt(),
                        worker, REGISTRY)
    p.update(changes)
    return p


def wire(body):
    """The exact canonical receipt bytes the contract defines, as sent in the frame."""
    return contract.receipt_bytes(body).decode("ascii")


def success_body(permit, **changes):
    body = dict(permit=permit, state="awaiting_review", answer=42, execution=EXECUTION,
                evidence={"simulated": True})
    body.update(changes)
    return body


def hold_body(permit, reason, *, evidence=True, execution=None, provider_reason=None):
    body = dict(contract.hold(permit, reason), provider_reason=provider_reason)
    body.pop("receipt_sha256")
    if evidence:
        body.update(evidence={"simulated": True}, execution=execution)
    return body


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
        self.gateway = Gateway(self.ledger, REGISTRY, OWNERS, PRINCIPALS, clock=self.clock)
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
        r = w.call(op="claim", attempt=permit["attempt"], permit_sha256=digest)
        self.assertTrue(r["ok"], r)
        return permit, digest, w, r["fence"]

    def complete(self, w, permit, digest, fence, receipt):
        return w.call(op="complete", attempt=permit["attempt"], fence=fence, permit_sha256=digest,
                      receipt=receipt)

    def status(self, permit):
        return self.session(self.operator).call(op="status", attempt=permit["attempt"])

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
        w, a = self.connect(self.macbook), new_attempt()
        for req in (dict(op="offer", permit=make_permit(), offer_seconds=60, lease_seconds=60),
                    dict(op="expire", attempt=a), dict(op="collect", attempt=a),
                    dict(op="reconcile", attempt=a, replaced_by=None), dict(op="status", attempt=a)):
            with self.subTest(req["op"]):
                self.assertEqual(w.call(**req), {"ok": False, "error": "forbidden"})

    def test_operator_and_controller_have_disjoint_powers(self):
        op, ctl = self.connect(self.operator), self.connect(self.controller)
        a = new_attempt()
        self.assertEqual(op.call(op="offer", permit=make_permit(), offer_seconds=60, lease_seconds=60)["error"],
                         "forbidden")
        self.assertEqual(op.call(op="claim", attempt=a, permit_sha256="0" * 64)["error"], "forbidden")
        self.assertEqual(ctl.call(op="reconcile", attempt=a, replaced_by=None)["error"], "forbidden")
        self.assertEqual(ctl.call(op="claim", attempt=a, permit_sha256="0" * 64)["error"], "forbidden")

    def test_refusals_are_audited_and_survive_the_refusal(self):
        permit, digest = self.offer()
        r = self.connect(self.linux).call(op="claim", attempt=permit["attempt"], permit_sha256=digest)
        self.assertEqual(r["error"], "not_assigned")
        self.connect(self.macbook).call(op="status", attempt=permit["attempt"])
        raw = sqlite3.connect(self.dbpath)                 # a separate connection sees committed rows
        self.addCleanup(raw.close)
        rows = raw.execute("SELECT event, actor FROM audit WHERE attempt=?", (permit["attempt"],)).fetchall()
        self.assertEqual(rows, [("offered", "controller/studio"),
                                ("refused:claim:not_assigned", "worker/linux-arm64"),
                                ("refused:status:forbidden", "worker/macbook")])

    # ---- binding to the frozen contract's permit, mode, spec and principal ----

    def test_offer_requires_the_permit_the_contract_rederives(self):
        ctl = self.connect(self.controller)
        no_arm = {k: v for k, v in make_permit().items() if k != "arm_id"}
        cases = {
            "registry_mismatch": [make_permit(simulated=False), make_permit(worker_spec_sha256="d" * 64),
                                  make_permit("macbook-alt-v3", worker_spec_sha256=REGISTRY[LOCAL].spec_sha256),
                                  make_permit(wall_seconds=61), make_permit(capture_bytes=1),
                                  dict(make_permit(), extra=1)],
            "unregistered_worker": [dict(make_permit(), worker="claude-live-v3")],
            "bad_permit": [no_arm, make_permit(run_id=str(uuid.UUID(int=0))), make_permit(run_id="X"),
                           make_permit(attempt="../../etc"), make_permit(attempt=str(uuid.uuid1())),
                           make_permit(attempt=secrets.token_hex(16)),
                           make_permit(task={"version": 3, "kind": "multiply"}),
                           make_permit("macbook-alt-v3", task=contract.task("count"))],
        }
        for code, permits in cases.items():
            for p in permits:
                with self.subTest(code=code, p=str(p)[:80]):
                    self.assertEqual(ctl.call(op="offer", permit=p, offer_seconds=60, lease_seconds=60),
                                     {"ok": False, "error": code})

    def test_registered_worker_without_an_allowlisted_owner_cannot_be_offered(self):
        self.gateway.owners = dict(OWNERS, **{"linux-fixture-v3": S("worker", "stranger")})
        r = self.session(self.controller).call(op="offer", permit=make_permit("linux-fixture-v3"),
                                               offer_seconds=60, lease_seconds=60)
        self.assertEqual(r, {"ok": False, "error": "unknown_principal"})

    def test_claim_binds_permit_digest_and_principal(self):
        permit, digest = self.offer()
        a = permit["attempt"]
        self.assertEqual(self.connect(self.linux).call(op="claim", attempt=a, permit_sha256=digest)["error"],
                         "not_assigned")
        w = self.connect(self.macbook)
        self.assertEqual(w.call(op="claim", attempt=a, permit_sha256="0" * 64)["error"], "permit_mismatch")
        self.assertTrue(w.call(op="claim", attempt=a, permit_sha256=digest)["ok"])

    def test_polls_show_only_the_principals_own_registry_entries(self):
        one, _ = self.offer(make_permit(LOCAL))
        two, _ = self.offer(make_permit("macbook-alt-v3"))
        self.offer(make_permit("linux-fixture-v3"))
        seen = {o["attempt"]: o["permit"] for o in self.connect(self.macbook).call(op="poll")["offered"]}
        self.assertEqual(seen, {one["attempt"]: one, two["attempt"]: two})
        self.assertEqual(len(self.connect(self.linux).call(op="poll")["offered"]), 1)

    def test_two_attempts_of_the_same_kind_are_independent(self):
        p1, d1, w, f1 = self.claimed(make_permit(kind="multiply"))
        p2, d2, _w2, f2 = self.claimed(make_permit(kind="multiply"))
        self.assertNotEqual(p1["attempt"], p2["attempt"])
        self.assertNotEqual(f1, f2)
        self.assertEqual(self.complete(w, p1, d1, f2, wire(success_body(p1)))["error"], "fenced")
        for p, d, f in ((p1, d1, f1), (p2, d2, f2)):
            self.assertTrue(self.complete(w, p, d, f, wire(success_body(p)))["ok"])

    def test_single_claim_even_under_a_race(self):
        permit, digest = self.offer()
        clients = [self.connect(self.macbook) for _ in range(8)]
        barrier, results = threading.Barrier(8), []

        def go(c):
            barrier.wait()
            results.append(c.call(op="claim", attempt=permit["attempt"], permit_sha256=digest))
        threads = [threading.Thread(target=go, args=(c,)) for c in clients]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertEqual(sorted(r.get("error") for r in results if not r["ok"]), ["not_claimable"] * 7)

    # ---- receipts: exact canonical bytes, contract validation, evidence rules ----

    def test_success_stores_exact_bytes_digest_and_submitter(self):
        permit, digest, w, fence = self.claimed()
        receipt = wire(success_body(permit))
        self.assertTrue(self.complete(w, permit, digest, fence, receipt)["ok"])
        got = self.connect(self.controller).call(op="collect", attempt=permit["attempt"])
        self.assertEqual(got, {"ok": True, "receipt": receipt, "submitter": S("worker", "macbook"),
                               "receipt_sha256": hashlib.sha256(receipt.encode()).hexdigest()})
        decoded = contract.decode_receipt(got["receipt"].encode())
        self.assertIs(contract.validate(decoded, permit, REGISTRY), decoded)   # controller re-validates
        # Replay of the same completion, and a conflicting one, are both refused; the first stands.
        for again in (receipt, wire(success_body(permit, execution=dict(EXECUTION, elapsed_seconds=0.2)))):
            self.assertEqual(self.complete(w, permit, digest, fence, again)["error"], "fenced")
        self.assertEqual(self.connect(self.controller).call(op="collect", attempt=permit["attempt"])["receipt"],
                         receipt)

    def test_tampered_or_malformed_receipts_hold_the_attempt(self):
        def other(p):
            return dict(p, arm_id="f" * 32)
        cases = [
            lambda p: json.dumps(success_body(p), indent=2),                 # not canonical
            lambda p: wire(success_body(p)).replace('"answer":42', '"answer":42,"answer":42'),
            lambda p: contract.canonical(success_body(p, padding="x" * 8192)).decode(),   # oversize
            lambda p: wire(success_body(p))[:-1],                            # truncated
            lambda p: wire(success_body(p)) + " ",                           # trailing byte
            lambda p: wire(success_body(p)).replace('"answer":42', '"answer":NaN'),
            lambda p: wire(success_body(p)).replace("awaiting_review", "awaiting_reviéw"),
            lambda p: wire(success_body(other(p))),                          # permit mismatch inside
            lambda p: wire(success_body(p, answer=41)),
            lambda p: wire(success_body(p, answer=True)),
            lambda p: wire(success_body(p, evidence={"simulated": False})),  # fake/live interchange
            lambda p: wire(success_body(p, execution=dict(EXECUTION, streams=dict(
                EXECUTION["streams"], stdout={"bytes": 3, "sha256": "0" * 64})))),
            lambda p: wire(dict(success_body(p), extra=1)),
            lambda p: wire(hold_body(p, "provider_hold", provider_reason="x")),   # fixture has no reasons
            lambda p: wire(dict(hold_body(p, "cancelled"), reason="not_a_reason")),
            lambda p: 42,
        ]
        for n, build in enumerate(cases):
            with self.subTest(case=n):
                permit, digest, w, fence = self.claimed()
                self.assertEqual(self.complete(w, permit, digest, fence, build(permit)),
                                 {"ok": False, "error": "invalid_receipt"})
                st = self.status(permit)
                self.assertEqual((st["state"], st["hold_reason"]), ("held", "invalid_receipt"))

    def test_strangers_cannot_hold_or_fill_someone_elses_attempt(self):
        permit, digest, _w, fence = self.claimed()
        for leaf in (self.linux, self.macbook):           # wrong worker, and right worker with a wrong fence
            f = fence if leaf is self.linux else "0" * 32
            r = self.complete(self.connect(leaf), permit, digest, f, "garbage")
            self.assertEqual(r["error"], "fenced")
        self.assertEqual(self.status(permit)["state"], "claimed")

    def test_worker_holds_with_and_without_evidence(self):
        accepted = [lambda p: hold_body(p, "wall_timeout", execution=HELD_EXECUTION),
                    lambda p: hold_body(p, "cancelled"),
                    lambda p: hold_body(p, "permit_mismatch", evidence=False),   # receiptless
                    lambda p: hold_body(p, "storage_failure", evidence=False)]
        rejected = [lambda p: dict(hold_body(p, "permit_mismatch", evidence=False), execution=HELD_EXECUTION),
                    lambda p: hold_body(p, "wall_timeout", execution=dict(HELD_EXECUTION, process_tree_proven_stopped=True)),
                    lambda p: dict(hold_body(p, "wall_timeout"), evidence=None, execution=HELD_EXECUTION)]
        for build, ok in [(b, True) for b in accepted] + [(b, False) for b in rejected]:
            with self.subTest(ok=ok, n=(accepted + rejected).index(build)):
                permit, digest, w, fence = self.claimed()
                r = self.complete(w, permit, digest, fence, wire(build(permit)))
                self.assertEqual(r, {"ok": True} if ok else {"ok": False, "error": "invalid_receipt"})
                self.assertEqual(self.status(permit)["state"], "submitted" if ok else "held")

    # ---- expiry, leases and reconciliation ----

    def test_offer_expires_and_is_never_reoffered(self):
        p1, d1 = self.offer(offer_seconds=10)
        p2, d2 = self.offer(offer_seconds=10)
        self.clock.now += 11
        w = self.connect(self.macbook)
        self.assertEqual(w.call(op="claim", attempt=p1["attempt"], permit_sha256=d1)["error"], "offer_expired")
        self.assertEqual(w.call(op="poll")["offered"], [])
        self.assertEqual(w.call(op="claim", attempt=p2["attempt"], permit_sha256=d2)["error"], "not_claimable")
        for p in (p1, p2):
            st = self.status(p)
            self.assertEqual((st["state"], st["hold_reason"]), ("held", "offer_expired"))

    def test_lease_expiry_holds_and_late_completion_is_quarantined(self):
        permit, digest, w, fence = self.claimed(lease=30)
        a = permit["attempt"]
        self.clock.now += 10
        self.assertTrue(w.call(op="heartbeat", attempt=a, fence=fence)["ok"])
        self.clock.now += 31
        self.assertEqual(w.call(op="heartbeat", attempt=a, fence=fence)["error"], "lease_expired")
        self.assertEqual(w.call(op="poll")["offered"], [])
        self.assertEqual(w.call(op="claim", attempt=a, permit_sha256=digest)["error"], "not_claimable")
        for _ in range(6):                                # bounded quarantine, attempt stays held
            self.assertEqual(self.complete(w, permit, digest, fence, wire(success_body(permit)))["error"],
                             "not_claimed")
        st = self.status(permit)
        self.assertEqual((st["state"], st["hold_reason"], st["late_submissions"]), ("held", "lease_expired", 4))
        self.assertEqual(self.connect(self.controller).call(op="collect", attempt=a)["error"], "not_submitted")

    def test_closure_only_by_operator_reconciliation(self):
        permit, _d, _w, _f = self.claimed()
        a = permit["attempt"]
        ctl, op = self.connect(self.controller), self.connect(self.operator)
        self.assertEqual(op.call(op="reconcile", attempt=a, replaced_by=None)["error"], "not_held")
        self.assertTrue(ctl.call(op="expire", attempt=a)["ok"])
        self.assertEqual(op.call(op="reconcile", attempt=a, replaced_by=a)["error"], "bad_replacement")
        self.assertEqual(op.call(op="reconcile", attempt=a, replaced_by=new_attempt())["error"], "bad_replacement")
        other, _ = self.offer(make_permit("linux-fixture-v3"))
        self.assertEqual(op.call(op="reconcile", attempt=a, replaced_by=other["attempt"])["error"],
                         "bad_replacement")
        new, _ = self.offer()                          # a new workflow's attempt, offered by the controller
        self.assertTrue(op.call(op="reconcile", attempt=a, replaced_by=new["attempt"])["ok"])
        self.assertEqual(self.status(permit)["replaced_by"], new["attempt"])
        self.assertEqual(op.call(op="reconcile", attempt=a, replaced_by=None)["error"], "not_held")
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
        self.gateway = Gateway(self.ledger, REGISTRY, OWNERS, PRINCIPALS, clock=self.clock)
        self.sessions = {}
        with self.assertRaises(Denied):
            self.ledger.offer(make_permit(), 60, 60.0, "controller/studio")   # not ready before startup
        self.ledger.startup(history)
        self.server = self.make_server()

    def test_restart_holds_in_flight_attempts_and_preserves_late_evidence(self):
        claimed, dc, _w, fence = self.claimed()
        offered, do = self.offer()
        done, dd, w2, f2 = self.claimed()
        receipt = wire(success_body(done))
        self.assertTrue(self.complete(w2, done, dd, f2, receipt)["ok"])
        history = {p["attempt"]: {"permit_sha256": d, "offered": True}
                   for p, d in ((claimed, dc), (offered, do), (done, dd))}
        self.restart(history)
        w = self.connect(self.macbook)
        self.assertEqual(w.call(op="poll")["offered"], [])                       # nothing re-offered
        self.assertEqual(w.call(op="claim", attempt=offered["attempt"], permit_sha256=do)["error"],
                         "not_claimable")
        self.assertEqual(self.complete(w, claimed, dc, fence, wire(success_body(claimed)))["error"],
                         "not_claimed")                                          # late, ambiguous
        for p, state, reason, late in ((claimed, "held", "restart", 1), (offered, "held", "restart", 0),
                                       (done, "submitted", None, 0)):
            st = self.status(p)
            self.assertEqual((st["state"], st["hold_reason"], st["late_submissions"]), (state, reason, late))
        self.assertEqual(self.connect(self.controller).call(op="collect", attempt=done["attempt"])["receipt"],
                         receipt)

    def test_startup_refuses_when_ledger_and_history_disagree(self):
        permit, digest = self.offer()
        self.ledger.close()
        stray = new_attempt()
        for history, code in (({}, "ledger_history_mismatch"),
                              ({permit["attempt"]: {"permit_sha256": "0" * 64, "offered": True}},
                               "ledger_history_mismatch"),
                              ({permit["attempt"]: {"permit_sha256": digest, "offered": True},
                                stray: {"permit_sha256": "1" * 64, "offered": True}}, "ledger_missing_attempts")):
            with self.subTest(code=code, n=len(history)):
                ledger = Ledger(self.dbpath, self.clock)
                with self.assertRaises(StartupRefused) as cm:
                    ledger.startup(history)
                self.assertEqual(str(cm.exception), code)
                with self.assertRaises(Denied):
                    ledger.poll({LOCAL}, "worker/macbook")
                ledger.close()
        ledger = Ledger(self.dbpath, self.clock)       # nothing was changed by the refused startups
        self.addCleanup(ledger.close)
        ledger.startup({permit["attempt"]: {"permit_sha256": digest, "offered": True}})
        self.assertEqual(ledger.status(permit["attempt"])["state"], "held")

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
