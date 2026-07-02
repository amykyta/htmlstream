#!/usr/bin/env python3
"""Beam search over the envdag: an agent exploring environment states.

The loop: from each frontier node, a proposer suggests k plans; each plan
forks the node (envdag), runs, and commits a child; a verifier node scores
the child (pure, empty-diff fork running the test suite); the best w children
become the next frontier. Failed branches are retained and fed back to the
proposer as negative examples.

Two proposers:
  scripted   — deterministic candidate pool; proves the search mechanics
  anthropic  — Claude proposes patches (needs ANTHROPIC_API_KEY or .env)

One honest wrinkle made explicit: envdag node ids are h(parent, layer) —
they identify *histories*, git-style. Transposition detection (two paths
reaching the same state) therefore lives here in the search layer, as a
state-content index over materialized nodes.
"""

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import envdag

SCORE_RE = re.compile(r"SCORE (\d+)/(\d+)")
VERIFY_CMD = "PYTHONDONTWRITEBYTECODE=1 python3 run_tests.py"


def load_dotenv():
    """Pick up ANTHROPIC_API_KEY from a .env at the repo root if present."""
    for candidate in (Path.cwd(), *Path.cwd().parents):
        env_file = candidate / ".env"
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, _, value = line.partition("=")
                    os.environ.setdefault(key.strip(), value.strip())
            return


# ---------------------------------------------------------------- verifier

def verify(node_id):
    """Score a node by running the test suite in a pure, read-only fork.
    PYTHONDONTWRITEBYTECODE keeps the diff empty, so verifier nodes carry
    an empty layer: state-identical to their parent, outcome = the score."""
    vnode = envdag.execute_plan(node_id, VERIFY_CMD)
    log = envdag.node_log(vnode["id"])
    match = SCORE_RE.search(log)
    if not match:
        return 0, 0, log
    return int(match.group(1)), int(match.group(2)), log


def state_hash(node_id):
    """Content hash of the node's *flattened* state (not its history)."""
    tmp = Path(tempfile.mkdtemp(prefix="envdag-sh-"))
    try:
        envdag.materialize_node(node_id, tmp)
        return envdag.hash_tree(tmp)
    finally:
        shutil.rmtree(tmp)


def describe_state(node_id, max_bytes=4000, hide=frozenset()):
    """Flatten the node and return its file contents for the proposer.
    Files named in `hide` are omitted (blind-spec mode hides the tests)."""
    tmp = Path(tempfile.mkdtemp(prefix="envdag-ds-"))
    try:
        envdag.materialize_node(node_id, tmp)
        parts = []
        for path in sorted(tmp.rglob("*")):
            if path.is_file():
                rel = path.relative_to(tmp)
                if rel.name in hide:
                    continue
                parts.append(f"=== {rel} ===\n{path.read_text()[:max_bytes]}")
        return "\n".join(parts)
    finally:
        shutil.rmtree(tmp)


# ---------------------------------------------------------------- proposers

class ScriptedProposer:
    """Deterministic pool walker. With failure feedback it skips plans that
    already failed anywhere in the tree; without it, it re-proposes them at
    every new frontier node — the ablation the experiment measures."""

    def __init__(self, pool, use_failures=True):
        self.pool = pool
        self.use_failures = use_failures
        self.cursor = {}  # node_id -> next pool index

    def propose(self, task, node_id, state_desc, failures, k):
        failed = {f["plan"] for f in failures} if self.use_failures else set()
        out = []
        i = self.cursor.get(node_id, 0)
        while i < len(self.pool) and len(out) < k:
            plan = self.pool[i]
            i += 1
            if plan not in failed:
                out.append(plan)
        self.cursor[node_id] = i
        return out


class AnthropicProposer:
    """Claude proposes k shell-command plans given the state + prior failures."""

    def __init__(self, model="claude-opus-4-8", use_failures=True):
        import anthropic
        self.client = anthropic.Anthropic()
        self.model = model
        self.use_failures = use_failures

    def propose(self, task, node_id, state_desc, failures, k):
        if not self.use_failures:
            failures = []
        failure_text = "\n".join(
            f"- plan `{f['plan']}` -> {f['result']}" for f in failures
        ) or "(none yet)"
        prompt = f"""You are one step in a beam search over sandboxed environment snapshots.

TASK: {task}

CURRENT ENVIRONMENT STATE (working directory):
{state_desc}

PLANS ALREADY TRIED FROM STATES LIKE THIS THAT FAILED OR DID NOT IMPROVE:
{failure_text}

Propose up to {k} DIFFERENT single-line sh commands, each a candidate next
step toward the task. Each runs in its own fork of this exact state, cwd =
the directory shown above. Prefer minimal targeted edits (sed -i, printf >,
python3 - <<...). Do not repeat failed plans. Do not run the test suite —
the harness verifies every candidate itself.

Reply with ONLY a JSON array of command strings."""
        response = self.client.messages.create(
            model=self.model,
            max_tokens=8192,
            thinking={"type": "adaptive"},
            messages=[{"role": "user", "content": prompt}],
        )
        if response.stop_reason == "refusal":
            return []
        text = "".join(b.text for b in response.content if b.type == "text")
        start, end = text.find("["), text.rfind("]")
        if start == -1 or end == -1:
            return []
        try:
            plans = json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return []
        return [p for p in plans if isinstance(p, str)][:k]


