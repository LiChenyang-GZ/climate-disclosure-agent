from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


def _alembic_config(pg_url: str) -> Config:
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", pg_url.replace("%", "%%"))
    return config


def test_migration_requires_database_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    root = Path(__file__).resolve().parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "src/cda/db/migrations"))

    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        command.upgrade(config, "head")


@pytest.mark.db
def test_upgrade_enables_vector_and_vector_column(pg_url: str) -> None:
    command.upgrade(_alembic_config(pg_url), "head")

    async def inspect_database() -> None:
        engine = create_async_engine(pg_url)
        async with engine.begin() as connection:
            extension = await connection.execute(
                text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
            )
            assert extension.scalar_one() == "vector"
            await connection.execute(text("CREATE TEMP TABLE vector_probe (embedding vector(3))"))
        await engine.dispose()

    import asyncio

    asyncio.run(inspect_database())


@pytest.mark.db
def test_downgrade_removes_vector_and_upgrade_succeeds_again(pg_url: str) -> None:
    config = _alembic_config(pg_url)
    command.upgrade(config, "head")
    command.downgrade(config, "base")

    async def inspect_database() -> None:
        engine = create_async_engine(pg_url)
        async with engine.connect() as connection:
            extension = await connection.execute(
                text("SELECT extname FROM pg_extension WHERE extname = 'vector'")
            )
            assert extension.scalar_one_or_none() is None
        await engine.dispose()

    import asyncio

    asyncio.run(inspect_database())
    command.upgrade(config, "head")


@pytest.mark.db
def test_upgrade_head_twice_is_noop(pg_url: str) -> None:
    config = _alembic_config(pg_url)

    command.upgrade(config, "head")
    command.upgrade(config, "head")


@pytest.mark.db
def test_llm_call_response_column(pg_url: str) -> None:
    # D89: calls recorded before 0012 stay NULL; downgrade to 0011 and back.
    config = _alembic_config(pg_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0011_proposed_status")
    command.upgrade(config, "head")

    async def inspect_database() -> None:
        engine = create_async_engine(pg_url)
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    text(
                        "SELECT is_nullable, column_default, data_type FROM information_schema.columns"
                        " WHERE table_name = 'llm_calls' AND column_name = 'response'"
                    )
                )
            ).one()
        await engine.dispose()
        assert tuple(row) == ("YES", None, "jsonb")

    import asyncio

    asyncio.run(inspect_database())


@pytest.mark.db
def test_proposed_status_column_and_constraint(pg_url: str) -> None:
    # D88: findings stored before 0011 stay NULL; downgrade removes column and constraint.
    config = _alembic_config(pg_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0010_run_settings")
    command.upgrade(config, "head")

    async def inspect_database() -> None:
        engine = create_async_engine(pg_url)
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    text(
                        "SELECT is_nullable, column_default, data_type FROM information_schema.columns"
                        " WHERE table_name = 'findings' AND column_name = 'proposed_status'"
                    )
                )
            ).one()
            check = (
                await connection.execute(
                    text(
                        "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                        " WHERE conname = 'ck_findings_proposed_status'"
                    )
                )
            ).scalar_one()
        await engine.dispose()
        assert tuple(row) == ("YES", None, "text")
        assert "needs_review" not in check and "partial_evidence" in check

    import asyncio

    asyncio.run(inspect_database())


