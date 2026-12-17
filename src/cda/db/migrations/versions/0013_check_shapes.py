"""Allow issue and applicability statuses for findings, proposals and reviews."""

import sqlalchemy as sa
from alembic import op

revision = "0013_check_shapes"
down_revision = "0012_llm_call_response"
branch_labels = None
depends_on = None

PROPOSED = ("evidence_found", "partial_evidence", "no_evidence_found", "inconsistent")
FINDING = (*PROPOSED, "needs_review", "not_checked", "error")
ADDED = ("no_issue_found", "issue_found", "not_applicable")
COLUMNS = (
    ("findings", "status", FINDING),
    ("findings", "proposed_status", PROPOSED),
    ("reviews", "new_status", FINDING),
)


def _replace(extra: tuple[str, ...]) -> None:
    for table, column, original in COLUMNS:
        name = f"ck_{table}_{column}"
        allowed = ", ".join(repr(value) for value in original + extra)
        op.drop_constraint(name, table, type_="check")
        op.create_check_constraint(name, table, f"{column} IN ({allowed})")


def upgrade() -> None:
    _replace(ADDED)


def downgrade() -> None:
    added = ", ".join(repr(value) for value in ADDED)
    for table, column, _ in COLUMNS:
        query = sa.text(f"SELECT {column} FROM {table} WHERE {column} IN ({added}) LIMIT 1")
        status = op.get_bind().scalar(query)
        if status is not None:
            raise RuntimeError(
                f"Cannot downgrade 0013_check_shapes: {table}.{column} uses {status}"
            )
    _replace(())
