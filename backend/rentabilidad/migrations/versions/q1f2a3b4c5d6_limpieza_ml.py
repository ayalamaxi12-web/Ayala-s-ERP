"""Limpieza ML, fase 1: copia consultable del análisis (lm_publicacion), decisiones (lm_decision) e historial (lm_decision_hist). SOLO tablas nuevas.

Revision ID: q1f2a3b4c5d6
Revises: p0e1f2a3b4c5
Create Date: 2026-12-10 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'q1f2a3b4c5d6'
down_revision: Union[str, Sequence[str], None] = 'p0e1f2a3b4c5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None



def upgrade() -> None:
    op.create_table(
        'lm_publicacion',
        sa.Column('item_id', sa.String(length=24), primary_key=True),
        sa.Column('corrida_id', sa.String(length=36), nullable=False),
        sa.Column('cuenta', sa.String(length=8), nullable=False),
        sa.Column('sku_key', sa.String(length=80), nullable=False, server_default=''),
        sa.Column('sku', sa.String(length=200), nullable=False, server_default=''),
        sa.Column('titulo', sa.String(length=300), nullable=False, server_default=''),
        sa.Column('categoria_id', sa.String(length=24), nullable=False, server_default=''),
        sa.Column('categoria', sa.String(length=200), nullable=False, server_default=''),
        sa.Column('estado_ml', sa.String(length=16), nullable=False, server_default=''),
        sa.Column('precio', sa.Numeric(18, 2), nullable=True),
        sa.Column('stock', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('forma_venta', sa.String(length=80), nullable=False, server_default=''),
        sa.Column('es_full', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('clase', sa.String(length=20), nullable=False, server_default=''),
        sa.Column('decision', sa.String(length=24), nullable=False, server_default=''),
        sa.Column('motivo', sa.Text(), nullable=False, server_default=''),
        sa.Column('ventas_90', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('ventas_365', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('ventas_monto_365', sa.Numeric(18, 2), nullable=True),
        sa.Column('visitas_365', sa.Integer(), nullable=True),
        sa.Column('edad_dias', sa.Integer(), nullable=True),
        sa.Column('margen_pct', sa.Numeric(10, 6), nullable=True),
        sa.Column('margen_monto', sa.Numeric(18, 2), nullable=True),
        sa.Column('estado_match', sa.String(length=24), nullable=False, server_default=''),
        sa.Column('catalogo_estado', sa.String(length=32), nullable=False, server_default=''),
        sa.Column('catalogo_actual', sa.String(length=32), nullable=False, server_default=''),
        sa.Column('catalogo_destino', sa.String(length=32), nullable=False, server_default=''),
        sa.Column('catalogo_motivo', sa.Text(), nullable=False, server_default=''),
        sa.Column('gtin', sa.String(length=32), nullable=False, server_default=''),
        sa.Column('pack_qty', sa.Integer(), nullable=True),
        sa.Column('permalink', sa.String(length=300), nullable=False, server_default=''),
        sa.Column('datos_incompletos', sa.Text(), nullable=False, server_default=''),
        sa.Column('extra', sa.Text(), nullable=False, server_default='{}'),
    )
    for c in ('corrida_id', 'cuenta', 'sku_key', 'categoria_id', 'estado_ml', 'decision'):
        op.create_index(f'ix_lm_publicacion_{c}', 'lm_publicacion', [c])
    op.create_table(
        'lm_decision',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('cola', sa.String(length=16), nullable=False),
        sa.Column('clave', sa.String(length=120), nullable=False),
        sa.Column('sku_key', sa.String(length=80), nullable=False, server_default=''),
        sa.Column('propuesta', sa.Text(), nullable=False, server_default='{}'),
        sa.Column('decision', sa.String(length=24), nullable=False, server_default=''),
        sa.Column('destino', sa.String(length=60), nullable=False, server_default=''),
        sa.Column('estado', sa.String(length=12), nullable=False, server_default='propuesta'),
        sa.Column('responsable', sa.String(length=40), nullable=False, server_default=''),
        sa.Column('decidido_por', sa.String(length=40), nullable=False, server_default=''),
        sa.Column('decidido_en', sa.DateTime(), nullable=True),
        sa.Column('confirmo_ventas_90', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('confirmo_unica_activa', sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column('nota', sa.String(length=300), nullable=False, server_default=''),
        sa.Column('ejecutado_en', sa.DateTime(), nullable=True),
        sa.Column('ejecutado_por', sa.String(length=40), nullable=False, server_default=''),
        sa.Column('creado', sa.DateTime(), nullable=True),
        sa.Column('actualizado', sa.DateTime(), nullable=True),
        sa.UniqueConstraint('cola', 'clave', name='uq_lm_decision_cola_clave'),
    )
    for c in ('cola', 'sku_key', 'estado', 'responsable'):
        op.create_index(f'ix_lm_decision_{c}', 'lm_decision', [c])
    op.create_table(
        'lm_decision_hist',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('decision_id', sa.Integer(), nullable=False),
        sa.Column('cola', sa.String(length=16), nullable=False, server_default=''),
        sa.Column('clave', sa.String(length=120), nullable=False, server_default=''),
        sa.Column('accion', sa.String(length=16), nullable=False, server_default=''),
        sa.Column('usuario', sa.String(length=40), nullable=False, server_default=''),
        sa.Column('en', sa.DateTime(), nullable=True),
        sa.Column('antes', sa.Text(), nullable=False, server_default=''),
        sa.Column('despues', sa.Text(), nullable=False, server_default=''),
        sa.Column('nota', sa.String(length=300), nullable=False, server_default=''),
    )
    op.create_index('ix_lm_decision_hist_decision_id', 'lm_decision_hist', ['decision_id'])


def downgrade() -> None:
    op.drop_index('ix_lm_decision_hist_decision_id', table_name='lm_decision_hist')
    op.drop_table('lm_decision_hist')
    for c in ('responsable', 'estado', 'sku_key', 'cola'):
        op.drop_index(f'ix_lm_decision_{c}', table_name='lm_decision')
    op.drop_table('lm_decision')
    for c in ('decision', 'estado_ml', 'categoria_id', 'sku_key', 'cuenta', 'corrida_id'):
        op.drop_index(f'ix_lm_publicacion_{c}', table_name='lm_publicacion')
    op.drop_table('lm_publicacion')
