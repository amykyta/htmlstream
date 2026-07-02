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
```

## Task

A `stats.py` with two seeded bugs (off-by-one denominator in `mean`,
unsorted `median`; `variance` depends on `mean`, so fixing mean repairs it
transitively) and a 6-check test runner printing `SCORE n/6`.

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
