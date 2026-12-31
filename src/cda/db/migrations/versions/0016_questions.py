"""Preserve original answers, question evidence and the rules used for a run."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0016_questions"
down_revision = "0015_finding_elements"
branch_labels = None
depends_on = None

OLD_KEY = "uq_finding_elements_finding_id_element_id"


def upgrade() -> None:
    op.add_column("check_sets", sa.Column("snapshot", JSONB()))
    op.add_column("findings", sa.Column("raw_answers", JSONB()))
    op.add_column(
        "findings",
        sa.Column("review_reasons", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    for name, default in (("question_key", "main"), ("object_id", "single")):
        op.add_column(
            "finding_elements", sa.Column(name, sa.Text(), nullable=False, server_default=default)
        )
    op.drop_constraint(OLD_KEY, "finding_elements", type_="unique")
    op.create_unique_constraint(
        "uq_finding_question",
        "finding_elements",
        ["finding_id", "element_id", "question_key", "object_id"],
    )
    op.add_column(
        "evidence",
        sa.Column(
            "finding_element_id",
            sa.UUID(),
            sa.ForeignKey("finding_elements.id", ondelete="CASCADE"),
        ),
    )


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM findings WHERE raw_answers IS NOT NULL "
            "OR review_reasons <> '[]'::jsonb) OR EXISTS (SELECT FROM finding_elements "
            "WHERE question_key <> 'main' OR object_id <> 'single')"
        )
    ):
        raise RuntimeError("The previous schema cannot represent question-level findings")
    op.drop_column("evidence", "finding_element_id")
    op.drop_constraint("uq_finding_question", "finding_elements", type_="unique")
    op.create_unique_constraint(OLD_KEY, "finding_elements", ["finding_id", "element_id"])
    op.drop_column("finding_elements", "object_id")
    op.drop_column("finding_elements", "question_key")
    op.drop_column("findings", "review_reasons")
    op.drop_column("findings", "raw_answers")
    op.drop_column("check_sets", "snapshot")
