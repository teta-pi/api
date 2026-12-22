"""media.bitcoin_confirmed_at: when the OTS proof was seen confirmed (1.40, 6.8 QA 17)

`GET /media/{id}/verify` has always had a `bitcoin_confirmed_at` field, but
nothing stored it, so it was always null. The confirmation sweep
(workers/tasks/bitcoin.py::check_bitcoin_confirmations) now stamps it when it
first sees the Bitcoin attestation.

Meaning: the time our worker observed the confirmation, not the Bitcoin block
time (the block height is already in `bitcoin_block`; the proof itself is the
source of truth for when the block was mined).

No backfill. For rows confirmed before this migration the observation time was
never recorded and cannot be recovered from the row, so they stay NULL.
Nothing else is written; downgrade drops the column.

Revision ID: 021
Revises: 020
Create Date: 2026-12-22
"""

import sqlalchemy as sa
from alembic import op

revision = "021"
down_revision = "020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "media",
        sa.Column("bitcoin_confirmed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("media", "bitcoin_confirmed_at")
