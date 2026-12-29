"""Reexpresión de comisión y envío sin IVA: marca por venta (venta_ecom.cargos_sin_iva) y auditoría (correccion_iva_cargos)

Revision ID: v6k7l8m9n0o1
Revises: u5j6k7l8m9n0
Create Date: 2026-12-29 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision: str = 'v6k7l8m9n0o1'
down_revision: Union[str, Sequence[str], None] = 'u5j6k7l8m9n0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_ = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.add_column("venta_ecom", sa.Column("cargos_sin_iva", sa.Boolean(), nullable=True))
    op.create_table(
        "correccion_iva_cargos",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("lote", sa.String(32), nullable=False),
        sa.Column("numero_orden", sa.String(64), nullable=False),
        sa.Column("venta_id", sa.String(36), nullable=True),
        sa.Column("cuenta", sa.String(8), nullable=True),
        sa.Column("categoria", sa.String(32), nullable=True),
        sa.Column("estado", sa.String(16), nullable=False, server_default="pendiente"),
        sa.Column("neto_viejo", sa.Numeric(18, 6), nullable=True),
        sa.Column("neto_nuevo", sa.Numeric(18, 6), nullable=True),
        sa.Column("rentabilidad_vieja", sa.Numeric(18, 6), nullable=True),
        sa.Column("rentabilidad_nueva", sa.Numeric(18, 6), nullable=True),
        sa.Column("valores_erp_viejos", JSON_, nullable=True),
        sa.Column("sheet_estado", sa.String(24), nullable=True),
        sa.Column("valores_sheet_viejos", JSON_, nullable=True),
        sa.Column("detalle", JSON_, nullable=True),
        sa.Column("error", sa.String(300), nullable=True),
        sa.Column("creado", sa.DateTime(), nullable=True),
        sa.Column("actualizado", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_correccion_iva_cargos_lote", "correccion_iva_cargos", ["lote"])
    op.create_index("ix_correccion_iva_cargos_numero_orden", "correccion_iva_cargos", ["numero_orden"])
    op.create_index("ix_correccion_iva_cargos_estado", "correccion_iva_cargos", ["estado"])


def downgrade() -> None:
    op.drop_table("correccion_iva_cargos")
    op.drop_column("venta_ecom", "cargos_sin_iva")
