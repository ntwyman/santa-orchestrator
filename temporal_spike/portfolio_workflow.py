"""One durable, bounded portfolio. No subprocesses or real model calls."""
from dataclasses import asdict
from datetime import timedelta
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError
from .policy import Approval, Review, ResearchResult, WORK_QUEUE, validate_result, validate_review
from .portfolio_policy import Portfolio, portfolio_id, validate_portfolio

TERMINAL=("accepted","rejected","hold","blocked")

@workflow.defn(name="SantaPortfolioSpikeV1")
class PortfolioWorkflow:
    def __init__(self):
        self.plan: Portfolio | None = None
        self.approval: Approval | None = None
        self.approval_deadline=None
        self.state="initializing"
        self.reason=""
        self.tasks={}
        self.handles={}
        self.review_deadlines={}
        self.quarantined=[]
        self.reserved_cpu_seconds=0
        self.attempts=0
        self.ignored_messages=0
        self.revision=0
        self.peak_running=0

    @workflow.query
    def status(self) -> dict:
        return {"state":self.state,"reason":self.reason,
                "portfolio_id":self.plan.portfolio_id if self.plan else None,
                "tasks":self.tasks,"reserved_cpu_seconds":self.reserved_cpu_seconds,
                "attempts":self.attempts,"peak_running":self.peak_running,
                "quarantined_workers":self.quarantined,"ignored_messages":self.ignored_messages,
                "simulated":True}

    @workflow.signal
    def approve(self,msg: Approval) -> None:
        if (self.state!="awaiting_approval" or self.approval is not None or self.plan is None
            or msg.allocation_id!=self.plan.portfolio_id or msg.actor!="operator"
            or self.approval_deadline is None or workflow.now()>=self.approval_deadline):
            self.ignored_messages+=1
            return
        self.approval=msg
        self.revision+=1

    @workflow.signal
    def submit_review(self,msg: Review) -> None:
        if self.state!="running" or self.plan is None or msg.allocation_id not in self.tasks:
            self.ignored_messages+=1
            return
        a=next(t.allocation for t in self.plan.tasks if t.allocation.allocation_id==msg.allocation_id)
        row=self.tasks[msg.allocation_id]
        if (row["state"]!="awaiting_review" or validate_review(a,msg)
            or workflow.now()>=self.review_deadlines[msg.allocation_id]):
            self.ignored_messages+=1
            return
        row["review"]=asdict(msg)
        row["state"]="accepted" if msg.decision=="accept" else "rejected"
        row["reason"]="simulated review; no scientific claim"
        self.revision+=1

    def _hold(self, row, reason, quarantine=False):
        row["state"],row["reason"]="hold",reason
        if quarantine and row["worker"] not in self.quarantined:
            self.quarantined.append(row["worker"])

    @workflow.run
    async def run(self,p:Portfolio)->dict:
        self.plan=p
        reason=validate_portfolio(p)
        if not reason and workflow.info().workflow_id!=portfolio_id(p.portfolio_id):
            reason="workflow ID must match portfolio"
        if reason:
            self.state,self.reason="rejected",reason
            return self.status()
        self.tasks={t.allocation.allocation_id:{"state":"queued","worker":t.allocation.worker,
                    "depends_on":list(t.depends_on),"reason":"","result":None,"review":None}
                    for t in p.tasks}
        self.approval_deadline=workflow.now()+timedelta(seconds=p.approval_wait_seconds)
        self.state="awaiting_approval"
        try:
            await workflow.wait_condition(lambda:self.approval is not None,
                                          timeout=timedelta(seconds=p.approval_wait_seconds))
        except TimeoutError:
            self.state,self.reason="expired","no approval; no allocations dispatched"
            return self.status()
        self.state="running"
        deadline=workflow.now()+timedelta(seconds=p.wall_seconds)
        while True:
            # Process completions in immutable plan order, not arrival order.
            for t in p.tasks:
                a=t.allocation; k=a.allocation_id
                if k not in self.handles or not self.handles[k].done():
                    continue
                h=self.handles.pop(k)
                row=self.tasks[k]
                try:
                    r=await h
                except ActivityError:
                    self._hold(row,"activity failed or timed out; reconcile before reusing worker",True)
                    continue
                row["result"]=asdict(r)
                invalid=validate_result(a,r)
                if invalid:
                    self._hold(row,invalid,True)
                elif workflow.now()>=deadline:
                    self._hold(row,"portfolio deadline elapsed; preserve result")
                else:
                    row["state"]="awaiting_review"
                    self.review_deadlines[k]=min(deadline,workflow.now()+timedelta(seconds=a.review_wait_seconds))

            now=workflow.now()
            for k,row in self.tasks.items():
                if row["state"]=="awaiting_review" and now>=self.review_deadlines[k]:
                    self._hold(row,"review deadline elapsed; preserve result")

            # A failed prerequisite or quarantined worker has no automatic replacement.
            for t in p.tasks:
                a=t.allocation; row=self.tasks[a.allocation_id]
                if row["state"]!="queued":
                    continue
                reason=""
                if now>=deadline:
                    reason="portfolio deadline elapsed"
                elif any(self.tasks[d]["state"] in ("rejected","hold","blocked") for d in t.depends_on):
                    reason="prerequisite not accepted"
                elif a.worker in self.quarantined:
                    reason="worker quarantined"
                elif self.attempts>=p.max_attempts or self.reserved_cpu_seconds+a.cpu_seconds>p.max_cpu_seconds:
                    reason="portfolio budget exhausted"
                elif now+timedelta(seconds=a.wall_seconds)>deadline:
                    reason="insufficient remaining portfolio wall budget"
                if reason:
                    row["state"],row["reason"]="blocked",reason

            # Stable priority: order in the approved plan. Concurrent jobs may
            # finish out of order, but there is at most one activity per role.
            busy={self.tasks[k]["worker"] for k in self.handles}
            for t in p.tasks:
                a=t.allocation; k=a.allocation_id; row=self.tasks[k]
                if len(self.handles)>=p.max_parallel:
                    break
                if (row["state"]!="queued" or a.worker in busy
                    or any(self.tasks[d]["state"]!="accepted" for d in t.depends_on)):
                    continue
                if self.attempts>=p.max_attempts or self.reserved_cpu_seconds+a.cpu_seconds>p.max_cpu_seconds:
                    row["state"],row["reason"]="blocked","portfolio budget exhausted"
                    continue
                if workflow.now()+timedelta(seconds=a.wall_seconds)>deadline:
                    row["state"],row["reason"]="blocked","insufficient remaining portfolio wall budget"
                    continue
                self.reserved_cpu_seconds+=a.cpu_seconds
                self.attempts+=1
                row["state"]="running"
                self.handles[k]=workflow.start_activity(
                    "santa-simulated-research-v1",a,result_type=ResearchResult,
                    activity_id="allocation-"+k,task_queue=WORK_QUEUE,
                    schedule_to_close_timeout=timedelta(seconds=a.wall_seconds),
                    start_to_close_timeout=timedelta(seconds=a.wall_seconds),
                    retry_policy=RetryPolicy(maximum_attempts=1))
                busy.add(a.worker)
                self.peak_running=max(self.peak_running,len(self.handles))

            # Propagate a budget-blocked dependency that was marked during dispatch.
            for t in p.tasks:
                row=self.tasks[t.allocation.allocation_id]
                if row["state"]=="queued" and any(self.tasks[d]["state"] in ("rejected","hold","blocked") for d in t.depends_on):
                    row["state"],row["reason"]="blocked","prerequisite not accepted"

            if all(row["state"] in TERMINAL for row in self.tasks.values()):
                self.state="completed" if all(r["state"]=="accepted" for r in self.tasks.values()) else "completed_with_holds"
                self.reason="all planned tasks terminal; no automatic retry or budget renewal"
                return self.status()

            rev=self.revision
            timers=[self.review_deadlines[k] for k,r in self.tasks.items() if r["state"]=="awaiting_review"]
            if workflow.now()<deadline:
                timers.append(deadline)
            timeout=max(0,(min(timers)-workflow.now()).total_seconds()) if timers else None
            try:
                await workflow.wait_condition(
                    lambda: self.revision!=rev or any(h.done() for h in self.handles.values()),
                    timeout=timedelta(seconds=timeout) if timeout is not None else None)
            except TimeoutError:
                pass
