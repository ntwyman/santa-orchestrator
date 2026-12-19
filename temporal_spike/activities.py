"""Deliberately no subprocesses, files, network calls or model inference."""
from temporalio import activity
from temporalio.exceptions import ApplicationError
from .policy import Allocation, ResearchResult

@activity.defn(name="santa-simulated-research-v1")
async def simulated_research(a: Allocation) -> ResearchResult:
    if a.scenario == "quota":
        raise ApplicationError("synthetic provider quota", type="SimulatedQuota", non_retryable=True)
    if a.scenario == "transient":
        raise ApplicationError("synthetic retryable interruption", type="SimulatedTransient")
    cpu = a.cpu_seconds+1 if a.scenario == "over_budget" else 1
    evidence = "" if a.scenario == "bad_evidence" else "simulation:fixture-v1"
    return ResearchResult(a.allocation_id, a.worker, "no_gain", cpu, evidence)
