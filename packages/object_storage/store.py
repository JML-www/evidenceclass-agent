"""Minimal object-store port with MinIO and deterministic in-memory adapters."""

from __future__ import annotations

import io
import json
import os
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from threading import RLock
from typing import Protocol

from minio import Minio
from minio.commonconfig import CopySource


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    content_type: str


def validate_object_key(key: str) -> str:
    """拒绝会逃出命名空间的对象键——纵深防御。

    目前所有 key 都由服务端用 uuid 生成、不含用户输入，因此上传链路本身没有
    路径穿越面。但只要将来有人把用户文件名接进 key，或者换成基于文件系统的
    后端，``..`` 与绝对路径就会立刻变成漏洞。在写入入口统一拦住，可以让这类
    改动的风险在最早的位置暴露，而不是等到线上。
    """

    if not isinstance(key, str) or not key.strip():
        raise ValueError("object key must be a non-empty string")
    normalized = key.replace("\\", "/")
    if normalized.startswith("/") or (len(normalized) > 1 and normalized[1] == ":"):
        raise ValueError("object key must be relative")
    segments = normalized.split("/")
    if any(segment in (".", "..") for segment in segments):
        raise ValueError("object key must not contain '.' or '..' segments")
    if any(not segment for segment in segments):
        raise ValueError("object key must not contain empty segments")
    return key


class ObjectStore(Protocol):
    def ensure_bucket(self) -> None: ...

    def presign_put(self, key: str, *, expires: timedelta) -> str: ...

    def presign_get(self, key: str, *, expires: timedelta) -> str: ...

    def stat(self, key: str) -> StoredObject: ...

    def read(self, key: str) -> bytes: ...

    def put(self, key: str, data: bytes, content_type: str) -> None: ...

    def copy(self, source_key: str, destination_key: str) -> None: ...

    def remove(self, key: str) -> None: ...

    def list(self, prefix: str) -> list[str]: ...


class MinioObjectStore:
    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        secure: bool = False,
    ) -> None:
        self._client = Minio(
            endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=secure,
        )
        self._bucket = bucket

    def ensure_bucket(self) -> None:
        if not self._client.bucket_exists(self._bucket):
            self._client.make_bucket(self._bucket)

    def presign_put(self, key: str, *, expires: timedelta) -> str:
        return self._client.presigned_put_object(self._bucket, key, expires=expires)

    def presign_get(self, key: str, *, expires: timedelta) -> str:
        return self._client.presigned_get_object(self._bucket, key, expires=expires)

    def stat(self, key: str) -> StoredObject:
        item = self._client.stat_object(self._bucket, key)
        return StoredObject(
            key=key,
            size=item.size,
            content_type=item.content_type or "application/octet-stream",
        )

    def read(self, key: str) -> bytes:
        response = self._client.get_object(self._bucket, key)
        try:
            return response.read()
        finally:
            response.close()
            response.release_conn()

    def put(self, key: str, data: bytes, content_type: str) -> None:
        validate_object_key(key)
        self._client.put_object(
            self._bucket,
            key,
            io.BytesIO(data),
            len(data),
            content_type=content_type,
        )

    def copy(self, source_key: str, destination_key: str) -> None:
        validate_object_key(source_key)
        validate_object_key(destination_key)
        self._client.copy_object(
            self._bucket,
            destination_key,
            CopySource(self._bucket, source_key),
        )

    def remove(self, key: str) -> None:
        self._client.remove_object(self._bucket, key)

    def list(self, prefix: str) -> list[str]:
        return [
            item.object_name
            for item in self._client.list_objects(self._bucket, prefix=prefix, recursive=True)
            if item.object_name is not None
        ]


class InMemoryObjectStore:
    """A thread-safe fake that exercises storage policy without network access."""

    def __init__(self, bucket: str = "test") -> None:
        self.bucket = bucket
        self._objects: dict[str, tuple[bytes, str]] = {}
        self._lock = RLock()

    def ensure_bucket(self) -> None:
        return None

    def presign_put(self, key: str, *, expires: timedelta) -> str:
        return f"memory://{self.bucket}/{key}?operation=put&expires={int(expires.total_seconds())}"

    def presign_get(self, key: str, *, expires: timedelta) -> str:
        return f"memory://{self.bucket}/{key}?operation=get&expires={int(expires.total_seconds())}"

    def stat(self, key: str) -> StoredObject:
        with self._lock:
            data, content_type = self._objects[key]
            return StoredObject(key=key, size=len(data), content_type=content_type)

    def read(self, key: str) -> bytes:
        with self._lock:
            return self._objects[key][0]

    def put(self, key: str, data: bytes, content_type: str) -> None:
        validate_object_key(key)
        with self._lock:
            self._objects[key] = (bytes(data), content_type)

    def copy(self, source_key: str, destination_key: str) -> None:
        validate_object_key(source_key)
        validate_object_key(destination_key)
        with self._lock:
            self._objects[destination_key] = self._objects[source_key]

    def remove(self, key: str) -> None:
        with self._lock:
            self._objects.pop(key, None)

    def list(self, prefix: str) -> list[str]:
        with self._lock:
            return sorted(key for key in self._objects if key.startswith(prefix))


def _fs_path(path: Path | str) -> str:
    r"""Windows 下返回带 ``\\?\`` 前缀的长路径形式。

    Windows 默认 ``MAX_PATH = 260``。仓库本身路径就有几十个字符，再加
    ``workspaces/<uuid>/jobs/<uuid>/artifacts/run-<uuid>/<uuid>.meta.json``，
    很容易越过 260 —— 于是「写产物」以 ``FileNotFoundError`` 失败，而错误又被
    归到队列不可达，看起来像基础设施挂了。加前缀后走的是 Unicode 长路径 API。
    """

    text = str(path)
    if os.name != "nt" or text.startswith("\\\\?\\") or not os.path.isabs(text):
        return text
    return "\\\\?\\" + text


