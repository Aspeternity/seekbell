"""Add runtime state generations, hotlist probes, structured request budgets, and closed faults."""

import sqlalchemy as sa
from alembic import op

revision = "0025_runtime_state_cycles"
down_revision = "0024_collection_engines"
branch_labels = None
depends_on = None


def upgrade():
    # 1. Source runtime state cycle tracking.
    op.add_column(
        "source_states",
        sa.Column("state_generation", sa.Integer(), nullable=False, server_default="1"),
    )
    op.add_column("source_states", sa.Column("state_reset_at", sa.Float(), nullable=True))
    op.add_column("source_states", sa.Column("state_reset_reason", sa.String(32), nullable=True))

    # 2. Associate source runs and probes with their runtime generation.
    op.add_column(
        "source_run_metrics",
        sa.Column("state_generation", sa.Integer(), nullable=True),
    )
    op.add_column(
        "source_probes",
        sa.Column("state_generation", sa.Integer(), nullable=True),
    )

    # 3. Persisted hotlist runtime cycle generations (independent of RSS generation).
    op.create_table(
        "hotlist_runtime_states",
        sa.Column("website_id", sa.String(80), sa.ForeignKey("websites.id"), primary_key=True),
        sa.Column("state_generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("state_reset_at", sa.Float(), nullable=True),
        sa.Column("state_reset_reason", sa.String(32), nullable=True),
        sa.Column("retry_after_until", sa.Float(), nullable=False, server_default="0"),
        sa.Column("retry_after_code", sa.String(80), nullable=True),
    )
    op.execute(
        "INSERT INTO hotlist_runtime_states(website_id, state_generation) "
        "SELECT id, 1 FROM websites"
    )

    # 4. Persisted explicit hotlist connection tests (isolated from formal hotlist snapshots).
    op.create_table(
        "hotlist_probes",
        sa.Column("website_id", sa.String(80), sa.ForeignKey("websites.id"), primary_key=True),
        sa.Column("period", sa.String(32), primary_key=True),
        sa.Column("started_at", sa.Float(), nullable=False),
        sa.Column("finished_at", sa.Float(), nullable=True),
        sa.Column("next_attempt_at", sa.Float(), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("code", sa.String(80), nullable=True),
        sa.Column("item_count", sa.Integer(), nullable=True),
        sa.Column("engine_id", sa.String(32), nullable=False, server_default="httpx"),
        sa.Column("configured_engine_id", sa.String(32), nullable=False, server_default="httpx"),
        sa.Column("data_format", sa.String(16), nullable=False, server_default="json"),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("connect_ms", sa.Integer(), nullable=True),
        sa.Column("page_ms", sa.Integer(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
        sa.Column("state_generation", sa.Integer(), nullable=True),
    )

    # 5. Structured separation of engine-local backoff vs site cooldown vs 429 vs Retry-After.
    op.add_column(
        "website_request_states",
        sa.Column("engine_backoff_until", sa.Float(), nullable=False, server_default="0"),
    )
    op.add_column(
        "website_request_states",
        sa.Column("engine_backoff_engine_id", sa.String(32), nullable=True),
    )
    op.add_column(
        "website_request_states",
        sa.Column("engine_backoff_code", sa.String(80), nullable=True),
    )
    op.add_column(
        "website_request_states",
        sa.Column("engine_backoff_failures", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "website_request_states",
        sa.Column("site_cooldown_until", sa.Float(), nullable=False, server_default="0"),
    )
    op.add_column(
        "website_request_states",
        sa.Column("site_cooldown_code", sa.String(80), nullable=True),
    )
    op.add_column(
        "website_request_states",
        sa.Column("site_cooldown_engine_id", sa.String(32), nullable=True),
    )
    op.add_column(
        "website_request_states",
        sa.Column("site_cooldown_failures", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "website_request_states",
        sa.Column("rate_limit_until", sa.Float(), nullable=False, server_default="0"),
    )
    op.add_column(
        "website_request_states",
        sa.Column("rate_limit_failures", sa.Integer(), nullable=False, server_default="0"),
    )

    # Backfill existing RC.1 website_request_states rows into their separated buckets.
    op.execute(
        "UPDATE website_request_states "
        "SET rate_limit_until = blocked_until, rate_limit_failures = failures "
        "WHERE blocked_until > 0 AND error_code = 'http_429'"
    )
    op.execute(
        "UPDATE website_request_states "
        "SET site_cooldown_until = blocked_until, "
        "    site_cooldown_code = error_code, "
        "    site_cooldown_failures = failures, "
        "    site_cooldown_engine_id = COALESCE("
        "      (SELECT rss_engine_id FROM website_engine_settings "
        "       WHERE website_engine_settings.website_id = website_request_states.website_id), "
        "      'httpx'"
        "    ) "
        "WHERE blocked_until > 0 AND error_code IN ('access_challenge', 'http_403')"
    )
    op.execute(
        "UPDATE website_request_states "
        "SET engine_backoff_until = blocked_until, "
        "    engine_backoff_code = error_code, "
        "    engine_backoff_failures = failures, "
        "    engine_backoff_engine_id = COALESCE("
        "      (SELECT rss_engine_id FROM website_engine_settings "
        "       WHERE website_engine_settings.website_id = website_request_states.website_id), "
        "      'httpx'"
        "    ) "
        "WHERE blocked_until > 0 "
        "  AND error_code IS NOT NULL "
        "  AND error_code NOT IN ('http_429', 'access_challenge', 'http_403')"
    )

    # 6. Extend system_events.phase to allow 'closed' (non-recovery fault archiving).
    # Follow 0023's foreign-key-safe temp copy pattern for alert_deliveries.
    op.execute("CREATE TEMP TABLE alert_deliveries_kept AS SELECT * FROM alert_deliveries")
    op.execute("DELETE FROM alert_deliveries")
    op.drop_index("uq_system_transition", table_name="system_events")
    with op.batch_alter_table("system_events") as batch:
        batch.drop_constraint("ck_system_phase", type_="check")
        batch.create_check_constraint(
            "ck_system_phase", "phase IN ('fault','recovery','reminder','closed')"
        )
    op.execute("INSERT INTO alert_deliveries SELECT * FROM alert_deliveries_kept")
    op.execute("DROP TABLE alert_deliveries_kept")
    op.create_index(
        "uq_system_transition",
        "system_events",
        ["component", "generation", "phase"],
        unique=True,
        sqlite_where=sa.text("phase != 'reminder'"),
    )
    op.create_index(
        "uq_system_terminal",
        "system_events",
        ["component", "generation"],
        unique=True,
        sqlite_where=sa.text("phase IN ('recovery','closed')"),
    )


def downgrade():
    raise RuntimeError("Restore the matching pre-upgrade backup to roll back this migration")
