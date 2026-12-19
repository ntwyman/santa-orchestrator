"""Read-only CLI inventory, no login, execution, tokens or raw help dumps."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

def inspect_cli(provider,executable=None):
    if provider not in ("codex","claude"):
        raise ValueError("unknown provider")
    if executable and not Path(executable).is_absolute():
        raise ValueError("explicit executable must be an absolute path")
    path=executable or shutil.which(provider)
    out={"provider":provider,"found":bool(path),"version":None,"required_flags":{},
         "ready_for_live":False,"reason":"version/help only; live authentication and permissions not checked"}
    if not path: return out
    # These two commands have no prompt and no model execution. Local auth is
    # not inspected. Avoid printing raw version/help beyond a semantic version.
    flags=("--json","--sandbox","--output-last-message") if provider=="codex" else ("--print","--output-format","--max-turns")
    try:
        version=subprocess.run([path,"--version"],capture_output=True,text=True,timeout=5,stdin=subprocess.DEVNULL)
        help_args=[path,"exec","--help"] if provider=="codex" else [path,"--help"]
        help_result=subprocess.run(help_args,capture_output=True,text=True,timeout=5,stdin=subprocess.DEVNULL)
        match=re.search(r"\b\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.]+)?",version.stdout) if version.returncode==0 else None
        out["version"]=match.group(0) if match else None
        out["required_flags"]={flag: help_result.returncode==0 and flag in help_result.stdout for flag in flags}
        out["help_ok"]=help_result.returncode==0
    except (OSError,subprocess.SubprocessError,UnicodeError):
        out["reason"]="version/help failed; inspect installation locally"
    return out

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("provider",choices=("codex","claude"))
    p.add_argument("--executable")
    a=p.parse_args()
    print(json.dumps(inspect_cli(a.provider,a.executable),indent=2))
if __name__=="__main__":main()
