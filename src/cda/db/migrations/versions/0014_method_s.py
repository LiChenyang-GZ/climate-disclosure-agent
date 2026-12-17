"""Allow whole-pack scans for absent and every checks."""

import sqlalchemy as sa
from alembic import op

revision = "0014_method_s"
down_revision = "0013_check_shapes"
branch_labels = None
depends_on = None


def _replace(methods: tuple[str, ...]) -> None:
    op.drop_constraint("ck_runs_method", "runs", type_="check")
    op.create_check_constraint("ck_runs_method", "runs", f"method IN {methods}")


def upgrade() -> None:
    _replace(("A", "B", "C", "LC", "S"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM runs WHERE method='S' LIMIT 1")):
        raise RuntimeError("Cannot downgrade 0014_method_s while a run uses method S")
    _replace(("A", "B", "C", "LC"))
