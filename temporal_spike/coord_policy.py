"""ORCH-007 fake-only pilot: deterministic envelope, proposal and review policy.

Pure code: no SDK, clock, randomness or I/O, so the Coordinator workflow can
call it during replay. Model output is data; only this module turns it into
board changes, and it never executes or interprets free text.
"""
import re

from .task_contract import INPUTS, LOCAL, canonical, digest, validate

WORKFLOW = "SantaCoordinatorV1"
WORKFLOW_ID = "santa-coord-v1-pilot"  # fixed: one envelope run per Temporal namespace
CONTROL = "santa-coord-v1"
DIRECTOR_TURN = "santa-coord-director-turn-v1"
ATTEMPT = "santa-coord-attempt-v1"
REVIEW_TURN = "santa-coord-review-turn-v1"
DIRECTOR = "fake-director"
# Test-only logical agents. Every one is bound to the v3 local fixture runtime.
TEST_AGENTS = {"fake-alpha": LOCAL, "fake-beta": LOCAL, "fake-gamma": LOCAL}
CPU_PER_TASK = 5  # the v3 permit's reserved_cpu_seconds label; not metered
MAX_LOG = 100

LIMITS = {"max_tasks": (1, 20), "max_turns": (1, 50), "max_turn_retries": (0, 3),
          "max_cpu_seconds": (CPU_PER_TASK, 100), "duration_seconds": (60, 86400),
          "turn_seconds": (5, 300)}
# Closed reason codes. Escalations need an operator; the rest are plain rejections.
ESCALATE = frozenset(("kind_not_in_envelope", "task_cap", "cpu_exhausted"))
REJECT = ESCALATE | frozenset((
    "malformed", "unknown_kind", "params_not_allowed", "bad_task_id", "duplicate_task",
    "unknown_agent", "self_review", "assignee_unavailable", "reviewer_unavailable",
    "unknown_dependency", "stale_turn", "paused"))
# Agent states that mean execution may still be running: they block completion
# until an operator reconciles them. Others are known-stopped but still visible.
UNCERTAIN = frozenset(("timeout", "reconcile", "binding_mismatch"))
TERMINAL = frozenset(("accepted", "rejected", "blocked", "not_started", "review_missing",
                      "cancelled", "budget_blocked"))
TASK_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
CODE = re.compile(r"[a-z_]{1,48}")


def queue(agent):
    return f"santa-coord-agent-{agent}-v1"


def _int(value, lo, hi):
    return type(value) is int and lo <= value <= hi


def envelope(value):
    """Validate an operator-approved envelope. Fake kinds and test agents only."""
    keys = set(LIMITS) | {"version", "kinds", "agents"}
    if type(value) is not dict or value.keys() != keys or not _int(value["version"], 1, 1):
        raise ValueError("invalid envelope")
    if not all(_int(value[k], lo, hi) for k, (lo, hi) in LIMITS.items()):
        raise ValueError("envelope limit out of range")
    for key, allowed, least in (("kinds", INPUTS, 1), ("agents", TEST_AGENTS, 2)):
        items = value[key]
        if (type(items) is not list or len(items) < least or len(set(items)) != len(items)
                or not all(type(i) is str and i in allowed for i in items)):
            raise ValueError(f"invalid envelope {key}")
    return value


def classify(kind, timeout_type=None):
    """Map an Activity failure to a closed outcome. Timeouts mean uncertain, not stopped."""
    if timeout_type == "SCHEDULE_TO_START":
        return "not_started"  # never delivered to a worker
    if timeout_type is not None or kind == "cancelled":
        return "timeout"
    return "quota" if kind == "Quota" else "failed"


