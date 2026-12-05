"""Reestructura ML, etapa 1: corridas de extracción, publicaciones, avance por etapa y fallos (SOLO tablas nuevas, no toca ninguna existente)

Revision ID: o9d0e1f2a3b4
Revises: n8c9d0e1f2a3
Create Date: 2026-12-05 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'o9d0e1f2a3b4'
down_revision: Union[str, Sequence[str], None] = 'n8c9d0e1f2a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'rml_corrida',
        sa.Column('id', sa.String(length=36), primary_key=True),
        sa.Column('estado', sa.String(length=16), nullable=False, server_default='en_curso'),
        sa.Column('creado', sa.DateTime(), nullable=True),
        sa.Column('actualizado', sa.DateTime(), nullable=True),
        sa.Column('terminado', sa.DateTime(), nullable=True),
        sa.Column('heartbeat', sa.BigInteger(), nullable=False, server_default='0'),
        sa.Column('dueno', sa.String(length=64), nullable=False, server_default=''),
        sa.Column('iniciado_por', sa.String(length=40), nullable=False, server_default=''),
        sa.Column('hoy', sa.String(length=10), nullable=False, server_default=''),
        sa.Column('cuentas', sa.Text(), nullable=False, server_default='[]'),
        sa.Column('pasos', sa.Text(), nullable=False, server_default='[]'),
        sa.Column('estados', sa.Text(), nullable=False, server_default='[]'),
        sa.Column('hechos', sa.Text(), nullable=False, server_default='[]'),
        sa.Column('etapa', sa.String(length=24), nullable=False, server_default=''),
        sa.Column('cuenta_actual', sa.String(length=8), nullable=False, server_default=''),
        sa.Column('hecho', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('total', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('detalle', sa.String(length=200), nullable=False, server_default=''),
        sa.Column('fallos', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('error', sa.Text(), nullable=False, server_default=''),
    )
    op.create_index('ix_rml_corrida_estado', 'rml_corrida', ['estado'])
    op.create_table(
        'rml_publicacion',
        sa.Column('item_id', sa.String(length=24), primary_key=True),
        sa.Column('corrida_id', sa.String(length=36), nullable=False),
        sa.Column('cuenta', sa.String(length=8), nullable=False),
        sa.Column('datos', sa.Text(), nullable=False),
        sa.Column('actualizado', sa.DateTime(), nullable=True),
    )
    op.create_index('ix_rml_publicacion_corrida_id', 'rml_publicacion', ['corrida_id'])
    op.create_index('ix_rml_publicacion_cuenta', 'rml_publicacion', ['cuenta'])
    op.create_table(
        'rml_checkpoint',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('corrida_id', sa.String(length=36), nullable=False),
        sa.Column('nombre', sa.String(length=80), nullable=False),
        sa.Column('datos', sa.Text(), nullable=False),
    )
    op.create_index('ix_rml_checkpoint_corrida_id', 'rml_checkpoint', ['corrida_id'])
    op.create_index('ix_rml_checkpoint_nombre', 'rml_checkpoint', ['nombre'])
    op.create_table(
        'rml_fallo',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column('corrida_id', sa.String(length=36), nullable=False),
        sa.Column('etapa', sa.String(length=24), nullable=False, server_default=''),
        sa.Column('cuenta', sa.String(length=8), nullable=False, server_default=''),
        sa.Column('detalle', sa.String(length=300), nullable=False, server_default=''),
        sa.Column('error', sa.String(length=120), nullable=False, server_default=''),
        sa.Column('creado', sa.DateTime(), nullable=True),
    )
    op.create_index('ix_rml_fallo_corrida_id', 'rml_fallo', ['corrida_id'])


def downgrade() -> None:
    op.drop_table('rml_fallo')
    op.drop_table('rml_checkpoint')
    op.drop_table('rml_publicacion')
    op.drop_table('rml_corrida')
