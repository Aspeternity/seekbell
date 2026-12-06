"""Add multi-collection-engine settings, per-site selection and run diagnostics."""

import json

import sqlalchemy as sa
from alembic import op

revision = "0024_collection_engines"
down_revision = "0023_alert_reminders"
branch_labels = None
depends_on = None

CLOAKBROWSER_DEFAULT = json.dumps(
    {
        "cdp_url": "",
        "geoip": False,
        "connect_timeout": 10,
        "fetch_timeout": 60,
        "max_concurrency": 1,
    },
    separators=(",", ":"),
)
FLARESOLVERR_DEFAULT = json.dumps(
    {
        "url": "",
        "fetch_timeout": 60,
    },
    separators=(",", ":"),
)


def upgrade():
    op.create_table(
        "collector_engines",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("config", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_checked_at", sa.Float(), nullable=True),
        sa.Column("last_status", sa.String(32), nullable=True),
        sa.Column("last_error_code", sa.String(80), nullable=True),
        sa.Column("last_check_result", sa.JSON(), nullable=False, server_default="{}"),
        sa.CheckConstraint(
            "id IN ('httpx','cloakbrowser','flaresolverr')",
            name="ck_collector_engine_id",
        ),
    )
    op.execute(
        sa.text(
            "INSERT INTO collector_engines(id, enabled, config, revision, last_check_result) "
            "VALUES "
            "('httpx', 1, '{}', 1, '{}'), "
            "('cloakbrowser', 0, :cloak, 1, '{}'), "
            "('flaresolverr', 0, :flare, 1, '{}')"
        ).bindparams(cloak=CLOAKBROWSER_DEFAULT, flare=FLARESOLVERR_DEFAULT)
    )
    op.create_table(
        "website_engine_settings",
        sa.Column("website_id", sa.String(80), sa.ForeignKey("websites.id"), primary_key=True),
        sa.Column(
            "rss_engine_id",
            sa.String(32),
            sa.ForeignKey("collector_engines.id"),
            nullable=False,
            server_default="httpx",
        ),
        sa.Column("hotlist_engine_id", sa.String(32), nullable=False, server_default="httpx"),
        sa.CheckConstraint(
            "rss_engine_id IN ('httpx','cloakbrowser','flaresolverr')",
            name="ck_website_rss_engine",
        ),
        sa.CheckConstraint(
            "hotlist_engine_id IN ('follow','httpx','cloakbrowser','flaresolverr')",
            name="ck_website_hotlist_engine",
        ),
    )
    # Existing and built-in websites upgrade with HTTPX for both RSS and hotlists.
    op.execute(
        "INSERT INTO website_engine_settings(website_id, rss_engine_id, hotlist_engine_id) "
        "SELECT id, 'httpx', 'httpx' FROM websites"
    )
    op.create_table(
        "source_run_metrics",
        sa.Column(
            "run_id",
            sa.Integer(),
            sa.ForeignKey("source_runs.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("engine_id", sa.String(32), nullable=False, server_default="httpx"),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("connect_ms", sa.Integer(), nullable=True),
        sa.Column("page_ms", sa.Integer(), nullable=True),
        sa.Column("http_status", sa.Integer(), nullable=True),
    )
    op.add_column(
        "source_probes",
        sa.Column("engine_id", sa.String(32), nullable=False, server_default="httpx"),
    )
    op.add_column("source_probes", sa.Column("duration_ms", sa.Integer(), nullable=True))
    op.add_column("source_probes", sa.Column("connect_ms", sa.Integer(), nullable=True))
    op.add_column("source_probes", sa.Column("page_ms", sa.Integer(), nullable=True))
    op.add_column("source_probes", sa.Column("http_status", sa.Integer(), nullable=True))
    op.add_column("hotlist_snapshots", sa.Column("engine_id", sa.String(32), nullable=True))


def downgrade():
    raise RuntimeError("Restore the matching pre-upgrade backup to roll back this migration")
