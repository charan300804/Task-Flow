import json
import uuid
from typing import Dict, List
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base, get_db
from app.core.redis import get_redis
from app.core.security import get_password_hash
from app.main import app
from app.models import User, UserRole


class FakeRedis:
    """Minimal async in-memory Redis double for API and queue tests."""

    def __init__(self) -> None:
        self.lists: Dict[str, List[str]] = {}
        self.zsets: Dict[str, Dict[str, float]] = {}

    async def lpush(self, key: str, value: str) -> int:
        self.lists.setdefault(key, []).insert(0, value)
        return len(self.lists[key])

    async def llen(self, key: str) -> int:
        return len(self.lists.get(key, []))

    async def zadd(self, key: str, mapping: Dict[str, float]) -> int:
        zset = self.zsets.setdefault(key, {})
        zset.update(mapping)
        return len(mapping)

    async def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    async def zrangebyscore(self, key: str, min: float, max: float) -> List[str]:
        return [m for m, score in self.zsets.get(key, {}).items() if min <= score <= max]

    async def zrem(self, key: str, member: str) -> int:
        zset = self.zsets.get(key, {})
        if member in zset:
            del zset[member]
            return 1
        return 0

    async def ping(self) -> bool:
        return True


@pytest_asyncio.fixture
async def api_env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    fake_redis = FakeRedis()

    async with session_factory() as seed_db:
        test_user = User(
            id=str(uuid.uuid4()),
            name="Test Engineer",
            email="tester@taskflow.io",
            hashed_password=get_password_hash("password123"),
            role=UserRole.USER,
        )
        seed_db.add(test_user)
        await seed_db.commit()

    async def override_get_db():
        async with session_factory() as session:
            yield session

    async def override_get_redis():
        return fake_redis

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, session_factory, fake_redis

    app.dependency_overrides.clear()
    await engine.dispose()


async def _get_auth_headers(client: AsyncClient) -> Dict[str, str]:
    res = await client.post(
        "/auth/login",
        data={"username": "tester@taskflow.io", "password": "password123"},
    )
    assert res.status_code == 200
    token = res.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_root_endpoint(api_env):
    client, _, _ = api_env
    response = await client.get("/")
    assert response.status_code == 200
    data = response.json()
    assert data["name"] == "TaskFlow"
    assert data["status"] == "ONLINE"


@pytest.mark.asyncio
async def test_unauthorized_job_submission(api_env):
    client, _, _ = api_env
    res = await client.post(
        "/api/jobs",
        json={"job_type": "GENERIC", "priority": 5, "payload": {}},
    )
    assert res.status_code == 401


@pytest.mark.asyncio
async def test_job_submission_and_prometheus_metrics(api_env):
    client, _, fake_redis = api_env
    headers = await _get_auth_headers(client)

    submit_res = await client.post(
        "/api/jobs",
        headers=headers,
        json={"job_type": "DATA_PROCESSING", "priority": 7, "payload": {"items_count": 50}},
    )
    assert submit_res.status_code == 201
    job = submit_res.json()
    assert job["status"] == "QUEUED"
    assert len(fake_redis.lists.get("taskflow:queue:high", [])) == 1

    metrics_res = await client.get("/api/metrics/prometheus")
    assert metrics_res.status_code == 200
    body = metrics_res.text
    assert "taskflow_workers_unhealthy" in body
    assert "taskflow_dlq_jobs" in body
    assert "taskflow_oldest_queued_job_age_seconds" in body
    assert "taskflow_queue_depth" in body
