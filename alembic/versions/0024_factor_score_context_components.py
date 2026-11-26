"""factor_score_context 에 점수 구성 요소 열 추가(F1 최종 보완): 가치지표 유효 개수, PEG 상태·경고

0023(검증본)은 그대로 두고 열만 더한다. 값은 같은 B5·릴리스에서 적재기가 옮긴다(추정 없음, 결측은 NULL).

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-26
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0024"
down_revision: Union[str, None] = "0023"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOCK_TIMEOUT = "SET LOCAL lock_timeout = '10s'"


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.add_column("factor_score_context", sa.Column("value_score_component_count", sa.Integer))
    op.add_column("factor_score_context", sa.Column("peg_status", sa.String(40)))
    op.add_column("factor_score_context", sa.Column("peg_warning_flag", sa.Boolean))
    op.create_check_constraint("ck_factor_score_context_component_count", "factor_score_context",
                               "value_score_component_count IS NULL OR value_score_component_count BETWEEN 0 AND 4")


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    op.drop_constraint("ck_factor_score_context_component_count", "factor_score_context", type_="check")
    op.drop_column("factor_score_context", "peg_warning_flag")
    op.drop_column("factor_score_context", "peg_status")
    op.drop_column("factor_score_context", "value_score_component_count")
