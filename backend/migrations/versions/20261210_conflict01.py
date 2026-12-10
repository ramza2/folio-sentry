"""MD06 R4C2 append-only reference conflict and resolution candidate.

Revision ID: 20261210_conflict01
Revises: 20261123_quality02
Not approved for MiniPC deployment.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261210_conflict01"
down_revision = "20261123_quality02"
branch_labels = None
depends_on = None

def build_tables(metadata):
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
            name=f"ck_price_conflict_{p}_ohlcv")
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
                           name="ck_price_conflict_resolution_digest"),
    )
    return conflict, resolution


def upgrade():
    metadata = sa.MetaData()
    # Stub resolves FK dependency; existing table is NOT created or modified.
    sa.Table("price_bar", metadata, sa.Column("id", sa.Uuid(), primary_key=True))
    conflict, resolution = build_tables(metadata)
    for table in (conflict, resolution):
        table.create(op.get_bind())
    op.execute("""
        CREATE FUNCTION folio_md06_block_conflict_mutation()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'PRICE_CONFLICT_APPEND_ONLY';
        END;
        $$
    """)
    for name in ("price_bar_conflict", "price_bar_conflict_resolution"):
        op.execute(f"""
            CREATE TRIGGER tr_{name}_immutable
            BEFORE UPDATE OR DELETE ON {name}
            FOR EACH ROW EXECUTE FUNCTION folio_md06_block_conflict_mutation()
        """)
        op.execute(f"""
            CREATE TRIGGER tr_{name}_no_truncate
            BEFORE TRUNCATE ON {name}
            FOR EACH STATEMENT EXECUTE FUNCTION folio_md06_block_conflict_mutation()
        """)


def downgrade():
    raise RuntimeError("Conflict audit downgrade forbidden; approved restore required.")
