import os

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    raise RuntimeError("Set TEST_DATABASE_URL to a dedicated PostgreSQL database ending in _test")
if not (make_url(TEST_DATABASE_URL).database or "").endswith("_test"):
    raise RuntimeError("Refusing to run integration tests: PostgreSQL database name must end in _test")

os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ.setdefault("JWT_SECRET", "integration-tests-only-secret-key-longer-than-32")

from app.db import Base, get_db
from app.main import active_uploads, api, app, connection_manager, rate_buckets
import app.main as main_module


@pytest_asyncio.fixture
async def client(tmp_path):
    test_engine = create_async_engine(TEST_DATABASE_URL, pool_pre_ping=True)
    session_factory = async_sessionmaker(test_engine, expire_on_commit=False)

    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.drop_all)
        await connection.run_sync(Base.metadata.create_all)

    async def override_get_db():
        async with session_factory() as session:
            yield session

    api.dependency_overrides[get_db] = override_get_db
    main_module.SessionLocal = session_factory
    main_module.UPLOAD_DIR = tmp_path / "uploads"
    main_module.UPLOAD_DIR.mkdir()
    active_uploads.clear()
    connection_manager.clear()
    rate_buckets.clear()

    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as test_client:
            yield test_client
    finally:
        api.dependency_overrides.clear()
        active_uploads.clear()
        async with test_engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await test_engine.dispose()