# ------------------------------------------------------------------ search

def beam_search(task, proposer, *, beam_width=2, k=3, max_depth=5,
                hide=frozenset()):
    root = envdag.get_head()
    root_score, total, _ = verify(root)
    frontier = [(root_score, root)]
    failures = []                       # retained negative examples
    seen_states = {state_hash(root): root}
    stats = {"expansions": 0, "transpositions": 0, "verify_runs": 1}

    print(f"root {root}: score {root_score}/{total}")
    for depth in range(max_depth):
        candidates = {sc_id: (sc, sc_id) for sc, sc_id in frontier}
        for parent_score, node_id in frontier:
            plans = proposer.propose(
                task, node_id, describe_state(node_id, hide=hide), failures, k)
            for plan in plans:
                child = envdag.execute_plan(node_id, plan)
                stats["expansions"] += 1
                shash = state_hash(child["id"])
                if shash in seen_states and seen_states[shash] != child["id"]:
                    stats["transpositions"] += 1
                    continue  # state already explored via another path
                seen_states[shash] = child["id"]
                score, _, log = verify(child["id"])
                stats["verify_runs"] += 1
                short = plan if len(plan) <= 50 else plan[:47] + "..."
                print(f"  d{depth} [{child['id']}] {score}/{total}  {short}")
                if score <= parent_score:
                    fails = [l for l in log.splitlines() if l.startswith("FAIL")]
                    detail = "; ".join(fails) if fails else (
                        log.strip().splitlines()[-1] if log.strip() else "")
                    failures.append({"plan": plan,
                                     "result": f"score {score}/{total}; {detail}"})
                candidates[child["id"]] = (score, child["id"])
                if score == total:
                    print(f"solved at depth {depth}: node {child['id']}")
                    return child["id"], total, stats, failures
        frontier = sorted(candidates.values(), reverse=True)[:beam_width]
        if not frontier:
            break
    best = max(frontier) if frontier else (root_score, root)
    print(f"budget exhausted; best {best[0]}/{total} at node {best[1]}")
    return best[1], best[0], stats, failures


# ------------------------------------------------------------------- demo

STATS_PY = '''\
def mean(xs):
    return sum(xs) / (len(xs) + 1)

def median(xs):
    xs = list(xs)
    n = len(xs)
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2

def variance(xs):
    m = mean(xs)
    return sum((x - m) ** 2 for x in xs) / len(xs)
'''

RUN_TESTS_PY = '''\
import stats

checks = [
    ("mean_basic", lambda: stats.mean([1, 2, 3]) == 2),
    ("mean_single", lambda: stats.mean([5]) == 5),
    ("median_sorted", lambda: stats.median([1, 2, 3]) == 2),
    ("median_unsorted", lambda: stats.median([3, 1, 2]) == 2),
    ("var_basic", lambda: abs(stats.variance([1, 2, 3]) - 2 / 3) < 1e-9),
    ("var_const", lambda: stats.variance([4, 4, 4]) == 0),
]
passed = 0
for name, fn in checks:
    try:
        ok = bool(fn())
    except Exception as exc:
        ok = False
        name = f"{name} ({type(exc).__name__})"
    print(("PASS" if ok else "FAIL"), name)
    passed += ok
print(f"SCORE {passed}/{len(checks)}")
'''

# Ordered so the search must route around bad ideas: a wrong fix, a
# syntax-breaking edit, then the three correct minimal patches.
SCRIPTED_POOL = [
    "sed -i 's|len(xs) + 1|len(xs) - 1|' stats.py",          # wrong mean fix
    "sed -i 's|def median(xs):|def median(xs)|' stats.py",   # syntax breaker
    "sed -i 's|len(xs) + 1|len(xs)|' stats.py",              # correct mean fix
    "sed -i 's|xs = list(xs)|xs = sorted(xs)|' stats.py",    # correct median fix
    "echo 'exploration notes' >> NOTES.md",                  # no-op distractor
]

TASK = ("Fix the bugs in stats.py so all checks in run_tests.py pass. "
        "mean() has an off-by-one denominator; median() forgets to sort.")

