"""credenciales OAuth de las cuentas de ML (refresh token rotado), compartidas por backend y Cron

Revision ID: n8c9d0e1f2a3
Revises: m7b8c9d0e1f2
Create Date: 2026-12-04 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'n8c9d0e1f2a3'
down_revision: Union[str, Sequence[str], None] = 'm7b8c9d0e1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'ml_token_cuenta',
        sa.Column('cuenta', sa.String(length=8), primary_key=True),
        sa.Column('refresh_token', sa.Text(), nullable=False, server_default=''),
        sa.Column('access_token', sa.Text(), nullable=False, server_default=''),
        sa.Column('expira_en', sa.BigInteger(), nullable=False, server_default='0'),
        sa.Column('actualizado', sa.DateTime(), nullable=True),
        sa.Column('origen', sa.String(length=16), nullable=False, server_default=''),
        sa.Column('ultimo_error', sa.Text(), nullable=False, server_default=''),
        sa.Column('error_en', sa.BigInteger(), nullable=False, server_default='0'),
    )


def downgrade() -> None:
    op.drop_table('ml_token_cuenta')
