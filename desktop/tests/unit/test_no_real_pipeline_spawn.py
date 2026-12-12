"""Regression: /api/run in tests must never spawn a real pipeline subprocess."""
import subprocess

import gui


def test_api_run_with_garbage_body_spawns_nothing(monkeypatch, tmp_path):
    import paths

    spawned = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a) or None)
    monkeypatch.setattr(paths, "get_pipeline_lock_file", lambda: tmp_path / "pipeline.lock")
    gui.app.config["TESTING"] = True
    with gui.app.test_client() as client:
        client.post("/api/run", data="not json", content_type="text/plain")
    gui.runner.is_running = False
    assert spawned == []
