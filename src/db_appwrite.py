"""Appwrite TablesDB and Storage persistence layer."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any

from appwrite.client import Client
from appwrite.exception import AppwriteException
from appwrite.id import ID
from appwrite.input_file import InputFile
from appwrite.models.row import Row
from appwrite.query import Query
from appwrite.services.storage import Storage
from appwrite.services.tables_db import TablesDB

from src.config import (
    CYCLE_HISTORY_TABLE,
    META_TABLE,
    SESSIONS_TABLE,
    TASKS_TABLE,
    USERS_TABLE,
    Config,
)
from src.ranks import (
    OATHKEEPER_MIN_RP,
    CycleInfo,
    calculate_day_rp,
    calculate_level,
    get_cycle_info,
    get_cycle_rank,
    get_year_rank,
)

logger = logging.getLogger(__name__)


def _row_to_dict(row: Row[Any]) -> dict[str, Any]:
    """Flatten an Appwrite Row into a plain dict including $id and timestamps."""
    data = dict(row.data) if isinstance(row.data, dict) else {}
    data["$id"] = row.id
    data["$createdAt"] = row.createdat
    data["$updatedAt"] = row.updatedat
    return data


def _json_loads_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def _json_loads_dict(raw: Any) -> dict[str, str]:
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


class AppwriteDB:
    """Async-friendly wrapper around Appwrite TablesDB and Storage."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.client = (
            Client()
            .set_endpoint(config.appwrite_endpoint)
            .set_project(config.appwrite_project_id)
            .set_key(config.appwrite_api_key)
        )
        self.tables = TablesDB(self.client)
        self.storage = Storage(self.client)
        self.db_id = config.appwrite_database_id
        self._transition_lock = asyncio.Lock()
        self._table_id_cache: dict[str, str] = {}

    async def _resolve_table_id(self, table_name: str) -> str:
        """Resolve logical table name (e.g. 'users') to its Appwrite Table ID."""
        if table_name in self._table_id_cache:
            return self._table_id_cache[table_name]
        try:
            res = await asyncio.to_thread(
                self.tables.list_tables,
                database_id=self.db_id,
                queries=[Query.limit(100)],
            )
            for t in res.tables:
                self._table_id_cache[t.id] = t.id
                self._table_id_cache[t.name.strip().lower()] = t.id
        except AppwriteException as exc:
            logger.warning("Could not list tables to resolve %r: %s", table_name, exc)
        return self._table_id_cache.get(table_name.lower(), table_name)

    async def _list_all_rows(
        self, table_id: str, queries: list[str] | None = None
    ) -> list[dict[str, Any]]:
        resolved_id = await self._resolve_table_id(table_id)
        base_queries = list(queries or [])
        all_rows: list[dict[str, Any]] = []
        cursor: str | None = None

        while True:
            page_queries = [*base_queries, Query.limit(100)]
            if cursor:
                page_queries.append(Query.cursor_after(cursor))

            res = await asyncio.to_thread(
                self.tables.list_rows,
                database_id=self.db_id,
                table_id=resolved_id,
                queries=page_queries,
            )
            batch = [_row_to_dict(r) for r in res.rows]
            all_rows.extend(batch)
            if len(batch) < 100:
                break
            cursor = batch[-1]["$id"]

        return all_rows

    # ------------------------------------------------------------------
    # Users
    # ------------------------------------------------------------------

    async def get_user(self, user_id: int | str) -> dict[str, Any] | None:
        uid = str(user_id)
        res = await asyncio.to_thread(
            self.tables.list_rows,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            queries=[Query.equal("user_id", uid), Query.limit(1)],
        )
        if not res.rows:
            return None
        return _row_to_dict(res.rows[0])

    async def get_or_create_user(
        self,
        user_id: int | str,
        username: str = "",
        display_name: str = "",
    ) -> dict[str, Any]:
        uid = str(user_id)
        existing = await self.get_user(uid)
        if existing is not None:
            updates: dict[str, Any] = {}
            if username and existing.get("username") != username:
                updates["username"] = username
            if display_name and not existing.get("display_name"):
                updates["display_name"] = display_name
            if updates:
                row = await asyncio.to_thread(
                    self.tables.update_row,
                    database_id=self.db_id,
                    table_id=await self._resolve_table_id(USERS_TABLE),
                    row_id=existing["$id"],
                    data=updates,
                )
                return _row_to_dict(row)
            return existing

        payload = {
            "user_id": uid,
            "username": username or uid,
            "display_name": display_name or username or uid,
            "cycle_rp": 0,
            "year_rp": 0,
            "level": 1,
            "locked_rank": None,
            "tasks_done": 0,
            "tasks_missed": 0,
            "days_logged": 0,
            "clean_sweeps": 0,
            "is_registered": False,
            "oath": None,
            "registered_at": None,
        }
        row = await asyncio.to_thread(
            self.tables.create_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=ID.unique(),
            data=payload,
        )
        return _row_to_dict(row)

    async def complete_registration(
        self,
        user_id: int | str,
        username: str,
        display_name: str,
        oath: str,
        task_titles: list[str],
        now: datetime,
    ) -> dict[str, Any]:
        """Mark user as registered, save oath/display_name, and create initial tasks."""
        user = await self.get_or_create_user(
            user_id, username=username, display_name=display_name
        )
        updated_row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={
                "username": username,
                "display_name": display_name,
                "oath": oath,
                "is_registered": True,
                "registered_at": now.isoformat(),
            },
        )
        existing_tasks = await self.get_user_tasks(user_id)
        existing_titles = {t["title"].strip().lower() for t in existing_tasks}
        for title in task_titles:
            clean = title.strip()
            if clean and clean.lower() not in existing_titles:
                await self.add_task(user_id, clean, now)
                existing_titles.add(clean.lower())
        return _row_to_dict(updated_row)

    async def update_user_oath(
        self, user_id: int | str, new_oath: str
    ) -> dict[str, Any] | None:
        """Update a registered user's Year-Arc Oath / goal text."""
        user = await self.get_user(user_id)
        if user is None:
            return None
        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={"oath": new_oath.strip()[:256]},
        )
        return _row_to_dict(row)

    async def list_all_users(self) -> list[dict[str, Any]]:
        return await self._list_all_rows(USERS_TABLE)

    # ------------------------------------------------------------------
    # Tasks (Daily Non-Negotiables)
    # ------------------------------------------------------------------

    async def get_user_tasks(self, user_id: int | str) -> list[dict[str, Any]]:
        uid = str(user_id)
        return await self._list_all_rows(
            TASKS_TABLE,
            queries=[Query.equal("user_id", uid), Query.order_asc("$createdAt")],
        )

    async def add_task(
        self, user_id: int | str, title: str, now: datetime
    ) -> dict[str, Any]:
        uid = str(user_id)
        row = await asyncio.to_thread(
            self.tables.create_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(TASKS_TABLE),
            row_id=ID.unique(),
            data={
                "user_id": uid,
                "title": title.strip(),
                "created_at": now.isoformat(),
            },
        )
        return _row_to_dict(row)

    async def remove_task(self, user_id: int | str, task_id: str) -> dict[str, Any] | None:
        uid = str(user_id)
        tasks = await self.get_user_tasks(uid)
        target = next((t for t in tasks if t["$id"] == task_id), None)
        if target is None:
            return None
        await asyncio.to_thread(
            self.tables.delete_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(TASKS_TABLE),
            row_id=target["$id"],
        )
        return target

    async def replace_user_tasks(
        self, user_id: int | str, new_titles: list[str], now: datetime
    ) -> list[dict[str, Any]]:
        """Sync a user's daily non-negotiables to match new_titles, preserving unchanged rows."""
        uid = str(user_id)
        existing = await self.get_user_tasks(uid)
        table_id = await self._resolve_table_id(TASKS_TABLE)

        desired_lower = {t.strip().lower() for t in new_titles if t.strip()}
        existing_lower: set[str] = set()

        for row in existing:
            key = row["title"].strip().lower()
            if key not in desired_lower or key in existing_lower:
                await asyncio.to_thread(
                    self.tables.delete_row,
                    database_id=self.db_id,
                    table_id=table_id,
                    row_id=row["$id"],
                )
            else:
                existing_lower.add(key)

        for title in new_titles:
            clean = title.strip()
            if clean and clean.lower() not in existing_lower:
                await self.add_task(uid, clean, now)
                existing_lower.add(clean.lower())

        return await self.get_user_tasks(uid)

    # ------------------------------------------------------------------
    # Daily Sessions
    # ------------------------------------------------------------------

    async def get_session(
        self, user_id: int | str, session_date: str
    ) -> dict[str, Any] | None:
        uid = str(user_id)
        res = await asyncio.to_thread(
            self.tables.list_rows,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(SESSIONS_TABLE),
            queries=[
                Query.equal("user_id", uid),
                Query.equal("session_date", session_date),
                Query.limit(1),
            ],
        )
        if not res.rows:
            return None
        return self._hydrate_session(_row_to_dict(res.rows[0]))

    @staticmethod
    def _hydrate_session(raw: dict[str, Any]) -> dict[str, Any]:
        raw["task_ids_list"] = _json_loads_list(raw.get("task_ids"))
        raw["task_titles_map"] = _json_loads_dict(raw.get("task_titles"))
        raw["completed_ids_list"] = _json_loads_list(raw.get("completed_ids"))
        raw["proof_urls_map"] = _json_loads_dict(raw.get("proof_urls"))
        return raw

    async def create_or_get_session(
        self,
        user_id: int | str,
        session_date: str,
        tasks: list[dict[str, Any]],
        now: datetime,
    ) -> tuple[dict[str, Any], bool]:
        """Return (session, created_new)."""
        existing = await self.get_session(user_id, session_date)
        if existing is not None:
            return existing, False

        task_ids = [t["$id"] for t in tasks]
        task_titles = {t["$id"]: t["title"] for t in tasks}
        row = await asyncio.to_thread(
            self.tables.create_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(SESSIONS_TABLE),
            row_id=ID.unique(),
            data={
                "user_id": str(user_id),
                "session_date": session_date,
                "status": "open",
                "task_ids": json.dumps(task_ids),
                "task_titles": json.dumps(task_titles),
                "completed_ids": json.dumps([]),
                "proof_urls": json.dumps({}),
                "checked_in_at": now.isoformat(),
                "logged_out_at": None,
                "completion_pct": 0.0,
                "earned_rp": 0,
            },
        )
        return self._hydrate_session(_row_to_dict(row)), True

    async def mark_task_done(
        self, session: dict[str, Any], task_id: str, proof_url: str
    ) -> dict[str, Any]:
        completed_ids = list(session["completed_ids_list"])
        if task_id not in completed_ids:
            completed_ids.append(task_id)

        proof_urls = dict(session["proof_urls_map"])
        proof_urls[task_id] = proof_url

        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(SESSIONS_TABLE),
            row_id=session["$id"],
            data={
                "completed_ids": json.dumps(completed_ids),
                "proof_urls": json.dumps(proof_urls),
            },
        )
        return self._hydrate_session(_row_to_dict(row))

    async def close_session_and_update_user(
        self,
        user: dict[str, Any],
        session: dict[str, Any],
        now: datetime,
        cycle_info: CycleInfo,
    ) -> dict[str, Any]:
        """Close today's session, calculate RP/stats, and update the user row."""
        task_ids = session["task_ids_list"]
        completed_set = set(session["completed_ids_list"])
        total_tasks = len(task_ids)
        completed_count = sum(1 for tid in task_ids if tid in completed_set)
        missed_count = max(0, total_tasks - completed_count)

        completion_pct, earned_rp = calculate_day_rp(completed_count, total_tasks)
        is_clean_sweep = total_tasks > 0 and completed_count == total_tasks

        prev_cycle_rp = int(user.get("cycle_rp", 0))
        prev_year_rp = int(user.get("year_rp", 0))
        prev_rank_name = user.get("locked_rank") or get_cycle_rank(prev_cycle_rp).name

        new_year_rp = prev_year_rp + earned_rp
        new_level = calculate_level(new_year_rp)
        new_cycle_rp = prev_cycle_rp + earned_rp
        effective_rank = get_cycle_rank(new_cycle_rp)

        if cycle_info.phase == "FINAL PUSH" and new_cycle_rp >= OATHKEEPER_MIN_RP:
            new_locked_rank = "Oathkeeper"
        else:
            new_locked_rank = None

        ranked_up = effective_rank.name != prev_rank_name

        updated_session_row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(SESSIONS_TABLE),
            row_id=session["$id"],
            data={
                "status": "closed",
                "logged_out_at": now.isoformat(),
                "completion_pct": completion_pct,
                "earned_rp": earned_rp,
            },
        )

        updated_user_row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={
                "cycle_rp": new_cycle_rp,
                "year_rp": new_year_rp,
                "level": new_level,
                "locked_rank": new_locked_rank,
                "tasks_done": int(user.get("tasks_done", 0)) + completed_count,
                "tasks_missed": int(user.get("tasks_missed", 0)) + missed_count,
                "days_logged": int(user.get("days_logged", 0)) + 1,
                "clean_sweeps": int(user.get("clean_sweeps", 0)) + (1 if is_clean_sweep else 0),
            },
        )

        return {
            "session": self._hydrate_session(_row_to_dict(updated_session_row)),
            "user": _row_to_dict(updated_user_row),
            "completed_count": completed_count,
            "missed_count": missed_count,
            "total_tasks": total_tasks,
            "completion_pct": completion_pct,
            "earned_rp": earned_rp,
            "is_clean_sweep": is_clean_sweep,
            "effective_rank": effective_rank,
            "prev_rank_name": prev_rank_name,
            "ranked_up": ranked_up,
        }

    # ------------------------------------------------------------------
    # Proof Storage Upload
    # ------------------------------------------------------------------

    async def upload_proof_image(
        self, image_bytes: bytes, filename: str, mime_type: str
    ) -> str | None:
        """Upload proof image to Appwrite Storage if bucket is configured."""
        bucket_id = self.config.appwrite_proofs_bucket_id
        if not bucket_id:
            return None

        try:
            input_file = InputFile.from_bytes(
                image_bytes, filename=filename, mime_type=mime_type
            )
            uploaded = await asyncio.to_thread(
                self.storage.create_file,
                bucket_id=bucket_id,
                file_id=ID.unique(),
                file=input_file,
            )
            endpoint = self.config.appwrite_endpoint.rstrip("/")
            project = self.config.appwrite_project_id
            return f"{endpoint}/storage/buckets/{bucket_id}/files/{uploaded.id}/view?project={project}"
        except AppwriteException as exc:
            logger.warning("Appwrite Storage upload failed: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Cycle History & Transitions
    # ------------------------------------------------------------------

    async def get_user_history(self, user_id: int | str) -> list[dict[str, Any]]:
        uid = str(user_id)
        return await self._list_all_rows(
            CYCLE_HISTORY_TABLE,
            queries=[Query.equal("user_id", uid), Query.order_desc("year"), Query.order_desc("cycle_number")],
        )

    async def get_last_monday_reminder_date(self) -> str | None:
        """Return the YYYY-MM-DD date string of the last sent Monday reminder, if any."""
        meta_id = "last_monday_reminder"
        try:
            res = await asyncio.to_thread(
                self.tables.get_row,
                database_id=self.db_id,
                table_id=await self._resolve_table_id(META_TABLE),
                row_id=meta_id,
            )
            row = _row_to_dict(res)
            val = row.get("current_phase")
            return str(val) if val else None
        except AppwriteException as exc:
            if getattr(exc, "code", None) == 404:
                return None
            raise

    async def set_last_monday_reminder_date(
        self, date_str: str, now: datetime
    ) -> None:
        """Record the YYYY-MM-DD date string of the Monday reminder in meta."""
        meta_id = "last_monday_reminder"
        table_id = await self._resolve_table_id(META_TABLE)
        info = get_cycle_info(now)
        payload = {
            "key": meta_id,
            "current_year": info.year,
            "current_cycle": info.cycle_number,
            "current_phase": date_str,
            "updated_at": now.isoformat(),
        }
        try:
            await asyncio.to_thread(
                self.tables.update_row,
                database_id=self.db_id,
                table_id=table_id,
                row_id=meta_id,
                data=payload,
            )
        except AppwriteException as exc:
            if getattr(exc, "code", None) == 404:
                await asyncio.to_thread(
                    self.tables.create_row,
                    database_id=self.db_id,
                    table_id=table_id,
                    row_id=meta_id,
                    data=payload,
                )
            else:
                raise

    async def sync_cycle_state(self, now: datetime) -> dict[str, Any] | None:
        """Check meta table and run HOLD locking, cycle archive, or year archive if needed."""
        async with self._transition_lock:
            info = get_cycle_info(now)
            meta_id = "active_state"
            meta_row: dict[str, Any] | None = None

            try:
                res = await asyncio.to_thread(
                    self.tables.get_row,
                    database_id=self.db_id,
                    table_id=await self._resolve_table_id(META_TABLE),
                    row_id=meta_id,
                )
                meta_row = _row_to_dict(res)
            except AppwriteException as exc:
                if getattr(exc, "code", None) != 404:
                    raise

            if meta_row is None:
                await asyncio.to_thread(
                    self.tables.create_row,
                    database_id=self.db_id,
                    table_id=await self._resolve_table_id(META_TABLE),
                    row_id=meta_id,
                    data={
                        "key": meta_id,
                        "current_year": info.year,
                        "current_cycle": info.cycle_number,
                        "current_phase": info.phase,
                        "updated_at": now.isoformat(),
                    },
                )
                return None

            prev_year = int(meta_row.get("current_year", info.year))
            prev_cycle = int(meta_row.get("current_cycle", info.cycle_number))
            prev_phase = str(meta_row.get("current_phase", info.phase))

            if (prev_year, prev_cycle, prev_phase) == (
                info.year,
                info.cycle_number,
                info.phase,
            ):
                return None

            users = await self.list_all_users()

            # Case 1: Same cycle transitioning between CLIMB (~105 days) and FINAL PUSH (final ~15 days)
            if prev_year == info.year and prev_cycle == info.cycle_number:
                if info.phase == "FINAL PUSH":
                    locked_count = 0
                    for user in users:
                        c_rp = int(user.get("cycle_rp", 0))
                        if c_rp >= OATHKEEPER_MIN_RP and user.get("locked_rank") != "Oathkeeper":
                            await asyncio.to_thread(
                                self.tables.update_row,
                                database_id=self.db_id,
                                table_id=await self._resolve_table_id(USERS_TABLE),
                                row_id=user["$id"],
                                data={"locked_rank": "Oathkeeper"},
                            )
                            locked_count += 1

                    await asyncio.to_thread(
                        self.tables.update_row,
                        database_id=self.db_id,
                        table_id=await self._resolve_table_id(META_TABLE),
                        row_id=meta_id,
                        data={
                            "current_phase": info.phase,
                            "updated_at": now.isoformat(),
                        },
                    )
                    return {
                        "type": "enter_final_push",
                        "cycle_info": info,
                        "oathkeepers_locked": locked_count,
                    }

                # Returning to active CLIMB (e.g. migrating from old Month-4 HOLD): clear stale locks
                for user in users:
                    if user.get("locked_rank"):
                        await asyncio.to_thread(
                            self.tables.update_row,
                            database_id=self.db_id,
                            table_id=await self._resolve_table_id(USERS_TABLE),
                            row_id=user["$id"],
                            data={"locked_rank": None},
                        )

                await asyncio.to_thread(
                    self.tables.update_row,
                    database_id=self.db_id,
                    table_id=await self._resolve_table_id(META_TABLE),
                    row_id=meta_id,
                    data={
                        "current_phase": info.phase,
                        "updated_at": now.isoformat(),
                    },
                )
                return None

            # Case 2: New 4-month cycle (and possibly new calendar year)
            prev_cycle_key = f"{prev_year}-C{prev_cycle}"
            is_new_year = info.year > prev_year

            for user in users:
                cycle_rp = int(user.get("cycle_rp", 0))
                final_rank = user.get("locked_rank") or get_cycle_rank(cycle_rp).name

                await asyncio.to_thread(
                    self.tables.create_row,
                    database_id=self.db_id,
                    table_id=await self._resolve_table_id(CYCLE_HISTORY_TABLE),
                    row_id=ID.unique(),
                    data={
                        "user_id": user["user_id"],
                        "year": prev_year,
                        "cycle_number": prev_cycle,
                        "cycle_key": prev_cycle_key,
                        "cycle_rp": cycle_rp,
                        "final_rank": final_rank,
                        "record_type": "cycle",
                        "archived_at": now.isoformat(),
                    },
                )

                reset_data: dict[str, Any] = {
                    "cycle_rp": 0,
                    "locked_rank": None,
                }

                if is_new_year:
                    year_rp = int(user.get("year_rp", 0))
                    year_rank = get_year_rank(year_rp).name
                    await asyncio.to_thread(
                        self.tables.create_row,
                        database_id=self.db_id,
                        table_id=await self._resolve_table_id(CYCLE_HISTORY_TABLE),
                        row_id=ID.unique(),
                        data={
                            "user_id": user["user_id"],
                            "year": prev_year,
                            "cycle_number": 0,
                            "cycle_key": f"{prev_year}-YEAR",
                            "cycle_rp": year_rp,
                            "final_rank": year_rank,
                            "record_type": "year",
                            "archived_at": now.isoformat(),
                        },
                    )
                    reset_data["year_rp"] = 0
                    reset_data["level"] = 1

                await asyncio.to_thread(
                    self.tables.update_row,
                    database_id=self.db_id,
                    table_id=await self._resolve_table_id(USERS_TABLE),
                    row_id=user["$id"],
                    data=reset_data,
                )

            await asyncio.to_thread(
                self.tables.update_row,
                database_id=self.db_id,
                table_id=await self._resolve_table_id(META_TABLE),
                row_id=meta_id,
                data={
                    "current_year": info.year,
                    "current_cycle": info.cycle_number,
                    "current_phase": info.phase,
                    "updated_at": now.isoformat(),
                },
            )
            return {
                "type": "new_year" if is_new_year else "new_cycle",
                "prev_year": prev_year,
                "prev_cycle": prev_cycle,
                "cycle_info": info,
                "archived_users": len(users),
            }
