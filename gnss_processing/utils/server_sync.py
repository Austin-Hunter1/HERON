"""
Copy the results of the lab server runs to this computer (D-124).

Why: the batches run on sense-process1 (D-117).  Their reports and tracking
files stay on the server, and a user had to copy them by hand with `scp`, which
copies everything again each time.  This module copies only the files that are
new or changed, into one fixed folder for each server, so the local copy stays
in step and keeps the server layout.

How it works:
1. One ssh call lists the files of the chosen folders on the server (path,
   size, modification time).
2. The module compares the list with the local copy.  A file is copied when it
   is missing here, has a different size, or is newer on the server.
3. A second ssh call sends only those files as one tar stream.  The module
   writes each file under the local folder and keeps its server time.

Rules that keep the data safe:
- It never deletes a file, on the server or here.
- It writes only the files that it asked for, and only inside the local folder.
- It stops before the copy when the local disk would have too little space.

The settings are in `configs/server_sync.yml`.  Command line:
    python -m utils.server_sync pull sense-process1 --dry-run   # list only
    python -m utils.server_sync pull sense-process1
"""

from __future__ import annotations

import argparse
import shlex
import shutil
import subprocess
import sys
import tarfile
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import IO

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "configs" / "server_sync.yml"
MTIME_TOLERANCE_S = 2.0
"""A server file is "newer" only when its time is more than this after the local
one.  tar keeps whole seconds, and some disks round the time."""
LOG_NAME = "sync_log.txt"
"""File in the local folder that gets one line for each pull."""


class SyncError(ValueError):
    """The config is bad, or the server or the local disk is not as expected."""


@dataclass(frozen=True)
class ServerConfig:
    """One server of `configs/server_sync.yml`."""

    name: str
    ssh_command: tuple[str, ...]
    ssh_target: str
    jump_host: str | None
    remote_outputs: str
    folders: tuple[str, ...]
    local_subdir: str
    min_free_gb: float


@dataclass(frozen=True)
class RemoteFile:
    """One file on the server.  `path` is relative to `remote_outputs`, with "/"."""

    path: str
    size: int
    mtime: float


def _require(data: dict, key: str, where: str):
    if key not in data:
        raise SyncError(f"{where}: the key '{key}' is missing.")
    return data[key]


def _is_plain_relative(text: str) -> bool:
    """True for a relative path with no '..' part, so it cannot leave its root."""
    parts = PurePosixPath(text).parts
    return bool(parts) and not PurePosixPath(text).is_absolute() and ".." not in parts and "\\" not in text


def load_config(server: str, path: Path = DEFAULT_CONFIG) -> ServerConfig:
    """Read and check the settings of one server.  Stop with a clear message on a bad value."""
    if not Path(path).is_file():
        raise SyncError(f"Config file not found: {path}")
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    ssh_command = _require(data, "ssh_command", str(path))
    if not (isinstance(ssh_command, list) and ssh_command and all(isinstance(s, str) and s for s in ssh_command)):
        raise SyncError(f"{path}: 'ssh_command' must be a list of words, for example [ssh].")
    servers = _require(data, "servers", str(path)) or {}
    if server not in servers:
        raise SyncError(f"{path}: no server '{server}'. Known: {', '.join(sorted(servers)) or 'none'}.")
    s = servers[server] or {}
    where = f"{path}: servers.{server}"

    target = _require(s, "ssh_target", where)
    if not isinstance(target, str) or "@" not in target:
        raise SyncError(f"{where}: 'ssh_target' must be user@host, got {target!r}.")
    jump = s.get("jump_host")
    if jump is not None and (not isinstance(jump, str) or not jump):
        raise SyncError(f"{where}: 'jump_host' must be user@host or null, got {jump!r}.")
    remote = _require(s, "remote_outputs", where)
    if not isinstance(remote, str) or not remote.strip():
        raise SyncError(f"{where}: 'remote_outputs' must be a folder path.")
    folders = _require(s, "folders", where)
    if not (isinstance(folders, list) and folders and all(isinstance(f, str) and _is_plain_relative(f)
                                                          for f in folders)):
        raise SyncError(f"{where}: 'folders' must be a list of folder names under remote_outputs, got {folders!r}.")
    subdir = _require(s, "local_subdir", where)
    if not isinstance(subdir, str) or not _is_plain_relative(subdir):
        raise SyncError(f"{where}: 'local_subdir' must be a relative folder name, got {subdir!r}.")
    min_free = _require(s, "min_free_gb", where)
    if isinstance(min_free, bool) or not isinstance(min_free, (int, float)) or min_free < 0:
        raise SyncError(f"{where}: 'min_free_gb' must be a number of 0 or more, got {min_free!r}.")
    return ServerConfig(server, tuple(ssh_command), target, jump, remote, tuple(folders), subdir, float(min_free))


