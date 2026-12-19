"""Opt-in local Temporal Activity adapter, synthetic child executable only.

Use on an isolated test service, never alongside the pure simulated Activity
on a shared queue. No vendor credentials or execution enabled.
"""
from pathlib import Path
import hashlib
import asyncio
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporal_spike.policy import Allocation,ResearchResult
from .runner import Request,RunnerError,run_synthetic

class FixtureAdapter:
    def __init__(self,root:Path):
        self.root=Path(root)

    @activity.defn(name="santa-simulated-research-v1")
    async def research(self,a:Allocation)->ResearchResult:
        info=activity.info()
        # Include namespace and workflow run identity. Redelivery of the same
        # activity uses the same marker, regardless of Temporal attempt count.
        identity="\0".join((info.workflow_namespace, info.workflow_id,
                              info.workflow_run_id, info.activity_id))
        key=hashlib.sha256(identity.encode()).hexdigest()
        scenario={"success":"success","quota":"quota","transient":"failure",
                  "over_budget":"over_budget","bad_evidence":"malformed"}.get(a.scenario)
        if scenario is None:
            raise ApplicationError("unknown synthetic scenario",non_retryable=True)
        try:
            # Bounded child; cancellation of the await is not proof the
            # thread/process stopped. Marker prevents another launch on host.
            r=await asyncio.to_thread(run_synthetic,self.root,
                Request(key,a.allocation_id,scenario,wall_seconds=min(5,a.wall_seconds-0.5),
                        cpu_seconds=a.cpu_seconds))
        except (RunnerError,OSError) as exc:
            raise ApplicationError("fixture preflight or reservation failed; reconcile",non_retryable=True) from exc
        if r["state"]!="awaiting_review":
            raise ApplicationError("fixture held: "+r["reason"],non_retryable=True)
        return ResearchResult(a.allocation_id,a.worker,"no_gain",
                              r["result"]["reported_cpu_seconds"],"synthetic-receipt:"+key)
