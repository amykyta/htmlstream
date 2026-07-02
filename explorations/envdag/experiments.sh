#!/bin/bash
# envdag experiment suite — tests each claimed invariant with real runs.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
WORK="${ENVDAG_WORK:-$(mktemp -d)}"
export ENVDAG_STORE="$WORK/store"
export ENVDAG_TMP="$WORK/tmp"
mkdir -p "$ENVDAG_TMP"
ED="python3 $HERE/envdag.py"

PASS=0; FAIL=0
check() { # check <name> <expected> <actual>
  if [ "$2" = "$3" ]; then
    PASS=$((PASS+1)); echo "  PASS: $1"
  else
    FAIL=$((FAIL+1)); echo "  FAIL: $1 (expected [$2], got [$3])"
  fi
}
section() { echo; echo "== $1 =="; }
# Only the plan's stdout — the log also embeds the plan text itself, which
# would otherwise satisfy greps for the very markers the plan echoes.
stdout_of() { $ED log "$1" | awk '/^--- stdout ---$/{f=1;next}/^--- stderr ---$/{f=0}f'; }

# ---------------------------------------------------------------- base
BASE="$WORK/base"
mkdir -p "$BASE"
cat > "$BASE/fib.py" <<'EOF'
def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)

if __name__ == "__main__":
    import sys
    print(fib(int(sys.argv[1])))
EOF
echo "exploration: fibonacci implementations" > "$BASE/NOTES.md"
ROOT=$($ED init "$BASE")
echo "root node: $ROOT"

# ---------------------------------------------------- E1: immutability
section "E1: ancestor immutability is structural"
A=$($ED run "echo 'naive recursive, O(2^n)' >> NOTES.md" 2>/dev/null)
# Child B mutates a file A created; then verify A still has its version.
B=$($ED run -p "$A" "sed -i 's/naive recursive/REWRITTEN BY CHILD/' NOTES.md" 2>/dev/null)
$ED materialize "$A" "$WORK/mat-A" >/dev/null
$ED materialize "$B" "$WORK/mat-B" >/dev/null
check "A keeps its own text after child mutated it" \
  "1" "$(grep -c 'naive recursive' "$WORK/mat-A/NOTES.md")"
check "B sees its rewrite" \
  "1" "$(grep -c 'REWRITTEN BY CHILD' "$WORK/mat-B/NOTES.md")"

# Hostile plan: try to write directly into the store (ancestor layers).
H=$($ED run "echo pwned > $ENVDAG_STORE/base/fib.py && echo BREACH || echo DENIED" 2>/dev/null)
check "hostile write into store denied (ro bind)" \
  "DENIED" "$(stdout_of "$H" | grep -o 'DENIED\|BREACH' | head -1)"
check "base fib.py untouched" \
  "def fib(n):" "$(head -1 "$ENVDAG_STORE/base/fib.py")"

