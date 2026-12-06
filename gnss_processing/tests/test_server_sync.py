"""
Tests of utils/server_sync.py (D-124): the copy of server results to this computer.

The ssh calls are replaced by functions that return a listing and a tar stream
made here, so the tests need no server.  They check that only new or changed
files are copied, that nothing is deleted, and that a bad listing or tar member
cannot write outside the local folder.
"""

from __future__ import annotations

import io
import os
import tarfile
from pathlib import Path

import pytest
import yaml
from utils import server_sync as ss

CONFIG = {
    "ssh_command": ["ssh"],
    "servers": {
        "lab": {
            "ssh_target": "me@server.example",
            "jump_host": "me@jump.example",
            "remote_outputs": "gnss_outputs",
            "folders": ["reports", "tracking"],
            "local_subdir": "lab",
            "min_free_gb": 0,
        }
    },
}


def write_config(tmp_path, data=CONFIG) -> Path:
    path = tmp_path / "server_sync.yml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def config(tmp_path) -> ss.ServerConfig:
    return ss.load_config("lab", write_config(tmp_path))


def listing(files: dict[str, tuple[bytes, float]]) -> bytes:
    """The bytes that `find -printf '%s\\t%T@\\t%p\\0'` gives for these files."""
    return b"".join(f"{len(data)}\t{mtime:.6f}\t{path}".encode() + b"\0"
                    for path, (data, mtime) in files.items())


