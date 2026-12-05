import math
from typing import Optional, List, Dict
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, status, Query, Header
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, desc
from sqlalchemy.orm import selectinload
from redis.asyncio import Redis

from app.core.database import get_db
from app.core.redis import get_redis
from app.services.queue_service import QueueService
from app.services.dag_service import (
    TERMINAL_FAILURE_STATUSES,
    check_cycle_for_edge_async,
    load_job_edge_maps_async,
    propagate_upstream_failure_async,
)
from app.models import Job, JobDependency, User, JobStatus, JobType
from app.schemas.job import (
    JobCreate,
    JobResponse,
    JobDetailResponse,
    JobListResponse,
    JobDependencyAdd,
    JobDagResponse,
    JobSummaryRef,
)
from app.api.deps import get_current_user, get_current_user_optional
from app.api.metrics import JOBS_SUBMITTED_TOTAL, HAS_PROMETHEUS

router = APIRouter(prefix="/api/jobs", tags=["Jobs"])


def serialize_job(
    job: Job,
    parents_map: Dict[str, List[str]],
    children_map: Dict[str, List[str]],
) -> JobResponse:
    return JobResponse(
        id=job.id,
        user_id=job.user_id,
        job_type=job.job_type,
        payload=job.payload,
        priority=job.priority,
        status=job.status,
        scheduled_at=job.scheduled_at,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        timeout_seconds=job.timeout_seconds,
        max_retries=job.max_retries,
        retry_count=job.retry_count,
        result_location=job.result_location,
        error_message=job.error_message,
        idempotency_key=job.idempotency_key,
        workflow_id=job.workflow_id,
        step_name=job.step_name,
        depends_on=parents_map.get(str(job.id), []),
        downstream_job_ids=children_map.get(str(job.id), []),
    )


