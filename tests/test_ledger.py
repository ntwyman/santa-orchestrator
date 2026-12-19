import concurrent.futures
import tempfile
import threading
import unittest
from pathlib import Path
from orchestrator.ledger import Ledger, LedgerError
from examples.demo import spec, result

class Clock:
    def __init__(self): self.now=1000.0
    def __call__(self): return self.now
    def advance(self,n): self.now+=n

class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"test.db"
        self.clock=Clock()
        self.l=Ledger(self.path,self.clock)
        self.l.register_worker("a","provider-a",["solver","review"])
        self.l.register_worker("b","provider-b",["solver","review"])
        self.l.register_worker("c","provider-a",["math"])
        self.l.open_session("s",duration_seconds=1000,max_attempts=2,max_cpu_seconds=20,actor="Nick")
    def tearDown(self):
        self.l.close()
        self.tmp.cleanup()
    def task(self,id="x",deps=(),priority=0):
        t=spec(id,"solver",deps)
        t["priority"]=priority
        self.l.propose(t,"director")
        self.l.approve(id,"s","Nick")
        return t
    def state(self,id="x"):
        return next(t for t in self.l.snapshot()["tasks"] if t["id"]==id)
    def test_proposal_idempotent_and_immutable(self):
        t=spec("x","solver")
        self.l.propose(t,"director")
        self.l.propose(t,"director")
        self.assertEqual(sum(e["kind"]=="proposed" for e in self.l.events()),1)
        t["objective"]="changed"
        with self.assertRaises(LedgerError): self.l.propose(t,"director")
    def test_invalid_spec(self):
        t=spec("x","solver"); t["cpu_seconds"]=True
        with self.assertRaises(LedgerError): self.l.propose(t,"director")
    def test_missing_dependency_and_self(self):
        for d in (["missing"],["x"]):
            with self.assertRaises(LedgerError): self.l.propose(spec("x","solver",d),"director")
    def test_no_approval_no_claim(self):
        self.l.propose(spec("x","solver"),"director")
        self.assertIsNone(self.l.claim("a"))
    def test_different_capability(self):
        self.task()
        self.assertIsNone(self.l.claim("c"))
    def test_priority(self):
        self.task("x"); self.task("y",priority=5)
        self.assertEqual(self.l.claim("a")["task"]["id"],"y")
    def test_one_running_per_worker(self):
        self.task("x"); self.task("y")
        self.l.claim("a")
        with self.assertRaises(LedgerError): self.l.claim("a")
    def test_atomic_concurrent_claim(self):
        self.task()
        barrier=threading.Barrier(2)
        def worker(w):
            with Ledger(self.path,self.clock) as other:
                barrier.wait()
                return other.claim(w)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            a,b=executor.map(worker,["a","b"])
        self.assertEqual(sum(v is not None for v in [a,b]),1)
        self.assertEqual(self.l.snapshot()["sessions"][0]["attempts"],1)
    def test_review_independence_and_dependencies(self):
        self.task("x");self.task("y",["x"])
        a=self.l.claim("a")
        self.assertIsNone(self.l.claim("b"))
        self.l.submit("x","a",a["token"],result())
        self.assertIsNone(self.l.claim("b"))
        with self.assertRaises(LedgerError):
            self.l.review("x","a",decision="accept",evidence="e",reason="self")
        with self.assertRaises(LedgerError):
            self.l.review("x","c",decision="accept",evidence="e",reason="not qualified")
        self.l.review("x","b",decision="accept",evidence="e",reason="checked")
        self.assertEqual(self.l.claim("b")["task"]["id"],"y")
    def test_reject_does_not_unlock(self):
        self.task("x");self.task("y",["x"])
        a=self.l.claim("a"); self.l.submit("x","a",a["token"],result())
        self.l.review("x","b",decision="reject",evidence="e",reason="invalid")
        self.assertIsNone(self.l.claim("a"))
    def test_restart_persists_lease(self):
        self.task()
        a=self.l.claim("a")
        with Ledger(self.path,self.clock) as other:
            self.assertEqual(other.submit("x","a",a["token"],result()),"review")
        self.assertEqual(self.state()["state"],"review")
    def test_expired_lease_quarantined_no_retry(self):
        self.task(); a=self.l.claim("a",5)
        self.clock.advance(5)
        self.l.sweep()
        self.assertEqual(self.state()["state"],"hold")
        with self.assertRaises(LedgerError): self.l.submit("x","a",a["token"],result())
        with self.assertRaises(LedgerError): self.l.claim("a")
        self.assertIsNone(self.l.claim("b"))
    def test_heartbeat_cannot_extend_wall_deadline(self):
        self.task(); a=self.l.claim("a",5)
        self.clock.advance(4)
        self.assertEqual(self.l.heartbeat("x","a",a["token"],1000),a["deadline"])
        self.clock.advance(56)
        self.l.sweep()
        self.assertEqual(self.state()["state"],"hold")
    def test_wrong_token_and_wrong_worker(self):
        self.task(); a=self.l.claim("a")
        for w,t in (("a","bad"),("b",a["token"])):
            with self.assertRaises(LedgerError): self.l.submit("x",w,t,result())
        self.assertEqual(self.state()["state"],"running")
    def test_explicit_reconciliation_fences_old_attempt(self):
        self.task(); a=self.l.claim("a",5)
        self.clock.advance(5);self.l.sweep()
        with self.assertRaises(LedgerError):
            self.l.reconcile("x",actor="Nick",reason="checked",confirmed_stopped=False,disposition="requeue")
        self.l.reconcile("x",actor="Nick",reason="checked",confirmed_stopped=True,disposition="requeue")
        self.assertIsNone(self.l.claim("a"))
        self.l.approve("x","s","Nick")
        b=self.l.claim("a")
        self.assertEqual(b["attempt"],2)
        with self.assertRaises(LedgerError): self.l.submit("x","a",a["token"],result())
        self.l.submit("x","a",b["token"],result())
        self.assertEqual(self.l.snapshot()["sessions"][0]["reserved_cpu"],20)
    def test_over_budget_hold(self):
        self.task(); a=self.l.claim("a")
        r=result();r["cpu_seconds"]=11
        self.assertEqual(self.l.submit("x","a",a["token"],r),"hold")
        self.assertEqual(self.state()["state"],"hold")
    def test_no_budget_renewal(self):
        self.task("x");self.task("y");self.task("z")
        for task in ["x","y"]:
            a=self.l.claim("a")
            self.assertEqual(a["task"]["id"],task)
            self.l.submit(task,"a",a["token"],result())
            self.l.review(task,"b",decision="accept",evidence="e",reason="checked")
        self.assertIsNone(self.l.claim("a"))
        with self.assertRaises(LedgerError):
            self.l.open_session("s",duration_seconds=1000,max_attempts=10,max_cpu_seconds=100,actor="Nick")
    def test_pause_fences_running_and_blocks_queued(self):
        self.task("x");self.task("y");a=self.l.claim("a")
        self.l.pause_session("s","Nick")
        self.assertEqual(self.state()["state"],"hold")
        self.assertIsNone(self.l.claim("b"))
        with self.assertRaises(LedgerError): self.l.submit("x","a",a["token"],result())
    def test_session_expired_before_claim(self):
        self.task()
        self.clock.advance(1000)
        self.assertIsNone(self.l.claim("a"))
    def test_insufficient_remaining_wall(self):
        self.task();self.clock.advance(941)
        self.assertIsNone(self.l.claim("a"))
    def test_block_and_cancel(self):
        self.task();a=self.l.claim("a")
        self.l.block("x","a",a["token"],"quota")
        self.l.reconcile("x",actor="Nick",reason="checked",confirmed_stopped=True,disposition="cancel")
        self.assertEqual(self.state()["state"],"cancelled")
    def test_no_token_in_state_or_events(self):
        self.task();a=self.l.claim("a")
        self.assertNotIn(a["token"],str(self.l.snapshot()))
        self.assertNotIn(a["token"],str(self.l.events()))
        self.assertNotIn("token_hash",str(self.l.snapshot()))
    def test_withdraw_and_fresh_approval(self):
        self.task()
        self.l.withdraw("x","Nick","move to a new session")
        self.assertIsNone(self.l.claim("a"))
        self.l.open_session("s2",duration_seconds=100,max_attempts=1,max_cpu_seconds=10,actor="Nick")
        self.l.approve("x","s2","Nick")
        a=self.l.claim("a")
        self.assertIsNotNone(a)
        with self.assertRaises(LedgerError): self.l.withdraw("x","Nick","running")
        self.assertEqual(self.l.snapshot()["sessions"][0]["attempts"],0)
    def test_independent_cpu_limit(self):
        self.l.open_session("cpu",duration_seconds=600,max_attempts=5,max_cpu_seconds=10,actor="Nick")
        for task in ("x","y"):
            self.l.propose(spec(task,"solver"),"director")
            self.l.approve(task,"cpu","Nick")
        a=self.l.claim("a")
        self.l.submit("x","a",a["token"],result())
        self.assertIsNone(self.l.claim("b"))
    def test_independent_attempt_limit(self):
        self.l.open_session("attempt",duration_seconds=600,max_attempts=1,max_cpu_seconds=100,actor="Nick")
        for task in ("x","y"):
            self.l.propose(spec(task,"solver"),"director")
            self.l.approve(task,"attempt","Nick")
        a=self.l.claim("a")
        self.l.submit("x","a",a["token"],result())
        self.assertIsNone(self.l.claim("b"))
    def test_no_empty_evidence(self):
        self.task();a=self.l.claim("a");r=result();r["artifacts"]=[]
        with self.assertRaises(LedgerError):self.l.submit("x","a",a["token"],r)
        self.assertEqual(self.state()["state"],"running")

if __name__=="__main__": unittest.main()
