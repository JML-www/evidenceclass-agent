"""Evidence and provenance contracts."""

from typing import Literal

from pydantic import Field, NonNegativeFloat, NonNegativeInt, model_validator

from .base import BaseContract


class EvidenceItem(BaseContract):
    """A factual claim that can be traced to media, transcript, OCR, or knowledge.

    The provenance fields below are what make the publication gate enforceable:
    a conclusion can only be checked against evidence if the evidence states
    *where* (source, camera, region), *when* (millisecond timeline), *under which
    policy* (sampling and observation versions), and *which bytes* (content hash)
    it came from.  They are optional so transcripts, OCR, and knowledge citations
    — which have no camera or frame hash — stay valid, but every media-derived
    observation carries them.
    """

    evidence_id: str = Field(min_length=1, description="Unique evidence identifier.")
    source_type: Literal["image", "video", "transcript", "ocr", "knowledge"] = Field(
        description="Evidence source category."
    )
    source_ref: str = Field(
        min_length=1, description="Object key, segment id, or knowledge chunk id."
    )
    fact: str = Field(min_length=1, description="Observable fact; no unsupported inference.")
    timestamp_start_sec: NonNegativeFloat | None = Field(
        default=None, description="Evidence start timestamp in seconds."
    )
    timestamp_end_sec: NonNegativeFloat | None = Field(
        default=None, description="Evidence end timestamp in seconds."
    )
    limitations: list[str] = Field(
        default_factory=list, description="Known visibility, sampling, or model limitations."
    )
    confidence: float | None = Field(
        default=None, ge=0.0, le=1.0, description="Evidence confidence in 0..1, or null."
    )

    # --- Provenance: frame identity -------------------------------------------------
    timestamp_ms: NonNegativeInt | None = Field(
        default=None,
        description="Global timeline offset in whole milliseconds; the lossless form "
        "of timestamp_start_sec used for frame-exact navigation.",
    )
    camera_id: str | None = Field(
        default=None, min_length=1, description="Camera or stream the frame came from."
    )
    region_id: str | None = Field(
        default=None,
        min_length=1,
        description="Observation region within the frame (front/middle/back/teacher_zone).",
    )
    label: str | None = Field(
        default=None,
        min_length=1,
        description="Observable label this evidence supports, e.g. raise_hand.",
    )
    visible_person_count: NonNegativeInt | None = Field(
        default=None,
        description="Number of people the observer could see in the frame; null when unknown.",
    )

    # --- Provenance: reproducibility ------------------------------------------------
    sampling_policy_version: str | None = Field(
        default=None, min_length=1, description="Frame sampling policy that produced this frame."
    )
    observation_policy_version: str | None = Field(
        default=None, min_length=1, description="Label vocabulary version used to observe."
    )
    model_revision: str | None = Field(
        default=None, min_length=1, description="Model revision that produced the observation."
    )
    content_hash: str | None = Field(
        default=None,
        min_length=1,
        description="sha256 of the source frame bytes; lets a reviewer detect tampering.",
    )

    @model_validator(mode="after")
    def validate_timestamp_order(self) -> "EvidenceItem":
        if (
            self.timestamp_start_sec is not None
            and self.timestamp_end_sec is not None
            and self.timestamp_end_sec < self.timestamp_start_sec
        ):
            raise ValueError("timestamp_end_sec cannot precede timestamp_start_sec")
        return self
