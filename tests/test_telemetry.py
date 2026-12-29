"""ONNX Runtime's official builds upload usage events to Microsoft unless this is set before it loads."""

import os
import subprocess
import sys

import pytest

from gateway.config import ROOT

# Fails if onnxruntime is imported while the opt-out is missing.
CODE = """
import importlib, os, sys
class Guard:
    def find_spec(self, name, path=None, target=None):
        if name == "onnxruntime":
            print("value", os.environ.get("ORT_DISABLE_TELEMETRY"))
            sys.exit(0)
sys.meta_path.insert(0, Guard())
importlib.import_module(sys.argv[1])
"""


@pytest.mark.parametrize(("given", "expected"), [(None, "1"), ("0", "0")])
@pytest.mark.parametrize("module", ["gateway.app", "gateway.scorer", "training.train"])
def test_telemetry_is_off_before_onnxruntime_loads(module, given, expected):
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    if given is not None:
        env["ORT_DISABLE_TELEMETRY"] = given
    p = subprocess.run([sys.executable, "-c", CODE, module], cwd=ROOT, env=env, capture_output=True, text=True)
    assert p.stdout.strip() == f"value {expected}", p.stderr
