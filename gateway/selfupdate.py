"""Обновление кода и перезапуск без `sudo systemctl restart`.

Юнит запускает uvicorn с --workers: родительский процесс-надзиратель
держит воркеров. По SIGHUP он заменяет их по одному — новый воркер
поднимается и проходит проверку готовности, только потом старый
дорабатывает начатые запросы и уходит. Шлюз не пропадает ни на секунду,
а если новый код не стартует, остаются старые воркеры.

Новый воркер — новый процесс: он заново импортирует код и заново читает
.env (поэтому в юните нет EnvironmentFile — переменные окружения,
выставленные systemd, перекрыли бы .env), ops.yaml, banks.yaml и
досевает Typst-шаблоны из файлов.

update(): git pull --ff-only, pip install при изменённом
requirements.txt, пробный импорт нового кода в отдельном процессе; если
импорт падает — откат на прежний коммит, перезапуска нет.
"""
import fcntl
import logging
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from .config import APP_DIR
from .logging_setup import audit_log

log = logging.getLogger(__name__)

GIT_TIMEOUT = 120
PIP_TIMEOUT = 600
IMPORT_TIMEOUT = 60
RESTART_DELAY_SEC = 1.0  # чтобы ответ на запрос успел уйти до замены воркера


class UpdateError(Exception):
    """Текст — для человека; out — вывод команд для показа в интерфейсе."""

    def __init__(self, text: str, out: str = ""):
        super().__init__(text)
        self.out = out


def _run(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=APP_DIR, capture_output=True, text=True,
                          timeout=timeout)


def _git(*args: str) -> subprocess.CompletedProcess:
    # без терминала: если git попросит пароль, пусть падает сразу, а не
    # висит до таймаута
    return subprocess.run(["git", "-C", str(APP_DIR), *args], cwd=APP_DIR,
                          capture_output=True, text=True, timeout=GIT_TIMEOUT,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})


def _head() -> str:
    r = _git("rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else ""


def head_info() -> dict:
    """Коммит на диске: {"hash", "subject", "date"}; пусто — не git."""
    r = _git("log", "-1", "--format=%h%x1f%s%x1f%ci")
    if r.returncode != 0 or not r.stdout.strip():
        return {}
    h, subject, date = r.stdout.strip().split("\x1f", 2)
    return {"hash": h, "subject": subject, "date": date[:16]}


# Коммит, с которого стартовал этот воркер: если на диске другой —
# код обновили, а процесс ещё старый.
try:
    RUNNING_HEAD = _head()
except (OSError, subprocess.SubprocessError):
    RUNNING_HEAD = ""


def supervisor_pid() -> int | None:
    """PID надзирателя uvicorn, если воркер запущен с --workers; иначе None.
    Без надзирателя родитель — systemd или оболочка, сигналить ему нельзя."""
    parent = multiprocessing.parent_process()
    if parent is None or parent.pid != os.getppid():
        return None
    return parent.pid


def can_restart() -> bool:
    return supervisor_pid() is not None


def restart(reason: str) -> None:
    """Плавная замена всех воркеров (SIGHUP надзирателю) через секунду."""
    pid = supervisor_pid()
    if pid is None:
        raise UpdateError("шлюз запущен без --workers — перезапуск только через"
                          " sudo systemctl restart docv-gateway")
    audit_log("gateway_restart", reason=reason)
    log.info("перезапуск воркеров", extra={"data": {"reason": reason, "supervisor": pid}})
    threading.Timer(RESTART_DELAY_SEC, os.kill, (pid, signal.SIGHUP)).start()


def update(var_dir: Path) -> dict:
    """git pull + зависимости + проверка импорта. -> {"old", "new", "changed",
    "out", "restarted"}. Сбой — UpdateError, код на диске прежний."""
    var_dir.mkdir(parents=True, exist_ok=True)
    with open(var_dir / "selfupdate.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise UpdateError("обновление уже идёт")
        return _update_locked()


def _update_locked() -> dict:
    out: list[str] = []

    def step(title: str, r: subprocess.CompletedProcess) -> None:
        out.append(f"$ {title}\n{r.stdout}{r.stderr}".rstrip())

    old = _head()
    if not old:
        raise UpdateError("каталог шлюза — не git-репозиторий")
    r = _git("pull", "--ff-only")
    step("git pull --ff-only", r)
    if r.returncode != 0:
        audit_log("gateway_update_failed", stage="git", old=old[:7])
        raise UpdateError("git pull не прошёл", "\n".join(out))
    new = _head()
    if new == old:
        return {"old": old[:7], "new": new[:7], "changed": [], "out": "\n".join(out),
                "restarted": False}

    changed = _git("diff", "--name-only", old, new).stdout.split()
    if "requirements.txt" in changed:
        r = _run([sys.executable, "-m", "pip", "install", "-q", "-r", "requirements.txt"],
                 PIP_TIMEOUT)
        step("pip install -r requirements.txt", r)
        if r.returncode != 0:
            _rollback(old, out)
            audit_log("gateway_update_failed", stage="pip", old=old[:7], new=new[:7])
            raise UpdateError("pip install не прошёл — возвращён прежний коммит",
                              "\n".join(out))

    r = _run([sys.executable, "-c", "import gateway.main"], IMPORT_TIMEOUT)
    step("пробный импорт gateway.main", r)
    if r.returncode != 0:
        _rollback(old, out)
        audit_log("gateway_update_failed", stage="import", old=old[:7], new=new[:7])
        raise UpdateError("новый код не импортируется — возвращён прежний коммит",
                          "\n".join(out))

    audit_log("gateway_updated", old=old[:7], new=new[:7], files=len(changed))
    restarted = can_restart()
    if restarted:
        restart(f"обновление {old[:7]} → {new[:7]}")
    return {"old": old[:7], "new": new[:7], "changed": changed,
            "out": "\n".join(out), "restarted": restarted}


def _rollback(old: str, out: list[str]) -> None:
    # --keep сохраняет незакоммиченные правки на сервере и не трогает .env/var
    r = _git("reset", "--keep", old)
    out.append(f"$ git reset --keep {old[:7]}\n{r.stdout}{r.stderr}".rstrip())