def tar_bytes(files: dict[str, tuple[bytes, float]], extra: list[tarfile.TarInfo] | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for path, (data, mtime) in files.items():
            info = tarfile.TarInfo(path)
            info.size = len(data)
            info.mtime = int(mtime)
            tar.addfile(info, io.BytesIO(data))
        for info in extra or []:
            tar.addfile(info, io.BytesIO(b"x" * info.size) if info.size else None)
    return buf.getvalue()


class FakeServer:
    """Stands in for the two ssh calls.  It records which names the fetch asked for."""

    def __init__(self, files):
        self.files = files
        self.asked: list[list[str]] = []

    def lister(self, cfg):
        return listing(self.files)

    def fetcher(self, cfg, names, dest):
        self.asked.append(list(names))
        stream = io.BytesIO(tar_bytes({n: self.files[n] for n in names}))
        return ss.extract_stream(stream, dest, names)


SERVER_FILES = {
    "reports/exp/run1/report.pdf": (b"pdf-1", 1_700_000_000.0),
    "reports/exp/run1/figures/01/a.png": (b"png", 1_700_000_010.0),
    "tracking/exp/l1_a1_GPS_L1CA.h5": (b"h5-data", 1_700_000_020.0),
}


def test_config_is_read_and_checked(tmp_path):
    cfg = config(tmp_path)
    assert cfg.folders == ("reports", "tracking")
    assert cfg.jump_host == "me@jump.example"
    cmd = ss.listing_command(cfg)
    assert cmd[:4] == ["ssh", "-J", "me@jump.example", "me@server.example"]
    assert "cd gnss_outputs" in cmd[-1] and "find" in cmd[-1]
    assert ss.fetch_command(cfg)[-1].endswith("tar -cf - --null -T -")


@pytest.mark.parametrize("key, value, text", [
    ("folders", ["../etc"], "folders"),
    ("folders", [], "folders"),
    ("local_subdir", "/abs", "local_subdir"),
    ("ssh_target", "no-user-part", "ssh_target"),
    ("min_free_gb", -1, "min_free_gb"),
])
def test_bad_config_values_are_refused(tmp_path, key, value, text):
    data = yaml.safe_load(yaml.safe_dump(CONFIG))
    data["servers"]["lab"][key] = value
    with pytest.raises(ss.SyncError, match=text):
        ss.load_config("lab", write_config(tmp_path, data))


def test_unknown_server_is_refused(tmp_path):
    with pytest.raises(ss.SyncError, match="no server 'other'"):
        ss.load_config("other", write_config(tmp_path))


def test_listing_outside_the_folders_is_refused():
    with pytest.raises(ss.SyncError, match="outside"):
        ss.parse_listing(listing({"tmp_join/x.sc8": (b"x", 1.0)}), ["reports"])
    with pytest.raises(ss.SyncError, match="outside"):
        ss.parse_listing(listing({"reports/../../x": (b"x", 1.0)}), ["reports"])


def test_first_pull_copies_all_and_keeps_the_server_time(tmp_path):
    cfg = config(tmp_path)
    server = FakeServer(SERVER_FILES)
    copied = ss.pull(cfg, tmp_path / "out", lister=server.lister, fetcher=server.fetcher, say=lambda _t: None)
    assert len(copied) == 3
    dest = tmp_path / "out" / "lab"
    for path, (data, mtime) in SERVER_FILES.items():
        assert (dest / path).read_bytes() == data
        assert abs((dest / path).stat().st_mtime - mtime) <= 1
    assert "copied 3 of 3" in (dest / ss.LOG_NAME).read_text(encoding="utf-8")


def test_second_pull_copies_only_new_and_changed_and_deletes_nothing(tmp_path):
    cfg = config(tmp_path)
    out = tmp_path / "out"
    ss.pull(cfg, out, lister=FakeServer(SERVER_FILES).lister,
            fetcher=FakeServer(SERVER_FILES).fetcher, say=lambda _t: None)
    local_only = out / "lab" / "reports" / "my_notes.txt"
    local_only.write_text("keep me", encoding="utf-8")

    changed = dict(SERVER_FILES)
    changed["reports/exp/run1/report.pdf"] = (b"pdf-2-longer", 1_700_000_500.0)  # rewritten on the server
    changed["reports/exp/run2/report.pdf"] = (b"new", 1_700_000_600.0)           # a new run
    del changed["tracking/exp/l1_a1_GPS_L1CA.h5"]                                # removed on the server
    server = FakeServer(changed)
    copied = ss.pull(cfg, out, lister=server.lister, fetcher=server.fetcher, say=lambda _t: None)

    assert [f.path for f in copied] == ["reports/exp/run1/report.pdf", "reports/exp/run2/report.pdf"]
    assert server.asked == [["reports/exp/run1/report.pdf", "reports/exp/run2/report.pdf"]]
    assert (out / "lab" / "reports/exp/run1/report.pdf").read_bytes() == b"pdf-2-longer"
    assert (out / "lab" / "tracking/exp/l1_a1_GPS_L1CA.h5").exists()  # never deleted here
    assert local_only.read_text(encoding="utf-8") == "keep me"


def test_dry_run_copies_nothing(tmp_path):
    cfg = config(tmp_path)
    server = FakeServer(SERVER_FILES)
    todo = ss.pull(cfg, tmp_path / "out", dry_run=True, lister=server.lister,
                   fetcher=server.fetcher, say=lambda _t: None)
    assert len(todo) == 3
    assert server.asked == []
    assert not (tmp_path / "out" / "lab").exists()


def test_same_size_older_server_file_is_not_copied_again(tmp_path):
    path = "reports/a.txt"
    local = tmp_path / "lab" / path
    local.parent.mkdir(parents=True)
    local.write_bytes(b"abc")
    os.utime(local, (2_000_000_000, 2_000_000_000))
    remote = {path: ss.RemoteFile(path, 3, 2_000_000_001.0)}
    assert ss.plan_copies(remote, ss.local_index(tmp_path / "lab")) == []


def test_extract_skips_members_not_asked_for_and_unsafe_members(tmp_path):
    link = tarfile.TarInfo("reports/link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    escape = tarfile.TarInfo("../escape.txt")
    escape.size = 1
    data = tar_bytes({"reports/ok.txt": (b"ok", 1.0), "reports/extra.txt": (b"no", 1.0)}, [link, escape])
    count, total = ss.extract_stream(io.BytesIO(data), tmp_path / "dest",
                                     ["reports/ok.txt", "reports/link", "../escape.txt"])
    assert (count, total) == (1, 2)
    assert (tmp_path / "dest" / "reports" / "ok.txt").read_bytes() == b"ok"
    assert not (tmp_path / "dest" / "reports" / "extra.txt").exists()
    assert not (tmp_path / "dest" / "reports" / "link").exists()
    assert not (tmp_path / "escape.txt").exists()


def test_too_little_free_space_stops_before_the_copy(tmp_path):
    data = yaml.safe_load(yaml.safe_dump(CONFIG))
    data["servers"]["lab"]["min_free_gb"] = 1e9  # more than any disk
    cfg = ss.load_config("lab", write_config(tmp_path, data))
    server = FakeServer(SERVER_FILES)
    with pytest.raises(ss.SyncError, match="Not enough space"):
        ss.pull(cfg, tmp_path / "out", lister=server.lister, fetcher=server.fetcher, say=lambda _t: None)
    assert server.asked == []


def test_the_shipped_config_copies_the_rover_fixes():
    """The batch summary on the PC needs navigation/ (D-128) next to reports/ and tracking/."""
    cfg = ss.load_config("sense-process1")
    assert cfg.folders == ("reports", "tracking", "navigation")
