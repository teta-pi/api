import uuid
from datetime import datetime

from pydantic import BaseModel, HttpUrl, field_validator

from app.models.business import normalize_entity_type


class BusinessCreate(BaseModel):
    name: str
    description: str | None = None
    country: str | None = None
    entity_type: str = "business"

    @field_validator("entity_type")
    @classmethod
    def _entity_type(cls, v: str) -> str:
        # 1.40 (6.8 QA 13): one of EntityType, or an alias mapped onto it.
        return normalize_entity_type(v)


class BusinessUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    country: str | None = None
    entity_type: str | None = None

    @field_validator("entity_type")
    @classmethod
    def _entity_type(cls, v: str | None) -> str | None:
        return None if v is None else normalize_entity_type(v)
    is_published: bool | None = None
    is_public: bool | None = None
    agent_endpoint: str | None = None


class RegistryData(BaseModel):
    registry: str
    registration_number: str
    legal_name: str
    status: str
    founded: str | None = None
    address: str | None = None
    verified_at: str


class BusinessOut(BaseModel):
    model_config = {"from_attributes": True}

    id: uuid.UUID
    entity_type: str
    name: str
    slug: str
    description: str | None
    country: str | None
    registry_id: str | None
    registry_status: str
    registry_data: dict | None
    verification_level: str
    ai_categories: dict | None
    agent_endpoint: str | None
    agent_endpoint_verified: bool
    is_public: bool
    is_published: bool
    claim_status: str
    created_at: datetime
    updated_at: datetime
    # 1.30 — owner-only (routes/businesses.py::get_business sets these only
    # when the caller is the owner; None for every other caller/view so
    # public payloads never carry quota data).
    blocks_used: int | None = None
    blocks_allowance: int | None = None


class BusinessSearchResult(BaseModel):
    id: uuid.UUID
    entity_type: str
    name: str
    slug: str
    description: str | None
    verification_level: str
    badges: list[str]
    relevance_score: float
    country: str | None
    block_count: int
    registry_id: str | None
    registry_data: dict | None
    ai_categories: dict | None
    agent_endpoint: str | None
    agent_endpoint_verified: bool
    claim_status: str


class AgentBusinessProfile(BaseModel):
    id: uuid.UUID
    entity_type: str
    name: str
    description: str | None
    registry: dict | None
    trust_level: str
    agent_endpoint: str | None
    agent_endpoint_verified: bool
    claim_status: str
    blocks: list[dict]
