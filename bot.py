"""Discord Year-Arc Accountability Bot entry point and slash commands."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time as py_time
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from src.cards import (
    render_leaderboard_card,
    render_logout_card,
    render_profile_card,
    warm_card_assets,
)
from src.config import ADMIN_USER_ID, MIN_DAILY_TASKS, Config
from src.db_appwrite import AppwriteDB, get_user_level_rp
from src.ranks import (
    CycleInfo,
    calculate_level,
    calculate_level_progress,
    get_cycle_info,
    get_cycle_rank,
    get_rank_by_name,
    get_year_rank,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("year_arc_bot")


class YearArcBot(commands.Bot):
    def __init__(self, config: Config, db: AppwriteDB) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.config = config
        self.db = db
        self._registering_users: set[int] = set()
        self._tasks_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
        self._session_cache: dict[tuple[int, str], tuple[float, dict[str, Any] | None]] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}

    def get_user_lock(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    def invalidate_user_cache(self, user_id: int) -> None:
        self._tasks_cache.pop(user_id, None)
        session_date = self.now().strftime("%Y-%m-%d")
        self._session_cache.pop((user_id, session_date), None)

    async def get_cached_tasks(self, user_id: int) -> list[dict[str, Any]]:
        now_ts = py_time.monotonic()
        cached = self._tasks_cache.get(user_id)
        if cached and (now_ts - cached[0]) < 60.0:
            return cached[1]
        try:
            tasks_list = await asyncio.wait_for(self.db.get_user_tasks(user_id), timeout=1.4)
            self._tasks_cache[user_id] = (now_ts, tasks_list)
            return tasks_list
        except asyncio.TimeoutError:
            logger.warning("Timed out fetching tasks for user %s", user_id)
            return cached[1] if cached else []

    async def get_cached_session(self, user_id: int, session_date: str) -> dict[str, Any] | None:
        now_ts = py_time.monotonic()
        key = (user_id, session_date)
        cached = self._session_cache.get(key)
        if cached and (now_ts - cached[0]) < 60.0:
            return cached[1]
        try:
            session = await asyncio.wait_for(self.db.get_session(user_id, session_date), timeout=1.4)
            self._session_cache[key] = (now_ts, session)
            return session
        except asyncio.TimeoutError:
            logger.warning("Timed out fetching session for user %s (%s)", user_id, session_date)
            return cached[1] if cached else None

    def now(self) -> datetime:
        return datetime.now(self.config.timezone)

    async def setup_hook(self) -> None:
        try:
            await asyncio.to_thread(warm_card_assets)
            await self.db._resolve_table_id("users")
        except Exception:
            logger.exception("Failed to pre-warm startup caches")
        await self.tree.sync()
        logger.info("Slash commands synced.")
        if not self.cycle_watcher.is_running():
            self.cycle_watcher.start()
        if not self.monday_aim_reminder.is_running():
            self.monday_aim_reminder.start()
        if not self.midnight_auto_close.is_running():
            self.midnight_auto_close.start()

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id if self.user else "?")
        await self.check_and_announce_transitions()

    def get_channel_or_fallback(
        self, channel_id: int, fallback: discord.abc.Messageable | None = None
    ) -> discord.abc.Messageable | None:
        if channel_id:
            ch = self.get_channel(channel_id)
            if isinstance(ch, discord.abc.Messageable):
                return ch
        return fallback

    async def check_and_announce_transitions(self) -> CycleInfo:
        now = self.now()
        info = get_cycle_info(now, self.config.timezone)
        try:
            transition = await self.db.sync_cycle_state(now)
        except Exception:
            logger.exception("Failed to sync cycle state")
            return info

        if not transition:
            return info

        ann_channel = self.get_channel_or_fallback(self.config.announcement_channel_id)
        if ann_channel is None:
            return info

        t_type = transition["type"]
        if t_type in ("new_cycle", "new_year"):
            prev_label = f"{transition['prev_year']}-C{transition['prev_cycle']}"
            title = (
                f"New Year & Cycle Started — {info.label}"
                if t_type == "new_year"
                else f"New 4-Month Cycle Started — {info.label}"
            )
            desc = (
                f"Archived **{prev_label}** for **{transition['archived_users']}** players into `cycle_history`.\n"
                "Cycle RP and locked ranks have been reset to `0` for the new **CLIMB** phase!"
            )
            if t_type == "new_year":
                desc += (
                    f"\nFull-year standings for **{transition['prev_year']}** have also been finalized "
                    "and annual `year_rp` counters have been reset."
                )
            embed = discord.Embed(title=title, description=desc, color=0x58A6FF)
            await ann_channel.send(embed=embed)

        return info

    @tasks.loop(minutes=15)
    async def cycle_watcher(self) -> None:
        await self.check_and_announce_transitions()

    @cycle_watcher.before_loop
    async def before_cycle_watcher(self) -> None:
        await self.wait_until_ready()

    async def resolve_vision_board_url(self, user_doc: dict[str, Any]) -> str | None:
        """Fetch a fresh Discord attachment URL from the user's saved vision board message."""
        vb_ch_id = user_doc.get("vision_board_channel_id")
        vb_msg_id = user_doc.get("vision_board_message_id")
        fallback_url = user_doc.get("vision_board_url")

        if vb_ch_id and vb_msg_id:
            try:
                ch = self.get_channel(int(vb_ch_id)) or await self.fetch_channel(int(vb_ch_id))
                if isinstance(ch, discord.abc.Messageable):
                    msg = await ch.fetch_message(int(vb_msg_id))
                    if msg.attachments:
                        return msg.attachments[0].url
                    if msg.embeds and msg.embeds[0].image and msg.embeds[0].image.url:
                        return msg.embeds[0].image.url
            except (discord.DiscordException, ValueError) as exc:
                logger.warning(
                    "Could not refresh vision board URL for user %s: %s",
                    user_doc.get("user_id"),
                    exc,
                )
        return str(fallback_url) if fallback_url else None

    async def run_monday_aim_reminder(
        self, now: datetime | None = None
    ) -> dict[str, Any]:
        """Send Monday 10:00 AM IST aim-reminder DMs (with channel fallback)."""
        ist = ZoneInfo("Asia/Kolkata")
        current_now = now or datetime.now(ist)
        if current_now.tzinfo is None:
            current_now = current_now.replace(tzinfo=ist)
        else:
            current_now = current_now.astimezone(ist)

        if current_now.weekday() != 0:
            return {"status": "skipped", "reason": "not_monday"}

        today_str = current_now.strftime("%Y-%m-%d")
        last_sent = await self.db.get_last_monday_reminder_date()
        if last_sent == today_str:
            return {"status": "skipped", "reason": "already_sent"}

        await self.db.set_last_monday_reminder_date(today_str, current_now)

        users = await self.db.list_all_users()
        registered = [u for u in users if u.get("is_registered", False)]
        dm_sent = 0
        dm_failed_mentions: list[str] = []

        for u in registered:
            uid_str = str(u["user_id"])
            uid_int = int(uid_str)
            oath_text = u.get("oath") or "Show up every day."
            cycle_rp = int(u.get("cycle_rp", 0))
            year_rp = int(u.get("year_rp", 0))
            level = calculate_level(get_user_level_rp(u))
            c_rank = (
                get_rank_by_name(u["locked_rank"])
                if u.get("locked_rank")
                else get_cycle_rank(cycle_rp)
            )
            done = int(u.get("tasks_done", 0))
            missed = int(u.get("tasks_missed", 0))
            days = int(u.get("days_logged", 0))
            sweeps = int(u.get("clean_sweeps", 0))

            vb_url = await self.resolve_vision_board_url(u)
            vb_caption = u.get("vision_board_caption")
            prompt_line = (
                "You set this aim when you took the Oath. Look at your last 7 days—"
                "are you actually on the path of that stuff, or just staying busy?"
            )
            desc = f"**Your Oath:**\n> *{oath_text}*\n\n{prompt_line}"
            if vb_url and vb_caption:
                desc += f"\n\n**Vision Board:** *{vb_caption}*"
            elif not vb_url:
                desc += "\n\n*Tip: Upload your vision board with `/vision-board` so it shows up here every Monday.*"

            embed = discord.Embed(
                title="Monday Weekly Aim Check-In",
                description=desc,
                color=c_rank.color_int,
            )
            embed.add_field(
                name="Current Standing",
                value=f"**{c_rank.name}** ({cycle_rp:,} Cycle RP) • Lv. **{level}**",
                inline=False,
            )
            embed.add_field(
                name="Completion Stats",
                value=(
                    f"Done: **{done:,}** | Missed: **{missed:,}** | "
                    f"Days: **{days:,}** | Clean Sweeps: **{sweeps:,}**"
                ),
                inline=False,
            )
            if vb_url:
                embed.set_image(url=vb_url)
            embed.set_footer(text="Season focus shifted? Update it anytime with /update-oath or /vision-board.")

            try:
                discord_user = self.get_user(uid_int) or await self.fetch_user(uid_int)
                await discord_user.send(embed=embed)
                dm_sent += 1
            except (discord.Forbidden, discord.HTTPException):
                dm_failed_mentions.append(f"<@{uid_str}>")

        fallback_sent = False
        if dm_failed_mentions:
            fallback_ch = self.get_channel_or_fallback(
                self.config.summary_channel_id
            ) or self.get_channel_or_fallback(self.config.announcement_channel_id)
            if fallback_ch is not None:
                fb_embed = discord.Embed(
                    title="Monday Weekly Aim Check-In",
                    description=(
                        f"{' '.join(dm_failed_mentions)}\n\n"
                        "I couldn't DM you your Monday check-in (DMs are closed).\n"
                        "> *You set your aim when you took the Oath. Look at your last 7 days—"
                        "are you actually getting closer to it, or just staying busy?*\n\n"
                        "Run `/profile` to check your stats or `/update-oath` if your focus shifted."
                    ),
                    color=0x58A6FF,
                )
                await fallback_ch.send(embed=fb_embed)
                fallback_sent = True

        return {
            "status": "sent",
            "date": today_str,
            "dm_sent": dm_sent,
            "dm_failed": len(dm_failed_mentions),
            "fallback_sent": fallback_sent,
        }

    @tasks.loop(time=time(hour=10, minute=0, tzinfo=ZoneInfo("Asia/Kolkata")))
    async def monday_aim_reminder(self) -> None:
        try:
            result = await self.run_monday_aim_reminder()
            logger.info("Monday aim reminder run: %s", result)
        except Exception:
            logger.exception("Failed running Monday aim reminder")

    @monday_aim_reminder.before_loop
    async def before_monday_aim_reminder(self) -> None:
        await self.wait_until_ready()

    async def run_midnight_auto_close(
        self, now: datetime | None = None, dry_run: bool = False
    ) -> dict[str, Any]:
        """Evaluate all registered members for yesterday (IST): close open sessions and penalize skipped days."""
        ist = ZoneInfo("Asia/Kolkata")
        if now is None:
            current_now = datetime.now(ist)
        elif now.tzinfo is None:
            current_now = now.replace(tzinfo=ist)
        else:
            current_now = now.astimezone(ist)

        yesterday_dt = current_now - timedelta(days=1)
        yesterday_str = yesterday_dt.date().isoformat()
        cycle_info = get_cycle_info(yesterday_dt, ist)
        logger.info("Running midnight auto-close for yesterday_ist=%s (dry_run=%s)", yesterday_str, dry_run)

        all_users = await self.db.list_all_users()
        registered_users = [u for u in all_users if u.get("is_registered", False)]
        closed_count = 0
        skipped_day_count = 0
        already_closed_count = 0
        error_count = 0
        details: list[dict[str, Any]] = []
        summary_channel = self.get_channel_or_fallback(self.config.summary_channel_id)

        for user_row in registered_users:
            uid_str = str(user_row["user_id"])
            uid_int = int(uid_str)
            alias = user_row.get("display_name") or user_row.get("username") or uid_str
            try:
                async with self.get_user_lock(uid_int):
                    fresh_user = await self.db.get_user(uid_int)
                    if fresh_user is None or not fresh_user.get("is_registered", False):
                        continue

                    sess = await self.db.get_session(uid_int, yesterday_str)
                    if sess is not None and sess.get("status") == "closed":
                        already_closed_count += 1
                        details.append({"user_id": uid_str, "name": alias, "outcome": "already_logged_out", "net_rp": 0})
                        logger.info("Midnight [%s] %s (%s): already_logged_out", yesterday_str, alias, uid_str)
                        continue

                    was_skipped_checkin = False
                    tasks_list: list[dict[str, Any]] = []
                    if sess is None:
                        tasks_list = await self.db.get_user_tasks(uid_int)
                        if not tasks_list:
                            details.append({"user_id": uid_str, "name": alias, "outcome": "no_tasks", "net_rp": 0})
                            logger.info("Midnight [%s] %s (%s): no_tasks", yesterday_str, alias, uid_str)
                            continue
                        was_skipped_checkin = True

                    if dry_run:
                        if was_skipped_checkin:
                            proj_pct, _, _, proj_net = (0.0, 0, 500, -500)
                            outcome = "skipped_penalized"
                            skipped_day_count += 1
                        else:
                            t_ids = sess["task_ids_list"]
                            done_cnt = sum(1 for tid in t_ids if tid in set(sess["completed_ids_list"]))
                            is_fd = bool(sess.get("is_free_day", False))
                            from src.ranks import calculate_day_rp_breakdown
                            proj_pct, _, _, proj_net = calculate_day_rp_breakdown(done_cnt, len(t_ids), is_free_day=is_fd)
                            outcome = "free_day" if is_fd else "auto_closed"
                        closed_count += 1
                        details.append({"user_id": uid_str, "name": alias, "outcome": outcome, "net_rp": proj_net, "pct": proj_pct})
                        continue

                    if was_skipped_checkin:
                        sess, _ = await self.db.create_or_get_session(
                            uid_int, yesterday_str, tasks_list, current_now
                        )

                    if sess is None or sess.get("status") == "closed":
                        already_closed_count += 1
                        details.append({"user_id": uid_str, "name": alias, "outcome": "already_logged_out", "net_rp": 0})
                        continue

                    result = await self.db.close_session_and_update_user(
                        fresh_user, sess, current_now, cycle_info
                    )
                    self.invalidate_user_cache(uid_int)
                    closed_count += 1
                    if was_skipped_checkin:
                        skipped_day_count += 1

                    outcome = (
                        "free_day"
                        if result["is_free_day"]
                        else ("skipped_penalized" if was_skipped_checkin else "auto_closed")
                    )
                    details.append({
                        "user_id": uid_str,
                        "name": alias,
                        "outcome": outcome,
                        "net_rp": result["net_rp"],
                        "pct": result["completion_pct"],
                    })
                    logger.info(
                        "Midnight [%s] %s (%s): %s (pct=%.1f%%, net_rp=%+d)",
                        yesterday_str,
                        alias,
                        uid_str,
                        outcome,
                        result["completion_pct"],
                        result["net_rp"],
                    )

                    if summary_channel is not None:
                        updated_user = result["user"]
                        shown_name = updated_user.get("display_name") or updated_user.get("username") or uid_str
                        effective_rank = result["effective_rank"]
                        card_buf = await asyncio.to_thread(
                            render_logout_card,
                            display_name=shown_name,
                            session_date=yesterday_str,
                            completion_pct=result["completion_pct"],
                            earned_rp=result["earned_rp"],
                            completed_count=result["completed_count"],
                            missed_count=result["missed_count"],
                            total_tasks=result["total_tasks"],
                            rank=effective_rank,
                            level=int(updated_user["level"]),
                            cycle_rp=int(updated_user["cycle_rp"]),
                            year_rp=int(updated_user["year_rp"]),
                            cycle_info=cycle_info,
                            is_clean_sweep=result["is_clean_sweep"],
                            is_free_day=result["is_free_day"],
                        )
                        card_file = discord.File(card_buf, filename=f"autoclose_{uid_str}_{yesterday_str}.png")
                        fd_note = " • **Free Day**" if result["is_free_day"] else ""
                        rp_str = f"+{result['earned_rp']:,} RP" if result['earned_rp'] >= 0 else f"{result['earned_rp']:,} RP"
                        title_prefix = (
                            "Midnight Auto-Close (Missed Check-In)"
                            if was_skipped_checkin
                            else "Midnight Auto-Close"
                        )
                        embed = discord.Embed(
                            title=f"{title_prefix} — {shown_name} ({yesterday_str})",
                            description=(
                                f"Completion: **{result['completion_pct']:.1f}%** "
                                f"({result['completed_count']}/{result['total_tasks']}) • "
                                f"**{rp_str}**{fd_note}"
                            ),
                            color=effective_rank.color_int,
                        )
                        embed.set_image(url=f"attachment://{card_file.filename}")
                        await summary_channel.send(embed=embed, file=card_file)
            except Exception as exc:
                error_count += 1
                logger.exception("Midnight [%s] error for %s (%s)", yesterday_str, alias, uid_str)
                details.append({"user_id": uid_str, "name": alias, "outcome": "error", "error": str(exc)})

            if not dry_run:
                await asyncio.sleep(0.35)

        return {
            "date": yesterday_str,
            "dry_run": dry_run,
            "closed_count": closed_count,
            "skipped_day_count": skipped_day_count,
            "already_closed_count": already_closed_count,
            "error_count": error_count,
            "details": details,
        }

    @tasks.loop(time=time(hour=0, minute=0, tzinfo=ZoneInfo("Asia/Kolkata")))
    async def midnight_auto_close(self) -> None:
        try:
            result = await self.run_midnight_auto_close()
            logger.info("Midnight auto-close run: %s", result)
        except Exception:
            logger.exception("Failed running midnight auto-close")

    @midnight_auto_close.before_loop
    async def before_midnight_auto_close(self) -> None:
        await self.wait_until_ready()


