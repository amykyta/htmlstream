#!/usr/bin/env python3
"""envdag — git for whole-environment state. Working prototype.

Each node is an immutable, content-addressed snapshot of a working
environment. A "query" forks a node (overlayfs: ancestors read-only),
runs a plan inside a capability band (namespaces), and commits the
delta as a new child node with full provenance. Failures are retained
as first-class nodes.

Invariant -> primitive mapping:
  ancestor immutability   overlayfs lowerdir + ro bind-remount of store
  fork isolation          mount namespace (mounts die with the run)
  capability band         network namespace (net=off default => "pure")
  identity / dedup        node id = sha256(parent_id, layer_hash)
  provenance              nodes/<id>.json + logs/<id>.log
"""

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

STORE = Path(os.environ.get("ENVDAG_STORE", ".envdag")).absolute()
INFRA_EXIT = 97  # mount/setup failure, distinct from plan failure


def store_dirs():
    for sub in ("layers", "nodes", "logs"):
        (STORE / sub).mkdir(parents=True, exist_ok=True)


def staging_dir() -> Path:
    """Writable fork workspace. Must live OUTSIDE the store: the store gets
    bind-remounted read-only inside the sandbox, upper/work must stay rw."""
    base = os.environ.get("ENVDAG_TMP")
    return Path(tempfile.mkdtemp(prefix="envdag-fork-", dir=base))


def hash_tree(root: Path) -> str:
    """Content hash of a layer: paths, modes, contents, whiteouts. No mtimes."""
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        st = path.lstat()
        h.update(rel.encode())
        h.update(oct(stat.S_IMODE(st.st_mode)).encode())
        if stat.S_ISCHR(st.st_mode) and st.st_rdev == 0:
            h.update(b"<whiteout>")  # overlayfs deletion marker
        elif path.is_symlink():
            h.update(os.readlink(path).encode())
        elif path.is_file():
            h.update(path.read_bytes())
    return h.hexdigest()


def node_path(node_id: str) -> Path:
    return STORE / "nodes" / f"{node_id}.json"


def load_node(node_id: str) -> dict:
    return json.loads(node_path(node_id).read_text())


def save_node(node: dict):
    node_path(node["id"]).write_text(json.dumps(node, indent=2))


def all_nodes() -> list[dict]:
    return [json.loads(p.read_text()) for p in (STORE / "nodes").glob("*.json")]


def ancestor_chain(node_id: str) -> list[dict]:
    """Node and all ancestors, newest first."""
    chain = []
    cur = node_id
    while cur:
        node = load_node(cur)
        chain.append(node)
        cur = node["parent"]
    return chain


def lower_dirs(node_id: str) -> list[Path]:
    """Overlayfs lowerdir stack for forking off node_id (newest first)."""
    dirs = []
    for node in ancestor_chain(node_id):
        if node["layer"]:
            dirs.append(STORE / "layers" / node["layer"])
    dirs.append(STORE / "base")
    return dirs


def set_head(node_id: str):
    (STORE / "HEAD").write_text(node_id)


def get_head() -> str:
    return (STORE / "HEAD").read_text().strip()


