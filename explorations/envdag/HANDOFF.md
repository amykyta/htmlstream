# HANDOFF — envdag exploration (read this first)

Written by a prior Claude session for its successor. You are on branch
`claude/streaming-html-renderer-design-zuiw3m` in `amykyta/htmlstream`.
Everything described here is committed and pushed; the working tree should
be clean. The user is exploratory and idea-driven — they want ideas tested
by building, with honest measurements, not surveys of options.

## Immediate next action (why you were probably relaunched)

Run the LLM-driven beam search. The user added `ANTHROPIC_API_KEY` to the
Claude Code **cloud environment settings**; the prior container was already
running when they did, so the var never reached it. A fresh container (you)
should have it. Verify, then run:

```bash
test -n "$ANTHROPIC_API_KEY" && echo ok
ENVDAG_TMP=/tmp python3 explorations/envdag/search.py --proposer anthropic --model claude-opus-4-8
```

The user explicitly chose **claude-opus-4-8** as the proposer model.
Compare the LLM trace against the scripted baseline (below): does the
proposer *use* the failure context to propose better rounds, not just
avoid literal repeats? That's the open question this run answers.

**Pending user decision (offered, not yet answered):** bump
`AnthropicProposer` to `output_config: {effort: "xhigh"}` and add the
server-side refusal fallback. Don't apply without a go-ahead unless they
say so.

Environment facts learned the hard way:
- Outbound HTTPS goes through an agent proxy; it **forwards** `x-api-key`
  (verified: placeholder key → real 401 from api.anthropic.com). A real
  key in env works unchanged. `ANTHROPIC_BASE_URL=https://api.anthropic.com`.
- General egress is policy-blocked (example.com → 000); api.anthropic.com
  and the proxy status endpoint (`$HTTPS_PROXY/__agentproxy/status`) work.
- `pip install anthropic` works (0.116.0 was installed; a fresh container
  needs it again).
- Set `ENVDAG_TMP` when running (staging must live outside the store; the
  store gets bind-remounted read-only inside forks).

## What exists (all under explorations/envdag/)

- **envdag.py** — "git for environments." Each node = immutable
  content-addressed snapshot; fork = overlayfs (ancestors read-only,
  structural immutability via ro bind-remount of the store inside the
  fork's mount namespace); capability band = network namespace (net off
  default ⇒ node "pure"; `--net` ⇒ tainted, inherited monotonically);
  node id = sha256(parent_id, layer_hash)[:12]; failures retained as
  first-class nodes with diff + log. Library entrypoints:
  `execute_plan(parent_id, plan, net=, timeout=)`,
  `materialize_node(node_id, dest)`, `node_log(id)`, `hash_tree(dir)`.
  CLI: `init/run/tree/diff/show/log/materialize`.
- **experiments.sh** — 17-check invariant suite, all passing. E1
  immutability (incl. hostile write → EROFS), E2 branching, E3 bands +
  taint, E4 dedup, E5 failure retention, E6 economics (warm fork ~0.1s
  flat vs cp -r ~1.3s on 20k-file/79MB base; first E6 reading of 1.07s
  was cold page cache, not scaling — bare unshare+overlay is ~23ms).
- **search.py** — beam search over the DAG. Proposer proposes k plans per
  frontier node; each forks a child; a **pure verifier fork**
  (`PYTHONDONTWRITEBYTECODE=1 python3 run_tests.py`, empty diff ⇒
  state-identical node whose outcome is the score) scores it; top-w
  survive; failures feed back to the proposer. `ScriptedProposer`
  (deterministic pool) + `AnthropicProposer` (reads key from env or
  repo-root .env, gitignored). Demo task: stats.py with seeded mean/median
  bugs, 6-check runner printing `SCORE n/6`.
- **SPEC.md** — node schema, invariant→primitive table, what's
  deliberately unsolved (memory state, external side effects, kernel-shared
  isolation, GC, warm pool).
- **SEARCH.md** — search design + measured results.

## Measured results (don't re-derive)

- Scripted search WITH failure feedback: **5 expansions, depth 1** to 6/6.
- Ablation (feedback hidden): **10 expansions, depth 2**, 4 transposition
  hits. Feedback halved search cost — the thesis number.
- Winning node id identical across runs (`c885d7b1667d`): same history ⇒
  same address, deterministic.
- Known wrinkle, documented in SEARCH.md: node ids address *histories*
  (h(parent, layer)), not states — transposition detection lives in the
  search layer as a content index over flattened states.

## Conversation arc (context for the user's thinking)

1. Started with the repo's StreamHtml renderer: format adherence decomposes
   into syntax/safety (deterministically enforced by rehtml + DOMPurify),
   semantics, and design-system conformance (the missing seam — proposal:
   a "design linter" via DOMPurify hooks + closed class vocabulary, hard
   rules linted, soft rules judged). Not yet built; still a live offer.
   Noted contradiction: demo system prompt says inline-styles-only, README
   says semantic classes — user hasn't resolved it.
2. Pivoted to ephemeral environments for agents: sandbox graph = version
   graph = exploration graph. Built envdag to test it.
3. Then agent-as-tree-search over the DAG. Built search.py. Key synthesis
   the user responded to: **the eval pipeline from thread 1 is the fitness
   function for the search in thread 2** — deterministic verifiers first,
   judges only for the residue; purity gates the frontier (search wide over
   pure state, discharge side effects once from the winner).
4. User deemed Apple-container port not valuable (agreed: proves only
   substrate portability). Per-host egress allowlisting ("dynamic bands as
   plan contract") was called "what we want" — likely next build after the
   LLM run.

## Conventions

- Commit to the designated branch; work lives under `explorations/envdag/`;
  never commit `.env` or `__pycache__` (gitignored).
- Commits end with the Co-Authored-By + Claude-Session trailers (see
  `git log`).
- The container is ephemeral: anything worth keeping gets committed and
  pushed the moment it's proven.