def _ssh_base(cfg: ServerConfig) -> list[str]:
    cmd = list(cfg.ssh_command)
    if cfg.jump_host:
        cmd += ["-J", cfg.jump_host]
    return cmd + [cfg.ssh_target]


def _remote_cd(cfg: ServerConfig) -> str:
    """`cd` to remote_outputs.  A relative path starts at the home folder, where ssh starts."""
    return f"cd {shlex.quote(cfg.remote_outputs)}"


def listing_command(cfg: ServerConfig) -> list[str]:
    """
    The ssh command that lists the files.  Each record is `size TAB mtime TAB
    path NUL`; NUL is the one character a file name cannot hold.  A missing
    folder gives no records, not an error, so a new server works at once.
    """
    folders = " ".join(shlex.quote(f) for f in cfg.folders)
    script = (f"{_remote_cd(cfg)} && for d in {folders}; do "
              "if [ -d \"$d\" ]; then find \"$d\" -type f -printf '%s\\t%T@\\t%p\\0'; fi; done")
    return _ssh_base(cfg) + [script]


def fetch_command(cfg: ServerConfig) -> list[str]:
    """The ssh command that sends the files named on its input (NUL-separated) as a tar stream."""
    return _ssh_base(cfg) + [f"{_remote_cd(cfg)} && tar -cf - --null -T -"]


def parse_listing(raw: bytes, folders: Iterable[str]) -> dict[str, RemoteFile]:
    """
    Turn the output of the listing command into files.  Refuse a path that is
    not inside one of the folders, so the server cannot make us write elsewhere.
    """
    allowed = tuple(folders)
    files: dict[str, RemoteFile] = {}
    for record in raw.split(b"\0"):
        if not record.strip():
            continue
        try:
            size_text, mtime_text, path_bytes = record.split(b"\t", 2)
            path = path_bytes.decode("utf-8").lstrip("\n")
            item = RemoteFile(path, int(size_text), float(mtime_text))
        except (ValueError, UnicodeDecodeError) as exc:
            raise SyncError(f"Cannot read a line of the server listing: {record[:200]!r}") from exc
        if not _is_plain_relative(path) or PurePosixPath(path).parts[0] not in allowed:
            raise SyncError(f"The server listing has a path outside the chosen folders: {path!r}")
        files[path] = item
    return files


def local_index(root: Path) -> dict[str, tuple[int, float]]:
    """Size and modification time of each file under `root`, by its "/" path relative to `root`."""
    index: dict[str, tuple[int, float]] = {}
    if not root.is_dir():
        return index
    for p in root.rglob("*"):
        if p.is_file():
            st = p.stat()
            index[p.relative_to(root).as_posix()] = (st.st_size, st.st_mtime)
    return index


def plan_copies(remote: dict[str, RemoteFile], local: dict[str, tuple[int, float]]) -> list[RemoteFile]:
    """The files to copy: missing here, a different size, or newer on the server.  Sorted by path."""
    todo = []
    for path, item in remote.items():
        have = local.get(path)
        if have is None or have[0] != item.size or item.mtime > have[1] + MTIME_TOLERANCE_S:
            todo.append(item)
    return sorted(todo, key=lambda f: f.path)


def extract_stream(stream: IO[bytes], dest: Path, wanted: Iterable[str]) -> tuple[int, int]:
    """
    Write the regular files of a tar stream that are in `wanted` under `dest`.

    Any other member (a file not asked for, a link, a path that leaves `dest`)
    is skipped.  The "data" filter of tarfile also refuses unsafe members.
    Return (files written, bytes written).
    """
    wanted_set = set(wanted)
    count = 0
    total = 0
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            name = member.name.removeprefix("./")
            if not member.isfile() or name not in wanted_set or not _is_plain_relative(name):
                continue
            member.name = name
            tar.extract(member, dest, filter="data")
            count += 1
            total += member.size
    return count, total


def _write_names(pipe: IO[bytes], names: list[str]) -> None:
    """Send the file names to the remote tar, then close its input so tar starts its end."""
    try:
        pipe.write(b"".join(n.encode("utf-8") + b"\0" for n in names))
    finally:
        pipe.close()


