from datetime import datetime
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field
from app.models.enums import JobType
from app.schemas.job import JobResponse


class WorkflowNodeCreate(BaseModel):
    """Single stage/node definition inside a DAG workflow submission."""
    node_id: str = Field(..., min_length=1, max_length=64, description="Unique node key within this workflow")
    step_name: Optional[str] = Field(default=None, max_length=120)
    job_type: JobType = JobType.GENERIC
    priority: int = Field(default=5, ge=1, le=10)
    payload: Dict[str, Any] = Field(default_factory=dict)
    max_retries: int = Field(default=3, ge=0, le=10)
    timeout_seconds: int = Field(default=300, ge=5, le=3600)
    depends_on: List[str] = Field(default_factory=list, description="node_id values of upstream stages")


class WorkflowCreate(BaseModel):
    """DAG workflow pipeline submission payload."""
    name: Optional[str] = Field(default=None, max_length=120)
    nodes: List[WorkflowNodeCreate] = Field(..., min_length=1)


class WorkflowEdge(BaseModel):
    parent_job_id: str
    child_job_id: str


class WorkflowResponse(BaseModel):
    workflow_id: str
    name: Optional[str] = None
    status: str
    total_jobs: int
    completed_jobs: int
    failed_jobs: int
    created_at: datetime
    jobs: List[JobResponse]
    edges: List[WorkflowEdge]
