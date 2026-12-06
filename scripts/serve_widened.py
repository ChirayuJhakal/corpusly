"""Run the API with a sleep between the debit's balance read and its INSERT.

    uv run python scripts/serve_widened.py --sleep-ms 200

Widens the check-then-act window so the race in LedgerRepository.debit shows up
on every run instead of by luck. No project code is changed: get_balance is
wrapped in this process only. The sleep runs inside the request's transaction,
holding its DB connection, as a slow check would in production.

GET /balance goes through get_balance too, so it is slowed by the same amount.
"""

import argparse
import time

import uvicorn

from corpusly.main import app
from corpusly.repositories.ledger import LedgerRepository


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sleep-ms", type=float, default=200)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    original_get_balance = LedgerRepository.get_balance
    delay = args.sleep_ms / 1000

    def get_balance_then_sleep(self: LedgerRepository, workspace_id):
        balance = original_get_balance(self, workspace_id)
        time.sleep(delay)
        return balance

    LedgerRepository.get_balance = get_balance_then_sleep
    print(f"LedgerRepository.get_balance sleeps {args.sleep_ms} ms after reading")
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
