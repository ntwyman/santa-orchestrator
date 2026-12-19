"""Run a packaged synthetic worker; never runs Codex or Claude Code."""
import argparse
import json
from pathlib import Path
from .runner import Request,SCENARIOS,RunnerError,run_synthetic

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--state-dir",type=Path,required=True)
    p.add_argument("--attempt",required=True)
    p.add_argument("--task",required=True)
    p.add_argument("--scenario",choices=SCENARIOS,default="success")
    p.add_argument("--wall",type=float,default=5)
    p.add_argument("--output-limit",type=int,default=16384)
    p.add_argument("--cpu",type=int,default=5)
    a=p.parse_args()
    try:
        result=run_synthetic(a.state_dir,Request(a.attempt,a.task,a.scenario,a.wall,a.output_limit,a.cpu))
    except (OSError,RunnerError) as exc:
        p.exit(2,f"ERROR: {exc}\n")
    print(json.dumps(result,indent=2))
    if result["state"]=="hold":p.exit(1)
if __name__=="__main__":main()
