"""blocks.kind: explicit device-block marker (1.39, 6.8 QA finding 5)

Before this, the Pi CAM device block was found by TITLE ("Pi CAM Captures")
and `device_upload` provenance was inferred from the title too. So:
  (a) the device path created that block without the 1.30 allowance check;
  (b) renaming any block to that title forged device provenance;
  (c) two blocks with that title made every device upload 500
      (scalar_one_or_none on two rows).

Now `blocks.kind` ('user' | 'device') carries it. Only the device-upload
route ever writes 'device'; no request schema accepts the column. A partial
unique index allows at most one device block per entity.

Backfill (blocks rows only, no media rows touched): per entity that has a
paired device, the ONE "Pi CAM Captures" block that holds the most media with
a verified device signature becomes kind='device' (tie: oldest, then id).
Other same-titled blocks — duplicates or user renames — stay 'user', so they
lose the device_upload flag they were never entitled to.

Revision ID: 020
Revises: 019
Create Date: 2026-12-12
"""

import sqlalchemy as sa
from alembic import op

revision = "020"
down_revision = "019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "blocks",
        sa.Column("kind", sa.String(20), nullable=False, server_default="user"),
    )
    op.create_check_constraint("ck_blocks_kind", "blocks", "kind IN ('user', 'device')")
    op.execute(
        """
        UPDATE blocks SET kind = 'device'
        WHERE id IN (
            SELECT DISTINCT ON (b.business_id) b.id
            FROM blocks b
            WHERE b.title = 'Pi CAM Captures'
              AND EXISTS (SELECT 1 FROM devices d WHERE d.business_id = b.business_id)
            ORDER BY b.business_id,
                     (SELECT count(*) FROM media m
                       WHERE m.block_id = b.id AND m.device_signature_verified) DESC,
                     b.created_at ASC,
                     b.id ASC
        )
        """
    )
    op.create_index(
        "uq_blocks_device_per_business",
        "blocks",
        ["business_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'device'"),
    )


def downgrade() -> None:
    op.drop_index("uq_blocks_device_per_business", table_name="blocks")
    op.drop_constraint("ck_blocks_kind", "blocks", type_="check")
    op.drop_column("blocks", "kind")
