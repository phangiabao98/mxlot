import asyncio
from collections.abc import AsyncIterator, Iterator
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from mxlot_core.store import Store
from psycopg import sql
from sqlalchemy.engine import make_url
from testcontainers.community.postgres import PostgresContainer


def pytest_asyncio_loop_factories():
    return {"selector": asyncio.SelectorEventLoop}


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer("postgres:17-alpine", driver="psycopg") as postgres:
        yield postgres.get_connection_url()


@pytest.fixture
def database_url(postgres_url: str) -> Iterator[str]:
    url = make_url(postgres_url)
    admin_url = url.set(drivername="postgresql").render_as_string(hide_password=False)
    database_name = f"test_{uuid4().hex}"
    database = sql.Identifier(database_name)
    with psycopg.connect(admin_url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(database))
        try:
            yield url.set(database=database_name).render_as_string(hide_password=False)
        finally:
            connection.execute(sql.SQL("DROP DATABASE {}").format(database))


@pytest_asyncio.fixture
async def store(database_url: str) -> AsyncIterator[Store]:
    database = Store(database_url)
    try:
        await database.migrate()
        yield database
    finally:
        await database.close()
