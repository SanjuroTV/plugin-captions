"""Captions' tables. Its migrations (`migrations/`) make them; uninstalling drops them."""

from sqlalchemy import ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from sanjuro.plugin_api.models import Base


class CaptionVideoChoice(Base):
    """What to make for a video when it isn't as the library says: "off", "burned" (off: burned into the
    picture), or a language code. Read by primary key `IN (...)`."""

    __tablename__ = "caption_work_choices"

    video_id: Mapped[int] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"), primary_key=True)
    captions: Mapped[str] = mapped_column(String(16))


class CaptionSeriesChoice(Base):
    """What to make for a series' episodes that have no choice of its own."""

    __tablename__ = "caption_series_choices"

    series_id: Mapped[int] = mapped_column(ForeignKey("series.id", ondelete="CASCADE"), primary_key=True)
    captions: Mapped[str] = mapped_column(String(16))
