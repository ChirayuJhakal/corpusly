"""users email lowercase check

Revision ID: 6cff223f8089
Revises: 7ccf45ab85a9
Create Date: 2026-12-12 16:26:07.915282

"""
from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '6cff223f8089'
down_revision: str | Sequence[str] | None = '7ccf45ab85a9'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # Hand-written: autogenerate doesn't detect CHECK constraints (it produced an
    # empty migration). The repository lowercases every email; this makes the DB
    # refuse any write that skipped it. users is empty here, so no backfill.
    op.create_check_constraint("ck_users_email_lowercase", "users", "email = lower(email)")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint("ck_users_email_lowercase", "users", type_="check")
