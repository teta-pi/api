import uuid
from datetime import datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import DateTime, ForeignKey, Integer, LargeBinary, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


BLOCK_KIND_USER = "user"
BLOCK_KIND_DEVICE = "device"
# Display title for a freshly created device block. Only a label: nothing
# looks blocks up by it any more (1.39).
DEVICE_BLOCK_TITLE = "Pi CAM Captures"


class Block(Base):
    __tablename__ = "blocks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    business_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("businesses.id"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    order: Mapped[int] = mapped_column(Integer, default=0)
    verification_status: Mapped[str] = mapped_column(String(50), default="unverified")
    is_public: Mapped[bool] = mapped_column(default=True)
    # 1.39 — provenance marker. 'device' = the entity's one Pi CAM capture
    # block, created only by POST /media/device-upload; 'user' = everything
    # else. Never accepted from any request body (BlockCreate/BlockUpdate
    # don't carry it), so renaming a block can't forge device provenance.
    # One device block per entity: partial unique index
    # uq_blocks_device_per_business (migration 020).
    kind: Mapped[str] = mapped_column(String(20), default="user", server_default="user")

    # SystemSpec v2.1 §01: full C2PA manifest + OTS proof + pgvector embedding
    c2pa_manifest: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ots_proof: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1536), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    business: Mapped["Business"] = relationship(back_populates="blocks")  # noqa: F821
    media: Mapped[list["Media"]] = relationship(  # noqa: F821
        back_populates="block", cascade="all, delete-orphan"
    )
