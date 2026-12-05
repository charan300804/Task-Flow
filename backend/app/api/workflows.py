import uuid
from collections import defaultdict
from datetime import datetime, timezone
from typing import Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_current_user_optional
from app.api.jobs import serialize_job
from app.api.metrics import HAS_PROMETHEUS, JOBS_SUBMITTED_TOTAL
from app.core.database import get_db
from app.core.redis import get_redis
from app.models import Job, JobDependency, JobStatus, User
from app.schemas.workflow import WorkflowCreate, WorkflowEdge, WorkflowResponse
from app.services.dag_service import load_job_edge_maps_async, validate_workflow_dag
from app.services.queue_service import QueueService

router = APIRouter(prefix="/api/workflows", tags=["Workflows (DAG)"])


def _compute_workflow_status(jobs: List[Job]) -> str:
    statuses = {j.status for j in jobs}
    if not statuses:
        return "PENDING"
    if all(s == JobStatus.SUCCESS for s in statuses):
        return "SUCCESS"
    if any(s in {JobStatus.FAILED, JobStatus.DEAD_LETTER} for s in statuses):
        return "FAILED"
    if all(s == JobStatus.CANCELLED for s in statuses):
        return "CANCELLED"
    if any(s in {JobStatus.RUNNING, JobStatus.QUEUED, JobStatus.RETRYING} for s in statuses):
        return "RUNNING"
    return "PENDING"


def _build_workflow_response(
    workflow_id: str,
    jobs: List[Job],
    parents_map: Dict[str, List[str]],
    children_map: Dict[str, List[str]],
    name: Optional[str] = None,
) -> WorkflowResponse:
    ordered_jobs = sorted(jobs, key=lambda j: j.created_at)
    serialized_jobs = [serialize_job(j, parents_map, children_map) for j in ordered_jobs]

    edges: List[WorkflowEdge] = []
    job_id_set = {str(j.id) for j in ordered_jobs}
    for j in ordered_jobs:
        for child_id in children_map.get(str(j.id), []):
            if child_id in job_id_set:
                edges.append(WorkflowEdge(parent_job_id=str(j.id), child_job_id=child_id))

    completed = sum(1 for j in ordered_jobs if j.status == JobStatus.SUCCESS)
    failed = sum(1 for j in ordered_jobs if j.status in {JobStatus.FAILED, JobStatus.DEAD_LETTER, JobStatus.CANCELLED})
    inferred_name = name
    if not inferred_name and ordered_jobs:
        inferred_name = (ordered_jobs[0].payload or {}).get("_workflow_name")

    return WorkflowResponse(
        workflow_id=workflow_id,
        name=inferred_name,
        status=_compute_workflow_status(ordered_jobs),
        total_jobs=len(ordered_jobs),
        completed_jobs=completed,
        failed_jobs=failed,
        created_at=ordered_jobs[0].created_at if ordered_jobs else datetime.now(timezone.utc),
        jobs=serialized_jobs,
        edges=edges,
    )


@router.post("", response_model=WorkflowResponse, status_code=status.HTTP_201_CREATED)
async def create_workflow(
    workflow_in: WorkflowCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """
    Create and launch a multi-stage DAG workflow (e.g., preprocessing -> training -> inference).
    Validates topological order and rejects cycles before creating any jobs.
    Only root jobs (with no dependencies) are enqueued immediately; downstream stages remain PENDING
    until all upstream parent jobs succeed.
    """
    try:
        ordered_nodes = validate_workflow_dag(workflow_in.nodes)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    workflow_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    node_to_job: Dict[str, Job] = {}
    root_jobs: List[Job] = []

    for node in ordered_nodes:
        payload = dict(node.payload or {})
        if workflow_in.name:
            payload.setdefault("_workflow_name", workflow_in.name)

        job = Job(
            user_id=str(current_user.id),
            job_type=node.job_type,
            payload=payload,
            priority=node.priority,
            status=JobStatus.PENDING,
            created_at=now,
            max_retries=node.max_retries,
            timeout_seconds=node.timeout_seconds,
            workflow_id=workflow_id,
            step_name=node.step_name or node.node_id,
        )
        db.add(job)
        await db.flush()
        node_to_job[node.node_id] = job

        if not node.depends_on:
            root_jobs.append(job)

    for node in ordered_nodes:
        child_job = node_to_job[node.node_id]
        for dep_node_id in dict.fromkeys(node.depends_on):
            parent_job = node_to_job[dep_node_id]
            db.add(JobDependency(parent_job_id=str(parent_job.id), child_job_id=str(child_job.id)))

    await db.commit()

    queue_service = QueueService(redis)
    for root_job in root_jobs:
        await queue_service.enqueue_job(
            job_id=str(root_job.id),
            priority=root_job.priority,
            job_type=root_job.job_type.value,
        )
        root_job.status = JobStatus.QUEUED

    if HAS_PROMETHEUS and JOBS_SUBMITTED_TOTAL is not None:
        for job in node_to_job.values():
            JOBS_SUBMITTED_TOTAL.labels(job_type=job.job_type.value).inc()

    await db.commit()
    created_jobs = list(node_to_job.values())
    for job in created_jobs:
        await db.refresh(job)

    parents_map, children_map = await load_job_edge_maps_async(db, [str(j.id) for j in created_jobs])
    return _build_workflow_response(
        workflow_id=workflow_id,
        jobs=created_jobs,
        parents_map=parents_map,
        children_map=children_map,
        name=workflow_in.name,
    )


@router.get("", response_model=List[WorkflowResponse])
async def list_workflows(
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
):
    """List DAG workflows ordered by most recent."""
    res = await db.execute(
        select(Job).where(Job.workflow_id.isnot(None)).order_by(desc(Job.created_at))
    )
    jobs = list(res.scalars().all())
    if not jobs:
        return []

    grouped: Dict[str, List[Job]] = defaultdict(list)
    for job in jobs:
        if job.workflow_id:
            grouped[job.workflow_id].append(job)

    parents_map, children_map = await load_job_edge_maps_async(db, [str(j.id) for j in jobs])
    workflows = [
        _build_workflow_response(wf_id, wf_jobs, parents_map, children_map)
        for wf_id, wf_jobs in grouped.items()
    ]
    workflows.sort(key=lambda w: w.created_at, reverse=True)
    return workflows


@router.get("/{workflow_id}", response_model=WorkflowResponse)
async def get_workflow(
    workflow_id: str,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve a single DAG workflow and its jobs/dependency edges."""
    res = await db.execute(select(Job).where(Job.workflow_id == str(workflow_id)))
    jobs = list(res.scalars().all())
    if not jobs:
        raise HTTPException(status_code=404, detail="Workflow not found")

    parents_map, children_map = await load_job_edge_maps_async(db, [str(j.id) for j in jobs])
    return _build_workflow_response(workflow_id, jobs, parents_map, children_map)