def cmd_init(args):
    store_dirs()
    base = STORE / "base"
    if any(base.iterdir()) if base.exists() else False:
        sys.exit("store already initialized")
    shutil.copytree(args.basedir, base, symlinks=True, dirs_exist_ok=True)
    node = {
        "id": hash_tree(base)[:12],
        "parent": None,
        "layer": None,
        "plan": f"<init from {args.basedir}>",
        "band": {"net": False},
        "pure": True,
        "tainted": False,
        "outcome": {"exit": 0, "setup_ms": 0, "run_ms": 0},
        "files_changed": 0,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    save_node(node)
    set_head(node["id"])
    print(node["id"])


def execute_plan(parent_id, plan, *, net=False, timeout=120):
    """Fork parent, run plan in its band, commit the delta. Returns the node
    dict (with "deduped": True when the resulting state already existed).
    Library entrypoint — cmd_run is the CLI wrapper."""
    store_dirs()
    parent = load_node(parent_id)
    lowers = lower_dirs(parent_id)

    staging = staging_dir()
    upper, work, mnt = staging / "upper", staging / "work", staging / "mnt"
    for d in (upper, work, mnt):
        d.mkdir()

    # Inner script runs inside fresh namespaces. The store is bind-remounted
    # read-only BEFORE the overlay mount, so even a hostile plan cannot touch
    # ancestor layers. Ancestor immutability is structural, not policy.
    inner = staging / "inner.sh"
    lowerdir = ":".join(str(d) for d in lowers)
    inner.write_text(f"""#!/bin/sh
mount --bind {STORE} {STORE} && mount -o remount,bind,ro {STORE} || exit {INFRA_EXIT}
mount -t overlay overlay \\
  -o lowerdir={lowerdir},upperdir={upper},workdir={work} {mnt} || exit {INFRA_EXIT}
cd {mnt} || exit {INFRA_EXIT}
exec sh -c "$ENVDAG_PLAN"
""")
    inner.chmod(0o755)

    unshare = ["unshare", "--mount", "--map-root-user"]
    if not net:
        unshare.append("--net")

    env = dict(os.environ, ENVDAG_PLAN=plan)
    t0 = time.monotonic()
    proc = subprocess.run(
        unshare + ["sh", str(inner)],
        env=env, capture_output=True, text=True, timeout=timeout,
    )
    run_ms = int((time.monotonic() - t0) * 1000)

    if proc.returncode == INFRA_EXIT:
        shutil.rmtree(staging)
        raise RuntimeError(f"infra failure (mount setup):\n{proc.stderr}")

    t1 = time.monotonic()
    layer_hash = hash_tree(upper)
    node_id = hashlib.sha256(f"{parent_id}:{layer_hash}".encode()).hexdigest()[:12]

    if node_path(node_id).exists():
        # Content-addressed dedup: identical resulting state already exists.
        shutil.rmtree(staging)
        set_head(node_id)
        node = load_node(node_id)
        node["deduped"] = True
        return node

    files_changed = sum(1 for p in upper.rglob("*") if not p.is_dir())
    layer_dst = STORE / "layers" / layer_hash
    if not layer_dst.exists():
        shutil.move(upper, layer_dst)
    shutil.rmtree(staging)
    commit_ms = int((time.monotonic() - t1) * 1000)

    pure = not net
    node = {
        "id": node_id,
        "parent": parent_id,
        "layer": layer_hash,
        "plan": plan,
        "band": {"net": net},
        "pure": pure,
        "tainted": (not pure) or parent["tainted"],
        "outcome": {"exit": proc.returncode, "run_ms": run_ms, "commit_ms": commit_ms},
        "files_changed": files_changed,
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    save_node(node)
    (STORE / "logs" / f"{node_id}.log").write_text(
        f"$ {plan}\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
    )
    set_head(node_id)
    node["deduped"] = False
    return node


def node_log(node_id):
    return (STORE / "logs" / f"{node_id}.log").read_text()


def cmd_run(args):
    try:
        node = execute_plan(
            args.parent or get_head(), args.plan, net=args.net, timeout=args.timeout,
        )
    except RuntimeError as err:
        sys.exit(str(err))
    if node["deduped"]:
        print(f"dedup: state already exists as node {node['id']}", file=sys.stderr)
    else:
        status = "ok" if node["outcome"]["exit"] == 0 else \
            f"FAILED exit={node['outcome']['exit']}"
        print(f"[{node['id']}] {status}  {node['files_changed']} files  "
              f"{node['outcome']['run_ms']}ms  "
              f"band={'net' if args.net else 'pure'}", file=sys.stderr)
    print(node["id"])


def cmd_tree(args):
    nodes = {n["id"]: n for n in all_nodes()}
    children = {}
    roots = []
    for n in nodes.values():
        if n["parent"]:
            children.setdefault(n["parent"], []).append(n["id"])
        else:
            roots.append(n["id"])
    head = get_head()

    def render(node_id, prefix, is_last):
        n = nodes[node_id]
        mark = "" if n["parent"] is None else ("└─ " if is_last else "├─ ")
        badge = "✓" if n["outcome"]["exit"] == 0 else "✗"
        band = "⚡net" if n["band"]["net"] else "pure"
        taint = " tainted" if n["tainted"] else ""
        at_head = "  ← HEAD" if node_id == head else ""
        plan = n["plan"] if len(n["plan"]) <= 60 else n["plan"][:57] + "..."
        print(f"{prefix}{mark}{badge} {node_id} [{band}{taint}] {plan}{at_head}")
        kids = sorted(children.get(node_id, []), key=lambda i: nodes[i]["created"])
        ext = "" if n["parent"] is None else ("   " if is_last else "│  ")
        for i, kid in enumerate(kids):
            render(kid, prefix + ext, i == len(kids) - 1)

    for root in roots:
        render(root, "", True)


def cmd_diff(args):
    node = load_node(args.node)
    if not node["layer"]:
        print("<root node: no delta>")
        return
    layer = STORE / "layers" / node["layer"]
    for path in sorted(layer.rglob("*")):
        rel = path.relative_to(layer).as_posix()
        st = path.lstat()
        if stat.S_ISCHR(st.st_mode) and st.st_rdev == 0:
            print(f"D {rel}")
        elif path.is_file() or path.is_symlink():
            print(f"M {rel}")


def cmd_show(args):
    print(json.dumps(load_node(args.node), indent=2))


def cmd_log(args):
    print((STORE / "logs" / f"{args.node}.log").read_text())


def materialize_node(node_id, dest):
    """Flatten a node's full state into a plain directory."""
    dst = Path(dest)
    dst.mkdir(parents=True, exist_ok=True)
    chain = list(reversed(ancestor_chain(node_id)))  # oldest first
    shutil.copytree(STORE / "base", dst, symlinks=True, dirs_exist_ok=True)
    for node in chain:
        if not node["layer"]:
            continue
        layer = STORE / "layers" / node["layer"]
        for path in sorted(layer.rglob("*")):
            rel = path.relative_to(layer)
            target = dst / rel
            st = path.lstat()
            if stat.S_ISCHR(st.st_mode) and st.st_rdev == 0:
                if target.is_dir():
                    shutil.rmtree(target, ignore_errors=True)
                else:
                    target.unlink(missing_ok=True)
            elif path.is_dir():
                target.mkdir(exist_ok=True)
            elif path.is_symlink():
                target.unlink(missing_ok=True)
                target.symlink_to(os.readlink(path))
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
    return dst


def cmd_materialize(args):
    print(materialize_node(args.node, args.dest))


def main():
    p = argparse.ArgumentParser(prog="envdag")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create root node from a base directory")
    s.add_argument("basedir")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("run", help="fork parent, run plan in band, commit child")
    s.add_argument("plan")
    s.add_argument("-p", "--parent", help="parent node id (default: HEAD)")
    s.add_argument("--net", action="store_true",
                   help="allow network (marks node impure + subtree tainted)")
    s.add_argument("--timeout", type=int, default=120)
    s.set_defaults(fn=cmd_run)

    for name, fn in [("tree", cmd_tree)]:
        s = sub.add_parser(name)
        s.set_defaults(fn=fn)

    for name, fn in [("diff", cmd_diff), ("show", cmd_show), ("log", cmd_log)]:
        s = sub.add_parser(name)
        s.add_argument("node")
        s.set_defaults(fn=fn)

    s = sub.add_parser("materialize", help="flatten node state to a directory")
    s.add_argument("node")
    s.add_argument("dest")
    s.set_defaults(fn=cmd_materialize)

    args = p.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
