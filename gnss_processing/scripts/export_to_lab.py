#!/usr/bin/env python3
"""
Make the SeNSe Lab GitLab copy of gnss_processing, and push it in small steps
(D-117, D-118).

Run it on the development PC, from any folder of the HERON repository:

    python gnss_processing/scripts/export_to_lab.py build   # make the export branch
    python gnss_processing/scripts/export_to_lab.py plan    # show the push steps; push nothing
    python gnss_processing/scripts/export_to_lab.py push    # push the steps to GitLab

Why this script: the lab GitLab refuses a push bigger than 1 MiB.  The copy
therefore leaves out the files in `configs/lab_export.yml` and the saved
notebook outputs, and the push sends one commit at a time.

How `build` works:
1. `git subtree split` takes the history of the prefix folder from committed
   HERON work (uncommitted changes are not in it).
2. A bare clone in a temporary folder runs `git filter-branch` on that history.
   The clone keeps HERON's working tree out of it, so uncommitted HERON work
   never blocks the rewrite and is never changed.
3. The result comes back to HERON as the export branch.
All three steps are deterministic, so the same HERON history always gives the
same export commits.  A later export only adds commits on top.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "configs" / "lab_export.yml"
SPLIT_BRANCH = "lab-export"
TEMP_BRANCH_PREFIX = "export-step-"
TEMP_TAG_PREFIX = "export-part-"


@dataclass(frozen=True)
class ExportConfig:
    """The settings of `configs/lab_export.yml`."""

    prefix: str
    remote: str
    branch: str
    export_branch: str
    max_push_kib: int
    drop_paths: tuple[str, ...]
    strip_notebook_outputs: bool


def load_config(path: Path) -> ExportConfig:
    """Read and check the config.  Stop with the name of a missing or bad key."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"{path}: the file must be a YAML table.")
    try:
        cfg = ExportConfig(
            prefix=str(data["prefix"]), remote=str(data["remote"]), branch=str(data["branch"]),
            export_branch=str(data["export_branch"]), max_push_kib=int(data["max_push_kib"]),
            drop_paths=tuple(str(p) for p in data["drop_paths"] or ()),
            strip_notebook_outputs=bool(data["strip_notebook_outputs"]),
        )
    except KeyError as exc:
        raise SystemExit(f"{path}: missing key {exc}.") from exc
    if cfg.max_push_kib <= 0:
        raise SystemExit(f"{path}: max_push_kib must be more than 0.")
    return cfg


def git(*args: str, cwd: Path | None = None, input: bytes | None = None, check: bool = True) -> str:
    """Run git and return its standard output as text."""
    result = subprocess.run(["git", *args], cwd=cwd, input=input, capture_output=True, check=False)
    if check and result.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} failed:\n{result.stderr.decode(errors='replace')}")
    return result.stdout.decode(errors="replace").strip()


def heron_root() -> Path:
    """The top folder of the HERON repository that holds this script."""
    return Path(git("rev-parse", "--show-toplevel", cwd=REPO_ROOT.parent))


# ------------------------------------------------------------------ the filter

def strip_outputs(text: str) -> str:
    """
    Return the notebook JSON with no outputs and no execution counts.

    The format (indent 1, real Unicode, end-of-file newline) is the format that
    Jupyter writes.  A fixed format keeps the result the same on each export.
    """
    nb = json.loads(text)
    for cell in nb.get("cells", []):
        if cell.get("cell_type") == "code":
            cell["outputs"] = []
            cell["execution_count"] = None
    return json.dumps(nb, indent=1, ensure_ascii=False) + "\n"


def filter_index(cfg: ExportConfig) -> None:
    """
    Change the git index of one commit (filter-branch `--index-filter` step).

    It removes the dropped files and writes notebooks with no outputs.  It reads
    and writes only the index and the object store, never a working tree.
    """
    if cfg.drop_paths:
        git("rm", "-q", "--cached", "--ignore-unmatch", "--", *cfg.drop_paths)
    if not cfg.strip_notebook_outputs:
        return
    for line in git("ls-files", "-s", "--", "*.ipynb").splitlines():
        meta, path = line.split("\t", 1)
        mode, sha, _stage = meta.split()
        original = git("cat-file", "blob", sha)
        try:
            stripped = strip_outputs(original)
        except ValueError:
            continue  # not valid JSON: keep the file as it is
        new_sha = git("hash-object", "-w", "--stdin", input=stripped.encode("utf-8"))
        if new_sha != sha:
            git("update-index", "--cacheinfo", f"{mode},{new_sha},{path}")