def _safe_ratio(done: int, missed: int) -> float:
    if missed <= 0:
        return float(done) if done > 0 else 0.0
    return done / missed


def _safe_clear_rate(sweeps: int, days: int) -> float:
    if days <= 0:
        return 0.0
    return (sweeps / days) * 100.0


async def _assign_oath_role(bot: YearArcBot, member: discord.Member) -> tuple[bool, str]:
    """Grant the configured @Oath Member role to a Discord guild member."""
    guild = member.guild
    role: discord.Role | None = None
    if bot.config.oath_role_id:
        role = guild.get_role(bot.config.oath_role_id)
    if role is None:
        target_name = bot.config.oath_role_name.lower()
        role = discord.utils.find(lambda r: r.name.lower() == target_name, guild.roles)
    if role is None:
        return False, f"Role **@{bot.config.oath_role_name}** was not found in this server."
    if role in member.roles:
        return True, f"You already have the {role.mention} role."
    try:
        await member.add_roles(role, reason="Completed Year-Arc /register onboarding")
        return True, f"Granted {role.mention}!"
    except discord.Forbidden:
        return False, (
            f"Could not assign {role.mention} (missing **Manage Roles** permission "
            "or bot role is below it in Server Settings -> Roles)."
        )


async def _require_registered(
    bot: YearArcBot, interaction: discord.Interaction
) -> dict[str, Any] | None:
    """Ensure the user has completed /register before using accountability commands."""
    user = await bot.db.get_user(interaction.user.id)
    if user is None or not user.get("is_registered", False):
        msg = (
            "You must register first! Run `/register` in the server — "
            "I'll DM you a quick setup to record your oath, 5 daily non-negotiables, "
            f"and grant you **@{bot.config.oath_role_name}**."
        )
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
        return None
    return user


async def _require_admin(interaction: discord.Interaction) -> bool:
    """Strictly restrict admin commands to ADMIN_USER_ID (1352655456622870528)."""
    if str(interaction.user.id).strip() != str(ADMIN_USER_ID):
        if interaction.response.is_done():
            await interaction.followup.send("Unauthorized.", ephemeral=True)
        else:
            await interaction.response.send_message("Unauthorized.", ephemeral=True)
        return False
    return True


def _normalize_task_query(raw: str) -> str:
    """Strip leading status emojis (⬜, ✅, ☑️, ✔, etc.) and whitespace."""
    cleaned = re.sub(r"^(?:[\s⬜✅☑️✔️✔❌]+)+", "", raw or "")
    return cleaned.strip().lower()


TASK_EDIT_COOLDOWN = timedelta(days=7)


