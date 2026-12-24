"""Prompt registry invariants using synthetic tenants and a rolled-back transaction."""
import os
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from packages.common.prompts import PromptNotFound, create_template, create_version, promote, render_version, resolve

pytestmark = pytest.mark.asyncio
SCHEMA = {'type': 'object', 'properties': {'name': {'type': 'string', 'maxLength': 10}},
          'required': ['name'], 'additionalProperties': False}


async def test_versions_are_immutable_scoped_and_promotion_is_visible():
    if not os.getenv('RUN_LOCAL_INFRA_TESTS'):
        pytest.skip('isolated PostgreSQL required')
    engine = create_async_engine(os.environ['DATABASE_URL'])
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                team, other = uuid4(), uuid4()
                for identifier in (team, other):
                    await connection.execute(text("INSERT INTO teams (id,name,rpm,budget_inr,blocked_topics) VALUES (:id,'synthetic',60,100,'[]')"), {'id': identifier})
                template = await create_template(connection, team, 'refund-resolution')
                first, first_number = await create_version(connection, team, template, 'Hello {{name}}', SCHEMA, 'test-actor')
                second, second_number = await create_version(connection, team, template, 'Goodbye {{name}}', SCHEMA, 'test-actor')
                assert (first_number, second_number) == (1, 2)
                await promote(connection, team, template, 1, 'production')
                old = await resolve(connection, team, 'refund-resolution', 'production')
                assert old['id'] == first
                assert render_version(old['content'], old['variables_schema'], {'name': 'Sam'}) == 'Hello Sam'
                await promote(connection, team, template, 2, 'production')
                assert (await resolve(connection, team, 'refund-resolution', 'production'))['id'] == second
                assert (await resolve(connection, team, 'refund-resolution', 1))['id'] == first
                with pytest.raises(PromptNotFound):
                    await resolve(connection, other, 'refund-resolution', 1)
                with pytest.raises(PromptNotFound):
                    await promote(connection, other, template, 1, 'production')
                with pytest.raises(PromptNotFound):
                    await create_version(connection, other, template, 'Hi {{name}}', SCHEMA, 'test-actor')
                with pytest.raises(ValueError):
                    render_version(old['content'], old['variables_schema'], {})
                with pytest.raises(ValueError):
                    render_version(old['content'], old['variables_schema'], {'name': 'x' * 11})
                async with connection.begin_nested() as savepoint:
                    with pytest.raises(DBAPIError):
                        await connection.execute(text("UPDATE prompt_versions SET content='modified' WHERE id=:id"), {'id': first})
                    await savepoint.rollback()
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()