def build(cfg: ExportConfig, config_path: Path) -> None:
    """Make the export branch in HERON (see the module docstring)."""
    root = heron_root()
    print(f"Split '{cfg.prefix}' into {SPLIT_BRANCH} (this reads all HERON history; it can take minutes)...")
    # Print the tip and move the branch ourselves: `-b` fails when the branch exists.
    tip = git("subtree", "split", f"--prefix={cfg.prefix}", cwd=root).splitlines()[-1]
    git("branch", "-f", SPLIT_BRANCH, tip, cwd=root)

    with tempfile.TemporaryDirectory(prefix="lab-export-") as tmp:
        bare = Path(tmp) / "export.git"
        git("clone", "-q", "--bare", "--single-branch", "-b", SPLIT_BRANCH, str(root), str(bare))
        # filter-branch runs the filter through sh, so give it plain forward-slash paths.
        python = Path(sys.executable).as_posix()
        script = Path(__file__).resolve().as_posix()
        command = " ".join(shlex.quote(p) for p in (python, script, "_filter-index",
                                                     "--config", Path(config_path).resolve().as_posix()))
        env = dict(os.environ, FILTER_BRANCH_SQUELCH_WARNING="1")
        print("Rewrite the history (drop the listed files, strip notebook outputs)...")
        result = subprocess.run(["git", "filter-branch", "-f", "--index-filter", command, "--prune-empty",
                                 SPLIT_BRANCH], cwd=bare, env=env, capture_output=True)
        if result.returncode != 0:
            raise SystemExit(f"filter-branch failed:\n{result.stderr.decode(errors='replace')}")
        git("fetch", "-q", str(bare), f"+{SPLIT_BRANCH}:{cfg.export_branch}", cwd=root)
    count = git("rev-list", "--count", cfg.export_branch, cwd=root)
    print(f"Done: {cfg.export_branch} has {count} commits, tip {git('rev-parse', '--short', cfg.export_branch, cwd=root)}.")


# ------------------------------------------------------------------ the push

def remote_tips(cfg: ExportConfig, root: Path) -> dict[str, str]:
    """Branch name -> commit of every branch on the GitLab project."""
    tips = {}
    for line in git("ls-remote", "--heads", cfg.remote, cwd=root).splitlines():
        sha, ref = line.split("\t")
        tips[ref.removeprefix("refs/heads/")] = sha
    return tips


def pack_kib(root: Path, commit: str, known: list[str]) -> float:
    """Size, in KiB, of the pack that a push of `commit` sends when the server has `known`."""
    spec = "\n".join([commit, *(f"^{k}" for k in known)]) + "\n"
    result = subprocess.run(["git", "pack-objects", "--revs", "--thin", "--stdout", "-q"],
                            cwd=root, input=spec.encode(), capture_output=True, check=True)
    return len(result.stdout) / 1024


def split_object(root: Path, obj: str, known: list[str], limit: float) -> list[tuple[str, float]]:
    """
    Parts that let one too-big commit or tree go up in packs under `limit`.

    Returns `(object, KiB)` items in push order; the last item is `obj` itself.
    Why it works: git can push a tag that points to a tree or a file.  The
    server then has those objects, and the next pack leaves them out.  Order:
    first each subfolder (split again when it is too big), then the largest
    files of this folder, until the rest fits.  One file bigger than the limit
    cannot be split; that stops the plan with its name.
    """
    known = list(known)
    parts: list[tuple[str, float]] = []
    kib = pack_kib(root, obj, known)
    if kib <= limit:
        return [(obj, kib)]
    kind = git("cat-file", "-t", obj, cwd=root)
    if kind == "commit":
        tree = git("rev-parse", f"{obj}^{{tree}}", cwd=root)
        parts += split_object(root, tree, known, limit)
    elif kind == "tree":
        entries = [line.split(maxsplit=3) for line in git("ls-tree", "-l", obj, cwd=root).splitlines()]
        for _mode, etype, sha, _rest in entries:
            if etype == "tree" and pack_kib(root, obj, known) > limit:
                for part in split_object(root, sha, known, limit):
                    parts.append(part)
                    known.append(part[0])
        blobs = sorted(((int(e[3].split(maxsplit=1)[0]), e[2], e[3].split(maxsplit=1)[1])
                        for e in entries if e[1] == "blob"), reverse=True)
        for _size, sha, name in blobs:
            if pack_kib(root, obj, known) <= limit:
                break
            blob_kib = pack_kib(root, sha, known)
            if blob_kib > limit:
                raise SystemExit(f"the file '{name}' alone is {blob_kib:.0f} KiB, over the limit. "
                                 "Add it to drop_paths (only before the first push).")
            parts.append((sha, blob_kib))
            known.append(sha)
    else:
        raise SystemExit(f"object {obj} ({kind}) alone is {kib:.0f} KiB, over the limit.")
    known += [p[0] for p in parts if p[0] not in known]
    parts.append((obj, pack_kib(root, obj, known)))
    return parts


