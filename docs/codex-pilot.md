# First live Codex transport pilot

This is deliberately **not** a Temporal Activity or a Santa solver run.
It exercises exactly one local Codex CLI attempt after an operator chooses
to approve it. It does not change either research repository or deploy
a background worker. The existing synthetic Docker stack can remain up.

Run from the orchestrator checkout in a native macOS terminal:

    codex login status
    python3 -m worker_adapter.codex_pilot --approve-one-live-call

Only proceed if Codex reports ChatGPT login and you accept use of your
existing model quota. No API keys should be supplied. The adapter checks
required CLI flags; the existing 0.179.0 installation has not yet been
live-tested with this exact invocation. The pilot ignores user config for
this run without copying or changing authentication, requests read-only
sandbox and never approval policy (no escalation), disables web search,
uses ephemeral mode and supplies a fixed, no-tools arithmetic prompt in a
fresh temporary directory. It is not a security boundary for arbitrary
untrusted prompts, and does not verify all system-level customization or
vendor sandbox behavior.

The one-shot reservation and sanitized receipt live in
`~/.santa-orchestrator-codex-pilot/codex-readonly-v1/status.json`.
The adapter retains hashes and lengths, not raw stdout or stderr. Expected
state is awaiting_review, answer 42, and nonnegative reported token usage.
A nonzero exit, quota-like error, unexpected tool activity, malformed output,
timeout or missing usage holds the run. Do not delete the reservation or
retry automatically; share the sanitized receipt with the director.
A crash may leave a reservation/running state requiring reconciliation.

The 60-second deadline bounds capture and triggers best-effort group
termination with a short cleanup allowance; it is not hard CPU/resource
enforcement, a proof that all descendants stopped, or a provider spend cap.
Token usage is provider-reported, not independently metered. Only the
arithmetic result is independently checked. One CLI launch may issue more
than one provider request internally. No automatic relaunch occurs.

Provider docs: [Non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)
and [Developer commands](https://learn.chatgpt.com/docs/developer-commands).

The next gate after a successful local run is separate, authenticated
task delivery and review via Temporal. Do not point existing real agents at
the synthetic pilot queues.
