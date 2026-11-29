"""Seed the dev database with enough rows to make query costs measurable.

    uv run python scripts/seed.py                      # 1000 workspaces x 20 documents
    uv run python scripts/seed.py --workspaces 200 --documents 5

Re-runnable: every run first deletes the workspaces it created before (names start
with "seed-"; their documents go with them via ON DELETE CASCADE), so the result is
the same however many times it runs. Rows it didn't create are left alone.

Seeded workspaces get created_at spread over the past year, older than anything
made by hand, so the first pages of GET /workspaces/ are seeded data.
"""

import argparse
import random
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, insert, select, text

from corpusly.database import SessionMaker, engine
from corpusly.models import Documents, DocumentStatusEnum, Workspaces

ALLOWED_DATABASE = "corpusly"
PREFIX = "seed-"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspaces", type=int, default=1000)
    parser.add_argument("--documents", type=int, default=20, help="per workspace")
    args = parser.parse_args()
    engine.echo = False  # DEBUG=true would print all 20,000 parameter sets


    rng = random.Random(42)  # fixed seed: same data every run, so measurements compare
    now = datetime.now(UTC)
    statuses = list(DocumentStatusEnum)

    with SessionMaker.begin() as session:
        db_name = session.execute(text("SELECT current_database()")).scalar_one()
        if db_name != ALLOWED_DATABASE:
            raise SystemExit(f"refusing to seed {db_name!r}; expected {ALLOWED_DATABASE!r}")

        deleted = session.execute(
            delete(Workspaces).where(Workspaces.workspace_name.startswith(PREFIX))
        ).rowcount

        # One multi-row INSERT per table (SQLAlchemy batches the parameter list),
        # not one round trip per row.
        workspace_rows = []
        for i in range(args.workspaces):
            created = now - timedelta(days=366) + timedelta(minutes=i * 5)
            workspace_rows.append(
                {
                    "workspace_name": f"{PREFIX}{i:05d}",
                    "created_at": created,
                    "updated_at": created,
                }
            )
        session.execute(insert(Workspaces), workspace_rows)

        seeded = session.execute(
            select(Workspaces.workspace_id, Workspaces.created_at).where(
                Workspaces.workspace_name.startswith(PREFIX)
            )
        ).all()

        document_rows = []
        for workspace_id, workspace_created in seeded:
            for j in range(args.documents):
                created = workspace_created + timedelta(seconds=rng.randint(1, 86_400))
                document_rows.append(
                    {
                        "workspace_id": workspace_id,
                        "document_name": f"doc-{j:03d}.pdf",
                        "document_status": rng.choice(statuses),
                        "created_at": created,
                        "updated_at": created,
                    }
                )
        if document_rows:
            session.execute(insert(Documents), document_rows)

    print(
        f"{db_name}: removed {deleted} old seed workspaces, "
        f"inserted {len(workspace_rows)} workspaces and {len(document_rows)} documents"
    )


if __name__ == "__main__":
    main()
