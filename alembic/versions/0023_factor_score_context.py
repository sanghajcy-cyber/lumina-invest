"""factor_score_context: 기준일별 시장·WICS 업종·업종 내 적격 모집단 수(F1 재무·Composite 종목 선정 화면)

B5 에서 옮긴 읽기 전용 참조 자료와 그 릴리스 대장. 기존 표는 바꾸지 않는다.
factor_scores 에는 FK 를 걸지 않는다: P1 composite_v2 갱신·롤백(refresh_factor_scores_v2, 비상 복원 TRUNCATE)이
factor_scores 행을 지울 수 있어야 한다. 키 일치는 적재기(scripts/load_factor_score_context.py)와 서비스가 검사한다.

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-26
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0023"
down_revision: Union[str, None] = "0022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '10s'"   # companies FK 생성 잠금을 오래 기다리지 않는다(0022 와 같은 방식)


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.create_table(
        "factor_score_context_releases",
        sa.Column("strategy_version", sa.String(30), primary_key=True),
        sa.Column("b5_sha256", sa.String(64), nullable=False),
        sa.Column("release_id", sa.String(60), nullable=False),
        sa.Column("row_count", sa.Integer, nullable=False),
        sa.Column("as_of_min", sa.Date, nullable=False),
        sa.Column("as_of_max", sa.Date, nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("status IN ('loading', 'ready')", name="ck_factor_score_context_releases_status"),
    )
    op.create_table(
        "factor_score_context",
        sa.Column("strategy_version", sa.String(30), nullable=False),
        sa.Column("stock_code", sa.String(10), sa.ForeignKey("companies.stock_code"), nullable=False),
        sa.Column("as_of_date", sa.Date, nullable=False),
        sa.Column("release_id", sa.String(60), nullable=False),
        sa.Column("market", sa.String(20)),
        sa.Column("wics_code", sa.String(20)),
        sa.Column("wics_name", sa.String(50)),
        sa.Column("composite_rank_total", sa.Integer),
        sa.Column("value_score_status", sa.String(40)),
        sa.Column("growth_score_status", sa.String(40)),
        sa.Column("composite_score_status", sa.String(40)),
        sa.PrimaryKeyConstraint("strategy_version", "stock_code", "as_of_date", name="pk_factor_score_context"),
        sa.CheckConstraint("composite_rank_total IS NULL OR composite_rank_total > 0", name="ck_factor_score_context_total"),
    )
    op.create_index("ix_factor_score_context_date_sector", "factor_score_context", ["strategy_version", "as_of_date", "wics_code"])


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.drop_index("ix_factor_score_context_date_sector", table_name="factor_score_context")
    op.drop_table("factor_score_context")
    op.drop_table("factor_score_context_releases")
