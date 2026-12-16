"""
Tests of scripts/export_to_lab.py (D-118): the notebook output strip and the
config check.  The git steps need a real repository and the GitLab server, so
they are checked by hand (`export_to_lab.py plan`).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "export_to_lab.py"
spec = importlib.util.spec_from_file_location("export_to_lab", SCRIPT)
export = importlib.util.module_from_spec(spec)
# A dataclass looks up its module in sys.modules while the module loads.
sys.modules["export_to_lab"] = export
spec.loader.exec_module(export)


def test_strip_outputs_clears_code_cells_and_is_stable():
    nb = {"cells": [
        {"cell_type": "code", "execution_count": 3, "outputs": [{"output_type": "stream", "text": ["x"]}],
         "source": ["print('é')"], "metadata": {}},
        {"cell_type": "markdown", "source": ["# Title"], "metadata": {}},
    ], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
    once = export.strip_outputs(json.dumps(nb))
    cell = json.loads(once)["cells"][0]
    assert cell["outputs"] == [] and cell["execution_count"] is None
    assert "é" in once and once.endswith("\n")
    # The same input always gives the same text, so the export commits stay the same.
    assert export.strip_outputs(once) == once


def test_the_shipped_config_is_valid():
    cfg = export.load_config(export.DEFAULT_CONFIG)
    assert cfg.max_push_kib < 1024
    assert "tests/data/l5_flight_antenna_slice/l5_flight_antenna_first_1p5s.dat" in cfg.drop_paths


def test_missing_key_is_refused(tmp_path):
    path = tmp_path / "bad.yml"
    path.write_text("prefix: x\nremote: lab\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="missing key"):
        export.load_config(path)
