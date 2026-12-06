"""Обновление из git и перезапуск воркеров без systemctl. Git — во
временном репозитории, сигналы надзирателю подменены."""
import subprocess

import pytest

from test_ui import _login
from gateway import selfupdate


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True,
                   env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
                        "HOME": str(cwd), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"})


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """origin с коммитом и клон шлюза; APP_DIR указывает на клон."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "app.txt").write_text("v1")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "v1")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    monkeypatch.setattr(selfupdate, "APP_DIR", clone)
    return origin, clone


@pytest.fixture
def signals(monkeypatch):
    sent = []
    monkeypatch.setattr(selfupdate, "supervisor_pid", lambda: 4242)
    monkeypatch.setattr(selfupdate.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(selfupdate, "RESTART_DELAY_SEC", 0)
    return sent


def _commit(origin, name, text, msg):
    (origin / name).write_text(text)
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", msg)


def _wait(sent):
    import time
    for _ in range(50):
        if sent:
            return
        time.sleep(0.02)


def test_update_pulls_and_restarts(repos, signals, tmp_path, monkeypatch):
    origin, clone = repos
    _commit(origin, "app.txt", "v2", "v2")
    # пробный импорт в клоне не найдёт gateway — подменяем его успехом
    real_run = selfupdate._run
    monkeypatch.setattr(selfupdate, "_run", lambda argv, timeout: (
        subprocess.CompletedProcess(argv, 0, "", "") if "-c" in argv else real_run(argv, timeout)))
    result = selfupdate.update(tmp_path / "var")
    assert result["old"] != result["new"] and result["changed"] == ["app.txt"]
    assert (clone / "app.txt").read_text() == "v2"
    assert result["restarted"]
    _wait(signals)
    assert signals == [(4242, selfupdate.signal.SIGHUP)]


def test_update_nothing_new(repos, signals, tmp_path):
    result = selfupdate.update(tmp_path / "var")
    assert result["old"] == result["new"] and not result["restarted"]
    assert signals == []


def test_update_broken_code_rolls_back(repos, signals, tmp_path, monkeypatch):
    origin, clone = repos
    _commit(origin, "app.txt", "broken", "broken")
    real_run = selfupdate._run
    monkeypatch.setattr(selfupdate, "_run", lambda argv, timeout: (
        subprocess.CompletedProcess(argv, 1, "", "SyntaxError") if "-c" in argv
        else real_run(argv, timeout)))
    with pytest.raises(selfupdate.UpdateError, match="возвращён прежний коммит") as exc:
        selfupdate.update(tmp_path / "var")
    assert "SyntaxError" in exc.value.out
    assert (clone / "app.txt").read_text() == "v1"
    assert signals == []


def test_restart_needs_supervisor(monkeypatch):
    monkeypatch.setattr(selfupdate, "supervisor_pid", lambda: None)
    with pytest.raises(selfupdate.UpdateError, match="--workers"):
        selfupdate.restart("тест")


def test_ui_restart_button(client, signals):
    _login(client)
    r = client.get("/ui/settings")
    assert "Обновить из git" in r.text and "Перезапустить" in r.text
    r = client.post("/ui/system/restart", follow_redirects=True)
    assert "Воркеры заменяются" in r.text
    _wait(signals)
    assert signals == [(4242, selfupdate.signal.SIGHUP)]


def test_ui_without_workers(client, monkeypatch):
    monkeypatch.setattr(selfupdate, "supervisor_pid", lambda: None)
    _login(client)
    assert "без <span class=\"mono\">--workers</span>" in client.get("/ui/settings").text
    r = client.post("/ui/system/restart", follow_redirects=True)
    assert "systemctl restart" in r.text