def plan_steps(cfg: ExportConfig, root: Path, tips: dict[str, str]) -> list[tuple[str, str, float]]:
    """
    The push steps: `(object, ref, KiB)`, in order, for what GitLab does not have.

    Why the temporary branches: a merge brings in a side line of commits.  Those
    commits are not on the line of `main`, so they go to their own branch on the
    server first.  Each branch is a fast-forward of itself, and the server keeps
    every pushed commit reachable, so each pack holds only the new objects.
    A commit over the limit is sent in parts under temporary tags first
    (`split_object`).
    """
    # Only server commits that this repository has can limit the packs.
    have = [sha for sha in tips.values()
            if subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=root,
                              capture_output=True).returncode == 0]
    exclude = [f"^{sha}" for sha in have]
    commits = git("rev-list", "--reverse", "--topo-order", cfg.export_branch, *exclude, cwd=root).split()
    known = list(have)
    branch_tip: dict[str, str] = {b: s for b, s in tips.items() if s in have}
    steps = []
    for commit in commits:
        parents = git("rev-list", "--parents", "-n", "1", commit, cwd=root).split()[1:]
        # Use a branch whose tip is a parent of this commit (a fast-forward), else a new one.
        branch = next((b for b, t in branch_tip.items() if t in parents), None)
        if branch is None:
            branch = cfg.branch if cfg.branch not in branch_tip else f"{TEMP_BRANCH_PREFIX}{len(branch_tip)}"
        parts = split_object(root, commit, known, cfg.max_push_kib)
        for obj, kib in parts[:-1]:
            steps.append((obj, f"refs/tags/{TEMP_TAG_PREFIX}{len(steps)}", kib))
            known.append(obj)
        steps.append((commit, f"refs/heads/{branch}", parts[-1][1]))
        branch_tip[branch] = commit
        known.append(commit)
    return steps


def push(cfg: ExportConfig, *, dry_run: bool) -> None:
    """Push the export branch in steps under `max_push_kib`, then move `branch` to its tip."""
    root = heron_root()
    tips = remote_tips(cfg, root)
    steps = plan_steps(cfg, root, tips)
    too_big = [(c, k) for c, _b, k in steps if k > cfg.max_push_kib]
    for obj, ref, kib in steps:
        mark = "  TOO BIG" if kib > cfg.max_push_kib else ""
        label = (git("log", "-1", "--format=%h %s", obj, cwd=root)[:70] if ref.startswith("refs/heads/")
                 else f"  part {obj[:9]} ({git('cat-file', '-t', obj, cwd=root)})")
        print(f"{label:<72}-> {ref.split('/', 2)[2]:<16}{kib:8.0f} KiB{mark}")
    print(f"{len(steps)} step(s); largest {max((k for *_, k in steps), default=0):.0f} KiB; limit {cfg.max_push_kib} KiB.")
    if too_big:
        raise SystemExit(f"{len(too_big)} step(s) are over the limit. Add their large files to drop_paths "
                         "only before the first push, or ask the lab to raise the GitLab push limit.")
    if dry_run or not steps:
        return
    for number, (obj, ref, kib) in enumerate(steps, 1):
        print(f"[{number}/{len(steps)}] push {obj[:9]} -> {ref} ({kib:.0f} KiB)", flush=True)
        result = subprocess.run(["git", "push", "-q", "--no-verify", cfg.remote, f"{obj}:{ref}"], cwd=root)
        if result.returncode != 0:
            raise SystemExit("Push failed. Fix the cause and run the same command again; it continues "
                             "from the commits that GitLab has.")
    tip = git("rev-parse", cfg.export_branch, cwd=root)
    if remote_tips(cfg, root).get(cfg.branch) != tip:
        subprocess.run(["git", "push", "-q", cfg.remote, f"{tip}:refs/heads/{cfg.branch}"], cwd=root, check=True)
    # Remove the temporary branches and tags.  Their objects stay: main reaches them.
    temp_refs = [line.split("\t")[1] for line in git("ls-remote", cfg.remote, cwd=root).splitlines()
                 if f"/{TEMP_BRANCH_PREFIX}" in line or f"/{TEMP_TAG_PREFIX}" in line]
    if temp_refs:
        subprocess.run(["git", "push", "-q", cfg.remote, "--delete", *temp_refs], cwd=root, check=True)
    print(f"Done: {cfg.remote}/{cfg.branch} is at {tip[:9]}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=("build", "plan", "push", "_filter-index"))
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    cfg = load_config(args.config)
    if args.action == "_filter-index":
        filter_index(cfg)
    elif args.action == "build":
        build(cfg, args.config)
    else:
        push(cfg, dry_run=args.action == "plan")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
