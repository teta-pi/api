import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class EntityType(str, enum.Enum):
    """Full digital-entity set (SystemSpec v2.1 §01)."""

    person = "person"
    business = "business"
    organization = "organization"
    brand = "brand"
    domain = "domain"
    website = "website"
    api = "api"
    ai_model = "ai_model"
    mcp_server = "mcp_server"
    software = "software"
    repository = "repository"
    ai_agent = "ai_agent"


# Kinds a person picks that are not entity types: the web's onboarding
# sub-kinds and the claim waitlist's kinds (schemas/claim.py). Each maps to the
# EntityType that search, MCP and intent filter on, exactly as the web's
# entityTypeForKind() does (1.40, 6.8 QA finding 13). Before, POST /businesses
# stored any string, so a "journalist" entity was missed by every typed filter.
ENTITY_TYPE_ALIASES: dict[str, str] = {
    "journalist": EntityType.person.value,
    "artist": EntityType.person.value,  # renamed "creator" in web 3.7
    "creator": EntityType.person.value,
    "actor": EntityType.person.value,
    "developer": EntityType.person.value,
    "other": EntityType.person.value,
}


def normalize_entity_type(value: str) -> str:
    """The EntityType value for `value` (an EntityType or a known alias,
    case-insensitive). ValueError for anything else."""
    key = (value or "").strip().lower()
    key = ENTITY_TYPE_ALIASES.get(key, key)
    try:
        return EntityType(key).value
    except ValueError:
        allowed = ", ".join(e.value for e in EntityType)
        raise ValueError(
            f"unknown entity_type {value!r}; use one of: {allowed} "
            f"(or {', '.join(ENTITY_TYPE_ALIASES)}, stored as person)"
        ) from None


def stored_entity_type_values(entity_type: str) -> list[str]:
    """What a filter on `entity_type` (already normalized) must match in the
    DB: the value itself plus any alias rows stored before 1.40 validated
    input (e.g. a legacy "journalist" row still counts as a person)."""
    return [entity_type, *(k for k, v in ENTITY_TYPE_ALIASES.items() if v == entity_type)]


class Segment(str, enum.Enum):
    builder = "builder"
    operator = "operator"
    consumer = "consumer"


class Business(Base):
    __tablename__ = "businesses"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    entity_type: Mapped[str] = mapped_column(String(50), default="business")
    segment: Mapped[str] = mapped_column(String(20), default="operator")  # builder | operator | consumer

    # Brand -> verified legal entity link (e.g. "Google" brand -> "Alphabet
    # Inc." legal entity), in place of forcing a registry name-match at
    # creation. Publicly disclosed on the profile, not hidden.
    legal_entity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id"), nullable=True
    )

    # TWIRA precomputed components (SystemSpec v2.1 §03)
    t_score: Mapped[float] = mapped_column(default=0.0)
    p_score: Mapped[float] = mapped_column(default=0.0)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    country: Mapped[str | None] = mapped_column(String(2), nullable=True)

    registry_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    registry_status: Mapped[str] = mapped_column(String(50), default="pending")
    registry_data: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    verification_level: Mapped[str] = mapped_column(String(50), default="none")
    ai_categories: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # self_registered | pre_verified_unclaimed | claimed | opted_out
    # (roadmap 1.11 — bulk pre-verification import). Independent of
    # verification_level/registry_status: a pre-verified row is still L0
    # ("we know this entity exists from public data", not a verification
    # chain result) until a real owner claims it.
    claim_status: Mapped[str] = mapped_column(String(30), default="self_registered")
    # {github_org?, domain?, npm_package?, pulled_from, imported_at,
    # opt_out_token} — set at bulk-import time, kept afterwards for provenance.
    pre_verified_source: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # Agent endpoint declared by the entity owner, verified by endpoint_verification module
    agent_endpoint: Mapped[str | None] = mapped_column(String(500), nullable=True)
    agent_endpoint_verified: Mapped[bool] = mapped_column(default=False)

    # Privacy: True → indexed + discoverable; False → verifiable by exact ID only
    is_public: Mapped[bool] = mapped_column(default=True)
    is_published: Mapped[bool] = mapped_column(default=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    owner: Mapped["User"] = relationship(back_populates="businesses")  # noqa: F821
    blocks: Mapped[list["Block"]] = relationship(  # noqa: F821
        back_populates="business", cascade="all, delete-orphan", order_by="Block.order"
    )
    legal_entity: Mapped["Business | None"] = relationship(remote_side=[id])
