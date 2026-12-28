"""Corrección de órdenes con costo 0 (probable SKU madre): auditoría y estado (correccion_costo_cero)

Revision ID: s3h4i5j6k7l8
Revises: r2g3h4i5j6k7
Create Date: 2026-12-28 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision: str = 's3h4i5j6k7l8'
down_revision: Union[str, Sequence[str], None] = 'r2g3h4i5j6k7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_ = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "correccion_costo_cero",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("lote", sa.String(32), nullable=False),
        sa.Column("numero_orden", sa.String(64), nullable=False),
        sa.Column("estado", sa.String(16), nullable=False, server_default="pendiente"),
        sa.Column("regla", sa.String(48), nullable=False, server_default=""),
        sa.Column("costo_viejo", sa.Numeric(18, 6), nullable=True),
        sa.Column("costo_nuevo", sa.Numeric(18, 6), nullable=True),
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
    op.create_index("ix_correccion_costo_cero_lote", "correccion_costo_cero", ["lote"])
    op.create_index("ix_correccion_costo_cero_numero_orden", "correccion_costo_cero", ["numero_orden"])
    op.create_index("ix_correccion_costo_cero_estado", "correccion_costo_cero", ["estado"])


def downgrade() -> None:
    op.drop_table("correccion_costo_cero")
