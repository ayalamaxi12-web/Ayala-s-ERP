"""venta_ecom.fuente_cargos y tabla fravega_plan_sku (plan de cuotas por SKU de Frávega con vigencia)

Revision ID: y9n0o1p2q3r4
Revises: x8m9n0o1p2q3
Create Date: 2026-12-30 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'y9n0o1p2q3r4'
down_revision: Union[str, Sequence[str], None] = 'x8m9n0o1p2q3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("venta_ecom", sa.Column("fuente_cargos", sa.String(90), nullable=True))
    op.create_table(
        "fravega_plan_sku",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("sku", sa.String(64), nullable=False),
        sa.Column("vigente_desde", sa.Date(), nullable=False),
        sa.Column("comision_base", sa.Numeric(8, 5), nullable=True),
        sa.Column("financiera", sa.Numeric(8, 5), nullable=False, server_default="0"),
        sa.Column("fee_logistico", sa.Numeric(18, 6), nullable=True),
        sa.Column("origen", sa.String(16), nullable=False, server_default="manual"),
        sa.Column("plan_nombre", sa.String(120), nullable=True),
        sa.Column("nota", sa.String(200), nullable=True),
        sa.Column("creado", sa.DateTime(), nullable=True),
        sa.Column("actualizado", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("sku", "vigente_desde", name="uq_fravega_plan_sku"),
    )
    op.create_index("ix_fravega_plan_sku_sku", "fravega_plan_sku", ["sku"])


def downgrade() -> None:
    op.drop_index("ix_fravega_plan_sku_sku", table_name="fravega_plan_sku")
    op.drop_table("fravega_plan_sku")
    op.drop_column("venta_ecom", "fuente_cargos")
