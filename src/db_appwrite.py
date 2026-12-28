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
    MONTHLY_FREE_DAYS,
    SESSIONS_TABLE,
    TASKS_TABLE,
    USERS_TABLE,
    Config,
)
from src.ranks import (
    OATHKEEPER_MIN_RP,
    CycleInfo,
    calculate_day_rp,
    calculate_day_rp_breakdown,
    calculate_level,
    get_cycle_info,
    get_cycle_rank,
    get_year_rank,
)


def get_user_level_rp(user: dict[str, Any]) -> int:
    """Return lifetime level_rp, falling back to year_rp for legacy rows."""
    raw = user.get("level_rp")
    if raw is None:
        return max(0, int(user.get("year_rp") or 0))
    return max(0, int(raw))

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


def _json_loads_dict_any(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
        return dict(parsed) if isinstance(parsed, dict) else {}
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
            "level_rp": 0,
            "level": 1,
            "locked_rank": None,
            "tasks_done": 0,
            "tasks_missed": 0,
            "days_logged": 0,
            "clean_sweeps": 0,
            "is_registered": False,
            "oath": None,
            "registered_at": None,
            "free_days_balance": 0,
            "free_days_used_month": 0,
            "free_days_used_cycle": 0,
            "free_days_rolled_over": 0,
            "free_days_cycle_key": None,
            "last_free_day_grant_month": None,
        }
        row = await asyncio.to_thread(
            self.tables.create_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=ID.unique(),
            data=payload,
        )
        return _row_to_dict(row)


    async def set_last_task_edit_at(
        self, user_id: int | str, now: datetime
    ) -> dict[str, Any] | None:
        """Record the timestamp of the user's most recent task list edit."""
        user = await self.get_user(user_id)
        if user is None:
            return None
        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={"last_task_edit_at": now.isoformat()},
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
        """Mark user as registered, save oath/display_name, grant starting Free Days, and create initial tasks."""
        user = await self.get_or_create_user(
            user_id, username=username, display_name=display_name
        )
        info = get_cycle_info(now)
        current_month = now.strftime("%Y-%m")
        starting_balance = int(user.get("free_days_balance") or 0)
        if not user.get("last_free_day_grant_month"):
            starting_balance += MONTHLY_FREE_DAYS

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
                "free_days_balance": starting_balance,
                "free_days_used_month": int(user.get("free_days_used_month") or 0),
                "free_days_used_cycle": int(user.get("free_days_used_cycle") or 0),
                "free_days_rolled_over": int(user.get("free_days_rolled_over") or 0),
                "free_days_cycle_key": info.cycle_key,
                "last_free_day_grant_month": current_month,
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


    async def set_last_task_edit_at(
        self, user_id: int | str, now: datetime
    ) -> dict[str, Any] | None:
        """Record the timestamp of the user's most recent task list edit."""
        user = await self.get_user(user_id)
        if user is None:
            return None
        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={"last_task_edit_at": now.isoformat()},
        )
        return _row_to_dict(row)

    async def update_user_vision_board(
        self,
        user_id: int | str,
        channel_id: int | str,
        message_id: int | str,
        url: str,
        caption: str | None,
        now: datetime,
    ) -> dict[str, Any] | None:
        """Save or replace a registered user's Vision Board metadata."""
        user = await self.get_user(user_id)
        if user is None:
            return None
        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={
                "vision_board_channel_id": str(channel_id),
                "vision_board_message_id": str(message_id),
                "vision_board_url": url,
                "vision_board_caption": caption.strip()[:256] if caption and caption.strip() else None,
                "vision_board_updated_at": now.isoformat(),
            },
        )
        return _row_to_dict(row)

    async def set_last_task_edit_at(
        self, user_id: int | str, now: datetime
    ) -> dict[str, Any] | None:
        """Record the timestamp of the user's most recent task list edit."""
        user = await self.get_user(user_id)
        if user is None:
            return None
        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={"last_task_edit_at": now.isoformat()},
        )
        return _row_to_dict(row)

    async def ensure_monthly_free_days(
        self, user: dict[str, Any], now: datetime
    ) -> dict[str, Any]:
        """Grant 2 Free Day credits per new calendar month, rolling over unused credits."""
        if not user.get("is_registered", False):
            return user

        info = get_cycle_info(now)
        current_month = now.strftime("%Y-%m")
        last_month = user.get("last_free_day_grant_month")
        balance = int(user.get("free_days_balance") or 0)
        used_month = int(user.get("free_days_used_month") or 0)
        used_cycle = int(user.get("free_days_used_cycle") or 0)
        rolled_over = int(user.get("free_days_rolled_over") or 0)
        cycle_key = user.get("free_days_cycle_key")

        updates: dict[str, Any] = {}
        if not last_month:
            # First grant for legacy registered user
            updates = {
                "free_days_balance": balance + MONTHLY_FREE_DAYS,
                "free_days_used_month": 0,
                "free_days_used_cycle": used_cycle if cycle_key == info.cycle_key else 0,
                "free_days_rolled_over": rolled_over,
                "free_days_cycle_key": info.cycle_key,
                "last_free_day_grant_month": current_month,
            }
        elif last_month != current_month:
            try:
                ly, lm = map(int, str(last_month).split("-"))
                months_elapsed = max(1, (now.year - ly) * 12 + (now.month - lm))
            except ValueError:
                months_elapsed = 1

            updates = {
                "free_days_rolled_over": rolled_over + balance,
                "free_days_balance": balance + (MONTHLY_FREE_DAYS * months_elapsed),
                "free_days_used_month": 0,
                "free_days_cycle_key": info.cycle_key,
                "last_free_day_grant_month": current_month,
            }
            if cycle_key != info.cycle_key:
                updates["free_days_used_cycle"] = 0
        elif cycle_key != info.cycle_key:
            updates = {
                "free_days_used_cycle": 0,
                "free_days_cycle_key": info.cycle_key,
            }

        if not updates:
            return user

        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data=updates,
        )
        return _row_to_dict(row)


    async def set_last_task_edit_at(
        self, user_id: int | str, now: datetime
    ) -> dict[str, Any] | None:
        """Record the timestamp of the user's most recent task list edit."""
        user = await self.get_user(user_id)
        if user is None:
            return None
        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={"last_task_edit_at": now.isoformat()},
        )
        return _row_to_dict(row)

    async def admin_adjust_user(
        self,
        user_id: int | str,
        cycle_rp_delta: int = 0,
        year_rp_delta: int = 0,
        free_days_delta: int = 0,
    ) -> dict[str, Any] | None:
        """Apply manual admin delta adjustments to cycle_rp, year_rp, and/or free_days_balance."""
        user = await self.get_user(user_id)
        if user is None:
            return None

        new_cycle_rp = max(0, int(user.get("cycle_rp") or 0) + cycle_rp_delta)
        new_year_rp = max(0, int(user.get("year_rp") or 0) + year_rp_delta)
        level_rp = get_user_level_rp(user)
        new_level = calculate_level(level_rp)
        new_free_days = max(0, int(user.get("free_days_balance") or 0) + free_days_delta)

        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={
                "cycle_rp": new_cycle_rp,
                "year_rp": new_year_rp,
                "level_rp": level_rp,
                "level": new_level,
                "free_days_balance": new_free_days,
            },
        )
        return _row_to_dict(row)


    async def set_last_task_edit_at(
        self, user_id: int | str, now: datetime
    ) -> dict[str, Any] | None:
        """Record the timestamp of the user's most recent task list edit."""
        user = await self.get_user(user_id)
        if user is None:
            return None
        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={"last_task_edit_at": now.isoformat()},
        )
        return _row_to_dict(row)

    async def list_all_users(self) -> list[dict[str, Any]]:
        return await self._list_all_rows(USERS_TABLE)

    async def find_user_for_admin_removal(self, identifier: str) -> dict[str, Any] | None:
        """Look up a single user document by exact Appwrite $id first, then by Discord user_id."""
        ident = str(identifier).strip()
        if not ident:
            return None
        users_table_id = await self._resolve_table_id(USERS_TABLE)
        try:
            row = await asyncio.to_thread(
                self.tables.get_row,
                database_id=self.db_id,
                table_id=users_table_id,
                row_id=ident,
            )
            return _row_to_dict(row)
        except AppwriteException as exc:
            if exc.code != 404:
                raise

        res = await asyncio.to_thread(
            self.tables.list_rows,
            database_id=self.db_id,
            table_id=users_table_id,
            queries=[Query.equal("user_id", ident), Query.limit(1)],
        )
        if not res.rows:
            return None
        return _row_to_dict(res.rows[0])

    async def preview_or_remove_user(
        self,
        user_doc: dict[str, Any],
        delete_related: bool = True,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Dry-run preview or permanently delete a single user document and optional related rows."""
        doc_id = str(user_doc["$id"])
        uid = str(user_doc.get("user_id") or "").strip()

        tasks_rows: list[dict[str, Any]] = []
        sessions_rows: list[dict[str, Any]] = []
        history_rows: list[dict[str, Any]] = []
        shared_user_id_exists = False

        if delete_related and uid:
            same_uid_users = await self._list_all_rows(
                USERS_TABLE, [Query.equal("user_id", uid)]
            )
            shared_user_id_exists = any(
                str(r.get("$id")) != doc_id for r in same_uid_users
            )
            tasks_rows = await self._list_all_rows(
                TASKS_TABLE, [Query.equal("user_id", uid)]
            )
            sessions_rows = await self._list_all_rows(
                SESSIONS_TABLE, [Query.equal("user_id", uid)]
            )
            history_rows = await self._list_all_rows(
                CYCLE_HISTORY_TABLE, [Query.equal("user_id", uid)]
            )

        summary = {
            "doc_id": doc_id,
            "user_id": uid,
            "display_name": user_doc.get("display_name") or user_doc.get("username") or uid,
            "cycle_rp": int(user_doc.get("cycle_rp") or 0),
            "level": int(user_doc.get("level") or 1),
            "tasks_count": len(tasks_rows),
            "sessions_count": len(sessions_rows),
            "history_count": len(history_rows),
            "shared_user_id_exists": shared_user_id_exists,
            "deleted": False,
        }

        if not confirm:
            return summary

        if delete_related and uid and not shared_user_id_exists:
            for table_name, rows in (
                (TASKS_TABLE, tasks_rows),
                (SESSIONS_TABLE, sessions_rows),
                (CYCLE_HISTORY_TABLE, history_rows),
            ):
                if not rows:
                    continue
                resolved_tid = await self._resolve_table_id(table_name)
                for row in rows:
                    await asyncio.to_thread(
                        self.tables.delete_row,
                        database_id=self.db_id,
                        table_id=resolved_tid,
                        row_id=row["$id"],
                    )

        await asyncio.to_thread(
            self.tables.delete_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=doc_id,
        )
        summary["deleted"] = True
        return summary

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

    async def update_task_title(
        self, task_row_id: str, new_title: str
    ) -> dict[str, Any]:
        """Update an existing task row's title."""
        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(TASKS_TABLE),
            row_id=task_row_id,
            data={"title": new_title.strip()[:100]},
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
        """Sync a user's daily non-negotiables to match new_titles in order, preserving unchanged rows."""
        uid = str(user_id)
        existing = await self.get_user_tasks(uid)
        table_id = await self._resolve_table_id(TASKS_TABLE)

        existing_by_key: dict[str, dict[str, Any]] = {}
        for row in existing:
            key = row["title"].strip().lower()
            if key not in existing_by_key:
                existing_by_key[key] = row
            else:
                await asyncio.to_thread(
                    self.tables.delete_row,
                    database_id=self.db_id,
                    table_id=table_id,
                    row_id=row["$id"],
                )

        desired_keys: set[str] = set()
        clean_desired: list[str] = []
        for title in new_titles:
            clean = title.strip()
            key = clean.lower()
            if clean and key not in desired_keys:
                desired_keys.add(key)
                clean_desired.append(clean)

        for key, row in existing_by_key.items():
            if key not in desired_keys:
                await asyncio.to_thread(
                    self.tables.delete_row,
                    database_id=self.db_id,
                    table_id=table_id,
                    row_id=row["$id"],
                )

        ordered_tasks: list[dict[str, Any]] = []
        for clean in clean_desired:
            key = clean.lower()
            if key in existing_by_key:
                ordered_tasks.append(existing_by_key[key])
            else:
                created = await self.add_task(uid, clean, now)
                ordered_tasks.append(created)

        return ordered_tasks

    async def sync_open_session_tasks(
        self,
        user_id: int | str,
        session_date: str,
        updated_tasks: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Live-sync an open session for session_date with updated_tasks, preserving valid completions."""
        session = await self.get_session(user_id, session_date)
        if session is None or session.get("status") != "open":
            return None

        old_completed_ids = set(session["completed_ids_list"])
        old_titles_map = session["task_titles_map"]
        old_proofs_map = session["proof_urls_map"]

        completed_by_norm_title: dict[str, str] = {}
        for tid in old_completed_ids:
            norm = old_titles_map.get(tid, "").strip().lower()
            if norm and norm not in completed_by_norm_title:
                completed_by_norm_title[norm] = old_proofs_map.get(tid, "")

        new_task_ids: list[str] = []
        new_task_titles: dict[str, str] = {}
        new_completed_ids: list[str] = []
        new_proof_urls: dict[str, str] = {}

        for t in updated_tasks:
            tid = t["$id"]
            title = t["title"].strip()
            norm = title.lower()
            new_task_ids.append(tid)
            new_task_titles[tid] = title

            if tid in old_completed_ids:
                new_completed_ids.append(tid)
                if tid in old_proofs_map:
                    new_proof_urls[tid] = old_proofs_map[tid]
                elif norm in completed_by_norm_title:
                    new_proof_urls[tid] = completed_by_norm_title[norm]
            elif norm in completed_by_norm_title:
                new_completed_ids.append(tid)
                new_proof_urls[tid] = completed_by_norm_title[norm]

        # Clamp to updated task list length
        new_completed_ids = new_completed_ids[: len(new_task_ids)]

        row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(SESSIONS_TABLE),
            row_id=session["$id"],
            data={
                "task_ids": json.dumps(new_task_ids),
                "task_titles": json.dumps(new_task_titles),
                "completed_ids": json.dumps(new_completed_ids),
                "proof_urls": json.dumps(new_proof_urls),
            },
        )
        return self._hydrate_session(_row_to_dict(row))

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

    async def get_open_sessions_for_date(self, session_date: str) -> list[dict[str, Any]]:
        """Return all open day_sessions for a given YYYY-MM-DD date."""
        rows = await self._list_all_rows(
            SESSIONS_TABLE,
            queries=[
                Query.equal("session_date", session_date),
                Query.equal("status", "open"),
            ],
        )
        return [self._hydrate_session(r) for r in rows]

    @staticmethod
    def _hydrate_session(raw: dict[str, Any]) -> dict[str, Any]:
        raw["task_ids_list"] = _json_loads_list(raw.get("task_ids"))
        raw["task_titles_map"] = _json_loads_dict(raw.get("task_titles"))
        raw["completed_ids_list"] = _json_loads_list(raw.get("completed_ids"))
        raw["proof_urls_map"] = _json_loads_dict(raw.get("proof_urls"))
        raw["is_free_day"] = bool(raw.get("is_free_day", False))
        raw["last_logout_snapshot_map"] = _json_loads_dict_any(raw.get("last_logout_snapshot"))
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
                "is_free_day": False,
                "last_logout_snapshot": None,
            },
        )
        return self._hydrate_session(_row_to_dict(row)), True

    async def activate_free_day(
        self,
        user: dict[str, Any],
        session_date: str,
        tasks: list[dict[str, Any]],
        now: datetime,
    ) -> dict[str, Any]:
        """Activate Free Day on today's IST session and deduct 1 Free Day credit."""
        user = await self.ensure_monthly_free_days(user, now)
        balance = int(user.get("free_days_balance") or 0)
        if balance < 1:
            raise ValueError("You have 0 Free Day credits available.")

        session, _ = await self.create_or_get_session(
            user["user_id"], session_date, tasks, now
        )
        if session.get("status") == "closed":
            raise ValueError(f"Today's session ({session_date}) is already closed via /logout.")
        if session.get("is_free_day"):
            raise ValueError("Today is already active as a Free Day.")

        updated_session_row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(SESSIONS_TABLE),
            row_id=session["$id"],
            data={"is_free_day": True},
        )
        updated_user_row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={
                "free_days_balance": balance - 1,
                "free_days_used_month": int(user.get("free_days_used_month") or 0) + 1,
                "free_days_used_cycle": int(user.get("free_days_used_cycle") or 0) + 1,
            },
        )
        return {
            "session": self._hydrate_session(_row_to_dict(updated_session_row)),
            "user": _row_to_dict(updated_user_row),
        }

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

    async def unmark_task_done(
        self, session: dict[str, Any], task_id: str
    ) -> dict[str, Any]:
        """Unmark a completed task in today's open session and remove its proof URL."""
        completed_ids = [tid for tid in session["completed_ids_list"] if tid != task_id]
        proof_urls = dict(session["proof_urls_map"])
        proof_urls.pop(task_id, None)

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
        """Close today's session, calculate RP/stats, save rollback snapshot, and update the user row."""
        if session.get("status") == "closed":
            raise ValueError("Session is already closed.")

        task_ids = session["task_ids_list"]
        completed_set = set(session["completed_ids_list"])
        total_tasks = len(task_ids)
        completed_count = sum(1 for tid in task_ids if tid in completed_set)
        missed_count = max(0, total_tasks - completed_count)
        is_free_day = bool(session.get("is_free_day", False))

        completion_pct, earned_rp, missed_penalty, net_rp = calculate_day_rp_breakdown(
            completed_count, total_tasks, is_free_day=is_free_day
        )
        is_clean_sweep = total_tasks > 0 and completed_count == total_tasks

        prev_cycle_rp = int(user.get("cycle_rp", 0))
        prev_year_rp = int(user.get("year_rp", 0))
        prev_level_rp = get_user_level_rp(user)
        prev_level = calculate_level(prev_level_rp)
        prev_tasks_done = int(user.get("tasks_done", 0))
        prev_tasks_missed = int(user.get("tasks_missed", 0))
        prev_days_logged = int(user.get("days_logged", 0))
        prev_clean_sweeps = int(user.get("clean_sweeps", 0))
        prev_rank_name = user.get("locked_rank") or get_cycle_rank(prev_cycle_rp).name

        new_level_rp = prev_level_rp + earned_rp
        new_level = calculate_level(new_level_rp)
        new_year_rp = max(0, prev_year_rp + net_rp)
        new_cycle_rp = max(0, prev_cycle_rp + net_rp)
        effective_rank = get_cycle_rank(new_cycle_rp)
        new_locked_rank = None

        ranked_up = effective_rank.name != prev_rank_name

        snapshot = {
            "prev_cycle_rp": prev_cycle_rp,
            "prev_year_rp": prev_year_rp,
            "prev_level_rp": prev_level_rp,
            "prev_level": prev_level,
            "prev_tasks_done": prev_tasks_done,
            "prev_tasks_missed": prev_tasks_missed,
            "prev_days_logged": prev_days_logged,
            "prev_clean_sweeps": prev_clean_sweeps,
            "earned_rp": earned_rp,
            "missed_penalty": missed_penalty,
            "net_rp": net_rp,
            "level_rp_delta": earned_rp,
            "cycle_rp_delta": new_cycle_rp - prev_cycle_rp,
            "full_year_rp_delta": new_year_rp - prev_year_rp,
            "level_delta": new_level - prev_level,
            "completed_count": completed_count,
            "missed_count": missed_count,
            "is_clean_sweep": is_clean_sweep,
        }

        updated_session_row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(SESSIONS_TABLE),
            row_id=session["$id"],
            data={
                "status": "closed",
                "logged_out_at": now.isoformat(),
                "completion_pct": completion_pct,
                "earned_rp": net_rp,
                "last_logout_snapshot": json.dumps(snapshot),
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
                "level_rp": new_level_rp,
                "level": new_level,
                "locked_rank": new_locked_rank,
                "tasks_done": prev_tasks_done + completed_count,
                "tasks_missed": prev_tasks_missed + missed_count,
                "days_logged": prev_days_logged + 1,
                "clean_sweeps": prev_clean_sweeps + (1 if is_clean_sweep else 0),
            },
        )

        return {
            "session": self._hydrate_session(_row_to_dict(updated_session_row)),
            "user": _row_to_dict(updated_user_row),
            "completed_count": completed_count,
            "missed_count": missed_count,
            "total_tasks": total_tasks,
            "completion_pct": completion_pct,
            "earned_rp": net_rp,
            "gross_earned_rp": earned_rp,
            "missed_penalty": missed_penalty,
            "net_rp": net_rp,
            "is_clean_sweep": is_clean_sweep,
            "is_free_day": is_free_day,
            "effective_rank": effective_rank,
            "prev_rank_name": prev_rank_name,
            "ranked_up": ranked_up,
        }

    async def reopen_session_and_rollback(
        self, user: dict[str, Any], session: dict[str, Any]
    ) -> dict[str, Any]:
        """Reopen today's closed session via /unlogout and roll back its RP, Rank, Level, and stats."""
        if session.get("status") != "closed":
            raise ValueError("Today's session is not closed.")

        snap = session.get("last_logout_snapshot_map") or {}
        if not snap:
            raise ValueError("No logout snapshot found for today's session; cannot safely roll back.")

        cycle_delta = int(snap.get("cycle_rp_delta", 0))
        year_delta = int(snap.get("full_year_rp_delta", 0))
        level_delta = int(snap.get("level_rp_delta", snap.get("earned_rp", 0)))
        done_delta = int(snap.get("completed_count", 0))
        missed_delta = int(snap.get("missed_count", 0))
        sweep_delta = 1 if snap.get("is_clean_sweep") else 0

        rolled_cycle_rp = max(0, int(user.get("cycle_rp", 0)) - cycle_delta)
        rolled_year_rp = max(0, int(user.get("year_rp", 0)) - year_delta)
        rolled_level_rp = max(0, get_user_level_rp(user) - level_delta)
        rolled_level = calculate_level(rolled_level_rp)

        updated_user_row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(USERS_TABLE),
            row_id=user["$id"],
            data={
                "cycle_rp": rolled_cycle_rp,
                "year_rp": rolled_year_rp,
                "level_rp": rolled_level_rp,
                "level": rolled_level,
                "tasks_done": max(0, int(user.get("tasks_done", 0)) - done_delta),
                "tasks_missed": max(0, int(user.get("tasks_missed", 0)) - missed_delta),
                "days_logged": max(0, int(user.get("days_logged", 0)) - 1),
                "clean_sweeps": max(0, int(user.get("clean_sweeps", 0)) - sweep_delta),
            },
        )

        updated_session_row = await asyncio.to_thread(
            self.tables.update_row,
            database_id=self.db_id,
            table_id=await self._resolve_table_id(SESSIONS_TABLE),
            row_id=session["$id"],
            data={
                "status": "open",
                "logged_out_at": None,
                "completion_pct": 0.0,
                "earned_rp": 0,
                "last_logout_snapshot": None,
            },
        )

        return {
            "user": _row_to_dict(updated_user_row),
            "session": self._hydrate_session(_row_to_dict(updated_session_row)),
            "cycle_rp_delta": cycle_delta,
            "full_year_rp_delta": year_delta,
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

            # Case 1: Same cycle (ensure phase is Active and clear any stale locked_rank)
            if prev_year == info.year and prev_cycle == info.cycle_number:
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
                    # level & level_rp NEVER reset at year-end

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
