"""Estado de pago de órdenes reembolsadas / canceladas en Ecom después de ingresar al ERP (tabla orden_estado_pago_ecom, con el valor anterior para revertir)

Revision ID: a1p2q3r4s5t6
Revises: z0o1p2q3r4s5
Create Date: 2026-12-30 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision: str = 'a1p2q3r4s5t6'
down_revision: Union[str, Sequence[str], None] = 'z0o1p2q3r4s5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_ = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "orden_estado_pago_ecom",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("numero_orden", sa.String(64), nullable=False),
        sa.Column("lote", sa.String(32), nullable=True),
        sa.Column("estado", sa.String(16), nullable=False, server_default="aplicada"),
        sa.Column("estado_pago_anterior", sa.String(60), nullable=True),
        sa.Column("estado_pago_nuevo", sa.String(60), nullable=True),
        sa.Column("ventas_afectadas", JSON_, nullable=True),
        sa.Column("creado", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_orden_estado_pago_ecom_numero_orden", "orden_estado_pago_ecom", ["numero_orden"], unique=True)
    op.create_index("ix_orden_estado_pago_ecom_estado", "orden_estado_pago_ecom", ["estado"])


def downgrade() -> None:
    op.drop_index("ix_orden_estado_pago_ecom_estado", table_name="orden_estado_pago_ecom")
    op.drop_index("ix_orden_estado_pago_ecom_numero_orden", table_name="orden_estado_pago_ecom")
    op.drop_table("orden_estado_pago_ecom")
