"""Short, reproducible local ledger workload. No HTTP or model calls."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import os
import resource
from statistics import quantiles
import sys
from threading import Barrier
from time import perf_counter
from unittest.mock import patch

import e2e_smoke as e
from lib import database, quota_ledger as ledger

WORKERS = 12
USERS = 500


def main():
    os.environ["FEATURES"] += ",quota_ledger=on"
    sync = Barrier(WORKERS)

    def run(i):
        durations, reasons = [], Counter()
        with database.get_conn() as db:
            sync.wait(timeout=15)
            for n in range(USERS):
                uid = e.UID + n
                started = perf_counter()
                # Every request has one identical redelivery. One of the six
                # unique operations per account fails and must be returned.
                token = ledger.begin("meal_add", f"slot_{i // 2}")
                reason, _ = ledger.reserve(db, uid, "meal_analysis", 6)
                ledger.finish(db, token, ok=i >= 2)
                reasons[reason] += 1
                durations.append((perf_counter() - started) * 1000)
        return durations, reasons

    with database.get_conn() as conn:
        database.init_db(conn)
        timings = []
        totals = Counter()
        with patch.object(database, "_today_str", return_value="2026-12-20"):
            with ThreadPoolExecutor(WORKERS) as pool:
                for durations, counts in pool.map(run, range(WORKERS)):
                    timings.extend(durations)
                    totals.update(counts)
        assert totals == Counter(ok=USERS * 6, duplicate=USERS * 6)
        assert conn.execute("SELECT count(*) FROM usage_quota WHERE count=5").fetchone()[0] == USERS
        states = dict(conn.execute("SELECT state, count(*) FROM quota_operations GROUP BY state").fetchall())
        assert states == {"spent": USERS * 5, "returned": USERS}
        assert conn.execute("SELECT count(*) FROM usage_quota").fetchone()[0] == USERS
        print("ok paired deliveries, exact per-account charges and no dangling operations")
        q = quantiles(timings, n=100, method="inclusive")
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        mib = rss / (1024**2 if sys.platform == "darwin" else 1024)
        print(f"ledger load: n={len(timings)} p50={q[49]:.2f} p95={q[94]:.2f} "
              f"p99={q[98]:.2f} ms, process peak RSS={mib:.1f} MiB")


if __name__ == "__main__":
    main()
