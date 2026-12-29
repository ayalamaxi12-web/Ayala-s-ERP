"""Devoluciones y canceladas de Frávega: motivos de exclusión DEVOLUCION_FRAVEGA / CANCELADA_FRAVEGA y tabla devolucion_fravega

Revision ID: x8m9n0o1p2q3
Revises: w7l8m9n0o1p2
Create Date: 2026-12-29 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision: str = 'x8m9n0o1p2q3'
down_revision: Union[str, Sequence[str], None] = 'w7l8m9n0o1p2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_ = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():          # ALTER TYPE ... ADD VALUE no corre dentro de una transacción
            op.execute("ALTER TYPE motivoexclusion ADD VALUE IF NOT EXISTS 'DEVOLUCION_FRAVEGA'")
            op.execute("ALTER TYPE motivoexclusion ADD VALUE IF NOT EXISTS 'CANCELADA_FRAVEGA'")
    op.create_table(
        "devolucion_fravega",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("orden_base", sa.String(32), nullable=False),
        sa.Column("id_original", sa.String(64), nullable=True),
        sa.Column("origen", sa.String(40), nullable=True),
        sa.Column("lote", sa.String(32), nullable=True),
        sa.Column("motivo", sa.String(24), nullable=False, server_default="DEVOLUCION_FRAVEGA"),
        sa.Column("estado", sa.String(16), nullable=False, server_default="pendiente"),
        sa.Column("ventas_afectadas", JSON_, nullable=True),
        sa.Column("creado", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_devolucion_fravega_orden_base", "devolucion_fravega", ["orden_base"], unique=True)
    op.create_index("ix_devolucion_fravega_estado", "devolucion_fravega", ["estado"])


def downgrade() -> None:
    op.drop_index("ix_devolucion_fravega_estado", table_name="devolucion_fravega")
    op.drop_index("ix_devolucion_fravega_orden_base", table_name="devolucion_fravega")
    op.drop_table("devolucion_fravega")
