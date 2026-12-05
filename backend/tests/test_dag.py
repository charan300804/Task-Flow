import json
import uuid
from typing import Dict, List
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, get_db
from app.core.redis import get_redis
from app.core.security import get_password_hash
from app.main import app
from app.models import Job, JobStatus, User, UserRole
from app.services.dag_service import (
    propagate_upstream_failure_async,
    trigger_downstream_jobs_async,
    validate_workflow_dag,
    would_create_cycle,
)
from app.services.queue_service import QueueService
from app.schemas.workflow import WorkflowNodeCreate


class FakeRedis:
    """Minimal async in-memory Redis double for DAG tests."""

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

    async def ping(self) -> bool:
        return True


@pytest_asyncio.fixture
async def dag_env():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    fake_redis = FakeRedis()

    async with session_factory() as seed_db:
        user = User(
            id=str(uuid.uuid4()),
            name="DAG Runner",
            email="dag@taskflow.io",
            hashed_password=get_password_hash("dagpass123"),
            role=UserRole.USER,
        )
        seed_db.add(user)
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
        login = await client.post(
            "/auth/login",
            data={"username": "dag@taskflow.io", "password": "dagpass123"},
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        yield client, session_factory, fake_redis, headers

    app.dependency_overrides.clear()
    await engine.dispose()


def test_validate_workflow_dag_topological_order_and_cycle_rejection():
    nodes = [
        WorkflowNodeCreate(node_id="infer", depends_on=["train"]),
        WorkflowNodeCreate(node_id="preprocess", depends_on=[]),
        WorkflowNodeCreate(node_id="train", depends_on=["preprocess"]),
    ]
    ordered = validate_workflow_dag(nodes)
    assert [n.node_id for n in ordered] == ["preprocess", "train", "infer"]

    # Self-dependency cycle
    with pytest.raises(ValueError, match="Cycle detected"):
        validate_workflow_dag([WorkflowNodeCreate(node_id="a", depends_on=["a"])])

    # Multi-node cycle (a -> b -> c -> a)
    with pytest.raises(ValueError, match="Cycle detected"):
        validate_workflow_dag([
            WorkflowNodeCreate(node_id="a", depends_on=["c"]),
            WorkflowNodeCreate(node_id="b", depends_on=["a"]),
            WorkflowNodeCreate(node_id="c", depends_on=["b"]),
        ])

    assert would_create_cycle([("a", "b"), ("b", "c")], "c", "a") is True
    assert would_create_cycle([("a", "b"), ("b", "c")], "a", "c") is False


@pytest.mark.asyncio
async def test_ml_pipeline_dag_execution_order(dag_env):
    client, session_factory, fake_redis, headers = dag_env

    res = await client.post(
        "/api/workflows",
        headers=headers,
        json={
            "name": "ML Pipeline",
            "nodes": [
                {
                    "node_id": "preprocessing",
                    "step_name": "Preprocess",
                    "job_type": "DATA_PROCESSING",
                    "priority": 5,
                    "depends_on": [],
                },
                {
                    "node_id": "training",
                    "step_name": "Train",
                    "job_type": "ML_PREDICTION",
                    "priority": 6,
                    "depends_on": ["preprocessing"],
                },
                {
                    "node_id": "inference",
                    "step_name": "Inference",
                    "job_type": "PYTHON_TASK",
                    "priority": 5,
                    "depends_on": ["training"],
                },
            ],
        },
    )
    assert res.status_code == 201
    wf = res.json()
    assert wf["total_jobs"] == 3
    assert len(wf["edges"]) == 2

    jobs_by_step = {j["step_name"]: j for j in wf["jobs"]}
    prep_id = jobs_by_step["Preprocess"]["id"]
    train_id = jobs_by_step["Train"]["id"]
    infer_id = jobs_by_step["Inference"]["id"]

    # Only preprocessing should be queued initially
    assert jobs_by_step["Preprocess"]["status"] == "QUEUED"
    assert jobs_by_step["Train"]["status"] == "PENDING"
    assert jobs_by_step["Inference"]["status"] == "PENDING"
    assert len(fake_redis.lists.get("taskflow:queue:default", [])) == 1
    assert len(fake_redis.lists.get("taskflow:queue:ml", [])) == 0

    # Simulate worker finishing preprocessing -> training gets queued, inference stays PENDING
    async with session_factory() as db:
        prep_job = (await db.execute(select(Job).where(Job.id == prep_id))).scalar_one()
        prep_job.status = JobStatus.SUCCESS
        triggered = await trigger_downstream_jobs_async(db, QueueService(fake_redis), prep_id)
        await db.commit()
        assert triggered == [train_id]

    assert len(fake_redis.lists.get("taskflow:queue:ml", [])) == 1

    # Simulate worker finishing training -> inference gets queued
    async with session_factory() as db:
        train_job = (await db.execute(select(Job).where(Job.id == train_id))).scalar_one()
        train_job.status = JobStatus.SUCCESS
        triggered = await trigger_downstream_jobs_async(db, QueueService(fake_redis), train_id)
        await db.commit()
        assert triggered == [infer_id]

    wf_detail = (await client.get(f"/api/workflows/{wf['workflow_id']}", headers=headers)).json()
    steps = {j["step_name"]: j["status"] for j in wf_detail["jobs"]}
    assert steps == {"Preprocess": "SUCCESS", "Train": "SUCCESS", "Inference": "QUEUED"}


@pytest.mark.asyncio
async def test_dag_cycle_rejected_and_failure_blocks_downstream(dag_env):
    client, session_factory, fake_redis, headers = dag_env

    # 1. Cycle in POST /api/workflows returns 400
    bad_res = await client.post(
        "/api/workflows",
        headers=headers,
        json={
            "name": "Cyclic Pipeline",
            "nodes": [
                {"node_id": "a", "job_type": "GENERIC", "depends_on": ["b"]},
                {"node_id": "b", "job_type": "GENERIC", "depends_on": ["a"]},
            ],
        },
    )
    assert bad_res.status_code == 400
    assert "Cycle detected" in bad_res.json()["detail"]

    # 2. Fan-in & failure propagation
    p1 = (await client.post("/api/jobs", headers=headers, json={"job_type": "GENERIC"})).json()
    p2 = (await client.post("/api/jobs", headers=headers, json={"job_type": "GENERIC"})).json()
    child = (
        await client.post(
            "/api/jobs",
            headers=headers,
            json={"job_type": "GENERIC", "depends_on": [p1["id"], p2["id"]]},
        )
    ).json()
    assert child["status"] == "PENDING"

    # Completing only p1 must NOT trigger child yet
    async with session_factory() as db:
        j1 = (await db.execute(select(Job).where(Job.id == p1["id"]))).scalar_one()
        j1.status = JobStatus.SUCCESS
        triggered = await trigger_downstream_jobs_async(db, QueueService(fake_redis), p1["id"])
        await db.commit()
        assert triggered == []

    # Cancelling p2 blocks child as CANCELLED
    cancel_res = await client.post(f"/api/jobs/{p2['id']}/cancel", headers=headers)
    assert cancel_res.status_code == 200
    child_detail = (await client.get(f"/api/jobs/{child['id']}", headers=headers)).json()
    assert child_detail["status"] == "CANCELLED"
    assert "Blocked: upstream dependency" in child_detail["error_message"]


@pytest.mark.asyncio
async def test_add_job_dependency_endpoint_rejects_cycles(dag_env):
    client, _, _, headers = dag_env

    root = (await client.post("/api/jobs", headers=headers, json={"job_type": "GENERIC"})).json()
    mid = (
        await client.post(
            "/api/jobs",
            headers=headers,
            json={"job_type": "GENERIC", "depends_on": [root["id"]]},
        )
    ).json()
    leaf = (
        await client.post(
            "/api/jobs",
            headers=headers,
            json={"job_type": "GENERIC", "depends_on": [mid["id"]]},
        )
    ).json()

    # Self-dependency rejected
    self_res = await client.post(
        f"/api/jobs/{mid['id']}/dependencies",
        headers=headers,
        json={"parent_job_id": mid["id"]},
    )
    assert self_res.status_code == 400
    assert "Cycle detected" in self_res.json()["detail"]

    # Adding leaf -> mid edge would create mid -> leaf -> mid cycle
    cyc_res = await client.post(
        f"/api/jobs/{mid['id']}/dependencies",
        headers=headers,
        json={"parent_job_id": leaf["id"]},
    )
    assert cyc_res.status_code == 400
    assert "Cycle detected" in cyc_res.json()["detail"]

