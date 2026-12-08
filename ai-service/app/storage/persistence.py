import os
import json
import pickle
import re
import uuid
from typing import Dict, List, Any, Optional, Iterator, TypeVar, Generic, Type
from collections.abc import MutableMapping
from pydantic import BaseModel

from app.core.config import settings
from app.core.logging import logger
from app.models.schemas import (
    KnowledgeGraphData,
    SymbolDefinition,
    RouteDefinition,
    DatabaseModelDefinition,
    CodeChunk,
    ImportRelationship,
)

T = TypeVar("T")


def sanitize_key(key: str) -> str:
    """Sanitizes user/repo keys for safe filesystem usage."""
    if not key:
        return "default"
    # Replace any character other than alphanumeric, underscore, hyphen with an underscore
    sanitized = re.sub(r"[^a-zA-Z0-9_\-]", "_", key.strip())
    return sanitized[:128] or "default"


def get_metadata_base_dir() -> str:
    """Returns the persistent metadata directory within REPO_STORAGE_PATH."""
    base_dir = os.path.join(settings.REPO_STORAGE_PATH, ".onboarder_metadata")
    os.makedirs(base_dir, exist_ok=True)
    return base_dir


def _atomic_write_file(target_path: str, data: bytes) -> None:
    """Writes bytes atomically to disk to prevent partial/corrupted writes."""
    dir_name = os.path.dirname(target_path)
    os.makedirs(dir_name, exist_ok=True)
    tmp_path = os.path.join(dir_name, f".tmp_{uuid.uuid4().hex}")
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
        os.replace(tmp_path, target_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


class PersistentJsonStore(MutableMapping, Generic[T]):
    """
    A dict-like persistent store backed by JSON files on disk.
    Caches items in memory for high-throughput reads while guaranteeing
    durability across server and container restarts.
    """

    def __init__(self, prefix: str, model_cls: Optional[Type[BaseModel]] = None, is_list: bool = False):
        self.prefix = prefix
        self.model_cls = model_cls
        self.is_list = is_list
        self._cache: Dict[str, T] = {}

    def _file_path(self, key: str) -> str:
        safe_name = f"{self.prefix}_{sanitize_key(key)}.json"
        return os.path.join(get_metadata_base_dir(), safe_name)

    def _serialize(self, value: T) -> bytes:
        if self.model_cls and isinstance(value, BaseModel):
            return value.model_dump_json().encode("utf-8")
        elif self.model_cls and self.is_list and isinstance(value, list):
            items = [item.model_dump() if isinstance(item, BaseModel) else item for item in value]
            return json.dumps(items, ensure_ascii=False).encode("utf-8")
        else:
            return json.dumps(value, ensure_ascii=False).encode("utf-8")

    def _deserialize(self, raw_bytes: bytes) -> T:
        raw_text = raw_bytes.decode("utf-8")
        if self.model_cls and not self.is_list:
            return self.model_cls.model_validate_json(raw_text)
        elif self.model_cls and self.is_list:
            items = json.loads(raw_text)
            return [self.model_cls.model_validate(it) for it in items]
        else:
            return json.loads(raw_text)

    def __getitem__(self, key: str) -> T:
        if key in self._cache:
            return self._cache[key]

        path = self._file_path(key)
        if os.path.exists(path):
            try:
                with open(path, "rb") as f:
                    val = self._deserialize(f.read())
                self._cache[key] = val
                return val
            except Exception as e:
                logger.warning(f"Failed to read persisted {self.prefix} for '{key}': {e}")

        raise KeyError(key)

    def __setitem__(self, key: str, value: T) -> None:
        self._cache[key] = value
        try:
            data = self._serialize(value)
            _atomic_write_file(self._file_path(key), data)
        except Exception as e:
            logger.error(f"Failed to persist {self.prefix} for '{key}': {e}")

    def __delitem__(self, key: str) -> None:
        self._cache.pop(key, None)
        path = self._file_path(key)
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception as e:
                logger.warning(f"Failed to delete persisted {self.prefix} for '{key}': {e}")

    def __iter__(self) -> Iterator[str]:
        keys = set(self._cache.keys())
        base_dir = get_metadata_base_dir()
        if os.path.exists(base_dir):
            prefix_pattern = f"{self.prefix}_"
            for fname in os.listdir(base_dir):
                if fname.startswith(prefix_pattern) and fname.endswith(".json"):
                    k = fname[len(prefix_pattern):-5]
                    keys.add(k)
        return iter(keys)

    def __len__(self) -> int:
        return len(list(self.__iter__()))

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        if key in self._cache:
            return True
        return os.path.exists(self._file_path(key))

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self.__getitem__(key)
        except KeyError:
            return default

    def clear(self) -> None:
        self._cache.clear()
        base_dir = get_metadata_base_dir()
        if os.path.exists(base_dir):
            prefix_pattern = f"{self.prefix}_"
            for fname in os.listdir(base_dir):
                if fname.startswith(prefix_pattern) and fname.endswith(".json"):
                    try:
                        os.remove(os.path.join(base_dir, fname))
                    except Exception:
                        pass


class PersistentStateStore(MutableMapping):
    """
    Persists incremental repository indexing state (file hashes, symbols, routes, models, chunks).
    """

    def __init__(self):
        self._cache: Dict[str, Dict[str, Any]] = {}

    def _file_path(self, repository_id: str) -> str:
        safe_name = f"state_{sanitize_key(repository_id)}.json"
        return os.path.join(get_metadata_base_dir(), safe_name)

    def __getitem__(self, repository_id: str) -> Dict[str, Any]:
        if repository_id in self._cache:
            return self._cache[repository_id]

        path = self._file_path(repository_id)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)

                state = {
                    "commit_sha": data.get("commit_sha"),
                    "file_hashes": data.get("file_hashes", {}),
                    "file_symbols": {
                        f: [SymbolDefinition(**s) for s in syms] for f, syms in data.get("file_symbols", {}).items()
                    },
                    "file_routes": {
                        f: [RouteDefinition(**r) for r in routes] for f, routes in data.get("file_routes", {}).items()
                    },
                    "file_models": {
                        f: [DatabaseModelDefinition(**m) for m in models] for f, models in data.get("file_models", {}).items()
                    },
                    "file_imports": {
                        f: [ImportRelationship(**i) for i in imps] for f, imps in data.get("file_imports", {}).items()
                    },
                    "file_chunks": {
                        f: [CodeChunk(**c) for c in chks] for f, chks in data.get("file_chunks", {}).items()
                    },
                    "frameworks": data.get("frameworks", []),
                    "languages_count": data.get("languages_count", {}),
                }
                self._cache[repository_id] = state
                return state
            except Exception as e:
                logger.warning(f"Failed to load persisted state for '{repository_id}': {e}")

        raise KeyError(repository_id)

    def __setitem__(self, repository_id: str, state: Dict[str, Any]) -> None:
        self._cache[repository_id] = state
        try:
            serializable = {
                "commit_sha": state.get("commit_sha"),
                "file_hashes": state.get("file_hashes", {}),
                "file_symbols": {
                    f: [s.model_dump() for s in syms] for f, syms in state.get("file_symbols", {}).items()
                },
                "file_routes": {
                    f: [r.model_dump() for r in routes] for f, routes in state.get("file_routes", {}).items()
                },
                "file_models": {
                    f: [m.model_dump() for m in models] for f, models in state.get("file_models", {}).items()
                },
                "file_imports": {
                    f: [i.model_dump() for i in imps] for f, imps in state.get("file_imports", {}).items()
                },
                "file_chunks": {
                    f: [c.model_dump() for c in chks] for f, chks in state.get("file_chunks", {}).items()
                },
                "frameworks": state.get("frameworks", []),
                "languages_count": state.get("languages_count", {}),
            }
            raw = json.dumps(serializable, ensure_ascii=False).encode("utf-8")
            _atomic_write_file(self._file_path(repository_id), raw)
        except Exception as e:
            logger.error(f"Failed to persist state for '{repository_id}': {e}")

    def __delitem__(self, repository_id: str) -> None:
        self._cache.pop(repository_id, None)
        path = self._file_path(repository_id)
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass

    def __iter__(self) -> Iterator[str]:
        keys = set(self._cache.keys())
        base_dir = get_metadata_base_dir()
        if os.path.exists(base_dir):
            for fname in os.listdir(base_dir):
                if fname.startswith("state_") and fname.endswith(".json"):
                    keys.add(fname[6:-5])
        return iter(keys)

    def __len__(self) -> int:
        return len(list(self.__iter__()))

    def __contains__(self, repository_id: object) -> bool:
        if not isinstance(repository_id, str):
            return False
        if repository_id in self._cache:
            return True
        return os.path.exists(self._file_path(repository_id))

    def get(self, repository_id: str, default: Any = None) -> Any:
        try:
            return self.__getitem__(repository_id)
        except KeyError:
            return default

    def clear(self) -> None:
        self._cache.clear()
        base_dir = get_metadata_base_dir()
        if os.path.exists(base_dir):
            for fname in os.listdir(base_dir):
                if fname.startswith("state_") and fname.endswith(".json"):
                    try:
                        os.remove(os.path.join(base_dir, fname))
                    except Exception:
                        pass


