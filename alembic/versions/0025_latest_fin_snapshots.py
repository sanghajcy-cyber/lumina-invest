"""FU-5 최신 기업분석(최신 기준, PIT 아님) 전용 표: 스냅샷 대장·재무·가치평가·분석용 점수

공식 PIT 점수(factor_scores composite_v2)·B5 대장·valuation_metrics(_versioned)·financial_metrics 는 건드리지 않는다(새 표만 생성).
한 번에 ready 스냅샷은 하나(부분 유일 색인). 롤백 = 이전 스냅샷을 ready 로 되돌림(행 삭제 없음).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-17
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

revision: str = "0025"
down_revision: Union[str, None] = "0024"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.create_table(
        "latest_fin_snapshots",
        sa.Column("snapshot_id", sa.String(80), primary_key=True),
        sa.Column("basis", sa.String(20), nullable=False, server_default="LATEST_ETL"),
        sa.Column("status", sa.String(12), nullable=False, server_default="staged"),
        sa.Column("price_date", sa.Date, nullable=False),
        sa.Column("financial_cutoff", sa.String(80), nullable=False),
        sa.Column("wics_base_date", sa.Date),
        sa.Column("wics_collected_at", sa.DateTime(timezone=True)),
        sa.Column("built_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("activated_at", sa.DateTime(timezone=True)),
        sa.Column("retired_at", sa.DateTime(timezone=True)),
        sa.Column("code_commit", sa.String(64)),
        sa.Column("source_manifest", pg.JSONB, nullable=False),
        sa.Column("row_counts", pg.JSONB, nullable=False),
        sa.Column("note", sa.Text),
        sa.CheckConstraint("basis = 'LATEST_ETL'", name="ck_latest_snap_basis"),
        sa.CheckConstraint("status IN ('staged','ready','retired')", name="ck_latest_snap_status"),
    )
    op.create_index("ux_latest_snap_one_ready", "latest_fin_snapshots", ["status"], unique=True, postgresql_where=sa.text("status = 'ready'"))
    key = lambda: [sa.Column("snapshot_id", sa.String(80), sa.ForeignKey("latest_fin_snapshots.snapshot_id", ondelete="CASCADE"), primary_key=True),
                   sa.Column("stock_code", sa.String(10), primary_key=True)]
    op.create_table(
        "latest_fin_metrics", *key(),
        sa.Column("company_name", sa.String(200)), sa.Column("market", sa.String(20)),
        sa.Column("wics_code", sa.String(10)), sa.Column("wics_name", sa.String(50)),
        sa.Column("scope", sa.String(4)), sa.Column("fiscal_year_end_month", sa.String(2)),
        sa.Column("period_end", sa.Date), sa.Column("report_period", sa.String(10)),
        sa.Column("revenue_ttm", sa.Numeric(30, 2)), sa.Column("net_income_ttm", sa.Numeric(30, 2)),
        sa.Column("equity_latest", sa.Numeric(30, 2)), sa.Column("operating_cash_flow_ttm", sa.Numeric(30, 2)),
        sa.Column("revenue_period_end", sa.Date), sa.Column("net_income_period_end", sa.Date),
        sa.Column("operating_cash_flow_period_end", sa.Date), sa.Column("equity_period_end", sa.Date),
        sa.Column("ttm_source", pg.JSONB), sa.Column("filing_rcept_no", sa.String(20)), sa.Column("filing_rcept_dt", sa.Date),
        sa.Column("info_available_date", sa.Date), sa.Column("data_source", sa.String(40)),
        sa.Column("stale_flag", sa.Boolean, nullable=False, server_default=sa.false()), sa.Column("stale_reasons", pg.JSONB),
    )
    op.create_table(
        "latest_valuation", *key(),
        sa.Column("close_price", sa.Numeric(15, 2)), sa.Column("market_cap", sa.Numeric(20, 2)),
        *[sa.Column(c, sa.Float) for c in ("per", "pbr", "pcr", "psr")],
        *[sa.Column(f"{c}_status", sa.String(40)) for c in ("per", "pbr", "pcr", "psr")],
        sa.Column("eps_growth_annual_pct", sa.Float), sa.Column("annual_growth_status", sa.String(40)),
        sa.Column("peg", sa.Float), sa.Column("peg_status", sa.String(40)),
    )
    op.create_table(
        "latest_analysis_scores", *key(),
        sa.Column("value_score", sa.Float), sa.Column("growth_score", sa.Float), sa.Column("composite_score", sa.Float),
        sa.Column("composite_status", sa.String(40)), sa.Column("composite_rank", sa.Integer), sa.Column("composite_rank_total", sa.Integer),
        sa.Column("composite_top_pct", sa.Float), sa.Column("in_composite20", sa.Boolean, nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    for t in ("latest_analysis_scores", "latest_valuation", "latest_fin_metrics"):
        op.drop_table(t)
    op.drop_index("ux_latest_snap_one_ready", table_name="latest_fin_snapshots")
    op.drop_table("latest_fin_snapshots")
