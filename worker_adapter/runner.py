"""Bounded local synthetic subprocess runner. No general command execution API.

A persistent one-shot reservation guards against accidental redelivery.
Process group cleanup is best effort, not a sandbox or aggregate CPU meter.
"""
from dataclasses import asdict,dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import time

SCENARIOS=("success","quota","failure","hang","output","descendant","malformed","wrong_identity","over_budget")
ID_PATTERN=re.compile(r"[A-Za-z0-9_-]{1,80}\Z")

class RunnerError(ValueError):
    pass

@dataclass(frozen=True)
class Request:
    attempt_id: str
    task_id: str
    scenario: str = "success"
    wall_seconds: float = 5
    output_bytes: int = 16384
    cpu_seconds: int = 5

def _validate(r):
    if not ID_PATTERN.fullmatch(r.attempt_id) or not ID_PATTERN.fullmatch(r.task_id):
        raise RunnerError("invalid attempt or task ID")
    if r.scenario not in SCENARIOS:
        raise RunnerError("only packaged synthetic scenarios are allowed")
    if (type(r.wall_seconds) not in (int,float) or not math.isfinite(r.wall_seconds)
        or not 0<r.wall_seconds<=60):
        raise RunnerError("invalid wall limit")
    if type(r.output_bytes) is not int or not 256<=r.output_bytes<=1_048_576:
        raise RunnerError("invalid output limit")
    if type(r.cpu_seconds) is not int or not 0<r.cpu_seconds<=600:
        raise RunnerError("invalid CPU reservation")

def _write_json(path,data):
    # Status file is replaced atomically; the reservation directory survives.
    tmp=path.with_suffix(".tmp")
    fd=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"w",encoding="utf-8") as f:
        json.dump(data,f,sort_keys=True,indent=2)
        f.write("\n");f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)
    fd=os.open(path.parent,os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)

def _write_bytes(path,data):
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,"wb") as f:
        f.write(data);f.flush();os.fsync(f.fileno())

def _stop_group(proc):
    """Terminate the launch group; do not claim escaped processes are stopped."""
    if proc.returncode is not None:
        return True  # already reaped, avoid signalling a possibly reused PID
    try: os.killpg(proc.pid,signal.SIGTERM)
    except ProcessLookupError: pass
    time.sleep(.10)
    try: os.killpg(proc.pid,signal.SIGKILL)
    except ProcessLookupError: pass
    except PermissionError:
        # Darwin can return EPERM when only an exited leader remains.
        # Reap it, but never mask a refusal for a still-running child.
        if proc.poll() is None:
            raise
    try: proc.wait(timeout=1)
    except subprocess.TimeoutExpired: return False
    return True

def _capture(proc,deadline,limit,cancelled=None):
    out={"stdout":bytearray(),"stderr":bytearray()}
    count=0; failure=""
    with selectors.DefaultSelector() as sel:
        for key,pipe in (("stdout",proc.stdout),("stderr",proc.stderr)):
            os.set_blocking(pipe.fileno(),False)
            sel.register(pipe,selectors.EVENT_READ,key)
        while True:
            if cancelled is not None and cancelled():
                failure="cancelled";break
            remaining=deadline-time.monotonic()
            if remaining<=0:
                failure="wall_timeout";break
            if not sel.get_map():
                if proc.poll() is not None:
                    break
                time.sleep(min(remaining,.02))
                continue
            for event,_ in sel.select(min(remaining,.05)):
                try: chunk=os.read(event.fd,65536)
                except BlockingIOError: continue
                if not chunk:
                    sel.unregister(event.fileobj);continue
                available=max(0,limit-count)
                out[event.data].extend(chunk[:available]);count+=len(chunk)
                if count>limit:
                    failure="output_limit";break
            if failure: break
        if not failure and proc.poll() is None:
            failure="wall_timeout"
    return {k:bytes(v) for k,v in out.items()},failure

def run_synthetic(root:Path,r:Request)->dict:
    _validate(r)
    if os.name!="posix":
        raise RunnerError("POSIX process-group support required")
    root=Path(root).resolve()
    if not root.is_dir():
        raise RunnerError("operator must create a private attempt state directory")
    if root.stat().st_mode & 0o077:
        raise RunnerError("attempt state directory must not be group/world accessible")
    directory=root/r.attempt_id
    try: directory.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise RunnerError("attempt already reserved; inspect and reconcile, never retry automatically") from exc
    fd=os.open(root,os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)
    status=directory/"status.json"
    initial={"request":asdict(r),"state":"reserved","simulated":True}
    _write_json(status,initial)
    fixture=Path(__file__).resolve().with_name("fake_child.py")
    started=time.monotonic()
    proc=None
    captured={"stdout":b"","stderr":b""}
    reason=""
    direct_child_reaped=False
    try:
        # No shell, no credential inheritance, no provider process, no
        # arbitrary executable or task-supplied command. Dedicated cwd.
        proc=subprocess.Popen([sys.executable,str(fixture),r.scenario,r.task_id],
            cwd=directory,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            start_new_session=True,env={"PATH":os.defpath,"PYTHONIOENCODING":"utf-8"})
        _write_json(status,{**initial,"state":"running","pid":proc.pid})
        captured,reason=_capture(proc,started+r.wall_seconds,r.output_bytes)
        if reason:
            direct_child_reaped=_stop_group(proc)
        else:
            proc.wait(timeout=1);direct_child_reaped=True
            # We have reaped the leader. Do not signal a possibly reused PID.
            # Normal EOF is not proof that every descendant stopped.
    except (OSError,subprocess.SubprocessError):
        reason="launch_or_io_failure"
        if proc is not None:
            direct_child_reaped=_stop_group(proc)
    except BaseException:
        if proc is not None: _stop_group(proc)
        # Leave persistent reserved/running entry for explicit reconciliation.
        raise
    finally:
        if proc is not None:
            for f in (proc.stdout,proc.stderr):
                if f is not None: f.close()

    payload=None
    if not reason:
        if proc.returncode:
            reason="synthetic_quota" if proc.returncode==75 and r.scenario=="quota" else "nonzero_exit"
        else:
            try:
                payload=json.loads(captured["stdout"])
                if not isinstance(payload,dict) or payload.get("status")!="complete" or payload.get("task")!=r.task_id:
                    reason="invalid_result"
                elif not isinstance(payload.get("evidence"),str) or not payload["evidence"].strip():
                    reason="invalid_result"
                elif type(payload.get("reported_cpu_seconds")) is not int or not 0<=payload["reported_cpu_seconds"]<=r.cpu_seconds:
                    reason="reported_cpu_outside_budget"
            except (ValueError,UnicodeError):
                reason="invalid_result"
    logs={}
    for stream,data in captured.items():
        path=directory/(stream+".log")
        _write_bytes(path,data)
        logs[stream]={"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()}
    report={**initial,"state":"hold" if reason else "awaiting_review","reason":reason,
            "returncode":None if proc is None else proc.returncode,
            "elapsed_seconds":round(time.monotonic()-started,4),
            "direct_child_reaped":direct_child_reaped,
            "process_tree_proven_stopped":False,"logs":logs,
            "result":payload if not reason else None}
    _write_json(status,report)
    return report
