"""Construct a worker in a standalone Celery process."""

from __future__ import annotations

import os
from pathlib import Path

from apps.api.config import AppSettings
from packages.model_gateway import FakeModelGateway, LocalQwen35Adapter
from packages.model_gateway.interfaces import VisionModel
from packages.model_gateway.raw_responses import DirectoryRawResponseSink
from packages.object_storage import InMemoryObjectStore, MinioObjectStore, ObjectStorageService
from packages.persistence import create_db_engine, make_session_factory

from .runtime import RuntimeWorker

#: Values that mean "no real checkpoint configured" — the shipped .env placeholder
#: is included on purpose so a fresh clone never tries to load a fake path.
_PLACEHOLDER_MODEL_PATHS = frozenset(
    {"", "none", "null", "replace-with-local-qwen-checkpoint-path"}
)


def build_vision_model() -> VisionModel:
    """Pick the vision model backing the image/video perception path.

    ``LOCAL_QWEN_MODEL_PATH`` selects the real local checkpoint adapter. Without a
    usable path we fall back to the deterministic fake gateway, so the perception
    pipeline stays runnable offline and in CI without downloading anything.
    """

    configured = os.getenv("LOCAL_QWEN_MODEL_PATH", "").strip()
    if configured.lower() in _PLACEHOLDER_MODEL_PATHS:
        return FakeModelGateway()
    return LocalQwen35Adapter(
        model_path=configured,
        raw_response_sink=DirectoryRawResponseSink(
            Path(os.getenv("EVIDENCECLASS_RAW_RESPONSE_DIR", "runs/raw-responses"))
        ),
    )


def build_worker() -> RuntimeWorker:
    settings = AppSettings.from_env()
    engine = create_db_engine(settings.database_url)
    sessions = make_session_factory(engine)
    store = (
        MinioObjectStore(
            endpoint=settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            bucket=settings.minio_bucket,
            secure=settings.minio_secure,
        )
        if settings.object_store_backend == "minio"
        else InMemoryObjectStore()
    )
    return RuntimeWorker(
        sessions,
        ObjectStorageService(store, sessions),
        vision_model=build_vision_model(),
    )
