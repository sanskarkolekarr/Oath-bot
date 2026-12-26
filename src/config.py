"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

MIN_DAILY_TASKS = 5
MONTHLY_FREE_DAYS = 2
ADMIN_USER_ID = 1352655456622870528
DEFAULT_VISION_BOARD_CHANNEL_ID = 1586312545298423808

USERS_TABLE = "users"
TASKS_TABLE = "tasks"
SESSIONS_TABLE = "day_sessions"
CYCLE_HISTORY_TABLE = "cycle_history"
META_TABLE = "meta"


def _parse_int_env(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


@dataclass(frozen=True)
class Config:
    discord_bot_token: str
    timezone_name: str
    timezone: ZoneInfo
    appwrite_endpoint: str
    appwrite_project_id: str
    appwrite_api_key: str
    appwrite_database_id: str
    appwrite_proofs_bucket_id: str
    summary_channel_id: int
    proof_channel_id: int
    leaderboard_channel_id: int
    announcement_channel_id: int
    commands_channel_id: int
    vision_board_channel_id: int
    oath_role_id: int
    oath_role_name: str
    guide_doc_url: str

    @classmethod
    def from_env(cls) -> "Config":
        tz_name = os.getenv("TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"
        return cls(
            discord_bot_token=os.getenv("DISCORD_BOT_TOKEN", "").strip(),
            timezone_name=tz_name,
            timezone=ZoneInfo(tz_name),
            appwrite_endpoint=os.getenv("APPWRITE_ENDPOINT", "https://cloud.appwrite.io/v1").strip(),
            appwrite_project_id=os.getenv("APPWRITE_PROJECT_ID", "").strip(),
            appwrite_api_key=os.getenv("APPWRITE_API_KEY", "").strip(),
            appwrite_database_id=os.getenv("APPWRITE_DATABASE_ID", "year_arc_db").strip() or "year_arc_db",
            appwrite_proofs_bucket_id=os.getenv("APPWRITE_PROOFS_BUCKET_ID", "").strip(),
            summary_channel_id=_parse_int_env("SUMMARY_CHANNEL_ID", 0),
            proof_channel_id=_parse_int_env("PROOF_CHANNEL_ID", 0),
            leaderboard_channel_id=_parse_int_env("LEADERBOARD_CHANNEL_ID", 0),
            announcement_channel_id=_parse_int_env("ANNOUNCEMENT_CHANNEL_ID", 0),
            commands_channel_id=_parse_int_env("COMMANDS_CHANNEL_ID", 0),
            vision_board_channel_id=_parse_int_env(
                "VISION_BOARD_CHANNEL_ID", DEFAULT_VISION_BOARD_CHANNEL_ID
            ),
            oath_role_id=_parse_int_env("OATH_ROLE_ID", 0),
            oath_role_name=os.getenv("OATH_ROLE_NAME", "Oath Member").strip() or "Oath Member",
            guide_doc_url=os.getenv("GUIDE_DOC_URL", "").strip(),
        )

    def validate(self) -> None:
        missing = []
        if not self.discord_bot_token:
            missing.append("DISCORD_BOT_TOKEN")
        if not self.appwrite_project_id:
            missing.append("APPWRITE_PROJECT_ID")
        if not self.appwrite_api_key:
            missing.append("APPWRITE_API_KEY")
        if missing:
            raise RuntimeError(
                "Missing required environment variables: " + ", ".join(missing)
            )
