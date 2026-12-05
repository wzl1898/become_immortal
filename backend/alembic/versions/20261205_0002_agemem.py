"""Add per-save AgeMem storage and shared STM."""
from alembic import op
import sqlalchemy as sa

import db

revision = "0002_agemem"
down_revision = "0001_temporal"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("saves")}
    for column in db.saves.columns:
        if column.name in {"memory_mode", "stm", "memory_selection"} and column.name not in columns:
            op.add_column("saves", sa.Column(column.name, column.type, nullable=False, server_default=column.server_default.arg))
    db.memory_items.create(bind, checkfirst=True)
    db.memory_operations.create(bind, checkfirst=True)
    if bind.dialect.name == "postgresql" and bind.exec_driver_sql("SELECT 1 FROM pg_available_extensions WHERE name='vector' AND (SELECT rolsuper FROM pg_roles WHERE rolname=current_user)").first():
        bind.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector")


def downgrade():
    bind = op.get_bind()
    db.memory_operations.drop(bind, checkfirst=True)
    db.memory_items.drop(bind, checkfirst=True)
    for name in ("memory_selection", "stm", "memory_mode"):
        op.drop_column("saves", name)
