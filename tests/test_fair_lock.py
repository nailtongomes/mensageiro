"""Lock de escrita do SQLite: justo (FIFO), reentrante e com timeout."""

from __future__ import annotations

import threading
import time

import pytest

from mensageiro.db import FairLock


def test_reentrant_and_release_by_owner_only():
    lock = FairLock()
    assert lock.acquire() and lock.acquire()
    lock.release()
    other: list[bool] = []
    t = threading.Thread(target=lambda: other.append(lock.acquire(timeout=0.05)))
    t.start()
    t.join()
    assert other == [False]  # ainda preso pela primeira aquisição
    lock.release()
    with pytest.raises(RuntimeError):
        lock.release()


def test_waiters_enter_in_arrival_order():
    lock = FairLock()
    order: list[int] = []
    lock.acquire()
    threads = []
    for i in range(5):
        t = threading.Thread(target=lambda i=i: (lock.acquire(), order.append(i), lock.release()))
        t.start()
        threads.append(t)
        time.sleep(0.02)  # garante a ordem de chegada
    lock.release()
    for t in threads:
        t.join()
    assert order == [0, 1, 2, 3, 4]


def test_timed_out_waiter_does_not_block_the_queue():
    lock = FairLock()
    lock.acquire()
    gave_up: list[bool] = []
    t1 = threading.Thread(target=lambda: gave_up.append(lock.acquire(timeout=0.05)))
    t1.start()
    t1.join()
    got: list[bool] = []
    t2 = threading.Thread(target=lambda: (got.append(lock.acquire(timeout=2)), lock.release()))
    t2.start()
    time.sleep(0.02)
    lock.release()
    t2.join()
    assert gave_up == [False] and got == [True]


def test_busy_writer_does_not_starve_a_waiting_thread():
    """O caso do PR: um escritor emendando transações não pode deixar o worker esperando."""
    lock = FairLock()
    stop = threading.Event()

    def writer() -> None:
        while not stop.is_set():
            lock.acquire()
            time.sleep(0.002)  # "transação"
            lock.release()

    t = threading.Thread(target=writer)
    t.start()
    time.sleep(0.01)
    waits = []
    for _ in range(20):
        t0 = time.perf_counter()
        lock.acquire()
        waits.append(time.perf_counter() - t0)
        lock.release()
    stop.set()
    t.join()
    # Cada espera é no máximo a transação em curso, não a rajada inteira.
    assert max(waits) < 0.05, max(waits)
