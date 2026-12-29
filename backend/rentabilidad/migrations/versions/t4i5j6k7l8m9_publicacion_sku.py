"""Mapeo manual publicación de ML (+ variante) → SKU (publicacion_sku)

Revision ID: t4i5j6k7l8m9
Revises: s3h4i5j6k7l8
Create Date: 2026-12-28 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 't4i5j6k7l8m9'
down_revision: Union[str, Sequence[str], None] = 's3h4i5j6k7l8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "publicacion_sku",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("item_ml", sa.String(32), nullable=False),
        sa.Column("variacion_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("sku", sa.String(100), nullable=False),
        sa.Column("nota", sa.String(300), nullable=True),
        sa.Column("creado", sa.DateTime(), nullable=True),
        sa.Column("actualizado", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("item_ml", "variacion_id", name="uq_publicacion_sku_item_variacion"),
    )
    op.create_index("ix_publicacion_sku_item_ml", "publicacion_sku", ["item_ml"])


def downgrade() -> None:
    op.drop_table("publicacion_sku")
