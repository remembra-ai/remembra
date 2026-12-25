"""Remembra as the memory of a CrewAI crew, agent or flow (CrewAI's unified ``Memory``).

Import it from :mod:`remembra.integrations.crewai`::

    from remembra.integrations.crewai import RemembraMemory

CrewAI's unified memory embeds a query on the client and hands its storage
backend a vector. Remembra embeds and ranks on the server and searches by text,
so a storage backend alone cannot work. ``RemembraMemory`` therefore subclasses
CrewAI's ``Memory``: saving and recalling go to Remembra as text, and the rest
(background saves, events, scopes, slices, agent memory tools) is CrewAI's own.
Neither saving nor recalling needs an LLM or an embedder on the client.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any, Literal

from crewai.events.event_bus import crewai_event_bus
from crewai.events.types.memory_events import (
    MemoryQueryCompletedEvent,
    MemoryQueryFailedEvent,
    MemoryQueryStartedEvent,
)
from crewai.memory.types import MemoryMatch, MemoryRecord, ScopeInfo
from crewai.memory.unified_memory import Memory as CrewAIMemory
from crewai.memory.utils import join_scope_paths, normalize_scope_path
from pydantic import Field

from remembra.client.memory import Memory as RemembraClient
from remembra.client.memory import MemoryError
from remembra.integrations._session_records import MARKER_KEY

_MARKER = "crewai"
_RECALL_MAX = 50  # records one recall returns at most
_LIST_PAGE = 100  # records one list page returns at most
_CONTENT_MAX = 50_000  # characters the server accepts per memory
_QUERY_MAX = 10_000  # characters the server accepts per query


def _scope_parts(scope: str | None) -> list[str]:
    return [part for part in normalize_scope_path(scope or "/").split("/") if part]


def _in_scope(scope: str, prefix: str | None) -> bool:
    """Whether ``scope`` is ``prefix`` or below it (``/crew/a`` does not cover ``/crew/ab``)."""
    wanted = _scope_parts(prefix)
    return _scope_parts(scope)[: len(wanted)] == wanted


def _naive_utc(value: datetime) -> datetime:
    """CrewAI compares record times with naive UTC datetimes."""
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _timestamp(value: Any) -> datetime:
    return _naive_utc(value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00")))


def _to_metadata(record: MemoryRecord) -> dict[str, Any]:
    """What a record needs, beyond its text, to come back as it was saved."""
    scope = normalize_scope_path(record.scope)
    # Remembra filters match exactly, so each scope level gets its own key: a
    # prefix search is then an exact match on every level of the prefix.
    levels = {f"crewai_scope_{i}": part for i, part in enumerate(_scope_parts(scope))}
    return {
        MARKER_KEY: _MARKER,
        "crewai_scope": scope,
        **levels,
        "crewai_categories": record.categories,
        "crewai_importance": record.importance,
        "crewai_source": record.source,
        "crewai_private": record.private,
        "crewai_metadata": record.metadata,
    }


def _to_record(memory_id: str, content: str, created_at: Any, metadata: dict[str, Any]) -> MemoryRecord:
    created = _timestamp(created_at)
    return MemoryRecord(
        id=memory_id,
        content=content,
        scope=metadata.get("crewai_scope") or "/",
        categories=metadata.get("crewai_categories") or [],
        metadata=metadata.get("crewai_metadata") or {},
        importance=metadata.get("crewai_importance", 0.5),
        created_at=created,
        last_accessed=created,
        source=metadata.get("crewai_source"),
        private=bool(metadata.get("crewai_private")),
    )


class _RemembraRecords:
    """CrewAI's ``StorageBackend``, except vector search: Remembra searches by text.

    Every read and delete is limited to records this integration stored
    (``MARKER_KEY``) in the client's project, so an app's other memories are
    never returned or removed.
    """

    def __init__(self, client: RemembraClient, ttl: str | None = None) -> None:
        self.client = client
        self.ttl = ttl

    def __deepcopy__(self, memo: dict[int, Any]) -> _RemembraRecords:
        return self  # Crew.copy() deep-copies its memory; the HTTP client is shared, not copied

    # -- writing ---------------------------------------------------------

    def save(self, records: list[MemoryRecord]) -> None:
        """Store each record as one memory; its ``id`` becomes the Remembra memory id."""
        for record in records:
            result = self.client.store(
                content=record.content,
                metadata=_to_metadata(record),
                ttl=self.ttl,
                # One record is one memory: never split into facts or merged into another.
                skip_extraction=True,
            )
            record.id = result.id

    def update(self, record: MemoryRecord) -> None:
        self.client.update(record.id, record.content, metadata=_to_metadata(record))

    def delete(
        self,
        scope_prefix: str | None = None,
        categories: list[str] | None = None,
        record_ids: list[str] | None = None,
        older_than: datetime | None = None,
        metadata_filter: dict[str, Any] | None = None,
    ) -> int:
        cutoff = _naive_utc(older_than) if older_than else None
        doomed = [
            r.id
            for r in self._all(scope_prefix)
            if (not categories or set(categories) & set(r.categories))
            and (record_ids is None or r.id in record_ids)
            and (cutoff is None or r.created_at < cutoff)
            and all(r.metadata.get(k) == v for k, v in (metadata_filter or {}).items())
        ]
        for memory_id in doomed:
            self.client.forget(memory_id=memory_id)
        return len(doomed)

    def reset(self, scope_prefix: str | None = None) -> None:
        self.delete(scope_prefix=scope_prefix)

    # -- reading ---------------------------------------------------------

    def search(self, query_embedding: list[float], **_: Any) -> list[tuple[MemoryRecord, float]]:
        raise NotImplementedError("Remembra searches by text, not by a client-side vector: use RemembraMemory.recall()")

    def search_text(self, query: str, scope_prefix: str | None, limit: int, threshold: float) -> list[tuple[MemoryRecord, float]]:
        levels = {f"crewai_scope_{i}": part for i, part in enumerate(_scope_parts(scope_prefix))}
        result = self.client.recall(
            query=query[:_QUERY_MAX],
            limit=min(limit, _RECALL_MAX),
            threshold=threshold,
            filters={MARKER_KEY: _MARKER, **levels},
        )
        found = [(_to_record(m.id, m.content, m.created_at, m.metadata), m.relevance) for m in result.memories]
        # update() merges metadata, so a record moved to a shorter scope keeps old level keys.
        return [(r, score) for r, score in found if _in_scope(r.scope, scope_prefix)]

    def _all(self, scope_prefix: str | None = None) -> list[MemoryRecord]:
        """Every record under ``scope_prefix``, newest first."""
        records: list[MemoryRecord] = []
        offset = 0
        while True:
            page = self.client.list(limit=_LIST_PAGE, offset=offset, project_id=self.client.project)
            for row in page:
                metadata = row.get("metadata") or {}
                if metadata.get(MARKER_KEY) == _MARKER and _in_scope(metadata.get("crewai_scope") or "/", scope_prefix):
                    records.append(_to_record(row["id"], row["content"], row["created_at"], metadata))
            if len(page) < _LIST_PAGE:
                return records
            offset += _LIST_PAGE

    def get_record(self, record_id: str) -> MemoryRecord | None:
        try:
            row = self.client.get(record_id)
        except MemoryError as e:
            if e.status_code == 404:
                return None
            raise
        metadata = row.get("metadata") or {}
        if metadata.get(MARKER_KEY) != _MARKER:
            return None
        return _to_record(row["id"], row["content"], row["created_at"], metadata)

    def list_records(self, scope_prefix: str | None = None, limit: int = 200, offset: int = 0) -> list[MemoryRecord]:
        return self._all(scope_prefix)[offset : offset + limit]

    def get_scope_info(self, scope: str) -> ScopeInfo:
        path = normalize_scope_path(scope)
        records = self._all(path)
        depth = len(_scope_parts(path))
        below = [parts for parts in (_scope_parts(r.scope) for r in records) if len(parts) > depth]
        children = {"/" + "/".join(parts[: depth + 1]) for parts in below}
        times = [r.created_at for r in records]
        return ScopeInfo(
            path=path,
            record_count=len(records),
            categories=sorted({c for r in records for c in r.categories}),
            oldest_record=min(times, default=None),
            newest_record=max(times, default=None),
            child_scopes=sorted(children),
        )

    def list_scopes(self, parent: str = "/") -> list[str]:
        return list(self.get_scope_info(parent).child_scopes)

    def list_categories(self, scope_prefix: str | None = None) -> dict[str, int]:
        counts: dict[str, int] = {}
        for record in self._all(scope_prefix):
            for category in record.categories:
                counts[category] = counts.get(category, 0) + 1
        return counts

    def count(self, scope_prefix: str | None = None) -> int:
        return len(self._all(scope_prefix))


class RemembraMemory(CrewAIMemory):  # type: ignore[misc]  # CrewAI is not installed where mypy runs
    """CrewAI's unified ``Memory``, kept in Remembra.

    Args:
        base_url: Remembra server URL.
        api_key: API key (omit for a local, auth-disabled server).
        user_id: User ID for memory isolation (with an API key, the key decides).
        project: Project namespace. Crews that use the same project share memories;
            give each its own ``root_scope`` (or project) to keep them apart.
        ttl: Optional time-to-live for saved memories, e.g. ``"30d"``.
        timeout: Request timeout in seconds.
        relevance_threshold: Minimum similarity (0-1) for a recalled memory.
        llm: Optional. When given, CrewAI uses it to split a finished task into
            separate facts before saving. Without it the task and its result are
            saved together as one memory, and no LLM is called.

    CrewAI's other ``Memory`` options (``root_scope``, ``read_only``) work as in
    CrewAI. The ones that tune its local store (``storage``, ``embedder``,
    scoring weights, consolidation) have no effect: Remembra ranks results.

    Example:
        >>> memory = RemembraMemory(api_key="rem_...", base_url="https://api.remembra.dev", root_scope="/crew/research")
        >>> crew = Crew(agents=[...], tasks=[...], memory=memory)
    """

    base_url: str = "http://localhost:8787"
    api_key: str | None = Field(default=None, exclude=True, repr=False)
    user_id: str = "default"
    project: str = "default"
    ttl: str | None = None
    timeout: float = 30.0
    relevance_threshold: float = Field(default=0.35, ge=0.0, le=1.0)
    storage: Any = Field(default=None, exclude=True, repr=False)

    def model_post_init(self, context: Any, /) -> None:
        # Set before CrewAI's own setup, which otherwise creates a local LanceDB store.
        self.storage = _RemembraRecords(
            RemembraClient(
                base_url=self.base_url,
                api_key=self.api_key,
                user_id=self.user_id,
                project=self.project,
                timeout=self.timeout,
            ),
            ttl=self.ttl,
        )
        super().model_post_init(context)

    # -- saving ----------------------------------------------------------

    def extract_memories(self, content: str) -> list[str]:
        """What CrewAI saves of a finished task: facts when an ``llm`` was given, else the text itself."""
        if "llm" in self.model_fields_set:
            return list(super().extract_memories(content))
        return [content[i : i + _CONTENT_MAX] for i in range(0, len(content), _CONTENT_MAX)] if content.strip() else []

    def _encode_batch(
        self,
        contents: list[str],
        scope: str | None = None,
        categories: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        importance: float | None = None,
        source: str | None = None,
        private: bool = False,
        root_scope: str | None = None,
    ) -> list[MemoryRecord]:
        """The save step behind ``remember()`` and ``remember_many()``: no LLM, no client embedding."""
        records = [
            MemoryRecord(
                content=content,
                scope=join_scope_paths(root_scope, scope),
                categories=categories or [],
                metadata=metadata or {},
                importance=self.default_importance if importance is None else importance,
                source=source,
                private=private,
            )
            for content in contents
            if content.strip()
        ]
        self.storage.save(records)
        return records

    def update(
        self,
        record_id: str,
        content: str | None = None,
        scope: str | None = None,
        categories: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        importance: float | None = None,
    ) -> MemoryRecord:
        existing: MemoryRecord | None = self.storage.get_record(record_id)
        if existing is None:
            raise ValueError(f"Record not found: {record_id}")
        if self.read_only:
            return existing
        given = {"content": content, "scope": scope, "categories": categories, "metadata": metadata, "importance": importance}
        updated = existing.model_copy(update={k: v for k, v in given.items() if v is not None})
        self.storage.update(updated)
        return updated

    # -- recalling -------------------------------------------------------

    def recall(
        self,
        query: str,
        scope: str | None = None,
        categories: list[str] | None = None,
        limit: int = 10,
        depth: Literal["shallow", "deep"] = "deep",
        source: str | None = None,
        include_private: bool = False,
    ) -> list[MemoryMatch]:
        """Memories relevant to ``query``, best first.

        ``depth`` is accepted for compatibility: Remembra runs its full search
        either way. Private memories come back only to their own ``source``, or
        with ``include_private=True``.
        """
        self.drain_writes()  # a recall sees every save made before it
        if not query.strip():
            return []
        source_type = "unified_memory"
        crewai_event_bus.emit(
            self,
            MemoryQueryStartedEvent(query=query, limit=limit, score_threshold=self.relevance_threshold, source_type=source_type),
        )
        start = time.perf_counter()
        try:
            found = self.storage.search_text(
                query,
                scope_prefix=join_scope_paths(self.root_scope, scope),
                # Categories and privacy are checked here, so ask for more than needed.
                limit=_RECALL_MAX,
                threshold=self.relevance_threshold,
            )
        except Exception as e:
            crewai_event_bus.emit(
                self,
                MemoryQueryFailedEvent(
                    query=query, limit=limit, score_threshold=self.relevance_threshold, error=str(e), source_type=source_type
                ),
            )
            raise
        matches = [
            MemoryMatch(record=record, score=score, match_reasons=["semantic"])
            for record, score in found
            if (not categories or set(categories) & set(record.categories))
            and (include_private or not record.private or (source is not None and record.source == source))
        ][:limit]
        crewai_event_bus.emit(
            self,
            MemoryQueryCompletedEvent(
                query=query,
                results=matches,
                limit=limit,
                score_threshold=self.relevance_threshold,
                query_time_ms=(time.perf_counter() - start) * 1000,
                source_type=source_type,
            ),
        )
        return matches
