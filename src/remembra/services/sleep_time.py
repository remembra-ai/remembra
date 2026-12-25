"""
Sleep-Time Compute Worker.

Background consolidation agent that 'thinks' during idle time.
Inspired by Letta/MemGPT - even Mem0 doesn't have this.

Capabilities:
- Cross-session deduplication
- Entity alias resolution
- Graph relationship discovery
- Importance rescoring based on access patterns
- Memory decay cleanup (off unless ``sleep_time_decay_cleanup_enabled``)

This runs between conversations to improve memory quality
without impacting real-time performance.

Nothing here deletes a handoff, checkpoint, status value, source record or
pinned memory, or changes its text (``MUTABLE_SQL``): the retention pages
promise those stay until the user deletes them.
"""

import json
from datetime import datetime, timedelta
from typing import Any

import structlog

from remembra.config import Settings
from remembra.core import ai_spend
from remembra.core.time import utcnow
from remembra.extraction.consolidator import (
    ConsolidationAction,
    ExistingMemory,
)
from remembra.models.memory import ConsolidationReport
from remembra.security.audit import AuditAction, AuditLogger

log = structlog.get_logger(__name__)


def parse_entity_aliases(raw: Any) -> list[str]:
    """Read an ``entities.aliases`` value as a list of names.

    The column holds a JSON array. Two older shapes are also read so their
    names are not lost: several arrays joined with commas (``["A"],["B"],[]``,
    written by entity merges before this function existed) and a plain
    comma-separated string. Order is kept; blanks and repeats are dropped.
    """
    if raw is None:
        return []
    if isinstance(raw, list | tuple):
        parsed: Any = list(raw)
    else:
        text = str(raw).strip()
        if not text:
            return []
        try:
            parsed = json.loads(text)
        except ValueError:
            # Several JSON values in a row, separated by commas: read each one.
            decoder = json.JSONDecoder()
            values: list[Any] = []
            pos = 0
            while pos < len(text):
                if text[pos] in ", \t\r\n":
                    pos += 1
                    continue
                try:
                    value, pos = decoder.raw_decode(text, pos)
                except ValueError:
                    values = []
                    break
                values.append(value)
            # Not JSON at all: an older comma-separated list of names.
            parsed = values or text.split(",")
    names: list[str] = []
    seen: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, list | tuple):
            for item in value:
                walk(item)
        elif isinstance(value, str):
            name = value.strip()
            if name and name.casefold() not in seen:
                seen.add(name.casefold())
                names.append(name)

    walk(parsed)
    return names


def _name_key(name: Any) -> str:
    """Case- and spacing-insensitive form of an entity name, for equality only."""
    return " ".join(str(name or "").casefold().split())


# ``"aliases_unverified": true`` in an entity's ``attributes`` JSON: some of its
# aliases came from a damaged value and may belong to someone else, so they stay
# out of merges although the list is valid JSON now. Set by a merge that rewrites
# such a value and by scripts/maintenance/repair_entity_aliases.py; a merge
# carries it to the kept entity. Stored data depends on this name.
UNVERIFIED_ALIASES = "aliases_unverified"


