from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from tenant_ledger.store import LedgerStore


def test_workers_can_initialize_the_same_new_database_concurrently(tmp_path):
    workers = 8
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for attempt in range(15):
            path = tmp_path / f"fresh-{attempt}.sqlite3"
            barrier = Barrier(workers)

            def initialize(_):
                barrier.wait(timeout=10)
                LedgerStore(path).initialize()

            list(pool.map(initialize, range(workers)))
