"""Persist asynchronous narrative consistency judgments."""
from alembic import op

import db

revision = "0003_narrative_judgments"
down_revision = "0002_agemem"
branch_labels = None
depends_on = None


def upgrade():
    db.narrative_judgments.create(op.get_bind(), checkfirst=True)


def downgrade():
    db.narrative_judgments.drop(op.get_bind(), checkfirst=True)
