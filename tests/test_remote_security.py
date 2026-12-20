"""ORCH-006 negative checks against the reference gateway and a disposable PKI.

What these tests DEMONSTRATE: the TLS/X.509 behaviour of the system OpenSSL via
Python's ssl module, and the authorization and attempt-fencing rules of the
reference gateway in remote_security/gateway.py, all on 127.0.0.1 with
throwaway certificates. What they do NOT demonstrate: Temporal frontend mTLS,
a Temporal Authorizer/ClaimMapper, a VPN or tunnel, or any real host. Those
are planned integration checks in docs/remote-worker-security.md.
"""
import hashlib
import json
from pathlib import Path
import ssl
import tempfile
import threading
import unittest

from remote_security import pki
from remote_security.gateway import (
    Client, Denied, Gateway, Ledger, Server, client_context, principal_of, server_context,
)

PAST = ("20200101000000Z", "20200102000000Z")
FUTURE = ("20990101000000Z", "20990102000000Z")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@unittest.skipUnless(pki.available(), "system openssl CLI required")
class RemoteSecurityHarness(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.ca = ca = pki.TestCA(d, "santa-root")
        cls.rogue = rogue = pki.TestCA(d, "rogue-root")
        S = pki.spiffe
        cls.server_leaf = ca.issue("controller", dns=["controller.santa.test"], eku="serverAuth")
        cls.impostor_server = ca.issue("impostor", dns=["other.santa.test"], eku="serverAuth")
        cls.operator = ca.issue("operator", uris=[S("operator", "nick")])
        cls.controller = ca.issue("controller-act", uris=[S("controller", "studio")])
        cls.macbook = ca.issue("macbook", uris=[S("worker", "macbook")])
        cls.linux = ca.issue("linux", uris=[S("worker", "linux-arm64")])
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
        self.gateway = Gateway(Ledger(self.clock))
        self.addCleanup(self.gateway.ledger.db.close)
        self.server = Server(self.server_ctx(), self.gateway)
        self.port = self.server.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.clients = []
        self.addCleanup(lambda: [c.close() for c in self.clients])

    def server_ctx(self, crl=None, leaf=None):
        leaf = leaf or self.server_leaf
        return server_context(self.ca.cert, crl or self.crl, leaf.cert, leaf.key)

    def connect(self, leaf=None, *, ca=None, minimum=ssl.TLSVersion.TLSv1_3, server_name=None):
        ctx = client_context(ca or self.ca.cert, leaf.cert if leaf else None, leaf.key if leaf else None,
                             minimum=minimum)
        client = Client(self.port, ctx, **({"server_name": server_name} if server_name else {}))
        self.clients.append(client)
        return client

    def refused(self, leaf=None, **kw):
        """The handshake (or the first exchange, for TLS 1.3 client auth) must fail."""
        with self.assertRaises((ssl.SSLError, ConnectionError, OSError)):
            self.connect(leaf, **kw).call(op="whoami")
        self.server.shutdown()  # join the handler so its event is recorded
        self.server.server_close()
        return [e for e in self.gateway.events if e[0] == "handshake_refused"]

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
                self.assertEqual(self.connect(leaf).call(op="whoami"),
                                 {"ok": False, "error": "identity_rejected"})

    # ---- authorization (demonstrated on the reference gateway) ----

    def test_worker_cannot_signal_offer_reconcile_or_read_status(self):
        w = self.connect(self.macbook)
        for req in (dict(op="signal", workflow="codex-readonly-v2", decision="approve"),
                    dict(op="offer", attempt="a1", worker="macbook", lease_seconds=60),
                    dict(op="reconcile", attempt="a1", new_attempt="a2"),
                    dict(op="expire", attempt="a1"), dict(op="status", attempt="a1")):
            with self.subTest(req["op"]):
                self.assertEqual(w.call(**req), {"ok": False, "error": "forbidden"})
        self.assertEqual(self.gateway.signals, [])

    def test_worker_cannot_poll_another_workers_queue(self):
        self.connect(self.controller).call(op="offer", attempt="a1", worker="linux-arm64", lease_seconds=60)
        w = self.connect(self.macbook)
        self.assertEqual(w.call(op="poll", queue="worker/linux-arm64"), {"ok": False, "error": "forbidden"})
        self.assertEqual(w.call(op="poll", queue="worker/macbook"), {"ok": True, "offered": []})
        self.assertEqual(w.call(op="claim", attempt="a1"), {"ok": False, "error": "not_assigned"})

    def test_operator_and_controller_have_disjoint_powers(self):
        op, ctl = self.connect(self.operator), self.connect(self.controller)
        self.assertEqual(ctl.call(op="signal", workflow="w1", decision="approve")["error"], "forbidden")
        self.assertEqual(op.call(op="offer", attempt="a1", worker="macbook", lease_seconds=60)["error"],
                         "forbidden")
        self.assertEqual(op.call(op="claim", attempt="a1")["error"], "forbidden")
        self.assertTrue(op.call(op="signal", workflow="w1", decision="approve")["ok"])
        self.assertEqual(self.gateway.signals, [("operator/nick", "w1", "approve")])

    def test_requests_are_strict_data(self):
        w = self.connect(self.macbook)
        for raw, code in ((b'{"op":"whoami","op":"whoami"}\n', "bad_request"),
                          (b'{"op":"whoami","extra":1}\n', "bad_request"),
                          (b'{"op":"shell","cmd":"id"}\n', "unknown_op"),
                          (b'[' * 5000 + b'\n', "bad_request"),
                          (b'{"op":"poll","queue":["worker/macbook"]}\n', "forbidden")):
            with self.subTest(raw[:20]):
                self.assertEqual(w.send_raw(raw), {"ok": False, "error": code})
        self.assertEqual(w.send_raw(b"x" * 20000 + b"\n"), {"ok": False, "error": "too_large"})

    def test_revocation_reaches_live_connections(self):
        w = self.connect(self.linux)
        self.assertTrue(w.call(op="whoami")["ok"])
        self.ca.revoke(self.linux)
        crl2 = self.ca.crl(self.d / "after-linux.crl")
        self.server.reload(self.server_ctx(crl=crl2), denied_serials=[self.linux.serial])
        self.assertEqual(w.call(op="whoami"), {"ok": False, "error": "revoked"})  # existing session
        self.assertIn("certificate revoked", str(self.refused(self.linux)))       # new session

    # ---- cross-host attempt ownership (demonstrated on the reference ledger) ----

    def offer(self, attempt="a1", worker="macbook", lease=60):
        self.assertTrue(self.connect(self.controller).call(
            op="offer", attempt=attempt, worker=worker, lease_seconds=lease)["ok"])

    def test_single_claim_even_under_a_race(self):
        self.offer()
        clients = [self.connect(self.macbook) for _ in range(8)]
        barrier, results = threading.Barrier(8), []
        def go(c):
            barrier.wait()
            results.append(c.call(op="claim", attempt="a1"))
        threads = [threading.Thread(target=go, args=(c,)) for c in clients]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertEqual(sorted(r.get("error") for r in results if not r["ok"]), ["not_claimable"] * 7)

    def test_stale_fence_and_foreign_receipt_rejected(self):
        self.offer()
        w = self.connect(self.macbook)
        fence = w.call(op="claim", attempt="a1")["fence"]
        receipt = json.dumps({"answer": 42})
        sha = hashlib.sha256(receipt.encode()).hexdigest()
        self.assertEqual(w.call(op="complete", attempt="a1", fence="0" * 32, receipt=receipt,
                                receipt_sha256=sha)["error"], "fenced")
        self.assertEqual(self.connect(self.linux).call(op="complete", attempt="a1", fence=fence,
                                                       receipt=receipt, receipt_sha256=sha)["error"], "fenced")
        self.assertTrue(w.call(op="complete", attempt="a1", fence=fence, receipt=receipt, receipt_sha256=sha)["ok"])
        self.assertEqual(w.call(op="complete", attempt="a1", fence=fence, receipt=receipt,
                                receipt_sha256=sha)["error"], "fenced")  # no second submission
        st = self.connect(self.operator).call(op="status", attempt="a1")
        self.assertEqual((st["state"], st["receipt_sha256"]), ("submitted", sha))

    def test_receipt_digest_mismatch_holds(self):
        self.offer()
        w = self.connect(self.macbook)
        fence = w.call(op="claim", attempt="a1")["fence"]
        self.assertEqual(w.call(op="complete", attempt="a1", fence=fence, receipt="{}",
                                receipt_sha256="0" * 64)["error"], "receipt_mismatch")
        self.assertEqual(self.connect(self.operator).call(op="status", attempt="a1")["state"], "held")

    def test_lease_expiry_holds_and_is_never_reoffered(self):
        self.offer(lease=30)
        w = self.connect(self.macbook)
        fence = w.call(op="claim", attempt="a1")["fence"]
        self.clock.now += 10
        self.assertTrue(w.call(op="heartbeat", attempt="a1", fence=fence)["ok"])
        self.clock.now += 31
        self.assertEqual(w.call(op="heartbeat", attempt="a1", fence=fence)["error"], "lease_expired")
        self.assertEqual(w.call(op="poll", queue="worker/macbook")["offered"], [])
        self.assertEqual(w.call(op="claim", attempt="a1")["error"], "not_claimable")
        late = json.dumps({"answer": 42})
        self.assertEqual(w.call(op="complete", attempt="a1", fence=fence, receipt=late,
                                receipt_sha256=hashlib.sha256(late.encode()).hexdigest())["error"], "fenced")
        self.assertEqual(self.connect(self.operator).call(op="status", attempt="a1")["state"], "held")

    def test_replacement_only_by_operator_reconciliation_under_new_id(self):
        self.offer()
        ctl, op, w = self.connect(self.controller), self.connect(self.operator), self.connect(self.macbook)
        w.call(op="claim", attempt="a1")
        self.assertEqual(op.call(op="reconcile", attempt="a1", new_attempt="a2")["error"], "not_held")
        self.assertTrue(ctl.call(op="expire", attempt="a1")["ok"])
        self.assertEqual(op.call(op="reconcile", attempt="a1", new_attempt="a1")["error"], "attempt_exists")
        self.assertTrue(op.call(op="reconcile", attempt="a1", new_attempt="a2")["ok"])
        self.assertEqual(w.call(op="poll", queue="worker/macbook")["offered"], ["a2"])
        self.assertEqual(op.call(op="status", attempt="a1")["replaced_by"], "a2")
        self.assertEqual(op.call(op="reconcile", attempt="a1", new_attempt="a3")["error"], "not_held")
        events = [e for _a, e, _actor in self.gateway.ledger.audit("a1")]
        self.assertEqual(events, ["offered", "claimed", "expired_hold", "reconciled"])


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
