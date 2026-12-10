"""Envíos reales de ML guardados en la base (ml_envio_item / ml_envio_cuenta / ml_envio_corrida)

Revision ID: r2g3h4i5j6k7
Revises: q1f2a3b4c5d6
Create Date: 2026-12-10 09:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'r2g3h4i5j6k7'
down_revision: Union[str, Sequence[str], None] = 'q1f2a3b4c5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "ml_envio_item",
        sa.Column("item_id", sa.String(24), primary_key=True),
        sa.Column("cuenta", sa.String(8), nullable=False),
        sa.Column("shipping_id", sa.String(32), nullable=True),
        sa.Column("orden_id", sa.String(32), nullable=True),
        sa.Column("pack_id", sa.String(32), nullable=True),
        sa.Column("fecha_venta", sa.DateTime(), nullable=True),
        sa.Column("estado", sa.String(16), nullable=False, server_default="pendiente"),
        sa.Column("cost_type", sa.String(16), nullable=True),
        sa.Column("costo_envio", sa.Numeric(14, 2), nullable=True),
        sa.Column("error_codigo", sa.String(16), nullable=False, server_default=""),
        sa.Column("error_detalle", sa.String(200), nullable=False, server_default=""),
        sa.Column("intentos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("consultado_en", sa.DateTime(), nullable=True),
        sa.Column("actualizado", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_ml_envio_item_cuenta", "ml_envio_item", ["cuenta"])
    op.create_index("ix_ml_envio_item_shipping_id", "ml_envio_item", ["shipping_id"])
    op.create_index("ix_ml_envio_item_fecha_venta", "ml_envio_item", ["fecha_venta"])
    op.create_index("ix_ml_envio_item_estado", "ml_envio_item", ["estado"])
    op.create_table(
        "ml_envio_cuenta",
        sa.Column("cuenta", sa.String(8), primary_key=True),
        sa.Column("desde_ok", sa.DateTime(), nullable=True),
        sa.Column("ultimo_error", sa.String(200), nullable=False, server_default=""),
        sa.Column("actualizado", sa.DateTime(), nullable=True),
    )
    op.create_table(
        "ml_envio_corrida",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("estado", sa.String(16), nullable=False, server_default="en_curso"),
        sa.Column("origen", sa.String(16), nullable=False, server_default="automatica"),
        sa.Column("creado", sa.DateTime(), nullable=True),
        sa.Column("terminado", sa.DateTime(), nullable=True),
        sa.Column("heartbeat", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("dueno", sa.String(64), nullable=False, server_default=""),
        sa.Column("etapa", sa.String(24), nullable=False, server_default=""),
        sa.Column("detalle", sa.String(200), nullable=False, server_default=""),
        sa.Column("paginas_ordenes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("envios_consultados", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("publicaciones_nuevas", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("descartadas", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("fallos", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
    )
    op.create_index("ix_ml_envio_corrida_estado", "ml_envio_corrida", ["estado"])
    op.create_index("ix_ml_envio_corrida_terminado", "ml_envio_corrida", ["terminado"])


def downgrade() -> None:
    op.drop_table("ml_envio_corrida")
    op.drop_table("ml_envio_cuenta")
    op.drop_table("ml_envio_item")