def _json_object(raw: Any) -> dict[str, Any]:
    """An ``entities.attributes`` value as a dict (empty when unreadable)."""
    try:
        value = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _aliases_trusted(raw: Any, attributes: Any) -> bool:
    """Whether an alias list may justify a merge: a plain JSON array of names, never damaged.

    The damaged shapes were written by merges that joined different entities
    ("Sam" into "Sam Altman"), so their names may belong to someone else.
    """
    if _json_object(attributes).get(UNVERIFIED_ALIASES):
        return False
    if raw is None or not str(raw).strip():
        return True
    try:
        value = json.loads(raw)
    except ValueError:
        return False
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _merge_groups(entities: list[dict[str, Any]]) -> dict[str, tuple[Any, ...]]:
    """Entity id -> group; entities in one group are the same one. Row order plays no part.

    Entities with an equal name (same type and project) are one claimant. A
    claimant joins the one that lists its name as an alias, if the name is
    claimed by exactly those two: "John" listed by both "John Smith" and "John
    Doe" identifies neither. Nor may a claimant link two others: if "John Smith"
    lists "John" and "John" lists "John Doe", nothing says which one "John" is.
    A damaged alias list counts as a claim too, so it can prevent a merge, but
    never cause one. An entity with a blank name stays alone.
    """
    group: dict[str, tuple[Any, ...]] = {}
    for entity in entities:
        scope, key = (entity["type"], entity["project_id"]), _name_key(entity["name"])
        group[entity["id"]] = (*scope, key) if key else (*scope, "", entity["id"])

    # Between groups: who lists whose name, and whether a trusted list does.
    listed_by: dict[tuple[Any, ...], set[tuple[Any, ...]]] = {}
    lists: dict[tuple[Any, ...], set[tuple[Any, ...]]] = {}
    trusted: set[tuple[tuple[Any, ...], tuple[Any, ...]]] = set()
    names = set(group.values())
    for entity in entities:
        holder = group[entity["id"]]
        for alias in entity["aliases"]:
            named = (entity["type"], entity["project_id"], _name_key(alias))
            if named == holder or named not in names:
                continue
            listed_by.setdefault(named, set()).add(holder)
            lists.setdefault(holder, set()).add(named)
            if entity["aliases_trusted"]:
                trusted.add((named, holder))

    def links_two_others(g: tuple[Any, ...]) -> bool:
        above, below = listed_by.get(g, set()), lists.get(g, set())
        return bool(above and below) and len(above | below) > 1

    joins: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for named, holder in trusted:
        # Two that list each other: one joining is enough.
        if len(listed_by[named]) == 1 and joins.get(holder) != named:
            if not links_two_others(named) and not links_two_others(holder):
                joins[named] = holder
    return {entity_id: joins.get(g, g) for entity_id, g in group.items()}


# The only memory types the sleep-time pass may merge or delete: ordinary notes
# and the facts pulled from them. Handoffs, checkpoints and status values (the
# relay record), source records (a note's original text, which recall never
# returns) and any type added later are left alone.
MUTABLE_MEMORY_TYPES = ("observation", "fact", "inference", "task")
# SQL test for such a row (and not pinned). Always 0 or 1.
MUTABLE_SQL = (
    "(COALESCE(pinned, 0) = 0 AND (memory_type IS NULL OR memory_type IN ("
    + ", ".join(f"'{t}'" for t in MUTABLE_MEMORY_TYPES)
    + ")))"
)
# Most rows the decay cleanup deletes for one account in one run.
DECAY_CLEANUP_BATCH = 100
# Most memory ids, and most relationship ids, one "entities_merged" log line lists.
MERGE_LOG_IDS = 100


def is_mutable(memory_type: str | None, pinned: Any) -> bool:
    """Python twin of :data:`MUTABLE_SQL`."""
    return not pinned and (memory_type is None or memory_type in MUTABLE_MEMORY_TYPES)