# --- blind-spec demo: the code is conventional and correct by ordinary
# standards; the HIDDEN tests encode an unstated spec that deviates from
# convention. The proposer never sees run_tests.py and command output is
# not returned, so failing check names in the feedback are the only
# channel through which the spec can be learned. This makes "does the
# proposer use failure context?" directly measurable: without feedback
# the deviant conventions are unguessable.

STATS_BLIND_PY = '''\
def mean(xs):
    return sum(xs) / len(xs)

def median(xs):
    xs = sorted(xs)
    n = len(xs)
    mid = n // 2
    return xs[mid] if n % 2 else (xs[mid - 1] + xs[mid]) / 2

def spread(xs):
    return max(xs) - min(xs)
'''

RUN_TESTS_BLIND_PY = '''\
import stats

checks = [
    ("mean_skips_none", lambda: stats.mean([1, 2, None, 3]) == 2),
    ("mean_empty_is_zero", lambda: stats.mean([]) == 0.0),
    ("median_even_takes_lower", lambda: stats.median([1, 2, 3, 4]) == 2),
    ("median_unsorted", lambda: stats.median([3, 1, 2]) == 2),
    ("spread_empty_is_zero", lambda: stats.spread([]) == 0),
    ("spread_basic", lambda: stats.spread([2, 9, 4]) == 7),
]
passed = 0
for name, fn in checks:
    try:
        ok = bool(fn())
    except Exception as exc:
        ok = False
        name = f"{name} ({type(exc).__name__})"
    print(("PASS" if ok else "FAIL"), name)
    passed += ok
print(f"SCORE {passed}/{len(checks)}")
'''

TASK_BLIND = (
    "Edit stats.py so that every check in a hidden test suite passes. "
    "The suite encodes an unstated spec that may deviate from standard "
    "conventions; you cannot read the tests, and command output is never "
    "returned to you. The names of failing checks appear in the failure "
    "feedback below — that is the only channel about the spec.")

DEMOS = {
    "standard": {"stats": STATS_PY, "tests": RUN_TESTS_PY,
                 "task": TASK, "hide": frozenset()},
    "blind": {"stats": STATS_BLIND_PY, "tests": RUN_TESTS_BLIND_PY,
              "task": TASK_BLIND, "hide": frozenset({"run_tests.py"})},
}


def setup_demo_store(work, demo):
    base = work / "base"
    base.mkdir(parents=True)
    (base / "stats.py").write_text(demo["stats"])
    (base / "run_tests.py").write_text(demo["tests"])
    envdag.store_dirs()
    import subprocess
    root = subprocess.run(
        [sys.executable, str(Path(__file__).parent / "envdag.py"), "init", str(base)],
        capture_output=True, text=True, env=os.environ,
    ).stdout.strip()
    return root


def main():
    parser = argparse.ArgumentParser(prog="search")
    parser.add_argument("--proposer", choices=["scripted", "anthropic"],
                        default="scripted")
    parser.add_argument("--model", default="claude-opus-4-8")
    parser.add_argument("--demo", choices=sorted(DEMOS), default="standard",
                        help="blind: tests hidden, spec learnable only "
                             "through failure feedback")
    parser.add_argument("--no-failure-feedback", action="store_true",
                        help="ablation: hide failed branches from the proposer")
    parser.add_argument("--beam-width", type=int, default=2)
    parser.add_argument("-k", type=int, default=3)
    parser.add_argument("--max-depth", type=int, default=5)
    args = parser.parse_args()

    demo = DEMOS[args.demo]
    work = Path(tempfile.mkdtemp(prefix="envdag-search-",
                                 dir=os.environ.get("ENVDAG_TMP")))
    os.environ["ENVDAG_STORE"] = str(work / "store")
    envdag.STORE = Path(os.environ["ENVDAG_STORE"])
    setup_demo_store(work, demo)

    if args.proposer == "anthropic":
        load_dotenv()
        if not os.environ.get("ANTHROPIC_API_KEY"):
            sys.exit("ANTHROPIC_API_KEY not set (env or .env at repo root)")
        proposer = AnthropicProposer(
            model=args.model, use_failures=not args.no_failure_feedback)
    else:
        proposer = ScriptedProposer(
            SCRIPTED_POOL, use_failures=not args.no_failure_feedback)

    node, score, stats, failures = beam_search(
        demo["task"], proposer, beam_width=args.beam_width, k=args.k,
        max_depth=args.max_depth, hide=demo["hide"])

    print()
    print(f"result: {score} at node {node}")
    print(f"expansions: {stats['expansions']}  "
          f"verify runs: {stats['verify_runs']}  "
          f"transposition hits: {stats['transpositions']}  "
          f"retained failures: {len(failures)}")
    for f in failures:
        plan = f["plan"] if len(f["plan"]) <= 60 else f["plan"][:57] + "..."
        print(f"  failed: {plan}  -> {f['result']}")
    print(f"store: {envdag.STORE}")


if __name__ == "__main__":
    main()
