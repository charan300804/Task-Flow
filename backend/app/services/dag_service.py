from collections import defaultdict, deque
from datetime import datetime, timezone
import logging
from typing import Dict, List, Set, Tuple
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.models import Job, JobDependency, JobStatus
from app.schemas.workflow import WorkflowNodeCreate
from app.services.queue_service import QueueService, SyncQueueService

logger = logging.getLogger(__name__)

TERMINAL_FAILURE_STATUSES = {
    JobStatus.FAILED,
    JobStatus.DEAD_LETTER,
    JobStatus.CANCELLED,
}


def validate_workflow_dag(nodes: List[WorkflowNodeCreate]) -> List[WorkflowNodeCreate]:
    """Validate workflow nodes for unknown refs, self-loops, and cycles; return topological order."""
    node_map: Dict[str, WorkflowNodeCreate] = {}
    for node in nodes:
        if node.node_id in node_map:
            raise ValueError(f"Duplicate node_id '{node.node_id}' in workflow.")
        node_map[node.node_id] = node

    in_degree: Dict[str, int] = {node.node_id: 0 for node in nodes}
    children: Dict[str, List[str]] = defaultdict(list)

    for node in nodes:
        seen_deps: Set[str] = set()
        for dep in node.depends_on:
            if dep == node.node_id:
                raise ValueError(f"Cycle detected: node '{node.node_id}' cannot depend on itself.")
            if dep not in node_map:
                raise ValueError(f"Node '{node.node_id}' depends on unknown node '{dep}'.")
            if dep in seen_deps:
                continue
            seen_deps.add(dep)
            children[dep].append(node.node_id)
            in_degree[node.node_id] += 1

    queue = deque([nid for nid, deg in in_degree.items() if deg == 0])
    ordered: List[WorkflowNodeCreate] = []

    while queue:
        current = queue.popleft()
        ordered.append(node_map[current])
        for child_id in children[current]:
            in_degree[child_id] -= 1
            if in_degree[child_id] == 0:
                queue.append(child_id)

    if len(ordered) != len(nodes):
        raise ValueError("Cycle detected in workflow DAG dependencies.")

    return ordered


def would_create_cycle(edges: List[Tuple[str, str]], parent_job_id: str, child_job_id: str) -> bool:
    """Return True if adding edge parent_job_id -> child_job_id creates a directed cycle."""
    if parent_job_id == child_job_id:
        return True

    adjacency: Dict[str, List[str]] = defaultdict(list)
    for src, dst in edges:
        adjacency[src].append(dst)

    # Adding parent -> child creates a cycle iff parent is already reachable from child
    visited: Set[str] = set()
    queue = deque([child_job_id])
    while queue:
        node = queue.popleft()
        if node == parent_job_id:
            return True
        if node in visited:
            continue
        visited.add(node)
        for nxt in adjacency.get(node, []):
            if nxt not in visited:
                queue.append(nxt)
    return False


async def check_cycle_for_edge_async(db: AsyncSession, parent_job_id: str, child_job_id: str) -> bool:
    """Check whether adding parent_job_id -> child_job_id in DB would introduce a cycle."""
    if parent_job_id == child_job_id:
        return True
    res = await db.execute(select(JobDependency.parent_job_id, JobDependency.child_job_id))
    edges = [(row[0], row[1]) for row in res.all()]
    return would_create_cycle(edges, parent_job_id, child_job_id)


async def load_job_edge_maps_async(
    db: AsyncSession,
    job_ids: List[str],
) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    """Return (parents_by_job, children_by_job) maps for a set of job IDs."""
    if not job_ids:
        return {}, {}
    parents_by_job: Dict[str, List[str]] = defaultdict(list)
    children_by_job: Dict[str, List[str]] = defaultdict(list)

    parent_res = await db.execute(
        select(JobDependency.child_job_id, JobDependency.parent_job_id).where(
            JobDependency.child_job_id.in_(job_ids)
        )
    )
    for child_id, parent_id in parent_res.all():
        parents_by_job[child_id].append(parent_id)

    child_res = await db.execute(
        select(JobDependency.parent_job_id, JobDependency.child_job_id).where(
            JobDependency.parent_job_id.in_(job_ids)
        )
    )
    for parent_id, child_id in child_res.all():
        children_by_job[parent_id].append(child_id)

    return parents_by_job, children_by_job


async def _enqueue_ready_job_async(job: Job, queue_service: QueueService, now: datetime) -> None:
    if job.scheduled_at and job.scheduled_at > now:
        await queue_service.enqueue_delayed_job(
            job_id=str(job.id),
            priority=job.priority,
            job_type=job.job_type.value,
            execute_at_timestamp=job.scheduled_at.timestamp(),
        )
    else:
        await queue_service.enqueue_job(
            job_id=str(job.id),
            priority=job.priority,
            job_type=job.job_type.value,
        )
        job.status = JobStatus.QUEUED


def _enqueue_ready_job_sync(job: Job, queue_service: SyncQueueService, now: datetime) -> None:
    if job.scheduled_at and job.scheduled_at > now:
        queue_service.enqueue_delayed_job(
            job_id=str(job.id),
            priority=job.priority,
            job_type=job.job_type.value,
            execute_at_timestamp=job.scheduled_at.timestamp(),
        )
    else:
        queue_service.enqueue_job(
            job_id=str(job.id),
            priority=job.priority,
            job_type=job.job_type.value,
        )
        job.status = JobStatus.QUEUED


