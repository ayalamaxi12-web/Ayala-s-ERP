"""Motivos de exclusión dedicados (ESTADO_PAGO, CANAL_EXTERNO), reclasificación de las MANUAL y auditoría de «Excluida en ERP» (cierre_erp_sheet)

Revision ID: w7l8m9n0o1p2
Revises: v6k7l8m9n0o1
Create Date: 2026-12-29 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision: str = 'w7l8m9n0o1p2'
down_revision: Union[str, Sequence[str], None] = 'v6k7l8m9n0o1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_ = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():          # ALTER TYPE ... ADD VALUE no corre dentro de una transacción
            op.execute("ALTER TYPE motivoexclusion ADD VALUE IF NOT EXISTS 'ESTADO_PAGO'")
            op.execute("ALTER TYPE motivoexclusion ADD VALUE IF NOT EXISTS 'CANAL_EXTERNO'")
    # El único código que ponía MANUAL era la exclusión por estado de pago (placeholder): se reclasifican según el estado de pago REAL. Una MANUAL con estado válido (puesta a mano) se deja como está.
    op.execute("UPDATE venta_ecom SET motivo_exclusion = 'ESTADO_PAGO' WHERE motivo_exclusion = 'MANUAL' AND (estado_pago IS NULL OR estado_pago NOT IN ('Cobrado', 'Cobro Parcial'))")
    op.create_table(
        "cierre_erp_sheet",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("lote", sa.String(32), nullable=False),
        sa.Column("numero_orden", sa.String(64), nullable=False),
        sa.Column("fila_sheet", sa.Integer(), nullable=True),
        sa.Column("venta_id", sa.String(36), nullable=True),
        sa.Column("accion", sa.String(20), nullable=False),
        sa.Column("motivo", sa.String(120), nullable=True),
        sa.Column("estado", sa.String(16), nullable=False, server_default="pendiente"),
        sa.Column("valores_nuevos", JSON_, nullable=True),
        sa.Column("valores_sheet_viejos", JSON_, nullable=True),
        sa.Column("sheet_estado", sa.String(24), nullable=True),
        sa.Column("facturacion", sa.Numeric(18, 6), nullable=True),
        sa.Column("rentabilidad", sa.Numeric(18, 6), nullable=True),
        sa.Column("error", sa.String(300), nullable=True),
        sa.Column("creado", sa.DateTime(), nullable=True),
        sa.Column("actualizado", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_cierre_erp_sheet_lote", "cierre_erp_sheet", ["lote"])
    op.create_index("ix_cierre_erp_sheet_numero_orden", "cierre_erp_sheet", ["numero_orden"])
    op.create_index("ix_cierre_erp_sheet_estado", "cierre_erp_sheet", ["estado"])


def downgrade() -> None:
    op.drop_table("cierre_erp_sheet")
    op.execute("UPDATE venta_ecom SET motivo_exclusion = 'MANUAL' WHERE motivo_exclusion IN ('ESTADO_PAGO', 'CANAL_EXTERNO')")   # los valores del enum de Postgres no se pueden quitar
