"""Create hosted account, invitation, and session tables."""

from alembic import op

from accounts import metadata

revision = "0002_accounts"
down_revision = "0001_temporal"
branch_labels = None
depends_on = None


def upgrade() -> None:
    metadata.create_all(bind=op.get_bind(), checkfirst=True)


def downgrade() -> None:
    metadata.drop_all(bind=op.get_bind(), checkfirst=True)
