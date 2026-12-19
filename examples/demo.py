"""Zero-model, zero-network end-to-end demonstration."""
from pathlib import Path
from tempfile import TemporaryDirectory
from orchestrator.ledger import Ledger

def spec(task, capability, deps=()):
    return dict(id=task,title=task,objective="Synthetic evidence exercise only",
                acceptance="Reproduce fake evidence; no scientific claim",
                input_ref="demo:synthetic-v1",capability=capability,
                cpu_seconds=10,wall_seconds=60,depends_on=list(deps))

def result():
    return dict(outcome="no_gain",summary="Simulated result, not research evidence.",
                cpu_seconds=1,reproduce="python -m examples.demo",
                artifacts=["demo:synthetic-v1"])

def run(path):
    with Ledger(path) as l:
        l.register_worker("Codex","simulated",["solver"])
        l.register_worker("Braveheart","simulated",["math"])
        l.register_worker("Bauhaus","simulated",["review"])
        l.open_session("demo",duration_seconds=600,max_attempts=2,max_cpu_seconds=20,actor="Nick")
        l.propose(spec("demo-r1","solver"),"director")
        l.propose(spec("demo-r2","math",["demo-r1"]),"director")
        for task in ("demo-r1","demo-r2"):
            l.approve(task,"demo","Nick")
        assert l.claim("Braveheart") is None
        a=l.claim("Codex")
        l.submit("demo-r1","Codex",a["token"],result())
    # Restart, with task and review state recovered from disk.
    with Ledger(path) as l:
        l.review("demo-r1","Bauhaus",decision="accept",evidence="demo:review1",reason="synthetic result checked")
        b=l.claim("Braveheart")
        l.submit("demo-r2","Braveheart",b["token"],result())
        l.review("demo-r2","Bauhaus",decision="accept",evidence="demo:review2",reason="synthetic result checked")
        state=l.snapshot()
        assert [t["state"] for t in state["tasks"]]==["accepted","accepted"]
        assert state["sessions"][0]["reserved_cpu"]==20
        print("Demo PASS: two accepted synthetic tasks, dependency enforced, restart recovered.")
        print("Attempts:",state["sessions"][0]["attempts"],"reserved CPU seconds:",state["sessions"][0]["reserved_cpu"])
        print("Audit events:",len(l.events()))

if __name__=="__main__":
    with TemporaryDirectory() as tmp:
        run(Path(tmp)/"demo.db")
