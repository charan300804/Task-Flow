import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, DateTime, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship
from app.core.database import Base


class JobDependency(Base):
    """Directed edge representing a DAG dependency: parent_job_id -> child_job_id."""
    __tablename__ = "job_dependencies"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    parent_job_id = Column(
        String(36),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    child_job_id = Column(
        String(36),
        ForeignKey("jobs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    parent_job = relationship(
        "Job",
        foreign_keys=[parent_job_id],
        back_populates="child_edges",
    )
    child_job = relationship(
        "Job",
        foreign_keys=[child_job_id],
        back_populates="parent_edges",
    )

    __table_args__ = (
        UniqueConstraint("parent_job_id", "child_job_id", name="uq_job_dependency_parent_child"),
    )
