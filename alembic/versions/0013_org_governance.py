"""Organization status and declared identity, versioned organization mandates, SBN conduct thresholds

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-08 09:00:00
"""
from alembic import op
import sqlalchemy as sa
import sourceloop.data.models
from sourceloop.data.models import postgres_trigger_ddl, sqlite_trigger_ddl_v4

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('org_mandate',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('org_id', sa.Uuid(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('side', sa.String(length=10), nullable=False),
    sa.Column('payload', sa.JSON(), nullable=False),
    sa.Column('signature', sa.String(length=64), nullable=False),
    sa.Column('note', sa.String(length=300), nullable=False),
    sa.Column('created_by', sa.Uuid(), nullable=False),
    sa.Column('created_at', sourceloop.data.models.UTCDateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['created_by'], ['app_user.id'], ),
    sa.ForeignKeyConstraint(['org_id'], ['organization.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('org_id', 'version', name='uq_org_mandate_version')
    )
    op.create_index(op.f('ix_org_mandate_org_id'), 'org_mandate', ['org_id'], unique=False)
    with op.batch_alter_table('organization') as b:
        b.add_column(sa.Column('status', sa.String(length=20), nullable=False, server_default='ACTIVE'))  # organizations that exist today stay active
        b.add_column(sa.Column('legal_name', sa.String(length=200), nullable=True))
        b.add_column(sa.Column('signatory', sa.String(length=200), nullable=True))
        b.add_column(sa.Column('status_reason', sa.String(length=300), nullable=True))
        b.add_column(sa.Column('mandate_version', sa.Integer(), nullable=True))
    with op.batch_alter_table('app_setting') as b:
        b.add_column(sa.Column('conduct_warn_at', sa.Integer(), nullable=False, server_default='2'))
        b.add_column(sa.Column('conduct_review_at', sa.Integer(), nullable=False, server_default='5'))
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite':
        for _t, _n, stmt in sqlite_trigger_ddl_v4():
            op.execute(stmt)
    elif bind.dialect.name == 'postgresql':
        for t, _n, stmt in postgres_trigger_ddl():
            if t == 'org_mandate':
                op.execute(stmt)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite':
        op.execute('DROP TRIGGER IF EXISTS org_mandate_no_update')
        op.execute('DROP TRIGGER IF EXISTS org_mandate_no_delete')
    elif bind.dialect.name == 'postgresql':
        op.execute('DROP TRIGGER IF EXISTS org_mandate_no_update ON org_mandate')
        op.execute('DROP TRIGGER IF EXISTS org_mandate_no_delete ON org_mandate')
    with op.batch_alter_table('app_setting') as b:
        b.drop_column('conduct_review_at')
        b.drop_column('conduct_warn_at')
    with op.batch_alter_table('organization') as b:
        for c in ('mandate_version', 'status_reason', 'signatory', 'legal_name', 'status'):
            b.drop_column(c)
    op.drop_index(op.f('ix_org_mandate_org_id'), table_name='org_mandate')
    op.drop_table('org_mandate')
