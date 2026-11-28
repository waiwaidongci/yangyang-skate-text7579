from sqlalchemy import JSON, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class SpotCheck(Base):
    """One closed-shift spot check over a signed run's direct dispatches.

    The ``state`` column holds the frozen sample lists, return slips and the
    estimate.  Calling ``run_id`` unique makes opening the same check twice
    return the existing list instead of sampling a second one.
    """

    __tablename__ = 'spot_checks'

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), unique=True, index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey('accounts.id'))
    created_at: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32), index=True)
    first_sample_size: Mapped[int] = mapped_column()
    extra_quota: Mapped[int | None] = mapped_column(nullable=True)
    seed: Mapped[int] = mapped_column()
    state: Mapped[dict] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