# ------------------------------------------------------ E2: branching
section "E2: branching exploration from one savepoint"
M=$($ED run -p "$A" "cat > fib.py <<'PY'
from functools import lru_cache

@lru_cache(maxsize=None)
def fib(n):
    return n if n < 2 else fib(n - 1) + fib(n - 2)

if __name__ == \"__main__\":
    import sys
    print(fib(int(sys.argv[1])))
PY
python3 fib.py 60" 2>/dev/null)
I=$($ED run -p "$A" "cat > fib.py <<'PY'
def fib(n):
    a, b = 0, 1
    for _ in range(n):
        a, b = b, a + b
    return a

if __name__ == \"__main__\":
    import sys
    print(fib(int(sys.argv[1])))
PY
python3 fib.py 60" 2>/dev/null)
FIB60="1548008755920"
check "memoized branch computes fib(60)" \
  "$FIB60" "$(stdout_of "$M" | grep -o '^[0-9]\{10,\}' | head -1)"
check "iterative branch computes fib(60)" \
  "$FIB60" "$(stdout_of "$I" | grep -o '^[0-9]\{10,\}' | head -1)"
check "branches diverge from same parent" \
  "$A $A" "$(python3 -c "
import json
print(json.load(open('$ENVDAG_STORE/nodes/$M.json'))['parent'],
      json.load(open('$ENVDAG_STORE/nodes/$I.json'))['parent'])")"

# ------------------------------------------- E3: capability bands
section "E3: capability bands (net off by default, declared per plan)"
URL="\$HTTPS_PROXY/__agentproxy/status"
OFF=$($ED run "curl -s --max-time 3 $URL >/dev/null 2>&1 && echo REACHED || echo BLOCKED" 2>/dev/null)
ON=$($ED run --net -p "$A" "curl -s --max-time 5 $URL >/dev/null 2>&1 && echo REACHED || echo BLOCKED" 2>/dev/null)
check "pure band: network unreachable" \
  "BLOCKED" "$(stdout_of "$OFF" | grep -o 'REACHED\|BLOCKED' | head -1)"
check "net band: network reachable" \
  "REACHED" "$(stdout_of "$ON" | grep -o 'REACHED\|BLOCKED' | head -1)"
check "net node marked tainted" \
  "true" "$(python3 -c "import json; print(str(json.load(open('$ENVDAG_STORE/nodes/$ON.json'))['tainted']).lower())")"
T=$($ED run -p "$ON" "echo child-of-impure > witness.txt" 2>/dev/null)
check "taint is inherited by children" \
  "true" "$(python3 -c "import json; print(str(json.load(open('$ENVDAG_STORE/nodes/$T.json'))['tainted']).lower())")"

# ------------------------------------------ E4: content-address dedup
section "E4: content addressing dedups identical resulting states"
D1=$($ED run -p "$A" "printf 'deterministic' > out.txt" 2>/dev/null)
D2=$($ED run -p "$A" "printf 'deterministic' > out.txt" 2>/dev/null)
check "same plan, same parent -> same node id" "$D1" "$D2"
check "node count unchanged by dedup run" \
  "1" "$(ls "$ENVDAG_STORE"/nodes/ | grep -c "$D1")"

# ------------------------------------------- E5: failures are retained
section "E5: failures are first-class, learnable nodes"
F=$($ED run -p "$I" "cat > fib.py <<'PY'
def fib(n)   # syntax error: missing colon
    return n
PY
python3 fib.py 10" 2>/dev/null)
FEXIT=$(python3 -c "import json; print(json.load(open('$ENVDAG_STORE/nodes/$F.json'))['outcome']['exit'])")
check "failed node retained with nonzero exit" "1" "$([ "$FEXIT" -ne 0 ] && echo 1 || echo 0)"
check "failure diff inspectable (fib.py modified)" \
  "M fib.py" "$($ED diff "$F" | grep 'fib.py')"
check "failure log preserved" \
  "1" "$($ED log "$F" | grep -c 'SyntaxError')"
# Learn from it: fork the SAME parent again, fix informed by the failed node.
FIX=$($ED run -p "$I" "python3 fib.py 10" 2>/dev/null)
FIXEXIT=$(python3 -c "import json; print(json.load(open('$ENVDAG_STORE/nodes/$FIX.json'))['outcome']['exit'])")
check "re-fork from same savepoint succeeds" "0" "$FIXEXIT"

# ------------------------------------------- E6: fork economics (CoW)
section "E6: fork cost vs copy cost (the flywheel claim)"
BIG="$WORK/bigbase"
mkdir -p "$BIG"
python3 -c "
from pathlib import Path
root = Path('$BIG')
for i in range(20000):
    d = root / f'pkg{i % 200}'
    d.mkdir(exist_ok=True)
    (d / f'mod{i}.py').write_text(f'# module {i}\n' + 'x = 1\n' * 100)
"
export ENVDAG_STORE="$WORK/store-big"
BROOT=$($ED init "$BIG")
# First fork pays cold page cache from init; measure warm steady state.
$ED run "true" >/dev/null 2>&1
T_FORK=$( { time -p $ED run "echo warm > marker.txt" >/dev/null 2>&1; } 2>&1 | awk '/real/{print $2}')
T_COPY=$( { time -p cp -r "$BIG" "$WORK/bigcopy" >/dev/null 2>&1; } 2>&1 | awk '/real/{print $2}')
N_FILES=$(find "$BIG" -type f | wc -l)
echo "  base size: $N_FILES files, $(du -sh "$BIG" | cut -f1)"
echo "  envdag fork+run+commit (warm): ${T_FORK}s — O(changes), flat in base size"
echo "  plain cp -r baseline:          ${T_COPY}s — O(tree), grows with base"
export ENVDAG_STORE="$WORK/store"

# ---------------------------------------------------------------- DAG
section "resulting exploration DAG"
$ED tree

echo
echo "================================================"
echo "results: $PASS passed, $FAIL failed"
echo "store: $ENVDAG_STORE"
[ "$FAIL" -eq 0 ]
