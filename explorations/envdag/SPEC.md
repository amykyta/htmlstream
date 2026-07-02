# envdag — git for whole-environment state

A prototype testing one idea: **the sandbox graph, the version graph, and the
exploration graph are the same object.** Each agent query forks an immutable
environment snapshot, runs inside a capability band declared by its plan, and
commits the delta as a new content-addressed node. Failures are retained as
first-class nodes. Between a CI pipeline and a hosted agent — where each query
is a new run, but from *any* prior state, not from a fixed commit.

## Node schema

```jsonc
{
  "id": "f50202062bd7",          // sha256(parent_id : layer_hash) — content-addressed
  "parent": "0a3e82f35ebd",      // DAG edge (null for root)
  "layer": "<sha256>",           // CoW upper layer frozen into the store
  "plan": "python3 fib.py 60",   // the query that produced this node
  "band": { "net": false },      // capability scope, declared per plan
  "pure": true,                  // band admitted no external effects
  "tainted": false,              // this node OR any ancestor was impure
  "outcome": { "exit": 0, "run_ms": 132, "commit_ms": 8 },
  "files_changed": 1,
  "created": "2026-07-02T21:14:03Z"
}
```

## Invariant → primitive mapping

| Invariant | Enforced by | Class |
|---|---|---|
| Ancestor immutability | overlayfs `lowerdir` + read-only bind-remount of the store inside the sandbox's mount namespace | structural — a hostile plan gets `EROFS`, not a policy violation |
| Fork isolation | mount namespace; all mounts vanish when the run exits | structural |
| Capability band | network namespace (`net=off` is the default ⇒ node is *pure*) | structural |
| Identity / dedup | node id = `sha256(parent, layer_hash)`; identical resulting states collapse to one node | definitional |
| Provenance | `nodes/<id>.json` + full stdout/stderr log per node | recorded |
| Taint propagation | `tainted = !pure || parent.tainted`, monotone down the subtree | recorded (marks which subtrees are replayable) |
| Failure retention | non-zero exit commits like any other node; diff + log inspectable | definitional |

## Measured (this container, kernel 6.18, 20k-file / 79MB base)

- warm fork+run+commit: **~85ms**, flat in base size (bare unshare+overlay
  mount is ~23ms; most of the rest is interpreter startup)
- `cp -r` of the same base: **~1.4s**, linear in base size
- dedup: identical plan from identical parent produced the same node id;
  second layer discarded

## What the prototype deliberately does NOT solve

These are the seams identified in discussion, kept explicit:

1. **In-memory state.** Nodes snapshot disk only. A "commit" of a live
   process needs CRIU or a microVM memory snapshot (Firecracker
   snapshot-restore). Disk-only means process continuity must be
   *replayed*, not resumed — acceptable for exploration, wrong for
   long-lived REPL-like sessions. This is the tmux-analog half still missing.
2. **External side effects.** `net=on` nodes can mutate the world; no fork
   rolls that back. The design answer is not prevention but *accounting*:
   the taint bit is the contract — pure subtrees are freely forkable,
   replayable, discardable; tainted subtrees are one-way. A production
   version would scope egress per-host (allowlist proxy), not boolean.
3. **Isolation strength.** Namespaces share the host kernel. The same
   store/DAG layer composes unchanged with stronger bands: Apple
   `container` (per-container lightweight VM on Virtualization.framework)
   or Firecracker microVMs — those give the hypervisor boundary; envdag's
   contribution is the DAG *above* whatever band you choose.
4. **GC / retention.** Failures are valuable but unbounded; a real system
   needs a policy (pin nodes referenced by active explorations, keep pure
   nodes longer, prune dead tainted branches first — they can't be cleanly
   replayed anyway).
5. **Warm pool.** The flywheel (preassembled forks of HEAD) is a
   throughput optimization, orthogonal to correctness. At 85ms/fork it is
   unnecessary at this scale; it matters when the band is a microVM with a
   multi-second boot, which is exactly where Lambda/Morph-style
   snapshot-restore pools earn their keep.

## Files

- `envdag.py` — the CLI: `init`, `run`, `tree`, `diff`, `show`, `log`, `materialize`
- `experiments.sh` — 17-check invariant suite (E1 immutability, E2 branching,
  E3 bands+taint, E4 dedup, E5 failure retention, E6 fork economics)

```bash
bash experiments.sh          # runs everything against a throwaway store
```
