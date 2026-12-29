"""Corrección de «Costo Envio» de ventas Flex: auditoría y estado (correccion_costo_envio)

Revision ID: u5j6k7l8m9n0
Revises: s3h4i5j6k7l8
Create Date: 2026-12-28 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision: str = 'u5j6k7l8m9n0'
down_revision: Union[str, Sequence[str], None] = 't4i5j6k7l8m9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_ = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "correccion_costo_envio",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("lote", sa.String(32), nullable=False),
        sa.Column("numero_orden", sa.String(64), nullable=False),
        sa.Column("venta_id", sa.String(36), nullable=True),
        sa.Column("cuenta", sa.String(8), nullable=True),
        sa.Column("estado", sa.String(16), nullable=False, server_default="pendiente"),
        sa.Column("costo_envio_viejo", sa.Numeric(18, 6), nullable=True),
        sa.Column("costo_envio_nuevo", sa.Numeric(18, 6), nullable=True),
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
    op.create_index("ix_correccion_costo_envio_lote", "correccion_costo_envio", ["lote"])
    op.create_index("ix_correccion_costo_envio_numero_orden", "correccion_costo_envio", ["numero_orden"])
    op.create_index("ix_correccion_costo_envio_estado", "correccion_costo_envio", ["estado"])


def downgrade() -> None:
    op.drop_table("correccion_costo_envio")
