"""Users and the browser sessions that authenticate them."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import UUID, Boolean, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base, CreatedAtMixin

if TYPE_CHECKING:
    from database.research_jobs.models import ResearchJob


class UserTable(Base, CreatedAtMixin):
    """Table holding user credentials and core identity."""

    __tablename__ = "user"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    username: Mapped[str] = mapped_column(String(30), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    last_session: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True)
    is_account_active: Mapped[bool] = mapped_column(Boolean, default=True)
    credential_version: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    is_trial: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")

    # Relationship to research jobs with full lifecycle management
    research_jobs: Mapped[list["ResearchJob"]] = relationship(
        "ResearchJob", back_populates="user", cascade="all, delete-orphan"
    )

    @property
    def has_trial_limits(self) -> bool:
        """Only an explicit ``is_trial=False`` lifts trial limits; unknown stays trial."""
        return self.is_trial is not False


class BrowserSession(Base, CreatedAtMixin):
    """Only a digest of the opaque browser credential is retained."""

    __tablename__ = "browser_sessions"

    token_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("user.id", ondelete="CASCADE"), index=True
    )
    credential_version: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
