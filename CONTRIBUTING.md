# Contributing to the multi-agent quickstart

This quickstart follows a claims-first development process: every factual
assertion in the README traces to an entry in
[`tests/claim_registry.yaml`](tests/claim_registry.yaml), and every change
is gated by the validation matrix in
[`tests/validation_matrix.yaml`](tests/validation_matrix.yaml).

## Before you open a PR

Run the full gate locally — CI runs the same stages and will fail
otherwise:

```bash
make test-all        # contracts -> infra -> unit -> integration -> benchmarks -> publication
make audit-claims    # every registry claim must be verified or honestly marked
```

Notes:

- Unit, contract, and publication tests run anywhere; integration and
  benchmark stages need the stack up (`./demo.sh`) or they skip.
- Validation runs on both Python 3.9 (minimum) and 3.11 (CI version).
  The Gradio UI requires Python 3.10+ and is skipped on 3.9.
- Any change to measured behavior (latency, throughput, routing) should
  update both the README's validation notes and the claim registry entry
  it derives from, with the date and hardware of the observation.

## Reporting issues

Include the cluster/OpenShift version, hardware, and the exact command
with its output. For lab-cluster problems (driver health, admission
webhooks), check the platform components first — several "quickstart
bugs" found during validation turned out to be parked or starved
infrastructure.
