from __future__ import annotations

import importlib.util
from pathlib import Path

from fastapi.testclient import TestClient


def test_original_path_restored() -> None:
    spec = importlib.util.spec_from_file_location("vercel_index", Path(__file__).parents[1] / "api" / "index.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    c = TestClient(mod.app)
    r = c.get("/api/index?__path=health")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    assert c.get("/api/index?__path=nope").status_code == 404
