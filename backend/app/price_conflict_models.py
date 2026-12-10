"""Metadata only: reference conflict snapshots and append-only decisions."""
import sqlalchemy as sa
from app.auth_models import AuthBase
from app import price_models  # register price_bar FK target

def build_tables(metadata):
    # PostgreSQL-specific checks are installed by the existing migration.
    # SQLite metadata-only unit fixtures must not execute PostgreSQL syntax.
    conflict = sa.Table(
        "price_bar_conflict", metadata,
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("price_bar_id", sa.Uuid(), sa.ForeignKey(
            "price_bar.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("old_fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("incoming_fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        *[sa.Column(prefix + "_" + name,
                    sa.Numeric(28, 0) if name == "volume" else sa.Numeric(24, 8),
                    nullable=False)
          for prefix in ("old", "incoming")
          for name in ("open", "high", "low", "close", "volume")],
        sa.UniqueConstraint(
            "price_bar_id", "old_fetched_at",
            *[prefix + "_" + name for prefix in ("old", "incoming")
              for name in ("open", "high", "low", "close", "volume")],
            name="uq_price_conflict_pair"),
        sa.CheckConstraint(
            "incoming_fetched_at >= old_fetched_at AND detected_at >= incoming_fetched_at",
            name="ck_price_conflict_times"),
        sa.CheckConstraint(
            " OR ".join("old_" + n + " <> incoming_" + n
                        for n in ("open", "high", "low", "close", "volume")),
            name="ck_price_conflict_different"),
        *[sa.CheckConstraint(
            f"{p}_open > 0 AND {p}_high > 0 AND {p}_low > 0 AND {p}_close > 0 "
            f"AND {p}_low <= LEAST({p}_open, {p}_close) "
            f"AND {p}_high >= GREATEST({p}_open, {p}_close) "
            f"AND {p}_high < 10000000000000000 "
            f"AND {p}_volume >= 0 AND {p}_volume < 10000000000000000000000000000",
            name=f"ck_price_conflict_{p}_ohlcv").ddl_if(dialect="postgresql")
          for p in ("old", "incoming")],
    )
    resolution = sa.Table(
        "price_bar_conflict_resolution", metadata,
        sa.Column("conflict_id", sa.Uuid(), sa.ForeignKey(
            "price_bar_conflict.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("approval_id", sa.Uuid(), nullable=False, unique=True),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("decision IN ('KEEP_EXISTING','CORRECTED')",
                           name="ck_price_conflict_resolution_decision"),
        sa.CheckConstraint("evidence_sha256 ~ '^[0-9a-f]{64}$'",
                           name="ck_price_conflict_resolution_digest").ddl_if(dialect="postgresql"),
    )
    return conflict, resolution


PRICE_CONFLICT, PRICE_RESOLUTION = build_tables(AuthBase.metadata)
