"""Operator CLI: python -m orchestrator --db PATH COMMAND."""
import argparse
import json
import sys
from pathlib import Path
from .ledger import Ledger, LedgerError

def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",required=True,type=Path)
    commands=p.add_subparsers(dest="command", required=True)
    def cmd(name,*fields):
        q=commands.add_parser(name)
        for f in fields: q.add_argument(f)
        return q
    cmd("init")
    cmd("worker","worker","provider","capabilities")
    q=cmd("session","session","actor")
    for field in ("duration","attempts","cpu"): q.add_argument("--"+field,type=int,required=True)
    cmd("pause","session","actor")
    cmd("propose","spec","actor")
    cmd("approve","task","session","actor")
    q=cmd("withdraw","task","actor","reason"); q.add_argument("--cancel",action="store_true")
    q=cmd("claim","worker"); q.add_argument("--lease",type=int,default=30)
    q=cmd("heartbeat","task","worker"); q.add_argument("--lease",type=int,default=30)
    cmd("submit","task","worker","result")
    cmd("block","task","worker","reason")
    q=cmd("reconcile","task","actor","disposition","reason")
    q.add_argument("--confirm-stopped",action="store_true")
    cmd("review","task","reviewer","decision","evidence","reason")
    cmd("sweep"); cmd("status"); cmd("events")
    a=p.parse_args()
    # Lease token on stdin, never in shell argv or audit output.
    def token():
        value=sys.stdin.readline().strip()
        if not value: raise LedgerError("read lease token from stdin")
        return value
    try:
        with Ledger(a.db) as l:
            c=a.command
            out=None
            if c=="init": out={"initialized":str(a.db)}
            elif c=="worker": l.register_worker(a.worker,a.provider,a.capabilities.split(","))
            elif c=="session": l.open_session(a.session,duration_seconds=a.duration,max_attempts=a.attempts,max_cpu_seconds=a.cpu,actor=a.actor)
            elif c=="pause": l.pause_session(a.session,a.actor)
            elif c=="propose": out=l.propose(read_json(a.spec),a.actor)
            elif c=="approve": l.approve(a.task,a.session,a.actor)
            elif c=="withdraw": l.withdraw(a.task,a.actor,a.reason,cancel=a.cancel)
            elif c=="claim": out=l.claim(a.worker,a.lease)
            elif c=="heartbeat": out=l.heartbeat(a.task,a.worker,token(),a.lease)
            elif c=="submit": out=l.submit(a.task,a.worker,token(),read_json(a.result))
            elif c=="block": l.block(a.task,a.worker,token(),a.reason)
            elif c=="reconcile": l.reconcile(a.task,actor=a.actor,reason=a.reason,confirmed_stopped=a.confirm_stopped,disposition=a.disposition)
            elif c=="review": l.review(a.task,a.reviewer,decision=a.decision,evidence=a.evidence,reason=a.reason)
            elif c=="sweep": l.sweep()
            elif c=="status": l.sweep(); out=l.snapshot()
            elif c=="events": out=l.events()
            print(json.dumps(out,indent=2,sort_keys=True))
    except (LedgerError,OSError,ValueError) as exc:
        p.exit(2,f"ERROR: {exc}\n")

if __name__=="__main__": main()
