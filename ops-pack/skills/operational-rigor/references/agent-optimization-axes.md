# operational-rigor · references: agent-optimization-axes

**Load this file when** a task optimizes latency, memory, footprint, cost, or
throughput, or when you are about to claim such a win. The eleven axes apply
together: a gain that breaks another axis is not a win, and disclosing the
breakage does not make it one. (`unprobed` — see `references/provenance.md`.)

## Requirements

| Axis | Requirement |
|---|---|
| **Performance** | Explore 2×, 5×, 10× or greater improvements on a named metric and baseline, both written before implementation. The multipliers are exploration targets inside the contracted scope, never permission to widen it. A smaller measured gain may ship when no axis is `fail`; report a missed target as missed. |
| **Product functionality** | Never claim a performance gain that comes from removing an existing feature. A separately authorized feature change is disclosed and judged on product merit, outside the performance claim. |
| **Maintainability** | Account for future version maintenance, dependency management, modularization, and the cost of testing and debugging the change. |
| **Security** | Retain permission boundaries, input validation, and subprocess control. Do not bypass a gate for speed. |
| **Privacy** | Minimize data reading, storage, sharing, and network transmission. Prefer local or aggregate reads over copying sensitive payloads. |
| **Data integrity** | Do not sacrifice accuracy, de-duplication, or historical integrity for faster processing. |
| **Durability** | Do not weaken established persistence guarantees for write speed, including fsync, transactions, and atomic writes. |
| **Recovery** | Consider crashes, abnormal termination, insufficient disk space, data corruption, and version rollback. State the expected behavior for each one the change can affect. |
| **Resource efficiency** | Measure RAM, CPU, GPU, energy, and disk I/O together, for each one the change can affect. Moving cost to another resource fails this axis unless the tradeoff is measured and accepted by the owner. |
| **Verification** | Write independent benchmarks and correctness criteria before implementation; run them before claiming success. The oracle compares against established behavior, including accounting, de-duplication, limits, persistence, and recovery where the change can affect them. |
| **Transparency** | Report unmet targets, regressions, and anything you could not verify. Do not force a "successful" result. |

## Steps

1. **Before implementation**, write down the metric, the independent benchmark
   that measures it, the baseline, the target, and the oracle that will check
   the established behavior named in the Verification row still holds. Capture
   the baseline by running that benchmark on the unmodified version.
2. Make the change within the contracted scope.
3. **Before claiming the win**, run the benchmark and the oracle, then record
   one result per axis: `pass` with its evidence, `fail`,
   `n/a` with the reason, or `not measured`. A resource the change can affect
   but you could not measure is `not measured`, never `n/a`. A known move
   of cost onto a resource you did not measure is `fail`. A measured gain
   that misses its target is a `pass` whose evidence names the miss. A resource
   tradeoff that is measured and accepted by the owner is a `pass` whose
   evidence names the tradeoff. When several apply to resource efficiency, the
   first match wins: `fail`, then `not measured`, then `pass`.
4. **Limit the claim to what was measured.** If any axis is `fail`, this step
   does not apply: make no improvement claim. Otherwise, while any affected
   resource is `not measured`, state only the measured numbers and name the
   gap; do not claim an overall efficiency win.

**Done:** all eleven axes have a recorded result, and the report names every
`fail` and `not measured`.

**On failure:** if any axis is `fail`, fix it or make no improvement claim. Owner
acceptance never turns a `fail` into a win; the only tradeoff it can clear is a
measured resource move (step 3). The owner may still choose to ship the change
without the claim. If no baseline was captured, recover it from the
pre-change version; if that is impossible, make no improvement claim.

✅ "Target 5× on cold start; baseline 840 ms, now 310 ms (2.7×, target missed).
Totals match the old build on the replay set. Peak RAM up 6 MB, measured and
accepted by the owner. Energy: not measured, so this is a cold-start result,
not an overall efficiency win."
❌ "Cold start is 5× faster" — history import was dropped from startup, and the
saved CPU moved to an unmeasured background job.