@router.post("", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def submit_job(
    job_in: JobCreate,
    idempotency_key_header: Optional[str] = Header(None, alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """
    Asynchronously submit a job to TaskFlow.
    Supports optional DAG dependencies (`depends_on`): if any upstream parent job
    has not yet reached SUCCESS, the child remains PENDING until all parents succeed.
    """
    effective_idempotency_key = job_in.idempotency_key or idempotency_key_header

    # Check Idempotency Key
    if effective_idempotency_key:
        stmt = select(Job).where(Job.idempotency_key == effective_idempotency_key)
        res = await db.execute(stmt)
        existing_job = res.scalar_one_or_none()
        if existing_job:
            parents_map, children_map = await load_job_edge_maps_async(db, [str(existing_job.id)])
            return serialize_job(existing_job, parents_map, children_map)

    # Deduplicate and validate parent dependencies
    unique_parent_ids = list(dict.fromkeys([str(pid) for pid in (job_in.depends_on or [])]))
    parent_jobs: List[Job] = []
    if unique_parent_ids:
        parent_res = await db.execute(select(Job).where(Job.id.in_(unique_parent_ids)))
        parent_jobs = list(parent_res.scalars().all())
        found_ids = {str(p.id) for p in parent_jobs}
        missing = [pid for pid in unique_parent_ids if pid not in found_ids]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Upstream dependency job(s) not found: {', '.join(missing)}",
            )
        for p in parent_jobs:
            if p.status in TERMINAL_FAILURE_STATUSES:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Cannot depend on job '{p.id}' in terminal state '{p.status.value}'.",
                )

    now = datetime.now(timezone.utc)
    job = Job(
        user_id=str(current_user.id),
        job_type=job_in.job_type,
        payload=job_in.payload,
        priority=job_in.priority,
        status=JobStatus.PENDING,
        scheduled_at=job_in.scheduled_at,
        created_at=now,
        max_retries=job_in.max_retries,
        timeout_seconds=job_in.timeout_seconds,
        idempotency_key=effective_idempotency_key,
        workflow_id=job_in.workflow_id,
        step_name=job_in.step_name,
    )
    db.add(job)
    await db.flush()

    for pid in unique_parent_ids:
        db.add(JobDependency(parent_job_id=pid, child_job_id=str(job.id)))

    await db.commit()
    await db.refresh(job)

    if HAS_PROMETHEUS and JOBS_SUBMITTED_TOTAL is not None:
        JOBS_SUBMITTED_TOTAL.labels(job_type=job.job_type.value).inc()

    # Only enqueue immediately if all dependencies (if any) have already succeeded
    all_parents_succeeded = all(p.status == JobStatus.SUCCESS for p in parent_jobs)
    if all_parents_succeeded:
        queue_service = QueueService(redis)
        if job_in.scheduled_at and job_in.scheduled_at > now:
            await queue_service.enqueue_delayed_job(
                job_id=str(job.id),
                priority=job.priority,
                job_type=job.job_type.value,
                execute_at_timestamp=job_in.scheduled_at.timestamp(),
            )
        else:
            await queue_service.enqueue_job(
                job_id=str(job.id),
                priority=job.priority,
                job_type=job.job_type.value,
            )
            job.status = JobStatus.QUEUED
            await db.commit()
            await db.refresh(job)

    parents_map, children_map = await load_job_edge_maps_async(db, [str(job.id)])
    return serialize_job(job, parents_map, children_map)


@router.post("/{job_id}/dependencies", response_model=JobDagResponse, status_code=status.HTTP_201_CREATED)
async def add_job_dependency(
    job_id: str,
    dep_in: JobDependencyAdd,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Attach an upstream dependency edge (parent_job_id -> job_id) with cycle prevention."""
    child_res = await db.execute(select(Job).where(Job.id == str(job_id)))
    child_job = child_res.scalar_one_or_none()
    if not child_job:
        raise HTTPException(status_code=404, detail="Target child job not found")

    if child_job.status != JobStatus.PENDING:
        raise HTTPException(
            status_code=400,
            detail=f"Dependencies can only be added to PENDING jobs (current status: {child_job.status.value}).",
        )

    parent_res = await db.execute(select(Job).where(Job.id == str(dep_in.parent_job_id)))
    parent_job = parent_res.scalar_one_or_none()
    if not parent_job:
        raise HTTPException(status_code=404, detail="Parent job not found")

    if parent_job.status in TERMINAL_FAILURE_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot depend on job '{parent_job.id}' in terminal state '{parent_job.status.value}'.",
        )

    if await check_cycle_for_edge_async(db, str(parent_job.id), str(child_job.id)):
        raise HTTPException(
            status_code=400,
            detail=f"Cycle detected: adding dependency {parent_job.id} -> {child_job.id} creates a cycle.",
        )

    existing_res = await db.execute(
        select(JobDependency).where(
            JobDependency.parent_job_id == str(parent_job.id),
            JobDependency.child_job_id == str(child_job.id),
        )
    )
    if not existing_res.scalar_one_or_none():
        db.add(JobDependency(parent_job_id=str(parent_job.id), child_job_id=str(child_job.id)))
        await db.commit()

    return await get_job_dag(job_id=str(child_job.id), current_user=current_user, db=db)


@router.get("/{job_id}/dag", response_model=JobDagResponse)
async def get_job_dag(
    job_id: str,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve upstream parent jobs and downstream child jobs for a given job."""
    res = await db.execute(select(Job).where(Job.id == str(job_id)))
    job = res.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    up_res = await db.execute(
        select(Job)
        .join(JobDependency, JobDependency.parent_job_id == Job.id)
        .where(JobDependency.child_job_id == str(job.id))
    )
    down_res = await db.execute(
        select(Job)
        .join(JobDependency, JobDependency.child_job_id == Job.id)
        .where(JobDependency.parent_job_id == str(job.id))
    )

    return JobDagResponse(
        job_id=str(job.id),
        workflow_id=job.workflow_id,
        upstream_jobs=[JobSummaryRef.model_validate(j) for j in up_res.scalars().all()],
        downstream_jobs=[JobSummaryRef.model_validate(j) for j in down_res.scalars().all()],
    )


@router.get("", response_model=JobListResponse)
async def list_jobs(
    status: Optional[JobStatus] = Query(None),
    job_type: Optional[JobType] = Query(None),
    workflow_id: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
):
    """Retrieve paginated list of submitted jobs with optional status/type/workflow filter."""
    query = select(Job)
    if status:
        query = query.where(Job.status == status)
    if job_type:
        query = query.where(Job.job_type == job_type)
    if workflow_id:
        query = query.where(Job.workflow_id == workflow_id)

    count_stmt = select(func.count()).select_from(query.subquery())
    total_res = await db.execute(count_stmt)
    total = total_res.scalar_one()

    offset = (page - 1) * size
    query = query.order_by(desc(Job.created_at)).offset(offset).limit(size)
    res = await db.execute(query)
    items = list(res.scalars().all())

    parents_map, children_map = await load_job_edge_maps_async(db, [str(j.id) for j in items])
    serialized = [serialize_job(j, parents_map, children_map) for j in items]

    pages = math.ceil(total / size) if total > 0 else 1

    return {
        "items": serialized,
        "total": total,
        "page": page,
        "size": size,
        "pages": pages,
    }


@router.get("/{job_id}", response_model=JobDetailResponse)
async def get_job_detail(
    job_id: str,
    current_user: Optional[User] = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
):
    """Get full job detail including attempt history and DAG upstream/downstream links."""
    stmt = select(Job).options(selectinload(Job.attempts)).where(Job.id == str(job_id))
    res = await db.execute(stmt)
    job = res.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    up_res = await db.execute(
        select(Job)
        .join(JobDependency, JobDependency.parent_job_id == Job.id)
        .where(JobDependency.child_job_id == str(job.id))
    )
    down_res = await db.execute(
        select(Job)
        .join(JobDependency, JobDependency.child_job_id == Job.id)
        .where(JobDependency.parent_job_id == str(job.id))
    )
    upstream = list(up_res.scalars().all())
    downstream = list(down_res.scalars().all())

    return JobDetailResponse(
        id=job.id,
        user_id=job.user_id,
        job_type=job.job_type,
        payload=job.payload,
        priority=job.priority,
        status=job.status,
        scheduled_at=job.scheduled_at,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        timeout_seconds=job.timeout_seconds,
        max_retries=job.max_retries,
        retry_count=job.retry_count,
        result_location=job.result_location,
        error_message=job.error_message,
        idempotency_key=job.idempotency_key,
        workflow_id=job.workflow_id,
        step_name=job.step_name,
        depends_on=[str(u.id) for u in upstream],
        downstream_job_ids=[str(d.id) for d in downstream],
        attempts=job.attempts,
        upstream_jobs=[JobSummaryRef.model_validate(u) for u in upstream],
        downstream_jobs=[JobSummaryRef.model_validate(d) for d in downstream],
    )


@router.post("/{job_id}/cancel", response_model=JobResponse)
async def cancel_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """Cancel a pending or queued job and block any downstream PENDING children."""
    stmt = select(Job).where(Job.id == str(job_id))
    res = await db.execute(stmt)
    job = res.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status in [JobStatus.SUCCESS, JobStatus.FAILED, JobStatus.CANCELLED]:
        raise HTTPException(status_code=400, detail=f"Cannot cancel job in '{job.status.value}' state.")

    job.status = JobStatus.CANCELLED
    job.completed_at = datetime.now(timezone.utc)
    await propagate_upstream_failure_async(db, str(job.id), JobStatus.CANCELLED)
    await db.commit()
    await db.refresh(job)

    parents_map, children_map = await load_job_edge_maps_async(db, [str(job.id)])
    return serialize_job(job, parents_map, children_map)


@router.post("/{job_id}/retry", response_model=JobResponse)
async def retry_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis: Redis = Depends(get_redis),
):
    """Manually retry a failed or dead-lettered job (if upstream dependencies have succeeded)."""
    stmt = select(Job).where(Job.id == str(job_id))
    res = await db.execute(stmt)
    job = res.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    up_res = await db.execute(
        select(Job)
        .join(JobDependency, JobDependency.parent_job_id == Job.id)
        .where(JobDependency.child_job_id == str(job.id))
    )
    unfinished_parents = [p for p in up_res.scalars().all() if p.status != JobStatus.SUCCESS]
    if unfinished_parents:
        raise HTTPException(
            status_code=400,
            detail="Cannot retry job while upstream parent dependencies have not succeeded.",
        )

    job.status = JobStatus.QUEUED
    job.error_message = None
    job.retry_count = 0

    queue_service = QueueService(redis)
    await queue_service.enqueue_job(
        job_id=str(job.id),
        priority=job.priority,
        job_type=job.job_type.value,
    )

    await db.commit()
    await db.refresh(job)
    parents_map, children_map = await load_job_edge_maps_async(db, [str(job.id)])
    return serialize_job(job, parents_map, children_map)


@router.delete("/{job_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_job(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete job and associated attempt records."""
    stmt = select(Job).where(Job.id == str(job_id))
    res = await db.execute(stmt)
    job = res.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    await db.delete(job)
    await db.commit()
