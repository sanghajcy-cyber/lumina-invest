"""valuation_metrics_versioned: B5에서 옮긴 버전별 밸류에이션과 릴리스 대장

기존 valuation_metrics는 건드리지 않는다. 점수(factor_scores)와 밸류에이션이 같은 B5에서 나왔는지
서비스가 확인할 수 있도록 valuation_versions, factor_score_releases에 B5 SHA256을 남긴다.
값은 B5를 그대로 옮기므로 DOUBLE PRECISION이다. NUMERIC은 반올림되어 B5와 값이 같은지 대조할 수 없다.

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-05
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0022"
down_revision: Union[str, None] = "0021"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# companies에 FK를 걸려면 짧은 잠금이 필요하다. 대기가 길어지면 뒤따르는 조회까지 줄을 서므로 기다리지 않고 실패한다.
# 한 트랜잭션이라 실패하면 0021 그대로다. 다시 실행하면 된다. asyncpg는 PGOPTIONS를 읽지 않아 여기서 건다.
LOCK_TIMEOUT = "SET LOCAL lock_timeout = '10s'"


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.create_table(
        "valuation_versions",
        sa.Column("valuation_version", sa.String(30), primary_key=True),
        sa.Column("strategy_version", sa.String(30), nullable=False),
        sa.Column("b5_sha256", sa.String(64), nullable=False),
        sa.Column("release_id", sa.String(60), nullable=False),
        sa.Column("row_count", sa.Integer, nullable=False),
        sa.Column("as_of_min", sa.Date, nullable=False),
        sa.Column("as_of_max", sa.Date, nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("status IN ('loading', 'ready')", name="ck_valuation_versions_status"),
    )
    op.create_table(
        "factor_score_releases",
        sa.Column("strategy_version", sa.String(30), primary_key=True),
        sa.Column("b5_sha256", sa.String(64), nullable=False),
        sa.Column("release_id", sa.String(60), nullable=False),
        sa.Column("row_count", sa.Integer, nullable=False),
        sa.Column("as_of_max", sa.Date, nullable=False),
        sa.Column("refreshed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_table(
        "valuation_metrics_versioned",
        sa.Column("stock_code", sa.String(10), sa.ForeignKey("companies.stock_code"), nullable=False),
        sa.Column("as_of_date", sa.Date, nullable=False),  # factor_scores composite_v2와 같은 selection_date
        sa.Column("valuation_version", sa.String(30), sa.ForeignKey("valuation_versions.valuation_version"), nullable=False),
        sa.Column("market_price_date", sa.Date, nullable=False),
        sa.Column("per", sa.Float(53)),
        sa.Column("pbr", sa.Float(53)),
        sa.Column("pcr", sa.Float(53)),
        sa.Column("psr", sa.Float(53)),
        sa.Column("per_status", sa.String(40)),
        sa.Column("pbr_status", sa.String(40)),
        sa.Column("pcr_status", sa.String(40)),
        sa.Column("psr_status", sa.String(40)),
        sa.Column("per_period_lag_months", sa.Integer),
        sa.Column("pbr_period_lag_months", sa.Integer),
        sa.Column("pcr_period_lag_months", sa.Integer),
        sa.Column("psr_period_lag_months", sa.Integer),  # 주 기간 대비 개월 수. 달력 경과가 아니다
        sa.Column("per_source_period_end", sa.String(7)),  # B5 원문 YYYY-MM
        sa.Column("pbr_source_period_end", sa.String(7)),
        sa.Column("pcr_source_period_end", sa.String(7)),
        sa.Column("psr_source_period_end", sa.String(7)),
        sa.Column("psr_is_fallback", sa.Boolean,
                  sa.Computed("psr IS NOT NULL AND COALESCE(psr_period_lag_months, 0) > 0", persisted=True)),
        sa.Column("revenue_ttm", sa.Float(53)),  # PSR의 실제 분모. fallback 행은 과거 기간 값이다
        sa.Column("revenue_status", sa.String(30)),
        sa.Column("revenue_source_fiscal_year", sa.Integer),
        sa.Column("revenue_source_report_period", sa.String(10)),
        sa.Column("revenue_source_precision", sa.String(10)),
        sa.Column("revenue_current_rcept_no", sa.String(20)),
        sa.Column("revenue_current_rcept_dt", sa.Date),
        sa.Column("revenue_prior_annual_rcept_no", sa.String(20)),
        sa.Column("revenue_prior_annual_rcept_dt", sa.Date),
        sa.Column("revenue_prior_same_period_rcept_no", sa.String(20)),
        sa.Column("revenue_prior_same_period_rcept_dt", sa.Date),
        sa.Column("policy_state", sa.String(10), nullable=False),
        sa.PrimaryKeyConstraint("stock_code", "as_of_date", "valuation_version"),
        sa.CheckConstraint("psr IS NULL OR (revenue_ttm IS NOT NULL AND revenue_ttm > 0)", name="ck_vmv_psr_denominator"),
        sa.CheckConstraint("(psr IS NOT NULL) = (psr_status = 'ok')", name="ck_vmv_psr_status"),
        sa.CheckConstraint("market_price_date <= as_of_date", name="ck_vmv_price_date"),
        sa.CheckConstraint("policy_state IN ('D1', 'D2', 'D3', 'R', 'none')", name="ck_vmv_policy_state"),
    )
    op.create_index("idx_vmv_version_date", "valuation_metrics_versioned", ["valuation_version", "as_of_date"])
    op.create_index("idx_vmv_stock_lookup", "valuation_metrics_versioned", ["stock_code", "valuation_version", sa.text("as_of_date DESC")])


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.drop_index("idx_vmv_stock_lookup", table_name="valuation_metrics_versioned")
    op.drop_index("idx_vmv_version_date", table_name="valuation_metrics_versioned")
    op.drop_table("valuation_metrics_versioned")
    op.drop_table("factor_score_releases")
    op.drop_table("valuation_versions")
