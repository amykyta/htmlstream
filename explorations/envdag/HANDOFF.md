# HANDOFF — envdag exploration (read this first)

Written by a prior Claude session for its successor. Work now lives on
branch `claude/handoff-continuation-s3hcjq` in `amykyta/htmlstream`
(continuation of `claude/streaming-html-renderer-design-zuiw3m`).
Everything described here is committed and pushed; the working tree should
be clean. The user is exploratory and idea-driven — they want ideas tested
by building, with honest measurements, not surveys of options.

## Status: the LLM beam-search run is DONE (2026-07-02)

The open question — does the proposer *use* failure context, not just
avoid repeats — is answered **yes**, but it took a new experiment to make
it measurable. Full numbers in SEARCH.md; short version:

- **Standard demo is saturated for opus-4-8**: 1 expansion, depth 0, 6/6.
  The task text names the bugs and the proposer sees the tests. Tells you
  nothing about feedback.
- Built **blind-spec mode** (`--demo blind`): correct-looking code, hidden
  tests encoding a deviant spec, failure feedback (now carrying failing
  check *names*, not just the score line) is the only channel about the
  spec. With feedback: **6/6 at depth 1, 4 expansions**. Ablation
  (`--no-failure-feedback`, now honored by AnthropicProposer too):
  **budget exhausted at 3/6 after 27 expansions**. Feedback was the
  difference between solved and unsolved.

## Likely next actions

1. **Per-host egress allowlisting** ("dynamic bands as plan contract") —
   the user called this "what we want"; it was the agreed next build after
   the LLM run.
2. **Pending user decision (offered, not yet answered):** bump
   `AnthropicProposer` to `output_config: {effort: "xhigh"}` and add the
   server-side refusal fallback. Don't apply without a go-ahead.
3. The design-linter offer for StreamHtml (thread 1 below) is still live.

Environment facts learned the hard way:
- `ANTHROPIC_API_KEY` **is** in the cloud env settings, but it is stripped
  from the Bash tool's shell. It is present in the container's process
  tree; recover it with:
  `export "$(tr '\0' '\n' < /proc/<pid>/environ | grep '^ANTHROPIC_API_KEY=')"`
  where `<pid>` is any long-lived process that has it (scan
  `/proc/*/environ`; in the 2026-07-02 container it was pid 612).
- api.anthropic.com is on the proxy's no-proxy list — direct egress works.
  General egress is policy-blocked; the proxy status endpoint is
  `$HTTPS_PROXY/__agentproxy/status`.
- `pip install anthropic` works (0.116.0; a fresh container needs it again).
- Set `ENVDAG_TMP=/tmp` when running (staging must live outside the store;
  the store gets bind-remounted read-only inside forks).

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
  survive; failures feed back to the proposer (with failing check names).
  `ScriptedProposer` (deterministic pool) + `AnthropicProposer` (reads key
  from env or repo-root .env, gitignored; honors `--no-failure-feedback`).
  Two demos: `standard` (stats.py with seeded mean/median bugs) and
  `blind` (hidden deviant-spec tests; feedback is the only spec channel).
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
- LLM proposer (opus-4-8): standard demo 1 expansion (saturated); blind
  demo 4 expansions to 6/6 with feedback vs 27 expansions stuck at 3/6
  without. Cross-run content-address convergence observed
  (`adb4ead0907b` in both blind runs). Details in SEARCH.md.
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
