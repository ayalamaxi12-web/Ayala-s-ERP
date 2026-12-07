"""Reestructura ML: `rml_fallo` guarda el código HTTP, el cuerpo de la respuesta de ML (sin tokens) y los parámetros del pedido que falló

Revision ID: p0e1f2a3b4c5
Revises: o9d0e1f2a3b4
Create Date: 2026-12-07 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'p0e1f2a3b4c5'
down_revision: Union[str, Sequence[str], None] = 'o9d0e1f2a3b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("rml_fallo") as b:
        b.add_column(sa.Column("http_status", sa.Integer(), nullable=True))
        b.add_column(sa.Column("cuerpo", sa.String(length=600), nullable=False, server_default=""))
        b.add_column(sa.Column("parametros", sa.String(length=200), nullable=False, server_default=""))


def downgrade() -> None:
    with op.batch_alter_table("rml_fallo") as b:
        b.drop_column("parametros")
        b.drop_column("cuerpo")
        b.drop_column("http_status")
