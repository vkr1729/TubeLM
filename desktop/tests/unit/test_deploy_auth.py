"""gh-pages deploy pushes as the repo owner and fails loudly (stale-feed regression)."""
import logging
import subprocess
from types import SimpleNamespace

import main
import web_reader

_REAL_DEPLOY = web_reader.deploy_to_gh_pages
_TOKEN = "gho_test_token_value"


def test_github_owner_parsing():
    assert web_reader._github_owner("https://github.com/vkr1729/TubeLM.git") == "vkr1729"
    assert web_reader._github_owner("https://someone@github.com/vkr1729/TubeLM.git") == "vkr1729"
    assert web_reader._github_owner("git@github.com:vkr1729/TubeLM.git") is None


def test_push_env_clears_inherited_helpers_and_keeps_token_out_of_config():
    env = web_reader._git_push_env(_TOKEN)
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_CONFIG_KEY_0"] == "credential.helper" and env["GIT_CONFIG_VALUE_0"] == ""
    assert env["TUBELM_GH_PAGES_TOKEN"] == _TOKEN
    assert _TOKEN not in env["GIT_CONFIG_VALUE_1"]
    assert "GIT_CONFIG_COUNT" not in web_reader._git_push_env(None)


def _fake_run_factory(calls, push_returncode):
    def fake_run(cmd, *args, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[:3] == ["gh", "auth", "token"] or cmd[1:3] == ["auth", "token"]:
            return SimpleNamespace(returncode=0, stdout=_TOKEN + "\n", stderr="")
        if cmd[:2] == ["git", "push"]:
            return SimpleNamespace(returncode=push_returncode, stdout="", stderr="remote: denied")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    return fake_run


def _site(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("<html></html>")
    return site


def test_deploy_pushes_as_owner_without_token_in_argv(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(web_reader, "deploy_to_gh_pages", _REAL_DEPLOY)
    monkeypatch.setattr(web_reader.shutil, "which", lambda name: name)
    calls = []
    monkeypatch.setattr(web_reader.subprocess, "run", _fake_run_factory(calls, 0))
    caplog.set_level(logging.INFO, logger=web_reader.logger.name)

    assert web_reader.deploy_to_gh_pages(_site(tmp_path)) is True

    token_call = next(c for c in calls if c[0][1:3] == ["auth", "token"])
    assert token_call[0][-1] == "vkr1729"
    push_cmd, push_kwargs = next(c for c in calls if c[0][:2] == ["git", "push"])
    assert _TOKEN not in " ".join(push_cmd)
    assert push_kwargs["env"]["TUBELM_GH_PAGES_TOKEN"] == _TOKEN
    assert _TOKEN not in caplog.text


def test_deploy_failure_is_logged_as_error(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(web_reader, "deploy_to_gh_pages", _REAL_DEPLOY)
    monkeypatch.setattr(web_reader.shutil, "which", lambda name: name)
    monkeypatch.setattr(web_reader.subprocess, "run", _fake_run_factory([], 128))
    caplog.set_level(logging.INFO, logger=web_reader.logger.name)

    assert web_reader.deploy_to_gh_pages(_site(tmp_path)) is False
    assert any(r.levelno == logging.ERROR and "gh-pages" in r.getMessage() for r in caplog.records)


def test_deploy_timeout_returns_false(tmp_path, monkeypatch):
    monkeypatch.setattr(web_reader, "deploy_to_gh_pages", _REAL_DEPLOY)
    monkeypatch.setattr(web_reader.shutil, "which", lambda name: name)
    base = _fake_run_factory([], 0)

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "push"]:
            raise subprocess.TimeoutExpired(cmd, 300)
        return base(cmd, *args, **kwargs)

    monkeypatch.setattr(web_reader.subprocess, "run", fake_run)
    assert web_reader.deploy_to_gh_pages(_site(tmp_path)) is False


def test_build_and_deploy_reader_flags_failed_deploy(monkeypatch):
    monkeypatch.setattr(web_reader, "build_reader_site", lambda *a, **k: None)
    monkeypatch.setattr(web_reader, "deploy_to_gh_pages", lambda *a, **k: False)
    cfg = SimpleNamespace(sources_file="sources.json", compress_audio=False, deploy_to_gh_pages=True)
    monkeypatch.setattr(main, "_reader_deploy_failed", False)

    assert main._build_and_deploy_reader(cfg) is False
    assert main._reader_deploy_failed is True


def test_build_and_deploy_reader_flags_build_crash(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("build failed")

    monkeypatch.setattr(web_reader, "build_reader_site", boom)
    cfg = SimpleNamespace(sources_file="sources.json", compress_audio=False, deploy_to_gh_pages=True)
    monkeypatch.setattr(main, "_reader_deploy_failed", False)
    try:
        main._build_and_deploy_reader(cfg)
    except RuntimeError:
        pass
    assert main._reader_deploy_failed is True
