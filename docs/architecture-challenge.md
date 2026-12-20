# Architectural challenge gate (build versus adopt)

Owner preference recorded 20 December 2026: avoid NIH and unnecessary architecture. Before committing to a material architectural decision, commission an independent agent to challenge the proposal and investigate off-the-shelf alternatives. The challenger is independent of the design/implementation author, and has no delivery commitment to the proposed solution.

## When to apply

New service, protocol, persistent state store, scheduler, resource manager, agent runtime, security boundary, dependency/framework, or comparable long-lived abstraction; material changes to these decisions. Do not trigger for routine bug fixes or minor implementation choices within an approved design. Apply proportionately; one bounded review for a decision, not a second endless approval process.

## Challenger brief

- Restate the actual requirement and minimum viable scope; challenge requirements and assumptions too. Include doing nothing, using existing infrastructure more directly, adopting/configuring an established tool, integrating a narrow adapter and building custom software.
- Identify concrete alternatives and consult authoritative documentation. Pin versions where relevant; distinguish verified features, assumptions, and untested compatibility.
- Compare fit, gaps, total maintenance/operational load, integration complexity, portability, security/trust model, license, host/architecture compatibility, resource costs and lock-in. Prefer a simple reversible approach and standard interfaces over speculative abstractions. State what should not be built.
- Propose a small falsifiable experiment only where evidence is missing, with success/failure criteria and a threshold that would justify revisiting the decision.
- Be candid if the in-house proposal is genuinely the simplest fit. Independence is a challenge to assumptions, not an obligation to disagree.
- Deliver a compact comparison and recommendation, with evidence links. No external deployment, installs, procurement, provider execution, secrets changes or implementation without separate existing authorization.

## Decision and record

The director commissions the challenger before implementation is approved; the design owner answers by accepting, adapting or explicitly rebutting the findings. Record requirements, alternatives, challenge evidence, decision/rationale, unresolved gaps, reversal cost and revisit triggers in a short ADR or the decision issue. The director owns the decision, not the challenger. Security, scientific validation and operator approval gates remain independent.

A missing challenge report is not architectural approval. A user-approved exception for a reversible experiment can be documented with scope, expiry and risk. Existing approved offline work is not suspended by this policy, but material new architecture decisions need a challenge before commitment.

## Initial review (current)

Challenge proposed agent/runtime/compute/workspace separation, portable agent bootstrap, resource registry/broker and narrow remote transport. Temporal is already selected and pilot-deployed; assess how much it and existing container tooling can provide without custom infrastructure. Compare direct standard tools, existing job runners or platforms, and only then custom code. Start with the Mac Studio, MacBook and Linux ARM64 hosts. Defer complex cluster/cloud machinery until justified by demonstrated demand. Current ORCH-004–006 remain bounded fake-only engineering; this review grants no execution, merge, network or deployment authorization.