@pytest.mark.db
def test_run_settings_column_is_nullable_without_default(pg_url: str) -> None:
    # D87: runs recorded before 0010 stay NULL ("not recorded"), never a guessed default.
    config = _alembic_config(pg_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0009_salesforce")
    command.upgrade(config, "head")

    async def inspect_database() -> None:
        engine = create_async_engine(pg_url)
        async with engine.connect() as connection:
            row = (
                await connection.execute(
                    text(
                        "SELECT is_nullable, column_default, data_type FROM information_schema.columns"
                        " WHERE table_name = 'runs' AND column_name = 'settings'"
                    )
                )
            ).one()
        await engine.dispose()
        assert tuple(row) == ("YES", None, "jsonb")

    import asyncio

    asyncio.run(inspect_database())


@pytest.mark.db
@pytest.mark.parametrize("status", ["issue_found", "no_issue_found", "not_applicable"])
async def test_check_shape_statuses(db, rows, status):
    params = {**rows, "status": status}
    await db.execute(
        text(
            "INSERT INTO findings(run_id, check_id, status, proposed_status, rationale, steps, cost_usd) "
            "VALUES (:run, 'A2', :status, :status, 'Reviewed', 1, 0)"
        ),
        params,
    )
    await db.execute(
        text(
            "INSERT INTO reviews(finding_id, reviewer_id, decision, new_status, note) "
            "VALUES (:finding, :user, 'change_status', :status, 'Reviewed the source')"
        ),
        params,
    )


def change_scan_method(connection, direction):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module("cda.db.migrations.versions.0014_method_s")
    assert migration.down_revision == "0013_check_shapes"
    with Operations.context(MigrationContext.configure(connection)):
        getattr(migration, direction)()


@pytest.mark.db
async def test_scan_upgrade_downgrade(db, rows):
    from sqlalchemy.exc import IntegrityError

    sql = text("UPDATE runs SET method='S' WHERE id=:run")
    await db.run_sync(change_scan_method, "downgrade")
    with pytest.raises(IntegrityError):
        async with db.begin_nested():
            await db.execute(sql, rows)
    await db.run_sync(change_scan_method, "upgrade")
    await db.execute(sql, rows)


@pytest.mark.db
async def test_scan_downgrade_in_use(db, rows):
    await db.execute(text("UPDATE runs SET method='S' WHERE id=:run"), rows)
    with pytest.raises(RuntimeError, match="downgrade.*S"):
        await db.run_sync(change_scan_method, "downgrade")


def downgrade_shapes(connection):
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = import_module("cda.db.migrations.versions.0013_check_shapes")
    with Operations.context(MigrationContext.configure(connection)):
        migration.downgrade()


@pytest.mark.db
@pytest.mark.parametrize("column", ["status", "proposed_status", "new_status"])
async def test_check_shapes_blocks_lossy_downgrade(db, rows, column):
    if column == "new_status":
        await db.execute(
            text(
                "INSERT INTO reviews(finding_id, reviewer_id, decision, new_status, note) "
                "VALUES (:finding, :user, 'change_status', 'issue_found', 'Reviewed the source')"
            ),
            rows,
        )
    else:
        await db.execute(
            text(f"UPDATE findings SET {column}='issue_found' WHERE id=:finding"), rows
        )
    with pytest.raises(RuntimeError, match="downgrade.*" + column):
        await db.run_sync(downgrade_shapes)


@pytest.mark.db
async def test_check_shapes_clean_downgrade(db, rows):
    from sqlalchemy.exc import IntegrityError

    await db.run_sync(downgrade_shapes)
    for sql in [
        "UPDATE findings SET status='issue_found' WHERE id=:finding",
        "UPDATE findings SET proposed_status='no_issue_found' WHERE id=:finding",
        (
            "INSERT INTO reviews(finding_id, reviewer_id, decision, new_status, note) "
            "VALUES (:finding, :user, 'change_status', 'not_applicable', 'Reviewed the source')"
        ),
    ]:
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                await db.execute(text(sql), rows)


@pytest.mark.db
@pytest.mark.parametrize("case", ["invalid", "duplicate", "roundtrip"])
async def test_element_migration(db, rows, case):
    from sqlalchemy.exc import IntegrityError

    def roundtrip(connection):
        from importlib import import_module

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        migration = import_module("cda.db.migrations.versions.0015_finding_elements")
        assert migration.down_revision == "0014_method_s"
        questions = import_module("cda.db.migrations.versions.0016_questions")
        assert questions.down_revision == migration.revision
        with Operations.context(MigrationContext.configure(connection)):
            questions.downgrade()
            migration.downgrade()
            migration.upgrade()
            questions.upgrade()

    if case == "roundtrip":
        await db.run_sync(roundtrip)
    statement = text(
        "INSERT INTO finding_elements(finding_id,element_id,required,answer) VALUES (:finding,:eid,true,:answer)"
    )
    await db.execute(statement, dict(rows, eid="G1.1", answer="present"))
    await db.execute(
        text(
            "INSERT INTO evidence(finding_id,unit_id,quote,role,element_id) VALUES (:finding,:unit,'Scope 1 emissions','supports','G1.1')"
        ),
        rows,
    )
    if case == "roundtrip":
        await db.execute(
            text(
                "INSERT INTO finding_elements(finding_id,element_id,question_key,object_id,required,answer) "
                "VALUES (:finding,'G1.1','frequency','board',true,'absent'), "
                "(:finding,'G1.1','frequency','committee',true,'unclear')"
            ),
            rows,
        )
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                await db.execute(
                    text(
                        "UPDATE evidence SET finding_element_id=gen_random_uuid() WHERE finding_id=:finding"
                    ),
                    rows,
                )
    if case != "roundtrip":
        with pytest.raises(IntegrityError):
            async with db.begin_nested():
                await db.execute(
                    statement,
                    dict(
                        rows,
                        eid="G1.2" if case == "invalid" else "G1.1",
                        answer="bad" if case == "invalid" else "absent",
                    ),
                )
