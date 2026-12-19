"""Allowlisted, synthetic subprocess fixture; never invokes an LLM."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

def main():
    scenario, task = sys.argv[1:3]
    if scenario == "quota":
        print(json.dumps({"status":"quota"}),flush=True)
        sys.exit(75)
    if scenario == "failure":
        print("synthetic child failure",file=sys.stderr,flush=True)
        sys.exit(1)
    if scenario == "hang":
        time.sleep(60)
    if scenario == "output":
        while True:
            os.write(1,b"x"*65536)
    if scenario == "descendant":
        # Deliberately leave a descendant in the same process group with
        # inherited pipes; it would write a marker if not terminated.
        subprocess.Popen([sys.executable,"-c",
            "import time; from pathlib import Path; time.sleep(2); Path('escaped-marker').write_text('alive')"])
        return
    if scenario == "malformed":
        print("not json",flush=True)
        return
    data={"status":"complete","task":task,"evidence":"synthetic:fixture-v1",
          "reported_cpu_seconds":1}
    if scenario == "wrong_identity":
        data["task"]="different-task"
    if scenario == "over_budget":
        data["reported_cpu_seconds"]=9999
    print(json.dumps(data),flush=True)
if __name__=="__main__": main()
