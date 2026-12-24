from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Change(Base):
    """A proposed configuration change moving through the approval workflow.

    States: proposed -> approved -> executing -> succeeded | failed | rolled_back
                     -> rejected                           | needs_attention
    failed means no device was changed; needs_attention means some were, or that
    the outcome could not be verified.
    Terminal states are final; a rejected or executed change is never reopened.
    """

    __tablename__ = "changes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Config lines to merge into the running config on each target. When a
    # template is used this holds the template body for reference and
    # `rendered` holds the per-device output that actually gets pushed.
    config_snippet: Mapped[str] = mapped_column(Text, nullable=False)
    device_ids: Mapped[list] = mapped_column(JSON, nullable=False)
    template_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # {device_id: rendered_config} captured at proposal time so the approver
    # approves exactly what will be pushed, even if variables change later.
    rendered: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="proposed", index=True)

    author_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    # Null until someone other than the author approves (enforced in the router).
    approver_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # What each device said the change would do, computed before approval:
    # {device_id: {hostname, diff, error}}. Execution refuses any other diff.
    preview: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # pending | ready | failed; null on changes older than previews.
    preview_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    preview_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Per-device diffs actually executed, and the outcome.
    diff: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
