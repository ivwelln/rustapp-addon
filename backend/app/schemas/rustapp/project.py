from typing import Annotated

from pydantic import BaseModel, Field

type Timestamp = Annotated[int, Field(gt=0, le=253402300799999)]
type Count = Annotated[int, Field(ge=0)]


class ProjectProfile(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class ProjectCourt(BaseModel):
    created_at: Timestamp
    servers: Count


class CourtServer(BaseModel):
    deleted: bool


class RustAppCourt(BaseModel):
    project_id: int
    created_at: Timestamp
    servers: list[CourtServer]


class TariffPlan(BaseModel):
    tier: str = Field(min_length=1, max_length=80)
    players_limit: Count | None
    servers_limit: Count | None


class TariffUsage(BaseModel):
    players_db: Count
    servers_db: Count
    updated_at: Timestamp


class ProjectTariff(BaseModel):
    tariff: TariffPlan
    tariff_project_usage: TariffUsage | None = None
    active_until: Timestamp | None
    is_trial: bool
