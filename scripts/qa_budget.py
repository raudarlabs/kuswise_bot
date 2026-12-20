"""Offline-tested cost gate. Integers are millionths of a US dollar.

One local SQLite file per approved campaign. Never reset it between phases.
A failed, lost or unpriced response keeps its ENTIRE reservation.
"""
from contextlib import closing
from pathlib import Path
import sqlite3

LIMIT = {"pilot": 3_000_000, "extended": 12_000_000, "retest": 5_000_000}
TOTAL = 20_000_000


class BudgetStop(Exception):
    pass


def upper_bound(*, input_bound, output_bound, input_rate, output_rate, retries):
    """Rates in microdollars per million tokens. Round up for each attempt."""
    values = (input_bound, output_bound, input_rate, output_rate)
    if (any(type(x) is not int or x <= 0 for x in values)
            or type(retries) is not int or retries < 0):
        raise BudgetStop("Missing or invalid upper bound")
    return (1 + retries) * sum((n*r + 999_999)//1_000_000
                              for n, r in [(input_bound, input_rate), (output_bound, output_rate)])


class Budget:
    def __init__(self, path):
        self.path = Path(path).resolve()
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS qa_calls(
                attempt TEXT PRIMARY KEY, phase TEXT NOT NULL,
                bound INTEGER NOT NULL CHECK(bound>0),
                actual INTEGER CHECK(actual>=0),
                created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")

    def reserve(self, phase, attempt, bound):
        if (phase not in LIMIT or type(bound) is not int or bound <= 0 or not attempt
                or bound > LIMIT[phase]):
            raise BudgetStop("No reliable quote within the phase limit")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            spent = dict(db.execute("SELECT phase,sum(coalesce(actual,bound)) FROM qa_calls GROUP BY phase"))
            if sum(spent.values()) + bound > TOTAL or spent.get(phase, 0) + bound > LIMIT[phase]:
                raise BudgetStop("Budget exhausted")
            try:
                db.execute("INSERT INTO qa_calls(attempt,phase,bound) VALUES(?,?,?)", (attempt, phase, bound))
            except sqlite3.IntegrityError:
                raise BudgetStop("Attempt already reserved") from None

    def reconcile(self, attempt, actual):
        """Only after verification of ALL provider attempts, including SDK retries."""
        if type(actual) is not int or actual < 0:
            raise BudgetStop("Unverified charge")
        with closing(sqlite3.connect(self.path)) as db, db:
            updated = db.execute("UPDATE qa_calls SET actual=? WHERE attempt=? AND actual IS NULL "
                                 "AND bound>=?", (actual, attempt, actual))
            if not updated.rowcount:
                raise BudgetStop("Missing, closed or inconsistent reservation")

    def summary(self):
        with closing(sqlite3.connect(self.path)) as db:
            return {phase: {"used_or_held": used, "pending": pending}
                    for phase, used, pending in db.execute(
                        "SELECT phase,sum(coalesce(actual,bound)),sum(actual IS NULL) FROM qa_calls GROUP BY phase")}

    def guarded_call(self, phase, attempt, bound, invoke):
        self.reserve(phase, attempt, bound)
        return invoke()