class Board:
    """The envelope run's whole state. Mutated only by the Coordinator workflow."""

    def __init__(self, env, run_id):
        self.env, self.run_id = envelope(env), run_id
        self.tasks, self.order = {}, []
        self.agents = {name: dict(state="available", reason=None, busy=None)
                       for name in [DIRECTOR, *env["agents"]]}
        self.reserved_cpu = self.turns = self.failures = self.version = 0
        self.rejections, self.escalations, self.notes = [], [], ""
        self.dirty, self.paused, self.state = True, False, "active"
        self.sent = {}  # turn_id -> snapshot_version given to that turn

    # ---- views ---------------------------------------------------------
    def _core(self):
        return dict(tasks=self.tasks, agents=self.agents, reserved_cpu=self.reserved_cpu)

    def digest(self):
        return digest(canonical(self._core()))

    def view(self):
        e = self.env
        return dict(self._core(), order=list(self.order), state=self.state, paused=self.paused,
                    version=self.version, digest=self.digest(), turns=self.turns,
                    remaining=dict(tasks=e["max_tasks"]-len(self.tasks), turns=e["max_turns"]-self.turns,
                                   cpu=e["max_cpu_seconds"]-self.reserved_cpu),
                    rejections=list(self.rejections), escalations=list(self.escalations),
                    notes=self.notes, needs_operator=self.needs_operator())

    def needs_operator(self):
        held = [t for t in self.order if self.tasks[t]["state"] == "hold"]
        stuck = [a for a, s in self.agents.items() if s["state"] == "unavailable"]
        return dict(holds=held, unavailable=stuck, escalations=len(self.escalations))

    def _changed(self):
        self.version += 1
        self.dirty = True

    def _reject(self, source, code, task_id=None):
        assert code in REJECT
        entry = dict(source=source, reason=code, task_id=task_id if type(task_id) is str else None)
        (self.escalations if code in ESCALATE else self.rejections).append(entry)
        del self.rejections[:-MAX_LOG], self.escalations[:-MAX_LOG]

    def _free(self, name):
        s = self.agents.get(name)
        return s is not None and s["state"] == "available" and s["busy"] is None

    # ---- director turns ------------------------------------------------
    def wants_director(self):
        return (self.dirty and not self.paused and self.state == "active" and self._free(DIRECTOR)
                and self.turns < self.env["max_turns"])

    def begin_director_turn(self):
        self.turns += 1
        turn_id = f"turn-{self.turns:03d}"
        self.sent[turn_id] = self.version
        self.agents[DIRECTOR]["busy"] = turn_id
        self.dirty = False
        snap = dict(turn_id=turn_id, snapshot_version=self.version, kinds=list(self.env["kinds"]),
                    agents={a: dict(s) for a, s in self.agents.items() if a != DIRECTOR},
                    tasks=[dict(task_id=t, **{k: self.tasks[t][k] for k in
                                              ("kind", "assignee", "reviewer", "depends_on", "state", "reason")})
                           for t in self.order],
                    remaining=self.view()["remaining"],
                    quoted_notes=self.notes)  # prior model text, quoted as data only
        return turn_id, snap

    def end_director_turn(self, turn_id, out):
        self.agents[DIRECTOR]["busy"] = None
        if (type(out) is not dict or out.keys() != {"turn_id", "snapshot_version", "proposals",
                                                     "escalations", "notes"}
                or type(out["proposals"]) is not list or len(out["proposals"]) > 8
                or type(out["escalations"]) is not list or len(out["escalations"]) > 4
                or not all(type(x) is str and len(x) <= 200 for x in out["escalations"])
                or type(out["notes"]) is not str or len(out["notes"]) > 1000):
            self._reject("director", "malformed")
            return self.director_failed("failed")
        if out["turn_id"] != turn_id or out["snapshot_version"] != self.sent.get(turn_id):
            self._reject("director", "stale_turn")
            return self.director_failed("failed")
        self.failures = 0
        self.notes = out["notes"]
        for text in out["escalations"]:
            self.escalations.append(dict(source="director", reason="director_question", text=text))
        del self.escalations[:-MAX_LOG]
        for proposal in out["proposals"]:
            self._admit(proposal)
        self.dirty = False  # the director's own admissions are not a new event for it

    def director_failed(self, outcome):
        """No retry after quota or timeout. Completed failures retry up to the per-turn cap."""
        self.agents[DIRECTOR]["busy"] = None
        if outcome in ("quota", "timeout", "not_started"):
            self._down(DIRECTOR, outcome)
            return
        self.failures += 1
        if self.failures > self.env["max_turn_retries"]:
            self._down(DIRECTOR, "failure_cap")
        else:
            self.dirty = True

    def _down(self, name, reason):
        self.agents[name].update(state="unavailable", reason=reason)
        self.version += 1

    # ---- proposals -----------------------------------------------------
    def _admit(self, p):
        tid = p.get("task_id") if type(p) is dict else None
        code = self._check(p)
        if code:
            return self._reject("director", code, tid)
        self.tasks[tid] = dict(kind=p["kind"], assignee=p["assignee"], reviewer=p["reviewer"],
                               depends_on=list(p["depends_on"]), state="waiting", reason=None,
                               attempt=None, permit=None, result=None, review=None, review_tries=0)
        self.order.append(tid)
        self._changed()
        self.refresh()

    def _check(self, p):
        if type(p) is not dict or p.keys() != {"task_id", "kind", "params", "assignee",
                                               "reviewer", "depends_on"}:
            return "malformed"
        tid, deps = p["task_id"], p["depends_on"]
        if type(tid) is not str or not TASK_ID.fullmatch(tid):
            return "bad_task_id"
        if tid in self.tasks:
            return "duplicate_task"
        if type(p["kind"]) is not str or p["kind"] not in INPUTS:
            return "unknown_kind"
        if p["kind"] not in self.env["kinds"]:
            return "kind_not_in_envelope"
        if type(p["params"]) is not dict or p["params"]:
            return "params_not_allowed"  # inputs come only from the v3 registry
        if not all(type(p[r]) is str and p[r] in self.env["agents"] for r in ("assignee", "reviewer")):
            return "unknown_agent"
        if p["assignee"] == p["reviewer"]:
            return "self_review"
        for role, code in (("assignee", "assignee_unavailable"), ("reviewer", "reviewer_unavailable")):
            if self.agents[p[role]]["state"] != "available":
                return code
        if (type(deps) is not list or len(deps) > 4 or len(set(map(repr, deps))) != len(deps)
                or not all(type(d) is str and d in self.tasks for d in deps)):
            return "unknown_dependency"  # only earlier tasks: no self-reference or cycle
        if len(self.tasks) >= self.env["max_tasks"]:
            return "task_cap"
        return None

    def refresh(self):
        """Deterministic dependency unblock. Any non-accepted terminal or held dependency blocks."""
        for tid in self.order:
            t = self.tasks[tid]
            if t["state"] != "waiting":
                continue
            states = [self.tasks[d]["state"] for d in t["depends_on"]]
            if any(s in TERMINAL - {"accepted"} or s == "hold" for s in states):
                t.update(state="blocked", reason="dependency")
                self._changed()
            elif all(s == "accepted" for s in states):
                t["state"] = "ready"
                self._changed()

    # ---- attempts ------------------------------------------------------
    def dispatchable(self):
        """Ready tasks, in admission order, at most one per free assignee."""
        if self.paused or self.state != "active":
            return []
        seen, out = set(), []
        for tid in self.order:
            a = self.tasks[tid]["assignee"]
            if self.tasks[tid]["state"] == "ready" and a not in seen and self._free(a):
                seen.add(a)
                out.append(tid)
        return out

    def reserve(self, tid, permit):
        """Atomically reserve before the Activity is scheduled. Never refunded."""
        t = self.tasks[tid]
        assert t["state"] == "ready" and self._free(t["assignee"])
        if self.reserved_cpu + CPU_PER_TASK > self.env["max_cpu_seconds"]:
            t.update(state="budget_blocked", reason="cpu_exhausted")
            self._reject("policy", "cpu_exhausted", tid)
            self._changed()
            self.refresh()
            return False
        self.reserved_cpu += CPU_PER_TASK
        t.update(state="running", attempt=permit["attempt"], permit=permit)
        self.agents[t["assignee"]]["busy"] = permit["attempt"]
        self._changed()
        return True

    def attempt_done(self, tid, out):
        t = self.tasks[tid]
        self.agents[t["assignee"]]["busy"] = None
        if type(out) is not dict or out.keys() != {"agent", "result"} or out["agent"] != t["assignee"]:
            t.update(state="hold", reason="binding_mismatch")
            self._down(t["assignee"], "binding_mismatch")
        else:
            result = validate(out["result"], t["permit"])
            t["result"] = result
            if result["state"] == "awaiting_review":
                t["state"] = "reviewing"
            else:
                t.update(state="hold", reason=result["reason"])
        self._changed()
        self.refresh()

    def attempt_failed(self, tid, outcome):
        t = self.tasks[tid]
        self.agents[t["assignee"]]["busy"] = None
        if outcome == "not_started":
            t.update(state="not_started", reason="not_started")
        else:
            t.update(state="hold", reason="quota" if outcome == "quota" else "reconcile")
        self._down(t["assignee"], {"not_started": "not_started", "quota": "quota"}.get(outcome, "reconcile"))
        self._changed()
        self.refresh()

    # ---- reviews -------------------------------------------------------
    def settle(self, in_review):
        """Turn cap reached: reviews that can no longer run become review_missing."""
        if self.turns < self.env["max_turns"]:
            return
        for tid in self.order:
            if self.tasks[tid]["state"] == "reviewing" and tid not in in_review:
                self.tasks[tid].update(state="review_missing", reason="turn_cap")
                self._changed()
        self.refresh()

    def reviewable(self):
        if self.paused or self.state != "active" or self.turns >= self.env["max_turns"]:
            return []
        return [t for t in self.order if self.tasks[t]["state"] == "reviewing"
                and self._free(self.tasks[t]["reviewer"])]

    def begin_review(self, tid):
        t = self.tasks[tid]
        self.turns += 1
        t["review_tries"] += 1
        self.agents[t["reviewer"]]["busy"] = f"review-{t['attempt']}"
        r = t["result"]
        return f"review-{t['attempt']}-{t['review_tries']}", dict(
            task_id=tid, kind=t["kind"], attempt=t["attempt"],
            receipt_sha256=r["receipt_sha256"], answer=r["answer"])

    def review_done(self, tid, out):
        t = self.tasks[tid]
        self.agents[t["reviewer"]]["busy"] = None
        shaped = type(out) is dict and out.keys() == {"agent", "review"}
        review = out["review"] if shaped else None
        ok = (shaped and out["agent"] == t["reviewer"] and type(review) is dict
              and review.keys() == {"attempt", "receipt_sha256", "disposition", "reason_code"}
              and review["attempt"] == t["attempt"]
              and review["receipt_sha256"] == t["result"]["receipt_sha256"]
              and review["disposition"] in ("accept", "reject")
              and type(review["reason_code"]) is str and CODE.fullmatch(review["reason_code"]))
        if not ok:
            self._reject("reviewer", "malformed", tid)
            return self.review_failed(tid, "failed")
        t.update(state="accepted" if review["disposition"] == "accept" else "rejected",
                 review=dict(review, reviewer=t["reviewer"]))
        self._changed()
        self.refresh()

    def review_failed(self, tid, outcome):
        t = self.tasks[tid]
        self.agents[t["reviewer"]]["busy"] = None
        if outcome == "quota":
            self._down(t["reviewer"], "quota")  # task stays reviewing; no retry
        elif outcome in ("timeout", "not_started") or t["review_tries"] > self.env["max_turn_retries"]:
            if outcome != "failed":
                self._down(t["reviewer"], outcome)
            t.update(state="review_missing", reason=outcome if outcome != "failed" else "review_cap")
        self._changed()
        self.refresh()

    # ---- operator ------------------------------------------------------
    def check_reconcile(self, msg):
        if (type(msg) is not dict or msg.keys() != {"target", "confirmed_stopped"}
                or msg["confirmed_stopped"] is not True or type(msg["target"]) is not str):
            raise ValueError("reconcile needs target and confirmed_stopped=true")
        target = msg["target"]
        if target in self.tasks:
            if self.tasks[target]["state"] != "hold":
                raise ValueError("task is not held")
        elif target in self.agents:
            s = self.agents[target]
            if s["state"] != "unavailable" or s["busy"] is not None:
                raise ValueError("agent is not reconcilable")
        else:
            raise ValueError("unknown target")

    def reconcile(self, msg):
        """Operator confirmed nothing is running. Never re-executes anything."""
        self.check_reconcile(msg)
        target = msg["target"]
        if target in self.tasks:
            t = self.tasks[target]
            t.update(state="cancelled", reason=f"reconciled:{t['reason']}")
            self.agents[t["assignee"]].update(state="available", reason=None)
        else:
            self.agents[target].update(state="available", reason=None)
            if target == DIRECTOR:
                self.failures = 0
        self._changed()
        self.refresh()

    def uncertain(self):
        return (any(self.tasks[t]["state"] == "hold" for t in self.order)
                or any(s["reason"] in UNCERTAIN for s in self.agents.values()))

    def finished(self, expired, in_flight):
        """True only when nothing runs, nothing uncertain is outstanding and no progress is possible."""
        if in_flight or (self.paused and not expired) or self.uncertain():  # pause cannot outlive expiry
            return False
        open_work = any(self.tasks[t]["state"] not in TERMINAL for t in self.order)
        return expired or not (open_work or self.wants_director())
