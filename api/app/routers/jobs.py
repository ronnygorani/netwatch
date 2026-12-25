from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.orm import Session

from app import audit
from app.auth import require_scope
from app.database import get_db
from app.job_recovery import abandon_undelivered
from app.models.api_key import ApiKey
from app.models.job import Job
from app.queue import enqueue_job
from app.schemas.job import JobCreate, JobResponse
from app.schemas.pagination import Page
from app.security import require_role_or_scope

router = APIRouter(prefix="/jobs", tags=["jobs"])

# Whoever may start a job may follow it.
can_read_jobs = Depends(require_role_or_scope("viewer", "jobs:run"))


@router.post("", response_model=JobResponse, status_code=status.HTTP_202_ACCEPTED)
def create_job(
    payload: JobCreate,
    request: Request,
    db: Session = Depends(get_db),
    key: ApiKey = Depends(require_scope("jobs:run")),
):
    # Persist first, enqueue second: the row is the source of truth, the queue
    # is just a nudge. A worker that never runs still leaves an audit trail.
    job = Job(type=payload.type, params=payload.params, requested_by=key.name)
    db.add(job)
    db.flush()
    audit.record(
        db,
        actor=key.name,
        actor_type="service",
        action="job.create",
        resource=f"jobs/{job.id}",
        detail={"type": job.type, "params": job.params},
        request=request,
    )
    db.commit()
    db.refresh(job)
    try:
        enqueue_job(job.id)
    except Exception:
        abandon_undelivered(db, job, "Job queue unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Job queue unavailable"
        ) from None
    return job


@router.get("", response_model=Page[JobResponse], dependencies=[can_read_jobs])
def list_jobs(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    query = db.query(Job).order_by(Job.id.desc())
    total = query.count()
    items = query.offset(offset).limit(limit).all()
    return Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/{job_id}", response_model=JobResponse, dependencies=[can_read_jobs])
def get_job(job_id: int, db: Session = Depends(get_db)):
    job = db.get(Job, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return job
