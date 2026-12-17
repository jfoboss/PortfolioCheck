"""Остановка фоновых потоков при выходе: без terminate(), с общим сроком, без зависания финализации Python."""
import re
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, QThread

import widgets

SRC = Path(__file__).resolve().parents[1] / "src"


class StuckWorker(QThread):
    """Воркер, «висящий в сетевом запросе»: флаг прерывания не проверяет, ждёт, пока тест его не отпустит."""

    def __init__(self, release: threading.Event, parent=None):
        super().__init__(parent)
        self.release, self.terminated = release, False

    def run(self) -> None:
        self.release.wait(10)

    def terminate(self) -> None:          # noqa: D401 — фиксируем вызов, но не убиваем поток
        self.terminated = True


@pytest.fixture
def release():
    ev = threading.Event()
    yield ev
    ev.set()


@pytest.fixture(autouse=True)
def clean_stragglers():
    widgets._STRAGGLERS.clear()
    yield
    widgets._STRAGGLERS.clear()


def _started(w: QThread) -> QThread:
    w.start()
    for _ in range(200):
        if w.isRunning():
            break
        time.sleep(0.005)
    return w


def test_stuck_worker_parked_not_terminated(qapp, release):
    """Регресс: на macOS приложение зависало при выходе (spindump: Py_FinalizeEx → threading._shutdown →
    lock.release → __psynch_mutexwait, других потоков нет). closeEvent через 8 с вызывал QThread.terminate() —
    pthread_cancel срабатывал внутри ожидания блокировки Python, и её мьютекс оставался занятым навсегда.
    Теперь не успевший поток не убивается, а паркуется и дорабатывает сам."""
    w = _started(StuckWorker(release))
    left = widgets.stop_workers([w], 100)
    assert left == [w] and not w.terminated
    assert widgets.stragglers() == [w]
    release.set()
    assert w.wait(5000)
    assert widgets.stragglers() == []


def test_deadline_is_shared_not_per_worker(qapp, release):
    """Регресс: срок ожидания считался на каждый воркер по очереди (8 с × 10 воркеров — выход до 80 с с
    «вертушкой»). Теперь срок общий."""
    ws = [_started(StuckWorker(release)) for _ in range(4)]
    t0 = time.monotonic()
    left = widgets.stop_workers(ws, 300)
    assert time.monotonic() - t0 < 0.9
    assert set(left) == set(ws)
    release.set()
    for w in ws:
        assert w.wait(5000)


def test_parked_worker_detached_from_parent(qapp, release):
    """Запаркованный поток отвязывается от родителя (карточка, окно): иначе он уничтожится вместе с ним живым —
    abort() (SIGABRT)."""
    owner = QObject()
    w = _started(StuckWorker(release, owner))
    widgets.stop_workers([w], 50, interrupt=False)
    assert w.parent() is None
    del owner
    release.set()
    assert w.wait(5000)


def test_finished_worker_is_not_parked(qapp):
    class Quick(QThread):
        def run(self):
            while not self.isInterruptionRequested():
                time.sleep(0.01)
    w = _started(Quick())
    assert widgets.stop_workers([w], 3000) == []
    assert widgets.stragglers() == []


def test_exit_process_normal_and_with_stragglers(qapp, release, monkeypatch):
    """Без живых потоков — обычный sys.exit; с живыми — os._exit (финализация Python ждала бы их)."""
    with pytest.raises(SystemExit) as e:
        widgets.exit_process(3)
    assert e.value.code == 3

    class HardExit(Exception):
        pass

    def fake_exit(code):
        raise HardExit(code)
    import os
    monkeypatch.setattr(os, "_exit", fake_exit)
    w = _started(StuckWorker(release))
    widgets.stop_workers([w], 50)
    with pytest.raises(HardExit) as e:
        widgets.exit_process(0)
    assert e.value.args == (0,)
    release.set()
    assert w.wait(5000)


def test_no_thread_terminate_in_sources():
    """Регресс: QThread.terminate() вешает выход (см. выше) — в коде программы его быть не должно."""
    hits = [f"{p.relative_to(SRC)}:{i}" for p in SRC.rglob("*.py")
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            if re.search(r"\.terminate\(\)", line.split("#")[0])]
    assert hits == []