async def trigger_downstream_jobs_async(
    db: AsyncSession,
    queue_service: QueueService,
    completed_job_id: str,
) -> List[str]:
    """Enqueue any PENDING downstream jobs whose upstream parents have all succeeded."""
    child_edges_res = await db.execute(
        select(JobDependency.child_job_id).where(JobDependency.parent_job_id == str(completed_job_id))
    )
    child_ids = [row[0] for row in child_edges_res.all()]
    if not child_ids:
        return []

    now = datetime.now(timezone.utc)
    triggered: List[str] = []

    for child_id in child_ids:
        child_res = await db.execute(select(Job).where(Job.id == child_id))
        child_job = child_res.scalar_one_or_none()
        if not child_job or child_job.status != JobStatus.PENDING:
            continue

        parent_statuses_res = await db.execute(
            select(Job.status)
            .join(JobDependency, JobDependency.parent_job_id == Job.id)
            .where(JobDependency.child_job_id == child_id)
        )
        parent_statuses = [row[0] for row in parent_statuses_res.all()]
        if parent_statuses and all(st == JobStatus.SUCCESS for st in parent_statuses):
            await _enqueue_ready_job_async(child_job, queue_service, now)
            triggered.append(child_job.id)
            logger.info(f"DAG triggered downstream job {child_job.id} after parent {completed_job_id} succeeded.")

    return triggered


def trigger_downstream_jobs_sync(
    db: Session,
    queue_service: SyncQueueService,
    completed_job_id: str,
) -> List[str]:
    """Synchronous worker-side helper to enqueue ready downstream DAG jobs."""
    child_edges = (
        db.query(JobDependency.child_job_id)
        .filter(JobDependency.parent_job_id == str(completed_job_id))
        .all()
    )
    child_ids = [row[0] for row in child_edges]
    if not child_ids:
        return []

    now = datetime.now(timezone.utc)
    triggered: List[str] = []

    for child_id in child_ids:
        child_job = db.query(Job).filter(Job.id == child_id).first()
        if not child_job or child_job.status != JobStatus.PENDING:
            continue

        parent_statuses = (
            db.query(Job.status)
            .join(JobDependency, JobDependency.parent_job_id == Job.id)
            .filter(JobDependency.child_job_id == child_id)
            .all()
        )
        statuses = [row[0] for row in parent_statuses]
        if statuses and all(st == JobStatus.SUCCESS for st in statuses):
            _enqueue_ready_job_sync(child_job, queue_service, now)
            triggered.append(child_job.id)
            logger.info(f"DAG triggered downstream job {child_job.id} after parent {completed_job_id} succeeded.")

    return triggered


async def propagate_upstream_failure_async(
    db: AsyncSession,
    failed_job_id: str,
    terminal_status: JobStatus,
) -> List[str]:
    """Block downstream PENDING jobs when an upstream parent fails or is cancelled."""
    blocked_status = (
        JobStatus.CANCELLED if terminal_status == JobStatus.CANCELLED else JobStatus.FAILED
    )
    now = datetime.now(timezone.utc)
    blocked: List[str] = []
    queue = deque([str(failed_job_id)])
    visited: Set[str] = set()

    while queue:
        curr_id = queue.popleft()
        if curr_id in visited:
            continue
        visited.add(curr_id)

        res = await db.execute(
            select(JobDependency.child_job_id).where(JobDependency.parent_job_id == curr_id)
        )
        for (child_id,) in res.all():
            child_res = await db.execute(select(Job).where(Job.id == child_id))
            child_job = child_res.scalar_one_or_none()
            if child_job and child_job.status == JobStatus.PENDING:
                child_job.status = blocked_status
                child_job.completed_at = now
                child_job.error_message = (
                    f"Blocked: upstream dependency {failed_job_id} ended with status {terminal_status.value}."
                )
                blocked.append(child_job.id)
                queue.append(child_job.id)

    return blocked


def propagate_upstream_failure_sync(
    db: Session,
    failed_job_id: str,
    terminal_status: JobStatus,
) -> List[str]:
    """Sync worker-side helper to block downstream PENDING jobs on terminal upstream failure."""
    blocked_status = (
        JobStatus.CANCELLED if terminal_status == JobStatus.CANCELLED else JobStatus.FAILED
    )
    now = datetime.now(timezone.utc)
    blocked: List[str] = []
    queue = deque([str(failed_job_id)])
    visited: Set[str] = set()

    while queue:
        curr_id = queue.popleft()
        if curr_id in visited:
            continue
        visited.add(curr_id)

        rows = (
            db.query(JobDependency.child_job_id)
            .filter(JobDependency.parent_job_id == curr_id)
            .all()
        )
        for (child_id,) in rows:
            child_job = db.query(Job).filter(Job.id == child_id).first()
            if child_job and child_job.status == JobStatus.PENDING:
                child_job.status = blocked_status
                child_job.completed_at = now
                child_job.error_message = (
                    f"Blocked: upstream dependency {failed_job_id} ended with status {terminal_status.value}."
                )
                blocked.append(child_job.id)
                queue.append(child_job.id)

    return blocked
