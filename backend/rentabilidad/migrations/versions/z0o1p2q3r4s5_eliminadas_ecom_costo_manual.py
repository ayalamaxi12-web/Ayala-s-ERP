"""Órdenes eliminadas en Ecom (motivo ELIMINADA_ECOM + tabla orden_eliminada_ecom) y costo manual por orden (costo_manual_orden, con el combo 1459397 cargado)

Revision ID: z0o1p2q3r4s5
Revises: y9n0o1p2q3r4
Create Date: 2026-12-30 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB


revision: str = 'z0o1p2q3r4s5'
down_revision: Union[str, Sequence[str], None] = 'y9n0o1p2q3r4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

JSON_ = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():          # ALTER TYPE ... ADD VALUE no corre dentro de una transacción
            op.execute("ALTER TYPE motivoexclusion ADD VALUE IF NOT EXISTS 'ELIMINADA_ECOM'")
    op.create_table(
        "orden_eliminada_ecom",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("numero_orden", sa.String(64), nullable=False),
        sa.Column("lote", sa.String(32), nullable=True),
        sa.Column("estado", sa.String(16), nullable=False, server_default="aplicada"),
        sa.Column("estado_ecom", sa.String(60), nullable=True),
        sa.Column("ventas_afectadas", JSON_, nullable=True),
        sa.Column("creado", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_orden_eliminada_ecom_numero_orden", "orden_eliminada_ecom", ["numero_orden"], unique=True)
    op.create_index("ix_orden_eliminada_ecom_estado", "orden_eliminada_ecom", ["estado"])
    costo = op.create_table(
        "costo_manual_orden",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("numero_orden", sa.String(64), nullable=False),
        sa.Column("costo_usd", sa.Numeric(18, 6), nullable=False),
        sa.Column("nota", sa.String(300), nullable=True),
        sa.Column("creado", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_costo_manual_orden_numero_orden", "costo_manual_orden", ["numero_orden"], unique=True)
    from datetime import datetime
    from decimal import Decimal
    op.bulk_insert(costo, [{"id": "cm-1459397", "numero_orden": "1459397", "costo_usd": Decimal("32.55"), "creado": datetime(2026, 12, 30),
                            "nota": "Combo: KL116COMBOGAMERRGB 8,34 + MONI-OFFICE-21.5IFHD 24,21 (pedido de Maxx, 30/12/2026)"}])


def downgrade() -> None:
    op.drop_index("ix_costo_manual_orden_numero_orden", table_name="costo_manual_orden")
    op.drop_table("costo_manual_orden")
    op.drop_index("ix_orden_eliminada_ecom_estado", table_name="orden_eliminada_ecom")
    op.drop_index("ix_orden_eliminada_ecom_numero_orden", table_name="orden_eliminada_ecom")
    op.drop_table("orden_eliminada_ecom")
