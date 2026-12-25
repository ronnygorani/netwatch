from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class MetricCreate(BaseModel):
    device_id: int
    # degraded: the device answers but none of its readings could be collected.
    status: str = Field(..., pattern="^(up|degraded|down|unreachable)$")
    cpu_percent: float | None = Field(default=None, ge=0, le=100)
    memory_percent: float | None = Field(default=None, ge=0, le=100)
    uptime_seconds: int | None = Field(default=None, ge=0)
    # Poller truncates to 8k before sending; cap guards other clients.
    raw_output: str | None = Field(default=None, max_length=10_000)


class MetricResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    device_id: int
    collected_at: datetime
    status: str
    cpu_percent: float | None
    memory_percent: float | None
    uptime_seconds: int | None