class SleepTimeWorker:
    """
    Background worker that processes memories during idle time.

    Runs consolidation passes to:
    1. Find and merge duplicate memories across sessions
    2. Merge entities with the same name, an alias or one name inside the other ("John" and "John Smith")
    3. Discover new entity relationships from patterns
    4. Re-score importance based on actual access patterns
    5. Delete old notes nobody recalled, only when decay cleanup is switched on

    Usage:
        worker = SleepTimeWorker(settings, memory_service)
        report = await worker.run_consolidation(user_id="user_123")
    """

    def __init__(
        self,
        settings: Settings,
        memory_service: Any,  # Avoid circular import
        usage_meter: Any | None = None,
    ) -> None:
        self.settings = settings
        self.memory_service = memory_service
        # Cloud: sleep-time AI spend is billed to the account's smart credits and
        # the LLM pass is skipped for accounts with none left.
        self.usage_meter = usage_meter
        self.db = memory_service.db
        self.qdrant = memory_service.qdrant
        self.embeddings = memory_service.embeddings
        self.consolidator = memory_service.consolidator
        self.entity_matcher = memory_service.entity_matcher
        # Deleting old notes is opt-in: anything but an explicit True keeps it off.
        self.decay_cleanup_enabled = getattr(settings, "sleep_time_decay_cleanup_enabled", False) is True

        self.last_run: datetime | None = None
        self.running = False

        log.info(
            "sleep_time_worker_initialized",
            consolidation_threshold=settings.consolidation_threshold,
            decay_cleanup_enabled=self.decay_cleanup_enabled,
        )

    async def run_consolidation(
        self,
        user_id: str | None = None,
    ) -> ConsolidationReport:
        """
        Main consolidation pass. Runs all sub-tasks.

        Args:
            user_id: Optional - consolidate specific user only
                    If None, consolidates all users with recent activity

        Returns:
            ConsolidationReport with statistics
        """
        if self.running:
            log.warning("consolidation_already_running")
            return ConsolidationReport(
                errors=["Consolidation already in progress"],
            )

        self.running = True
        report = ConsolidationReport(started_at=utcnow())

        try:
            log.info(
                "sleep_time_consolidation_started",
                user_id=user_id or "all",
                since=self.last_run.isoformat() if self.last_run else "never",
            )

            # Get users to process
            if user_id:
                user_ids = [user_id]
            else:
                user_ids = await self._get_active_users()

            log.debug("processing_users", count=len(user_ids))

            for uid in user_ids:
                try:
                    user_report = await self._consolidate_user(uid)

                    # Aggregate stats
                    report.memories_scanned += user_report.memories_scanned
                    report.duplicates_merged += user_report.duplicates_merged
                    report.entities_resolved += user_report.entities_resolved
                    report.relationships_discovered += user_report.relationships_discovered
                    report.importance_rescored += user_report.importance_rescored
                    report.memories_decayed += user_report.memories_decayed
                    report.communities_detected += user_report.communities_detected
                    report.errors.extend(user_report.errors)

                except Exception as e:
                    log.error("user_consolidation_failed", user_id=uid, error=str(e))
                    report.errors.append(f"User {uid}: {str(e)}")

            report.completed_at = utcnow()
            self.last_run = report.completed_at

            log.info(
                "sleep_time_consolidation_completed",
                duration_ms=int((report.completed_at - report.started_at).total_seconds() * 1000),
                memories_scanned=report.memories_scanned,
                duplicates_merged=report.duplicates_merged,
                entities_resolved=report.entities_resolved,
                errors=len(report.errors),
            )

            return report

        finally:
            self.running = False

    async def _get_active_users(self) -> list[str]:
        """Get users with recent memory activity."""
        since = self.last_run or (utcnow() - timedelta(hours=24))

        try:
            cursor = await self.db.conn.execute(
                """
                SELECT DISTINCT user_id
                FROM memories
                WHERE created_at >= ? OR updated_at >= ?
                LIMIT 100
                """,
                (since.isoformat(), since.isoformat()),
            )
            rows = await cursor.fetchall()
            return [row[0] for row in rows]
        except Exception as e:
            log.error("get_active_users_failed", error=str(e))
            return []

    async def _consolidate_user(self, user_id: str) -> ConsolidationReport:
        """
        Run all consolidation passes for a single user.
        """
        report = ConsolidationReport(started_at=utcnow())

        # Get recent memories for this user
        memories = await self._get_user_memories(user_id)
        report.memories_scanned = len(memories)

        if not memories:
            return report

        # Pass 1: Deduplication (the only LLM pass: metered like a write)
        job, allow_llm = await self._credit_job(user_id)
        if allow_llm:
            with ai_spend.activate(job):
                report.duplicates_merged = await self._dedup_pass(user_id, memories)
        else:
            log.info("sleep_time_llm_pass_skipped_no_credits", user_id=user_id)

        # Pass 2: Entity resolution
        entities = await self._entity_resolution_pass(user_id)
        report.entities_resolved = entities

        # Pass 3: Importance rescoring
        rescored = await self._importance_rescore_pass(user_id)
        report.importance_rescored = rescored

        # Pass 4: Decay cleanup (deletes nothing unless switched on)
        decayed = await self._decay_cleanup_pass(user_id)
        report.memories_decayed = decayed

        # Pass 5: Brain layer — recompute communities (themes) over the freshly
        # resolved entity graph. Best-effort: never let it break consolidation.
        try:
            report.communities_detected = await self._brain_pass(user_id)
        except Exception as exc:
            log.warning("brain_pass_failed", user_id=user_id, error=str(exc))

        report.completed_at = utcnow()
        return report

    async def _credit_job(self, user_id: str) -> tuple[ai_spend.SpendJob | None, bool]:
        """(spend job billing this user's sleep-time LLM calls, whether the LLM pass may run).

        Sleep-time work counts against the same smart-credit ceiling as stores:
        it is skipped when the account has no credits left or when the free-tier
        breaker is open for a free account. Actual spend is charged afterwards.
        """
        meter = self.usage_meter
        if meter is None:
            return None, True
        account = await meter.get_account(user_id)
        balance = await meter.get_credit_balance(account)
        if balance.remaining <= 0 or (account.free_group and await meter.free_breaker_open()):
            return None, False

        async def settle(usd: float, _enriched: bool) -> int:
            charged: int = await meter.record_unreserved_spend(account, usd)
            return charged

        from remembra.cloud.plans import CREDIT_USD

        # The credits left are a hard budget for this pass (checked before every LLM call).
        return (
            ai_spend.SpendJob(user_id=user_id, settle=settle, label="sleep_time", budget_usd=balance.remaining * CREDIT_USD),
            True,
        )

    async def _brain_pass(self, user_id: str) -> int:
        """Recompute the brain layer for each project the user has entities in.

        Communities are per (user, project), so we enumerate the user's projects
        and analyze each. Returns the total number of themes detected.
        """
        from remembra.brain.analyzer import BrainAnalyzer

        cursor = await self.db.conn.execute(
            "SELECT DISTINCT project_id FROM entities WHERE user_id = ?",
            (user_id,),
        )
        project_ids = [row[0] for row in await cursor.fetchall()] or ["default"]

        analyzer = BrainAnalyzer(self.db)
        total = 0
        for project_id in project_ids:
            result = await analyzer.analyze(user_id, project_id, persist=True)
            total += result.num_communities
        return total

    async def _get_user_memories(
        self,
        user_id: str,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """Get recent memories for a user."""
        since = self.last_run or (utcnow() - timedelta(hours=24))

        try:
            cursor = await self.db.conn.execute(
                """
                SELECT id, content, metadata, created_at, access_count, memory_type, COALESCE(pinned, 0)
                FROM memories
                WHERE user_id = ? AND (created_at >= ? OR updated_at >= ?)
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (user_id, since.isoformat(), since.isoformat(), limit),
            )
            rows = await cursor.fetchall()

            columns = ["id", "content", "metadata", "created_at", "access_count", "memory_type", "pinned"]
            return [dict(zip(columns, row, strict=False)) for row in rows]

        except Exception as e:
            log.error("get_user_memories_failed", user_id=user_id, error=str(e))
            return []

    async def _dedup_pass(
        self,
        user_id: str,
        memories: list[dict[str, Any]],
    ) -> int:
        """
        Find and merge duplicate memories across sessions.

        Uses lower similarity threshold than real-time for thorough dedup.
        Only ordinary notes take part (:data:`MUTABLE_SQL`): a handoff,
        checkpoint, status value, source record or pinned memory is never
        embedded here, offered as a candidate, rewritten or deleted.
        """
        merged_count = 0
        processed_ids = set()

        # Use lower threshold for background consolidation
        dedup_threshold = 0.85  # Higher similarity required for merge

        for memory in memories:
            if memory["id"] in processed_ids:
                continue
            if not is_mutable(memory.get("memory_type"), memory.get("pinned")):
                continue

            try:
                # Generate embedding
                embedding = await self.embeddings.embed(memory["content"])

                # Search for similar memories
                similar = await self.qdrant.search(
                    embedding=embedding,
                    user_id=user_id,
                    limit=5,
                    threshold=dedup_threshold,
                )

                # Filter to exclude self, already processed and protected rows
                mutable = await self._mutable_ids(user_id, [str(s.get("id")) for s in similar])
                candidates = [
                    s
                    for s in similar
                    if s.get("id") != memory["id"]
                    and s.get("id") not in processed_ids
                    and s.get("id") in mutable
                    and s.get("score", 0) >= dedup_threshold
                ]

                if candidates:
                    # Use consolidator to decide merge
                    for candidate in candidates:
                        existing = ExistingMemory(
                            id=candidate["id"],
                            content=candidate.get("content", ""),
                            score=candidate.get("score", 0),
                        )

                        result = await self.consolidator.consolidate(
                            new_fact=memory["content"],
                            existing=[existing],
                        )

                        if result.action == ConsolidationAction.UPDATE:
                            # Merge: update existing, delete current
                            if await self._merge_memories(
                                user_id=user_id,
                                keep_id=candidate["id"],
                                delete_id=memory["id"],
                                merged_content=result.content,
                            ):
                                merged_count += 1
                            processed_ids.add(memory["id"])
                            processed_ids.add(candidate["id"])
                            break
                        elif result.action == ConsolidationAction.NOOP:
                            # Duplicate: delete current
                            if await self._delete_memory(memory["id"], user_id):
                                merged_count += 1
                            processed_ids.add(memory["id"])
                            break

                processed_ids.add(memory["id"])

            except Exception as e:
                log.debug("dedup_memory_failed", memory_id=memory["id"], error=str(e))

        return merged_count

    async def _entity_resolution_pass(self, user_id: str) -> int:
        """
        Resolve entity aliases across different sessions.

        A merge deletes an entity and nothing undoes it, so two entities match
        only on the same name (ignoring case and spacing), or a name that is an
        alias of the other and of nothing else; see ``_merge_groups``. A shorter
        name inside a longer one ("Sam" and "Sam Altman") is not a match, and a
        relational mention ("my wife") is not matched to a name here. Matches are
        decided from the state before the pass: a merge never adds one.

        Operation Circuit Breaker fix (March 19, 2026):
        - Added max merge attempts per pass (circuit breaker)
        - Added error counting and early termination
        - Track failed merges to avoid infinite retries
        """
        resolved_count = 0
        error_count = 0
        max_errors_per_pass = 5  # Circuit breaker: stop after 5 errors
        max_merges_per_pass = 100  # Limit work per pass

        try:
            # Get all entities for this user (merges stay within one project, below)
            cursor = await self.db.conn.execute(
                """
                SELECT id, canonical_name, aliases, type, project_id, attributes
                FROM entities
                WHERE user_id = ?
                """,
                (user_id,),
            )
            rows = await cursor.fetchall()

            if len(rows) < 2:
                return 0

            entities = []
            for row in rows:
                entities.append(
                    {
                        "id": row[0],
                        "name": row[1],
                        "aliases": parse_entity_aliases(row[2]),
                        "aliases_trusted": _aliases_trusted(row[2], row[5]),
                        "type": row[3],
                        "project_id": row[4],
                    }
                )

            # The first entity of each group is kept and takes in the others.
            groups = _merge_groups(entities)
            kept: dict[tuple[Any, ...], dict[str, Any]] = {}
            for entity in entities:
                keep = kept.setdefault(groups[entity["id"]], entity)
                if keep is entity:
                    continue

                # Circuit breaker: stop if too many errors
                if error_count >= max_errors_per_pass:
                    log.warning(
                        "entity_resolution_circuit_breaker",
                        user_id=user_id,
                        errors=error_count,
                        resolved=resolved_count,
                    )
                    break

                # Limit total merges per pass
                if resolved_count >= max_merges_per_pass:
                    log.info(
                        "entity_resolution_max_reached",
                        user_id=user_id,
                        resolved=resolved_count,
                    )
                    break

                # Logs its own failure or refusal; the pass goes on with the next one.
                reason = "same_name" if _name_key(keep["name"]) == _name_key(entity["name"]) else "alias"
                if await self._merge_entities(keep["id"], entity["id"], reason=reason):
                    resolved_count += 1
                else:
                    error_count += 1

        except Exception as e:
            log.error(
                "entity_resolution_failed",
                user_id=user_id,
                error=str(e),
                resolved=resolved_count,
                errors=error_count,
            )

        return resolved_count

    async def _importance_rescore_pass(self, user_id: str) -> int:
        """
        Re-score importance based on actual access patterns.

        Frequently recalled memories get higher importance.
        """
        rescored_count = 0

        try:
            # Get memories with access counts
            cursor = await self.db.conn.execute(
                """
                SELECT id, access_count, metadata
                FROM memories
                WHERE user_id = ? AND access_count > 0
                """,
                (user_id,),
            )
            rows = await cursor.fetchall()

            for row in rows:
                memory_id, access_count, metadata_str = row

                # Calculate importance boost based on access
                # More accesses = more important
                importance_boost = min(0.3, access_count * 0.05)  # Max 0.3 boost

                # Update metadata with new importance
                try:
                    import json

                    metadata = json.loads(metadata_str) if metadata_str else {}
                    current_importance = metadata.get("importance", 0.5)
                    new_importance = min(1.0, current_importance + importance_boost)

                    if new_importance != current_importance:
                        metadata["importance"] = new_importance
                        metadata["importance_rescored_at"] = utcnow().isoformat()

                        await self.db.conn.execute(
                            "UPDATE memories SET metadata = ? WHERE id = ?",
                            (json.dumps(metadata), memory_id),
                        )
                        rescored_count += 1

                except Exception:
                    pass

            if rescored_count > 0:
                await self.db.conn.commit()

        except Exception as e:
            log.debug("importance_rescore_failed", user_id=user_id, error=str(e))

        return rescored_count

    async def _decay_cleanup_pass(self, user_id: str) -> int:
        """Delete the user's old notes that nobody recalled, only when switched on.

        Off unless ``sleep_time_decay_cleanup_enabled`` is true; then it
        deletes nothing. When on, it deletes up to :data:`DECAY_CLEANUP_BATCH`
        ordinary notes (:data:`MUTABLE_SQL`, so never a handoff, checkpoint,
        status value, source record or pinned memory) created more than
        ``sleep_time_decay_cleanup_days`` ago, never returned by a search
        (``access_count`` 0) and with no expiry. Each delete is the full one a
        user's delete does, and each gets a ``memory_decayed`` security-log entry.
        """
        if not self.decay_cleanup_enabled:
            return 0

        cleaned: list[str] = []
        try:
            cutoff = utcnow() - timedelta(days=self.settings.sleep_time_decay_cleanup_days)
            cursor = await self.db.conn.execute(
                f"""
                SELECT id
                FROM memories
                WHERE user_id = ?
                  AND created_at < ?
                  AND access_count = 0
                  AND expires_at IS NULL
                  AND {MUTABLE_SQL}
                ORDER BY created_at
                LIMIT ?
                """,  # noqa: S608 - constant fragment; values are bound
                (user_id, cutoff.isoformat(), DECAY_CLEANUP_BATCH),
            )
            rows = await cursor.fetchall()

            audit = AuditLogger(self.db)
            for row in rows:
                memory_id = row[0]
                if await self._delete_memory(memory_id, user_id):
                    cleaned.append(memory_id)
                    await audit.log(user_id=user_id, action=AuditAction.MEMORY_DECAYED, resource_id=memory_id)

        except Exception as e:
            log.warning("decay_cleanup_failed", user_id=user_id, error=str(e), deleted=len(cleaned))

        if cleaned:
            log.info("decay_cleanup_deleted", user_id=user_id, count=len(cleaned), memory_ids=cleaned)
        return len(cleaned)

    async def _mutable_ids(self, user_id: str, memory_ids: list[str]) -> set[str]:
        """The ids among ``memory_ids`` that ``user_id`` owns and this pass may change (:data:`MUTABLE_SQL`)."""
        if not memory_ids:
            return set()
        marks = ", ".join("?" for _ in memory_ids)
        cursor = await self.db.conn.execute(
            f"SELECT id FROM memories WHERE user_id = ? AND id IN ({marks}) AND {MUTABLE_SQL}",  # noqa: S608
            (user_id, *memory_ids),
        )
        return {row[0] for row in await cursor.fetchall()}

    async def _merge_memories(
        self,
        user_id: str,
        keep_id: str,
        delete_id: str,
        merged_content: str | None,
    ) -> bool:
        """Merge two of the user's ordinary notes, keeping one and deleting the other.

        Refuses (False, nothing changed) unless the user owns both and both may
        be changed (:data:`MUTABLE_SQL`).
        """
        try:
            async with self.db.transaction():
                if await self._mutable_ids(user_id, [keep_id, delete_id]) != {keep_id, delete_id}:
                    log.warning("sleep_time_merge_refused", keep=keep_id, delete=delete_id, user_id=user_id)
                    return False
                if merged_content:
                    await self.db.conn.execute(
                        "UPDATE memories SET content = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                        (merged_content, utcnow().isoformat(), keep_id, user_id),
                    )
                await self.db.delete_memory(delete_id, user_id=user_id)
            await self.qdrant.delete(delete_id, user_id=user_id)
            return True

        except Exception as e:
            log.error("merge_memories_failed", keep=keep_id, delete=delete_id, error=str(e))
            return False

    async def _merge_entities(self, keep_id: str, delete_id: str, *, reason: str = "") -> bool:
        """
        Merge two entities, keeping one and deleting the other. False if refused or failed.

        CRITICAL: Must update ALL foreign key references before delete:
        1. memory_entities.entity_id
        2. relationships.from_entity_id
        3. relationships.to_entity_id

        Runs as ONE isolated transaction (``db.transaction()``): a failure rolls
        back only this merge, never another request's writes (REL-11).

        Post-merge cleanup is scoped to relationships touching ``keep_id`` and
        preserves temporal history (REL-12): duplicate *currently valid* edges
        are closed (``valid_to`` + ``superseded_by``) rather than deleted, and
        historical (``valid_to IS NOT NULL``) edges are never touched.
        """
        now = utcnow().isoformat()
        try:
            async with self.db.transaction():
                # 0. Both entities must still exist and belong to the same user AND
                # project (TI-H1). Earlier merges in the same pass can delete either
                # one; merging into a deleted entity would orphan the other's links.
                cursor = await self.db.conn.execute(
                    "SELECT COUNT(DISTINCT user_id || char(0) || COALESCE(project_id, '')), COUNT(*)"
                    " FROM entities WHERE id IN (?, ?)",
                    (keep_id, delete_id),
                )
                row = await cursor.fetchone()
                scopes, found = (row[0], row[1]) if row else (0, 0)
                if found != 2 or scopes != 1:
                    log.warning("entity_merge_skipped_scope", keep=keep_id, delete=delete_id, found=found)
                    return False

                # 1. The kept entity takes the deleted one's name and aliases. The
                # column is a JSON array and is written back as one.
                cursor = await self.db.conn.execute(
                    "SELECT id, canonical_name, aliases, attributes FROM entities WHERE id IN (?, ?)",
                    (keep_id, delete_id),
                )
                found_rows = {r[0]: (r[1], r[2], r[3]) for r in await cursor.fetchall()}
                keep_name, keep_aliases, keep_attributes = found_rows[keep_id]
                delete_name, delete_aliases, delete_attributes = found_rows[delete_id]
                merged = parse_entity_aliases(
                    [parse_entity_aliases(keep_aliases), delete_name, parse_entity_aliases(delete_aliases)]
                )
                merged = [a for a in merged if _name_key(a) != _name_key(keep_name)]
                await self.db.conn.execute(
                    "UPDATE entities SET aliases = ? WHERE id = ?",
                    (json.dumps(merged), keep_id),
                )
                if not (_aliases_trusted(keep_aliases, keep_attributes) and _aliases_trusted(delete_aliases, delete_attributes)):
                    await self.db.conn.execute(
                        "UPDATE entities SET attributes = ? WHERE id = ?",
                        (json.dumps({**_json_object(keep_attributes), UNVERIFIED_ALIASES: True}), keep_id),
                    )

                # What is about to move, for the log line below: ids only.
                cursor = await self.db.conn.execute("SELECT memory_id FROM memory_entities WHERE entity_id = ?", (delete_id,))
                memory_ids = [r[0] for r in await cursor.fetchall()]
                cursor = await self.db.conn.execute(
                    "SELECT id FROM relationships WHERE from_entity_id = ? OR to_entity_id = ?", (delete_id, delete_id)
                )
                relationship_ids = [r[0] for r in await cursor.fetchall()]

                # 2. Update memory_entities references (skip links the kept
                # entity already has — (memory_id, entity_id) is the PK)
                await self.db.conn.execute(
                    """
                    UPDATE OR IGNORE memory_entities
                    SET entity_id = ?
                    WHERE entity_id = ?
                    """,
                    (keep_id, delete_id),
                )
                await self.db.conn.execute("DELETE FROM memory_entities WHERE entity_id = ?", (delete_id,))

                # 3/4. Re-point relationships where the deleted entity is source/target
                await self.db.conn.execute(
                    "UPDATE relationships SET from_entity_id = ? WHERE from_entity_id = ?",
                    (keep_id, delete_id),
                )
                await self.db.conn.execute(
                    "UPDATE relationships SET to_entity_id = ? WHERE to_entity_id = ?",
                    (keep_id, delete_id),
                )

                # 5. Close duplicate currently-valid edges created by the merge.
                # Scope: edges touching keep_id only. Keep the most recently
                # valid edge per (from, to, type); the others end now and point
                # at the survivor.
                await self.db.conn.execute(
                    """
                    WITH ranked AS (
                        SELECT id,
                               FIRST_VALUE(id) OVER w AS survivor,
                               ROW_NUMBER() OVER w AS rn
                        FROM relationships
                        WHERE (from_entity_id = ? OR to_entity_id = ?)
                          AND valid_to IS NULL
                        WINDOW w AS (
                            PARTITION BY from_entity_id, to_entity_id, type
                            ORDER BY COALESCE(valid_from, created_at) DESC, created_at DESC, id DESC
                        )
                    )
                    UPDATE relationships
                    SET valid_to = ?,
                        superseded_by = (SELECT survivor FROM ranked WHERE ranked.id = relationships.id)
                    WHERE id IN (SELECT id FROM ranked WHERE rn > 1)
                    """,
                    (keep_id, keep_id, now),
                )

                # 6. Self-referential edges produced by the merge (A->B became
                # A->A) are meaningless; close them instead of deleting history.
                await self.db.conn.execute(
                    """
                    UPDATE relationships
                    SET valid_to = ?
                    WHERE from_entity_id = ? AND to_entity_id = ? AND valid_to IS NULL
                    """,
                    (now, keep_id, keep_id),
                )

                # 7. Now safe to delete the duplicate entity
                await self.db.conn.execute(
                    "DELETE FROM entities WHERE id = ?",
                    (delete_id,),
                )

            log.info(
                "entities_merged",
                keep=keep_id,
                delete=delete_id,
                reason=reason,
                memories=len(memory_ids),
                relationships=len(relationship_ids),
                memory_ids=memory_ids[:MERGE_LOG_IDS],
                relationship_ids=relationship_ids[:MERGE_LOG_IDS],
            )
            return True

        except Exception as e:
            # The transaction already rolled back just this merge.
            log.error(
                "merge_entities_failed",
                keep=keep_id,
                delete=delete_id,
                error=str(e),
                error_type=type(e).__name__,
            )
            return False

    async def _delete_memory(self, memory_id: str, user_id: str) -> bool:
        """Delete one of the user's ordinary notes the way a user's delete does.

        Refuses (False, nothing deleted) unless ``user_id`` owns the row and it
        may be changed (:data:`MUTABLE_SQL`), so a handoff, checkpoint, status
        value, source record or pinned memory is never deleted here. Otherwise
        ``Database.delete_memory`` removes the row with its entity links, the
        relationships pulled from it, its full-text entry and any pickup events
        in one transaction, and then its vector goes.
        """
        try:
            async with self.db.transaction():
                if memory_id not in await self._mutable_ids(user_id, [memory_id]):
                    log.warning("sleep_time_delete_refused", memory_id=memory_id, user_id=user_id)
                    return False
                if not await self.db.delete_memory(memory_id, user_id=user_id):
                    return False
            await self.qdrant.delete(memory_id, user_id=user_id)
            return True

        except Exception as e:
            log.error("delete_memory_failed", memory_id=memory_id, error=str(e))
            return False


# ============================================================================
# Convenience Function
# ============================================================================


async def run_sleep_time_consolidation(
    memory_service: Any,
    settings: Settings,
    user_id: str | None = None,
) -> ConsolidationReport:
    """
    Run sleep-time consolidation.

    Args:
        memory_service: MemoryService instance
        settings: Application settings
        user_id: Optional user to consolidate

    Returns:
        ConsolidationReport with statistics
    """
    worker = SleepTimeWorker(settings=settings, memory_service=memory_service)
    return await worker.run_consolidation(user_id=user_id)
