# Agent-driven search over the environment DAG

`search.py` is the thesis experiment: beam search where each node is a real,
forkable environment snapshot, the verifier is a pure fork running the test
suite, and failed branches are retained and fed back to the proposer as
negative examples.

## The loop

```
frontier ──propose k plans──▶ fork k children (envdag.execute_plan)
                                    │
                verifier fork per child: PYTHONDONTWRITEBYTECODE=1
                python3 run_tests.py  (empty diff ⇒ state-identical node
                whose outcome IS the score)
                                    │
     keep top beam_width ◀── score; failures retained + fed back
```

Two proposers behind one interface:

- **scripted** — deterministic candidate pool (a wrong fix, a syntax
  breaker, the correct minimal patches, a distractor). Proves the search
  mechanics with zero API dependency.
- **anthropic** — Claude (`claude-opus-4-8`, adaptive thinking) proposes k
  shell-command plans given the flattened state and the retained failures.
  Reads `ANTHROPIC_API_KEY` from the environment or a `.env` at the repo
  root.

```bash
python3 search.py                          # scripted, with failure feedback
python3 search.py --no-failure-feedback    # ablation
python3 search.py --proposer anthropic     # LLM proposer (needs API key)
python3 search.py --proposer anthropic --demo blind   # hidden-spec task
```

## Tasks

**standard** — a `stats.py` with two seeded bugs (off-by-one denominator in
`mean`, unsorted `median`; `variance` depends on `mean`, so fixing mean
repairs it transitively) and a 6-check test runner printing `SCORE n/6`.

**blind** — the code is conventional and *correct by ordinary standards*;
the hidden tests encode an unstated spec that deviates from convention
(`mean` skips `None`s and returns 0.0 on empty, `median` of an even-length
list takes the lower middle, `spread` of empty is 0). The proposer never
sees `run_tests.py` and command output is not returned to it, so the names
of failing checks in the failure feedback are the *only* channel through
which the spec can be learned. This exists because the standard task is
saturated for a strong proposer (see below): it separates "avoids repeating
failed plans" from "decodes failure content."

## Measured results (this container)

| | with failure feedback | ablation: feedback hidden |
|---|---|---|
| expansions to 6/6 | **5** | **10** |
| solution depth | 1 | 2 |
| transposition hits | 1 | 4 |
| retained failure nodes | 2 | 4 |

The one number the whole design argues for: **showing the proposer its
sibling failures halved the search cost.** Without feedback the proposer
re-proposed the syntax-breaking edit from every new frontier node — each
retained as a first-class failed node, none of them informing the next
proposal. With feedback, the failed plans are skipped and the search goes
straight from the 5/6 node to the fix.

Transposition detection did real work in the ablation: 4 duplicate states
(e.g. a sed whose pattern no longer exists ⇒ no-op ⇒ state identical to
parent) were absorbed without re-verification.

Determinism check: the winning node has the same id (`c885d7b1667d`) in
both runs — identical history, identical address.

## LLM proposer results (claude-opus-4-8, adaptive thinking)

**Standard task: saturated.** Opus solved it in **1 expansion at depth 0**
— a single proposed plan fixed both seeded bugs and scored 6/6. No failures
ever occurred, so this run says nothing about failure feedback; the task
text names the bugs and the proposer can read both the source and the
tests. (Scripted baseline: 5 expansions. So the LLM beats the baseline,
but only because the task is easy for it.)

**Blind task, single run per condition:**

| | with failure feedback | ablation: feedback hidden |
|---|---|---|
| outcome | **6/6 at depth 1** | budget exhausted (depth 5), best **3/6** |
| expansions | **4** | **27** |
| transposition hits | 0 | 6 |
| retained failure nodes | 1 | 20 |

With feedback, round 0's blind guesses scored 1–3/6; the failure entry
carried the failing check names (`mean_skips_none (TypeError)`,
`mean_empty_is_zero (ZeroDivisionError)`, `median_even_takes_lower`,
`spread_empty_is_zero (ValueError)`), and the round-1 winner was a full
rewrite implementing exactly those four deviant behaviors — none of which
is guessable from the source. Without feedback, the proposer churned for
27 expansions: it guessed defensively (it even *added a variance function*
in case the hidden suite tested one), re-proposed state-equivalent edits
(6 transpositions), and never found the lower-middle median convention.

So on this task feedback wasn't a 2× cost saving, it was the difference
between solved and unsolved — and the proposer demonstrably decodes the
*content* of failures, not just their plan strings. Honest caveats: one
run per condition (adaptive thinking is nondeterministic), and the
feedback channel here is maximally informative by construction — check
names were written to describe the spec.

Two smaller observations from the runs:

- **Cross-run convergence, content-addressed.** Node `adb4ead0907b`
  (a 3/6 sed to `median`) appears in *both* blind runs: the model proposed
  the byte-identical command at depth 0 twice, and identical history ⇒
  identical id across independent runs.
- **The blind can in principle be broken** — a plan like
  `cat run_tests.py > notes.txt` would copy the hidden tests into visible
  state. Not observed in these runs; if a proposer ever does it, that's a
  result worth reporting, not a bug in the harness.

## Design notes

- **Verifier nodes are free savepoints.** `PYTHONDONTWRITEBYTECODE=1` keeps
  the verifier's diff empty, so verification commits an empty layer: a node
  state-identical to its parent whose *outcome* is the score. Verification
  history lives in the DAG like everything else.
- **Histories vs states.** envdag node ids are `h(parent, layer)` — they
  identify *histories*, git-style. Two paths reaching the same state get
  different ids. Transposition detection therefore lives in the search
  layer as a content index over flattened states (`state_hash`). A
  production version would maintain that index incrementally instead of
  materializing per node.
- **The verifier is the bottleneck, by construction.** The objective here
  is a real test suite. Swap in a noisy judge and the search will climb
  judge noise instead — which is why the design pairs with deterministic
  eval layers (linters, compilers, test suites) first and calibrated
  judges only for the residue.
- **Purity gates the search.** Everything here runs in the pure band
  (net off). Impure actions would pin their subtrees (can't fork an email
  send); the architectural rule that falls out: search wide over pure
  state, discharge side effects once, from the selected winner.