def _human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def run_listing(cfg: ServerConfig) -> bytes:
    """Run the listing command.  The user types the passwords in this terminal."""
    result = subprocess.run(listing_command(cfg), stdout=subprocess.PIPE)
    if result.returncode != 0:
        raise SyncError(f"The listing on {cfg.ssh_target} failed (ssh exit code {result.returncode}).")
    return result.stdout


def run_fetch(cfg: ServerConfig, names: list[str], dest: Path) -> tuple[int, int]:
    """Run the fetch command and write the files.  A thread feeds the names, so no pipe can block."""
    proc = subprocess.Popen(fetch_command(cfg), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdin is not None and proc.stdout is not None
    feeder = threading.Thread(target=_write_names, args=(proc.stdin, names), daemon=True)
    feeder.start()
    try:
        written = extract_stream(proc.stdout, dest, names)
    finally:
        proc.stdout.close()
        code = proc.wait()
        feeder.join(timeout=5)
    if code != 0:
        raise SyncError(f"The copy from {cfg.ssh_target} ended with ssh exit code {code}. "
                        "Run the pull again: it copies only what is still missing.")
    return written


def pull(cfg: ServerConfig, outputs_dir: Path, *, dry_run: bool = False,
         lister: Callable[[ServerConfig], bytes] = run_listing,
         fetcher: Callable[[ServerConfig, list[str], Path], tuple[int, int]] = run_fetch,
         say: Callable[[str], None] = print) -> list[RemoteFile]:
    """
    Copy the new and changed files of one server to `<outputs_dir>/<local_subdir>/`.
    Return the files that were (or, with `dry_run`, would be) copied.

    `lister` and `fetcher` run the ssh commands; the tests replace them.
    """
    dest = Path(outputs_dir) / cfg.local_subdir
    say(f"Server {cfg.name}: {cfg.ssh_target}:{cfg.remote_outputs}/{{{','.join(cfg.folders)}}}")
    say(f"Local folder: {dest}")
    remote = parse_listing(lister(cfg), cfg.folders)
    todo = plan_copies(remote, local_index(dest))
    need = sum(f.size for f in todo)
    say(f"Server files: {len(remote)}.  To copy: {len(todo)} ({_human(need)}).")
    for folder in cfg.folders:
        part = [f for f in todo if PurePosixPath(f.path).parts[0] == folder]
        if part:
            say(f"  {folder}: {len(part)} file(s), {_human(sum(f.size for f in part))}")
    if dry_run or not todo:
        if dry_run:
            for f in todo[:20]:
                say(f"    {f.path}")
            if len(todo) > 20:
                say(f"    ... and {len(todo) - 20} more")
        return todo

    dest.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(dest).free
    if free - need < cfg.min_free_gb * 1e9:
        raise SyncError(f"Not enough space: {_human(free)} free, the copy needs {_human(need)}, and "
                        f"min_free_gb is {cfg.min_free_gb:g}. Nothing was copied.")
    count, total = fetcher(cfg, [f.path for f in todo], dest)
    say(f"Copied {count} file(s), {_human(total)}.")
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(dest / LOG_NAME, "a", encoding="utf-8") as log:
        log.write(f"{stamp}\t{cfg.name}\tcopied {count} of {len(todo)} file(s), {total} bytes\n")
    if count < len(todo):
        say(f"WARNING: {len(todo) - count} file(s) did not arrive. Run the pull again.")
    return todo


def main(argv: list[str] | None = None) -> int:
    """Command line: `pull SERVER [--dry-run] [--config FILE] [--outputs DIR]`."""
    parser = argparse.ArgumentParser(prog="python -m utils.server_sync", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    p = sub.add_parser("pull", help="Copy the new and changed files of one server to this computer")
    p.add_argument("server", help="Server name in the config, for example sense-process1")
    p.add_argument("--dry-run", action="store_true", help="List what would be copied; copy nothing")
    p.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p.add_argument("--outputs", type=Path, help="Local outputs folder. Default: OUTPUTS_PATH from .env")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.server, args.config)
        if args.outputs is None:
            if str(REPO_ROOT) not in sys.path:
                sys.path.insert(0, str(REPO_ROOT))
            from utils import environment_variables as ev  # reads .env only when it is needed
            args.outputs = Path(ev.get_outputs_path())
        pull(cfg, args.outputs, dry_run=args.dry_run)
    except SyncError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
