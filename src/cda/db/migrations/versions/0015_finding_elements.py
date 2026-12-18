"""Keep per-element answers and their supporting quotes."""

import sqlalchemy as sa
from alembic import op

revision = "0015_finding_elements"
down_revision = "0014_method_s"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "finding_elements",
        sa.Column("id", sa.UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "finding_id",
            sa.UUID(),
            sa.ForeignKey("findings.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("element_id", sa.Text(), nullable=False),
        sa.Column("required", sa.Boolean(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("relief_id", sa.Text()),
        sa.Column("note", sa.Text()),
        sa.CheckConstraint(
            "answer IN ('present', 'absent', 'unclear', 'relief', 'not_applicable')",
            name="ck_finding_elements_answer",
        ),
        sa.UniqueConstraint(
            "finding_id", "element_id", name="uq_finding_elements_finding_id_element_id"
        ),
    )
    op.create_index("ix_finding_elements_finding_id", "finding_elements", ["finding_id"])
    op.add_column("evidence", sa.Column("element_id", sa.Text()))


def downgrade() -> None:
    op.drop_column("evidence", "element_id")
    op.drop_table("finding_elements")