def check_task_edit_allowed(
    user: dict[str, Any],
    session: dict[str, Any] | None,
    now: datetime,
    tz: ZoneInfo | None = None,
) -> tuple[bool, str | None]:
    """Return (allowed, error_message) enforcing no mid-day edits and a 7-day cooldown."""
    if session is not None and session.get("status") == "open":
        return (
            False,
            "You cannot edit your daily tasks while today's `/checkin` session is open. "
            "Complete or `/logout` first.",
        )

    raw_last = user.get("last_task_edit_at")
    if raw_last:
        try:
            last_dt = datetime.fromisoformat(str(raw_last))
            ist = tz or ZoneInfo("Asia/Kolkata")
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=ist)
            else:
                last_dt = last_dt.astimezone(ist)

            cur_dt = now.replace(tzinfo=ist) if now.tzinfo is None else now.astimezone(ist)
            next_allowed = last_dt + TASK_EDIT_COOLDOWN
            if cur_dt < next_allowed:
                rem = next_allowed - cur_dt
                total_mins = max(1, int(rem.total_seconds() // 60))
                days, rem_mins = divmod(total_mins, 1440)
                hours, mins = divmod(rem_mins, 60)
                parts = []
                if days:
                    parts.append(f"{days}d")
                if hours or days:
                    parts.append(f"{hours}h")
                parts.append(f"{mins}m")
                next_str = next_allowed.strftime("%a, %b %d at %I:%M %p IST").replace(" 0", " ")
                return (
                    False,
                    f"Task list is locked for another **{' '.join(parts)}**. "
                    f"Next edit available: **{next_str}**.",
                )
        except ValueError:
            pass

    return True, None


def _parse_task_input(raw: str) -> list[str]:
    """Split newline or comma-separated tasks into clean non-empty titles."""
    parts = re.split(r"[\n,]+", raw)
    return [p.strip()[:100] for p in parts if p.strip()]


def _parse_registration_tasks_message(raw: str) -> tuple[list[str], bool]:
    """Parse Step 3/3 DM input, stripping a trailing 'done' line and deduplicating."""
    items = _parse_task_input(raw)
    has_trailing_done = False
    if items and items[-1].lower() == "done":
        has_trailing_done = True
        items = items[:-1]

    deduped: list[str] = []
    seen: set[str] = set()
    for item in items:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped, has_trailing_done


def register_commands(bot: YearArcBot) -> None:
    @bot.tree.error
    async def on_app_command_error(
        interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        cmd_name = interaction.command.name if interaction.command else "unknown"
        logger.exception("Unhandled error in slash command /%s", cmd_name, exc_info=error)
        err_msg = "Something went wrong while running that command. Please try again in a moment."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(err_msg, ephemeral=True)
            else:
                await interaction.response.send_message(err_msg, ephemeral=True)
        except discord.HTTPException:
            pass

    # ------------------------------------------------------------------
    # /help (Ungated)
    # ------------------------------------------------------------------
    @bot.tree.command(name="help", description="Learn how registration, the daily loop, RP, and 4-month cycles work.")
    async def help_cmd(interaction: discord.Interaction) -> None:
        embed = discord.Embed(
            title="Year-Arc Accountability — How It Works",
            description="Your year-round habit & rank accountability system.",
            color=0x58A6FF,
        )
        embed.add_field(
            name="1. Registration (`/register`)",
            value=(
                "Run `/register` in the server first. The bot will **DM you** to collect your "
                "display name, Year-Arc oath, and **at least 5 daily non-negotiables**, then grant "
                f"you the **@{bot.config.oath_role_name}** role."
            ),
            inline=False,
        )
        embed.add_field(
            name="2. The Daily Loop (`/checkin` → `/done` → `/logout`)",
            value=(
                "• `/checkin` *(required)* — Opens today's session (`Asia/Kolkata`) and shows your checklist.\n"
                "• `/done <task> <proof>` — Requires an open `/checkin` session and a valid **image attachment** (`image/*`). "
                "**No valid image = no tick.**\n"
                "• `/logout` — Closes today's session, marks any remaining tasks `❌`, and posts "
                "your whole-day summary + PNG card. Need to add more today? Run `/unlogout` before `00:00` IST.\n"
                "• `/free-day` & `/free-days` — 2 rollover Free Days/month (earn `+10 RP` per `1%` done with `0` penalty)."
            ),
            inline=False,
        )
        embed.add_field(
            name="3. RP Math & 3 Progression Tracks",
            value=(
                f"• Minimum **{MIN_DAILY_TASKS}** daily non-negotiables (`/edit-task`; can only be changed **once every 7 days**, and never during an active `/checkin` session).\n"
                "• **Daily RP:** `+10 RP` per `1%` completed, `-5 RP` per `1%` missed (`0` penalty on Free Days).\n"
                "• **Level (Lifetime Prestige):** Gains `+10 RP` per `1%` done (never deducted, never resets; progressive curve capped at `14,250 RP`/lvl from Lv. 50+).\n"
                "• **Cycle Rank:** Net RP across 4-month cycles (`85,000+` = **Oathkeeper**; resets Jan 1, May 1, Sep 1).\n"
                "• **Full-Year Rank:** Net RP across the calendar year (`255,000+` = Yearly **Oathkeeper**; resets Jan 1)."
            ),
            inline=False,
        )
        embed.add_field(
            name="4. Stats & Recovery",
            value=(
                "• `/leaderboard`, `/profile [member]`, `/history [member]`, `/unlogout` (same-day before `00:00` IST).\n"
                "• `/vision-board` — Upload or replace your vision board image (shown in your Monday `10:00` AM IST check-in DM)."
            ),
            inline=False,
        )

        view: discord.ui.View | None = None
        if bot.config.guide_doc_url:
            view = discord.ui.View()
            view.add_item(
                discord.ui.Button(
                    label="Full Guide",
                    url=bot.config.guide_doc_url,
                    style=discord.ButtonStyle.link,
                )
            )

        if view is not None:
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    # ------------------------------------------------------------------
    # /register (DM Onboarding + @Oath Member Role)
    # ------------------------------------------------------------------
    @bot.tree.command(
        name="register",
        description="Register via DM, set your oath & 5 non-negotiables, and receive @Oath Member.",
    )
    async def register_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.followup.send(
                "Please run `/register` inside the Discord server so I can assign your role.",
                ephemeral=True,
            )
            return

        member = interaction.user
        async with bot.get_user_lock(member.id):
            existing = await bot.db.get_user(member.id)
            if existing and existing.get("is_registered", False):
                _, role_note = await _assign_oath_role(bot, member)
                await interaction.followup.send(
                    f"You are already registered as **{existing.get('display_name', member.display_name)}**! {role_note}",
                    ephemeral=True,
                )
                return

            if member.id in bot._registering_users:
                await interaction.followup.send(
                    "You already have an active registration in your DMs! Check your direct messages.",
                    ephemeral=True,
                )
                return

            try:
                dm = await member.create_dm()
                await dm.send(
                    f"Welcome to **Year-Arc Accountability**, {member.mention}! Let's get you registered.\n"
                    "You have **10 minutes** to reply to each step before registration times out—"
                    "have your Year-Arc Oath and 5+ daily non-negotiables ready. "
                    "You can type `cancel` at any time to stop.\n\n"
                    f"**Step 1/3 — Display Name**\n"
                    f"What name should appear on your profile & leaderboard cards? "
                    f"(Type `skip` to use **{member.display_name}**)"
                )
            except discord.Forbidden:
                await interaction.followup.send(
                    "I couldn't DM you! Please enable **Direct Messages from server members** in your "
                    "Discord Privacy Settings, then run `/register` again.",
                    ephemeral=True,
                )
                return

            bot._registering_users.add(member.id)
        await interaction.followup.send(
            "Check your **DMs**! I've sent you a message to complete your registration and claim "
            f"**@{bot.config.oath_role_name}**.",
            ephemeral=True,
        )

        def dm_check(m: discord.Message) -> bool:
            return m.author.id == member.id and m.channel.id == dm.id

        try:
            # Step 1: Display Name
            msg1 = await bot.wait_for("message", check=dm_check, timeout=600.0)
            text1 = msg1.content.strip()
            if text1.lower() == "cancel":
                await dm.send("Registration cancelled. Run `/register` in the server whenever you're ready.")
                return
            chosen_name = member.display_name if text1.lower() == "skip" or not text1 else text1[:64]

            # Step 2: Oath / Goal
            await dm.send(
                f"**Step 2/3 — Your Year-Arc Oath**\n"
                f"In 1–2 sentences, what is your commitment / goal for this year-arc?"
            )
            msg2 = await bot.wait_for("message", check=dm_check, timeout=600.0)
            text2 = msg2.content.strip()
            if text2.lower() == "cancel":
                await dm.send("Registration cancelled. Run `/register` in the server whenever you're ready.")
                return
            oath_text = text2[:256] if text2 else "Show up every day."

            # Step 3: Minimum 5 Daily Non-Negotiables
            await dm.send(
                f"**Step 3/3 — Daily Non-Negotiables (Minimum {MIN_DAILY_TASKS})**\n"
                f"Send your daily non-negotiables (you can send all {MIN_DAILY_TASKS}+ at once separated by "
                "new lines or commas, or send them one by one). You have **10 minutes** for this step.\n"
                f"Once you have at least **{MIN_DAILY_TASKS}**, type `done` (or include `done` on the last line)."
            )
            collected_tasks: list[str] = []
            seen_lower: set[str] = set()

            while True:
                msg3 = await bot.wait_for("message", check=dm_check, timeout=600.0)
                text3 = msg3.content.strip()
                if text3.lower() == "cancel":
                    await dm.send("Registration cancelled. Run `/register` in the server whenever you're ready.")
                    return

                parsed_items, has_trailing_done = _parse_registration_tasks_message(text3)
                added_now = 0
                for item in parsed_items:
                    if item.lower() not in seen_lower:
                        collected_tasks.append(item)
                        seen_lower.add(item.lower())
                        added_now += 1

                if has_trailing_done:
                    if len(collected_tasks) >= MIN_DAILY_TASKS:
                        break
                    await dm.send(
                        f"You only have **{len(collected_tasks)}/{MIN_DAILY_TASKS}** tasks so far. "
                        f"Please add **{MIN_DAILY_TASKS - len(collected_tasks)}** more before typing `done`."
                    )
                    continue

                if len(collected_tasks) >= MIN_DAILY_TASKS and added_now > 1:
                    break

                if len(collected_tasks) >= MIN_DAILY_TASKS:
                    await dm.send(
                        f"Got **{len(collected_tasks)}** tasks! Send more to add, or type `done` to finish."
                    )
                else:
                    await dm.send(
                        f"Saved (**{len(collected_tasks)}/{MIN_DAILY_TASKS}**). "
                        f"Add **{MIN_DAILY_TASKS - len(collected_tasks)}** more:"
                    )

            now = bot.now()
            await bot.db.complete_registration(
                user_id=member.id,
                username=member.name,
                display_name=chosen_name,
                oath=oath_text,
                task_titles=collected_tasks,
                now=now,
            )
            _, role_note = await _assign_oath_role(bot, member)

            task_preview = "\n".join(f"• {t}" for t in collected_tasks)
            await dm.send(
                f"**Registration Complete!**\n"
                f"**Name:** {chosen_name}\n"
                f"**Oath:** {oath_text}\n"
                f"**Non-Negotiables ({len(collected_tasks)}):**\n{task_preview}\n\n"
                f"{role_note}\n"
                "Head back to the server and run `/checkin` to start your first day!"
            )

            ann_channel = bot.get_channel_or_fallback(bot.config.announcement_channel_id)
            if ann_channel is not None:
                welcome_embed = discord.Embed(
                    title="New Oath Member Registered!",
                    description=(
                        f"{member.mention} (**{chosen_name}**) has taken the oath and joined the Year-Arc!\n"
                        f"> *{oath_text}*"
                    ),
                    color=0x3FB950,
                )
                await ann_channel.send(embed=welcome_embed)

        except asyncio.TimeoutError:
            await dm.send(
                "Registration timed out after 10 minutes of inactivity. "
                "Run `/register` in the server again whenever you're ready."
            )
        finally:
            bot._registering_users.discard(member.id)
    # ------------------------------------------------------------------
    # Autocomplete helpers
    # ------------------------------------------------------------------
    async def open_session_task_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            session_date = bot.now().strftime("%Y-%m-%d")
            session = await bot.get_cached_session(interaction.user.id, session_date)
            if not session or session.get("status") != "open":
                return []

            task_ids = session.get("task_ids_list") or []
            if not task_ids:
                return []

            q = (current or "").lower().strip()
            completed = set(session.get("completed_ids_list") or [])
            titles = session.get("task_titles_map") or {}
            pending_choices: list[app_commands.Choice[str]] = []
            done_choices: list[app_commands.Choice[str]] = []

            for tid in task_ids:
                title = str(titles.get(tid, tid)).strip() or str(tid)
                if q and q not in title.lower() and q not in str(tid).lower():
                    continue
                if tid in completed:
                    done_choices.append(
                        app_commands.Choice(name=f"✅ {title}"[:100], value=str(tid))
                    )
                else:
                    pending_choices.append(
                        app_commands.Choice(name=f"⬜ {title}"[:100], value=str(tid))
                    )
            return (pending_choices + done_choices)[:25]
        except Exception:
            logger.exception("Error in open_session_task_autocomplete")
            return []

    # ------------------------------------------------------------------
    # /edit-task (Modal pre-filled with existing tasks)
    # ------------------------------------------------------------------
    class EditTasksModal(discord.ui.Modal, title="Edit Daily Non-Negotiables"):
        tasks_input: discord.ui.TextInput

        def __init__(self, current_tasks: list[dict[str, Any]]) -> None:
            super().__init__()
            prefill = "\n".join(t["title"] for t in current_tasks)
            self.tasks_input = discord.ui.TextInput(
                label=f"Tasks (1 per line, minimum {MIN_DAILY_TASKS})",
                style=discord.TextStyle.paragraph,
                default=prefill[:2000],
                placeholder="Enter at least 5 daily non-negotiables, one per line...",
                required=True,
                max_length=2000,
            )
            self.add_item(self.tasks_input)

        async def on_submit(self, modal_interaction: discord.Interaction) -> None:
            await modal_interaction.response.defer(ephemeral=True)
            raw = self.tasks_input.value or ""
            parsed = _parse_task_input(raw)

            deduped: list[str] = []
            seen: set[str] = set()
            for item in parsed:
                key = item.lower()
                if key not in seen:
                    seen.add(key)
                    deduped.append(item)

            if len(deduped) < MIN_DAILY_TASKS:
                await modal_interaction.followup.send(
                    f"Blocked: You must keep at least **{MIN_DAILY_TASKS}** daily non-negotiables "
                    f"(you submitted **{len(deduped)}**). Your previous tasks were not changed.",
                    ephemeral=True,
                )
                return

            now = bot.now()
            session_date = now.strftime("%Y-%m-%d")
            async with bot.get_user_lock(modal_interaction.user.id):
                fresh_user = await bot.db.get_user(modal_interaction.user.id)
                if fresh_user is None:
                    await modal_interaction.followup.send("User not found.", ephemeral=True)
                    return
                today_sess = await bot.db.get_session(modal_interaction.user.id, session_date)
                allowed, block_msg = check_task_edit_allowed(
                    fresh_user, today_sess, now, bot.config.timezone
                )
                if not allowed:
                    await modal_interaction.followup.send(block_msg, ephemeral=True)
                    return

                updated_tasks = await bot.db.replace_user_tasks(
                    modal_interaction.user.id, deduped, now
                )
                await bot.db.set_last_task_edit_at(modal_interaction.user.id, now)
                synced_session = await bot.db.sync_open_session_tasks(
                    modal_interaction.user.id, session_date, updated_tasks
                )
                bot.invalidate_user_cache(modal_interaction.user.id)
                bot._tasks_cache[modal_interaction.user.id] = (py_time.monotonic(), updated_tasks)
                if synced_session is not None:
                    bot._session_cache[(modal_interaction.user.id, session_date)] = (
                        py_time.monotonic(),
                        synced_session,
                    )

            lines = [f"{idx}. **{t['title']}**" for idx, t in enumerate(updated_tasks, start=1)]
            next_edit_dt = (now + TASK_EDIT_COOLDOWN).strftime("%a, %b %d at %I:%M %p IST").replace(" 0", " ")
            desc = "\n".join(lines) + f"\n\n🔒 Next task edit available: **{next_edit_dt}**."
            if synced_session is not None:
                done_cnt = len(synced_session["completed_ids_list"])
                total_cnt = len(synced_session["task_ids_list"])
                desc += f"\n🔄 Today's open session was synced (**{done_cnt}/{total_cnt}** completed)."

            embed = discord.Embed(
                title=f"Daily Non-Negotiables Updated ({len(updated_tasks)})",
                description=desc,
                color=0x3FB950,
            )
            await modal_interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(
        name="edit-task",
        description="View and edit your daily non-negotiables (once every 7 days, outside active /checkin).",
    )
    async def edit_task_cmd(interaction: discord.Interaction) -> None:
        user = await _require_registered(bot, interaction)
        if user is None:
            return
        now = bot.now()
        session_date = now.strftime("%Y-%m-%d")
        today_sess = await bot.get_cached_session(interaction.user.id, session_date)
        allowed, block_msg = check_task_edit_allowed(user, today_sess, now, bot.config.timezone)
        if not allowed:
            await interaction.response.send_message(block_msg, ephemeral=True)
            return
        tasks_list = await bot.get_cached_tasks(interaction.user.id)
        await interaction.response.send_modal(EditTasksModal(tasks_list))

    # ------------------------------------------------------------------
    # /checkin, /done, /logout
    # ------------------------------------------------------------------
    @bot.tree.command(name="checkin", description="Open today's accountability session and view your checklist.")
    async def checkin_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        async with bot.get_user_lock(interaction.user.id):
            if await _require_registered(bot, interaction) is None:
                return
            cycle_info = await bot.check_and_announce_transitions()

            tasks_list = await bot.db.get_user_tasks(interaction.user.id)
            if len(tasks_list) < MIN_DAILY_TASKS:
                await interaction.followup.send(
                    f"You need at least **{MIN_DAILY_TASKS}** daily non-negotiables before checking in "
                    f"(you currently have **{len(tasks_list)}**). Use `/edit-task` first.",
                    ephemeral=True,
                )
                return

            now = bot.now()
            session_date = now.strftime("%Y-%m-%d")
            session, created = await bot.db.create_or_get_session(
                interaction.user.id, session_date, tasks_list, now
            )
            bot._tasks_cache[interaction.user.id] = (py_time.monotonic(), tasks_list)
            bot._session_cache[(interaction.user.id, session_date)] = (py_time.monotonic(), session)

            if session.get("status") == "closed":
                await interaction.followup.send(
                    f"Today's session (**{session_date}**) is already logged out "
                    f"(**{session.get('completion_pct', 0.0)}%**, **+{session.get('earned_rp', 0)} RP**).",
                    ephemeral=True,
                )
                return

            completed = set(session["completed_ids_list"])
            titles = session["task_titles_map"]
            lines = []
            for idx, tid in enumerate(session["task_ids_list"], start=1):
                mark = "✅" if tid in completed else "⬜"
                lines.append(f"{idx}. {mark} **{titles.get(tid, tid)}**")

            header = "Session opened!" if created else "Session already open!"
            embed = discord.Embed(
                title=f"{header} ({session_date})",
                description=(
                    f"**{cycle_info.label}** • Phase: **{cycle_info.phase}**\n\n"
                    + "\n".join(lines)
                    + "\n\nUse `/done` and pick a task from the dropdown (with image proof), then `/logout` to close the day."
                ),
                color=0x3FB950,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(name="done", description="Mark a daily task complete (or replace proof) with an image.")
    @app_commands.describe(
        task="Pick a task from the dropdown (or type its name)",
        proof="Image proof attachment (required; attach new image to replace existing proof)",
    )
    @app_commands.autocomplete(task=open_session_task_autocomplete)
    async def done_cmd(
        interaction: discord.Interaction,
        task: str,
        proof: discord.Attachment | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=False)
        async with bot.get_user_lock(interaction.user.id):
            if await _require_registered(bot, interaction) is None:
                return

            now = bot.now()
            session_date = now.strftime("%Y-%m-%d")
            session = await bot.db.get_session(interaction.user.id, session_date)
            if session is None:
                await interaction.followup.send(
                    "You have not checked in today. Run `/checkin` first.",
                    ephemeral=True,
                )
                return
            if session.get("status") == "closed":
                await interaction.followup.send(
                    f"Today's session (**{session_date}**) is already closed. Run `/unlogout` if you need to reopen today.",
                    ephemeral=True,
                )
                return

            query = task.strip()
            titles_map = session["task_titles_map"]
            clean_tid: str | None = None
            if query in session["task_ids_list"]:
                clean_tid = query
            else:
                q_norm = _normalize_task_query(query)
                for tid in session["task_ids_list"]:
                    if _normalize_task_query(titles_map.get(tid, "")) == q_norm:
                        clean_tid = tid
                        break

            if clean_tid is None:
                await interaction.followup.send(
                    f"Task `{task}` is not part of today's checked-in list. Please pick a task from the dropdown.",
                    ephemeral=True,
                )
                return

            task_title = titles_map.get(clean_tid, clean_tid)
            is_already_done = clean_tid in session["completed_ids_list"]

            if proof is None:
                if is_already_done:
                    await interaction.followup.send(
                        f"**{task_title}** is already marked complete for today. Attach a new image to replace the proof.",
                        ephemeral=True,
                    )
                else:
                    await interaction.followup.send(
                        "**No valid image = no tick.** Please attach a valid image (`image/*`).",
                        ephemeral=True,
                    )
                return

            if not proof.content_type or not proof.content_type.startswith("image/"):
                await interaction.followup.send(
                    "**No valid image = no tick.** Please attach a valid image (`image/*`).",
                    ephemeral=True,
                )
                return

            image_bytes = await proof.read()
            filename = proof.filename or "proof.png"

            done_count = (
                len(session["completed_ids_list"])
                if is_already_done
                else len(session["completed_ids_list"]) + 1
            )
            total_count = len(session["task_ids_list"])

            proof_channel = bot.get_channel_or_fallback(
                bot.config.proof_channel_id, interaction.channel
            )
            posted_url = proof.url

            if proof_channel is not None:
                ch_file = discord.File(io.BytesIO(image_bytes), filename=filename)
                embed_title = (
                    f"🔄 Updated Proof — {task_title}"
                    if is_already_done
                    else f"✅ {task_title}"
                )
                ch_embed = discord.Embed(
                    title=embed_title,
                    description=(
                        f"**Member:** {interaction.user.mention}\n"
                        f"**Progress:** **{done_count}/{total_count}** • {session_date}"
                        + ("\n*Replacement proof submitted.*" if is_already_done else "")
                    ),
                    color=0x7AA2F7 if is_already_done else 0x3FB950,
                )
                ch_embed.set_image(url=f"attachment://{filename}")
                sent_msg = await proof_channel.send(embed=ch_embed, file=ch_file)
                if sent_msg.attachments:
                    posted_url = sent_msg.attachments[0].url
                else:
                    posted_url = sent_msg.jump_url

            updated_session = await bot.db.mark_task_done(session, clean_tid, posted_url)
            bot._session_cache[(interaction.user.id, session_date)] = (py_time.monotonic(), updated_session)
            actual_done = len(updated_session["completed_ids_list"])

            if is_already_done:
                await interaction.followup.send(
                    f"🔄 Proof updated for **{task_title}** — **{actual_done}/{total_count}** tasks completed."
                )
            else:
                await interaction.followup.send(
                    f"✅ Task logged — **{actual_done}/{total_count}** tasks completed."
                )

    async def completed_session_task_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        try:
            session_date = bot.now().strftime("%Y-%m-%d")
            session = await bot.get_cached_session(interaction.user.id, session_date)
            if not session or session.get("status") != "open":
                return []
            q = current.lower().strip()
            titles = session["task_titles_map"]
            choices: list[app_commands.Choice[str]] = []
            for tid in session["completed_ids_list"]:
                title = titles.get(tid, tid)
                if not q or q in title.lower() or q in tid.lower():
                    choices.append(app_commands.Choice(name=f"✅ {title}"[:100], value=tid))
                if len(choices) >= 25:
                    break
            return choices
        except Exception:
            logger.exception("Error in completed_session_task_autocomplete")
            return []

    @bot.tree.command(name="undone", description="Unmark a completed task in today's open session before /logout.")
    @app_commands.describe(task="Pick the completed task to unmark")
    @app_commands.autocomplete(task=completed_session_task_autocomplete)
    async def undone_cmd(interaction: discord.Interaction, task: str) -> None:
        await interaction.response.defer(ephemeral=True)
        async with bot.get_user_lock(interaction.user.id):
            if await _require_registered(bot, interaction) is None:
                return

            now = bot.now()
            session_date = now.strftime("%Y-%m-%d")
            session = await bot.db.get_session(interaction.user.id, session_date)
            if session is None:
                await interaction.followup.send(
                    "You have not checked in today. Run `/checkin` first.",
                    ephemeral=True,
                )
                return
            if session.get("status") == "closed":
                await interaction.followup.send(
                    f"Today's session (**{session_date}**) is already closed. Run `/unlogout` first.",
                    ephemeral=True,
                )
                return

            query = task.strip()
            titles_map = session["task_titles_map"]
            clean_tid: str | None = None
            if query in session["task_ids_list"]:
                clean_tid = query
            else:
                q_norm = _normalize_task_query(query)
                for tid in session["task_ids_list"]:
                    if _normalize_task_query(titles_map.get(tid, "")) == q_norm:
                        clean_tid = tid
                        break

            if clean_tid is None or clean_tid not in session["completed_ids_list"]:
                await interaction.followup.send(
                    f"Task `{task}` is not currently marked complete in today's session.",
                    ephemeral=True,
                )
                return

            updated_session = await bot.db.unmark_task_done(session, clean_tid)
            bot._session_cache[(interaction.user.id, session_date)] = (py_time.monotonic(), updated_session)
            done_count = len(updated_session["completed_ids_list"])
            total_count = len(updated_session["task_ids_list"])
            task_title = titles_map.get(clean_tid, clean_tid)

            await interaction.followup.send(
                f"↩️ Unmarked **{task_title}** back to incomplete. Progress: **{done_count}/{total_count}**.",
                ephemeral=True,
            )

    @bot.tree.command(name="logout", description="Close today's session, calculate RP, and post your day summary.")
    async def logout_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        async with bot.get_user_lock(interaction.user.id):
            user = await _require_registered(bot, interaction)
            if user is None:
                return
            cycle_info = await bot.check_and_announce_transitions()

            tasks_list = await bot.db.get_user_tasks(interaction.user.id)
            if len(tasks_list) < MIN_DAILY_TASKS:
                await interaction.followup.send(
                    f"You must have at least **{MIN_DAILY_TASKS}** daily non-negotiables before `/logout`.",
                    ephemeral=True,
                )
                return

            now = bot.now()
            user = await bot.db.ensure_monthly_free_days(user, now)
            session_date = now.strftime("%Y-%m-%d")
            session = await bot.db.get_session(interaction.user.id, session_date)
            if session is None:
                await interaction.followup.send(
                    "You haven't logged any tasks today. Run `/done` or `/checkin` first.",
                    ephemeral=True,
                )
                return
            if session.get("status") == "closed":
                await interaction.followup.send(
                    f"Today's session (**{session_date}**) is already closed. Run `/unlogout` to reopen today.",
                    ephemeral=True,
                )
                return

            result = await bot.db.close_session_and_update_user(user, session, now, cycle_info)
            bot.invalidate_user_cache(interaction.user.id)
            updated_user = result["user"]
            updated_session = result["session"]
            effective_rank = result["effective_rank"]

            completed_set = set(updated_session["completed_ids_list"])
            titles = updated_session["task_titles_map"]
            checklist_lines = [
                f"{'✅' if tid in completed_set else '❌'} {titles.get(tid, tid)}"
                for tid in updated_session["task_ids_list"]
            ]

            try:
                avatar_bytes = await interaction.user.display_avatar.with_size(128).read()
            except Exception:
                avatar_bytes = None

            shown_name = updated_user.get("display_name") or interaction.user.display_name
            card_buf = await asyncio.to_thread(
                render_logout_card,
                display_name=shown_name,
                session_date=session_date,
                completion_pct=result["completion_pct"],
                earned_rp=result["earned_rp"],
                completed_count=result["completed_count"],
                missed_count=result["missed_count"],
                total_tasks=result["total_tasks"],
                rank=effective_rank,
                level=int(updated_user["level"]),
                cycle_rp=int(updated_user["cycle_rp"]),
                year_rp=int(updated_user["year_rp"]),
                cycle_info=cycle_info,
                is_clean_sweep=result["is_clean_sweep"],
                is_free_day=result["is_free_day"],
                avatar_bytes=avatar_bytes,
            )
            card_file = discord.File(card_buf, filename=f"logout_{interaction.user.id}_{session_date}.png")

        title_suffix = " • Free Day" if result["is_free_day"] else ""
        summary_embed = discord.Embed(
            title=f"Daily Logout — {interaction.user.display_name} ({session_date}{title_suffix})",
            description="\n".join(checklist_lines),
            color=effective_rank.color_int,
        )
        summary_embed.add_field(
            name="Completion",
            value=f"**{result['completion_pct']:.1f}%** ({result['completed_count']}/{result['total_tasks']})",
            inline=True,
        )
        rp_str = f"+{result['earned_rp']:,} RP" if result['earned_rp'] >= 0 else f"{result['earned_rp']:,} RP"
        summary_embed.add_field(
            name="Earned RP",
            value=f"**{rp_str}**"
            + (" (Free Day: 0 penalty)" if result["is_free_day"] else ""),
            inline=True,
        )
        summary_embed.add_field(
            name="Standing",
            value=f"**{effective_rank.name}** • Lv. **{updated_user['level']}**",
            inline=True,
        )
        summary_embed.set_image(url=f"attachment://{card_file.filename}")

        summary_channel = bot.get_channel_or_fallback(
            bot.config.summary_channel_id, interaction.channel
        )
        if summary_channel is not None:
            await summary_channel.send(embed=summary_embed, file=card_file)

        if result["ranked_up"]:
            ann_channel = bot.get_channel_or_fallback(bot.config.announcement_channel_id)
            if ann_channel is not None:
                rank_embed = discord.Embed(
                    title="RANK UP!",
                    description=(
                        f"🔥 {interaction.user.mention} climbed from **{result['prev_rank_name']}** "
                        f"to **{effective_rank.name}** in **{cycle_info.label}**!\n"
                        f"Cycle RP: **{updated_user['cycle_rp']:,}**"
                    ),
                    color=effective_rank.color_int,
                )
                await ann_channel.send(embed=rank_embed)

        await interaction.followup.send(
            f"Logged out for **{session_date}**! **{result['completion_pct']:.1f}%** • "
            f"**{rp_str}** • Rank: **{effective_rank.name}**.",
            ephemeral=True,
        )

    @bot.tree.command(name="update-oath", description="Update your saved Year-Arc Oath / goal focus.")
    @app_commands.describe(oath="Your updated Year-Arc Oath or current season focus (max 256 chars)")
    async def update_oath_cmd(interaction: discord.Interaction, oath: str) -> None:
        await interaction.response.defer(ephemeral=True)
        if await _require_registered(bot, interaction) is None:
            return
        clean_oath = oath.strip()
        if not clean_oath:
            await interaction.followup.send(
                "Your oath cannot be empty.", ephemeral=True
            )
            return
        if len(clean_oath) > 256:
            await interaction.followup.send(
                "Your oath must be 256 characters or fewer.", ephemeral=True
            )
            return

        await bot.db.update_user_oath(interaction.user.id, clean_oath)
        await interaction.followup.send(
            f"Updated your Year-Arc Oath:\n> *{clean_oath}*",
            ephemeral=True,
        )

    @bot.tree.command(name="vision-board", description="Upload or replace your Vision Board image for Monday check-ins.")
    @app_commands.describe(
        image="Your Vision Board image (image/*)",
        caption="Optional caption / reminder to display with your Vision Board",
    )
    async def vision_board_cmd(
        interaction: discord.Interaction,
        image: discord.Attachment,
        caption: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        async with bot.get_user_lock(interaction.user.id):
            user = await _require_registered(bot, interaction)
            if user is None:
                return

            if not image.content_type or not image.content_type.startswith("image/"):
                await interaction.followup.send(
                    "Please attach a valid image file (`image/*`) for your Vision Board.",
                    ephemeral=True,
                )
                return

            vb_channel = bot.get_channel(bot.config.vision_board_channel_id)
            if vb_channel is None:
                try:
                    vb_channel = await bot.fetch_channel(bot.config.vision_board_channel_id)
                except discord.DiscordException:
                    vb_channel = None

            if not isinstance(vb_channel, discord.abc.Messageable):
                await interaction.followup.send(
                    f"Vision Board channel (`{bot.config.vision_board_channel_id}`) is not accessible.",
                    ephemeral=True,
                )
                return

            image_bytes = await image.read()
            filename = image.filename or "vision_board.png"
            shown_name = user.get("display_name") or interaction.user.display_name
            clean_caption = caption.strip()[:256] if caption and caption.strip() else None

            vb_embed = discord.Embed(
                title=f"🖼️ Vision Board — {shown_name}",
                description=(
                    f"**Member:** {interaction.user.mention}"
                    + (f"\n> *{clean_caption}*" if clean_caption else "")
                ),
                color=0x7AA2F7,
            )
            vb_embed.set_image(url=f"attachment://{filename}")

            vb_file = discord.File(io.BytesIO(image_bytes), filename=filename)
            sent_msg = await vb_channel.send(embed=vb_embed, file=vb_file)

            stored_url = image.url
            if sent_msg.attachments:
                stored_url = sent_msg.attachments[0].url
            elif sent_msg.embeds and sent_msg.embeds[0].image and sent_msg.embeds[0].image.url:
                stored_url = sent_msg.embeds[0].image.url

            await bot.db.update_user_vision_board(
                user_id=interaction.user.id,
                channel_id=bot.config.vision_board_channel_id,
                message_id=sent_msg.id,
                url=stored_url,
                caption=clean_caption,
                now=bot.now(),
            )

            await interaction.followup.send(
                f"🖼️ Saved your Vision Board in <#{bot.config.vision_board_channel_id}>! "
                "It will be attached directly inside your Monday `10:00` AM IST check-in DM.",
                ephemeral=True,
            )

    # ------------------------------------------------------------------
    # /leaderboard, /profile, /history
    # ------------------------------------------------------------------
    @bot.tree.command(name="leaderboard", description="View the group accountability leaderboard.")
    @app_commands.describe(category="Leaderboard metric to rank by")
    @app_commands.choices(
        category=[
            app_commands.Choice(name="Cycle Rank & RP", value="rp"),
            app_commands.Choice(name="100% Full-Clear Rate", value="perfect"),
            app_commands.Choice(name="Done/Missed Ratio", value="ratio"),
            app_commands.Choice(name="Total Tasks Completed", value="done"),
            app_commands.Choice(name="Full-Year Standing", value="year"),
        ]
    )
    async def leaderboard_cmd(
        interaction: discord.Interaction, category: app_commands.Choice[str]
    ) -> None:
        await interaction.response.defer()
        cycle_info = await bot.check_and_announce_transitions()
        users = [u for u in await bot.db.list_all_users() if u.get("is_registered", False)]
        cat = category.value

        def sort_key(u: dict[str, Any]) -> tuple[float, int]:
            done = int(u.get("tasks_done", 0))
            missed = int(u.get("tasks_missed", 0))
            days = int(u.get("days_logged", 0))
            sweeps = int(u.get("clean_sweeps", 0))
            if cat == "rp":
                return (float(u.get("cycle_rp", 0)), int(u.get("year_rp", 0)))
            if cat == "perfect":
                return (_safe_clear_rate(sweeps, days), sweeps)
            if cat == "ratio":
                return (_safe_ratio(done, missed), done)
            if cat == "done":
                return (float(done), int(u.get("year_rp", 0)))
            return (float(u.get("year_rp", 0)), done)

        ranked_users = sorted(users, key=sort_key, reverse=True)[:10]
        entries: list[dict[str, Any]] = []

        for idx, u in enumerate(ranked_users, start=1):
            name = u.get("display_name") or u.get("username") or u["user_id"]
            done = int(u.get("tasks_done", 0))
            missed = int(u.get("tasks_missed", 0))
            days = int(u.get("days_logged", 0))
            sweeps = int(u.get("clean_sweeps", 0))
            cycle_rp = int(u.get("cycle_rp", 0))
            year_rp = int(u.get("year_rp", 0))
            c_rank = get_rank_by_name(u["locked_rank"]) if u.get("locked_rank") else get_cycle_rank(cycle_rp)
            y_rank = get_year_rank(year_rp)

            if cat == "rp":
                primary = f"{cycle_rp:,} RP"
                secondary = f"{c_rank.name}" + (" (LOCKED)" if u.get("locked_rank") else "")
                accent = c_rank.color_hex
            elif cat == "perfect":
                primary = f"{_safe_clear_rate(sweeps, days):.1f}%"
                secondary = f"{sweeps}/{days} days"
                accent = "#3FB950"
            elif cat == "ratio":
                primary = f"{_safe_ratio(done, missed):.2f}"
                secondary = f"{done} done / {missed} missed"
                accent = "#58A6FF"
            elif cat == "done":
                primary = f"{done:,} done"
                secondary = f"{days} days logged"
                accent = "#3FB950"
            else:
                primary = f"{year_rp:,} RP"
                secondary = f"{y_rank.name} • Lv.{calculate_level(get_user_level_rp(u))}"
                accent = y_rank.color_hex

            entries.append(
                {
                    "rank_pos": idx,
                    "name": name,
                    "primary": primary,
                    "secondary": secondary,
                    "accent_hex": accent,
                }
            )

        card_buf = await asyncio.to_thread(
            render_leaderboard_card,
            title=f"Leaderboard — {category.name}",
            subtitle=f"{cycle_info.label} • Phase: {cycle_info.phase}",
            entries=entries,
        )
        file = discord.File(card_buf, filename=f"leaderboard_{cat}.png")
        embed = discord.Embed(
            title=f"Leaderboard: {category.name}",
            color=0x58A6FF,
        )
        embed.set_image(url=f"attachment://{file.filename}")
        await interaction.followup.send(embed=embed, file=file)

    @bot.tree.command(name="profile", description="View a member's accountability profile card.")
    @app_commands.describe(member="Member to inspect (defaults to you)")
    async def profile_cmd(
        interaction: discord.Interaction, member: discord.User | None = None
    ) -> None:
        await interaction.response.defer()
        cycle_info = await bot.check_and_announce_transitions()
        target = member or interaction.user
        user = await bot.db.get_user(target.id)
        if user is None or not user.get("is_registered", False):
            await interaction.followup.send(
                f"**{target.display_name}** is not registered yet. They need to run `/register` first.",
                ephemeral=True,
            )
            return

        shown_name = user.get("display_name") or target.display_name
        now = bot.now()
        user = await bot.db.ensure_monthly_free_days(user, now)
        today_session = await bot.db.get_session(target.id, now.strftime("%Y-%m-%d"))
        is_free_day_today = bool(today_session and today_session.get("is_free_day", False))
        free_days_bal = int(user.get("free_days_balance") or 0)

        cycle_rp = int(user.get("cycle_rp", 0))
        year_rp = int(user.get("year_rp", 0))
        level, rp_into_level, rp_for_next = calculate_level_progress(get_user_level_rp(user))
        is_locked = bool(user.get("locked_rank"))
        c_rank = get_rank_by_name(user["locked_rank"]) if is_locked else get_cycle_rank(cycle_rp)
        y_rank = get_year_rank(year_rp)

        done = int(user.get("tasks_done", 0))
        missed = int(user.get("tasks_missed", 0))
        days = int(user.get("days_logged", 0))
        sweeps = int(user.get("clean_sweeps", 0))

        try:
            avatar_bytes = await target.display_avatar.with_size(128).read()
        except Exception:
            avatar_bytes = None

        card_buf = await asyncio.to_thread(
            render_profile_card,
            display_name=shown_name,
            cycle_rank=c_rank,
            year_rank=y_rank,
            level=level,
            cycle_rp=cycle_rp,
            year_rp=year_rp,
            tasks_done=done,
            tasks_missed=missed,
            days_logged=days,
            clean_sweeps=sweeps,
            cycle_info=cycle_info,
            is_locked=is_locked,
            oath=user.get("oath"),
            avatar_bytes=avatar_bytes,
            is_free_day=is_free_day_today,
            free_days_balance=free_days_bal,
            level_progress=(rp_into_level, rp_for_next),
        )
        file = discord.File(card_buf, filename=f"profile_{target.id}.png")
        await interaction.followup.send(file=file)

    @bot.tree.command(name="history", description="View past 4-month cycle and full-year archives.")
    @app_commands.describe(member="Member to inspect (defaults to you)")
    async def history_cmd(
        interaction: discord.Interaction, member: discord.User | None = None
    ) -> None:
        await interaction.response.defer()
        cycle_info = await bot.check_and_announce_transitions()
        target = member or interaction.user
        user = await bot.db.get_user(target.id)
        if user is None or not user.get("is_registered", False):
            await interaction.followup.send(
                f"**{target.display_name}** is not registered yet. They need to run `/register` first.",
                ephemeral=True,
            )
            return

        shown_name = user.get("display_name") or target.display_name
        history = await bot.db.get_user_history(target.id)

        cycle_rp = int(user.get("cycle_rp", 0))
        year_rp = int(user.get("year_rp", 0))
        c_rank = get_rank_by_name(user["locked_rank"]) if user.get("locked_rank") else get_cycle_rank(cycle_rp)
        y_rank = get_year_rank(year_rp)

        embed = discord.Embed(
            title=f"Cycle History — {target.display_name}",
            description=(
                f"**Current ({cycle_info.cycle_key} • {cycle_info.phase}):** "
                f"{c_rank.name} ({cycle_rp:,} RP)\n"
                f"**Full-Year Standing:** {y_rank.name} ({year_rp:,} RP) • Lv. {calculate_level(get_user_level_rp(user))}"
            ),
            color=c_rank.color_int,
        )

        if not history:
            embed.add_field(
                name="Past Cycles",
                value="No archived cycles yet. Archives are created at the end of each 4-month cycle.",
                inline=False,
            )
        else:
            lines = []
            for row in history[:15]:
                r_type = row.get("record_type", "cycle")
                label = f"{row['year']} Full Year" if r_type == "year" else row.get("cycle_key", f"{row['year']}-C{row['cycle_number']}")
                lines.append(
                    f"• **{label}** — **{row['final_rank']}** ({int(row['cycle_rp']):,} RP)"
                )
            embed.add_field(name="Archived Standings", value="\n".join(lines), inline=False)

        await interaction.followup.send(embed=embed)

    # ------------------------------------------------------------------
    # Free Days (/free-day, /free-days) & Session Recovery (/unlogout)
    # ------------------------------------------------------------------
    @bot.tree.command(name="free-day", description="Activate a Free Day credit for today's IST date.")
    async def free_day_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        async with bot.get_user_lock(interaction.user.id):
            user = await _require_registered(bot, interaction)
            if user is None:
                return

            now = bot.now()
            session_date = now.strftime("%Y-%m-%d")
            tasks_list = await bot.db.get_user_tasks(interaction.user.id)
            if len(tasks_list) < MIN_DAILY_TASKS:
                await interaction.followup.send(
                    f"You need at least **{MIN_DAILY_TASKS}** daily non-negotiables first. Use `/edit-task`.",
                    ephemeral=True,
                )
                return

            try:
                res = await bot.db.activate_free_day(user, session_date, tasks_list, now)
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return

            bot._tasks_cache[interaction.user.id] = (py_time.monotonic(), tasks_list)
            bot._session_cache[(interaction.user.id, session_date)] = (py_time.monotonic(), res["session"])
            remaining = int(res["user"].get("free_days_balance") or 0)
            await interaction.followup.send(
                f"🛡️ **Free Day activated** for **{session_date}** (IST)!\n"
                "Completed tasks backed by valid proof will still earn **`+10 RP` per `1%`**, "
                "and uncompleted tasks incur **`0` penalty**.\n"
                f"Remaining Free Day balance: **{remaining}**.",
                ephemeral=True,
            )

    @bot.tree.command(name="free-days", description="Check your Free Day credit balance and monthly/cycle usage.")
    async def free_days_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        user = await _require_registered(bot, interaction)
        if user is None:
            return

        now = bot.now()
        user = await bot.db.ensure_monthly_free_days(user, now)
        session_date = now.strftime("%Y-%m-%d")
        today_session = await bot.db.get_session(interaction.user.id, session_date)
        is_active_today = bool(today_session and today_session.get("is_free_day", False))

        balance = int(user.get("free_days_balance") or 0)
        used_month = int(user.get("free_days_used_month") or 0)
        used_cycle = int(user.get("free_days_used_cycle") or 0)
        rolled_over = int(user.get("free_days_rolled_over") or 0)
        cycle_info = get_cycle_info(now, bot.config.timezone)

        embed = discord.Embed(
            title="Free Day Credits",
            description=(
                f"**Available Balance:** **{balance}** credit(s)\n"
                f"**Active Today ({session_date}):** {'✅ Yes' if is_active_today else 'No'}\n\n"
                f"• **Used This Month ({now.strftime('%Y-%m')}):** {used_month}\n"
                f"• **Used This Cycle ({cycle_info.cycle_key}):** {used_cycle}\n"
                f"• **Total Rolled Over:** {rolled_over}\n\n"
                "*You earn 2 Free Day credits per month, and unused credits roll over indefinitely.*"
            ),
            color=0x7AA2F7,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(name="unlogout", description="Reopen today's closed session (IST) and roll back its RP/stats.")
    async def unlogout_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        async with bot.get_user_lock(interaction.user.id):
            user = await _require_registered(bot, interaction)
            if user is None:
                return

            now = bot.now()
            session_date = now.strftime("%Y-%m-%d")
            session = await bot.db.get_session(interaction.user.id, session_date)
            if session is None or session.get("status") != "closed":
                await interaction.followup.send(
                    f"You don't have a closed session for today (**{session_date}** IST). "
                    "Only today's closed session can be reopened before `00:00` IST.",
                    ephemeral=True,
                )
                return

            try:
                res = await bot.db.reopen_session_and_rollback(user, session)
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return

            bot.invalidate_user_cache(interaction.user.id)
            bot._session_cache[(interaction.user.id, session_date)] = (py_time.monotonic(), res["session"])
            updated_user = res["user"]
            new_rank = get_cycle_rank(int(updated_user.get("cycle_rp", 0)))

            await interaction.followup.send(
                f"↩️ Reopened today's session (**{session_date}** IST) and rolled back "
                f"**-{res['cycle_rp_delta']:,} Cycle RP** / **-{res['full_year_rp_delta']:,} Year RP**.\n"
                f"Current Standing: **{new_rank.name}** ({int(updated_user.get('cycle_rp', 0)):,} Cycle RP) • "
                f"Lv. **{updated_user.get('level', 1)}**.\n"
                "You can now log more tasks with `/done` and run `/logout` again.",
                ephemeral=True,
            )

    # ------------------------------------------------------------------
    # Owner-Only Admin Commands (ADMIN_USER_ID = 1442460865285853315)
    # ------------------------------------------------------------------
    @bot.tree.command(name="admin-users", description="[Admin] List all registered Oath Members and standings.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def admin_users_cmd(interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await _require_admin(interaction):
            return

        try:
            users = [u for u in await bot.db.list_all_users() if u.get("is_registered", False)]
            users.sort(key=lambda u: int(u.get("cycle_rp") or 0), reverse=True)

            if not users:
                await interaction.followup.send("No registered `@Oath Member` users found.", ephemeral=True)
                return

            lines: list[str] = []
            for idx, u in enumerate(users[:25], start=1):
                c_rp = int(u.get("cycle_rp") or 0)
                y_rp = int(u.get("year_rp") or 0)
                lvl = int(u.get("level") or 1)
                fd = int(u.get("free_days_balance") or 0)
                c_rank = get_cycle_rank(c_rp)
                alias = u.get("display_name") or u.get("username") or u["user_id"]
                lines.append(
                    f"{idx}. <@{u['user_id']}> (**{alias}**) — **{c_rank.name}** | "
                    f"`{c_rp:,}` Cycle | `{y_rp:,}` Year | Lv.`{lvl}` | FD:`{fd}`"
                )

            embed = discord.Embed(
                title=f"Registered Oath Members ({len(users)})",
                description="\n".join(lines)[:4000],
                color=0x58A6FF,
            )
            if len(users) > 25:
                embed.set_footer(text=f"Showing top 25 of {len(users)} registered members.")
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            logger.exception("Error in /admin-users: %s", exc)
            await interaction.followup.send(f"Admin error: `{exc}`", ephemeral=True)

    @bot.tree.command(name="admin-inspect", description="[Admin] Inspect a member's oath, tasks, today's session, and Free Days.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(user="Member to inspect")
    async def admin_inspect_cmd(interaction: discord.Interaction, user: discord.User) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await _require_admin(interaction):
            return

        try:
            u = await bot.db.get_user(user.id)
            if u is None or not u.get("is_registered", False):
                await interaction.followup.send(
                    f"{user.mention} (`{user.id}`) is not registered yet.", ephemeral=True
                )
                return

            now = bot.now()
            u = await bot.db.ensure_monthly_free_days(u, now)
            session_date = now.strftime("%Y-%m-%d")
            session = await bot.db.get_session(user.id, session_date)
            tasks_list = await bot.db.get_user_tasks(user.id)

            alias = u.get("display_name") or user.display_name or user.name
            oath_text = u.get("oath") or "*(none)*"
            c_rp = int(u.get("cycle_rp") or 0)
            y_rp = int(u.get("year_rp") or 0)
            c_rank = get_cycle_rank(c_rp)
            fd_bal = int(u.get("free_days_balance") or 0)

            if session is None:
                sess_state = "not_started"
                completed_lines = ["*(none)*"]
                pending_lines = [f"• {t['title']}" for t in tasks_list] or ["*(none)*"]
            else:
                sess_state = f"{session.get('status', 'open')}" + (" (free-day)" if session.get("is_free_day") else "")
                done_set = set(session.get("completed_ids_list") or [])
                titles = session.get("task_titles_map") or {}
                t_ids = session.get("task_ids_list") or []
                completed_lines = [
                    f"✅ {titles.get(tid, tid)}" for tid in t_ids if tid in done_set
                ] or ["*(none)*"]
                pending_lines = [
                    f"⬜ {titles.get(tid, tid)}" for tid in t_ids if tid not in done_set
                ] or ["*(none)*"]

            embed = discord.Embed(
                title=f"Admin Inspect — {alias}",
                description=f"**Member:** {user.mention} (`{user.id}`)\n**Oath:** > *{oath_text}*",
                color=c_rank.color_int,
            )
            embed.add_field(
                name="Standing & Free Days",
                value=(
                    f"**Rank:** {c_rank.name} (`{c_rp:,}` Cycle RP)\n"
                    f"**Year RP:** `{y_rp:,}` (Lv. {int(u.get('level') or 1)})\n"
                    f"**Free Days Balance:** `{fd_bal}`"
                ),
                inline=False,
            )
            embed.add_field(
                name=f"Active Non-Negotiables ({len(tasks_list)})",
                value="\n".join(f"{i}. {t['title']}" for i, t in enumerate(tasks_list, 1))[:1024] or "*(none)*",
                inline=False,
            )
            embed.add_field(
                name=f"Today ({session_date}) — State: `{sess_state}`",
                value=(
                    "**Completed:**\n" + "\n".join(completed_lines)[:450] + "\n\n"
                    "**Pending:**\n" + "\n".join(pending_lines)[:450]
                ),
                inline=False,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            logger.exception("Error in /admin-inspect for %s: %s", user.id, exc)
            await interaction.followup.send(f"Admin inspect error: `{exc}`", ephemeral=True)

    @bot.tree.command(name="admin-tasks", description="[Admin] View a member's non-negotiables, creation dates, and completion counts.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(user="Member whose tasks to inspect")
    async def admin_tasks_cmd(interaction: discord.Interaction, user: discord.User) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await _require_admin(interaction):
            return

        try:
            u = await bot.db.get_user(user.id)
            if u is None or not u.get("is_registered", False):
                await interaction.followup.send(
                    f"{user.mention} (`{user.id}`) is not registered yet.", ephemeral=True
                )
                return

            tasks_list = await bot.db.get_user_tasks(user.id)
            done = int(u.get("tasks_done") or 0)
            missed = int(u.get("tasks_missed") or 0)
            days = int(u.get("days_logged") or 0)
            sweeps = int(u.get("clean_sweeps") or 0)

            lines = []
            for idx, t in enumerate(tasks_list, start=1):
                created = str(t.get("created_at") or t.get("$createdAt") or "")[:10]
                lines.append(f"{idx}. **{t['title']}** *(added {created or 'unknown'})*")

            embed = discord.Embed(
                title=f"Admin Tasks — {u.get('display_name') or user.display_name}",
                description="\n".join(lines)[:3800] if lines else "No active tasks.",
                color=0x58A6FF,
            )
            embed.add_field(
                name="Lifetime Completion Counts",
                value=(
                    f"**Done:** {done:,} • **Missed:** {missed:,} • "
                    f"**Days Logged:** {days:,} • **Clean Sweeps:** {sweeps:,}"
                ),
                inline=False,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            logger.exception("Error in /admin-tasks for %s: %s", user.id, exc)
            await interaction.followup.send(f"Admin tasks error: `{exc}`", ephemeral=True)

    @bot.tree.command(name="admin-adjust", description="[Admin] Apply manual delta adjustments to a member's RP or Free Days.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        user="Member to adjust",
        cycle_rp="Cycle RP delta (e.g. 500 or -500)",
        full_year_rp="Full-Year RP delta (e.g. 500 or -500)",
        free_days="Free Day credits delta (e.g. 1 or -1)",
    )
    async def admin_adjust_cmd(
        interaction: discord.Interaction,
        user: discord.User,
        cycle_rp: int = 0,
        full_year_rp: int = 0,
        free_days: int = 0,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await _require_admin(interaction):
            return

        if cycle_rp == 0 and full_year_rp == 0 and free_days == 0:
            await interaction.followup.send(
                "Provide at least one non-zero delta (`cycle_rp`, `full_year_rp`, or `free_days`).",
                ephemeral=True,
            )
            return

        try:
            before = await bot.db.get_user(user.id)
            if before is None or not before.get("is_registered", False):
                await interaction.followup.send(
                    f"{user.mention} (`{user.id}`) is not registered yet.", ephemeral=True
                )
                return

            after = await bot.db.admin_adjust_user(
                user.id,
                cycle_rp_delta=cycle_rp,
                year_rp_delta=full_year_rp,
                free_days_delta=free_days,
            )
            if after is None:
                await interaction.followup.send("User not found.", ephemeral=True)
                return

            bot.invalidate_user_cache(user.id)
            logger.info(
                "Admin %s adjusted %s (%s): cycle_rp=%+d, year_rp=%+d, free_days=%+d",
                interaction.user.id,
                user.id,
                user.name,
                cycle_rp,
                full_year_rp,
                free_days,
            )

            await interaction.followup.send(
                f"Adjusted {user.mention}:\n"
                f"• **Cycle RP:** `{int(before.get('cycle_rp') or 0):,}` → **`{int(after.get('cycle_rp') or 0):,}`** (`{cycle_rp:+,}`)\n"
                f"• **Year RP:** `{int(before.get('year_rp') or 0):,}` → **`{int(after.get('year_rp') or 0):,}`** (`{full_year_rp:+,}`) • Lv. **{after.get('level', 1)}**\n"
                f"• **Free Days:** `{int(before.get('free_days_balance') or 0)}` → **`{int(after.get('free_days_balance') or 0)}`** (`{free_days:+d}`)",
                ephemeral=True,
            )
        except Exception as exc:
            logger.exception("Error in /admin-adjust for %s: %s", user.id, exc)
            await interaction.followup.send(f"Admin adjust error: `{exc}`", ephemeral=True)

    @bot.tree.command(name="admin-edit-task", description="[Admin] Add, edit, or remove a task for any member (bypasses locks/cooldown).")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        user="Target member",
        action="Action to perform (add, edit, remove)",
        task_title="New task title (for add/edit; or task to remove if target_task is omitted)",
        target_task="Existing task title or ID (for edit or remove)",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="add", value="add"),
            app_commands.Choice(name="edit", value="edit"),
            app_commands.Choice(name="remove", value="remove"),
        ]
    )
    async def admin_edit_task_cmd(
        interaction: discord.Interaction,
        user: discord.User,
        action: app_commands.Choice[str],
        task_title: str = "",
        target_task: str | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await _require_admin(interaction):
            return

        try:
            u = await bot.db.get_user(user.id)
            if u is None or not u.get("is_registered", False):
                await interaction.followup.send(
                    f"{user.mention} (`{user.id}`) is not registered yet.", ephemeral=True
                )
                return

            act = action.value
            clean_new = task_title.strip()[:100]
            now = bot.now()
            session_date = now.strftime("%Y-%m-%d")

            async with bot.get_user_lock(user.id):
                tasks_list = await bot.db.get_user_tasks(user.id)

                if act == "add":
                    if not clean_new:
                        await interaction.followup.send("Provide `task_title` to add.", ephemeral=True)
                        return
                    if any(t["title"].strip().lower() == clean_new.lower() for t in tasks_list):
                        await interaction.followup.send(
                            f"Task **{clean_new}** already exists for {user.mention}.", ephemeral=True
                        )
                        return
                    await bot.db.add_task(user.id, clean_new, now)
                    action_note = f"Added **{clean_new}**"

                elif act == "edit":
                    lookup = (target_task or "").strip()
                    if not lookup or not clean_new:
                        await interaction.followup.send(
                            "Provide both `target_task` (existing task) and `task_title` (new title).",
                            ephemeral=True,
                        )
                        return
                    norm_lookup = _normalize_task_query(lookup)
                    match = next(
                        (
                            t for t in tasks_list
                            if t["$id"] == lookup or _normalize_task_query(t["title"]) == norm_lookup
                        ),
                        None,
                    )
                    if match is None:
                        await interaction.followup.send(
                            f"Task `{lookup}` not found for {user.mention}.", ephemeral=True
                        )
                        return
                    await bot.db.update_task_title(match["$id"], clean_new)
                    action_note = f"Renamed **{match['title']}** → **{clean_new}**"

                else:  # remove
                    lookup = (target_task or clean_new).strip()
                    if not lookup:
                        await interaction.followup.send(
                            "Provide `target_task` (or `task_title`) to remove.", ephemeral=True
                        )
                        return
                    norm_lookup = _normalize_task_query(lookup)
                    match = next(
                        (
                            t for t in tasks_list
                            if t["$id"] == lookup or _normalize_task_query(t["title"]) == norm_lookup
                        ),
                        None,
                    )
                    if match is None:
                        await interaction.followup.send(
                            f"Task `{lookup}` not found for {user.mention}.", ephemeral=True
                        )
                        return
                    await bot.db.remove_task(user.id, match["$id"])
                    action_note = f"Removed **{match['title']}**"

                updated_tasks = await bot.db.get_user_tasks(user.id)
                synced_session = await bot.db.sync_open_session_tasks(
                    user.id, session_date, updated_tasks
                )
                bot.invalidate_user_cache(user.id)
                bot._tasks_cache[user.id] = (py_time.monotonic(), updated_tasks)
                if synced_session is not None:
                    bot._session_cache[(user.id, session_date)] = (
                        py_time.monotonic(),
                        synced_session,
                    )

            lines = [f"{i}. **{t['title']}**" for i, t in enumerate(updated_tasks, start=1)]
            desc = f"{action_note} for {user.mention}.\n\n" + ("\n".join(lines) if lines else "*(no tasks)*")
            if synced_session is not None:
                desc += (
                    f"\n\n🔄 Synced today's open session "
                    f"(**{len(synced_session['completed_ids_list'])}/{len(synced_session['task_ids_list'])}**)."
                )
            embed = discord.Embed(
                title=f"Admin Edit Task — {u.get('display_name') or user.display_name}",
                description=desc[:4000],
                color=0x3FB950,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            logger.exception("Error in /admin-edit-task for %s: %s", user.id, exc)
            await interaction.followup.send(f"Admin edit-task error: `{exc}`", ephemeral=True)

    @bot.tree.command(name="admin-run-midnight", description="[Admin] Dry-run or force-execute the midnight IST auto-close for yesterday.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(dry_run="Preview outcomes without modifying DB (default True)")
    async def admin_run_midnight_cmd(
        interaction: discord.Interaction, dry_run: bool = True
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await _require_admin(interaction):
            return

        try:
            res = await bot.run_midnight_auto_close(dry_run=dry_run)
            lines = []
            for d in res["details"][:25]:
                out = d["outcome"]
                if out == "error":
                    lines.append(f"❌ **{d['name']}** — `error`: {d.get('error', '')[:80]}")
                elif out == "already_logged_out":
                    lines.append(f"⏭️ **{d['name']}** — `already_logged_out`")
                elif out == "no_tasks":
                    lines.append(f"⚪ **{d['name']}** — `no_tasks`")
                else:
                    rp = d.get("net_rp", 0)
                    rp_s = f"+{rp:,}" if rp >= 0 else f"{rp:,}"
                    lines.append(f"• **{d['name']}** — `{out}` ({d.get('pct', 0.0):.1f}% • **{rp_s} RP**)")

            mode = "DRY RUN" if dry_run else "EXECUTED"
            embed = discord.Embed(
                title=f"Midnight Auto-Close ({mode}) — {res['date']} IST",
                description=(
                    f"**Processed/Closed:** `{res['closed_count']}` | "
                    f"**Skipped (-500 RP):** `{res['skipped_day_count']}` | "
                    f"**Already Closed:** `{res['already_closed_count']}` | "
                    f"**Errors:** `{res['error_count']}`\n\n"
                    + ("\n".join(lines) if lines else "No registered users.")
                )[:4000],
                color=0x7AA2F7 if dry_run else 0x3FB950,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            logger.exception("Error in /admin-run-midnight: %s", exc)
            await interaction.followup.send(f"Admin midnight error: `{exc}`", ephemeral=True)

    async def admin_remove_user_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if str(interaction.user.id).strip() != str(ADMIN_USER_ID):
            return []
        try:
            all_users = await bot.db.list_all_users()
            query = (current or "").strip().lower()
            choices: list[app_commands.Choice[str]] = []
            for u in all_users:
                doc_id = str(u.get("$id") or "").strip()
                uid = str(u.get("user_id") or "").strip()
                if not doc_id:
                    continue
                name = str(u.get("display_name") or u.get("username") or uid or "Unknown").strip()
                cycle_rp = int(u.get("cycle_rp") or 0)
                if query and (
                    query not in name.lower()
                    and query not in uid.lower()
                    and query not in doc_id.lower()
                ):
                    continue
                label = f"{name} ({cycle_rp:,} RP) — {uid or doc_id}"[:100]
                choices.append(app_commands.Choice(name=label, value=doc_id))
                if len(choices) >= 25:
                    break
            return choices
        except Exception as exc:
            logger.warning("Autocomplete error in /admin-remove-user: %s", exc)
            return []

    @bot.tree.command(
        name="admin-remove-user",
        description="[Admin] Preview or remove a single duplicate/test/inactive user record from Appwrite.",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.autocomplete(user_id=admin_remove_user_autocomplete)
    @app_commands.describe(
        user_id="Discord User ID or Appwrite document $id (pick from dropdown to distinguish duplicates)",
        delete_related="Also delete related tasks, sessions, and cycle history (default True)",
        confirm="Set True to permanently delete; False runs a dry-run preview (default False)",
    )
    async def admin_remove_user_cmd(
        interaction: discord.Interaction,
        user_id: str,
        delete_related: bool = True,
        confirm: bool = False,
    ) -> None:
        await interaction.response.defer(ephemeral=True)
        if not await _require_admin(interaction):
            return

        try:
            target_doc = await bot.db.find_user_for_admin_removal(user_id)
            if target_doc is None:
                await interaction.followup.send(
                    f"No user record found matching `{user_id}`.", ephemeral=True
                )
                return

            res = await bot.db.preview_or_remove_user(
                target_doc,
                delete_related=delete_related,
                confirm=confirm,
            )

            if res["deleted"]:
                uid_str = res["user_id"]
                if uid_str.isdigit():
                    uid_int = int(uid_str)
                    bot.invalidate_user_cache(uid_int)
                    bot._tasks_cache.pop(uid_int, None)

            mode_title = (
                "Admin Remove User — DELETED"
                if res["deleted"]
                else "Admin Remove User — DRY-RUN PREVIEW"
            )
            related_line = (
                f"• **Tasks:** `{res['tasks_count']}`\n"
                f"• **Sessions:** `{res['sessions_count']}`\n"
                f"• **Cycle History:** `{res['history_count']}`"
                if delete_related
                else "• **Related Records:** Skipped (`delete_related=False`)"
            )
            shared_note = (
                "\n\n⚠️ Another `users` document shares this Discord `user_id`, so related "
                "`tasks`/`day_sessions`/`cycle_history` rows were preserved."
                if delete_related and res["shared_user_id_exists"]
                else ""
            )
            footer_note = (
                "\n\nRe-run with `confirm:True` to permanently delete this exact document."
                if not res["deleted"]
                else ""
            )

            embed = discord.Embed(
                title=mode_title,
                description=(
                    f"• **Display Name:** {res['display_name']}\n"
                    f"• **Discord User ID:** `{res['user_id']}`\n"
                    f"• **Appwrite `$id`:** `{res['doc_id']}`\n"
                    f"• **Cycle RP:** `{res['cycle_rp']:,}` • **Level:** `{res['level']}`\n\n"
                    f"{related_line}{shared_note}{footer_note}"
                )[:4000],
                color=0xF85149 if res["deleted"] else 0x7AA2F7,
            )
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as exc:
            logger.exception("Error in /admin-remove-user for %s: %s", user_id, exc)
            await interaction.followup.send(f"Admin remove-user error: `{exc}`", ephemeral=True)


def main() -> None:
    config = Config.from_env()
    config.validate()
    db = AppwriteDB(config)
    bot = YearArcBot(config, db)
    register_commands(bot)
    bot.run(config.discord_bot_token)


if __name__ == "__main__":
    main()
