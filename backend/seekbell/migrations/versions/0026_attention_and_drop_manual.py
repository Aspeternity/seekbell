"""Add outbox.acknowledged_at for delivery attention inbox and drop manual_deliveries."""

import sqlalchemy as sa
from alembic import op

revision = "0026_attention_and_drop_manual"
down_revision = "0025_runtime_state_cycles"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("outbox", sa.Column("acknowledged_at", sa.Float(), nullable=True))
    op.drop_table("manual_deliveries")


def downgrade():
    op.create_table(
        "manual_deliveries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("source_event_id", sa.String(36), nullable=False),
        sa.Column(
            "target_id", sa.String(36), sa.ForeignKey("notification_targets.id"), nullable=False
        ),
        sa.Column("target_snapshot", sa.JSON(), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.Float(), nullable=False),
        sa.Column("finished_at", sa.Float(), nullable=True),
        sa.Column("result", sa.String(32), nullable=False),
        sa.Column("error_code", sa.String(80), nullable=True),
    )
    op.create_index("ix_manual_started", "manual_deliveries", ["started_at", "id"])
    op.create_index("ix_manual_source", "manual_deliveries", ["source_event_id"])
    op.create_index("ix_manual_target", "manual_deliveries", ["target_id"])
    op.create_index("ix_manual_deliveries_retention", "manual_deliveries", ["finished_at"])
    with op.batch_alter_table("outbox") as batch:
        batch.drop_column("acknowledged_at")
