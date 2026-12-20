"""Fixed entry point for a restricted SSH forced command. OFFLINE FIXTURE ONLY.

Nothing here creates keys, enables Remote Login or opens a connection. It is
the program an `authorized_keys` forced command would run on the worker, so
the experiment's refusals can be tested without SSH
(docs/adr/0001-restricted-ssh-fixture-transport.md, runbook §4).

The verb comes only from SSH_ORIGINAL_COMMAND, which OpenSSH sets to what the
client asked for while running this forced command instead. Exactly two verbs:

  execute          stdin: one canonical-JSON permit of the frozen ORCH-004 R1
                   contract, at most 4096 bytes, then EOF. The worker re-derives
                   the permit for its own configured worker name and refuses any
                   difference before reserving anything. It then runs the local
                   fixture once under the same-host fence and writes the exact
                   canonical receipt bytes (at most 8192) to stdout.
  inspect <uuid4>  read-only: writes the stored receipt bytes for that attempt;
                   exits RESERVED if the attempt was reserved but has no receipt
                   (still running, or crashed: ambiguous), ABSENT if never
                   reserved here. Never starts or retries anything.

Anything else (no verb, extra words, a path, a shell command) exits USAGE with
nothing run and nothing read. The state root is fixed by configuration, never
by the caller. Exit codes are a closed set.
"""
import json
import os
from pathlib import Path
import signal
import stat
import sys

if __package__ in (None, ""):           # run as a script under `python3 -I <path>`
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from temporal_spike import task_contract as contract  # noqa: E402
from worker_adapter.native_bridge import require_private  # noqa: E402
from worker_adapter.runner import RunnerError             # noqa: E402
from worker_adapter.task_fixture import Fixture           # noqa: E402

WORKER = contract.LOCAL
ROOT = Path.home() / ".santa-orchestrator-ssh-fixture-v3"
MAX_PERMIT = 4096
OK, ABSENT, RESERVED, USAGE, BAD_INPUT, INTERNAL = 0, 3, 4, 64, 65, 70


def _strict(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def _no_constant(_name):
    raise ValueError("non-finite number")


def parse_verb(original):
    """('execute', None) or ('inspect', attempt); None for anything else."""
    if original == "execute":
        return "execute", None
    parts = original.split(" ") if type(original) is str else []
    if len(parts) == 2 and parts[0] == "inspect":
        try:
            contract.check_attempt(parts[1])
        except (ValueError, TypeError, AttributeError):
            return None
        return "inspect", parts[1]
    return None


def read_permit(stream, registry):
    """Exactly one canonical permit that this worker would itself issue, or ValueError."""
    raw = stream.read(MAX_PERMIT + 1)
    if len(raw) > MAX_PERMIT or stream.read(1):
        raise ValueError("oversize input")
    p = json.loads(raw.decode("ascii"), object_pairs_hook=_strict, parse_constant=_no_constant)
    if type(p) is not dict or contract.canonical(p) != raw:
        raise ValueError("noncanonical permit")
    if p.get("worker") != WORKER or type(p.get("task")) is not dict:
        raise ValueError("not this worker")
    pinned = contract.permit(p["task"], p["run_id"], p["arm_id"], p["attempt"], WORKER, registry)
    if not contract.same(p, pinned):
        raise ValueError("permit mismatch")
    return pinned


def stored_receipt(root, attempt):
    """Read-only: stored canonical receipt bytes, b"" if reserved without one, None if unknown."""
    directory = root / attempt
    try:
        require_private(root)
        require_private(directory)
    except FileNotFoundError:
        return None
    except RunnerError as exc:
        raise OSError("unsafe state directory") from exc
    try:
        fd = os.open(directory / "receipt.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return b""
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not 0 < info.st_size <= contract.MAX_RECEIPT):
            raise OSError("unsafe receipt file")
        return f.read(contract.MAX_RECEIPT + 1)


def main(env, stdin, stdout, root=ROOT, registry=contract.REGISTRY):
    verb = parse_verb(env.get("SSH_ORIGINAL_COMMAND"))
    if verb is None:
        return USAGE
    if verb[0] == "inspect":
        try:
            raw = stored_receipt(Path(root), verb[1])
        except OSError:
            return INTERNAL
        if raw is None:
            return ABSENT
        if raw == b"":
            return RESERVED
        stdout.write(raw)
        return OK
    try:
        permit = read_permit(stdin, registry)
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, RecursionError):
        return BAD_INPUT
    stop = []
    for sig in (signal.SIGHUP, signal.SIGTERM):   # SSH disconnect or controller kill
        signal.signal(sig, lambda *_: stop.append(True))
    try:
        Path(root).mkdir(mode=0o700, exist_ok=True)
        fixture = Fixture(Path(root), permit["task"], permit["run_id"], permit["arm_id"], permit["attempt"])
        result = fixture.execute(permit, lambda: bool(stop))
        stdout.write(contract.receipt_bytes(result))
    except (OSError, ValueError):
        return INTERNAL
    return OK


if __name__ == "__main__":
    sys.exit(main(os.environ, sys.stdin.buffer, sys.stdout.buffer))