# Factory instantiations for persistent storage mappings
persistent_graphs: PersistentJsonStore[KnowledgeGraphData] = PersistentJsonStore(
    prefix="graph", model_cls=KnowledgeGraphData
)
persistent_symbols: PersistentJsonStore[List[SymbolDefinition]] = PersistentJsonStore(
    prefix="symbols", model_cls=SymbolDefinition, is_list=True
)
persistent_routes: PersistentJsonStore[List[RouteDefinition]] = PersistentJsonStore(
    prefix="routes", model_cls=RouteDefinition, is_list=True
)
persistent_models: PersistentJsonStore[List[DatabaseModelDefinition]] = PersistentJsonStore(
    prefix="models", model_cls=DatabaseModelDefinition, is_list=True
)
persistent_frameworks: PersistentJsonStore[List[str]] = PersistentJsonStore(
    prefix="frameworks"
)
persistent_states: PersistentStateStore = PersistentStateStore()


def delete_all_repository_metadata(repository_id: str) -> None:
    """Purges all persisted metadata and caches associated with a repository."""
    persistent_graphs.pop(repository_id, None)
    persistent_symbols.pop(repository_id, None)
    persistent_routes.pop(repository_id, None)
    persistent_models.pop(repository_id, None)
    persistent_frameworks.pop(repository_id, None)
    persistent_states.pop(repository_id, None)