class FileObjectStore:
    """Deterministic on-disk store for single-machine deployments.

    ``InMemoryObjectStore`` is useful for tests, but it makes every published
    artifact disappear when the process restarts.  Local research deployments run
    with ``EVIDENCECLASS_OBJECT_STORE=file`` so reports, ``analysis_result`` JSON,
    and media survive a restart without requiring MinIO.

    Content type is kept in a ``.meta.json`` sidecar so ``stat`` can report it
    exactly like the other backends do.  Keys are validated with the same
    ``validate_object_key`` gate used by every backend, and the resolved path is
    re-checked to stay under the root directory as defence in depth.
    """

    def __init__(self, root: str | os.PathLike[str], bucket: str = "evidenceclass") -> None:
        # 必须留绝对路径：配置里写的是相对目录（storage/objects），而长路径前缀
        # 只能加在绝对路径上。留着相对路径，实际长度由「当前工作目录 + 键」决定，
        # 260 字符的上限就会在某些机器上悄悄踩到。
        self.root = Path(root).expanduser().resolve()
        self.bucket = bucket
        self._lock = RLock()

    def ensure_bucket(self) -> None:
        os.makedirs(_fs_path(self.root), exist_ok=True)

    def _path(self, key: str) -> Path:
        validate_object_key(key)
        target = (self.root / key.replace("/", os.sep)).resolve()
        root = self.root.resolve()
        if target != root and root not in target.parents:
            raise ValueError("object key escapes the store root")
        return target

    def _meta_path(self, key: str) -> Path:
        return self.root / (key.replace("/", os.sep) + ".meta.json")

    def presign_put(self, key: str, *, expires: timedelta) -> str:
        return f"file://{self.root / key}"

    def presign_get(self, key: str, *, expires: timedelta) -> str:
        return f"file://{self.root / key}"

    def stat(self, key: str) -> StoredObject:
        with self._lock:
            path = self._path(key)
            if not os.path.exists(_fs_path(path)):
                raise KeyError(key)
            content_type = "application/octet-stream"
            meta_path = self._meta_path(key)
            if os.path.exists(_fs_path(meta_path)):
                try:
                    with open(_fs_path(meta_path), encoding="utf-8") as handle:
                        meta = json.load(handle)
                    content_type = str(meta.get("content_type", content_type))
                except (json.JSONDecodeError, OSError):
                    content_type = "application/octet-stream"
            return StoredObject(
                key=key, size=os.stat(_fs_path(path)).st_size, content_type=content_type
            )

    def read(self, key: str) -> bytes:
        with self._lock:
            path = self._path(key)
            target = _fs_path(path)
            if not os.path.exists(target):
                raise KeyError(key)
            with open(target, "rb") as handle:
                return handle.read()

    def put(self, key: str, data: bytes, content_type: str) -> None:
        with self._lock:
            path = self._path(key)
            target = _fs_path(path)
            os.makedirs(_fs_path(path.parent), exist_ok=True)
            temporary = _fs_path(path.with_name(path.name + ".tmp"))
            with open(temporary, "wb") as handle:
                handle.write(data)
            os.replace(temporary, target)
            meta_path = self._meta_path(key)
            meta_target = _fs_path(meta_path)
            os.makedirs(_fs_path(meta_path.parent), exist_ok=True)
            meta_tmp = _fs_path(meta_path.with_name(meta_path.name + ".tmp"))
            with open(meta_tmp, "w", encoding="utf-8") as handle:
                json.dump({"content_type": content_type}, handle, ensure_ascii=False)
            os.replace(meta_tmp, meta_target)

    def copy(self, source_key: str, destination_key: str) -> None:
        with self._lock:
            import shutil

            source = self._path(source_key)
            if not os.path.exists(_fs_path(source)):
                raise KeyError(source_key)
            destination = self._path(destination_key)
            os.makedirs(_fs_path(destination.parent), exist_ok=True)
            shutil.copy2(_fs_path(source), _fs_path(destination))
            source_meta = self._meta_path(source_key)
            if os.path.exists(_fs_path(source_meta)):
                destination_meta = self._meta_path(destination_key)
                os.makedirs(_fs_path(destination_meta.parent), exist_ok=True)
                shutil.copy2(_fs_path(source_meta), _fs_path(destination_meta))

    def remove(self, key: str) -> None:
        with self._lock:
            path = _fs_path(self._path(key))
            if os.path.exists(path):
                os.remove(path)
            meta_path = _fs_path(self._meta_path(key))
            if os.path.exists(meta_path):
                os.remove(meta_path)

    def list(self, prefix: str) -> list[str]:
        root = self.root.resolve()
        prefix_path = self.root / prefix.replace("/", os.sep)
        if not os.path.exists(_fs_path(prefix_path)):
            return []
        keys: list[str] = []
        # 两侧都用同一套长路径前缀，relpath 才不会因为前缀不一致算出 ../
        walk_root = _fs_path(root)
        for base, _dirs, files in os.walk(_fs_path(prefix_path)):
            for name in files:
                if name.endswith((".meta.json", ".tmp")):
                    continue
                relative = os.path.relpath(os.path.join(base, name), walk_root).replace(
                    os.sep, "/"
                )
                keys.append(relative)
        return sorted(keys)
