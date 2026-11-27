"""Empty base revision; domain schema is introduced by later tasks."""

revision = "0001_base"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create the baseline revision; application access is prepared explicitly."""
    pass


def downgrade() -> None:
    """There are no domain objects in the baseline revision."""
    pass
