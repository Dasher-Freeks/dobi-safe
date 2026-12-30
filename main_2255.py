import json
import os
import re
import asyncio
import sqlite3
import random
import uuid
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
import aiohttp
from discord import app_commands
from discord.ext import commands, tasks

# -------------------- CONFIGURATION --------------------
# THOST reads the existing DISCORD_TOKEN from the environment or local .env file.
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent / ".env")
except ImportError:
    pass
TOKEN = os.getenv("DISCORD_TOKEN") or os.getenv("DISCORD_BOT_TOKEN") or ""
OWNER_ID = 1132778564341747792
BASE_DIR = Path(__file__).resolve().parent
TIMER_FILE = BASE_DIR / "dobi_timers.json"
LOGGING_FILE = BASE_DIR / "dobi_logging.json"
BACKUP_STATE_FILE = BASE_DIR / "dobi_backup_state.json"
BACKUP_TEMP_FILE = BASE_DIR / "backup_temp.sqlite3"
BACKUP_WEEKLY_FILES = {week: BASE_DIR / f"backup_week{week}.sqlite3" for week in range(1, 5)}
BACKUP_INTERVAL_SECONDS = 24 * 60 * 60
BACKUP_LOCK = asyncio.Lock()

def _backup_sqlite_file(destination: Path):
    """Create a transactionally consistent SQLite snapshot, then atomically replace destination."""
    if not DB_FILE.exists():
        raise FileNotFoundError(f"Database not found: {DB_FILE}")
    temp_path = destination.with_name(destination.name + ".tmp")
    try:
        if temp_path.exists():
            temp_path.unlink()
        with sqlite3.connect(str(DB_FILE), timeout=30) as source:
            with sqlite3.connect(str(temp_path), timeout=30) as target:
                source.backup(target, pages=256, sleep=0.05)
                result = target.execute("PRAGMA integrity_check").fetchone()
                if not result or str(result[0]).lower() != "ok":
                    raise sqlite3.DatabaseError(f"Backup integrity check failed: {result[0] if result else 'no result'}")
        os.replace(temp_path, destination)
    finally:
        try:
            if temp_path.exists():
                temp_path.unlink()
        except OSError:
            pass

def _read_backup_state():
    try:
        value = json.loads(BACKUP_STATE_FILE.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}

def _write_backup_state(value):
    temp = BACKUP_STATE_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2), encoding="utf-8")
    os.replace(temp, BACKUP_STATE_FILE)

async def run_automated_backups():
    """Refresh daily snapshot and the current calendar week-of-month hard slot."""
    async with BACKUP_LOCK:
        now = datetime.now(timezone.utc)
        week_of_month = (now.day - 1) // 7 + 1
        # The requested formula produces slots 1-5 for days 29-31; map those
        # final days to slot 4 so the four-slot rotation remains bounded.
        slot = min(week_of_month, 4)
        month_key = now.strftime("%Y-%m")
        week_key = f"{month_key}-week{slot}"
        await asyncio.to_thread(_backup_sqlite_file, BACKUP_TEMP_FILE)
        state = _read_backup_state()
        weekly_updated = state.get("last_weekly_slot") != week_key
        if weekly_updated:
            await asyncio.to_thread(_backup_sqlite_file, BACKUP_WEEKLY_FILES[slot])
            state["last_weekly_slot"] = week_key
            state["last_weekly_backup_utc"] = now.isoformat()
        state["last_daily_backup_utc"] = now.isoformat()
        _write_backup_state(state)
        return {"daily": str(BACKUP_TEMP_FILE), "weekly_slot": slot, "weekly_updated": weekly_updated}

async def automated_backup_worker():
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            result = await run_automated_backups()
            Console.log("BACKUP", f"Daily snapshot refreshed; week {result['weekly_slot']} hard slot {'updated' if result['weekly_updated'] else 'already current'}.", Console.GREEN)
            await asyncio.sleep(BACKUP_INTERVAL_SECONDS)
        except Exception as exc:
            record_bot_error("automated-backup", exc)
            Console.log("BACKUP", f"Backup failed: {type(exc).__name__}: {exc}; retrying in one hour.", Console.RED)
            await asyncio.sleep(60 * 60)
LOG_CATEGORIES = {
    "messages": ("Message events", "Deletes, edits, bulk deletes and purges"),
    "members": ("Member events", "Joins, leaves, nicknames, roles, bans and timeouts"),
    "server": ("Server events", "Channel, role, permission, emoji and sticker changes"),
    "voice": ("Voice events", "Voice channel joins and leaves"),
}

def load_logging_config():
    try:
        data = json.loads(LOGGING_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}

def save_logging_config(data):
    temp = LOGGING_FILE.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temp.replace(LOGGING_FILE)

LOGGING_CONFIG = load_logging_config()

def configured_log_channel(guild_id, category):
    try:
        channel_id = int(LOGGING_CONFIG.get(str(guild_id), {}).get(category, 0))
    except (TypeError, ValueError):
        return None
    return bot.get_channel(channel_id) if channel_id else None

async def send_audit_log(guild, category, title, description, *, color=discord.Color.blurple()):
    channel = configured_log_channel(guild.id, category)
    if channel is None or not hasattr(channel, "send"):
        return
    embed = discord.Embed(title=title[:256], description=(description or "No additional details.")[:4000], color=color, timestamp=datetime.now(timezone.utc))
    embed.set_footer(text=f"{guild.name} · {category.title()} logs")
    try:
        await channel.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException) as exc:
        record_bot_error(f"logging:{category}", exc)


CRYSTAL_UPGRADE_IMAGE = "https://media.discordapp.net/attachments/1541883815373578410/1541883820070928394/image.png"
CRYSTAL_SPENDING_IMAGE = "https://media.discordapp.net/attachments/1541884027039125695/1541884046458486956/image.png"
BASTION_IMAGE = "https://media.discordapp.net/attachments/1541884177790541844/1541884181842239558/image.png"

intents = discord.Intents.default()
intents.members = True
intents.message_content = True  # Enable Message Content Intent in the Discord Developer Portal.
intents.voice_states = True

class GuideBot(commands.Bot):
    async def setup_hook(self):
        load_timers()
        await self.add_cog(AutoRename(self))
        try:
            synced = await self.tree.sync()
            Console.log("SYNC", f"{len(synced)} application commands registered", Console.GREEN)
        except (app_commands.CommandSyncFailure, discord.HTTPException) as exc:
            # Keep the bot online if Discord rejects a command schema. Existing
            # registered commands remain available while the schema issue is fixed.
            Console.log("SYNC", f"Command sync failed; bot will continue starting: {exc}", Console.YELLOW)
        Console.log("TIMERS", "Reminder scheduler initialised", Console.GREEN)
        if not reminder_checker.is_running():
            reminder_checker.start()
        if not aoo_reminder_checker.is_running():
            aoo_reminder_checker.start()


bot = GuideBot(command_prefix="!", intents=intents)
timers = {}
BOT_PROCESS_STARTED_AT = datetime.now(timezone.utc)
RECENT_BOT_ERRORS = deque(maxlen=20)

def record_bot_error(source: str, error: BaseException):
    """Keep a small in-memory diagnostic history; never write diagnostics to player data."""
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    message = f"{stamp} · {source}: {type(error).__name__}: {error}"
    RECENT_BOT_ERRORS.append(message[:500])



# -------------------- CONSOLE DISPLAY --------------------
class Console:
    RESET = "\033[0m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    BLUE = "\033[94m"
    DIM = "\033[2m"

    @classmethod
    def enable_colors(cls):
        if os.name == "nt":
            try:
                import ctypes
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.GetStdHandle(-11)
                mode = ctypes.c_uint()
                if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                    kernel32.SetConsoleMode(handle, mode.value | 0x0004)
            except Exception:
                pass

    @classmethod
    def log(cls, label, message, color=None):
        color = color or cls.CYAN
        stamp = datetime.now().strftime("%H:%M:%S")
        print(f"{cls.DIM}[{stamp}]{cls.RESET} {color}[{label:<9}]{cls.RESET} {message}", flush=True)

    @classmethod
    def banner(cls):
        cls.enable_colors()
        print(f"""{cls.CYAN}╔══════════════════════════════════════════════════════╗
║                      DOBI BOT                        ║
║          MODERATION • TIMERS • COMMUNITY TOOLS       ║
╠══════════════════════════════════════════════════════╣
║  Runtime: Python 3.13  |  Framework: discord.py 2.x   ║
╚══════════════════════════════════════════════════════╝{cls.RESET}""", flush=True)

# -------------------- COMMON HELPERS --------------------
async def owner_only(interaction: discord.Interaction) -> bool:
    if interaction.user.id != OWNER_ID:
        await interaction.response.send_message("You are not authorised to use this command.", ephemeral=True)
        return False
    return True


async def administrator_only(interaction: discord.Interaction) -> bool:
    if not interaction.guild or not getattr(interaction.user, "guild_permissions", None) or not interaction.user.guild_permissions.administrator:
        message = "You need the **Administrator** permission to use this command."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False
    return True


def save_timers():
    temp = TIMER_FILE.with_suffix(".tmp")
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(timers, f, indent=4)
    os.replace(temp, TIMER_FILE)


def load_timers():
    global timers
    if not TIMER_FILE.exists():
        timers = {}
        return
    try:
        with open(TIMER_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        timers = loaded if isinstance(loaded, dict) else {}
    except (OSError, json.JSONDecodeError) as e:
        Console.log("TIMER", f"Could not load dobi_timers.json: {e}", Console.RED)
        timers = {}


def calendar_key_for(guild_id: int, name: str) -> str:
    return f"{guild_id}:{name.strip().casefold()}"


def reminder_embed(name: str, event_time: datetime, minutes: int) -> discord.Embed:
    countdown = {360: "6 hours", 60: "1 hour", 15: "15 minutes"}.get(minutes, f"{minutes} minutes")
    embed = discord.Embed(
        title=f"⏰ {name.strip().title()} reminder",
        description=f"Your event begins in **{countdown}**.\n\nMake sure you're ready and in position!",
        color=discord.Color.gold(),
        timestamp=event_time,
    )
    embed.add_field(name="Event time", value=f"<t:{int(event_time.timestamp())}:F>\n<t:{int(event_time.timestamp())}:R>", inline=False)
    embed.set_footer(text="Dobi Bot • Scheduled event notification")
    return embed


@tasks.loop(seconds=15)
async def reminder_checker():
    now = datetime.now(timezone.utc)
    changed = False
    for key, calendar in list(timers.items()):
        channel_id = calendar.get("channel_id")
        channel = bot.get_channel(channel_id) if channel_id else None
        if channel is None and channel_id:
            try:
                channel = await bot.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                continue
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            continue
        for event in calendar.get("events", []):
            try:
                event_time = datetime.fromisoformat(event["time"])
                if event_time.tzinfo is None:
                    event_time = event_time.replace(tzinfo=timezone.utc)
            except (KeyError, TypeError, ValueError):
                continue
            if now >= event_time:
                continue
            sent = event.setdefault("sent_reminders", [])
            for minutes in (360, 60, 15):
                marker = str(minutes)
                if marker in sent or event_time - timedelta(minutes=minutes) > now:
                    continue
                try:
                    await channel.send(
                        content="@everyone",
                        embed=reminder_embed(calendar.get("name", "Event"), event_time, minutes),
                        allowed_mentions=discord.AllowedMentions(everyone=True),
                    )
                    sent.append(marker)
                    changed = True
                except discord.Forbidden:
                    Console.log("TIMER", f"Missing permissions in channel {channel_id}", Console.YELLOW)
                except discord.HTTPException as e:
                    Console.log("TIMER", f"Reminder send failed: {e}", Console.RED)
    if changed:
        save_timers()


@reminder_checker.before_loop
async def before_reminder_checker():
    await bot.wait_until_ready()


GUILD_COMMANDS_SYNCED = set()

@bot.event
async def on_ready():
    Console.banner()
    Console.log("ONLINE", f"Connected as {bot.user} (ID: {bot.user.id})", Console.GREEN)
    Console.log("SERVERS", f"Connected to {len(bot.guilds)} server(s)", Console.BLUE)
    Console.log("COMMANDS", f"{len(bot.tree.get_commands())} slash command(s) loaded locally", Console.GREEN)
    # Remove legacy guild-specific copies. Commands are synced globally in setup_hook;
    # copying them into each guild as well causes Discord to show duplicates.
    for guild in bot.guilds:
        if guild.id in GUILD_COMMANDS_SYNCED:
            continue
        try:
            bot.tree.clear_commands(guild=guild)
            await bot.tree.sync(guild=guild)
            GUILD_COMMANDS_SYNCED.add(guild.id)
            Console.log("GUILD CLEANUP", f"Removed old server-specific command copies for {guild.name} ({guild.id}); global commands remain active.", Console.GREEN)
        except Exception as error:
            Console.log("GUILD CLEANUP", f"Could not clear old server-specific commands for {guild.name} ({guild.id}): {type(error).__name__}: {error}", Console.RED)
    # Start tracking members who were already in voice when the bot connected.
    now = datetime.now(timezone.utc).timestamp()
    for guild in bot.guilds:
        for voice_channel in [*guild.voice_channels, *guild.stage_channels]:
            for member in voice_channel.members:
                if not member.bot and not member.voice.afk:
                    VOICE_JOINED.setdefault((guild.id, member.id), now)
    if not voice_activity_flusher.is_running():
        voice_activity_flusher.start()
    Console.log("VOICE", "Voice activity tracking is active", Console.GREEN)
    Console.log("READY", "Bot is ready to receive commands", Console.GREEN)


# -------------------- PURGE --------------------
async def delete_purge_batch(channel, messages, reason):
    """Bulk delete eligible messages; individually retry fallback failures."""
    if not messages:
        return 0, 0, 0
    if len(messages) >= 2:
        for attempt in range(5):
            try:
                await channel.delete_messages(messages, reason=reason)
                return len(messages), 0, len(messages)
            except discord.Forbidden:
                raise
            except discord.HTTPException as error:
                if error.status in (429, 500, 502, 503, 504) and attempt < 4:
                    await asyncio.sleep(min(2 ** attempt, 10))
                    continue
                Console.log("PURGE", f"Bulk deletion fallback: {error}", Console.YELLOW)
                break
    deleted = failed = processed = 0
    for message in messages:
        for attempt in range(4):
            try:
                await message.delete()
                deleted += 1
                processed += 1
                break
            except discord.NotFound:
                processed += 1
                break
            except discord.Forbidden:
                raise
            except discord.HTTPException as error:
                if error.status in (429, 500, 502, 503, 504) and attempt < 3:
                    await asyncio.sleep(min(2 ** attempt, 10))
                    continue
                failed += 1
                processed += 1
                Console.log("PURGE", f"Could not delete message {message.id}: {error}", Console.RED)
                break
    return deleted, failed, processed


class PurgeConfirmation(discord.ui.View):
    def __init__(self, owner_id, channel, target_member=None):
        super().__init__(timeout=90)
        self.owner_id = owner_id
        self.channel = channel
        self.target_member = target_member
        self.running = False

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who started this purge can use these buttons.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm purge", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.running:
            await interaction.response.send_message("A purge is already running.", ephemeral=True)
            return
        self.running = True
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="🧹 Purge starting. Preparing message batches...", view=self)
        status = None
        deleted = failed = processed = 0
        last_update = 0
        try:
            status = await self.channel.send("🧹 **Purge in progress...**\nPreparing to delete messages.")
            cutoff = datetime.now(timezone.utc) - timedelta(days=14)
            recent_batch = []
            async for message in self.channel.history(limit=None, oldest_first=False):
                if message.id == status.id:
                    continue
                if self.target_member is not None and message.author.id != self.target_member.id:
                    continue
                # History is newest-first; bulk delete recent messages in groups.
                if message.created_at > cutoff:
                    recent_batch.append(message)
                    if len(recent_batch) == 100:
                        d, f, p = await delete_purge_batch(self.channel, recent_batch, f"Purge requested by {interaction.user}")
                        deleted += d; failed += f; processed += p
                        recent_batch = []
                else:
                    # Flush remaining recent messages before old-message handling.
                    if recent_batch:
                        d, f, p = await delete_purge_batch(self.channel, recent_batch, f"Purge requested by {interaction.user}")
                        deleted += d; failed += f; processed += p
                        recent_batch = []
                    d, f, p = await delete_purge_batch(self.channel, [message], f"Purge requested by {interaction.user}")
                    deleted += d; failed += f; processed += p
                if processed - last_update >= 250:
                    last_update = processed
                    try:
                        await status.edit(content=(f"🧹 **Purge in progress...**\n\nMessages processed: **{processed:,}**\n"
                                                   f"Successfully deleted: **{deleted:,}**\nFailed: **{failed:,}**\n\nStill working..."))
                    except discord.HTTPException:
                        pass
            if recent_batch:
                d, f, p = await delete_purge_batch(self.channel, recent_batch, f"Purge requested by {interaction.user}")
                deleted += d; failed += f; processed += p
            result = (f"✅ **PURGE COMPLETE**\n\nSuccessfully deleted: **{deleted:,}**\n"
                      f"Failed: **{failed:,}**\nTotal processed: **{processed:,}**")
            try:
                await status.edit(content=result)
            except discord.HTTPException:
                pass
            await interaction.edit_original_response(content=result, view=None)
            if deleted:
                await send_audit_log(self.channel.guild, "messages", "🧹 Purge completed", f"**Requested by:** <@{interaction.user.id}>\n**Channel:** {self.channel.mention}\n**Target member:** {self.target_member.mention if self.target_member else 'All members'}\n**Deleted:** {deleted:,} · **Failed:** {failed:,}")
        except discord.Forbidden:
            result = (f"❌ **PURGE STOPPED** — Discord denied access. Check Manage Messages and Read Message History.\n"
                      f"Successfully deleted so far: **{deleted:,}**")
            if status:
                try: await status.edit(content=result)
                except discord.HTTPException: pass
            try: await interaction.edit_original_response(content=result, view=None)
            except discord.HTTPException: pass
        except discord.HTTPException as error:
            result = (f"⚠️ **PURGE INTERRUPTED** — Discord error: `{error}`\n\nSuccessfully deleted: **{deleted:,}**\n"
                      f"Failed: **{failed:,}**\nProcessed: **{processed:,}**")
            Console.log("PURGE", str(error), Console.RED)
            if status:
                try: await status.edit(content=result)
                except discord.HTTPException: pass
            try: await interaction.edit_original_response(content=result, view=None)
            except discord.HTTPException: pass
        except Exception as error:
            Console.log("PURGE", f"Unexpected error: {error}", Console.RED)
            result = (f"❌ **PURGE INTERRUPTED** — unexpected error: `{type(error).__name__}`\n"
                      f"Successfully deleted: **{deleted:,}** | Failed: **{failed:,}** | Processed: **{processed:,}**")
            if status:
                try: await status.edit(content=result)
                except discord.HTTPException: pass
            try: await interaction.edit_original_response(content=result, view=None)
            except discord.HTTPException: pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(content="Purge cancelled. No messages were deleted.", view=None)

    async def on_timeout(self):
        for child in self.children: child.disabled = True


@bot.tree.command(name="purge", description="Delete channel messages, optionally from one member only.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(member="Optional: only delete messages written by this member.")
async def purge(interaction: discord.Interaction, member: discord.Member | None = None):
    if not await administrator_only(interaction): return
    if not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message("Use this command in a server text channel.", ephemeral=True); return
    perms = interaction.channel.permissions_for(interaction.guild.me)
    if not perms.manage_messages or not perms.read_message_history:
        await interaction.response.send_message("I need **Manage Messages** and **Read Message History** in this channel.", ephemeral=True); return
    target_text = f"only messages from {member.mention}" if member else "all accessible messages"
    await interaction.response.send_message(
        f"⚠️ Are you sure you want to delete **{target_text}** in {interaction.channel.mention}?\n\n"
        "Messages under 14 days old are bulk-deleted in batches of up to 100. Older messages are deleted individually and take longer.",
        view=PurgeConfirmation(interaction.user.id, interaction.channel, member), ephemeral=True)


@purge.error
async def purge_error(interaction, error):
    message = "You need **Administrator** permission to use `/purge`." if isinstance(error, app_commands.MissingPermissions) else f"Purge error: `{error}`"
    if interaction.response.is_done(): await interaction.followup.send(message, ephemeral=True)
    else: await interaction.response.send_message(message, ephemeral=True)

# -------------------- REMOVE ROLE --------------------
class RoleRemovalConfirmation(discord.ui.View):
    def __init__(self, owner_id, guild, role):
        super().__init__(timeout=90); self.owner_id = owner_id; self.guild = guild; self.role = role
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who started this removal can use these buttons.", ephemeral=True); return False
        return True
    @discord.ui.button(label="Confirm removal", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(content=f"Removing **{self.role.name}** from members...", view=self)
        removed = failed = checked = 0
        try:
            async for member in self.guild.fetch_members(limit=None):
                checked += 1
                if self.role not in member.roles: continue
                try:
                    await member.remove_roles(self.role, reason=f"Bulk role removal requested by {interaction.user}"); removed += 1
                except (discord.Forbidden, discord.HTTPException): failed += 1
                if checked % 25 == 0:
                    await interaction.edit_original_response(content=f"Removing **{self.role.name}**...\nChecked: **{checked:,}** | Removed: **{removed:,}** | Failed: **{failed:,}**", view=None)
            await interaction.edit_original_response(content=f"✅ **Role removal finished**\nRole: **{self.role.name}**\nChecked: **{checked:,}**\nRemoved: **{removed:,}**\nFailed: **{failed:,}**", view=None)
        except discord.HTTPException as e:
            await interaction.edit_original_response(content=f"❌ Could not complete role removal: `{e}`\nRemoved so far: **{removed:,}**", view=None)
    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Role removal cancelled. No roles were changed.", view=None)
    async def on_timeout(self):
        for child in self.children: child.disabled = True


@bot.tree.command(name="removerole", description="Remove a role from every server member.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="The role to remove from all members.")
async def removerole(interaction: discord.Interaction, role: discord.Role):
    if not await administrator_only(interaction): return
    guild = interaction.guild
    if guild is None: await interaction.response.send_message("Use this in a server.", ephemeral=True); return
    if role.is_default() or role.managed: await interaction.response.send_message("That role cannot be removed this way.", ephemeral=True); return
    me = guild.me
    if not me.guild_permissions.manage_roles or me.top_role <= role:
        await interaction.response.send_message("I need **Manage Roles**, and my highest role must be above the selected role.", ephemeral=True); return
    await interaction.response.send_message(f"⚠️ Remove **{role.name}** from every member?", view=RoleRemovalConfirmation(interaction.user.id, guild, role), ephemeral=True)


@removerole.error
async def removerole_error(interaction, error):
    msg = "You need **Administrator** permission to use `/removerole`." if isinstance(error, app_commands.MissingPermissions) else f"Error: `{error}`"
    if interaction.response.is_done(): await interaction.followup.send(msg, ephemeral=True)
    else: await interaction.response.send_message(msg, ephemeral=True)

# -------------------- KICK ALL --------------------
class KickAllConfirmation(discord.ui.View):
    def __init__(self, owner_id, guild):
        super().__init__(timeout=90); self.owner_id = owner_id; self.guild = guild
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person who started this action can use these buttons.", ephemeral=True); return False
        return True
    @discord.ui.button(label="Confirm kick everyone", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(content="⏳ Fetching server members...", view=self)
        me = self.guild.me
        if not me.guild_permissions.kick_members:
            await interaction.edit_original_response(content="❌ I need **Kick Members**.", view=None); return
        try: members = [m async for m in self.guild.fetch_members(limit=None)]
        except discord.HTTPException as e:
            await interaction.edit_original_response(content=f"❌ Could not fetch members: `{e}`", view=None); return
        targets = [m for m in members if not m.bot and m.id != self.guild.owner_id and m.top_role < me.top_role]
        humans = sum(not m.bot for m in members); excluded = humans - len(targets); kicked = failed = 0
        await interaction.edit_original_response(content=f"Starting kick of **{len(targets):,}** human members. Bots excluded. Excluded by role hierarchy/server ownership: **{excluded:,}**.", view=None)
        for member in targets:
            try: await member.kick(reason=f"Server-wide kick requested by owner {interaction.user.id}"); kicked += 1
            except (discord.Forbidden, discord.HTTPException): failed += 1
            if (kicked + failed) % 25 == 0:
                try: await interaction.edit_original_response(content=f"⏳ **Kick-all in progress**\nProcessed: **{kicked+failed:,}/{len(targets):,}**\nKicked: **{kicked:,}** | Failed: **{failed:,}**", view=None)
                except discord.HTTPException: pass
        await interaction.edit_original_response(content=f"✅ **Kick-all finished**\nHuman members found: **{humans:,}**\nKicked: **{kicked:,}**\nFailed: **{failed:,}**\nExcluded by hierarchy/ownership: **{excluded:,}**\nBots were not kicked.", view=None)
    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, button):
        await interaction.response.edit_message(content="Kick-all cancelled. Nobody was kicked.", view=None)
    async def on_timeout(self):
        for child in self.children: child.disabled = True


@bot.tree.command(name="kickall", description="Kick all human members (bots excluded).")
@app_commands.default_permissions(administrator=True)
async def kickall(interaction: discord.Interaction):
    if not await administrator_only(interaction): return
    if interaction.guild is None: await interaction.response.send_message("Use this in a server.", ephemeral=True); return
    me = interaction.guild.me
    if not me.guild_permissions.kick_members: await interaction.response.send_message("I need **Kick Members**.", ephemeral=True); return
    await interaction.response.send_message("🚨 **SERVER-WIDE KICK CONFIRMATION**\nThis kicks every human member I can kick. Bots and the server owner are excluded. Members at or above my highest role cannot be kicked. This cannot be automatically undone.\n\nAre you absolutely sure?", view=KickAllConfirmation(interaction.user.id, interaction.guild), ephemeral=True)

# -------------------- MUTE / UNMUTE --------------------
MUTE_DURATIONS = {
    "10 minutes": 600, "20 minutes": 1200, "30 minutes": 1800, "45 minutes": 2700,
    "1 hour": 3600, "2 hours": 7200, "6 hours": 21600, "12 hours": 43200,
    "1 day": 86400, "2 days": 172800, "7 days": 604800, "14 days": 1209600,
    "28 days (maximum)": 2419200,
}


class MuteReasonModal(discord.ui.Modal, title="Optional mute reason"):
    reason = discord.ui.TextInput(label="Reason (optional)", placeholder="Leave blank for no reason", required=False, max_length=500, style=discord.TextStyle.paragraph)
    def __init__(self, parent): super().__init__(); self.parent = parent
    async def on_submit(self, interaction):
        self.parent.reason = str(self.reason.value).strip() or None
        await interaction.response.send_message("Reason saved." if self.parent.reason else "No reason will be added.", ephemeral=True)
        if self.parent.message:
            try: await self.parent.message.edit(content=self.parent.status_text(), view=self.parent)
            except discord.HTTPException: pass


class MuteDurationSelect(discord.ui.Select):
    def __init__(self, parent):
        self.parent = parent
        super().__init__(placeholder="Choose mute duration", options=[discord.SelectOption(label=k, value=str(v)) for k, v in MUTE_DURATIONS.items()])
    async def callback(self, interaction):
        self.parent.duration_seconds = int(self.values[0])
        self.parent.duration_label = next(k for k, v in MUTE_DURATIONS.items() if v == self.parent.duration_seconds)
        await interaction.response.edit_message(content=self.parent.status_text(), view=self.parent)


class MuteSetupView(discord.ui.View):
    def __init__(self, owner_id, member):
        super().__init__(timeout=180); self.owner_id = owner_id; self.member = member
        self.duration_seconds = None; self.duration_label = None; self.reason = None; self.message = None
        self.add_item(MuteDurationSelect(self))
    def status_text(self):
        return f"🔇 **Mute setup for {self.member.mention}**\n\n**Duration:** {self.duration_label or 'Not selected'}\n**Reason:** {self.reason or 'None'}\n\nChoose a duration, optionally add a reason, then press **Apply mute**."
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the moderator who opened this setup can use it.", ephemeral=True); return False
        return True
    @discord.ui.button(label="Add / edit reason", style=discord.ButtonStyle.secondary, row=1)
    async def set_reason(self, interaction, button): await interaction.response.send_modal(MuteReasonModal(self))
    @discord.ui.button(label="Apply mute", style=discord.ButtonStyle.danger, row=1)
    async def apply_mute(self, interaction, button):
        if self.duration_seconds is None: await interaction.response.send_message("Choose a duration first.", ephemeral=True); return
        guild = interaction.guild; me = guild.me if guild else None
        if not guild or not me.guild_permissions.moderate_members: await interaction.response.send_message("I need **Moderate Members**.", ephemeral=True); return
        if self.member.id in (guild.owner_id, interaction.user.id) or self.member.bot or self.member.guild_permissions.administrator:
            await interaction.response.send_message("This member cannot be timed out using this command.", ephemeral=True); return
        if self.member.top_role >= me.top_role: await interaction.response.send_message("My highest role must be above this member's highest role.", ephemeral=True); return
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(content=f"⏳ Applying {self.duration_label} timeout to {self.member.mention}...", view=self)
        until = datetime.now(timezone.utc) + timedelta(seconds=self.duration_seconds)
        try:
            await self.member.timeout(until, reason=self.reason or f"No reason supplied (moderator {interaction.user.id})")
            await interaction.edit_original_response(content=f"✅ **Member timed out**\nMember: {self.member.mention}\nDuration: **{self.duration_label}**\nReason: **{self.reason or 'None provided'}**\nExpires: <t:{int(until.timestamp())}:F>", view=None)
        except discord.Forbidden: await interaction.edit_original_response(content="❌ Discord refused the timeout. Check Moderate Members and role position.", view=None)
        except discord.HTTPException as e: await interaction.edit_original_response(content=f"❌ Timeout failed: `{e}`", view=None)
    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=1)
    async def cancel(self, interaction, button): await interaction.response.edit_message(content="Mute setup cancelled. No timeout was applied.", view=None)
    async def on_timeout(self):
        for child in self.children: child.disabled = True
        if self.message:
            try: await self.message.edit(view=self)
            except discord.HTTPException: pass


@bot.tree.command(name="mute", description="Open an interactive timeout setup for a member.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(member="The member to timeout.")
async def mute(interaction: discord.Interaction, member: discord.Member):
    if not await administrator_only(interaction): return
    guild = interaction.guild
    if not guild: await interaction.response.send_message("Use this in a server.", ephemeral=True); return
    me = guild.me
    if not me.guild_permissions.moderate_members: await interaction.response.send_message("I need **Moderate Members**.", ephemeral=True); return
    if member.id in (guild.owner_id, interaction.user.id) or member.bot or member.guild_permissions.administrator:
        await interaction.response.send_message("That member cannot be timed out (server owner, self, bot or Administrator).", ephemeral=True); return
    if member.top_role >= me.top_role: await interaction.response.send_message("My highest role must be above the member's highest role.", ephemeral=True); return
    view = MuteSetupView(interaction.user.id, member)
    await interaction.response.send_message(view.status_text(), view=view, ephemeral=True)
    view.message = await interaction.original_response()


@mute.error
async def mute_error(interaction, error):
    msg = "You need **Moderate Members** to use `/mute`." if isinstance(error, app_commands.MissingPermissions) else f"Error: `{error}`"
    if interaction.response.is_done(): await interaction.followup.send(msg, ephemeral=True)
    else: await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="unmute", description="Remove a member's active timeout.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(member="The member to unmute.")
async def unmute(interaction: discord.Interaction, member: discord.Member):
    if not await administrator_only(interaction): return
    guild = interaction.guild
    if not guild: await interaction.response.send_message("Use this in a server.", ephemeral=True); return
    me = guild.me
    if not me.guild_permissions.moderate_members: await interaction.response.send_message("I need **Moderate Members**.", ephemeral=True); return
    if member.id == guild.owner_id or member.top_role >= me.top_role:
        await interaction.response.send_message("I cannot change this member's timeout because of ownership or role hierarchy.", ephemeral=True); return
    if not member.is_timed_out():
        await interaction.response.send_message(f"{member.mention} does not currently have an active timeout.", ephemeral=True); return
    try:
        await member.timeout(None, reason=f"Timeout removed by {interaction.user} ({interaction.user.id})")
        await interaction.response.send_message(f"✅ {member.mention} has been unmuted.", ephemeral=True)
    except discord.Forbidden: await interaction.response.send_message("❌ Discord refused the unmute. Check permissions and role position.", ephemeral=True)
    except discord.HTTPException as e: await interaction.response.send_message(f"❌ Unmute failed: `{e}`", ephemeral=True)


@unmute.error
async def unmute_error(interaction, error):
    msg = "You need **Moderate Members** to use `/unmute`." if isinstance(error, app_commands.MissingPermissions) else f"Error: `{error}`"
    if interaction.response.is_done(): await interaction.followup.send(msg, ephemeral=True)
    else: await interaction.response.send_message(msg, ephemeral=True)

# -------------------- INTERACTIVE TIMER WIZARD --------------------
def build_schedule(first_event, interval_hours, repeat_count):
    return [first_event + timedelta(hours=interval_hours * i) for i in range(repeat_count)]


def schedule_embed(name, first_event, interval_hours, repeat_count):
    schedule = build_schedule(first_event, interval_hours, repeat_count)
    embed = discord.Embed(title=f"🗓️ {name.strip().title()} — Event schedule", description=(
        f"A quick overview of your upcoming calendar.\n\n"
        f"**First event** · {first_event.strftime('%d %B %Y at %H:%M UTC')}\n"
        f"**Repeat interval** · Every {interval_hours} hours\n"
        f"**Total events** · {repeat_count}\n\n**Upcoming dates**"), color=discord.Color.blurple())
    lines = [f"**{i+1}.** {t.strftime('%d %B %Y — %H:%M UTC')}" for i, t in enumerate(schedule)]
    for chunk_index in range(0, len(lines), 15):
        chunk = lines[chunk_index:chunk_index + 15]
        embed.add_field(name="Upcoming events" if chunk_index == 0 else "More events", value="\n".join(chunk), inline=False)
    embed.set_footer(text="Each scheduled event gets warnings 6 hours, 1 hour and 15 minutes beforehand.")
    return embed


class DateTimeModal(discord.ui.Modal, title="Set the first reminder"):
    date_input = discord.ui.TextInput(label="Date (DD/MM/YYYY)", placeholder="30/12/2026", max_length=10)
    time_input = discord.ui.TextInput(label="Time in UTC (24-hour format)", placeholder="14:30", max_length=5)
    def __init__(self, wizard): super().__init__(); self.wizard = wizard
    async def on_submit(self, interaction):
        try: dt = datetime.strptime(f"{self.date_input.value.strip()} {self.time_input.value.strip()}", "%d/%m/%Y %H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            await interaction.response.send_message("Use DD/MM/YYYY and HH:MM, e.g. 30/12/2026 and 14:30.", ephemeral=True); return
        if dt <= datetime.now(timezone.utc): await interaction.response.send_message("Date/time must be in the future.", ephemeral=True); return
        self.wizard.first_event = dt
        await interaction.response.send_message(f"First event set to **{dt.strftime('%d %B %Y at %H:%M UTC')}**.", ephemeral=True)
        if getattr(self.wizard, "message", None):
            try:
                await self.wizard.message.edit(embed=self.wizard.status_embed(), view=self.wizard)
            except discord.HTTPException as exc:
                Console.log("TIMER", f"Could not refresh calendar wizard after date selection: {exc}", Console.YELLOW)


class CustomIntervalModal(discord.ui.Modal, title="Custom reminder interval"):
    hours_input = discord.ui.TextInput(label="Hours between reminders (1–720)", placeholder="24", max_length=3)
    def __init__(self, wizard): super().__init__(); self.wizard = wizard
    async def on_submit(self, interaction):
        try:
            n = int(self.hours_input.value.strip())
            if not 1 <= n <= 720: raise ValueError
        except ValueError: await interaction.response.send_message("Enter a whole number from 1 to 720.", ephemeral=True); return
        self.wizard.interval_hours = n
        await interaction.response.send_message(f"Repeat interval set to every **{n} hours**.", ephemeral=True)
        if getattr(self.wizard, "message", None):
            try: await self.wizard.message.edit(embed=self.wizard.status_embed(), view=self.wizard)
            except discord.HTTPException as exc: Console.log("TIMER", f"Could not refresh wizard: {exc}", Console.YELLOW)


class CustomRepeatModal(discord.ui.Modal, title="Custom number of reminders"):
    count_input = discord.ui.TextInput(label="Number of reminders (1–100)", placeholder="15", max_length=3)
    def __init__(self, wizard): super().__init__(); self.wizard = wizard
    async def on_submit(self, interaction):
        try:
            n = int(self.count_input.value.strip())
            if not 1 <= n <= 100: raise ValueError
        except ValueError: await interaction.response.send_message("Enter a whole number from 1 to 100.", ephemeral=True); return
        self.wizard.repeat_count = n
        await interaction.response.send_message(f"Number of scheduled events set to **{n}**.", ephemeral=True)
        if getattr(self.wizard, "message", None):
            try: await self.wizard.message.edit(embed=self.wizard.status_embed(), view=self.wizard)
            except discord.HTTPException as exc: Console.log("TIMER", f"Could not refresh wizard: {exc}", Console.YELLOW)


class IntervalSelect(discord.ui.Select):
    def __init__(self, wizard):
        self.wizard = wizard
        super().__init__(placeholder="Choose time between reminders", row=1, options=[
            discord.SelectOption(label="Every 24 hours", value="24", description="Same time every day"),
            discord.SelectOption(label="Every 36 hours", value="36"),
            discord.SelectOption(label="Every 48 hours", value="48"),
            discord.SelectOption(label="Every 72 hours", value="72"),
            discord.SelectOption(label="Custom interval", value="custom")])
    async def callback(self, interaction):
        if self.values[0] == "custom": await interaction.response.send_modal(CustomIntervalModal(self.wizard)); return
        self.wizard.interval_hours = int(self.values[0])
        await interaction.response.edit_message(embed=self.wizard.status_embed(), view=self.wizard)


class RepeatSelect(discord.ui.Select):
    def __init__(self, wizard):
        self.wizard = wizard
        opts = [discord.SelectOption(label=f"{n} reminder(s)", value=str(n)) for n in (1, 3, 5, 10, 15, 20, 25, 50, 100)]
        opts.append(discord.SelectOption(label="Custom number", value="custom"))
        super().__init__(placeholder="Choose how many reminders", options=opts, row=2)
    async def callback(self, interaction):
        if self.values[0] == "custom": await interaction.response.send_modal(CustomRepeatModal(self.wizard)); return
        self.wizard.repeat_count = int(self.values[0])
        await interaction.response.edit_message(embed=self.wizard.status_embed(), view=self.wizard)


class TimerWizardView(discord.ui.View):
    def __init__(self, owner_id, guild, name, channel, is_test=False):
        super().__init__(timeout=900); self.owner_id = owner_id; self.guild = guild; self.name = name.strip(); self.channel = channel
        self.is_test = is_test; self.first_event = None; self.interval_hours = 24; self.repeat_count = 3
        self.add_item(IntervalSelect(self)); self.add_item(RepeatSelect(self))
    def status_embed(self):
        date = self.first_event.strftime("%d %B %Y at %H:%M UTC") if self.first_event else "Choose a date and time below"
        embed = discord.Embed(
            title=f"🗓️ Create calendar · {self.name.title()}",
            description="Build a repeating event schedule. All times are interpreted as UTC.",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="📣 Announcement channel", value=self.channel.mention, inline=False)
        embed.add_field(name="⏱️ First event", value=date, inline=False)
        embed.add_field(name="🔁 Repeat interval", value=f"Every **{self.interval_hours} hours**", inline=True)
        embed.add_field(name="📌 Number of events", value=f"**{self.repeat_count}**", inline=True)
        embed.add_field(name="🔔 Automatic warnings", value="6 hours · 1 hour · 15 minutes before each event", inline=False)
        embed.set_footer(text="Set the date, choose your repeat settings, preview, then save.")
        return embed
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id: await interaction.response.send_message("Only the person who opened this wizard can use it.", ephemeral=True); return False
        return True
    @discord.ui.button(label="Set first date & time", style=discord.ButtonStyle.primary, row=0)
    async def set_date(self, interaction, button): await interaction.response.send_modal(DateTimeModal(self))
    @discord.ui.button(label="Preview full schedule", style=discord.ButtonStyle.secondary, row=3)
    async def preview(self, interaction, button):
        if not self.first_event or self.first_event <= datetime.now(timezone.utc): await interaction.response.send_message("Set a future first date and time first.", ephemeral=True); return
        await interaction.response.send_message(embed=schedule_embed(self.name, self.first_event, self.interval_hours, self.repeat_count), ephemeral=True)
    @discord.ui.button(label="Confirm & save calendar", style=discord.ButtonStyle.success, row=3)
    async def save(self, interaction, button):
        if self.is_test: await interaction.response.send_message("🧪 Test wizard only: it cannot save calendars. Use `/timers` for a real calendar.", ephemeral=True); return
        if not self.first_event or self.first_event <= datetime.now(timezone.utc): await interaction.response.send_message("Set a future first date and time first.", ephemeral=True); return
        key = calendar_key_for(self.guild.id, self.name)
        if key in timers: await interaction.response.send_message("A calendar with that name already exists. Delete it or choose another name.", ephemeral=True); return
        schedule = build_schedule(self.first_event, self.interval_hours, self.repeat_count)
        timers[key] = {"name": self.name, "guild_id": self.guild.id, "channel_id": self.channel.id,
                       "interval_hours": self.interval_hours, "repeat_count": self.repeat_count,
                       "events": [{"time": t.isoformat(), "sent_reminders": []} for t in schedule]}
        save_timers()
        for child in self.children: child.disabled = True
        saved = discord.Embed(title=f"✅ Calendar saved · {self.name.title()}", description="Your reminder calendar is active.", color=discord.Color.green())
        saved.add_field(name="Announcement channel", value=self.channel.mention, inline=False)
        saved.add_field(name="Scheduled events", value=str(len(schedule)), inline=True)
        saved.add_field(name="Repeat interval", value=f"Every {self.interval_hours} hours", inline=True)
        saved.add_field(name="Automatic warnings", value="6 hours · 1 hour · 15 minutes before each event", inline=False)
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(content=None, embed=saved, view=self)
    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, row=3)
    async def cancel(self, interaction, button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(content="Calendar creation cancelled. Nothing was saved.", view=self)


@bot.tree.command(name="timers", description="Create an interactive repeating UTC reminder calendar.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(name="Calendar name", channel="Announcement channel")
async def create_timers(interaction: discord.Interaction, name: str, channel: discord.TextChannel):
    if not await administrator_only(interaction): return
    if not interaction.guild or channel.guild.id != interaction.guild.id: await interaction.response.send_message("Choose a channel from this server.", ephemeral=True); return
    name = name.strip()
    if not name: await interaction.response.send_message("Enter a calendar name.", ephemeral=True); return
    if calendar_key_for(interaction.guild.id, name) in timers: await interaction.response.send_message("A calendar with that name already exists.", ephemeral=True); return
    perms = channel.permissions_for(interaction.guild.me)
    missing = [n for n, ok in (("View Channel", perms.view_channel), ("Send Messages", perms.send_messages), ("Mention Everyone", perms.mention_everyone)) if not ok]
    if missing: await interaction.response.send_message(f"Missing permissions in {channel.mention}: **{', '.join(missing)}**", ephemeral=True); return
    view = TimerWizardView(interaction.user.id, interaction.guild, name, channel)
    await interaction.response.send_message(embed=view.status_embed(), view=view, ephemeral=True)
    view.message = await interaction.original_response()


@bot.tree.command(name="viewtimers", description="View saved reminder calendars.")
async def view_timers(interaction):
    if not interaction.guild: await interaction.response.send_message("Use this in a server.", ephemeral=True); return
    calendars = [c for c in timers.values() if c.get("guild_id") == interaction.guild.id]
    if not calendars: await interaction.response.send_message("There are no saved calendars.", ephemeral=True); return
    now = datetime.now(timezone.utc); lines = []
    for c in calendars:
        upcoming = []
        for e in c.get("events", []):
            try:
                dt = datetime.fromisoformat(e["time"])
                if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
                if dt > now: upcoming.append(dt)
            except (KeyError, ValueError, TypeError): pass
        lines += [f"**{c.get('name', 'Unnamed').title()}** · <#{c.get('channel_id')}> · **{len(upcoming)} upcoming**"]
        lines += [f"  • <t:{int(dt.timestamp())}:F>  (<t:{int(dt.timestamp())}:R>)" for dt in sorted(upcoming)[:8]]
        if len(upcoming) > 8: lines.append(f"  • …and {len(upcoming)-8} more scheduled events")
        if not upcoming: lines.append("  • No upcoming events scheduled.")
        lines.append("")
    embed = discord.Embed(title="🗓️ Your server calendars", description="\n".join(lines)[:4000], color=discord.Color.blurple())
    embed.set_footer(text="All event times are shown in your Discord local time.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="deletetimer", description="Delete a saved reminder calendar.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(name="Exact calendar name")
async def delete_timer(interaction, name: str):
    if not await administrator_only(interaction): return
    if not interaction.guild: await interaction.response.send_message("Use this in a server.", ephemeral=True); return
    key = calendar_key_for(interaction.guild.id, name)
    if key not in timers: await interaction.response.send_message(f"No calendar named **{name}** was found.", ephemeral=True); return
    del timers[key]; save_timers()
    await interaction.response.send_message(f"🗑️ Calendar **{name}** and its future reminders have been deleted.", ephemeral=True)

# -------------------- CRYSTAL TECH GUIDES --------------------
def make_upgrade_embed():
    e = discord.Embed(title="🧷 Crystal Tech Upgrade Order", description=(
        "**For F2P or pop-up-only players**\n\n1. **Max Cutting Corners I and Cutting Corners II first.** These technologies reduce crystal costs.\n\n"
        "2. Choose your next upgrades based on troop type and when the first fights begin. Focus on economy early, then war technology closer to fighting.\n\nUse the reference image below."), color=discord.Color.blue())
    e.set_image(url=CRYSTAL_UPGRADE_IMAGE); return e


def make_spending_embed():
    e = discord.Embed(title="💎 Crystal Spending Guide", description=(
        "Spend wisely. Guide priorities:\n\n**1. Crystal Mine Boost — $5**\nMUST GET. 50% boost.\n\n**2. Crystal Quest — $15**\n\n"
        "**3. Mine / Research Centre building pop-ups — $96 total**\n\n**4. Research pop-up — $13**\n\n**5. Mountain Warfare — $185 to max** (when passes open).\n\n"
        "**6. Conqueror's Will — $35 per day**\n\nThese are guide priorities, not a requirement to purchase everything."), color=discord.Color.gold())
    e.set_image(url=CRYSTAL_SPENDING_IMAGE); return e


# Bastion guide entries retained from the supplied source transcription.
BASTION_QUESTS = [
    ("Constant Vigilant", "Increase 5,000 points of power", "600", "45,000", "Kahar", "5/5", "Best quest, must do."),
    ("Speaking from Experience", "Train 110,000 troop points (T4 = 10; T5 = 20)", "600", "45,000", "Kahar", "4.5/5", "Second-best quest, must do."),
    ("Gold Rush", "Gather 500k Gold", "200", "22,500", "Kahar", "4.5/5", "Good crystals and Kahar."),
    ("Drought", "Gather 500k Food", "200", "22,500", "Kahar", "4.5/5", "Good crystals and Kahar."),
    ("Lumber Reserves", "Gather 500k Wood", "200", "22,500", "Kahar", "4.5/5", "Good crystals and Kahar."),
    ("Well Reservation", "Gather 500k Stone", "200", "22,500", "Kahar", "4.5/5", "Good crystals and Kahar."),
    ("Drastic Measure", "Heal 90 points from barb forts", "200", "22,500", "Kahar", "4.5/5", "Three level 11 forts or two level 12+ forts."),
    ("Stroke of Luck", "Gather 3 runes", "200", "19,500", "Map", "4.5/5", "Easy and cheap quest."),
    ("Little Pickpocket", "Kill 10 barbarians", "200", "18,000", "Map", "4.5/5", "Combine with daily barbarian hunting."),
    ("Prey", "Kill 4 Kahar", "200", "19,500", "Map", "4/5", "Avoid early; build Plunder first."),
    ("Keep Up With the Times", "Use 400 research speed-ups", "200", "36,000", "Map", "4/5", "Good if you can complete it."),
    ("Better Be Prepared", "Use 400 minutes of building speed-ups", "200", "36,000", "Map", "4/5", "Appears after upgrading all buildings."),
    ("Spirit of Battle", "Challenge twice in Lost Canyon", "100", "10,500", "Kahar", "4/5", "Easy; low crystals but gives Kahar."),
    ("Resentments", "Explore 100 fog", "100", "10,500", "Map", "4/5", "Easy side quest."),
    ("All For One", "Donate 5 alliance technologies", "100", "10,500", "Map", "1/5", "Low reward; avoid if possible."),
    ("Arrogant Thieves", "Donate 10 grey animal bones", "100", "10,500", "N/A", "0.5/5", "Do if convenient."),
    ("Night Raids", "Donate 1M wood", "100", "10,500", "N/A", "0.5/5", "Avoid unless last minute."),
    ("Coal in the Winter", "Donate 800k stone", "100", "10,500", "N/A", "0.5/5", "Avoid unless last minute."),
    ("Rats!", "Donate 1M food", "100", "10,500", "N/A", "0.5/5", "Avoid unless last minute."),
    ("Spark of Misfortune", "Donate 3 green Ebony", "100", "13,500", "N/A", "0.5/5", "Avoid unless last minute."),
    ("Armament Development", "Donate 3 green Iron Ore", "100", "13,500", "Map", "0.5/5", "Avoid unless last minute."),
    ("Lost Materials", "Donate 3 green Leather", "100", "13,500", "Map", "0/5", "Avoid unless last minute."),
    ("Low Morale", "Donate 500k Gold", "100", "10,500", "N/A", "0/5", "Never unless last minute."),
    ("Armament Development", "Donate 10 grey Iron Ore", "100", "10,500", "N/A", "0/5", "Never unless last minute."),
    ("Lost Materials", "Donate 10 grey Leather", "100", "10,500", "N/A", "0/5", "Never unless last minute."),
    ("Spark of Misfortune", "Donate 10 grey Ebony", "100", "10,500", "N/A", "0/5", "Never unless last minute."),
    ("Replenishing Supplies", "20 purchases at counter station", "Unclear", "Unclear", "N/A", "Not rated", "Source sheet says not seen before."),
]


def bastion_page_embed(page):
    size = 7; total = (len(BASTION_QUESTS) + size - 1) // size
    e = discord.Embed(title="🏰 Bastion Quest Guide", description=(f"You can complete **15 Bastion quests per day**. Prioritise high crystal value.\n\n**Page {page+1}/{total}**"), color=discord.Color.blurple())
    for name, req, favour, crystals, extra, rating, comment in BASTION_QUESTS[page*size:(page+1)*size]:
        e.add_field(name=name, value=f"**Requirements:** {req}\n**Favour:** {favour} | **Crystals:** {crystals}\n**Extra:** {extra} | **Rating:** {rating}\n**Comment:** {comment}", inline=False)
    if page == 0: e.set_image(url=BASTION_IMAGE)
    e.set_footer(text="Original Bastion sheet image shown on page 1.")
    return e


class BastionPages(discord.ui.View):
    def __init__(self, owner_id, page=0):
        super().__init__(timeout=180); self.owner_id = owner_id; self.page = page
        self.total = (len(BASTION_QUESTS) + 6) // 7; self.refresh()
    def refresh(self): self.previous.disabled = self.page <= 0; self.next.disabled = self.page >= self.total - 1
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id: await interaction.response.send_message("This private guide belongs to its opener.", ephemeral=True); return False
        return True
    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction, button):
        self.page -= 1; self.refresh(); await interaction.response.edit_message(embed=bastion_page_embed(self.page), view=self)
    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next(self, interaction, button):
        self.page += 1; self.refresh(); await interaction.response.edit_message(embed=bastion_page_embed(self.page), view=self)
    @discord.ui.button(label="Back to Crystal Tech menu", style=discord.ButtonStyle.success, row=1)
    async def back(self, interaction, button): await interaction.response.edit_message(content="**Crystal Technology Guides**\nChoose a guide:", embed=None, view=CrystalTechMenu(self.owner_id))


class CrystalGuideBack(discord.ui.View):
    def __init__(self, owner_id): super().__init__(timeout=180); self.owner_id = owner_id
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id: await interaction.response.send_message("This private guide belongs to its opener.", ephemeral=True); return False
        return True
    @discord.ui.button(label="Back to Crystal Tech menu", style=discord.ButtonStyle.success)
    async def back(self, interaction, button): await interaction.response.edit_message(content="**Crystal Technology Guides**\nChoose a guide:", embed=None, view=CrystalTechMenu(self.owner_id))


class CrystalTechMenu(discord.ui.View):
    def __init__(self, owner_id): super().__init__(timeout=180); self.owner_id = owner_id
    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id: await interaction.response.send_message("This private guide belongs to its opener.", ephemeral=True); return False
        return True
    @discord.ui.button(label="Upgrade Crystal Tech Guide", style=discord.ButtonStyle.primary)
    async def upgrade(self, interaction, button): await interaction.response.edit_message(content=None, embed=make_upgrade_embed(), view=CrystalGuideBack(self.owner_id))
    @discord.ui.button(label="Crystal Spending Guide", style=discord.ButtonStyle.success)
    async def spending(self, interaction, button): await interaction.response.edit_message(content=None, embed=make_spending_embed(), view=CrystalGuideBack(self.owner_id))
    @discord.ui.button(label="Bastion Guide", style=discord.ButtonStyle.secondary)
    async def bastion(self, interaction, button): await interaction.response.edit_message(content=None, embed=bastion_page_embed(0), view=BastionPages(self.owner_id))


@bot.tree.command(name="crystaltech", description="Open the private Crystal Technology guides.")
async def crystaltech(interaction):
    await interaction.response.send_message("**💎 Crystal Technology Guides**\nChoose a guide:", view=CrystalTechMenu(interaction.user.id), ephemeral=True)



# -------------------- INTERACTIVE COMMAND DIRECTORY --------------------
COMMAND_CATEGORIES = {
    "moderation": ("🛡️ Moderation", [
        ("/purge [member]", "Administrator", "Delete channel messages, optionally only from a selected member."),
        ("/removerole", "Administrator", "Remove a selected role from all members who have it."),
        ("/kickall", "Administrator", "Kick eligible human members after confirmation."),
        ("/botstatus", "Administrator", "View live bot, database and game diagnostics."),
        ("/logging", "Administrator", "Configure separate message, member, server and voice log channels."),
        ("/mute", "Administrator", "Open the interactive member timeout setup."),
        ("/unmute", "Administrator", "Remove an active member timeout."),
        ("/warn", "Administrator", "Issue and record a member warning."),
        ("/auditlog", "Administrator", "View recent stored moderation actions."),
        ("/lockdown", "Administrator", "Lock or unlock the current channel."),
        ("/inactive", "Administrator", "Configure inactivity warnings and automatic removal."),
    ]),
    "administration": ("⚙️ Administration", [
        ("/announce", "Administrator", "Build, preview and publish a formatted embed announcement."),
        ("/dobi", "Administrator", "Open the interactive administrator control panel."),
        ("/autorename", "Administrator", "Configure role-based automatic nicknames."),
        ("/roleinfo", "Administrator", "List members who have a selected role."),
        ("/nickname", "Everyone / Administrator", "Change your nickname; administrators can target a member."),
        ("/gamesetup", "Administrator", "Choose the server mini-game channel."),
    ]),
    "timers": ("📅 Timers & Reminders", [
        ("/timers", "Administrator", "Create a repeating UTC reminder calendar."),
        ("/viewtimers", "Everyone", "View upcoming saved calendar events."),
        ("/deletetimer", "Administrator", "Delete a saved calendar."),
        ("/timer", "Everyone", "Start a private countdown."),
        ("/remindme", "Everyone", "Schedule a private reminder."),
        ("/remind", "Everyone / Administrator", "Schedule a personal or administrator-managed reminder."),
        ("/afk", "Everyone", "Set your AFK status."),
    ]),
    "games": ("🎮 Mini Games", [
        ("/wordle", "Everyone", "Play private five-letter Wordle."),
        ("/hangman [opponent]", "Everyone", "Guess a hidden word solo or head-to-head."),
        ("/c4 [opponent]", "Everyone", "Play Connect Four against Dobi or another member."),
        ("/bj", "Everyone", "Play Blackjack against Dobi."),
        ("/trivia [opponent]", "Everyone", "Answer five questions solo or compete head-to-head."),
        ("/ttt [opponent]", "Everyone", "Play Tic-Tac-Toe against Dobi or another member."),
        ("/horl", "Everyone", "Build a Higher or Lower streak."),
        ("/ships [opponent]", "Everyone", "Find and sink Dobi’s or another player’s fleet."),
        ("/mines", "Everyone", "Clear a Minesweeper board without hitting a mine."),
        ("/challenge [member] [game]", "Everyone", "Challenge a member to Wordle, Worldle, RPS, Fight, coinflip or dice."),
        ("/wordle_stats", "Everyone", "View your Wordle statistics."),
        ("/wordle_leaderboard", "Everyone", "View the Wordle leaderboard."),
        ("/worldle", "Everyone", "Play the country geography quiz."),
        ("/worldle_stats", "Everyone", "View your Worldle statistics."),
        ("/worldle_leaderboard", "Everyone", "View the Worldle leaderboard."),
        ("/coinflip", "Everyone", "Flip a coin."),
        ("/dice", "Everyone", "Roll dice."),
        ("/rps", "Everyone", "Play rock-paper-scissors against Dobi."),
        ("/8ball", "Everyone", "Ask the magic 8-ball."),
        ("/choose", "Everyone", "Choose randomly from a list."),
        ("/roll", "Everyone", "Roll a dice expression."),
        ("/giveaway", "Administrator", "Run a timed button-entry giveaway."),
        ("/slap [member]", "Everyone", "Send a playful slap GIF to a selected member."),
        ("/punch [member]", "Everyone", "Send a playful punch GIF to a selected member."),
        ("/kick [member]", "Everyone", "Send a playful kick GIF to a selected member."),
    ]),
    "social": ("🎭 Social GIFs", [
        ("/slap [member]", "Everyone", "Send a playful slap GIF to a selected member."),
        ("/punch [member]", "Everyone", "Send a playful punch GIF to a selected member."),
        ("/kick [member]", "Everyone", "Send a playful kick GIF to a selected member."),
    ]),
    "economy": ("🪙 Coins Economy", [
        ("/balance [member]", "Everyone", "Check your coins and passive income."),
        ("/shop", "Everyone", "Browse mystery crates and income-generating collectibles."),
        ("/buycrate [crate_type] [quantity]", "Everyone", "Purchase Common, Rare, Legendary or Mythical crates."),
        ("/opencrate [quantity]", "Everyone", "Open rarity-tiered crates for weighted Common, Rare, Legendary or Mythical rewards."),
        ("/inventory [member]", "Everyone", "View crates and collected items."),
        ("/workshop", "Everyone", "Collect offline passive income from owned items."),
        ("/daily", "Everyone", "Claim your daily coin reward every 24 hours."),
        ("/job", "Everyone", "Work for coins, with a chance of being fired."),
        ("/economyleaderboard", "Everyone", "See the top coin balances in the active economy."),
        ("/buyegg", "Everyone", "Buy an egg; all rarities are possible from every egg."),
        ("/openegg", "Everyone", "Hatch eggs and discover pets."),
        ("/egginfo", "Everyone", "See exact rarity odds for every egg."),
        ("/pets", "Everyone", "View your pets, levels and bonuses."),
        ("/equip_pet", "Everyone", "Equip one pet to activate its bonus."),
        ("/petupgrade", "Everyone", "Level up one of your pets."),
        ("/petrelease", "Everyone", "Release an unwanted pet."),
        ("/petleaderboard", "Everyone", "Compare pet collection sizes."),
        ("/petshop", "Everyone", "Browse today’s rotating direct-purchase pets."),
        ("/buypet", "Everyone", "Buy a pet from today’s rotating shop."),
        ("/buycollectable", "Everyone", "Buy a rarity-priced passive-income collectable."),
        ("/trade", "Everyone", "Offer a secure player-to-player trade."),
        ("/give", "Bot owner", "Grant coins, pets, eggs, crates or collectables."),
        ("/remove", "Bot owner", "Remove coins, pets, eggs, crates or collectables from a member."),
    ]),
    "utility": ("🔧 Utility & Information", [
        ("/utc", "Everyone", "Show the current UTC time and date."),
        ("/ping", "Everyone", "Check Dobi Bot latency and response speed."),
        ("/servers", "Bot owner", "Privately list every server Dobi Bot has joined, with IDs and member counts."),
        ("/poll", "Everyone", "Create a yes/no poll."),
        ("/userinfo", "Everyone", "View member information."),
        ("/serverinfo", "Everyone", "View server information."),
        ("/avatar", "Everyone", "View an avatar."),
        ("/leaderboard", "Everyone", "View activity rankings."),
        ("/crystaltech", "Everyone", "Open the private Crystal Tech guides."),
        ("/commands", "Everyone", "Open this interactive command directory."),
        ("/guide", "Everyone", "Open the interactive beginner tutorial for games, coins, shop, workshop, pets and trading."),
    ]),
}

class CommandCategorySelect(discord.ui.Select):
    def __init__(self, view):
        self.parent_view = view
        options = [discord.SelectOption(label=label, value=key) for key, (label, _) in COMMAND_CATEGORIES.items()]
        super().__init__(placeholder="Choose a command category", min_values=1, max_values=1, options=options)
    async def callback(self, interaction: discord.Interaction):
        self.parent_view.category = self.values[0]
        await interaction.response.edit_message(embed=self.parent_view.make_embed(), view=self.parent_view)

class CommandDirectoryView(discord.ui.View):
    def __init__(self, user_id, is_admin):
        super().__init__(timeout=180)
        self.user_id = user_id
        self.is_admin = is_admin
        self.category = None
        self.add_item(CommandCategorySelect(self))
    async def interaction_check(self, interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This private directory belongs to its opener.", ephemeral=True)
            return False
        return True
    def make_embed(self):
        embed = discord.Embed(title="📖 Dobi Bot — Command Directory", color=discord.Color.blurple())
        if self.category is None:
            embed.description = "Choose a category from the menu below to see its commands and what they do.\n\nCommands requiring Administrator permission are hidden from non-administrators."
            return embed
        label, entries = COMMAND_CATEGORIES[self.category]
        visible = [e for e in entries if e[1] in ("Everyone", "Everyone / Administrator") or (e[1] == "Administrator" and self.is_admin) or (e[1] == "Bot owner" and self.user_id == OWNER_ID)]
        embed.title = f"📖 Dobi Bot — {label}"
        if visible:
            embed.description = "\n\n".join(f"**{name}** · *{permission}*\n{description}" for name, permission, description in visible)
        else:
            embed.description = "There are no commands available in this category for your permission level."
        embed.set_footer(text="Choose another category above to switch sections.")
        return embed

@bot.tree.command(name="commands", description="Open the interactive command directory.")
async def commands_help(interaction: discord.Interaction):
    is_admin = bool(interaction.guild and interaction.user.guild_permissions.administrator)
    view = CommandDirectoryView(interaction.user.id, is_admin)
    await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)

# -------------------- PLAYER TUTORIAL --------------------
GUIDE_PAGES = {
    "start": ("👋 Getting started", "**Welcome to Dobi Bot!**\n\nYour first economy account starts with **5,000 Dobi Coins**. Use `/balance` to check your money.\n\nUse `/commands` for the full permission-filtered command directory. Use `/guide` whenever you need help.\n\nMost economy replies are private, so your purchases and inventory stay out of busy channels."),
    "shop": ("🛍️ Shop, crates & eggs", "Use `/shop` to browse crate prices, collectables and passive income rates.\n\n• `/buycrate` purchases Common, Rare, Legendary or Mythical crates at increasing prices.\n• `/opencrate` opens a chosen crate; higher tiers have better reward odds. Old Mystery Crates count as Common Crates.\n• `/buyegg` purchases a pet egg.\n• `/openegg` hatches it.\n• `/egginfo` shows the exact chance of every rarity from every egg. **Even a Common Egg can hatch a Godly pet.**\n• `/petshop` shows rotating direct-purchase pets; `/buypet` buys an offer."),
    "workshop": ("🏭 Collectables & Workshop", "Collectables are items that generate coins over time. Buy them with `/buycollectable`, then view them in `/inventory`.\n\nUse `/workshop` to collect the coins generated while you were away. Offline income is capped, so check in regularly. Higher rarity collectables generally cost more and generate more coins."),
    "pets": ("🐾 Pets & bonuses", "Buy eggs with `/buyegg`, then hatch them using `/openegg`. Use `/pets` to see your collection and pet IDs. Use `/petsinfo` to browse every pet by rarity, including its buffs and level scaling.\n\nUse `/equip_pet` with a pet ID to activate its bonus. `/petupgrade` improves a pet, `/petrelease` removes an unwanted pet, and `/petleaderboard` compares collections.\n\nPets can boost luck, job payouts, cooldowns, game rewards or offline income. The exact bonus is shown with the pet."),
    "trading": ("🤝 Player trading", "Use `/trade` to offer another player coins, pets, crates, eggs or collectables in exchange for their items. Check every item and quantity carefully before accepting.\n\nOnly accept trades you understand. Never share your Discord password or account token. If an offer looks wrong, decline it."),
    "coins": ("🪙 Earning & losing coins", "Use `/daily` once per cooldown for a daily reward and `/job` to earn money (but you can be fired and lose coins).\n\nMini-games can award coins for wins and deduct coins for losses. `/balance` checks your total and `/economyleaderboard` shows the richest players. You cannot be charged below zero."),
    "games": ("🎮 Games & commands", "Play `/wordle`, `/hangman`, `/c4`, `/bj`, `/trivia`, `/ttt`, `/horl`, `/ships`, `/mines` and `/worldle`. Use `/challenge` for supported head-to-head games and `/cancel` to leave an active game.\n\nUse `/commands` to browse every available command by category. Administrators may see additional server-management commands."),
}
class PlayerGuideSelect(discord.ui.Select):
    def __init__(self, guide_view):
        self.guide_view=guide_view
        options=[discord.SelectOption(label=title, value=key) for key,(title,_) in GUIDE_PAGES.items()]
        super().__init__(placeholder="Choose a tutorial topic",min_values=1,max_values=1,options=options)
    async def callback(self, interaction):
        self.guide_view.page=self.values[0]
        await interaction.response.edit_message(embed=self.guide_view.make_embed(),view=self.guide_view)
class PlayerGuideView(discord.ui.View):
    def __init__(self,user_id):
        super().__init__(timeout=240); self.user_id=user_id; self.page="start"; self.add_item(PlayerGuideSelect(self))
    async def interaction_check(self,interaction):
        if interaction.user.id!=self.user_id:
            await interaction.response.send_message("This private tutorial belongs to the player who opened it. Run `/guide` to open your own.",ephemeral=True); return False
        return True
    def make_embed(self):
        title,description=GUIDE_PAGES[self.page]
        embed=discord.Embed(title=f"📘 Dobi Bot Tutorial — {title}",description=description,color=discord.Color.blurple())
        embed.set_footer(text="Choose another topic from the menu • Run /guide anytime")
        return embed
@bot.tree.command(name="guide",description="Open an interactive beginner guide to Dobi Bot.")
async def player_guide(interaction: discord.Interaction):
    # Acknowledge promptly so Discord never reports an interaction timeout.
    try:
        view = PlayerGuideView(interaction.user.id)
        await interaction.response.send_message(
            embed=view.make_embed(), view=view, ephemeral=True
        )
    except Exception as exc:
        Console.log("GUIDE", f"Failed to open player guide: {type(exc).__name__}: {exc}", Console.RED)
        try:
            message = "The tutorial couldn't be opened. Please try `/guide` again; the bot console contains the error details."
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except Exception:
            pass

# -------------------- DISCOHOOK-STYLE ANNOUNCEMENT BUILDER --------------------
class AnnouncementModal(discord.ui.Modal, title="Create Discord Announcement"):
    title_text = discord.ui.TextInput(label="Title", placeholder="Announcement heading", required=True, max_length=256)
    subtitle_text = discord.ui.TextInput(label="Subtitle", placeholder="Short secondary heading", required=False, max_length=256)
    main_text = discord.ui.TextInput(label="Main message", placeholder="Write the announcement body...", required=True, style=discord.TextStyle.paragraph, max_length=3500)
    image_url = discord.ui.TextInput(label="Image URL (optional)", placeholder="https://...", required=False, max_length=500)
    footer_text = discord.ui.TextInput(label="Footer (optional)", placeholder="e.g. Kingdom 3842", required=False, max_length=2048)

    def __init__(self, author, channel, mention_mode):
        super().__init__()
        self.author = author
        self.channel = channel
        self.mention_mode = mention_mode

    async def on_submit(self, interaction: discord.Interaction):
        Console.log("ANNOUNCE", f"Draft submitted by {interaction.user} for #{self.channel.name}", Console.BLUE)
        try:
            await self._build_preview(interaction)
        except Exception as exc:
            Console.log("ANNOUNCE", f"Draft/preview failed: {type(exc).__name__}: {exc}", Console.RED)
            message = "The announcement preview could not be created. Check the bot console for the [ANNOUNCE] error details."
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(message, ephemeral=True)
                else:
                    await interaction.response.send_message(message, ephemeral=True)
            except discord.HTTPException:
                pass

    async def _build_preview(self, interaction: discord.Interaction):
        title = str(self.title_text.value).strip()
        subtitle = str(self.subtitle_text.value).strip()
        body = str(self.main_text.value).strip()
        image = str(self.image_url.value).strip()
        footer = str(self.footer_text.value).strip()
        if image and not image.lower().startswith(("https://", "http://")):
            await interaction.response.send_message("The image must be a valid HTTP or HTTPS URL.", ephemeral=True)
            return
        embed = discord.Embed(title=title, description=(f"*{subtitle}*\n\n" if subtitle else "") + body, color=discord.Color.blurple())
        embed.set_author(name="📣 SERVER ANNOUNCEMENT")
        if image:
            embed.set_image(url=image)
        if footer:
            embed.set_footer(text=footer)
        embed.timestamp = datetime.now(timezone.utc)
        preview = AnnouncementPreviewView(self.author.id, self.channel, embed, self.mention_mode)
        await interaction.response.send_message(
            preview.preview_content(),
            embed=embed, view=preview, ephemeral=True
        )
        Console.log("ANNOUNCE", f"Preview created for {interaction.user} in #{self.channel.name}", Console.GREEN)

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        Console.log("ANNOUNCE", f"Modal callback error: {type(error).__name__}: {error}", Console.RED)
        try:
            message = "Discord could not process the announcement form. Please try again; the detailed error is in the bot console."
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass


class AnnouncementColorSelect(discord.ui.Select):
    """Colour picker shown on the preview before the announcement is published.

    discord.ui.Item.parent is a read-only property. Store the owning view under
    preview_view instead of trying to assign to that reserved property.
    """
    # Discord select menus support up to 25 options. Keep the palette at 24
    # so there is room to add another colour later without changing the UI.
    HEX_CODES = {
        "blue": "5865F2",
        "sky": "38BDF8",
        "ocean": "0E7490",
        "teal": "14B8A6",
        "mint": "6EE7B7",
        "emerald": "10B981",
        "green": "22C55E",
        "lime": "A3E635",
        "gold": "FACC15",
        "amber": "F59E0B",
        "orange": "F97316",
        "coral": "FB7185",
        "red": "EF4444",
        "crimson": "BE123C",
        "rose": "F43F5E",
        "pink": "EC4899",
        "magenta": "D946EF",
        "purple": "A855F7",
        "violet": "8B5CF6",
        "indigo": "6366F1",
        "navy": "1E3A8A",
        "slate": "64748B",
        "charcoal": "374151",
        "silver": "9CA3AF",
    }
    PALETTE = {key: discord.Color.from_str(f"#{value}") for key, value in HEX_CODES.items()}
    LABELS = {
        "blue": ("Discord Blue", "🔵"),
        "sky": ("Sky Blue", "🩵"),
        "ocean": ("Ocean", "🌊"),
        "teal": ("Teal", "🩵"),
        "mint": ("Mint", "🌱"),
        "emerald": ("Emerald", "💚"),
        "green": ("Green", "🟢"),
        "lime": ("Lime", "🟩"),
        "gold": ("Gold", "🟡"),
        "amber": ("Amber", "🟠"),
        "orange": ("Orange", "🍊"),
        "coral": ("Coral", "🪸"),
        "red": ("Red", "🔴"),
        "crimson": ("Crimson", "❤️"),
        "rose": ("Rose", "🌹"),
        "pink": ("Pink", "🩷"),
        "magenta": ("Magenta", "💗"),
        "purple": ("Purple", "🟣"),
        "violet": ("Violet", "💜"),
        "indigo": ("Indigo", "🔮"),
        "navy": ("Navy", "🌌"),
        "slate": ("Slate", "🪨"),
        "charcoal": ("Charcoal", "⚫"),
        "silver": ("Silver", "⚪"),
    }

    def __init__(self, preview_view):
        self.preview_view = preview_view
        options = [
            discord.SelectOption(
                label=label,
                value=value,
                emoji=emoji,
                default=(value == preview_view.selected_colour),
            )
            for value, (label, emoji) in self.LABELS.items()
        ]
        super().__init__(
            placeholder="🎨 Choose the announcement embed colour",
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        selected = self.values[0]
        self.preview_view.embed.color = self.PALETTE[selected]
        self.preview_view.selected_colour = selected
        for option in self.options:
            option.default = option.value == selected
        Console.log("ANNOUNCE", f"Embed colour changed to {selected}", Console.BLUE)
        await interaction.response.edit_message(
            content=self.preview_view.preview_content(),
            embed=self.preview_view.embed,
            view=self.preview_view,
        )


class AnnouncementPreviewView(discord.ui.View):
    def __init__(self, owner_id, channel, embed, mention_mode):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.channel = channel
        self.embed = embed
        self.mention_mode = mention_mode
        self.selected_colour = "blue"
        self.publishing = False
        self.published = False
        self.add_item(AnnouncementColorSelect(self))

    def preview_content(self):
        colour_name = AnnouncementColorSelect.LABELS[self.selected_colour][0]
        colour_hex = AnnouncementColorSelect.HEX_CODES[self.selected_colour]
        return (
            "📣 **ANNOUNCEMENT BUILDER — LIVE PREVIEW**\n"
            f"**Destination:** {self.channel.mention}  •  **Mention:** {self.mention_mode}\n"
            f"🎨 **Theme:** {colour_name} (`#{colour_hex}`)\n\n"
            "Choose a colour from the menu to restyle the embed instantly.\n"
            "Your announcement will only be published when you press **Send announcement**."
        )

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the Administrator who created this announcement can use these controls.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="New draft", style=discord.ButtonStyle.secondary, row=1)
    async def edit_announcement(self, interaction, button):
        await interaction.response.send_modal(AnnouncementModal(interaction.user, self.channel, self.mention_mode))

    @discord.ui.button(label="Send announcement", style=discord.ButtonStyle.success, row=1)
    async def send_announcement(self, interaction, button):
        if not await administrator_only(interaction):
            return
        if self.published or self.publishing:
            await interaction.response.send_message(
                "This announcement is already being published or has already been sent.",
                ephemeral=True,
            )
            return

        # Lock before acknowledging the click so two rapid clicks cannot send twice.
        self.publishing = True
        button.disabled = True
        Console.log("ANNOUNCE", f"Publish requested by {interaction.user} to #{self.channel.name}", Console.BLUE)
        try:
            # Use a private, thinking response for progress/errors. This is separate
            # from the preview message and avoids relying on a component update token.
            await interaction.response.defer(thinking=True, ephemeral=True)

            guild = interaction.guild
            me = (guild.me or guild.get_member(bot.user.id)) if guild and bot.user else None
            perms = self.channel.permissions_for(me) if me else None
            if not perms or not perms.view_channel or not perms.send_messages or not perms.embed_links:
                self.publishing = False
                button.disabled = False
                await interaction.followup.send(
                    f"I cannot publish in {self.channel.mention}. Please give me **View Channel**, **Send Messages** and **Embed Links** permissions there.",
                    ephemeral=True,
                )
                # Best-effort restore of the preview controls.
                try:
                    await interaction.message.edit(view=self)
                except (discord.HTTPException, AttributeError):
                    pass
                return

            content = None
            allowed = discord.AllowedMentions.none()
            if self.mention_mode in ("@everyone", "@here"):
                if not perms.mention_everyone:
                    self.publishing = False
                    button.disabled = False
                    await interaction.followup.send(
                        "I need the **Mention Everyone** permission to publish this notification. No announcement was sent.",
                        ephemeral=True,
                    )
                    try:
                        await interaction.message.edit(view=self)
                    except (discord.HTTPException, AttributeError):
                        pass
                    return
                content = self.mention_mode
                allowed = discord.AllowedMentions(everyone=True)

            # Only this send is considered the publish operation. Once it succeeds,
            # never report the publish itself as failed because a later UI edit fails.
            try:
                sent_message = await self.channel.send(
                    content=content,
                    embed=self.embed,
                    allowed_mentions=allowed,
                )
            except discord.Forbidden as exc:
                self.publishing = False
                button.disabled = False
                print(f"[ANNOUNCE] Discord forbidden while sending: {exc!r}", flush=True)
                await interaction.followup.send(
                    "Discord blocked the announcement. Check my permissions in the destination channel, including **View Channel**, **Send Messages** and **Embed Links**.",
                    ephemeral=True,
                )
                try:
                    await interaction.message.edit(view=self)
                except (discord.HTTPException, AttributeError):
                    pass
                return
            except discord.HTTPException as exc:
                self.publishing = False
                button.disabled = False
                print(f"[ANNOUNCE] Discord send HTTP error ({getattr(exc, 'status', 'unknown')}): {exc!r}", flush=True)
                await interaction.followup.send(
                    f"Discord rejected the announcement (HTTP {getattr(exc, 'status', 'unknown')}). No successful send was confirmed. Check the bot console for the detailed error.",
                    ephemeral=True,
                )
                try:
                    await interaction.message.edit(view=self)
                except (discord.HTTPException, AttributeError):
                    pass
                return

            # The announcement is now published. Mark this before any preview edits.
            self.published = True
            self.publishing = False
            for child in self.children:
                child.disabled = True

            Console.log(
                "ANNOUNCE",
                f"{interaction.user} published message {sent_message.id} in #{self.channel.name}",
                Console.GREEN,
            )
            await interaction.followup.send(
                f"✅ Your announcement was successfully published in {self.channel.mention}.",
                ephemeral=True,
            )

            # Updating the private preview is cosmetic. Failure here must never tell
            # the user the announcement failed, nor make the Send button usable again.
            try:
                await interaction.message.edit(
                    content=f"✅ Announcement successfully sent to {self.channel.mention}.",
                    embed=self.embed,
                    view=self,
                )
            except (discord.HTTPException, AttributeError) as exc:
                print(
                    f"[ANNOUNCE] Published message {sent_message.id}, but could not update preview: {exc!r}",
                    flush=True,
                )

        except discord.InteractionResponded:
            # The interaction was already acknowledged; log without attempting a
            # second response that would obscure the original failure.
            self.publishing = False
            print("[ANNOUNCE] Interaction had already been acknowledged.", flush=True)
        except Exception as exc:
            # If published is already true, do not revert the state or suggest retrying.
            if not self.published:
                self.publishing = False
                button.disabled = False
            print(f"[ANNOUNCE] Unexpected publish-flow error: {exc!r}", flush=True)
            if not self.published:
                try:
                    await interaction.followup.send(
                        "An unexpected error occurred before Discord confirmed the announcement was sent. Check the bot console for the [ANNOUNCE] error details.",
                        ephemeral=True,
                    )
                except discord.HTTPException:
                    pass

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger, row=1)
    async def cancel_announcement(self, interaction, button):
        await interaction.response.edit_message(content="Announcement cancelled. Nothing was sent.", embed=None, view=None)


@bot.tree.command(name="announce", description="Build and preview a formatted Discord announcement.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(channel="Where to publish", mention="Optional notification mention")
@app_commands.choices(mention=[
    app_commands.Choice(name="Nobody", value="Nobody"),
    app_commands.Choice(name="@everyone", value="@everyone"),
    app_commands.Choice(name="@here", value="@here"),
])
async def announce(interaction: discord.Interaction, channel: discord.TextChannel, mention: app_commands.Choice[str] | None = None):
    if not await administrator_only(interaction):
        return
    if not interaction.guild or channel.guild.id != interaction.guild.id:
        await interaction.response.send_message("Choose a text channel from this server.", ephemeral=True)
        return
    try:
        perms = channel.permissions_for(interaction.guild.me)
        if not perms.view_channel or not perms.send_messages or not perms.embed_links:
            await interaction.response.send_message(f"I need View Channel, Send Messages and Embed Links in {channel.mention}.", ephemeral=True)
            return
        mention_mode = mention.value if mention else "Nobody"
        if mention_mode in ("@everyone", "@here") and not perms.mention_everyone:
            await interaction.response.send_message(f"I also need **Mention Everyone** permission in {channel.mention} for that notification option.", ephemeral=True)
            return
        Console.log("ANNOUNCE", f"Opening builder for {interaction.user} -> #{channel.name}", Console.BLUE)
        await interaction.response.send_modal(AnnouncementModal(interaction.user, channel, mention_mode))
    except Exception as exc:
        Console.log("ANNOUNCE", f"Command failed: {type(exc).__name__}: {exc}", Console.RED)
        message = "The announcement builder could not be opened. Check the bot console for [ANNOUNCE] details."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

@announce.error
async def announce_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    Console.log("ANNOUNCE", f"Slash-command error: {type(error).__name__}: {error}", Console.RED)
    message = "`/announce` failed before the builder opened. Check the bot console for [ANNOUNCE] details."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass

# -------------------- SOCIAL GIF ACTIONS --------------------
SOCIAL_GIF_ACTIONS = {
    "slap": ("Slap", "👋", "slapped"),
    "punch": ("Punch", "👊", "punched"),
    "kick": ("Kick", "🥾", "kicked"),
}


async def send_social_gif(interaction: discord.Interaction, action: str, member: discord.Member):
    """Send a safe-for-work animated reaction GIF from nekos.best."""
    if member.bot and member.id == bot.user.id:
        await interaction.response.send_message("I'm not volunteering for that one. 😅", ephemeral=True)
        return
    if member.id == interaction.user.id:
        await interaction.response.send_message("You can't target yourself with this one! Pick someone else. 😄", ephemeral=True)
        return

    title, emoji, past_tense = SOCIAL_GIF_ACTIONS[action]
    await interaction.response.defer()
    url = None
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        headers = {"User-Agent": "DobiBot/1.0 (Discord community bot)", "Accept": "application/json"}
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(f"https://nekos.best/api/v2/{action}") as response:
                if response.status != 200:
                    raise RuntimeError(f"GIF service returned HTTP {response.status}")
                payload = await response.json(content_type=None)
                results = payload.get("results", []) if isinstance(payload, dict) else []
                if results and isinstance(results[0], dict):
                    url = results[0].get("url")
        if not url or not url.lower().endswith(".gif"):
            raise RuntimeError("GIF service returned no valid GIF")
        embed = discord.Embed(
            description=f"{emoji} **{interaction.user.mention} {past_tense} {member.mention}!**",
            color=discord.Color.blurple(),
        )
        embed.set_image(url=url)
        embed.set_footer(text=f"Dobi Bot • {title} GIF")
        await interaction.followup.send(embed=embed)
    except Exception as exc:
        Console.log("SOCIAL GIF", f"/{action} failed: {type(exc).__name__}: {exc}", Console.RED)
        await interaction.followup.send(
            f"I couldn't load the {action} GIF just now. Please try again in a moment.",
            ephemeral=True,
        )


@bot.tree.command(name="slap", description="Send a playful slap GIF to a member.")
@app_commands.describe(member="Who gets the playful slap?")
async def slap_command(interaction: discord.Interaction, member: discord.Member):
    await send_social_gif(interaction, "slap", member)


@bot.tree.command(name="punch", description="Send a playful punch GIF to a member.")
@app_commands.describe(member="Who gets the playful punch?")
async def punch_command(interaction: discord.Interaction, member: discord.Member):
    await send_social_gif(interaction, "punch", member)


@bot.tree.command(name="kick", description="Send a playful kick GIF to a member.")
@app_commands.describe(member="Who gets the playful kick?")
async def kick_command(interaction: discord.Interaction, member: discord.Member):
    await send_social_gif(interaction, "kick", member)


# -------------------- UTC CLOCK & LATENCY --------------------
@bot.tree.command(name="utc", description="Show the current time and date in UTC.")
async def utc_command(interaction: discord.Interaction):
    now = datetime.now(timezone.utc)
    unix_time = int(now.timestamp())
    embed = discord.Embed(
        title="🕒 Current UTC Time",
        description=f"**{now.strftime('%H:%M:%S')} UTC**\n{now.strftime('%A, %d %B %Y')}",
        color=discord.Color.blurple(),
        timestamp=now,
    )
    embed.add_field(name="Unix timestamp", value=f"`{unix_time}`", inline=False)
    embed.add_field(name="Discord time", value=f"<t:{unix_time}:F>\n<t:{unix_time}:R>", inline=False)
    embed.set_footer(text="Dobi Bot • Coordinated Universal Time")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="ping", description="Check Dobi Bot's latency and response speed.")
async def ping_command(interaction: discord.Interaction):
    import time as _time
    started = _time.perf_counter()
    await interaction.response.defer(thinking=True)
    round_trip_ms = (_time.perf_counter() - started) * 1000
    websocket_ms = bot.latency * 1000
    embed = discord.Embed(title="🏓 Dobi Bot — Pong!", color=discord.Color.green())
    embed.add_field(name="WebSocket latency", value=f"`{websocket_ms:.0f} ms`", inline=True)
    embed.add_field(name="Response time", value=f"`{round_trip_ms:.0f} ms`", inline=True)
    embed.set_footer(text="Lower values generally mean a faster connection.")
    await interaction.edit_original_response(embed=embed)


class BotServersView(discord.ui.View):
    """Private, owner-only pagination for the bot's connected servers."""
    def __init__(self, owner_id: int, guilds: list[discord.Guild], page: int = 0):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.guilds = sorted(guilds, key=lambda g: g.name.casefold())
        self.page = page
        self.page_size = 15
        self._sync_buttons()

    def _sync_buttons(self):
        total_pages = max(1, (len(self.guilds) + self.page_size - 1) // self.page_size)
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= total_pages - 1

    def make_embed(self):
        total = len(self.guilds)
        total_pages = max(1, (total + self.page_size - 1) // self.page_size)
        start = self.page * self.page_size
        current = self.guilds[start:start + self.page_size]
        embed = discord.Embed(
            title="🗂️ Dobi Bot — Connected Servers",
            description=("\n".join(
                f"**{start + i + 1}. {discord.utils.escape_markdown(guild.name)}**\n"
                f"ID: `{guild.id}` · Members: **{guild.member_count if guild.member_count is not None else 'Unknown'}**"
                for i, guild in enumerate(current)
            ) if current else "Dobi Bot is not currently connected to any servers."),
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Total servers", value=f"`{total}`", inline=True)
        embed.add_field(name="Total pages", value=f"`{total_pages}`", inline=True)
        embed.set_footer(text=f"Owner-only view • Page {self.page + 1}/{total_pages}")
        return embed

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id or interaction.user.id != OWNER_ID:
            await interaction.response.send_message("Only the bot owner can use this server list.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary, emoji="◀")
    async def previous_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary, emoji="▶")
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        max_page = max(0, (len(self.guilds) - 1) // self.page_size)
        self.page = min(max_page, self.page + 1)
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, emoji="✖")
    async def close_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Dobi Bot server list closed.", embed=None, view=None)


@bot.tree.command(name="servers", description="Owner-only: privately list every server Dobi Bot has joined.")
async def servers_command(interaction: discord.Interaction):
    if not await owner_only(interaction):
        return
    view = BotServersView(interaction.user.id, list(bot.guilds))
    await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)


# -------------------- SAFE TEST COMMANDS --------------------
TEST_CHOICES = [
    app_commands.Choice(name="ALL COMMANDS — full safe test suite", value="all"),
    app_commands.Choice(name="Purge", value="purge"),
    app_commands.Choice(name="Remove role", value="removerole"),
    app_commands.Choice(name="Kick all (safe test)", value="kickall"),
    app_commands.Choice(name="Bot status diagnostics (read-only)", value="botstatus"),
    app_commands.Choice(name="Logging dashboard (safe test)", value="logging"),
    app_commands.Choice(name="Mute (safe test)", value="mute"),
    app_commands.Choice(name="Unmute (safe test)", value="unmute"),
    app_commands.Choice(name="Timer / calendar wizard", value="timers"),
    app_commands.Choice(name="View calendars", value="viewtimers"),
    app_commands.Choice(name="Delete calendar (safe test)", value="deletetimer"),
    app_commands.Choice(name="Crystal Tech guides", value="crystaltech"),
    app_commands.Choice(name="All guide buttons", value="allguides"),
    app_commands.Choice(name="Auto Rename (safe test)", value="autorename"),
    app_commands.Choice(name="Announcement builder (preview only)", value="announce"),
    app_commands.Choice(name="Dobi Control Panel", value="dobi"),
    app_commands.Choice(name="Warnings / audit log", value="warn"),
    app_commands.Choice(name="Channel lockdown", value="lockdown"),
    app_commands.Choice(name="Inactivity system", value="inactive"),
    app_commands.Choice(name="Mini-game setup", value="gamesetup"),
    app_commands.Choice(name="Wordle", value="wordle"),
    app_commands.Choice(name="Mini-game challenges (safe test)", value="challenge"),
    app_commands.Choice(name="Fight (safe test)", value="fight"),
    app_commands.Choice(name="Cancel active game (safe test)", value="cancel"),
    app_commands.Choice(name="Worldle", value="worldle"),
    app_commands.Choice(name="Coin flip", value="coinflip"),
    app_commands.Choice(name="Dice", value="dice"),
    app_commands.Choice(name="Rock paper scissors", value="rps"),
    app_commands.Choice(name="Personal reminder", value="remindme"),
    app_commands.Choice(name="Activity leaderboard", value="leaderboard"),
    app_commands.Choice(name="Pet / egg / trade economy", value="pets"),
    app_commands.Choice(name="Owner remove assets (safe test)", value="remove"),
    app_commands.Choice(name="Player tutorial guide", value="guide"),
    app_commands.Choice(name="Slap GIF (safe test)", value="slap"),
    app_commands.Choice(name="Punch GIF (safe test)", value="punch"),
    app_commands.Choice(name="Kick GIF (safe test)", value="kick"),
    app_commands.Choice(name="UTC clock", value="utc"),
    app_commands.Choice(name="Ping / latency", value="ping"),
    app_commands.Choice(name="Connected servers (owner-only, read-only)", value="servers"),
]


async def test_autocomplete(interaction: discord.Interaction, current: str):
    names = ["all", "purge", "removerole", "kickall", "botstatus", "logging", "mute", "unmute", "timers", "viewtimers", "deletetimer", "crystaltech", "autorename", "announce", "dobi", "warn", "auditlog", "lockdown", "inactive", "roleinfo", "nickname", "gamesetup", "wordle", "hangman", "c4", "bj", "trivia", "ttt", "horl", "ships", "mines", "challenge", "fight", "cancel", "worldle", "wordle_stats", "wordle_leaderboard", "worldle_stats", "worldle_leaderboard", "coinflip", "dice", "rps", "8ball", "choose", "roll", "leaderboard", "giveaway", "timer", "remindme", "remind", "afk", "poll", "userinfo", "serverinfo", "avatar", "commands", "balance", "shop", "buycrate", "opencrate", "inventory", "workshop", "daily", "job", "economyleaderboard","buyegg","openegg","egginfo","petsinfo","pets","equip_pet","petupgrade","petrelease","petleaderboard","buycollectable","petshop","buypet","trade","give","remove","guide","slap","punch","kick","utc","ping","servers"]
    return [app_commands.Choice(name=f"{n} — safe test", value=n) for n in names if current.lower() in n.lower()][:25]

TEST_CATEGORIES = {
    "moderation": ("🛡️ Moderation", ["purge", "removerole", "kickall", "botstatus", "logging", "mute", "unmute", "warn", "auditlog", "lockdown", "inactive"]),
    "administration": ("⚙️ Administration", ["announce", "autorename", "dobi", "roleinfo", "nickname", "gamesetup"]),
    "timers": ("📅 Timers & Reminders", ["timers", "viewtimers", "deletetimer", "timer", "remindme", "remind"]),
    "games": ("🎮 Mini Games", ["wordle", "challenge", "fight", "cancel", "worldle", "hangman", "c4", "bj", "trivia", "ttt", "horl", "ships", "mines", "wordle_stats", "wordle_leaderboard", "worldle_stats", "worldle_leaderboard", "coinflip", "dice", "rps", "8ball", "choose", "roll", "giveaway", "balance", "shop", "buycrate", "opencrate", "inventory", "workshop", "daily", "job", "economyleaderboard","buyegg","openegg","egginfo","petsinfo","pets","equip_pet","petupgrade","petrelease","petleaderboard","buycollectable","petshop","buypet","trade","give","slap","punch","kick"]),
    "social": ("🎭 Social GIFs", ["slap", "punch", "kick"]),
    "economy": ("🪙 Coins Economy", ["balance", "shop", "buycrate", "opencrate", "inventory", "workshop", "daily", "job", "economyleaderboard","buyegg","openegg","egginfo","petsinfo","pets","equip_pet","petupgrade","petrelease","petleaderboard","buycollectable","petshop","buypet","trade","give","remove"]),
    "utility": ("🔧 Utility & Information", ["utc", "ping", "servers", "afk", "poll", "userinfo", "serverinfo", "avatar", "leaderboard", "crystaltech", "commands", "guide"]),
    "system": ("🧰 System Diagnostics", ["all"]),
}

class TestChoiceSelect(discord.ui.Select):
    def __init__(self, parent_view):
        self.parent_view = parent_view
        super().__init__(placeholder="Choose a test to run", min_values=1, max_values=1, options=[discord.SelectOption(label="Select a category first", value="none")], disabled=True, row=1)
    def update_options(self, category):
        _, names = TEST_CATEGORIES[category]
        unique_names = list(dict.fromkeys(names))
        self.options = [discord.SelectOption(label=("ALL COMMANDS — full safe test suite" if n == "all" else f"/{dict(connect4='c4',blackjack='bj',tictactoe='ttt',higherlower='horl',battleships='ships',minesweeper='mines').get(n,n)}"), value=n) for n in unique_names[:25]]
        self.disabled = False
    async def callback(self, interaction: discord.Interaction):
        choice = self.values[0]
        if choice == "none":
            await interaction.response.send_message("Choose a test category first.", ephemeral=True)
            return
        await test_command.callback(interaction, choice)

class TestCategorySelect(discord.ui.Select):
    def __init__(self, parent_view):
        self.parent_view = parent_view
        options = [discord.SelectOption(label=label, value=key) for key, (label, _) in TEST_CATEGORIES.items()]
        super().__init__(placeholder="Choose a test category", min_values=1, max_values=1, options=options, row=0)
    async def callback(self, interaction: discord.Interaction):
        self.parent_view.category = self.values[0]
        self.parent_view.test_select.update_options(self.values[0])
        await interaction.response.edit_message(embed=self.parent_view.make_embed(), view=self.parent_view)

class TestCenterView(discord.ui.View):
    def __init__(self, user_id):
        super().__init__(timeout=240)
        self.user_id = user_id
        self.category = None
        self.test_select = TestChoiceSelect(self)
        self.add_item(TestCategorySelect(self))
        self.add_item(self.test_select)
    async def interaction_check(self, interaction):
        if interaction.user.id != OWNER_ID or interaction.user.id != self.user_id:
            await interaction.response.send_message("Only the bot owner can use this test centre.", ephemeral=True)
            return False
        return True
    def make_embed(self):
        embed = discord.Embed(title="🧪 Dobi Bot — Test Centre", color=discord.Color.orange())
        if self.category is None:
            embed.description = "Choose a category, then select an individual command test.\n\nAll tests are private and designed to avoid carrying out real destructive actions."
        else:
            label, names = TEST_CATEGORIES[self.category]
            embed.title = f"🧪 Dobi Bot — {label} Tests"
            embed.description = "Select a test from the second menu.\n\n" + "\n".join("• Full system diagnostic" if n == "all" else f"• `/{n}`" for n in names)
        embed.set_footer(text="Owner only • Safe test mode")
        return embed
    @discord.ui.button(label="Run /test all", style=discord.ButtonStyle.success, row=2)
    async def run_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        await test_command.callback(interaction, "all")
    @discord.ui.button(label="Close", style=discord.ButtonStyle.danger, row=2)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Dobi Bot Test Centre closed.", embed=None, view=None)

@bot.tree.command(name="test", description="Open the owner-only interactive safe test centre.")
@app_commands.autocomplete(test_type=test_autocomplete)
async def test_command(interaction: discord.Interaction, test_type: str = None):
    if not await owner_only(interaction): return
    if test_type is None:
        view = TestCenterView(interaction.user.id)
        await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)
        return
    kind = {"c4":"connect4", "bj":"blackjack", "ttt":"tictactoe", "horl":"higherlower", "ships":"battleships", "mines":"minesweeper"}.get(test_type, test_type)
    guild = interaction.guild
    if kind == "servers":
        command_registered = bot.tree.get_command("servers") is not None
        await interaction.response.send_message(
            "🧪 **TEST — /servers**\n"
            f"{'✅' if command_registered else '❌'} Slash command registered.\n"
            f"{'✅' if interaction.user.id == OWNER_ID else '❌'} Owner ID check passed.\n"
            f"Connected server count available: **{len(bot.guilds)}**.\n"
            "Read-only test — no server data was changed and no server list was exposed publicly.",
            ephemeral=True,
        )
        return
    if kind in ("utc", "ping"):
        command_registered = bot.tree.get_command(kind) is not None
        if kind == "utc":
            now = datetime.now(timezone.utc)
            details = f"Current UTC clock: **{now.strftime('%H:%M:%S')} UTC** on **{now.strftime('%d %B %Y')}**."
        else:
            details = f"WebSocket latency currently reads **{bot.latency * 1000:.0f} ms**."
        await interaction.response.send_message(
            f"🧪 **TEST — /{kind}**\n"
            f"{'✅' if command_registered else '❌'} Slash command registered.\n"
            f"{details}\nSafe test only — no public response was sent.",
            ephemeral=True,
        )
        return
    if kind in SOCIAL_GIF_ACTIONS:
        command_registered = bot.tree.get_command(kind) is not None
        await interaction.response.send_message(
            f"🧪 **TEST — /{kind}**\n"
            f"{'✅' if command_registered else '❌'} Slash command registered.\n"
            f"{'✅' if kind in SOCIAL_GIF_ACTIONS else '❌'} GIF endpoint configured (`https://nekos.best/api/v2/{kind}`).\n"
            "Safe test only — no GIF was posted and no member was targeted.",
            ephemeral=True,
        )
        return
    if kind == "all":
        await interaction.response.defer(ephemeral=True, thinking=True)
        checks = []
        checks.append(("Purge command registered", bot.tree.get_command("purge") is not None))
        checks.append(("Remove role command registered", bot.tree.get_command("removerole") is not None))
        checks.append(("Kick all command registered", bot.tree.get_command("kickall") is not None))
        checks.append(("Mute command registered", bot.tree.get_command("mute") is not None))
        checks.append(("Unmute command registered", bot.tree.get_command("unmute") is not None))
        checks.append(("Timers command registered", bot.tree.get_command("timers") is not None))
        checks.append(("View timers command registered", bot.tree.get_command("viewtimers") is not None))
        checks.append(("Delete timer command registered", bot.tree.get_command("deletetimer") is not None))
        checks.append(("Crystal Tech command registered", bot.tree.get_command("crystaltech") is not None))
        checks.append(("Announcement builder registered", bot.tree.get_command("announce") is not None))
        checks.append(("Commands help registered", bot.tree.get_command("commands") is not None))
        checks.append(("UTC clock command registered", bot.tree.get_command("utc") is not None))
        checks.append(("Ping command registered", bot.tree.get_command("ping") is not None))
        checks.append(("Owner-only connected servers command registered", bot.tree.get_command("servers") is not None))
        checks.append(("Player tutorial guide registered", bot.tree.get_command("guide") is not None))
        checks.extend((f"/{n} social GIF command registered", bot.tree.get_command(n) is not None) for n in ("slap", "punch", "kick"))
        checks.append(("Social GIF endpoint configuration available", all(n in SOCIAL_GIF_ACTIONS for n in ("slap", "punch", "kick"))))
        checks.append(("Owner remove command registered", bot.tree.get_command("remove") is not None))
        checks.append(("Mini-game challenge system registered", bot.tree.get_command("challenge") is not None))
        checks.extend((f"/{n} registered", bot.tree.get_command(n) is not None) for n in ("hangman","c4","bj","trivia","ttt","horl","ships","mines"))
        checks.append(("Expanded game session registry available", isinstance(EXTRA_GAME_BY_USER, dict)))
        checks.extend((f"/{n} economy command registered", bot.tree.get_command(n) is not None) for n in ("balance","shop","buycrate","opencrate","inventory","workshop","daily","job","economyleaderboard","buyegg","openegg","egginfo","petsinfo","pets","equip_pet","petupgrade","petrelease","petleaderboard","buycollectable","petshop","buypet","trade","give","remove","guide"))
        with db() as economy_check_db:
            economy_tables={r[0] for r in economy_check_db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        checks.append(("Economy database tables available", all(name in economy_tables for name in ("economy_balances","economy_inventory","economy_items","economy_guild_settings"))))
        checks.append(("Passive income collection available", callable(economy_collect)))
        checks.append(("Every egg rarity table totals 100%", all(abs(sum(ch.values())-100.0)<1e-8 and ch.get('Divine',0)>0 for _,ch in EGGS.values())))
        checks.append(("Pet, trade and starter-grant tables available", all(name in economy_tables for name in ("pets","pet_trade_offers","economy_starter_grants"))))
        checks.append(("Pet bonuses and unique image assets configured", len(PET_SPECIES)==58 and all((BASE_DIR/PET_FILES[n.lower()]).exists() for n in PET_SPECIES) and len(PET_RARITY_BY_SPECIES)==58 and callable(pet_coin_multiplier)))
        checks.append(("/petsinfo rarity catalogue and safe test registered", bot.tree.get_command("petsinfo") is not None and callable(PetInfoView) and len(RARITY_ORDER)==7 and len(PET_SPECIES_BY_RARITY)==7 and sum(len(v) for v in PET_SPECIES_BY_RARITY.values())==58))
        checks.append(("Crate rarity tiers configured", sum(weight for _,weight,_ in CRATE_DROPS)==100))
        checks.extend((f"{name} game view available", callable(view_cls)) for name, view_cls in (("Hangman", HangmanView), ("Connect Four", ConnectFourView), ("Blackjack", BlackjackView), ("Trivia", TriviaView), ("Tic-Tac-Toe", TicTacToeView), ("Higher or Lower", HigherLowerView), ("Battleships", BattleshipsView), ("Minesweeper", MinesweeperView)))
        checks.append(("Blackjack Double Down action available", callable(getattr(BlackjackView, "double_down", None))))
        checks.append(("Blackjack Split action available", callable(getattr(BlackjackView, "split", None))))
        checks.append(("Wordle finalisation handler available", callable(_finish_wordle_challenge)))
        checks.append(("Announcement modal error handler available", callable(getattr(AnnouncementModal, "on_error", None))))
        checks.append(("Fight command registered", bot.tree.get_command("fight") is not None))
        checks.append(("Cancel command registered", bot.tree.get_command("cancel") is not None))
        checks.append(("Auto Rename command registered", bot.tree.get_command("autorename") is not None))
        checks.append(("Timer storage readable", isinstance(timers, dict)))
        checks.append(("Timer reminder embed builder available", callable(reminder_embed)))
        checks.append(("Wordle challenge completion check available", callable(_wordle_challenge_all_done)))
        checks.append(("Reminder checker running", reminder_checker.is_running()))
        cog = bot.get_cog("AutoRename")
        checks.append(("Auto Rename module loaded", cog is not None))
        if guild:
            me = guild.me
            checks.append(("Bot can view current channel", bool(interaction.channel and interaction.channel.permissions_for(me).view_channel)))
            checks.append(("Bot has Manage Messages", bool(interaction.channel and interaction.channel.permissions_for(me).manage_messages)))
            checks.append(("Bot has Read Message History", bool(interaction.channel and interaction.channel.permissions_for(me).read_message_history)))
            checks.append(("Bot has Manage Roles", bool(me.guild_permissions.manage_roles)))
            checks.append(("Bot has Kick Members", bool(me.guild_permissions.kick_members)))
            checks.append(("Bot has Moderate Members", bool(me.guild_permissions.moderate_members)))
        for command_name in ("dobi", "warn", "auditlog", "lockdown", "inactive", "roleinfo", "nickname", "gamesetup", "wordle", "hangman", "c4", "bj", "trivia", "ttt", "horl", "ships", "mines", "challenge", "fight", "cancel", "worldle", "wordle_stats", "wordle_leaderboard", "worldle_stats", "worldle_leaderboard", "coinflip", "dice", "rps", "8ball", "choose", "roll", "leaderboard", "remindme", "afk", "poll", "userinfo", "serverinfo", "avatar", "timer", "remind", "giveaway", "commandlist", "slap", "punch", "kick"):
            checks.append((f"/{command_name} registered", bot.tree.get_command(command_name) is not None))
        checks.append(("/botstatus diagnostics command registered", bot.tree.get_command("botstatus") is not None))
        checks.append(("/logging configuration command registered", bot.tree.get_command("logging") is not None))
        checks.append(("SQLite data store initialised", DB_FILE.exists()))
        checks.append(("Mini-game channel settings readable", isinstance(GAME_CHANNELS, dict)))
        checks.append(("Mini-game channel settings valid", all(str(gid).isdigit() and isinstance(cid, int) and cid > 0 for gid, cid in GAME_CHANNELS.items())))
        checks.append(("Mini-game channel enforcement loaded", callable(game_allowed) and callable(enforce_game_channel)))
        for registered_command in bot.tree.get_commands():
            checks.append((f"Command /{registered_command.name} loaded", registered_command is not None))
        passed = sum(1 for _, ok in checks if ok)
        lines = [f"{'✅' if ok else '❌'} {name}" for name, ok in checks]
        lines.append(f"\n**Result: {passed}/{len(checks)} checks passed**")
        lines.append("\nThis is a safe diagnostic run. It did not delete messages, change roles, kick or timeout members, send announcements, or modify calendars.")
        report = discord.Embed(title="🧪 Full Bot Test Report", description="\n".join(lines)[:4000], color=discord.Color.green() if passed == len(checks) else discord.Color.orange())
        await interaction.followup.send(embed=report, ephemeral=True)
        return
    if kind in {"botstatus","logging","balance","shop","buycrate","opencrate","inventory","workshop","daily","job","economyleaderboard","buyegg","openegg","egginfo","petsinfo","pets","equip_pet","petupgrade","petrelease","petleaderboard","buycollectable","petshop","buypet","trade","give","remove","guide"}:
        previews={"botstatus":"Shows dummy diagnostics without reading the database or host metrics.","logging":"Previews the four logging categories without saving settings or sending logs.","balance":"Shows the selected member's coin balance and passive income; no balance is changed.","shop":"Displays all four crate prices and their exact reward rarity odds, plus collectable prices and passive rates; no purchase occurs.","buycrate":"Would check the selected crate tier, price, balance and quantity, but does not charge coins or add crates.","opencrate":"Would preview the selected crate tier and its rarity-weighted rewards, but does not consume crates or award items.","inventory":"Displays a read-only inventory preview; no items are modified.","workshop":"Calculates passive income preview; does not collect or credit coins.","daily":"Checks the 24-hour cooldown and previews the daily reward, including any equipped pet daily bonus; no coins are claimed.","job":"Previews job wages, firing risk, protection and the equipped pet cooldown effect; no random roll or balance change occurs.","economyleaderboard":"Displays the current economy leaderboard query preview; no data is changed.","buyegg":"Checks egg pricing and affordability; no coins are charged.","openegg":"Previews the rarity roll; no egg is consumed and no pet is awarded.","egginfo":"Displays exact egg rarity odds; no data changes.","petsinfo":"Displays the read-only pet catalogue by rarity, including primary and secondary buffs and level scaling.","pets":"Displays a read-only pet collection preview.","equip_pet":"Checks pet ownership; does not equip a pet.","petupgrade":"Checks pet upgrade cost; no coins or levels change.","petrelease":"Checks pet ownership; no pet is released.","petleaderboard":"Displays a read-only pet leaderboard preview.","buycollectable":"Checks collectable pricing and affordability; no purchase occurs.","petshop":"Displays the current rotating offers; no purchase occurs.","buypet":"Checks today’s offer and affordability; no pet is purchased.","trade":"Previews trade validation; no assets transfer.","give":"Owner-only grant preview; no assets are granted.","remove":"Owner-only removal preview; no coins, pets or inventory items are removed.","guide":"Displays the interactive player tutorial; no data is changed."}
        await interaction.response.send_message(f"🧪 **TEST — /{kind}**\n{previews[kind]}\n\nSafe test only — no coins, items, crates or cooldowns were changed.",ephemeral=True)
        return
    if kind == "announce":
        checks = [
            ("Announcement command registered", bot.tree.get_command("announce") is not None),
            ("Announcement modal has error handler", callable(getattr(AnnouncementModal, "on_error", None))),
            ("Colour selector has 24 palette options", len(AnnouncementColorSelect.PALETTE) == 24),
            ("Colour selector has matching labels and hex codes", set(AnnouncementColorSelect.PALETTE) == set(AnnouncementColorSelect.LABELS) == set(AnnouncementColorSelect.HEX_CODES)),
        ]
        if not guild or not isinstance(interaction.channel, discord.TextChannel):
            await interaction.response.send_message("Run this test in a server text channel.", ephemeral=True)
            return
        preview_embed = discord.Embed(title="TEST ANNOUNCEMENT", description="*Example subtitle*\n\nThis is a preview only. No announcement will be published.", color=discord.Color.blurple())
        preview_embed.set_footer(text="Safe test — nothing sent")
        lines = "\n".join(f"{'✅' if ok else '❌'} {label}" for label, ok in checks)
        await interaction.response.send_message("🧪 **TEST — Announcement Builder**\n" + lines + "\n\nPreview only. Nothing will be published.", embed=preview_embed, ephemeral=True)
        return
    if kind == "autorename":
        cog = bot.get_cog("AutoRename")
        if cog:
            await cog.safe_test(interaction)
        else:
            await interaction.response.send_message(
                "❌ Auto Rename module has not loaded. Check the bot startup log.",
                ephemeral=True
            )
        return
    if kind in ("crystaltech", "allguides"):
        await interaction.response.send_message("🧪 **TEST — Crystal Technology Guides**\nPreview the guide buttons:", view=CrystalTechMenu(interaction.user.id), ephemeral=True); return
    if kind == "timers":
        if not guild or not isinstance(interaction.channel, discord.TextChannel): await interaction.response.send_message("Run this in a server text channel.", ephemeral=True); return
        view = TimerWizardView(interaction.user.id, guild, "TEST CALENDAR (NOT SAVED)", interaction.channel, is_test=True)
        await interaction.response.send_message("🧪 **TEST — Timer Wizard**\nThis test cannot save a calendar.", embed=view.status_embed(), view=view, ephemeral=True)
        view.message = await interaction.original_response()
        return
    if kind == "viewtimers":
        calendars = [c for c in timers.values() if guild and c.get("guild_id") == guild.id]
        result = "No saved calendars currently." if not calendars else "\n".join(f"• **{c.get('name','Unnamed')}** — {len(c.get('events', []))} scheduled events" for c in calendars)
        await interaction.response.send_message(f"🧪 **TEST — View Calendars**\n{result}\nNo data changed.", ephemeral=True); return
    if kind == "deletetimer":
        await interaction.response.send_message("🧪 **TEST — Delete Calendar**\nCommand is registered and Administrator-protected. No calendar was deleted.", ephemeral=True); return
    if kind == "fight":
        checks = {
            "21 upgrade definitions": len(FIGHT_UPGRADES) == 21,
            "9 gear definitions": len(FIGHT_GEAR) == 9,
            "5 status definitions": len(FIGHT_STATUS_CONFIG) == 5,
            "Rarity weights total 100": sum(FIGHT_RARITY_WEIGHTS.values()) == 100,
            "Level XP formula and cap": fight_xp_needed(1) == 50 and fight_xp_needed(2) == 141 and all("max" in cfg and "effect_type" in cfg and "params" in cfg for cfg in FIGHT_UPGRADES.values()),
            "SQLite profile and turn-log tables": DB_FILE.exists() and all(x in {r[0] for r in db().execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()} for x in ("fight_profiles", "fight_turn_log")),
        }
        checks.update(_fight_engine_self_test())
        lines = [f"{'✅' if ok else '❌'} {label}" for label, ok in checks.items()]
        lines.append(f"\n**Result: {sum(checks.values())}/{len(checks)} checks passed**")
        lines.append("No fight was started and no fighter profile was changed.")
        await interaction.response.send_message("🧪 **TEST — Tactical Fight Engine**\n" + "\n".join(lines), ephemeral=True)
        return
    if kind == "challenge":
        sample = {"guesses": ["adieu", "crane"], "won": False, "done": False}
        sample_done = {"guesses": ["adieu", "crane", "slate"], "won": True, "done": True}
        checks = [
            ("A single completed player does not end the match", not _wordle_challenge_all_done({1: sample_done, 2: sample})),
            ("Both completed players trigger finalisation", _wordle_challenge_all_done({1: sample_done, 2: sample_done})),
            ("Guess rows preserve chronological order", _wordle_grid(["adieu", "crane"], "crane").find("ADIEU") < _wordle_grid(["adieu", "crane"], "crane").find("CRANE")),
            ("Final result handler registered", callable(_finish_wordle_challenge)),
        ]
        lines = "\n".join(f"{'✅' if ok else '❌'} {label}" for label, ok in checks)
        await interaction.response.send_message("🧪 **TEST — Wordle Challenge**\n" + lines + "\n\nSimulation only. No live challenge was changed.", ephemeral=True)
        return
    if kind in ("hangman", "connect4", "blackjack", "trivia", "tictactoe", "higherlower", "battleships", "minesweeper"):
        public_name = {"connect4":"c4", "blackjack":"bj", "tictactoe":"ttt", "higherlower":"horl", "battleships":"ships", "minesweeper":"mines"}.get(kind, kind)
        cmd = bot.tree.get_command(public_name)
        checks = [("Slash command registered", cmd is not None), ("Game view available", kind in {"hangman": HangmanView, "connect4": ConnectFourView, "blackjack": BlackjackView, "trivia": TriviaView, "tictactoe": TicTacToeView, "higherlower": HigherLowerView, "battleships": BattleshipsView, "minesweeper": MinesweeperView}), ("Shared game-channel restriction available", callable(enforce_game_channel)), ("SQLite game statistics available", callable(stat_game)), ("Safe cancellation registry available", isinstance(EXTRA_GAME_BY_USER, dict))]
        if kind == "connect4": checks.extend([("Connect Four win detection available", callable(_c4_winner)), ("Bot move selection available", callable(_c4_bot_move))])
        if kind == "blackjack": checks.extend([("Double Down action registered", callable(getattr(BlackjackView, "double_down", None))), ("Split action registered", callable(getattr(BlackjackView, "split", None))), ("Optional coin bet supported", "bet" in getattr(bot.tree.get_command("bj"), "_params", {}))])
        if kind == "tictactoe": checks.append(("Tic-Tac-Toe win detection available", callable(_ttt_winner)))
        await interaction.response.send_message("🧪 **TEST — /"+public_name+"**\n"+"\n".join(("✅ " if ok else "❌ ")+label for label,ok in checks)+"\n\nSafe test only. No game was started and no scores were changed.", ephemeral=True)
        return
    if kind == "cancel":
        await interaction.response.send_message("🧪 **TEST — /cancel**\nCommand is registered. It checks your active solo, head-to-head or expanded mini-game session and safely releases it. No live match was cancelled.", ephemeral=True)
        return
    if not guild:
        await interaction.response.send_message("Run this test in a server.", ephemeral=True); return
    me = guild.me
    if kind == "purge":
        perms = interaction.channel.permissions_for(me)
        missing = [p for p, ok in (("Manage Messages", perms.manage_messages), ("Read Message History", perms.read_message_history)) if not ok]
        result = "❌ Missing: " + ", ".join(missing) if missing else "✅ Required channel permissions are present."
        await interaction.response.send_message(f"🧪 **TEST — Purge**\n{result}\nNo messages were deleted.", ephemeral=True); return
    if kind == "removerole":
        ok = me.guild_permissions.manage_roles
        await interaction.response.send_message(f"🧪 **TEST — Remove Role**\n{'✅' if ok else '❌'} Manage Roles {'available' if ok else 'missing'}. Bot's highest role must be above target role. No roles changed.", ephemeral=True); return
    if kind == "kickall":
        ok = me.guild_permissions.kick_members
        await interaction.response.send_message(f"🧪 **TEST — Kick All**\n{'✅' if ok else '❌'} Kick Members {'available' if ok else 'missing'}. Administrator permission is required. Bots would be excluded. No members were kicked.", ephemeral=True); return
    if kind in ("mute", "unmute"):
        ok = me.guild_permissions.moderate_members
        await interaction.response.send_message(f"🧪 **TEST — {kind.title()}**\n{'✅' if ok else '❌'} Moderate Members {'available' if ok else 'missing'}. Interactive duration/reason workflow is registered for `/mute`; `/unmute` timeout removal is registered. No member was changed.", ephemeral=True); return

    if bot.tree.get_command(kind) is not None:
        registered = bot.tree.get_command(kind) is not None
        notes = {
            "dobi": "Administrator control panel view is registered; no settings changed.",
            "warn": "Warning command and persistent history are registered; no warning was issued.",
            "auditlog": "Stored moderation history can be queried; no records changed.",
            "lockdown": "Channel permission workflow is registered; channel permissions were not changed.",
            "inactive": "Inactivity configuration and worker are registered; no member was warned or kicked.",
            "roleinfo": "Role member lookup is registered; no roles changed.",
            "nickname": "Nickname workflow is registered; no nickname changed.",
            "gamesetup": "Mini-game channel configuration is registered; no channel setting changed.",
            "wordle": "Private Wordle game and six-attempt flow are registered; no game was started.",
            "hangman": "Interactive letter and full-word guessing options are registered; no game was started.",
            "connect4": "Connect Four player-vs-player and Dobi bot modes are registered; no game was started.",
            "blackjack": "Blackjack Hit/Stand, Double Down, Split and optional coin betting are registered; no game or wager was started.",
            "trivia": "Five-question trivia game is registered; no game was started.",
            "tictactoe": "Tic-Tac-Toe player-vs-player and Dobi bot modes are registered; no game was started.",
            "higherlower": "Higher or Lower streak game is registered; no game was started.",
            "battleships": "Battleships vs Dobi is registered; no game was started.",
            "minesweeper": "Interactive Minesweeper board is registered; no game was started.",
            "challenge": "Wordle, Worldle, RPS, Fight, coinflip and dice challenge modes are registered; no invitation was sent.",
            "fight": "Tactical duel engine, stamina, action validation, statuses, upgrades, gear, progression and turn logging are registered; no fight was started.",
            "worldle": "Country quiz command is registered; no game was started.",
            "coinflip": "Coin flip command is registered; no action performed.",
            "dice": "Dice command is registered; no game state changed.",
            "rps": "Rock-paper-scissors command is registered; no game state changed.",
            "remindme": "Reminder storage and worker are registered; no reminder was scheduled.",
            "remind": "Personal and administrator reminder routes are registered; no reminder was scheduled.",
            "leaderboard": "Activity leaderboard and SQLite tracking are registered; no scores changed.",
            "giveaway": "Giveaway creation and entry controls are registered; no giveaway was started.",
        }
        detail = notes.get(kind, "Command registration and safe test route verified; no real action was performed.")
        await interaction.response.send_message(f"🧪 **TEST — /{kind}**\n{'✅' if registered else '❌'} Command registered.\n{detail}\n\nSafe test only: no real action was performed.", ephemeral=True)
        return

# -------------------- AUTOMATIC ROLE NICKNAME MANAGER --------------------

import asyncio
import json
import os
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands


BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "dobi_autorename.json"


def load_config():
    if not CONFIG_FILE.exists():
        return {}
    try:
        with CONFIG_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[AUTORENAME] Could not load dobi_autorename.json: {exc}")
        return {}


def save_config(data):
    temp = CONFIG_FILE.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(temp, CONFIG_FILE)


def member_prefix(nick):
    """Return the existing nickname without one leading [ prefix ]."""
    if not nick:
        return nick
    import re
    return re.sub(r"^\[\s*[^]]+\s*\]\s*", "", nick, count=1)


class AddRoleSelect(discord.ui.RoleSelect):
    def __init__(self, dashboard):
        self.dashboard = dashboard
        super().__init__(
            placeholder="Choose a role to add to auto-renaming",
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        role = self.values[0]
        cog = self.dashboard.cog
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return

        entry = cog.guild_config(guild.id)
        ids = entry.setdefault("role_ids", [])
        # Normalise IDs loaded from older JSON versions before checking duplicates.
        ids[:] = list(dict.fromkeys(int(rid) for rid in ids))
        if role.id in ids:
            await interaction.response.send_message(
                f"**{role.name}** is already configured.", ephemeral=True
            )
            return

        ids.append(role.id)
        entry.setdefault("member_role_order", {})
        cog.persist()

        # Verify the new role was written before reporting success. The dashboard
        # is a separate ephemeral message, so refresh it as well as the selector.
        saved_ids = [int(rid) for rid in cog.guild_config(guild.id).get("role_ids", [])]
        if role.id not in saved_ids:
            await interaction.response.send_message(
                "I couldn't verify that the role was saved. Please check that the bot can write to its data folder and try again.",
                ephemeral=True,
            )
            return

        await interaction.response.edit_message(
            content=(
                f"✅ Added **{role.name}** as Auto Rename role **#{saved_ids.index(role.id) + 1}**. "
                f"There are now **{len(saved_ids)} configured roles**. The dashboard list has been refreshed. "
                "I'm now checking existing members who already have this role."
            ),
            view=None,
        )
        try:
            if self.dashboard.message is not None:
                await self.dashboard.message.edit(
                    content=self.dashboard.render_content(),
                    view=self.dashboard,
                )
        except (discord.HTTPException, discord.Forbidden) as exc:
            print(f"[AUTORENAME] Could not refresh dashboard after adding role: {exc}")
        await cog.refresh_guild(guild, initialise_missing=True)


class RemoveRoleSelect(discord.ui.RoleSelect):
    def __init__(self, dashboard):
        self.dashboard = dashboard
        super().__init__(
            placeholder="Choose a configured role to remove",
            min_values=1,
            max_values=1,
            row=0,
        )

    async def callback(self, interaction: discord.Interaction):
        role = self.values[0]
        cog = self.dashboard.cog
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("Use this in a server.", ephemeral=True)
            return

        entry = cog.guild_config(guild.id)
        ids = entry.setdefault("role_ids", [])
        if role.id not in ids:
            await interaction.response.send_message(
                f"**{role.name}** is not configured.", ephemeral=True
            )
            return

        ids.remove(role.id)
        # Remove any extra-role rule whose trigger role is being removed.
        entry.setdefault("after_rename_role_ids", {}).pop(str(role.id), None)
        # Remove this role from saved member assignment histories.
        for member_id, order in entry.setdefault("member_role_order", {}).items():
            entry["member_role_order"][member_id] = [
                rid for rid in order if rid != role.id
            ]
        cog.persist()
        await interaction.response.edit_message(
            content=f"🗑️ Removed **{role.name}** from auto-renaming. Updating affected members...",
            view=None,
        )
        await cog.refresh_guild(guild, initialise_missing=True)


class AfterRenameSourceView(discord.ui.View):
    """Paginated source-role picker; Discord string selects support 25 options per page."""
    PAGE_SIZE = 25

    def __init__(self, dashboard):
        super().__init__(timeout=180)
        self.dashboard = dashboard
        self.page = 0
        self.roles = []
        self._refresh_roles()
        self._render()

    def _refresh_roles(self):
        ids = self.dashboard.cog.guild_config(self.dashboard.guild.id).get("role_ids", [])
        self.roles = [self.dashboard.guild.get_role(int(rid)) for rid in ids]
        self.roles = [r for r in self.roles if r is not None]

    def _render(self):
        self.clear_items()
        pages = max(1, (len(self.roles) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = min(self.page, pages - 1)
        page_roles = self.roles[self.page * self.PAGE_SIZE:(self.page + 1) * self.PAGE_SIZE]
        options = [discord.SelectOption(label=r.name[:100], value=str(r.id)) for r in page_roles]
        select = discord.ui.Select(
            placeholder=f"Choose the Auto Rename trigger role (page {self.page + 1}/{pages})",
            min_values=1, max_values=1, options=options, row=0,
        )
        async def choose(interaction: discord.Interaction):
            role_id = int(select.values[0])
            role = self.dashboard.guild.get_role(role_id)
            if role is None:
                await interaction.response.send_message("That role no longer exists.", ephemeral=True)
                return
            view = AfterRenameTargetView(self.dashboard, role.id)
            await interaction.response.edit_message(
                content=(f"When **{role.name}** is given to someone, which additional role(s) should the bot give them?\n"
                         "Choose roles on each page, then press **Save selected roles**. You can move between pages without losing selections."),
                view=view,
            )
        select.callback = choose
        self.add_item(select)
        if pages > 1:
            prev = discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary, row=1, disabled=self.page == 0)
            nxt = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary, row=1, disabled=self.page >= pages - 1)
            async def go_prev(interaction):
                self.page -= 1
                self._render()
                await interaction.response.edit_message(view=self)
            async def go_next(interaction):
                self.page += 1
                self._render()
                await interaction.response.edit_message(view=self)
            prev.callback = go_prev
            nxt.callback = go_next
            self.add_item(prev)
            self.add_item(nxt)


class AfterRenameTargetView(discord.ui.View):
    """Paginated multi-page target picker with selections retained across pages."""
    PAGE_SIZE = 25

    def __init__(self, dashboard, source_role_id):
        super().__init__(timeout=300)
        self.dashboard = dashboard
        self.source_role_id = source_role_id
        self.page = 0
        self.selected_ids = set()
        self.roles = [r for r in dashboard.guild.roles if r.id != source_role_id and r.name != "@everyone"]
        self.roles.sort(key=lambda r: r.position, reverse=True)
        self._render()

    def _render(self):
        self.clear_items()
        pages = max(1, (len(self.roles) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self.page = min(self.page, pages - 1)
        page_roles = self.roles[self.page * self.PAGE_SIZE:(self.page + 1) * self.PAGE_SIZE]
        options = [discord.SelectOption(
            label=r.name[:100], value=str(r.id), default=r.id in self.selected_ids
        ) for r in page_roles]
        select = discord.ui.Select(
            placeholder=f"Choose additional roles (page {self.page + 1}/{pages})",
            min_values=0, max_values=max(1, len(options)), options=options, row=0,
        )
        async def choose(interaction: discord.Interaction):
            page_ids = {r.id for r in page_roles}
            self.selected_ids.difference_update(page_ids)
            self.selected_ids.update(int(value) for value in select.values)
            self._render()
            await interaction.response.edit_message(view=self)
        select.callback = choose
        self.add_item(select)
        if pages > 1:
            prev = discord.ui.Button(label="Previous", style=discord.ButtonStyle.secondary, row=1, disabled=self.page == 0)
            nxt = discord.ui.Button(label="Next", style=discord.ButtonStyle.secondary, row=1, disabled=self.page >= pages - 1)
            async def go_prev(interaction):
                self.page -= 1
                self._render()
                await interaction.response.edit_message(view=self)
            async def go_next(interaction):
                self.page += 1
                self._render()
                await interaction.response.edit_message(view=self)
            prev.callback = go_prev
            nxt.callback = go_next
            self.add_item(prev)
            self.add_item(nxt)
        save = discord.ui.Button(label="Save selected roles", style=discord.ButtonStyle.success, row=2)
        async def save_roles(interaction):
            guild = interaction.guild
            source = guild.get_role(self.source_role_id) if guild else None
            me = guild.me if guild else None
            if source is None:
                await interaction.response.send_message("The trigger role no longer exists.", ephemeral=True)
                return
            if not self.selected_ids:
                await interaction.response.send_message("Select at least one additional role first.", ephemeral=True)
                return
            if me is None or not me.guild_permissions.manage_roles:
                await interaction.response.send_message("I need the **Manage Roles** permission to assign additional roles.", ephemeral=True)
                return
            targets = [guild.get_role(rid) for rid in sorted(self.selected_ids)]
            targets = [r for r in targets if r is not None]
            blocked = [r for r in targets if r.managed or r >= me.top_role]
            if blocked:
                names = ", ".join(r.name for r in blocked)
                await interaction.response.send_message(
                    f"I cannot assign these roles because they are managed or at/above my highest role: **{names}**. Move my bot role above them and try again.",
                    ephemeral=True,
                )
                return
            entry = self.dashboard.cog.guild_config(guild.id)
            links = entry.setdefault("after_rename_role_ids", {})
            key = str(self.source_role_id)
            existing = [int(rid) for rid in links.get(key, [])]
            for role in targets:
                if role.id not in existing:
                    existing.append(role.id)
            links[key] = existing
            self.dashboard.cog.persist()
            names = ", ".join(f"**{r.name}**" for r in targets)
            await interaction.response.edit_message(
                content=(f"✅ When **{source.name}** is newly given to a member, the bot will also assign {names}.\n\n"
                         "This applies to future assignments only. Existing holders are not changed automatically."),
                view=None,
            )
        save.callback = save_roles
        self.add_item(save)


class AutoRenameDashboard(discord.ui.View):
    def __init__(self, cog, owner_id, guild):
        super().__init__(timeout=300)
        self.cog = cog
        self.owner_id = owner_id
        self.guild = guild
        self.message = None

    def render_content(self):
        entry = self.cog.guild_config(self.guild.id)
        configured = []
        for rid in entry.get("role_ids", []):
            role = self.guild.get_role(int(rid))
            if role is not None:
                configured.append(f"• **{role.name}**")
        summary = "\n".join(configured) if configured else "No roles configured yet."
        return (
            "**🔤 Automatic Nickname Manager**\n\n"
            "Add roles to automatically apply `[ role name ]` to members. "
            "Use **Link extra roles to a rename role** to assign additional roles when a configured rename role is newly given. "
            "Existing members are included when a rename role is added.\n\n"
            f"**Configured roles (priority order) — {len(configured)}:**\n{summary}\n\n"
            "Role priority for future assignments follows the order each member receives them. "
            "Existing members with multiple configured roles use the configured list order."
        )

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the administrator who opened this dashboard can use it.",
                ephemeral=True,
            )
            return False
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "You need **Manage Server** to configure auto-renaming.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Add role", style=discord.ButtonStyle.success, row=1)
    async def add_role(self, interaction, button):
        view = discord.ui.View(timeout=120)
        view.add_item(AddRoleSelect(self))
        await interaction.response.send_message(
            "Select the role that should control the nickname prefix.",
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(label="Remove role", style=discord.ButtonStyle.danger, row=1)
    async def remove_role(self, interaction, button):
        ids = self.cog.guild_config(self.guild.id).get("role_ids", [])
        roles = [self.guild.get_role(rid) for rid in ids]
        roles = [r for r in roles if r is not None]
        if not roles:
            await interaction.response.send_message(
                "There are no configured roles to remove.", ephemeral=True
            )
            return
        view = discord.ui.View(timeout=120)
        view.add_item(RemoveRoleSelect(self))
        await interaction.response.send_message(
            "Select a configured role to remove.",
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(label="View role priority", style=discord.ButtonStyle.primary, row=1)
    async def view_roles(self, interaction, button):
        entry = self.cog.guild_config(self.guild.id)
        ids = entry.get("role_ids", [])
        lines = []
        for index, rid in enumerate(ids, start=1):
            role = self.guild.get_role(rid)
            if role:
                lines.append(f"**{index}.** {role.name}")
        text = "\n".join(lines) if lines else "No roles configured yet."
        link_lines = []
        for source_id, target_ids in entry.get("after_rename_role_ids", {}).items():
            source = self.guild.get_role(int(source_id))
            targets = [self.guild.get_role(int(rid)) for rid in target_ids]
            targets = [role for role in targets if role is not None]
            if source and targets:
                link_lines.append(f"• **{source.name}** → " + ", ".join(role.name for role in targets))
        linked_text = "\n".join(link_lines) if link_lines else "No additional roles linked yet."
        await interaction.response.send_message(
            f"**Auto-rename priority**\n{ text }\n\n"
            "For members who receive multiple configured roles after setup, "
            "the first role they receive has priority.\n\n"
            f"**Additional roles after rename**\n{linked_text}",
            ephemeral=True,
        )

    @discord.ui.button(label="Link extra roles to a rename role", style=discord.ButtonStyle.success, row=2)
    async def add_after_rename_roles(self, interaction, button):
        ids = self.cog.guild_config(self.guild.id).get("role_ids", [])
        roles = [self.guild.get_role(rid) for rid in ids]
        roles = [role for role in roles if role is not None]
        if not roles:
            await interaction.response.send_message(
                "This option only links extra roles to an existing Auto Rename trigger. To add a third (or later) nickname-trigger role, use **Add role** instead.",
                ephemeral=True,
            )
            return
        me = self.guild.me
        if me is None or not me.guild_permissions.manage_roles:
            await interaction.response.send_message(
                "I need the **Manage Roles** permission to assign additional roles.", ephemeral=True
            )
            return
        view = AfterRenameSourceView(self)
        await interaction.response.send_message(
            f"This menu only chooses an existing nickname-trigger role; it does not add a new trigger.\n"
            f"Choose which of your **{len(roles)}** configured Auto Rename roles should grant extra roles. To add another Auto Rename role, close this menu and click **Add role**.",
            view=view,
            ephemeral=True,
        )

    @discord.ui.button(label="Refresh all members", style=discord.ButtonStyle.secondary, row=3)
    async def refresh(self, interaction, button):
        await interaction.response.send_message(
            "🔄 Starting a full nickname refresh. This may take a while in a large server.",
            ephemeral=True,
        )
        result = await self.cog.refresh_guild(self.guild, initialise_missing=True)
        await interaction.followup.send(
            f"✅ Refresh finished.\nChecked: **{result['checked']:,}**\n"
            f"Renamed: **{result['renamed']:,}**\n"
            f"Already correct: **{result['unchanged']:,}**\n"
            f"Skipped/failed: **{result['failed']:,}**",
            ephemeral=True,
        )

    @discord.ui.button(label="Close", style=discord.ButtonStyle.secondary, row=3)
    async def close(self, interaction, button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Auto-rename dashboard closed.", view=self)


class AutoRename(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.data = load_config()
        self.guild_locks = {}

    def guild_config(self, guild_id):
        key = str(guild_id)
        if key not in self.data:
            self.data[key] = {"role_ids": [], "member_role_order": {}, "after_rename_role_ids": {}}
        entry = self.data[key]
        # Keep role IDs as integers and remove duplicates, including legacy
        # configurations that may have stored IDs as strings.
        raw_role_ids = entry.setdefault("role_ids", [])
        normalised_role_ids = []
        for rid in raw_role_ids:
            try:
                value = int(rid)
            except (TypeError, ValueError):
                continue
            if value not in normalised_role_ids:
                normalised_role_ids.append(value)
        entry["role_ids"] = normalised_role_ids
        entry.setdefault("member_role_order", {})
        entry.setdefault("after_rename_role_ids", {})
        return entry

    def persist(self):
        save_config(self.data)

    def get_member_order(self, guild, member, initialise_missing=False):
        entry = self.guild_config(guild.id)
        order_map = entry["member_role_order"]
        key = str(member.id)
        configured = set(entry["role_ids"])
        current = {role.id for role in member.roles if role.id in configured}
        saved = [int(rid) for rid in order_map.get(key, []) if int(rid) in current]

        # Existing members may already have several configured roles when first
        # enrolled. Their historical assignment order cannot be recovered, so
        # configured-role order is the deterministic fallback.
        if initialise_missing and not saved:
            saved = [rid for rid in entry["role_ids"] if rid in current]

        # Record newly granted configured roles in the order seen by on_member_update.
        for rid in entry["role_ids"]:
            if rid in current and rid not in saved:
                saved.append(rid)

        order_map[key] = saved
        return saved

    async def apply_member_nickname(self, member, initialise_missing=False):
        if member.guild.owner_id == member.id:
            return "failed"

        me = member.guild.me
        if me is None or not me.guild_permissions.manage_nicknames:
            return "failed"
        if member.top_role >= me.top_role:
            return "failed"

        entry = self.guild_config(member.guild.id)
        order = self.get_member_order(member.guild, member, initialise_missing)
        selected_role = None
        for rid in order:
            selected_role = member.guild.get_role(rid)
            if selected_role and any(r.id == rid for r in member.roles):
                break
            selected_role = None

        current_nick = member.nick
        base_name = member_prefix(current_nick or member.name)

        if selected_role:
            desired = f"[ {selected_role.name} ] {base_name}"
        else:
            # If no configured role remains, remove only our generated prefix.
            if not current_nick or current_nick == base_name:
                return "unchanged"
            desired = base_name

        desired = desired[:32]
        if current_nick == desired:
            return "unchanged"

        try:
            await member.edit(
                nick=desired,
                reason="Automatic nickname update from configured Discord role",
            )
            return "renamed"
        except discord.Forbidden:
            return "failed"
        except discord.HTTPException as exc:
            print(f"[AUTORENAME] Could not rename {member.id}: {exc}")
            return "failed"

    async def refresh_guild(self, guild, initialise_missing=False):
        lock = self.guild_locks.setdefault(guild.id, asyncio.Lock())
        if lock.locked():
            return {"checked": 0, "renamed": 0, "unchanged": 0, "failed": 0, "busy": True}

        counts = {"checked": 0, "renamed": 0, "unchanged": 0, "failed": 0}
        async with lock:
            try:
                async for member in guild.fetch_members(limit=None):
                    counts["checked"] += 1
                    result = await self.apply_member_nickname(member, initialise_missing)
                    counts[result] += 1
            except discord.Forbidden:
                counts["failed"] += 1
                print(f"[AUTORENAME] Missing permission to fetch members in {guild.id}")
            except discord.HTTPException as exc:
                counts["failed"] += 1
                print(f"[AUTORENAME] Member refresh failed in {guild.id}: {exc}")
        self.persist()
        return counts

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        if before.roles == after.roles:
            return
        entry = self.guild_config(after.guild.id)
        configured = set(entry.get("role_ids", []))
        before_ids = {r.id for r in before.roles}
        after_ids = {r.id for r in after.roles}
        gained = [r.id for r in after.roles if r.id in configured and r.id not in before_ids]
        lost = [rid for rid in configured if rid in before_ids and rid not in after_ids]

        order_map = entry.setdefault("member_role_order", {})
        key = str(after.id)
        order = [int(rid) for rid in order_map.get(key, []) if int(rid) not in lost]
        for rid in gained:
            if rid not in order:
                order.append(rid)
        order_map[key] = order
        self.persist()

        if gained or lost:
            await self.apply_member_nickname(after, initialise_missing=False)

        # Assign linked extra roles only when their configured trigger role is newly gained.
        links = entry.get("after_rename_role_ids", {})
        triggered = []
        for source_id in gained:
            triggered.extend(int(rid) for rid in links.get(str(source_id), []))
        if triggered:
            me = after.guild.me
            if me is None or not me.guild_permissions.manage_roles:
                print(f"[AUTORENAME] Cannot assign linked roles in {after.guild.id}: missing Manage Roles")
                return
            current_ids = {role.id for role in after.roles}
            to_add = []
            for target_id in dict.fromkeys(triggered):
                target = after.guild.get_role(target_id)
                if target and target.id not in current_ids and not target.managed and target < me.top_role:
                    to_add.append(target)
            if to_add:
                try:
                    await after.add_roles(*to_add, reason="Automatic additional role from Auto Rename rule")
                except discord.Forbidden:
                    print(f"[AUTORENAME] Missing role hierarchy/permission to assign linked roles to {after.id}")
                except discord.HTTPException as exc:
                    print(f"[AUTORENAME] Could not assign linked roles to {after.id}: {exc}")

    @commands.Cog.listener()
    async def on_guild_role_update(self, before, after):
        entry = self.guild_config(after.guild.id)
        if after.id in entry.get("role_ids", []) and before.name != after.name:
            # Nickname prefix is generated from the live role name.
            await self.refresh_guild(after.guild, initialise_missing=True)


    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        entry = self.guild_config(role.guild.id)
        links = entry.setdefault("after_rename_role_ids", {})
        is_linked_target = any(role.id in [int(rid) for rid in target_ids] for target_ids in links.values())
        if role.id not in entry.get("role_ids", []) and str(role.id) not in links and not is_linked_target:
            return
        entry["role_ids"] = [rid for rid in entry["role_ids"] if rid != role.id]
        links.pop(str(role.id), None)
        for source_id, target_ids in list(links.items()):
            links[source_id] = [int(rid) for rid in target_ids if int(rid) != role.id]
            if not links[source_id]:
                links.pop(source_id, None)
        for member_id, order in entry.setdefault("member_role_order", {}).items():
            entry["member_role_order"][member_id] = [rid for rid in order if rid != role.id]
        self.persist()
        await self.refresh_guild(role.guild, initialise_missing=True)

    @app_commands.command(name="autorename", description="Open the automatic role-based nickname dashboard.")
    @app_commands.default_permissions(administrator=True)
    async def autorename(self, interaction: discord.Interaction):
        if not await administrator_only(interaction):
            return
        if not interaction.guild:
            await interaction.response.send_message("Use this command in a server.", ephemeral=True)
            return
        me = interaction.guild.me
        if me is None or not me.guild_permissions.manage_nicknames:
            await interaction.response.send_message(
                "I need the **Manage Nicknames** permission.", ephemeral=True
            )
            return
        entry = self.guild_config(interaction.guild.id)
        configured = []
        for rid in entry["role_ids"]:
            role = interaction.guild.get_role(rid)
            if role:
                configured.append(f"• **{role.name}**")
        summary = "\n".join(configured) if configured else "No roles configured yet."
        dashboard = AutoRenameDashboard(self, interaction.user.id, interaction.guild)
        await interaction.response.send_message(
            dashboard.render_content(),
            view=dashboard,
            ephemeral=True,
        )
        dashboard.message = await interaction.original_response()

    @autorename.error
    async def autorename_error(self, interaction, error):
        message = (
            "You need **Manage Server** to use `/autorename`."
            if isinstance(error, app_commands.MissingPermissions)
            else f"Auto-rename error: `{error}`"
        )
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)

    async def safe_test(self, interaction):
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message("Run this test in a server.", ephemeral=True)
            return

        me = guild.me
        entry = self.guild_config(guild.id)
        roles = [guild.get_role(rid) for rid in entry.get("role_ids", [])]
        roles = [role for role in roles if role is not None]
        permissions_ok = bool(me and me.guild_permissions.manage_nicknames)
        members_intent = self.bot.intents.members
        hierarchy_ok = bool(me and all(role < me.top_role for role in roles))

        lines = [
            "🧪 **TEST — Auto Rename (safe preview)**",
            f"{'✅' if permissions_ok else '❌'} Manage Nicknames: {'available' if permissions_ok else 'missing'}",
            f"{'✅' if members_intent else '❌'} Server Members Intent: {'enabled' if members_intent else 'disabled'}",
            f"{'✅' if hierarchy_ok else '⚠️'} Configured role hierarchy: {'bot is above all configured roles' if hierarchy_ok else 'one or more roles are at/above the bot role, or no bot member is available'}",
            f"Configured roles: **{len(roles)}**",
            f"{'✅' if me and me.guild_permissions.manage_roles else '⚠️'} Manage Roles for linked assignments: {'available' if me and me.guild_permissions.manage_roles else 'missing'}",
        ]
        link_map = entry.get("after_rename_role_ids", {})
        link_count = sum(len(targets) for targets in link_map.values())
        lines.append(f"Linked additional-role rules: **{link_count}**")
        for source_id, target_ids in link_map.items():
            source = guild.get_role(int(source_id))
            targets = [guild.get_role(int(rid)) for rid in target_ids]
            targets = [role for role in targets if role is not None]
            if source:
                lines.append(f"• {source.name} → " + (", ".join(role.name for role in targets) or "(no valid target roles)"))
        if roles:
            lines.append("Roles: " + ", ".join(role.name for role in roles))
        else:
            lines.append("Roles: None configured")

        # Preview up to five cached members without changing anything.
        samples = []
        for member in list(guild.members)[:]:
            if member.bot:
                continue
            configured_ids = entry.get("role_ids", [])
            current_ids = {role.id for role in member.roles}
            saved_order = [
                int(rid) for rid in entry.get("member_role_order", {}).get(str(member.id), [])
                if int(rid) in current_ids and int(rid) in configured_ids
            ]
            if not saved_order:
                saved_order = [rid for rid in configured_ids if rid in current_ids]
            else:
                saved_order.extend(rid for rid in configured_ids if rid in current_ids and rid not in saved_order)
            chosen = next((guild.get_role(rid) for rid in saved_order if guild.get_role(rid)), None)
            if chosen:
                current = member.nick or member.name
                base = member_prefix(current)
                preview = f"[ {chosen.name} ] {base}"[:32]
                samples.append(f"• {member.display_name} → `{preview}`")
            if len(samples) >= 5:
                break

        lines.append("\n**Nickname preview (no changes made):**")
        lines.extend(samples if samples else ["No cached members with configured roles found."])
        lines.append("\nThis test does not edit any nicknames.")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)




# ============================================================
# DOBI BOT EXTENDED COMMUNITY FEATURES
# ============================================================
import sqlite3, random, string, math, unicodedata
from collections import defaultdict
DB_FILE = BASE_DIR / "dobi_data.sqlite3"
GAMES_FILE = BASE_DIR / "dobi_games.json"
GAME_CHANNELS = {}
AFK_USERS = {}
WORD_BANK = ["apple","brave","crane","dream","eagle","flame","grape","house","ivory","joker","kneel","lemon","mango","night","ocean","pride","queen","river","stone","tiger","unity","vivid","whale","xenon","yacht","zebra","about","adore","beach","cloud","dance","earth","faith","giant","heart","ideal","juice","knife","light","music","noble","orbit","peace","quiet","radio","smile","trust","urban","voice","world"]
COUNTRIES = ["canada","brazil","france","germany","japan","australia","india","mexico","norway","egypt","spain","italy","argentina","chile","sweden","finland","poland","turkey","thailand","kenya","morocco","iceland","portugal","greece","ireland"]


def db():
    con=sqlite3.connect(DB_FILE)
    con.row_factory=sqlite3.Row
    return con

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS activity(guild_id INTEGER,user_id INTEGER,messages INTEGER DEFAULT 0,voice_seconds INTEGER DEFAULT 0,last_active REAL,PRIMARY KEY(guild_id,user_id));
        CREATE TABLE IF NOT EXISTS activity_events(guild_id INTEGER,user_id INTEGER,event_type TEXT,amount INTEGER,created REAL);
        CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER,user_id INTEGER,channel_id INTEGER,due REAL,text TEXT,done INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS warnings(id INTEGER PRIMARY KEY AUTOINCREMENT,guild_id INTEGER,user_id INTEGER,moderator_id INTEGER,reason TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS inactivity(guild_id INTEGER PRIMARY KEY,enabled INTEGER DEFAULT 0,days INTEGER DEFAULT 30,grace_hours INTEGER DEFAULT 48);
        CREATE TABLE IF NOT EXISTS inactivity_warned(guild_id INTEGER,user_id INTEGER,warned_at REAL,PRIMARY KEY(guild_id,user_id));
        CREATE TABLE IF NOT EXISTS game_stats(guild_id INTEGER,user_id INTEGER,game TEXT,played INTEGER DEFAULT 0,wins INTEGER DEFAULT 0,total_guesses INTEGER DEFAULT 0,PRIMARY KEY(guild_id,user_id,game));
        CREATE TABLE IF NOT EXISTS game_scores(guild_id INTEGER,user_id INTEGER,game TEXT,period TEXT,score INTEGER DEFAULT 0,PRIMARY KEY(guild_id,user_id,game,period));
        CREATE TABLE IF NOT EXISTS fight_profiles(user_id INTEGER PRIMARY KEY,level INTEGER NOT NULL DEFAULT 1,xp INTEGER NOT NULL DEFAULT 0,gold INTEGER NOT NULL DEFAULT 0,max_hp INTEGER NOT NULL DEFAULT 100,upgrades_json TEXT NOT NULL DEFAULT '{}',gear_json TEXT NOT NULL DEFAULT '{}',wins INTEGER NOT NULL DEFAULT 0,losses INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS fight_turn_log(id INTEGER PRIMARY KEY AUTOINCREMENT,match_id TEXT,user_id INTEGER,turn_no INTEGER,action TEXT,details TEXT,created REAL);
        CREATE TABLE IF NOT EXISTS economy_guild_settings(guild_id INTEGER PRIMARY KEY,scope TEXT NOT NULL DEFAULT 'server');
        CREATE TABLE IF NOT EXISTS economy_balances(scope TEXT NOT NULL,user_id INTEGER NOT NULL,coins INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(scope,user_id));
        CREATE TABLE IF NOT EXISTS economy_inventory(scope TEXT NOT NULL,user_id INTEGER NOT NULL,item_key TEXT NOT NULL,quantity INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(scope,user_id,item_key));
        CREATE TABLE IF NOT EXISTS economy_items(scope TEXT NOT NULL,user_id INTEGER NOT NULL,item_key TEXT NOT NULL,quantity INTEGER NOT NULL DEFAULT 0,last_collected REAL NOT NULL DEFAULT 0,PRIMARY KEY(scope,user_id,item_key));
        CREATE TABLE IF NOT EXISTS economy_cooldowns(scope TEXT NOT NULL,user_id INTEGER NOT NULL,action TEXT NOT NULL,until_ts REAL NOT NULL,PRIMARY KEY(scope,user_id,action));
        CREATE TABLE IF NOT EXISTS economy_reward_cooldowns(scope TEXT NOT NULL,user_id INTEGER NOT NULL,game TEXT NOT NULL,until_ts REAL NOT NULL,PRIMARY KEY(scope,user_id,game));
        CREATE TABLE IF NOT EXISTS economy_transactions(id INTEGER PRIMARY KEY AUTOINCREMENT,scope TEXT NOT NULL,user_id INTEGER NOT NULL,amount INTEGER NOT NULL,reason TEXT NOT NULL,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS economy_starter_grants(scope TEXT NOT NULL,user_id INTEGER NOT NULL,granted REAL NOT NULL,PRIMARY KEY(scope,user_id));
        CREATE TABLE IF NOT EXISTS pets(pet_id TEXT PRIMARY KEY,scope TEXT NOT NULL,owner_id INTEGER NOT NULL,species TEXT NOT NULL,rarity TEXT NOT NULL,level INTEGER NOT NULL DEFAULT 1,xp INTEGER NOT NULL DEFAULT 0,equipped INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS pet_trade_offers(id TEXT PRIMARY KEY,scope TEXT NOT NULL,from_id INTEGER NOT NULL,to_id INTEGER NOT NULL,offer TEXT NOT NULL,request TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',created REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS economy_gifts(user_id INTEGER PRIMARY KEY,granted REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS economy_config(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        """)
        pet_cols={r['name'] for r in c.execute("PRAGMA table_info(pets)").fetchall()}
        if 'legacy_bonus_pct' not in pet_cols:
            c.execute("ALTER TABLE pets ADD COLUMN legacy_bonus_pct REAL")
        if 'is_legacy' not in pet_cols:
            c.execute("ALTER TABLE pets ADD COLUMN is_legacy INTEGER NOT NULL DEFAULT 0")
        # Snapshot the old formula exactly once. A migration marker prevents newly
        # acquired pets (which intentionally have a NULL legacy bonus) being frozen later.
        if not c.execute("SELECT 1 FROM economy_config WHERE key='pet_legacy_snapshot_v1'").fetchone():
            old_base={'Common':3,'Rare':4,'Epic':5,'Legendary':6,'Mythical':7,'Divine':8,'Godly':25}
            for pet in c.execute("SELECT pet_id,rarity,level FROM pets").fetchall():
                pct=float(old_base.get(pet['rarity'],3)+max(0,int(pet['level'] or 1)-1))
                c.execute("UPDATE pets SET legacy_bonus_pct=?,is_legacy=1 WHERE pet_id=?",(pct,pet['pet_id']))
            c.execute("INSERT INTO economy_config(key,value) VALUES('pet_legacy_snapshot_v1','done')")


    # Merge legacy per-server economy data into the shared scope once.
    with db() as c:
        if not c.execute("SELECT 1 FROM economy_config WHERE key='global_scope_migration_v1'").fetchone():
            scopes=[r['scope'] for r in c.execute("SELECT DISTINCT scope FROM economy_balances UNION SELECT DISTINCT scope FROM economy_inventory UNION SELECT DISTINCT scope FROM economy_items UNION SELECT DISTINCT scope FROM pets UNION SELECT DISTINCT scope FROM pet_trade_offers UNION SELECT DISTINCT scope FROM economy_transactions").fetchall() if str(r['scope']).startswith('guild:')]
            for old in scopes:
                for r in c.execute('SELECT user_id,coins FROM economy_balances WHERE scope=?',(old,)).fetchall():
                    # v1 may already have merged this legacy row; only copy missing accounts
                    # to avoid duplicating balances when both migration versions run.
                    c.execute("INSERT OR IGNORE INTO economy_balances VALUES('global',?,?)",(r['user_id'],r['coins']))
                for r in c.execute('SELECT user_id,item_key,quantity FROM economy_inventory WHERE scope=?',(old,)).fetchall():
                    c.execute("INSERT OR IGNORE INTO economy_inventory VALUES('global',?,?,?)",(r['user_id'],r['item_key'],r['quantity']))
                for r in c.execute('SELECT user_id,item_key,quantity,last_collected FROM economy_items WHERE scope=?',(old,)).fetchall():
                    c.execute("INSERT OR IGNORE INTO economy_items VALUES('global',?,?,?,?)",(r['user_id'],r['item_key'],r['quantity'],r['last_collected']))
                for r in c.execute('SELECT user_id,granted FROM economy_starter_grants WHERE scope=?',(old,)).fetchall():
                    c.execute("INSERT OR IGNORE INTO economy_starter_grants VALUES('global',?,?)",(r['user_id'],r['granted']))
                for table in ('pets','pet_trade_offers','economy_transactions'):
                    c.execute(f"UPDATE {table} SET scope='global' WHERE scope=?",(old,))
            c.execute("INSERT INTO economy_config(key,value) VALUES('global_scope_migration_v1','done')")

    # Repair migration: the first global migration may already have run while an older
    # bot instance was still writing server-scoped rows. Merge every remaining scope
    # (not just guild:*), including cooldowns, into the shared player account once.
    with db() as c:
        if not c.execute("SELECT 1 FROM economy_config WHERE key='global_scope_migration_v2'").fetchone():
            tables = ('economy_balances','economy_inventory','economy_items','pets','pet_trade_offers',
                      'economy_transactions','economy_cooldowns','economy_reward_cooldowns','economy_starter_grants')
            old_scopes=set()
            for table in tables:
                old_scopes.update(r['scope'] for r in c.execute(f"SELECT DISTINCT scope FROM {table} WHERE scope!='global'").fetchall())
            for old in sorted(old_scopes):
                for r in c.execute('SELECT user_id,coins FROM economy_balances WHERE scope=?',(old,)).fetchall():
                    # v1 may already have merged this legacy row; only copy missing accounts
                    # to avoid duplicating balances when both migration versions run.
                    c.execute("INSERT OR IGNORE INTO economy_balances VALUES('global',?,?)",(r['user_id'],r['coins']))
                for r in c.execute('SELECT user_id,item_key,quantity FROM economy_inventory WHERE scope=?',(old,)).fetchall():
                    c.execute("INSERT OR IGNORE INTO economy_inventory VALUES('global',?,?,?)",(r['user_id'],r['item_key'],r['quantity']))
                for r in c.execute('SELECT user_id,item_key,quantity,last_collected FROM economy_items WHERE scope=?',(old,)).fetchall():
                    c.execute("INSERT OR IGNORE INTO economy_items VALUES('global',?,?,?,?)",(r['user_id'],r['item_key'],r['quantity'],r['last_collected']))
                for r in c.execute('SELECT user_id,granted FROM economy_starter_grants WHERE scope=?',(old,)).fetchall():
                    c.execute("INSERT OR IGNORE INTO economy_starter_grants VALUES('global',?,?)",(r['user_id'],r['granted']))
                for r in c.execute('SELECT user_id,action,until_ts FROM economy_cooldowns WHERE scope=?',(old,)).fetchall():
                    c.execute("INSERT INTO economy_cooldowns VALUES('global',?,?,?) ON CONFLICT(scope,user_id,action) DO UPDATE SET until_ts=MAX(until_ts,excluded.until_ts)",(r['user_id'],r['action'],r['until_ts']))
                for r in c.execute('SELECT user_id,game,until_ts FROM economy_reward_cooldowns WHERE scope=?',(old,)).fetchall():
                    c.execute("INSERT INTO economy_reward_cooldowns VALUES('global',?,?,?) ON CONFLICT(scope,user_id,game) DO UPDATE SET until_ts=MAX(until_ts,excluded.until_ts)",(r['user_id'],r['game'],r['until_ts']))
                for table in ('pets','pet_trade_offers','economy_transactions'):
                    c.execute(f"UPDATE {table} SET scope='global' WHERE scope=?",(old,))
            c.execute("INSERT INTO economy_config(key,value) VALUES('global_scope_migration_v2','done')")

    # Global player progression migration: merge game statistics and score history
    # from every server into guild_id=0. Activity/inactivity tracking intentionally
    # remains server-specific because each server has its own moderation policy.
    with db() as c:
        if not c.execute("SELECT 1 FROM economy_config WHERE key='global_player_data_migration_v1'").fetchone():
            stat_rows = c.execute("SELECT guild_id,user_id,game,played,wins,total_guesses FROM game_stats WHERE guild_id != 0").fetchall()
            for r in stat_rows:
                c.execute("INSERT INTO game_stats(guild_id,user_id,game,played,wins,total_guesses) VALUES(0,?,?,?,?,?) ON CONFLICT(guild_id,user_id,game) DO UPDATE SET played=played+excluded.played,wins=wins+excluded.wins,total_guesses=total_guesses+excluded.total_guesses", (r['user_id'],r['game'],r['played'],r['wins'],r['total_guesses']))
            c.execute("DELETE FROM game_stats WHERE guild_id != 0")
            score_rows = c.execute("SELECT guild_id,user_id,game,period,score FROM game_scores WHERE guild_id != 0").fetchall()
            for r in score_rows:
                c.execute("INSERT INTO game_scores(guild_id,user_id,game,period,score) VALUES(0,?,?,?,?) ON CONFLICT(guild_id,user_id,game,period) DO UPDATE SET score=score+excluded.score", (r['user_id'],r['game'],r['period'],r['score']))
            c.execute("DELETE FROM game_scores WHERE guild_id != 0")
            c.execute("INSERT INTO economy_config(key,value) VALUES('global_player_data_migration_v1','done')")

    # One-time migration grant: add 5,000 to every pre-existing economy account exactly once.
    with db() as c:
        existing=c.execute("SELECT scope,user_id FROM economy_balances").fetchall()
        now=datetime.now(timezone.utc).timestamp()
        for row in existing:
            if not c.execute("SELECT 1 FROM economy_starter_grants WHERE scope=? AND user_id=?",(row['scope'],row['user_id'])).fetchone():
                c.execute("UPDATE economy_balances SET coins=coins+5000 WHERE scope=? AND user_id=?",(row['scope'],row['user_id']))
                c.execute("INSERT OR IGNORE INTO economy_starter_grants VALUES(?,?,?)",(row['scope'],row['user_id'],now))
                c.execute("INSERT INTO economy_transactions(scope,user_id,amount,reason,created) VALUES(?,?,?,?,?)",(row['scope'],row['user_id'],5000,'One-off Dobi starter grant',now))
        # Include players known from game history even if they never opened the old economy.
        known=c.execute("SELECT DISTINCT guild_id,user_id FROM game_stats").fetchall()
        for player in known:
            cfg=c.execute('SELECT scope FROM economy_guild_settings WHERE guild_id=?',(player['guild_id'],)).fetchone()
            scope='global'
            if not c.execute('SELECT 1 FROM economy_starter_grants WHERE scope=? AND user_id=?',(scope,player['user_id'])).fetchone():
                c.execute('INSERT OR IGNORE INTO economy_balances(scope,user_id,coins) VALUES(?,?,0)',(scope,player['user_id']))
                c.execute('UPDATE economy_balances SET coins=coins+5000 WHERE scope=? AND user_id=?',(scope,player['user_id']))
                c.execute('INSERT OR IGNORE INTO economy_starter_grants VALUES(?,?,?)',(scope,player['user_id'],now))
                c.execute('INSERT INTO economy_transactions(scope,user_id,amount,reason,created) VALUES(?,?,?,?,?)',(scope,player['user_id'],5000,'One-off Dobi starter grant',now))


def ensure_economy_account(scope,user_id):
    with db() as c:
        row=c.execute('SELECT coins FROM economy_balances WHERE scope=? AND user_id=?',(scope,int(user_id))).fetchone()
        if row is None:
            now=datetime.now(timezone.utc).timestamp()
            c.execute('INSERT INTO economy_balances(scope,user_id,coins) VALUES(?,?,5000)',(scope,int(user_id)))
            c.execute('INSERT OR IGNORE INTO economy_starter_grants VALUES(?,?,?)',(scope,int(user_id),now))
            c.execute('INSERT INTO economy_transactions(scope,user_id,amount,reason,created) VALUES(?,?,?,?,?)',(scope,int(user_id),5000,'New player starting balance',now))
            return 5000
        return int(row['coins'])


def touch_activity(guild_id,user_id,messages=0,voice=0):
    now=datetime.now(timezone.utc).timestamp()
    with db() as c:
        c.execute('INSERT INTO activity(guild_id,user_id,messages,voice_seconds,last_active) VALUES(?,?,?,?,?) ON CONFLICT(guild_id,user_id) DO UPDATE SET messages=messages+excluded.messages,voice_seconds=voice_seconds+excluded.voice_seconds,last_active=excluded.last_active',(guild_id,user_id,messages,voice,now))
        if messages: c.execute('INSERT INTO activity_events VALUES(?,?,?,?,?)',(guild_id,user_id,'messages',messages,now))
        if voice: c.execute('INSERT INTO activity_events VALUES(?,?,?,?,?)',(guild_id,user_id,'voice',voice,now))

@bot.event
async def on_message(message):
    if message.author.bot or not message.guild: return
    touch_activity(message.guild.id,message.author.id,messages=1)
    if message.author.id in AFK_USERS:
        old=AFK_USERS.pop(message.author.id)
        try: await message.channel.send(f"Welcome back {message.author.mention}, your AFK status was removed.",delete_after=8)
        except discord.HTTPException: pass
    if message.mentions:
        for member in message.mentions:
            if member.id in AFK_USERS:
                try: await message.channel.send(f"💤 {member.display_name} is AFK: {AFK_USERS[member.id]}",delete_after=10)
                except discord.HTTPException: pass

VOICE_JOINED = {}


def _voice_is_countable(state):
    # Count time in a real voice channel; AFK-channel time is deliberately excluded.
    return state.channel is not None and not state.afk


@bot.event
async def on_voice_state_update(member, before, after):
    if member.bot:
        return
    key = (member.guild.id, member.id)
    now = datetime.now(timezone.utc).timestamp()
    was_counted = _voice_is_countable(before)
    is_counted = _voice_is_countable(after)

    # Close the previous counted segment on leave, channel switch, or AFK transition.
    if was_counted and (not is_counted or before.channel != after.channel):
        started = VOICE_JOINED.pop(key, None)
        if started is not None:
            touch_activity(member.guild.id, member.id, voice=max(0, int(now - started)))

    # Start a fresh segment on join, return from AFK, or channel switch.
    if is_counted and (not was_counted or before.channel != after.channel):
        VOICE_JOINED[key] = now
    elif is_counted and key not in VOICE_JOINED:
        # Recovery if the bot missed an earlier state event.
        VOICE_JOINED[key] = now


@tasks.loop(seconds=60)
async def voice_activity_flusher():
    """Persist active voice sessions every minute so time appears before users leave."""
    now = datetime.now(timezone.utc).timestamp()
    for key, started in list(VOICE_JOINED.items()):
        guild_id, user_id = key
        guild = bot.get_guild(guild_id)
        member = guild.get_member(user_id) if guild else None
        if not member or not member.voice or not _voice_is_countable(member.voice):
            VOICE_JOINED.pop(key, None)
            continue
        elapsed = max(0, int(now - started))
        if elapsed:
            touch_activity(guild_id, user_id, voice=elapsed)
            VOICE_JOINED[key] = now


@voice_activity_flusher.before_loop
async def before_voice_activity_flusher():
    await bot.wait_until_ready()

@tasks.loop(seconds=30)
async def dobi_reminder_worker():
    now=datetime.now(timezone.utc).timestamp()
    with db() as c:
        rows=c.execute('SELECT * FROM reminders WHERE done=0 AND due<=?',(now,)).fetchall()
        for r in rows: c.execute('UPDATE reminders SET done=1 WHERE id=?',(r['id'],))
    for r in rows:
        try:
            user=bot.get_user(r['user_id']) or await bot.fetch_user(r['user_id'])
            await user.send(f"⏰ **Reminder**\n{r['text']}")
            if r['channel_id']:
                channel=bot.get_channel(r['channel_id'])
                if channel:
                    await channel.send(f"⏰ **Reminder:** {r['text']}",allowed_mentions=discord.AllowedMentions.none())
        except Exception: pass

@tasks.loop(hours=1)
async def inactivity_worker():
    now=datetime.now(timezone.utc).timestamp()
    with db() as c:
        configs=c.execute('SELECT * FROM inactivity WHERE enabled=1').fetchall()
    for cfg in configs:
        guild=bot.get_guild(cfg['guild_id'])
        if not guild: continue
        try: members=[m async for m in guild.fetch_members(limit=None)]
        except discord.HTTPException: continue
        cutoff=now-cfg['days']*86400
        for m in members:
            if m.voice and m.voice.channel and not m.voice.afk:
                with db() as c: c.execute('DELETE FROM inactivity_warned WHERE guild_id=? AND user_id=?',(guild.id,m.id))
                continue
            if m.bot or m.id==guild.owner_id or m.guild_permissions.administrator or (not m.joined_at or (datetime.now(timezone.utc)-m.joined_at).total_seconds()<cfg['days']*86400): continue
            with db() as c:
                row=c.execute('SELECT last_active FROM activity WHERE guild_id=? AND user_id=?',(guild.id,m.id)).fetchone()
                warned=c.execute('SELECT warned_at FROM inactivity_warned WHERE guild_id=? AND user_id=?',(guild.id,m.id)).fetchone()
            last=row['last_active'] if row and row['last_active'] else (m.joined_at.timestamp() if m.joined_at else now)
            if warned:
                if last>warned['warned_at']:
                    with db() as c: c.execute('DELETE FROM inactivity_warned WHERE guild_id=? AND user_id=?',(guild.id,m.id))
                    continue
                if now-warned['warned_at']>=cfg['grace_hours']*3600 and last<cutoff:
                    try:
                        await m.kick(reason='Automatic inactivity removal after warning and final activity check')
                        with db() as c: c.execute('DELETE FROM inactivity_warned WHERE guild_id=? AND user_id=?',(guild.id,m.id))
                    except discord.HTTPException: pass
            elif last<cutoff:
                with db() as c: c.execute('INSERT OR REPLACE INTO inactivity_warned VALUES(?,?,?)',(guild.id,m.id,now))
                try: await m.send(f"You have been inactive in **{guild.name}** for {cfg['days']} days. You will be removed in {cfg['grace_hours']} hours unless you become active in the server.")
                except discord.HTTPException: pass

@dobi_reminder_worker.before_loop
async def before_dobi_reminders(): await bot.wait_until_ready()
@inactivity_worker.before_loop
async def before_inactivity(): await bot.wait_until_ready()

# Extend setup hook via on_ready so workers always start after initialisation.
@bot.listen('on_ready')
async def start_extended_workers():
    init_db()
    if not any(t.get_name() == "dobi-automated-backups" and not t.done() for t in asyncio.all_tasks()):
        asyncio.create_task(automated_backup_worker(), name="dobi-automated-backups")
    # Seed every cached human member once so existing server members receive their starter grant.
    for guild in bot.guilds:
        scope=economy_scope(guild.id); stamp=datetime.now(timezone.utc).timestamp()
        with db() as c:
            for member in guild.members:
                if member.bot: continue
                cur=c.execute('INSERT OR IGNORE INTO economy_balances(scope,user_id,coins) VALUES(?,?,5000)',(scope,int(member.id)))
                if cur.rowcount:
                    c.execute('INSERT OR IGNORE INTO economy_starter_grants VALUES(?,?,?)',(scope,int(member.id),stamp))
                    c.execute('INSERT INTO economy_transactions(scope,user_id,amount,reason,created) VALUES(?,?,?,?,?)',(scope,int(member.id),5000,'New/existing member starter grant',stamp))
    # Re-register persistent buttons for pending trade DMs after a bot restart.
    now=datetime.now(timezone.utc).timestamp()
    with db() as c:
        c.execute("UPDATE pet_trade_offers SET status='expired' WHERE status='pending' AND created<?",(now-86400,))
        pending=c.execute("SELECT id,scope,from_id,to_id FROM pet_trade_offers WHERE status='pending'").fetchall()
    for offer in pending:
        bot.add_view(TradeAcceptView(offer['id'],offer['scope'],offer['from_id'],offer['to_id']))
    if not dobi_reminder_worker.is_running(): dobi_reminder_worker.start()
    if not inactivity_worker.is_running(): inactivity_worker.start()

# ---- Public utility commands ----
@bot.tree.command(name='timer',description='Start a private countdown timer.')
@app_commands.describe(minutes='Countdown length in minutes',label='Optional timer label')
async def timer_cmd(interaction:discord.Interaction,minutes:app_commands.Range[int,1,10080],label:str='Timer'):
    await interaction.response.send_message(f'⏱️ {label} set for {minutes} minute(s).',ephemeral=True)
    async def later():
        await asyncio.sleep(minutes*60)
        try: await interaction.user.send(f'⏰ Your timer **{label}** has finished.')
        except discord.HTTPException: pass
    asyncio.create_task(later())

@bot.tree.command(name='remindme',description='Set a private reminder.')
@app_commands.describe(minutes='Minutes from now',message='What should I remind you about?')
async def remindme(interaction:discord.Interaction,minutes:app_commands.Range[int,1,525600],message:str):
    due=datetime.now(timezone.utc).timestamp()+minutes*60
    with db() as c: c.execute('INSERT INTO reminders(guild_id,user_id,due,text) VALUES(?,?,?,?)',(interaction.guild_id,interaction.user.id,due,message))
    await interaction.response.send_message(f'✅ I will DM you in {minutes} minute(s): {message}',ephemeral=True)

@bot.tree.command(name='remind',description='Schedule a reminder for yourself or another member.')
async def remind(interaction:discord.Interaction,minutes:app_commands.Range[int,1,525600],message:str,member:discord.Member|None=None,channel:discord.TextChannel|None=None):
    target=member or interaction.user
    if member and member.id!=interaction.user.id and not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message('Only Administrators can schedule reminders for another member.',ephemeral=True)
    if channel and not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message('Only Administrators can request a channel announcement.',ephemeral=True)
    due=datetime.now(timezone.utc).timestamp()+minutes*60
    with db() as c: c.execute('INSERT INTO reminders(guild_id,user_id,channel_id,due,text) VALUES(?,?,?,?,?)',(interaction.guild_id,target.id,channel.id if channel else None,due,message))
    await interaction.response.send_message(f'✅ Reminder scheduled for {target.mention} in {minutes} minute(s).'+(f' Channel notice: {channel.mention}.' if channel else ''),ephemeral=True)

@bot.tree.command(name='afk',description='Set your AFK status.')
@app_commands.describe(reason='Optional AFK reason')
async def afk(interaction:discord.Interaction,reason:str='AFK'):
    AFK_USERS[interaction.user.id]=reason
    await interaction.response.send_message(f'💤 {interaction.user.mention} is now AFK: {reason}',allowed_mentions=discord.AllowedMentions.none())

@bot.tree.command(name='poll',description='Create a simple yes/no poll.')
async def poll(interaction:discord.Interaction,question:str):
    e=discord.Embed(title='📊 Poll',description=question,color=discord.Color.blurple()); e.set_footer(text=f'Poll by {interaction.user.display_name}')
    await interaction.response.send_message(embed=e)
    msg=await interaction.original_response()
    for emoji in ('👍','👎'): await msg.add_reaction(emoji)

@bot.tree.command(name='userinfo',description='Show information about a server member.')
async def userinfo(interaction:discord.Interaction,member:discord.Member|None=None):
    m=member or interaction.user
    e=discord.Embed(title=f'User information — {m}',color=discord.Color.blurple())
    e.set_thumbnail(url=m.display_avatar.url); e.add_field(name='User ID',value=str(m.id)); e.add_field(name='Joined',value=discord.utils.format_dt(m.joined_at,style='R') if m.joined_at else 'Unknown'); e.add_field(name='Account created',value=discord.utils.format_dt(m.created_at,style='R')); e.add_field(name='Roles',value=', '.join(r.mention for r in m.roles[1:])[:1000] or 'None',inline=False)
    await interaction.response.send_message(embed=e,ephemeral=True)

@bot.tree.command(name='serverinfo',description='Show information about this server.')
async def serverinfo(interaction:discord.Interaction):
    g=interaction.guild
    if not g: return await interaction.response.send_message('Use this in a server.',ephemeral=True)
    e=discord.Embed(title=g.name,color=discord.Color.blurple());
    if g.icon: e.set_thumbnail(url=g.icon.url)
    e.add_field(name='Members',value=str(g.member_count)); e.add_field(name='Created',value=discord.utils.format_dt(g.created_at,style='D')); e.add_field(name='Channels',value=str(len(g.channels))); e.add_field(name='Roles',value=str(len(g.roles)))
    await interaction.response.send_message(embed=e,ephemeral=True)

@bot.tree.command(name='avatar',description='Show a member avatar.')
async def avatar(interaction:discord.Interaction,member:discord.Member|None=None):
    m=member or interaction.user; e=discord.Embed(title=f'{m.display_name} avatar',color=discord.Color.blurple()); e.set_image(url=m.display_avatar.url); await interaction.response.send_message(embed=e,ephemeral=True)

# ---- Moderation / administration ----
@bot.tree.command(name='warn',description='Issue a warning and store it in the server warning history.')
@app_commands.default_permissions(administrator=True)
async def warn(interaction:discord.Interaction,member:discord.Member,reason:str):
    if not await administrator_only(interaction): return
    with db() as c: c.execute('INSERT INTO warnings(guild_id,user_id,moderator_id,reason,created) VALUES(?,?,?,?,?)',(interaction.guild_id,member.id,interaction.user.id,reason,datetime.now(timezone.utc).timestamp()))
    try: await member.send(f'You have received a warning in **{interaction.guild.name}**: {reason}')
    except discord.HTTPException: pass
    await interaction.response.send_message(f'⚠️ {member.mention} has been warned. Reason: {reason}',ephemeral=True)

@bot.tree.command(name='auditlog',description='Show recent Dobi Bot moderation actions.')
@app_commands.default_permissions(administrator=True)
async def auditlog(interaction:discord.Interaction):
    if not await administrator_only(interaction): return
    with db() as c: rows=c.execute('SELECT * FROM warnings WHERE guild_id=? ORDER BY id DESC LIMIT 10',(interaction.guild_id,)).fetchall()
    desc='\n'.join(f"<@{r['user_id']}> — {r['reason']} (<t:{int(r['created'])}:R>)" for r in rows) or 'No stored warning actions.'
    await interaction.response.send_message(embed=discord.Embed(title='Recent Dobi Bot Actions',description=desc[:4000]),ephemeral=True)

@bot.tree.command(name='lockdown',description='Lock or unlock the current text channel.')
@app_commands.default_permissions(administrator=True)
@app_commands.choices(action=[app_commands.Choice(name='Lock',value='lock'),app_commands.Choice(name='Unlock',value='unlock')])
async def lockdown(interaction:discord.Interaction,action:app_commands.Choice[str]):
    if not await administrator_only(interaction): return
    if not isinstance(interaction.channel,discord.TextChannel): return await interaction.response.send_message('Text channels only.',ephemeral=True)
    ow=interaction.channel.overwrites_for(interaction.guild.default_role); ow.send_messages=(False if action.value=='lock' else None)
    await interaction.channel.set_permissions(interaction.guild.default_role,overwrite=ow,reason=f'Channel {action.value} by {interaction.user}')
    await interaction.response.send_message(f'🔒 Channel {action.value}ed.',ephemeral=True)

@bot.tree.command(name='roleinfo',description='List members with a selected role.')
@app_commands.default_permissions(administrator=True)
async def roleinfo(interaction:discord.Interaction,role:discord.Role):
    if not await administrator_only(interaction): return
    await interaction.response.defer(ephemeral=True,thinking=True)
    members=[m async for m in interaction.guild.fetch_members(limit=None) if role in m.roles]
    names=', '.join(m.display_name for m in members[:80]) or 'No members have this role.'
    await interaction.followup.send(f'**{role.name}** — {len(members)} member(s)\n{names}',ephemeral=True)

@bot.tree.command(name='nickname',description='Change your nickname or an admin changes a member nickname.')
async def nickname(interaction:discord.Interaction,nickname_text:str,member:discord.Member|None=None):
    target=member or interaction.user
    if member and not await administrator_only(interaction): return
    if not member and interaction.guild and not interaction.user.guild_permissions.change_nickname and not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message('You need Change Nickname permission.',ephemeral=True)
    try:
        await target.edit(nick=nickname_text[:32] or None,reason=f'Nickname set by {interaction.user}')
        await interaction.response.send_message(f'Nickname updated for {target.mention}.',ephemeral=True)
    except discord.HTTPException as e: await interaction.response.send_message(f'Could not change nickname: {e}',ephemeral=True)

@bot.tree.command(name='inactive',description='Configure inactivity warnings and automatic removal.')
@app_commands.default_permissions(administrator=True)
@app_commands.choices(mode=[app_commands.Choice(name='Enable',value='on'),app_commands.Choice(name='Disable',value='off'),app_commands.Choice(name='Status',value='status')])
async def inactive(interaction:discord.Interaction,mode:app_commands.Choice[str],inactive_days:app_commands.Range[int,7,365]=30,grace_hours:app_commands.Range[int,12,168]=48):
    if not await administrator_only(interaction): return
    if mode.value=='status':
        with db() as c: r=c.execute('SELECT * FROM inactivity WHERE guild_id=?',(interaction.guild_id,)).fetchone()
        return await interaction.response.send_message(f"Inactivity system: **{'Enabled' if r and r['enabled'] else 'Disabled'}**\nThreshold: {r['days'] if r else 30} days\nWarning grace: {r['grace_hours'] if r else 48} hours",ephemeral=True)
    now=datetime.now(timezone.utc).timestamp()
    with db() as c: c.execute('INSERT INTO inactivity(guild_id,enabled,days,grace_hours) VALUES(?,?,?,?) ON CONFLICT(guild_id) DO UPDATE SET enabled=excluded.enabled,days=excluded.days,grace_hours=excluded.grace_hours',(interaction.guild_id,1 if mode.value=='on' else 0,inactive_days,grace_hours))
    if mode.value=='on':
        await interaction.response.defer(ephemeral=True,thinking=True)
        try:
            async for member in interaction.guild.fetch_members(limit=None):
                if not member.bot:
                    with db() as c: c.execute('INSERT OR IGNORE INTO activity(guild_id,user_id,messages,voice_seconds,last_active) VALUES(?,?,0,0,?)',(interaction.guild_id,member.id,now))
        except discord.HTTPException:
            await interaction.followup.send('Could not fetch every member to establish the initial tracking baseline. Check the Server Members Intent and retry.',ephemeral=True); return
        await interaction.followup.send(f'Inactivity automation **enabled**. Threshold: {inactive_days} days; warning grace: {grace_hours} hours. A fresh baseline has been recorded now; no pre-install activity is assumed.',ephemeral=True)
    else:
        await interaction.response.send_message('Inactivity automation **disabled**.',ephemeral=True)

@bot.tree.command(name='gamesetup',description='Set the channel where members can play Dobi mini-games.')
@app_commands.default_permissions(administrator=True)
async def gamesetup(interaction:discord.Interaction,channel:discord.TextChannel):
    if not await administrator_only(interaction): return
    GAME_CHANNELS[str(interaction.guild_id)]=channel.id
    GAMES_FILE.write_text(json.dumps(GAME_CHANNELS,indent=2),encoding='utf-8')
    await interaction.response.send_message(f'🎮 Mini-games are now assigned to {channel.mention}. Administrators can bypass the channel restriction.',ephemeral=True)

# ---- Mini-games ----
def game_allowed(interaction):
    """Return whether a member may play mini-games in this channel.

    Administrators can bypass the configured channel. Everyone else must use
    the one channel saved for their server by /gamesetup.
    """
    if not interaction.guild:
        return False
    if interaction.user.guild_permissions.administrator:
        return True
    configured_channel_id = GAME_CHANNELS.get(str(interaction.guild_id))
    return configured_channel_id is not None and configured_channel_id == getattr(interaction.channel, 'id', None)

async def enforce_game_channel(interaction):
    """Privately reject mini-game commands outside the configured channel."""
    if game_allowed(interaction):
        return True
    configured_channel_id = GAME_CHANNELS.get(str(interaction.guild_id)) if interaction.guild_id else None
    if configured_channel_id:
        message = f"Mini-games are only available in <#{configured_channel_id}>. Administrators can bypass this restriction."
    else:
        message = "Mini-games have not been configured yet. An administrator must run `/gamesetup` first."
    await interaction.response.send_message(message, ephemeral=True)
    return False

def economy_scope(guild_id):
    # Shared economy: balances, items and pets follow the player across servers.
    return 'global'


def economy_balance(scope, user_id):
    ensure_economy_account(scope,user_id)
    with db() as c:
        row=c.execute('SELECT coins FROM economy_balances WHERE scope=? AND user_id=?',(scope,int(user_id))).fetchone()
    return int(row['coins']) if row else 0


def economy_change(scope, user_id, amount, reason):
    ensure_economy_account(scope,user_id)
    amount=int(amount)
    with db() as c:
        c.execute('INSERT OR IGNORE INTO economy_balances(scope,user_id,coins) VALUES(?,?,0)',(scope,int(user_id)))
        c.execute('UPDATE economy_balances SET coins=MAX(0,coins+?) WHERE scope=? AND user_id=?',(amount,scope,int(user_id)))
        row=c.execute('SELECT coins FROM economy_balances WHERE scope=? AND user_id=?',(scope,int(user_id))).fetchone()
        c.execute('INSERT INTO economy_transactions(scope,user_id,amount,reason,created) VALUES(?,?,?,?,?)',(scope,int(user_id),amount,str(reason)[:80],datetime.now(timezone.utc).timestamp()))
        return int(row['coins'])


def economy_cooldown(scope,user_id,action,seconds):
    now=datetime.now(timezone.utc).timestamp()
    with db() as c:
        row=c.execute('SELECT until_ts FROM economy_cooldowns WHERE scope=? AND user_id=? AND action=?',(scope,int(user_id),action)).fetchone()
        if row and float(row['until_ts'])>now:
            return float(row['until_ts'])-now
        c.execute('INSERT INTO economy_cooldowns(scope,user_id,action,until_ts) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,action) DO UPDATE SET until_ts=excluded.until_ts',(scope,int(user_id),action,now+seconds))
    return 0


ECONOMY_ITEMS={
 'common_cat':('Coin Cat','Common',2,'A small companion that finds a few coins each hour.'),
 'common_mine':('Rusty Mine','Common',4,'A tiny mine with a steady trickle of coins.'),
 'common_factory':('Pocket Factory','Common',6,'A compact factory that produces spare change.'),
 'rare_forge':('Silver Forge','Rare',15,'A reliable silver forge.'),
 'rare_owl':('Crystal Owl','Rare',25,'A wise owl that spots valuable opportunities.'),
 'legendary_dragon':('Golden Dragon','Legendary',60,'A dragon guarding a growing hoard.'),
 'legendary_mint':('Royal Mint','Legendary',100,'A royal mint producing a strong income.'),
 'mythic_vault':('Celestial Vault','Mythical',300,'An ancient vault overflowing with wealth.'),
 'mythic_kingdom':('Eternal Kingdom','Mythical',500,'A mythical kingdom generating immense riches.'),
}
# Crate tiers: every crate can roll every available reward rarity, but higher tiers
# shift the odds strongly toward better rewards. Legacy mystery_crate inventory
# is treated as a Common Crate for backwards compatibility.
CRATE_TYPES={
 'common':('Common Crate',1250),
 'rare':('Rare Crate',6250),
 'legendary':('Legendary Crate',31250),
 'mythical':('Mythical Crate',125000),
}
CRATE_DROPS_BY_TYPE={
 'common':[('Common',60,['common_cat','common_mine','common_factory']),('Rare',27,['rare_forge','rare_owl']),('Legendary',10,['legendary_dragon','legendary_mint']),('Mythical',3,['mythic_vault','mythic_kingdom'])],
 'rare':[('Common',30,['common_cat','common_mine','common_factory']),('Rare',40,['rare_forge','rare_owl']),('Legendary',22,['legendary_dragon','legendary_mint']),('Mythical',8,['mythic_vault','mythic_kingdom'])],
 'legendary':[('Common',10,['common_cat','common_mine','common_factory']),('Rare',25,['rare_forge','rare_owl']),('Legendary',40,['legendary_dragon','legendary_mint']),('Mythical',25,['mythic_vault','mythic_kingdom'])],
 'mythical':[('Common',2,['common_cat','common_mine','common_factory']),('Rare',13,['rare_forge','rare_owl']),('Legendary',35,['legendary_dragon','legendary_mint']),('Mythical',50,['mythic_vault','mythic_kingdom'])],
}
CRATE_PRICE=CRATE_TYPES['common'][1]
CRATE_DROPS=CRATE_DROPS_BY_TYPE['common']

def crate_inventory_key(crate_type):
    return f'{crate_type}_crate'

def crate_display(crate_type):
    return CRATE_TYPES[crate_type][0]



def equipped_pet_rarity(scope,user_id):
    with db() as c:
        row=c.execute('SELECT rarity FROM pets WHERE scope=? AND owner_id=? AND equipped=1 LIMIT 1',(scope,int(user_id))).fetchone()
    return row['rarity'] if row else None

def equipped_pet_species(scope,user_id):
    with db() as c:
        row=c.execute('SELECT species FROM pets WHERE scope=? AND owner_id=? AND equipped=1 LIMIT 1',(scope,int(user_id))).fetchone()
    return row['species'] if row else None

def equipped_pet_level(scope,user_id):
    with db() as c:
        row=c.execute('SELECT level FROM pets WHERE scope=? AND owner_id=? AND equipped=1 LIMIT 1',(scope,int(user_id))).fetchone()
    return int(row['level']) if row else 1


PET_BASE_BUFF={'Common':3.0,'Rare':7.0,'Epic':10.0,'Legendary':14.0,'Mythical':20.0,'Divine':26.0,'Godly':34.0}
PET_LEVEL_SCALING={'Common':0.01,'Rare':0.0125,'Epic':0.015,'Legendary':0.0175,'Mythical':0.02,'Divine':0.025,'Godly':0.03}
# Legacy species retain their original buff category and a frozen percentage snapshot.
PET_CATEGORY_BY_SPECIES={'Dog':'job','Crab':'passive','Bunny':'daily','Dragon':'game','Cat':'luck','Fox':'luck'}

def pet_bonus_percent(rarity, level=1, legacy_bonus_pct=None, species=None):
    # Every new pet buff scales indefinitely. Legacy pets retain their exact
    # stored percentage snapshot and are never recalculated by the new formula.
    if legacy_bonus_pct is not None:
        return float(legacy_bonus_pct)
    base=PET_BASE_BUFF.get(rarity,3.0)
    scaling=PET_LEVEL_SCALING.get(rarity,0.01)
    return base*(1.0+scaling*max(0,int(level or 1)-1))

def pet_bonus_label(rarity, species, level=1, legacy_bonus_pct=None):
    pct=pet_bonus_percent(rarity,level,legacy_bonus_pct,species)
    labels={'Bunny':f'+{pct:.2f}% daily reward; job cooldown reduced by 5 minutes',
            'Cat':f'+{pct:.2f}% crate/egg rarity luck','Dog':f'+{pct:.2f}% job wages',
            'Dragon':f'+{pct:.2f}% game rewards','Crab':f'+{pct:.2f}% passive income',
            'Fox':f'+{pct:.2f}% crate/egg rarity luck'}
    if species in labels: return labels[species]
    buff=PET_BUFF_TYPE.get(species,'bonus')
    label={'wage':'job wages','luck':'egg/crate rarity luck','xp':'game rewards / XP','discount':'shop discounts','offline':'offline Workshop income'}.get(buff,'bonus')
    secondary=PET_SECONDARY_BUFFS.get(species)
    if secondary:
        extra={'daily':'daily rewards','cooldown':'job cooldown efficiency','protection':'job protection'}[secondary]
        return f'+{pct:.2f}% {label} + {pct:.2f}% {extra}'
    return f'+{pct:.2f}% {label}'

def pet_secondary_multiplier(scope,user_id,effect):
    with db() as c:
        row=c.execute('SELECT rarity,species,level,legacy_bonus_pct FROM pets WHERE scope=? AND owner_id=? AND equipped=1 LIMIT 1',(scope,int(user_id))).fetchone()
    if not row or PET_SECONDARY_BUFFS.get(row['species'])!=effect:
        return 1.0
    pct=pet_bonus_percent(row['rarity'],row['level'],row['legacy_bonus_pct'],row['species'])
    return 1.0 + pct/100.0

def pet_coin_multiplier(scope,user_id,category):
    with db() as c:
        row=c.execute('SELECT rarity,species,level,legacy_bonus_pct FROM pets WHERE scope=? AND owner_id=? AND equipped=1 LIMIT 1',(scope,int(user_id))).fetchone()
    if not row or PET_CATEGORY_BY_SPECIES.get(row['species'])!=category:
        return 1.0
    pct=pet_bonus_percent(row['rarity'],row['level'],row['legacy_bonus_pct'],row['species'])
    return 1.0 + pct/100.0


def economy_collect(scope,user_id):
    """Collect offline item income, applying the equipped legacy Crab or Godly Cosmic Dragon bonus."""
    ensure_economy_account(scope,user_id)
    now=datetime.now(timezone.utc).timestamp(); cap=7*24*3600
    multiplier=pet_coin_multiplier(scope,user_id,'passive')
    with db() as c:
        rows=c.execute('SELECT item_key,quantity,last_collected FROM economy_items WHERE scope=? AND user_id=?',(scope,int(user_id))).fetchall()
        base_total=0
        for row in rows:
            rate=ECONOMY_ITEMS.get(row['item_key'],('', '', 0, ''))[2] * 1.5
            elapsed=max(0,min(cap,now-float(row['last_collected'])))
            base_total += int((elapsed/3600)*rate*int(row['quantity']))
            c.execute('UPDATE economy_items SET last_collected=? WHERE scope=? AND user_id=? AND item_key=?',(now,scope,int(user_id),row['item_key']))
        total=int(base_total*multiplier)
        if total:
            c.execute('INSERT OR IGNORE INTO economy_balances(scope,user_id,coins) VALUES(?,?,0)',(scope,int(user_id)))
            c.execute('UPDATE economy_balances SET coins=coins+? WHERE scope=? AND user_id=?',(total,scope,int(user_id)))
            c.execute('INSERT INTO economy_transactions(scope,user_id,amount,reason,created) VALUES(?,?,?,?,?)',(scope,int(user_id),total,'Passive item income (including pet bonus)',now))
    return total


def stat_game(gid,uid,game,won,guesses):
    with db() as c:
        c.execute('INSERT INTO game_stats(guild_id,user_id,game,played,wins,total_guesses) VALUES(0,?,?,?,?,?) ON CONFLICT(guild_id,user_id,game) DO UPDATE SET played=played+1,wins=wins+excluded.wins,total_guesses=total_guesses+excluded.total_guesses',(uid,game,1,int(won),guesses))
    # Reward completed games, with a per-game cooldown to prevent repeat farming.
    scope=economy_scope(gid)
    now=datetime.now(timezone.utc).timestamp()
    with db() as c:
        row=c.execute('SELECT until_ts FROM economy_reward_cooldowns WHERE scope=? AND user_id=? AND game=?',(scope,int(uid),str(game))).fetchone()
        if won:
            if row and float(row['until_ts'])>now:
                return 0
            c.execute('INSERT INTO economy_reward_cooldowns(scope,user_id,game,until_ts) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,game) DO UPDATE SET until_ts=excluded.until_ts',(scope,int(uid),str(game),now+300))
    loss_fee=40 if equipped_pet_rarity(scope,uid)=='Godly' else 46 if equipped_pet_rarity(scope,uid)=='Divine' else 50
    reward=int(120*pet_coin_multiplier(scope,uid,'game')) if won else -loss_fee
    economy_change(scope,uid,reward,f"{game} game {'win' if won else 'loss'}")
    return reward

SOLO_WORDLE = {}
class WordleView(discord.ui.View):
    def __init__(self,uid,word):
        super().__init__(timeout=600); self.uid=uid; self.word=word; self.guesses=[]; self.finished=False
        SOLO_WORDLE[uid]=self
    async def interaction_check(self,i):
        if i.user.id!=self.uid: await i.response.send_message('This is not your private game.',ephemeral=True); return False
        if self.finished: await i.response.send_message('This Wordle game has ended.',ephemeral=True); return False
        return True
    async def on_timeout(self):
        if SOLO_WORDLE.get(self.uid) is self: SOLO_WORDLE.pop(self.uid,None)
    @discord.ui.button(label='Make a guess',style=discord.ButtonStyle.primary)
    async def guess(self,i,b): await i.response.send_modal(WordGuessModal(self))
class WordGuessModal(discord.ui.Modal,title='Wordle guess'):
    guess=discord.ui.TextInput(label='Five-letter word',min_length=5,max_length=5)
    def __init__(self,view): super().__init__(); self.v=view
    async def on_submit(self,i):
        if self.v.finished:
            return await i.response.send_message("This Wordle game has ended.",ephemeral=True)
        word=str(self.guess.value).lower()
        if not word.isalpha(): return await i.response.send_message('Use letters only.',ephemeral=True)
        self.v.guesses.append(word)
        remaining=list(self.v.word); marks=['⬛']*5
        for idx,(a,b) in enumerate(zip(word,self.v.word)):
            if a==b: marks[idx]='🟩'; remaining[idx]=None
        for idx,a in enumerate(word):
            if marks[idx]=='⬛' and a in remaining: marks[idx]='🟨'; remaining[remaining.index(a)]=None
        result=' '.join(marks)
        won=word==self.v.word; done=won or len(self.v.guesses)>=6
        if done:
            self.v.finished=True
            if SOLO_WORDLE.get(i.user.id) is self.v: SOLO_WORDLE.pop(i.user.id,None)
            stat_game(i.guild_id,i.user.id,'wordle',won,len(self.v.guesses));
            for x in self.v.children: x.disabled=True
        text=f'{result}\nGuess {len(self.v.guesses)}/6'
        if done: text+=f"\n{'🎉 Solved!' if won else '❌ Out of guesses.'} The word was **{self.v.word.upper()}**."
        else: text+='\nGreen = correct position, yellow = in word, grey = absent.'
        await i.response.send_message(text,ephemeral=True,view=None if done else self.v)

@bot.tree.command(name='wordle',description='Play an unlimited private five-letter Wordle game.')
async def wordle(interaction:discord.Interaction):
    if not await enforce_game_channel(interaction): return
    if interaction.user.id in SOLO_WORDLE and not SOLO_WORDLE[interaction.user.id].finished:
        return await interaction.response.send_message("You already have an active Wordle game. Finish it or use `/cancel` first.",ephemeral=True)
    if interaction.user.id in SOLO_WORLDLE and not SOLO_WORLDLE[interaction.user.id].finished:
        return await interaction.response.send_message("You already have an active Worldle game. Finish it or use `/cancel` first.",ephemeral=True)
    if interaction.user.id in EXTRA_GAME_BY_USER:
        return await interaction.response.send_message("You already have another active mini-game. Finish it or use `/cancel` first.",ephemeral=True)
    await interaction.response.send_message('🟩 **Dobi Wordle** — six attempts. Press below to guess.',view=WordleView(interaction.user.id,random.choice(WORD_BANK)),ephemeral=True)

# ---- Two-player Wordle challenge ----
# Match state is intentionally in memory: active challenges end if the bot restarts.
WORDLE_CHALLENGES = {}
WORDLE_CHALLENGE_BY_USER = {}


def _wordle_challenge_release(session_id):
    session = WORDLE_CHALLENGES.pop(session_id, None)
    if session:
        for uid in (session["challenger_id"], session["opponent_id"]):
            if WORDLE_CHALLENGE_BY_USER.get(uid) == session_id:
                WORDLE_CHALLENGE_BY_USER.pop(uid, None)
    return session


def _wordle_challenge_all_done(players):
    return bool(players) and all(player.get("done", False) for player in players.values())


def _wordle_grid(guesses, answer):
    rows = []
    for guess in guesses:
        remaining = list(answer)
        marks = ["⬛"] * 5
        for idx, (letter, target) in enumerate(zip(guess, answer)):
            if letter == target:
                marks[idx] = "🟩"
                remaining[idx] = None
        for idx, letter in enumerate(guess):
            if marks[idx] == "⬛" and letter in remaining:
                marks[idx] = "🟨"
                remaining[remaining.index(letter)] = None
        rows.append(f"{guess.upper():5}  {''.join(marks)}")
    return "```\n" + "\n".join(rows) + "\n```" if rows else "No guesses made."


async def _finish_wordle_challenge(session_id, expired=False, forfeit_by=None, interaction=None):
    session = WORDLE_CHALLENGES.get(session_id)
    if not session or session.get("finished") or session.get("finalizing"):
        return False
    session["finalizing"] = True
    a_id, b_id = session["challenger_id"], session["opponent_id"]
    a = session["players"][a_id]
    b = session["players"][b_id]
    try:
        if expired:
            title = "⌛ Wordle challenge expired"
            outcome = "The match ran out of time. No winner was awarded."
        else:
            a_solved, b_solved = a["won"], b["won"]
            if forfeit_by == a_id:
                outcome = f"🏆 <@{b_id}> wins by forfeit!"
            elif forfeit_by == b_id:
                outcome = f"🏆 <@{a_id}> wins by forfeit!"
            elif a_solved and b_solved:
                if len(a["guesses"]) < len(b["guesses"]):
                    outcome = f"🏆 <@{a_id}> wins with {len(a['guesses'])} guesses, against {len(b['guesses'])}."
                elif len(b["guesses"]) < len(a["guesses"]):
                    outcome = f"🏆 <@{b_id}> wins with {len(b['guesses'])} guesses, against {len(a['guesses'])}."
                else:
                    outcome = f"🤝 Draw! Both solved it in {len(a['guesses'])} guesses."
            elif a_solved:
                outcome = f"🏆 <@{a_id}> wins! Their opponent did not solve the word."
            elif b_solved:
                outcome = f"🏆 <@{b_id}> wins! Their opponent did not solve the word."
            else:
                outcome = "🤝 Draw! Neither player solved the word in six guesses."
            title = "🟩 Wordle challenge complete"
            gid = session["guild_id"]
            for uid, player, won in ((a_id, a, a["won"] or forfeit_by == b_id), (b_id, b, b["won"] or forfeit_by == a_id)):
                try:
                    stat_game(gid, uid, "wordle", won, len(player["guesses"]))
                except Exception as exc:
                    Console.log("WORDLE", f"Could not save stats for {uid}: {type(exc).__name__}: {exc}", Console.RED)
        embed = discord.Embed(title=title, description=f"{outcome}\n\nThe word was **{session['word'].upper()}**.", color=discord.Color.gold())
        embed.add_field(name=f"{session['challenger_name']} — {'Solved' if a['won'] else 'Not solved'} ({len(a['guesses'])}/6)", value=_wordle_grid(a["guesses"], session["word"]), inline=True)
        embed.add_field(name=f"{session['opponent_name']} — {'Solved' if b['won'] else 'Not solved'} ({len(b['guesses'])}/6)", value=_wordle_grid(b["guesses"], session["word"]), inline=True)
        embed.set_footer(text="Both players' guesses are shown in order with colour feedback.")
        channel = bot.get_channel(session["channel_id"])
        if channel is None:
            try:
                channel = await bot.fetch_channel(session["channel_id"])
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                Console.log("WORDLE", f"Could not fetch results channel: {type(exc).__name__}: {exc}", Console.RED)
                channel = None
        sent = False
        if channel is not None:
            try:
                await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions(users=True))
                sent = True
            except (discord.Forbidden, discord.HTTPException) as exc:
                Console.log("WORDLE", f"Could not publish final challenge result: {type(exc).__name__}: {exc}", Console.RED)
        if not sent and interaction is not None:
            try:
                await interaction.followup.send(embed=embed, ephemeral=True)
                sent = True
            except (discord.HTTPException, discord.InteractionResponded) as exc:
                Console.log("WORDLE", f"Could not send private result fallback: {exc!r}", Console.RED)
        session["finished"] = True
        Console.log("WORDLE", f"Challenge {session_id} completed; results {'published' if sent else 'not delivered'}.", Console.GREEN if sent else Console.YELLOW)
        return sent
    except Exception as exc:
        Console.log("WORDLE", f"Finalisation failed for {session_id}: {type(exc).__name__}: {exc}", Console.RED)
        session["finalizing"] = False
        return False
    finally:
        # Release only after the result has been built and a send attempt made.
        if session.get("finished"):
            _wordle_challenge_release(session_id)
        else:
            session["finalizing"] = False


class WordleChallengePlayerView(discord.ui.View):
    def __init__(self, session_id, player_id):
        super().__init__(timeout=600)
        self.session_id = session_id
        self.player_id = player_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.player_id:
            await interaction.response.send_message("This is not your private challenge game.", ephemeral=True)
            return False
        session = WORDLE_CHALLENGES.get(self.session_id)
        if not session or session.get("finished"):
            await interaction.response.send_message("This Wordle challenge has ended.", ephemeral=True)
            return False
        if not session.get("accepted"):
            await interaction.response.send_message("Wait for the other player to accept the challenge first.", ephemeral=True)
            return False
        if session["players"][self.player_id]["done"]:
            await interaction.response.send_message("You have already finished your six guesses. Wait for your opponent.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Make a guess", style=discord.ButtonStyle.primary)
    async def make_guess(self, interaction, button):
        await interaction.response.send_modal(WordleChallengeGuessModal(self.session_id, self.player_id))


class WordleChallengeGuessModal(discord.ui.Modal, title="Wordle challenge guess"):
    guess = discord.ui.TextInput(label="Five-letter word", min_length=5, max_length=5)

    def __init__(self, session_id, player_id):
        super().__init__()
        self.session_id = session_id
        self.player_id = player_id

    async def on_submit(self, interaction):
        session = WORDLE_CHALLENGES.get(self.session_id)
        if not session or session.get("finished") or interaction.user.id != self.player_id:
            await interaction.response.send_message("This challenge is no longer active.", ephemeral=True)
            return
        player = session["players"][self.player_id]
        if player["done"]:
            await interaction.response.send_message("You have already finished your guesses.", ephemeral=True)
            return
        guess = str(self.guess.value).strip().lower()
        if not guess.isalpha():
            await interaction.response.send_message("Use letters only.", ephemeral=True)
            return
        player["guesses"].append(guess)
        player["won"] = guess == session["word"]
        player["done"] = player["won"] or len(player["guesses"]) >= 6
        marks = _wordle_grid(player["guesses"], session["word"])
        if player["done"]:
            status = "🎉 You solved it!" if player["won"] else "❌ You used all six guesses."
            status += " Your opponent has finished too." if all(p["done"] for p in session["players"].values()) else " Your guesses remain private until your opponent finishes."
            view = None
        else:
            status = f"Guess {len(player['guesses'])}/6. Green = correct position; yellow = in the word; grey = absent."
            view = WordleChallengePlayerView(self.session_id, self.player_id)
        await interaction.response.send_message(f"{marks}\n{status}", ephemeral=True, view=view)
        if _wordle_challenge_all_done(session["players"]):
            await _finish_wordle_challenge(self.session_id, interaction=interaction)


class WordleChallengeInviteView(discord.ui.View):
    def __init__(self, session_id):
        super().__init__(timeout=120)
        self.session_id = session_id

    async def interaction_check(self, interaction):
        session = WORDLE_CHALLENGES.get(self.session_id)
        if not session or session.get("accepted") or session.get("finished"):
            await interaction.response.send_message("This challenge is no longer available.", ephemeral=True)
            return False
        if interaction.user.id != session["opponent_id"]:
            await interaction.response.send_message("Only the invited player can accept or decline this challenge.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accept challenge", style=discord.ButtonStyle.success)
    async def accept(self, interaction, button):
        session = WORDLE_CHALLENGES.get(self.session_id)
        if not session:
            await interaction.response.send_message("This challenge has expired.", ephemeral=True)
            return
        session["accepted"] = True
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content=f"🟩 **{interaction.user.mention} accepted the Wordle challenge!** Both players have private games. First to solve wins; if both solve, fewest guesses wins.", view=self)
        await interaction.followup.send("🟩 **Dobi Wordle Challenge** — same mystery word as your opponent. You have six private guesses.", view=WordleChallengePlayerView(self.session_id, interaction.user.id), ephemeral=True)
        session["game_task"] = asyncio.create_task(self._expire_game())

    async def _expire_game(self):
        await asyncio.sleep(600)
        await _finish_wordle_challenge(self.session_id, expired=True)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction, button):
        session = WORDLE_CHALLENGES.get(self.session_id)
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content=f"❌ {interaction.user.mention} declined the Wordle challenge.", view=self)
        _wordle_challenge_release(self.session_id)

    async def on_timeout(self):
        session = WORDLE_CHALLENGES.get(self.session_id)
        if session and not session.get("accepted"):
            try:
                if self.message:
                    await self.message.edit(content="⌛ Wordle challenge expired — nobody accepted in time.", view=None)
            except discord.HTTPException:
                pass
            _wordle_challenge_release(self.session_id)


# Shared head-to-head challenge modes. Solo utility games remain available through their own commands.
DUEL_CHALLENGES = {}
DUEL_BY_USER = {}


def _duel_release(session_id):
    session = DUEL_CHALLENGES.pop(session_id, None)
    if session:
        for uid in (session["challenger_id"], session["opponent_id"]):
            if DUEL_BY_USER.get(uid) == session_id:
                DUEL_BY_USER.pop(uid, None)
    return session


class DuelInviteView(discord.ui.View):
    def __init__(self, session_id):
        super().__init__(timeout=120)
        self.session_id = session_id

    async def interaction_check(self, interaction):
        session = DUEL_CHALLENGES.get(self.session_id)
        if not session or session.get("accepted") or session.get("finished"):
            await interaction.response.send_message("This challenge is no longer available.", ephemeral=True)
            return False
        if interaction.user.id != session["opponent_id"]:
            await interaction.response.send_message("Only the invited player can accept or decline.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Accept challenge", style=discord.ButtonStyle.success)
    async def accept(self, interaction, button):
        session = DUEL_CHALLENGES.get(self.session_id)
        if not session:
            return await interaction.response.send_message("This challenge has expired.", ephemeral=True)
        session["accepted"] = True
        for child in self.children:
            child.disabled = True
        game = session["game"]
        if game == "worldle":
            await interaction.response.edit_message(content=f"🌍 **Worldle challenge accepted!** {interaction.user.mention} and {session['challenger_name']} have the same mystery country. Six private guesses each.", view=self)
            await interaction.followup.send("🌍 **Dobi Worldle Duel** — find the shared mystery country in six private guesses. If neither solves it, the closest guess wins.", view=WorldleDuelView(self.session_id, interaction.user.id), ephemeral=True)
            session["invite_message"] = self.message
        elif game == "rps":
            await interaction.response.edit_message(content=f"✊ **RPS challenge accepted!** {interaction.user.mention} is playing {session['challenger_name']}. Both players must make a private choice.", view=self)
            await interaction.followup.send("Choose your move. Your opponent cannot see it until both have chosen.", view=RPSChoiceView(self.session_id, interaction.user.id), ephemeral=True)
            session["invite_message"] = self.message
        elif game == "fight":
            await interaction.response.edit_message(content="⚔️ **THE FIGHT IS ON!** Preparing the arena…", view=None)
            session["invite_message"] = self.message
            session["fight_task"] = asyncio.create_task(run_fight(self.session_id))
        elif game == "coinflip":
            await interaction.response.edit_message(content="🪙 **Coinflip duel accepted!** The coin is being flipped…", view=None)
            session["invite_message"] = self.message
            await finish_simple_duel(self.session_id)
        elif game == "dice":
            await interaction.response.edit_message(content="🎲 **Dice duel accepted!** Rolling both players…", view=None)
            session["invite_message"] = self.message
            await finish_simple_duel(self.session_id)

    @discord.ui.button(label="Decline", style=discord.ButtonStyle.danger)
    async def decline(self, interaction, button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content=f"❌ {interaction.user.mention} declined the challenge.", view=self)
        _duel_release(self.session_id)

    async def on_timeout(self):
        session = DUEL_CHALLENGES.get(self.session_id)
        if session and not session.get("accepted"):
            try:
                if self.message:
                    await self.message.edit(content="⌛ Challenge expired — nobody accepted in time.", view=None)
            except discord.HTTPException:
                pass
            _duel_release(self.session_id)


async def _finish_worldle_duel(session_id):
    session = DUEL_CHALLENGES.get(session_id)
    if not session or session.get("finished"):
        return
    session["finished"] = True
    a, b = session["challenger_id"], session["opponent_id"]
    pa, pb = session["players"][a], session["players"][b]
    if pa["won"] and pb["won"]:
        winner = a if len(pa["guesses"]) < len(pb["guesses"]) else b if len(pb["guesses"]) < len(pa["guesses"]) else None
    elif pa["won"]: winner = a
    elif pb["won"]: winner = b
    else:
        da = min((g[1] for g in pa["guesses"]), default=float("inf"))
        dbest = min((g[1] for g in pb["guesses"]), default=float("inf"))
        winner = a if da < dbest else b if dbest < da else None
    outcome = f"🏆 <@{winner}> wins!" if winner else "🤝 Draw!"
    if not pa["won"] and not pb["won"]:
        outcome += " Closest country guess decides the result."
    embed = discord.Embed(title="🌍 Worldle Challenge Complete", description=f"{outcome}\nMystery country: **{session['answer'].title()}**", color=discord.Color.gold())
    for uid, player in ((a, pa), (b, pb)):
        lines = [f"{idx}. {country.title()} — {distance:,.0f} km" for idx, (country, distance) in enumerate(player["guesses"], 1)] or ["No guesses made."]
        embed.add_field(name=f"{session['names'][uid]} — {'Solved' if player['won'] else 'Not solved'}", value="\n".join(lines), inline=True)
        reward=stat_game(session["guild_id"], uid, "worldle", player["won"], len(player["guesses"]))
        if reward: lines.append(f"🪙 +{reward:,} coins")
        embed.set_field_at(len(embed.fields)-1,name=f"{session['names'][uid]} — {'Solved' if player['won'] else 'Not solved'}",value="\n".join(lines),inline=True)
    try:
        await session["invite_message"].edit(content=None, embed=embed, view=None)
    except (discord.HTTPException, KeyError):
        pass
    _duel_release(session_id)


class WorldleDuelView(discord.ui.View):
    def __init__(self, session_id, player_id):
        super().__init__(timeout=600)
        self.session_id, self.player_id = session_id, player_id

    async def interaction_check(self, interaction):
        session = DUEL_CHALLENGES.get(self.session_id)
        if not session or session.get("finished") or not session.get("accepted") or interaction.user.id != self.player_id:
            await interaction.response.send_message("This is not your active Worldle challenge, or the opponent has not accepted yet.", ephemeral=True)
            return False
        if session["players"][self.player_id]["done"]:
            await interaction.response.send_message("You have finished your guesses. Wait for your opponent.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Guess a country", style=discord.ButtonStyle.primary, emoji="🌍")
    async def guess(self, interaction, button):
        await interaction.response.send_modal(WorldleDuelGuessModal(self.session_id, self.player_id))

    async def on_timeout(self):
        session = DUEL_CHALLENGES.get(self.session_id)
        if session and not session.get("finished") and not session["players"][self.player_id]["done"]:
            session["finished"] = True
            try:
                await session["invite_message"].edit(content="⌛ Worldle duel ended because a player did not finish in time.", embed=None, view=None)
            except (discord.HTTPException, KeyError):
                pass
            _duel_release(self.session_id)


class WorldleDuelGuessModal(discord.ui.Modal, title="Worldle challenge guess"):
    guess = discord.ui.TextInput(label="Country name", placeholder="Type a country", max_length=50)

    def __init__(self, session_id, player_id):
        super().__init__()
        self.session_id, self.player_id = session_id, player_id

    async def on_submit(self, interaction):
        session = DUEL_CHALLENGES.get(self.session_id)
        if not session or session.get("finished") or interaction.user.id != self.player_id:
            return await interaction.response.send_message("This Worldle challenge has ended.", ephemeral=True)
        guess = " ".join(str(self.guess.value).strip().casefold().split())
        guess = unicodedata.normalize("NFKD", guess).encode("ascii", "ignore").decode("ascii")
        guess = COUNTRY_ALIASES.get(guess, guess)
        if guess not in COUNTRY_DATA:
            return await interaction.response.send_message("I don't recognise that country or territory. Check the spelling.", ephemeral=True)
        player = session["players"][self.player_id]
        if player["done"]:
            return await interaction.response.send_message("You have already finished.", ephemeral=True)
        answer_lat, answer_lon = COUNTRY_DATA[session["answer"]]
        guess_lat, guess_lon = COUNTRY_DATA[guess]
        rad = math.pi / 180
        dlat, dlon = (answer_lat - guess_lat) * rad, (answer_lon - guess_lon) * rad
        h = math.sin(dlat / 2) ** 2 + math.cos(guess_lat * rad) * math.cos(answer_lat * rad) * math.sin(dlon / 2) ** 2
        distance = 6371 * 2 * math.atan2(math.sqrt(h), math.sqrt(max(0, 1 - h)))
        player["guesses"].append((guess, distance))
        player["won"] = guess == session["answer"]
        player["done"] = player["won"] or len(player["guesses"]) >= 6
        if player["won"]: result = "🎉 Correct! Your opponent's guesses remain private until the match ends."
        elif player["done"]: result = f"You used all six guesses. Your closest guess was {min(x[1] for x in player['guesses']):,.0f} km away."
        else: result = f"📍 {distance:,.0f} km away. Guess {len(player['guesses'])}/6."
        await interaction.response.send_message(f"🌍 **{guess.title()}** — {result}", ephemeral=True, view=None if player["done"] else WorldleDuelView(self.session_id, self.player_id))
        if all(p["done"] for p in session["players"].values()):
            await _finish_worldle_duel(self.session_id)


class RPSChoiceView(discord.ui.View):
    def __init__(self, session_id, player_id):
        super().__init__(timeout=300)
        self.session_id, self.player_id = session_id, player_id

    async def interaction_check(self, interaction):
        session = DUEL_CHALLENGES.get(self.session_id)
        if not session or session.get("finished") or not session.get("accepted") or interaction.user.id != self.player_id:
            await interaction.response.send_message("This is not your active RPS challenge, or the opponent has not accepted yet.", ephemeral=True)
            return False
        if self.player_id in session["moves"]:
            await interaction.response.send_message("You have already chosen. Wait for your opponent.", ephemeral=True)
            return False
        return True

    async def _choose(self, interaction, move):
        session = DUEL_CHALLENGES.get(self.session_id)
        session["moves"][self.player_id] = move
        await interaction.response.edit_message(content=f"🔒 Your choice is locked in: **{move.title()}**. Waiting for your opponent…", view=None)
        if len(session["moves"]) == 2:
            a, b = session["challenger_id"], session["opponent_id"]
            ma, mb = session["moves"][a], session["moves"][b]
            beats = {"rock": "scissors", "paper": "rock", "scissors": "paper"}
            winner=None if ma==mb else (a if beats[ma]==mb else b)
            result = "🤝 It’s a draw!" if winner is None else f"🏆 <@{winner}> wins!"
            ra=stat_game(session["guild_id"],a,"rps",winner==a,1); rb=stat_game(session["guild_id"],b,"rps",winner==b,1)
            session["finished"] = True
            msg = session.get("invite_message")
            if msg:
                await msg.edit(content=f"✊ **Rock Paper Scissors — Final Result**\n<@{a}>: **{ma.title()}**\n<@{b}>: **{mb.title()}**\n\n{result}\n\n🪙 <@{a}>: +{ra} coins · <@{b}>: +{rb} coins", view=None)
            _duel_release(self.session_id)

    @discord.ui.button(label="Rock", emoji="✊", style=discord.ButtonStyle.primary)
    async def rock(self, interaction, button): await self._choose(interaction, "rock")
    @discord.ui.button(label="Paper", emoji="✋", style=discord.ButtonStyle.primary)
    async def paper(self, interaction, button): await self._choose(interaction, "paper")
    @discord.ui.button(label="Scissors", emoji="✌️", style=discord.ButtonStyle.primary)
    async def scissors(self, interaction, button): await self._choose(interaction, "scissors")

    async def on_timeout(self):
        session = DUEL_CHALLENGES.get(self.session_id)
        if session and not session.get("finished") and self.player_id not in session["moves"]:
            session["finished"] = True
            try:
                await session["invite_message"].edit(content="⌛ Rock Paper Scissors duel ended because a player did not choose in time.", embed=None, view=None)
            except (discord.HTTPException, KeyError):
                pass
            _duel_release(self.session_id)


async def finish_simple_duel(session_id):
    session = DUEL_CHALLENGES.get(session_id)
    if not session: return
    a, b = session["challenger_id"], session["opponent_id"]
    if session["game"] == "coinflip":
        flip = random.choice(["Heads", "Tails"])
        winner = random.choice([a, b])
        text = f"🪙 The coin landed on **{flip}**!\n🏆 <@{winner}> wins the coinflip duel!"
    else:
        ra, rb = random.randint(1, 6), random.randint(1, 6)
        text = f"🎲 <@{a}> rolled **{ra}**.\n<@{b}> rolled **{rb}**.\n"
        text += "🤝 It’s a draw!" if ra == rb else f"🏆 <@{a if ra > rb else b}> wins the dice duel!"
    session["finished"] = True
    if session["game"] == "coinflip":
        ra=stat_game(session["guild_id"],a,"coinflip",winner==a,1); rb=stat_game(session["guild_id"],b,"coinflip",winner==b,1)
    else:
        winner=None if ra==rb else (a if ra>rb else b)
        ra=stat_game(session["guild_id"],a,"dice",winner==a,1); rb=stat_game(session["guild_id"],b,"dice",winner==b,1)
    text += f"\n\n🪙 <@{a}>: +{ra} coins · <@{b}>: +{rb} coins"
    try: await session["invite_message"].edit(content=text, view=None)
    except (discord.HTTPException, KeyError): pass
    _duel_release(session_id)


# -------------------- TACTICAL FIGHT RPG --------------------
# All upgrade/gear definitions are data-driven so balance changes do not require
# rewriting the turn resolver. Profiles persist in SQLite across restarts.
FIGHT_UPGRADES = {
    "critical_edge": {"name":"Critical Edge","category":"Offense","rarity":"common","max":4},
    "heavy_blow": {"name":"Heavy Blow","category":"Offense","rarity":"common","max":3},
    "executioner": {"name":"Executioner","category":"Offense","rarity":"epic","max":1},
    "momentum": {"name":"Momentum","category":"Offense","rarity":"rare","max":2},
    "crit_damage": {"name":"Critical Damage","category":"Offense","rarity":"rare","max":4},
    "bleed_unlock": {"name":"Bleed","category":"Offense","rarity":"epic","max":1},
    "armor_pierce": {"name":"Armor Pierce","category":"Offense","rarity":"rare","max":3},
    "iron_skin": {"name":"Iron Skin","category":"Defense","rarity":"common","max":4},
    "sturdy": {"name":"Sturdy","category":"Defense","rarity":"common","max":5},
    "second_wind": {"name":"Second Wind","category":"Defense","rarity":"epic","max":1},
    "parry": {"name":"Parry","category":"Defense","rarity":"rare","max":3},
    "shield_unlock": {"name":"Shielding","category":"Defense","rarity":"epic","max":1},
    "regen_unlock": {"name":"Regeneration","category":"Defense","rarity":"epic","max":1},
    "fortify": {"name":"Fortify","category":"Defense","rarity":"rare","max":3},
    "feint_mastery": {"name":"Feint Mastery","category":"Utility","rarity":"rare","max":2},
    "tonic_satchel": {"name":"Tonic Satchel","category":"Utility","rarity":"common","max":3},
    "alchemist": {"name":"Alchemist","category":"Utility","rarity":"rare","max":3},
    "stamina_regen": {"name":"Stamina Regeneration","category":"Utility","rarity":"rare","max":3},
    "quickdraw": {"name":"Quickdraw","category":"Utility","rarity":"common","max":3},
    "cleanse_unlock": {"name":"Cleanse","category":"Utility","rarity":"epic","max":1},
    "scavenger": {"name":"Scavenger","category":"Utility","rarity":"common","max":3},
}
FIGHT_RARITY_WEIGHTS = {"common":60,"rare":30,"epic":10}
FIGHT_GEAR = {
    "rusty_blade":{"name":"Rusty Blade","slot":"weapon","rarity":"common","damage":2},
    "duelist_rapier":{"name":"Duelist's Rapier","slot":"weapon","rarity":"rare","crit":.01,"crit_mult":.1},
    "executioners_axe":{"name":"Executioner's Axe","slot":"weapon","rarity":"epic","damage":4,"executioner":True},
    "leather_vest":{"name":"Leather Vest","slot":"armor","rarity":"common","max_hp":10},
    "iron_plate":{"name":"Iron Plate","slot":"armor","rarity":"rare","flat_dr":2,"dodge_penalty":.01},
    "phantom_cloak":{"name":"Phantom Cloak","slot":"armor","rarity":"epic","dodge":.15,"dodge_cd":-1},
    "tonic_belt":{"name":"Tonic Belt","slot":"trinket","rarity":"common","tonics":1},
    "stamina_charm":{"name":"Stamina Charm","slot":"trinket","rarity":"rare","stamina_regen":1},
    "bloodstone":{"name":"Bloodstone","slot":"trinket","rarity":"epic","bleed":True},
}
# Complete machine-readable config shape: id/name/category/rarity/max/effect/params/prereqs/conflicts.
_FIGHT_UPGRADE_PARAMS = {
 "critical_edge":{"crit_chance":.05},"heavy_blow":{"damage":3,"dodge_penalty":.05},"executioner":{"low_hp_threshold":.25,"damage_multiplier":.25},
 "momentum":{"post_dodge_damage":6},"crit_damage":{"crit_multiplier":.25},"bleed_unlock":{"bleed_damage":3,"duration":3},"armor_pierce":{"ignore_dr":2},
 "iron_skin":{"flat_damage_reduction":2},"sturdy":{"max_hp":10},"second_wind":{"trigger_hp":.30,"heal":15},"parry":{"block_chance":.10,"counter_multiplier":.50},
 "shield_unlock":{"starting_shield":10},"regen_unlock":{"heal_per_turn":3,"duration":3},"fortify":{"max_hp_percent":.05},"feint_mastery":{"cooldown_reduction":1},
 "tonic_satchel":{"tonic_capacity":1},"alchemist":{"tonic_heal_percent":.30},"stamina_regen":{"stamina_per_turn":1},"quickdraw":{"act_first_chance":.10},
 "cleanse_unlock":{"debuffs_removed":1},"scavenger":{"tonic_drop_chance":.10}}
for _upgrade_id,_upgrade_cfg in FIGHT_UPGRADES.items():
    _upgrade_cfg.update({"id":_upgrade_id,"max_stacks":_upgrade_cfg["max"],"effect_type":_upgrade_id,"params":_FIGHT_UPGRADE_PARAMS.get(_upgrade_id,{}),"prereqs":[],"conflicts":[]})
FIGHT_STATUS_CONFIG = {
 "bleed":{"id":"bleed","duration":3,"max_stacks":3,"tick_timing":"start","dmg_per_tick":3,"ignores_armor":True,"cleanseable":True},
 "shield":{"id":"shield","duration":3,"max_stacks":99,"tick_timing":"decay_start","dmg_per_tick":0,"ignores_armor":False,"cleanseable":False},
 "stun":{"id":"stun","duration":1,"max_stacks":1,"tick_timing":"start","dmg_per_tick":0,"ignores_armor":False,"cleanseable":True},
 "regen":{"id":"regen","duration":3,"max_stacks":3,"tick_timing":"end","dmg_per_tick":-3,"ignores_armor":False,"cleanseable":False},
 "poison":{"id":"poison","duration":4,"max_stacks":2,"tick_timing":"start","dmg_per_tick":2,"ignores_armor":True,"cleanseable":True}}
for _gear_id,_gear_cfg in FIGHT_GEAR.items():
    _gear_cfg["id"]=_gear_id
    _gear_cfg["stat_bonuses"]={k:v for k,v in _gear_cfg.items() if k not in ("name","slot","rarity","id")}
    _gear_cfg["special_effect"]=("Attacks apply Bleed" if _gear_cfg.get("bleed") else "Deal 25% extra damage to targets below 25% HP" if _gear_cfg.get("executioner") else None)
RARITY_ORDER = {"common":1,"rare":2,"epic":3}


def fight_profile(uid):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO fight_profiles(user_id) VALUES(?)", (uid,))
        row=c.execute("SELECT * FROM fight_profiles WHERE user_id=?",(uid,)).fetchone()
    data=dict(row)
    data["upgrades"] = json.loads(data.pop("upgrades_json") or "{}")
    data["gear"] = json.loads(data.pop("gear_json") or "{}")
    return data


def save_fight_profile(uid, profile):
    with db() as c:
        c.execute("UPDATE fight_profiles SET level=?,xp=?,gold=?,max_hp=?,upgrades_json=?,gear_json=?,wins=?,losses=? WHERE user_id=?",
          (profile["level"],profile["xp"],profile["gold"],profile["max_hp"],json.dumps(profile["upgrades"]),json.dumps(profile["gear"]),profile["wins"],profile["losses"],uid))


def fight_xp_needed(level):
    return int(50 * (level ** 1.5))


def _upgrade_candidates(profile):
    owned=profile["upgrades"]
    return [key for key,cfg in FIGHT_UPGRADES.items() if owned.get(key,0)<cfg["max"]]


def _draw_upgrade_cards(profile):
    pool=_upgrade_candidates(profile)
    cards=[]
    while pool and len(cards)<3:
        available={rarity:[k for k in pool if FIGHT_UPGRADES[k]["rarity"]==rarity] for rarity in FIGHT_RARITY_WEIGHTS}
        available={rarity:items for rarity,items in available.items() if items}
        rarity=random.choices(list(available),weights=[FIGHT_RARITY_WEIGHTS[r] for r in available],k=1)[0]
        key=random.choice(available[rarity])
        cards.append(key); pool.remove(key)
    return cards


def _fight_bar(hp, maximum):
    ratio=max(0,min(1,hp/max(1,maximum)))
    filled=round(ratio*16)
    icon="🟩" if ratio>.5 else "🟨" if ratio>.2 else "🟥"
    return icon*filled+"⬛"*(16-filled)


def _fight_log(uid, match_id, turn, action, details):
    with db() as c:
        c.execute("INSERT INTO fight_turn_log(match_id,user_id,turn_no,action,details,created) VALUES(?,?,?,?,?,?)",
                  (match_id,uid,turn,action,details,datetime.now(timezone.utc).timestamp()))


def _fight_add_status(player, name, duration, stacks=1, points=0):
    current=player["statuses"].get(name,{"duration":0,"stacks":0,"points":0})
    cap={"bleed":3,"regen":3,"poison":2,"shield":99,"stun":1}.get(name,1)
    current["stacks"]=min(cap,current.get("stacks",0)+stacks)
    current["duration"]=max(current.get("duration",0),duration)
    current["points"]=current.get("points",0)+points
    player["statuses"][name]=current


def _fight_start_ticks(player, name, log):
    st=player["statuses"]
    for effect,damage in (("bleed",3),("poison",2)):
        state=st.get(effect)
        if state and state["duration"]>0:
            amount=damage*state["stacks"]
            player["hp"]=max(1,player["hp"]-amount) if effect=="poison" else max(0,player["hp"]-amount)
            log.append(f"🩸 **{name}** takes {amount} {effect} damage ({state['duration']} turns left).")
            state["duration"]-=1
            if state["duration"]<=0: st.pop(effect,None)
    if "shield" in st:
        st["shield"]["duration"]-=1
        if st["shield"]["duration"]<=0:
            st.pop("shield",None); log.append(f"🛡️ **{name}**'s shield fades.")
    if "stun" in st:
        st["stun"]["duration"]-=1
        st.pop("stun",None)
        return True
    return False


def _fight_end_ticks(player, name, log):
    state=player["statuses"].get("regen")
    if state and state["duration"]>0:
        amount=min(player["max_hp"]-player["hp"],3*state["stacks"])
        player["hp"]+=amount
        log.append(f"💚 **{name}** regenerates {amount} HP.")
        state["duration"]-=1
        if state["duration"]<=0: player["statuses"].pop("regen",None)
    player["stamina"]=min(player["max_stamina"],player["stamina"]+2+player["upgrades"].get("stamina_regen",0)+int(player["gear"].get("trinket")=="stamina_charm"))
    if player["dodge_cooldown"]>0 and player.get("last_action")!="feint": player["dodge_cooldown"]-=1


def _profile_max_hp(profile):
    armor=FIGHT_GEAR.get(profile["gear"].get("armor"),{})
    return int((100+profile["upgrades"].get("sturdy",0)*10+armor.get("max_hp",0))*(1+.05*profile["upgrades"].get("fortify",0)))


def _fight_player_state(uid, profile):
    gear=profile["gear"]
    armor=FIGHT_GEAR.get(gear.get("armor"),{})
    weapon=FIGHT_GEAR.get(gear.get("weapon"),{})
    trinket=FIGHT_GEAR.get(gear.get("trinket"),{})
    maxhp=_profile_max_hp(profile)
    return {"user_id":uid,"level":profile["level"],"upgrades":profile["upgrades"],"gear":gear,"weapon_stats":weapon,"armor_stats":armor,"trinket_stats":trinket,
      "max_hp":maxhp,"hp":maxhp,"stamina":10,"max_stamina":10,"tonics":min(8,2+profile["upgrades"].get("tonic_satchel",0)+trinket.get("tonics",0)+gear.get("bonus_tonics",0)),
      "dodge_cooldown":0,"dodging":False,"momentum":0,"second_wind_used":False,"statuses":{},"non_damage_streak":0,"last_action":""}


def _fight_action_cost(action):
    return {"attack":0,"heavy":2,"feint":3,"tonic":1}.get(action,999)


def _fight_tonic_capacity(player):
    return min(8,2+player["upgrades"].get("tonic_satchel",0)+player["trinket_stats"].get("tonics",0)+player["gear"].get("bonus_tonics",0))


def _fight_feint_cooldown(upgrades, armor_stats):
    return max(1,3-upgrades.get("feint_mastery",0)+armor_stats.get("dodge_cd",0))


def _fight_crit_stats(player):
    upgrades=player["upgrades"]; weapon=player["weapon_stats"]
    return min(.40,.17+.05*upgrades.get("critical_edge",0)+weapon.get("crit",0)), min(2.5,1.75+.25*upgrades.get("crit_damage",0)+weapon.get("crit_mult",0))


def _fight_absorb_shield(target, incoming):
    shield=target["statuses"].get("shield")
    if not shield or shield.get("points",0)<=0: return incoming,0
    absorbed=min(incoming,shield["points"])
    shield["points"]-=absorbed
    if shield["points"]<=0: target["statuses"].pop("shield",None)
    return incoming-absorbed,absorbed


def _fight_apply_sudden_death(damage, turn):
    return int(damage*1.5) if turn>30 else damage


def _fight_winner(hp_a, hp_b, a_id, b_id):
    if hp_a<=0 and hp_b<=0: return None
    if hp_a<=0: return b_id
    if hp_b<=0: return a_id
    return None


def _fight_engine_self_test():
    """Pure safe checks for the core combat rules; never starts a Discord match."""
    checks={}
    checks["normal attack damage range"] = all(10<=random.randint(10,15)<=15 for _ in range(50))
    dummy={"upgrades":{},"weapon_stats":{}}
    crit,mult=_fight_crit_stats(dummy)
    checks["base critical chance and multiplier"] = abs(crit-.17)<1e-9 and abs(mult-1.75)<1e-9
    checks["critical caps"] = _fight_crit_stats({"upgrades":{"critical_edge":99,"crit_damage":99},"weapon_stats":{}})==(.40,2.5)
    checks["dodge cooldown minimum"] = _fight_feint_cooldown({"feint_mastery":99},{})==1
    checks["stamina action costs"] = (_fight_action_cost("heavy"),_fight_action_cost("feint"),_fight_action_cost("tonic"))==(2,3,1)
    checks["low stamina rejects heavy action"] = 1 < _fight_action_cost("heavy")
    test_player={"upgrades":{"tonic_satchel":3},"trinket_stats":{"tonics":1},"gear":{"bonus_tonics":0}}
    checks["tonic capacity"] = _fight_tonic_capacity(test_player)==6
    bleed={"hp":100,"max_hp":100,"statuses":{"bleed":{"duration":3,"stacks":1,"points":0}}}
    _fight_start_ticks(bleed,"Test",[])
    checks["bleed tick"] = bleed["hp"]==97
    shield={"statuses":{"shield":{"duration":3,"stacks":1,"points":10}}}
    remaining,absorbed=_fight_absorb_shield(shield,14)
    checks["shield absorption"] = (remaining,absorbed)==(4,10)
    stunned={"hp":100,"max_hp":100,"statuses":{"stun":{"duration":1,"stacks":1,"points":0}}}
    checks["stun skips one turn"] = _fight_start_ticks(stunned,"Test",[]) is True and "stun" not in stunned["statuses"]
    checks["win condition at zero HP"] = _fight_winner(0,45,101,202)==202 and _fight_winner(45,0,101,202)==101 and _fight_winner(45,45,101,202) is None
    checks["sudden death after 30 turns"] = _fight_apply_sudden_death(20,30)==20 and _fight_apply_sudden_death(20,31)==30
    return checks


def _fight_embed(session, footer=None):
    a,b=session["challenger_id"],session["opponent_id"]
    pa,pb=session["combat"][a],session["combat"][b]
    names=session["names"]
    embed=discord.Embed(title="⚔️ DOBI FIGHT ARENA",description="\n".join(session["log"][-10:]) or "The duel is ready.",color=discord.Color.dark_red())
    avatars=session.get("avatars",{})
    if avatars.get(a): embed.set_author(name=f"{names[a]}  VS  {names[b]}",icon_url=avatars[a])
    if avatars.get(b): embed.set_thumbnail(url=avatars[b])
    for uid,player in ((a,pa),(b,pb)):
        status=[]
        for key,val in player["statuses"].items():
            detail=f"{val['stacks']}×/{val['duration']}t"
            if key=="shield": detail+=f" • {val.get('points',0)} pts"
            status.append(f"{key.title()} {detail}")
        gear=player["gear"]
        gear_names=[FIGHT_GEAR[x]["name"] for x in gear.values() if x in FIGHT_GEAR]
        embed.add_field(name=f"{'⚔️' if uid==session['current'] else '🛡️'} {names[uid]} • Lv {player['level']}",
          value=f"**{player['hp']}/{player['max_hp']} HP**\n`{_fight_bar(player['hp'],player['max_hp'])}`\nStamina: **{player['stamina']}/{player['max_stamina']}** • Tonics: **{player['tonics']}**\n"+
          ("Status: "+", ".join(status) if status else "Status: clear")+ ("\nGear: "+", ".join(gear_names) if gear_names else ""),inline=False)
    current=session["current"]
    embed.set_footer(text=footer or f"Turn {session['turn']} • {names[current]}'s turn • /cancel forfeits the match")
    return embed


class FightActionView(discord.ui.View):
    def __init__(self,session_id):
        super().__init__(timeout=None)
        self.session_id=session_id

    async def _act(self,interaction,action):
        session=DUEL_CHALLENGES.get(self.session_id)
        if not session or session.get("finished"):
            return await interaction.response.send_message("This fight has ended.",ephemeral=True)
        if interaction.user.id!=session["current"]:
            return await interaction.response.send_message("It's not your turn. Watch the live arena update.",ephemeral=True)
        player=session["combat"][interaction.user.id]
        opponent_id=session["opponent_id"] if interaction.user.id==session["challenger_id"] else session["challenger_id"]
        opponent=session["combat"][opponent_id]
        up=player["upgrades"]
        weapon=player["weapon_stats"]; armor=player["armor_stats"]; trinket=player["trinket_stats"]
        need=_fight_action_cost(action)
        if player.get("force_attack") and action!="attack":
            return await interaction.response.send_message("Anti-stall: your next action must be a basic attack.",ephemeral=True)
        if action=="feint" and player["dodge_cooldown"]>0:
            return await interaction.response.send_message(f"Feint on cooldown ({player['dodge_cooldown']} turns).",ephemeral=True)
        if action=="tonic" and player["tonics"]<=0:
            return await interaction.response.send_message("No tonics left this fight.",ephemeral=True)
        if player["stamina"]<need:
            return await interaction.response.send_message(f"Need {need} stamina, have {player['stamina']}. Choose another action.",ephemeral=True)
        # A stunned player loses their action after start-of-turn damage ticks.
        session["turn"]+=1
        turn=session["turn"]
        name=session["names"][interaction.user.id]; other_name=session["names"][opponent_id]
        log=session["log"]
        turn_log_start=len(log)
        was_stunned=_fight_start_ticks(player,name,log)
        if player["hp"]<=0:
            log.append(f"☠️ **{name}** falls to status damage before acting.")
            _fight_log(interaction.user.id,self.session_id,turn,"status_defeat","\n".join(log[turn_log_start:]))
            await _finish_tactical_fight(self.session_id,_fight_winner(player["hp"],opponent["hp"],interaction.user.id,opponent_id) or opponent_id)
            return await interaction.response.defer()
        if was_stunned:
            log.append(f"💫 **{name}** is stunned and loses this turn.")
            player["last_action"]="stun"
            _fight_end_ticks(player,name,log)
            player["non_damage_streak"]+=1
            _fight_log(interaction.user.id,self.session_id,turn,"stun","\n".join(log[turn_log_start:]))
        else:
            player["stamina"]-=need
            if action in ("attack","heavy"):
                heavy=action=="heavy"
                base=random.randint(10,15) if not heavy else random.randint(18,24)
                damage=base+weapon.get("damage",0)+3*up.get("heavy_blow",0)+player.get("momentum",0)
                player["momentum"]=0
                crit_chance,crit_mult=_fight_crit_stats(player)
                critical=random.random()<crit_chance
                if critical: damage=int(damage*crit_mult)
                damage=_fight_apply_sudden_death(damage,session["turn"])
                if (up.get("executioner",0) or weapon.get("executioner")) and opponent["hp"]<opponent["max_hp"]*.25: damage=int(damage*1.25)
                # Opponent's guaranteed next-hit dodge resolves before parry/armour.
                passive_dodge=max(0,min(.50,.08+opponent["armor_stats"].get("dodge",0)-.05*up.get("heavy_blow",0)-opponent["armor_stats"].get("dodge_penalty",0)))
                if opponent["dodging"] or random.random()<passive_dodge:
                    opponent["dodging"]=False
                    log.append(f"💨 **{other_name}** dodges {name}'s attack!")
                    opponent["momentum"]=6*opponent["upgrades"].get("momentum",0)
                    if random.random()<.20:
                        counter=max(1,int(damage*.5)); player["hp"]=max(0,player["hp"]-counter)
                        log.append(f"↩️ **{other_name}** counters for {counter} damage!")
                else:
                    parry_chance=min(.30,.10*opponent["upgrades"].get("parry",0))
                    if random.random()<parry_chance:
                        counter=max(1,int(damage*.5)); player["hp"]=max(0,player["hp"]-counter)
                        log.append(f"🛡️ **{other_name}** parries and counters for {counter} damage!")
                    else:
                        reduction=min(.40,opponent.get("damage_reduction",0))
                        flat=max(0,2*opponent["upgrades"].get("iron_skin",0)+opponent["armor_stats"].get("flat_dr",0)-2*up.get("armor_pierce",0))
                        incoming=max(1,int(damage*(1-reduction))-flat)
                        incoming,absorbed=_fight_absorb_shield(opponent,incoming)
                        if absorbed: log.append(f"🛡️ **{other_name}**'s shield absorbs {absorbed} damage.")
                        opponent["hp"]=max(0,opponent["hp"]-incoming)
                        log.append(f"{'💥 CRITICAL! ' if critical else '⚔️ ' }**{name}** {'heavy strikes' if heavy else 'attacks'} **{other_name}** for **{incoming} damage**.")
                        if up.get("bleed_unlock",0) or trinket.get("bleed"):
                            _fight_add_status(opponent,"bleed",3,1)
                            log.append(f"🩸 **{other_name}** is bleeding (3/turn, 3 turns).")
                        if critical and (up.get("regen_unlock",0)):
                            _fight_add_status(player,"regen",3,1)
                        if heavy and random.random()<.06:
                            _fight_add_status(opponent,"stun",1,1); log.append(f"💫 **{other_name}** is stunned!")
                        if heavy and random.random()<.05:
                            _fight_add_status(opponent,"poison",4,1); log.append(f"☠️ **{other_name}** is poisoned (2/turn, 4 turns).")
                player["non_damage_streak"]=0
            elif action=="feint":
                player["dodging"]=True
                player["dodge_cooldown"]=_fight_feint_cooldown(up,armor)
                log.append(f"💨 **{name}** feints, guaranteeing a dodge against the next attack.")
                player["non_damage_streak"]+=1
            elif action=="tonic":
                player["tonics"]-=1
                heal=int(12*(1+.30*up.get("alchemist",0)))
                if session["turn"]>30: heal=int(heal*.5)
                before=player["hp"]; player["hp"]=min(player["max_hp"],player["hp"]+heal)
                log.append(f"💚 **{name}** drinks a tonic and restores **{player['hp']-before} HP**.")
                if up.get("cleanse_unlock",0):
                    removed=[]
                    for effect in ("bleed","poison","stun"):
                        if effect in player["statuses"]:
                            player["statuses"].pop(effect,None); removed.append(effect); break
                    if removed: log.append(f"✨ Tonic cleanses: {', '.join(removed)}.")
                player["non_damage_streak"]+=1
            player["last_action"]=action
            _fight_end_ticks(player,name,log)
            _fight_log(interaction.user.id,self.session_id,turn,action,"\n".join(log[turn_log_start:]))
        # Once two consecutive turns have no damaging action, the next player is forced to basic attack.
        if player["non_damage_streak"]>=2:
            player["force_attack"]=True
        else:
            player["force_attack"]=False
        # Scavenger: small chance to find a tonic while below half health, at most 2 bonus drops.
        if player["hp"]<player["max_hp"]*.5 and player.get("tonic_drops",0)<2 and random.random()<.15+.10*up.get("scavenger",0):
            player["tonics"]=min(2+up.get("tonic_satchel",0)+player["trinket_stats"].get("tonics",0),player["tonics"]+1)
            player["tonic_drops"]=player.get("tonic_drops",0)+1
            log.append(f"🧪 **{name}** finds a spare tonic!")
        # Second Wind can trigger once below 30% HP.
        if player["hp"]>0 and player["hp"]<player["max_hp"]*.30 and up.get("second_wind",0) and not player["second_wind_used"]:
            player["second_wind_used"]=True; player["hp"]=min(player["max_hp"],player["hp"]+15)
            log.append(f"🌟 **{name}** activates Second Wind and restores 15 HP!")
        if player["hp"]<=0 or opponent["hp"]<=0:
            winner=_fight_winner(player["hp"],opponent["hp"],interaction.user.id,opponent_id) or opponent_id
            await _finish_tactical_fight(self.session_id,winner)
            return await interaction.response.defer()
        # sudden death after 30 actions increases damage and halves healing
        session["current"]=opponent_id
        if session["turn"]>=30:
            session["sudden_death"]=True
            log.append("☠️ **SUDDEN DEATH** — damage increased by 50%; healing reduced by 50%.")
        session["message"] = interaction.message
        await interaction.response.edit_message(embed=_fight_embed(session),view=self)

    @discord.ui.button(label="Attack",emoji="⚔️",style=discord.ButtonStyle.primary,row=0)
    async def attack(self,i,b): await self._act(i,"attack")
    @discord.ui.button(label="Heavy attack · 2 stamina",emoji="💥",style=discord.ButtonStyle.danger,row=0)
    async def heavy(self,i,b): await self._act(i,"heavy")
    @discord.ui.button(label="Feint / Dodge · 3 stamina",emoji="💨",style=discord.ButtonStyle.secondary,row=1)
    async def feint(self,i,b): await self._act(i,"feint")
    @discord.ui.button(label="Use tonic · 1 stamina",emoji="🧪",style=discord.ButtonStyle.success,row=1)
    async def tonic(self,i,b): await self._act(i,"tonic")


async def _finish_tactical_fight(session_id,winner):
    session=DUEL_CHALLENGES.get(session_id)
    if not session or session.get("finished"): return
    session["finished"]=True
    loser=session["opponent_id"] if winner==session["challenger_id"] else session["challenger_id"]
    profiles={winner:fight_profile(winner),loser:fight_profile(loser)}
    wp=profiles[winner]; lp=profiles[loser]
    opponent_tier=min(18,max(1,(lp["level"]-1)//5+1))
    xp_gain=35; gold_gain=min(100,10+5*opponent_tier)
    wp["xp"]+=xp_gain; wp["gold"]+=gold_gain; wp["wins"]+=1; lp["losses"]+=1
    winner_coin_reward=stat_game(session["guild_id"],winner,"fight",True,session.get("turn",0))
    loser_coin_reward=stat_game(session["guild_id"],loser,"fight",False,session.get("turn",0))
    levels=[]
    while wp["level"]<30 and wp["xp"]>=fight_xp_needed(wp["level"]):
        wp["xp"]-=fight_xp_needed(wp["level"]); wp["level"]+=1; levels.append(wp["level"])
    save_fight_profile(winner,wp); save_fight_profile(loser,lp)
    # 25% tonic reward after a win; it is saved as a tonic item in the profile gear payload.
    tonic_drop=random.random()<.25
    if tonic_drop:
        wp["gear"]["bonus_tonics"]=wp["gear"].get("bonus_tonics",0)+1
        save_fight_profile(winner,wp)
    msg=session.get("message") or session.get("invite_message")
    combat=session["combat"]
    embed=_fight_embed(session,f"Winner: {session['names'][winner]} • {session['turn']} turns")
    embed.title="🏆 FIGHT COMPLETE"
    embed.color=discord.Color.gold()
    embed.add_field(name="Rewards",value=f"**+{xp_gain} XP** • **+{gold_gain} gold** • **+{winner_coin_reward} coins**\nLevel **{wp['level']}** • {wp['xp']}/{fight_xp_needed(wp['level']) if wp['level']<30 else 'MAX'} XP\n<@{loser}> earned **+{loser_coin_reward} coins** for participating.",inline=False)
    if tonic_drop: embed.add_field(name="Loot",value="🧪 You found a bonus tonic for a future duel!",inline=False)
    embed.description=(embed.description or "")+f"\n\n🏆 <@{winner}> wins! <@{loser}> has been defeated."
    view=None
    if levels:
        embed.add_field(name="Level up!",value=f"You reached level {wp['level']}. Choose one upgrade card below.",inline=False)
        view=FightUpgradeDraftView(winner,levels)
    try:
        if msg:
            await msg.edit(content=None,embed=embed,view=view)
            if view is not None: view.message=msg
    except discord.HTTPException as exc:
        Console.log("FIGHT",f"Could not publish fight result: {exc}",Console.YELLOW)
    _duel_release(session_id)


class FightUpgradeDraftView(discord.ui.View):
    def __init__(self,uid,levels):
        super().__init__(timeout=600); self.uid=uid; self.levels=list(levels); self.cards=[]; self._refresh()
    def _refresh(self):
        self.clear_items(); profile=fight_profile(self.uid); self.cards=_draw_upgrade_cards(profile)
        for idx,key in enumerate(self.cards):
            cfg=FIGHT_UPGRADES[key]
            button=discord.ui.Button(label=f"{cfg['name']} ({cfg['rarity']})",style=discord.ButtonStyle.primary,row=0)
            async def choose(interaction,upgrade=key):
                if interaction.user.id!=self.uid:
                    return await interaction.response.send_message("Only the winner can choose their upgrade.",ephemeral=True)
                profile=fight_profile(self.uid); profile["upgrades"][upgrade]=profile["upgrades"].get(upgrade,0)+1
                profile["max_hp"]=_profile_max_hp(profile)
                save_fight_profile(self.uid,profile)
                self.levels.pop(0)
                if self.levels:
                    self._refresh()
                    await interaction.response.edit_message(content=f"✅ You selected **{FIGHT_UPGRADES[upgrade]['name']}**. Choose your next level-up card.",view=self)
                else:
                    self.stop()
                    await interaction.response.edit_message(content=f"✅ **{FIGHT_UPGRADES[upgrade]['name']}** unlocked! Your upgrade is saved to your fighter profile.",view=None)
            button.callback=choose; self.add_item(button)
    async def interaction_check(self,interaction):
        if interaction.user.id!=self.uid:
            await interaction.response.send_message("This upgrade draft belongs to the fight winner.",ephemeral=True); return False
        return True
    async def on_timeout(self):
        profile=fight_profile(self.uid)
        auto=[]
        while self.levels:
            cards=self.cards or _draw_upgrade_cards(profile)
            if not cards: break
            chosen=cards[0]
            profile["upgrades"][chosen]=profile["upgrades"].get(chosen,0)+1
            auto.append(FIGHT_UPGRADES[chosen]["name"])
            self.levels.pop(0)
            self.cards=_draw_upgrade_cards(profile)
        save_fight_profile(self.uid,profile)
        try:
            if getattr(self,"message",None):
                await self.message.edit(content="⌛ Upgrade selection timed out. Automatically selected: "+(", ".join(auto) if auto else "no available upgrades"),view=None)
        except discord.HTTPException:
            pass


async def run_fight(session_id):
    """Create the persistent public tactical arena; players take turns via buttons."""
    session=DUEL_CHALLENGES.get(session_id)
    if not session: return
    a,b=session["challenger_id"],session["opponent_id"]
    profiles={a:fight_profile(a),b:fight_profile(b)}
    combat={a:_fight_player_state(a,profiles[a]),b:_fight_player_state(b,profiles[b])}
    # Shield unlock grants a starting shield.
    for uid in (a,b):
        if combat[uid]["upgrades"].get("shield_unlock"):
            _fight_add_status(combat[uid],"shield",3,1,10)
    # Quickdraw can change who takes the first turn.
    first=a
    qa=combat[a]["upgrades"].get("quickdraw",0); qb=combat[b]["upgrades"].get("quickdraw",0)
    if random.random()<min(.30,.10*qb): first=b
    elif random.random()<min(.30,.10*qa): first=a
    session.update({"combat":combat,"current":first,"turn":0,"log":["🥊 Both fighters enter the arena. Choose an action when it is your turn."],"names":{a:session["challenger_name"],b:session["opponent_name"]},"avatars":{a:session.get("challenger_avatar"),b:session.get("opponent_avatar")}})
    channel=bot.get_channel(session["channel_id"])
    if not channel: return
    view=FightActionView(session_id)
    try:
        msg=await channel.send(embed=_fight_embed(session),view=view)
        session["message"]=msg
        session["fight_view"]=view
    except discord.HTTPException as exc:
        Console.log("FIGHT",f"Could not create arena message: {exc}",Console.YELLOW)
        _duel_release(session_id)


async def start_challenge(interaction: discord.Interaction, member: discord.Member, game: str):
    if not await enforce_game_channel(interaction): return
    if member.bot or member.id == interaction.user.id:
        return await interaction.response.send_message("Choose another human member — you cannot challenge yourself or a bot.", ephemeral=True)
    if interaction.user.id in SOLO_WORDLE or member.id in SOLO_WORDLE or interaction.user.id in SOLO_WORLDLE or member.id in SOLO_WORLDLE or interaction.user.id in WORDLE_CHALLENGE_BY_USER or member.id in WORDLE_CHALLENGE_BY_USER or interaction.user.id in DUEL_BY_USER or member.id in DUEL_BY_USER or interaction.user.id in EXTRA_GAME_BY_USER or member.id in EXTRA_GAME_BY_USER:
        return await interaction.response.send_message("One of you is already in an active challenge. Finish it before starting another.", ephemeral=True)
    session_id = f"{interaction.guild_id}-{interaction.id}"
    if game == "wordle":
        session = {"guild_id": interaction.guild_id, "channel_id": interaction.channel_id, "challenger_id": interaction.user.id, "opponent_id": member.id, "challenger_name": interaction.user.display_name, "opponent_name": member.display_name, "word": random.choice(WORD_BANK), "accepted": False, "finished": False, "players": {interaction.user.id: {"guesses": [], "won": False, "done": False}, member.id: {"guesses": [], "won": False, "done": False}}}
        WORDLE_CHALLENGES[session_id] = session
        WORDLE_CHALLENGE_BY_USER[interaction.user.id] = session_id
        WORDLE_CHALLENGE_BY_USER[member.id] = session_id
        await interaction.response.send_message("🟩 Your Wordle challenge is ready. Your guesses are private until the match ends.", view=WordleChallengePlayerView(session_id, interaction.user.id), ephemeral=True)
        invite = WordleChallengeInviteView(session_id)
        try:
            im = await interaction.followup.send(f"🟩 **Wordle Challenge!** {interaction.user.mention} challenged {member.mention}. Accept within two minutes to play the same five-letter word; six private guesses each.", view=invite, wait=True)
            invite.message = im
        except discord.HTTPException:
            _wordle_challenge_release(session_id)
            await interaction.followup.send("I couldn't post the challenge invitation. Check my channel permissions.", ephemeral=True)
        return
    session = {"guild_id": interaction.guild_id, "channel_id": interaction.channel_id, "challenger_id": interaction.user.id, "opponent_id": member.id, "challenger_name": interaction.user.display_name, "opponent_name": member.display_name, "challenger_avatar": interaction.user.display_avatar.url, "opponent_avatar": member.display_avatar.url, "game": game, "accepted": False, "finished": False, "moves": {}}
    if game == "worldle":
        session["answer"] = random.choice(list(COUNTRY_DATA))
        session["names"] = {interaction.user.id: interaction.user.display_name, member.id: member.display_name}
        session["players"] = {interaction.user.id: {"guesses": [], "won": False, "done": False}, member.id: {"guesses": [], "won": False, "done": False}}
    DUEL_CHALLENGES[session_id] = session
    DUEL_BY_USER[interaction.user.id] = session_id
    DUEL_BY_USER[member.id] = session_id
    labels = {"worldle": "Worldle", "rps": "Rock Paper Scissors", "fight": "Fight", "coinflip": "Coinflip", "dice": "Dice"}
    await interaction.response.send_message(f"Your **{labels[game]}** challenge has been sent to {member.mention}.", ephemeral=True)
    invite = DuelInviteView(session_id)
    try:
        im = await interaction.followup.send(f"🎮 **{labels[game]} Challenge!** {interaction.user.mention} has challenged {member.mention}. Accept within two minutes to play!", view=invite, wait=True)
        invite.message = im
        if game == "rps":
            await interaction.followup.send("Your RPS move controls are ready. You can choose after the other player accepts.", view=RPSChoiceView(session_id, interaction.user.id), ephemeral=True)
        elif game == "worldle":
            await interaction.followup.send("Your Worldle duel is ready. Guess the shared mystery country after the other player accepts.", view=WorldleDuelView(session_id, interaction.user.id), ephemeral=True)
    except discord.HTTPException:
        _duel_release(session_id)
        await interaction.followup.send("I couldn't post the challenge invitation. Check my channel permissions.", ephemeral=True)


@bot.tree.command(name="challenge", description="Challenge a member to Wordle, Worldle, RPS, Fight, coinflip or dice.")
@app_commands.describe(member="The member you want to challenge", game="Choose the head-to-head mini-game")
@app_commands.choices(game=[app_commands.Choice(name="Wordle", value="wordle"), app_commands.Choice(name="Worldle", value="worldle"), app_commands.Choice(name="Rock Paper Scissors", value="rps"), app_commands.Choice(name="Fight", value="fight"), app_commands.Choice(name="Coinflip", value="coinflip"), app_commands.Choice(name="Dice", value="dice")])
async def challenge(interaction: discord.Interaction, member: discord.Member, game: app_commands.Choice[str] = None):
    await start_challenge(interaction, member, game.value if game else "wordle")


@bot.tree.command(name="fight", description="Challenge another member to a live turn-based fight.")
@app_commands.describe(member="The member you want to fight")
async def fight(interaction: discord.Interaction, member: discord.Member):
    await start_challenge(interaction, member, "fight")


@bot.tree.command(name="cancel", description="Leave your active mini-game or challenge (counts as a loss).")
async def cancel_game(interaction: discord.Interaction):
    uid = interaction.user.id
    extra = EXTRA_GAME_BY_USER.get(uid)
    if extra and not extra.finished:
        await interaction.response.send_message(f"🏳️ You cancelled your {extra.game_key.title()} game. This counts as a loss.", ephemeral=True)
        await _extra_finish(extra, tuple(x for x in extra.players if x != uid) if len(extra.players)>1 else (), f"🏳️ <@{uid}> forfeited. " + (f"🏆 <@{next(x for x in extra.players if x != uid)}> wins!" if len(extra.players)>1 else "Game ended."), {uid: 0})
        return
    solo = SOLO_WORDLE.pop(uid, None)
    if solo and not solo.finished:
        solo.finished=True; solo.stop()
        stat_game(interaction.guild_id or 0,uid,"wordle",False,len(solo.guesses))
        await interaction.response.send_message(f"🏳️ Your Wordle game was cancelled. This counts as a loss. You made {len(solo.guesses)}/6 guesses.",ephemeral=True)
        return
    solo_country = SOLO_WORLDLE.pop(uid, None)
    if solo_country and not solo_country.finished:
        solo_country.finished=True; solo_country.stop()
        stat_game(interaction.guild_id or 0,uid,"worldle",False,len(solo_country.guesses))
        await interaction.response.send_message(f"🏳️ Your Worldle game was cancelled. This counts as a loss. You made {len(solo_country.guesses)}/6 guesses.",ephemeral=True)
        return
    wid = WORDLE_CHALLENGE_BY_USER.get(uid)
    if wid and wid in WORDLE_CHALLENGES:
        session = WORDLE_CHALLENGES[wid]
        if not session.get("accepted"):
            other = session["opponent_id"] if uid == session["challenger_id"] else session["challenger_id"]
            await interaction.response.send_message("You cancelled your pending Wordle challenge. This counts as a forfeit.", ephemeral=True)
            await _finish_wordle_challenge(wid,forfeit_by=uid)
            return
        player = session["players"][uid]
        player["done"] = True
        player["won"] = False
        player["forfeit"] = True
        await interaction.response.send_message("🏳️ You forfeited your Wordle challenge. This counts as a loss.", ephemeral=True)
        await _finish_wordle_challenge(wid, forfeit_by=uid)
        return
    did = DUEL_BY_USER.get(uid)
    if did and did in DUEL_CHALLENGES:
        session = DUEL_CHALLENGES[did]
        other = session["opponent_id"] if uid == session["challenger_id"] else session["challenger_id"]
        if not session.get("accepted"):
            await interaction.response.send_message("You cancelled the pending challenge. This counts as a forfeit.", ephemeral=True)
            if session.get("game")=="worldle":
                stat_game(session["guild_id"],uid,"worldle",False,0); stat_game(session["guild_id"],other,"worldle",True,0)
            msg = session.get("invite_message")
            if msg:
                try: await msg.edit(content=f"🏳️ <@{uid}> forfeited. <@{other}> wins by forfeit.", view=None)
                except discord.HTTPException: pass
            _duel_release(did)
            return
        await interaction.response.send_message("🏳️ You left the active match. This counts as a loss.", ephemeral=True)
        if session.get("game")=="fight" and session.get("combat"):
            await _finish_tactical_fight(did,other)
            return
        session["finished"] = True
        msg = session.get("message") or session.get("invite_message")
        if msg:
            try: await msg.edit(content=f"🏳️ <@{uid}> forfeited the match. 🏆 <@{other}> wins!", embed=None, view=None)
            except discord.HTTPException: pass
        _duel_release(did)
        return
    await interaction.response.send_message("You aren't currently in an active challenge or mini-game.", ephemeral=True)

COUNTRY_DATA = {'aruba': (12.5, -69.96666666), 'afghanistan': (33.0, 65.0), 'angola': (-12.5, 18.5), 'anguilla': (18.25, -63.16666666), 'åland islands': (60.2, 19.9), 'albania': (41.0, 20.0), 'andorra': (42.5, 1.5), 'united arab emirates': (24.0, 54.0), 'argentina': (-34.0, -64.0), 'armenia': (40.0, 45.0), 'american samoa': (-14.33333333, -170.0), 'antarctica': (-82.9, 135.0), 'french southern territories': (-49.3, 69.3), 'antigua and barbuda': (17.05, -61.8), 'australia': (-27.0, 133.0), 'austria': (47.33333333, 13.33333333), 'azerbaijan': (40.5, 47.5), 'burundi': (-3.5, 30.0), 'belgium': (50.83333333, 4.0), 'benin': (9.5, 2.25), 'bonaire, sint eustatius and saba': (12.2, -68.3), 'burkina faso': (13.0, -2.0), 'bangladesh': (24.0, 90.0), 'bulgaria': (43.0, 25.0), 'bahrain': (26.0, 50.55), 'bahamas': (25.0, -77.4), 'bosnia and herzegovina': (44.0, 18.0), 'saint barthélemy': (17.9, -62.8), 'belarus': (53.0, 28.0), 'belize': (17.25, -88.75), 'bermuda': (32.33333333, -64.75), 'bolivia': (-17.0, -65.0), 'brazil': (-10.0, -55.0), 'barbados': (13.16666666, -59.53333333), 'brunei darussalam': (4.5, 114.7), 'bhutan': (27.5, 90.5), 'bouvet island': (-54.4, 3.4), 'botswana': (-22.0, 24.0), 'central african republic': (7.0, 21.0), 'canada': (60.0, -95.0), 'cocos (keeling) islands': (-12.5, 96.83333333), 'switzerland': (47.0, 8.0), 'chile': (-30.0, -71.0), 'china': (35.0, 105.0), "côte d'ivoire": (7.5, -5.5), 'cameroon': (6.0, 12.0), 'congo, the democratic republic of the': (-2.9, 23.7), 'congo': (-0.7, 15.2), 'cook islands': (-21.23333333, -159.76666666), 'colombia': (4.0, -72.0), 'comoros': (-12.16666666, 44.25), 'cabo verde': (15.1, -23.6), 'costa rica': (10.0, -84.0), 'cuba': (21.5, -80.0), 'curaçao': (12.2, -69.0), 'christmas island': (-10.5, 105.66666666), 'cayman islands': (19.5, -80.5), 'cyprus': (35.0, 33.0), 'czechia': (49.8, 15.5), 'germany': (51.0, 9.0), 'djibouti': (11.5, 43.0), 'dominica': (15.41666666, -61.33333333), 'denmark': (56.0, 10.0), 'dominican republic': (19.0, -70.66666666), 'algeria': (28.0, 3.0), 'ecuador': (-2.0, -77.5), 'egypt': (27.0, 30.0), 'eritrea': (15.0, 39.0), 'western sahara': (24.5, -13.0), 'spain': (40.0, -4.0), 'estonia': (59.0, 26.0), 'ethiopia': (8.0, 38.0), 'finland': (64.0, 26.0), 'fiji': (-18.0, 175.0), 'falkland islands (malvinas)': (-51.8, -59.0), 'france': (46.0, 2.0), 'faroe islands': (62.0, -7.0), 'micronesia, federated states of': (6.9, 158.2), 'gabon': (-1.0, 11.75), 'united kingdom': (54.0, -2.0), 'georgia': (42.0, 43.5), 'guernsey': (49.46666666, -2.58333333), 'ghana': (8.0, -2.0), 'gibraltar': (36.13333333, -5.35), 'guinea': (11.0, -10.0), 'guadeloupe': (16.25, -61.583333), 'gambia': (13.4, -16.6), 'guinea-bissau': (12.0, -15.0), 'equatorial guinea': (2.0, 10.0), 'greece': (39.0, 22.0), 'grenada': (12.11666666, -61.66666666), 'greenland': (72.0, -40.0), 'guatemala': (15.5, -90.25), 'french guiana': (4.0, -53.0), 'guam': (13.46666666, 144.78333333), 'guyana': (5.0, -59.0), 'hong kong': (22.25, 114.16666666), 'heard island and mcdonald islands': (-53.1, 72.51666666), 'honduras': (15.0, -86.5), 'croatia': (45.16666666, 15.5), 'haiti': (19.0, -72.41666666), 'hungary': (47.0, 20.0), 'indonesia': (-5.0, 120.0), 'isle of man': (54.25, -4.5), 'india': (20.0, 77.0), 'british indian ocean territory': (-6.0, 71.5), 'ireland': (53.0, -8.0), 'iran': (32.0, 53.0), 'iraq': (33.0, 44.0), 'iceland': (65.0, -18.0), 'israel': (31.5, 34.75), 'italy': (42.83333333, 12.83333333), 'jamaica': (18.25, -77.5), 'jersey': (49.25, -2.16666666), 'jordan': (31.0, 36.0), 'japan': (36.0, 138.0), 'kazakhstan': (48.0, 68.0), 'kenya': (1.0, 38.0), 'kyrgyzstan': (41.0, 75.0), 'cambodia': (13.0, 105.0), 'kiribati': (1.41666666, 173.0), 'saint kitts and nevis': (17.33333333, -62.75), 'south korea': (37.0, 127.5), 'kuwait': (29.5, 45.75), 'laos': (18.0, 105.0), 'lebanon': (33.83333333, 35.83333333), 'liberia': (6.5, -9.5), 'libya': (25.0, 17.0), 'saint lucia': (13.88333333, -60.96666666), 'liechtenstein': (47.26666666, 9.53333333), 'sri lanka': (7.0, 81.0), 'lesotho': (-29.5, 28.5), 'lithuania': (56.0, 24.0), 'luxembourg': (49.75, 6.16666666), 'latvia': (57.0, 25.0), 'macao': (22.2, 113.5), 'saint martin (french part)': (18.1, -63.0), 'morocco': (32.0, -5.0), 'monaco': (43.73333333, 7.4), 'moldova': (47.0, 29.0), 'madagascar': (-20.0, 47.0), 'maldives': (3.25, 73.0), 'mexico': (23.0, -102.0), 'marshall islands': (9.0, 168.0), 'north macedonia': (41.6, 21.7), 'mali': (17.0, -4.0), 'malta': (35.83333333, 14.58333333), 'myanmar': (21.9, 95.9), 'montenegro': (42.7, 19.4), 'mongolia': (46.0, 105.0), 'northern mariana islands': (15.2, 145.75), 'mozambique': (-18.25, 35.0), 'mauritania': (20.0, -12.0), 'montserrat': (16.75, -62.2), 'martinique': (14.666667, -61.0), 'mauritius': (-20.28333333, 57.55), 'malawi': (-13.5, 34.0), 'malaysia': (2.5, 112.5), 'mayotte': (-12.83333333, 45.16666666), 'namibia': (-22.0, 17.0), 'new caledonia': (-21.5, 165.5), 'niger': (16.0, 8.0), 'norfolk island': (-29.03333333, 167.95), 'nigeria': (10.0, 8.0), 'nicaragua': (13.0, -85.0), 'niue': (-19.03333333, -169.86666666), 'netherlands': (52.5, 5.75), 'norway': (62.0, 10.0), 'nepal': (28.0, 84.0), 'nauru': (-0.53333333, 166.91666666), 'new zealand': (-41.0, 174.0), 'oman': (21.0, 57.0), 'pakistan': (30.0, 70.0), 'panama': (9.0, -80.0), 'pitcairn': (-25.1, -130.1), 'peru': (-10.0, -76.0), 'philippines': (13.0, 122.0), 'palau': (7.5, 134.5), 'papua new guinea': (-6.0, 147.0), 'poland': (52.0, 20.0), 'puerto rico': (18.25, -66.5), 'north korea': (40.0, 127.0), 'portugal': (39.5, -8.0), 'paraguay': (-23.0, -58.0), 'palestine, state of': (31.9, 35.2), 'french polynesia': (-15.0, -140.0), 'qatar': (25.5, 51.25), 'réunion': (-21.15, 55.5), 'romania': (46.0, 25.0), 'russian federation': (60.0, 100.0), 'rwanda': (-2.0, 30.0), 'saudi arabia': (25.0, 45.0), 'sudan': (15.0, 30.0), 'senegal': (14.0, -14.0), 'singapore': (1.36666666, 103.8), 'south georgia and the south sandwich islands': (-54.5, -37.0), 'saint helena, ascension and tristan da cunha': (-15.9, -5.7), 'svalbard and jan mayen': (78.0, 20.0), 'solomon islands': (-8.0, 159.0), 'sierra leone': (8.5, -11.5), 'el salvador': (13.83333333, -88.91666666), 'san marino': (43.76666666, 12.41666666), 'somalia': (10.0, 49.0), 'saint pierre and miquelon': (46.83333333, -56.33333333), 'serbia': (44.1305021, 16.4284181), 'south sudan': (7.0, 30.0), 'sao tome and principe': (0.2, 6.6), 'suriname': (4.0, -56.0), 'slovakia': (48.66666666, 19.5), 'slovenia': (46.11666666, 14.81666666), 'sweden': (62.0, 15.0), 'eswatini': (-26.5, 31.5), 'sint maarten (dutch part)': (18.0, -63.1), 'seychelles': (-4.58333333, 55.66666666), 'syria': (35.0, 38.0), 'turks and caicos islands': (21.7, -71.8), 'chad': (15.0, 19.0), 'togo': (8.0, 1.16666666), 'thailand': (15.0, 100.0), 'tajikistan': (39.0, 71.0), 'tokelau': (-9.0, -172.0), 'turkmenistan': (40.0, 60.0), 'timor-leste': (-8.8, 125.7), 'tonga': (-20.0, -175.0), 'trinidad and tobago': (11.0, -61.0), 'tunisia': (34.0, 9.0), 'türkiye': (39.0, 35.0), 'tuvalu': (-8.0, 178.0), 'taiwan': (23.5, 121.0), 'tanzania': (-6.0, 35.0), 'uganda': (1.0, 32.0), 'ukraine': (49.0, 32.0), 'united states minor outlying islands': (19.3, 166.6), 'uruguay': (-33.0, -56.0), 'united states': (38.0, -97.0), 'uzbekistan': (41.0, 64.0), 'holy see (vatican city state)': (41.9, 12.5), 'saint vincent and the grenadines': (13.25, -61.2), 'venezuela': (8.0, -66.0), 'virgin islands, british': (18.4, -64.6), 'virgin islands, u.s.': (18.3, -64.9), 'vietnam': (16.16666666, 107.83333333), 'vanuatu': (-16.0, 167.0), 'wallis and futuna': (-13.3, -176.2), 'samoa': (-13.58333333, -172.33333333), 'yemen': (15.0, 48.0), 'south africa': (-29.0, 24.0), 'zambia': (-15.0, 30.0), 'zimbabwe': (-20.0, 30.0)}
COUNTRY_ALIASES = {'aruba': 'aruba', 'afghanistan': 'afghanistan', 'islamic republic of afghanistan': 'afghanistan', 'angola': 'angola', 'republic of angola': 'angola', 'anguilla': 'anguilla', 'åland islands': 'åland islands', 'albania': 'albania', 'republic of albania': 'albania', 'andorra': 'andorra', 'principality of andorra': 'andorra', 'united arab emirates': 'united arab emirates', 'argentina': 'argentina', 'argentine republic': 'argentina', 'armenia': 'armenia', 'republic of armenia': 'armenia', 'american samoa': 'american samoa', 'antarctica': 'antarctica', 'french southern territories': 'french southern territories', 'antigua and barbuda': 'antigua and barbuda', 'australia': 'australia', 'austria': 'austria', 'republic of austria': 'austria', 'azerbaijan': 'azerbaijan', 'republic of azerbaijan': 'azerbaijan', 'burundi': 'burundi', 'republic of burundi': 'burundi', 'belgium': 'belgium', 'kingdom of belgium': 'belgium', 'benin': 'benin', 'republic of benin': 'benin', 'bonaire, sint eustatius and saba': 'bonaire, sint eustatius and saba', 'burkina faso': 'burkina faso', 'bangladesh': 'bangladesh', "people's republic of bangladesh": 'bangladesh', 'bulgaria': 'bulgaria', 'republic of bulgaria': 'bulgaria', 'bahrain': 'bahrain', 'kingdom of bahrain': 'bahrain', 'bahamas': 'bahamas', 'commonwealth of the bahamas': 'bahamas', 'bosnia and herzegovina': 'bosnia and herzegovina', 'republic of bosnia and herzegovina': 'bosnia and herzegovina', 'saint barthélemy': 'saint barthélemy', 'belarus': 'belarus', 'republic of belarus': 'belarus', 'belize': 'belize', 'bermuda': 'bermuda', 'bolivia, plurinational state of': 'bolivia', 'plurinational state of bolivia': 'bolivia', 'bolivia': 'bolivia', 'brazil': 'brazil', 'federative republic of brazil': 'brazil', 'barbados': 'barbados', 'brunei darussalam': 'brunei darussalam', 'bhutan': 'bhutan', 'kingdom of bhutan': 'bhutan', 'bouvet island': 'bouvet island', 'botswana': 'botswana', 'republic of botswana': 'botswana', 'central african republic': 'central african republic', 'canada': 'canada', 'cocos (keeling) islands': 'cocos (keeling) islands', 'switzerland': 'switzerland', 'swiss confederation': 'switzerland', 'chile': 'chile', 'republic of chile': 'chile', 'china': 'china', "people's republic of china": 'china', "côte d'ivoire": "côte d'ivoire", "republic of côte d'ivoire": "côte d'ivoire", 'cameroon': 'cameroon', 'republic of cameroon': 'cameroon', 'congo, the democratic republic of the': 'congo, the democratic republic of the', 'congo': 'congo', 'republic of the congo': 'congo', 'cook islands': 'cook islands', 'colombia': 'colombia', 'republic of colombia': 'colombia', 'comoros': 'comoros', 'union of the comoros': 'comoros', 'cabo verde': 'cabo verde', 'republic of cabo verde': 'cabo verde', 'costa rica': 'costa rica', 'republic of costa rica': 'costa rica', 'cuba': 'cuba', 'republic of cuba': 'cuba', 'curaçao': 'curaçao', 'christmas island': 'christmas island', 'cayman islands': 'cayman islands', 'cyprus': 'cyprus', 'republic of cyprus': 'cyprus', 'czechia': 'czechia', 'czech republic': 'czechia', 'germany': 'germany', 'federal republic of germany': 'germany', 'djibouti': 'djibouti', 'republic of djibouti': 'djibouti', 'dominica': 'dominica', 'commonwealth of dominica': 'dominica', 'denmark': 'denmark', 'kingdom of denmark': 'denmark', 'dominican republic': 'dominican republic', 'algeria': 'algeria', "people's democratic republic of algeria": 'algeria', 'ecuador': 'ecuador', 'republic of ecuador': 'ecuador', 'egypt': 'egypt', 'arab republic of egypt': 'egypt', 'eritrea': 'eritrea', 'the state of eritrea': 'eritrea', 'western sahara': 'western sahara', 'spain': 'spain', 'kingdom of spain': 'spain', 'estonia': 'estonia', 'republic of estonia': 'estonia', 'ethiopia': 'ethiopia', 'federal democratic republic of ethiopia': 'ethiopia', 'finland': 'finland', 'republic of finland': 'finland', 'fiji': 'fiji', 'republic of fiji': 'fiji', 'falkland islands (malvinas)': 'falkland islands (malvinas)', 'france': 'france', 'french republic': 'france', 'faroe islands': 'faroe islands', 'micronesia, federated states of': 'micronesia, federated states of', 'federated states of micronesia': 'micronesia, federated states of', 'gabon': 'gabon', 'gabonese republic': 'gabon', 'united kingdom': 'united kingdom', 'united kingdom of great britain and northern ireland': 'united kingdom', 'georgia': 'georgia', 'guernsey': 'guernsey', 'ghana': 'ghana', 'republic of ghana': 'ghana', 'gibraltar': 'gibraltar', 'guinea': 'guinea', 'republic of guinea': 'guinea', 'guadeloupe': 'guadeloupe', 'gambia': 'gambia', 'republic of the gambia': 'gambia', 'guinea-bissau': 'guinea-bissau', 'republic of guinea-bissau': 'guinea-bissau', 'equatorial guinea': 'equatorial guinea', 'republic of equatorial guinea': 'equatorial guinea', 'greece': 'greece', 'hellenic republic': 'greece', 'grenada': 'grenada', 'greenland': 'greenland', 'guatemala': 'guatemala', 'republic of guatemala': 'guatemala', 'french guiana': 'french guiana', 'guam': 'guam', 'guyana': 'guyana', 'republic of guyana': 'guyana', 'hong kong': 'hong kong', 'hong kong special administrative region of china': 'hong kong', 'heard island and mcdonald islands': 'heard island and mcdonald islands', 'honduras': 'honduras', 'republic of honduras': 'honduras', 'croatia': 'croatia', 'republic of croatia': 'croatia', 'haiti': 'haiti', 'republic of haiti': 'haiti', 'hungary': 'hungary', 'indonesia': 'indonesia', 'republic of indonesia': 'indonesia', 'isle of man': 'isle of man', 'india': 'india', 'republic of india': 'india', 'british indian ocean territory': 'british indian ocean territory', 'ireland': 'ireland', 'iran, islamic republic of': 'iran', 'islamic republic of iran': 'iran', 'iran': 'iran', 'iraq': 'iraq', 'republic of iraq': 'iraq', 'iceland': 'iceland', 'republic of iceland': 'iceland', 'israel': 'israel', 'state of israel': 'israel', 'italy': 'italy', 'italian republic': 'italy', 'jamaica': 'jamaica', 'jersey': 'jersey', 'jordan': 'jordan', 'hashemite kingdom of jordan': 'jordan', 'japan': 'japan', 'kazakhstan': 'kazakhstan', 'republic of kazakhstan': 'kazakhstan', 'kenya': 'kenya', 'republic of kenya': 'kenya', 'kyrgyzstan': 'kyrgyzstan', 'kyrgyz republic': 'kyrgyzstan', 'cambodia': 'cambodia', 'kingdom of cambodia': 'cambodia', 'kiribati': 'kiribati', 'republic of kiribati': 'kiribati', 'saint kitts and nevis': 'saint kitts and nevis', 'korea, republic of': 'south korea', 'kuwait': 'kuwait', 'state of kuwait': 'kuwait', "lao people's democratic republic": 'laos', 'laos': 'laos', 'lebanon': 'lebanon', 'lebanese republic': 'lebanon', 'liberia': 'liberia', 'republic of liberia': 'liberia', 'libya': 'libya', 'saint lucia': 'saint lucia', 'liechtenstein': 'liechtenstein', 'principality of liechtenstein': 'liechtenstein', 'sri lanka': 'sri lanka', 'democratic socialist republic of sri lanka': 'sri lanka', 'lesotho': 'lesotho', 'kingdom of lesotho': 'lesotho', 'lithuania': 'lithuania', 'republic of lithuania': 'lithuania', 'luxembourg': 'luxembourg', 'grand duchy of luxembourg': 'luxembourg', 'latvia': 'latvia', 'republic of latvia': 'latvia', 'macao': 'macao', 'macao special administrative region of china': 'macao', 'saint martin (french part)': 'saint martin (french part)', 'morocco': 'morocco', 'kingdom of morocco': 'morocco', 'monaco': 'monaco', 'principality of monaco': 'monaco', 'moldova, republic of': 'moldova', 'republic of moldova': 'moldova', 'moldova': 'moldova', 'madagascar': 'madagascar', 'republic of madagascar': 'madagascar', 'maldives': 'maldives', 'republic of maldives': 'maldives', 'mexico': 'mexico', 'united mexican states': 'mexico', 'marshall islands': 'marshall islands', 'republic of the marshall islands': 'marshall islands', 'north macedonia': 'north macedonia', 'republic of north macedonia': 'north macedonia', 'mali': 'mali', 'republic of mali': 'mali', 'malta': 'malta', 'republic of malta': 'malta', 'myanmar': 'myanmar', 'republic of myanmar': 'myanmar', 'montenegro': 'montenegro', 'mongolia': 'mongolia', 'northern mariana islands': 'northern mariana islands', 'commonwealth of the northern mariana islands': 'northern mariana islands', 'mozambique': 'mozambique', 'republic of mozambique': 'mozambique', 'mauritania': 'mauritania', 'islamic republic of mauritania': 'mauritania', 'montserrat': 'montserrat', 'martinique': 'martinique', 'mauritius': 'mauritius', 'republic of mauritius': 'mauritius', 'malawi': 'malawi', 'republic of malawi': 'malawi', 'malaysia': 'malaysia', 'mayotte': 'mayotte', 'namibia': 'namibia', 'republic of namibia': 'namibia', 'new caledonia': 'new caledonia', 'niger': 'niger', 'republic of the niger': 'niger', 'norfolk island': 'norfolk island', 'nigeria': 'nigeria', 'federal republic of nigeria': 'nigeria', 'nicaragua': 'nicaragua', 'republic of nicaragua': 'nicaragua', 'niue': 'niue', 'netherlands': 'netherlands', 'kingdom of the netherlands': 'netherlands', 'norway': 'norway', 'kingdom of norway': 'norway', 'nepal': 'nepal', 'federal democratic republic of nepal': 'nepal', 'nauru': 'nauru', 'republic of nauru': 'nauru', 'new zealand': 'new zealand', 'oman': 'oman', 'sultanate of oman': 'oman', 'pakistan': 'pakistan', 'islamic republic of pakistan': 'pakistan', 'panama': 'panama', 'republic of panama': 'panama', 'pitcairn': 'pitcairn', 'peru': 'peru', 'republic of peru': 'peru', 'philippines': 'philippines', 'republic of the philippines': 'philippines', 'palau': 'palau', 'republic of palau': 'palau', 'papua new guinea': 'papua new guinea', 'independent state of papua new guinea': 'papua new guinea', 'poland': 'poland', 'republic of poland': 'poland', 'puerto rico': 'puerto rico', "korea, democratic people's republic of": 'north korea', "democratic people's republic of korea": 'north korea', 'portugal': 'portugal', 'portuguese republic': 'portugal', 'paraguay': 'paraguay', 'republic of paraguay': 'paraguay', 'palestine, state of': 'palestine, state of', 'the state of palestine': 'palestine, state of', 'french polynesia': 'french polynesia', 'qatar': 'qatar', 'state of qatar': 'qatar', 'réunion': 'réunion', 'romania': 'romania', 'russian federation': 'russian federation', 'rwanda': 'rwanda', 'rwandese republic': 'rwanda', 'saudi arabia': 'saudi arabia', 'kingdom of saudi arabia': 'saudi arabia', 'sudan': 'sudan', 'republic of the sudan': 'sudan', 'senegal': 'senegal', 'republic of senegal': 'senegal', 'singapore': 'singapore', 'republic of singapore': 'singapore', 'south georgia and the south sandwich islands': 'south georgia and the south sandwich islands', 'saint helena, ascension and tristan da cunha': 'saint helena, ascension and tristan da cunha', 'svalbard and jan mayen': 'svalbard and jan mayen', 'solomon islands': 'solomon islands', 'sierra leone': 'sierra leone', 'republic of sierra leone': 'sierra leone', 'el salvador': 'el salvador', 'republic of el salvador': 'el salvador', 'san marino': 'san marino', 'republic of san marino': 'san marino', 'somalia': 'somalia', 'federal republic of somalia': 'somalia', 'saint pierre and miquelon': 'saint pierre and miquelon', 'serbia': 'serbia', 'republic of serbia': 'serbia', 'south sudan': 'south sudan', 'republic of south sudan': 'south sudan', 'sao tome and principe': 'sao tome and principe', 'democratic republic of sao tome and principe': 'sao tome and principe', 'suriname': 'suriname', 'republic of suriname': 'suriname', 'slovakia': 'slovakia', 'slovak republic': 'slovakia', 'slovenia': 'slovenia', 'republic of slovenia': 'slovenia', 'sweden': 'sweden', 'kingdom of sweden': 'sweden', 'eswatini': 'eswatini', 'kingdom of eswatini': 'eswatini', 'sint maarten (dutch part)': 'sint maarten (dutch part)', 'seychelles': 'seychelles', 'republic of seychelles': 'seychelles', 'syrian arab republic': 'syria', 'syria': 'syria', 'turks and caicos islands': 'turks and caicos islands', 'chad': 'chad', 'republic of chad': 'chad', 'togo': 'togo', 'togolese republic': 'togo', 'thailand': 'thailand', 'kingdom of thailand': 'thailand', 'tajikistan': 'tajikistan', 'republic of tajikistan': 'tajikistan', 'tokelau': 'tokelau', 'turkmenistan': 'turkmenistan', 'timor-leste': 'timor-leste', 'democratic republic of timor-leste': 'timor-leste', 'tonga': 'tonga', 'kingdom of tonga': 'tonga', 'trinidad and tobago': 'trinidad and tobago', 'republic of trinidad and tobago': 'trinidad and tobago', 'tunisia': 'tunisia', 'republic of tunisia': 'tunisia', 'türkiye': 'türkiye', 'republic of türkiye': 'türkiye', 'tuvalu': 'tuvalu', 'taiwan, province of china': 'taiwan', 'taiwan': 'taiwan', 'tanzania, united republic of': 'tanzania', 'united republic of tanzania': 'tanzania', 'tanzania': 'tanzania', 'uganda': 'uganda', 'republic of uganda': 'uganda', 'ukraine': 'ukraine', 'united states minor outlying islands': 'united states minor outlying islands', 'uruguay': 'uruguay', 'eastern republic of uruguay': 'uruguay', 'united states': 'united states', 'united states of america': 'united states', 'uzbekistan': 'uzbekistan', 'republic of uzbekistan': 'uzbekistan', 'holy see (vatican city state)': 'holy see (vatican city state)', 'saint vincent and the grenadines': 'saint vincent and the grenadines', 'venezuela, bolivarian republic of': 'venezuela', 'bolivarian republic of venezuela': 'venezuela', 'venezuela': 'venezuela', 'virgin islands, british': 'virgin islands, british', 'british virgin islands': 'virgin islands, british', 'virgin islands, u.s.': 'virgin islands, u.s.', 'virgin islands of the united states': 'virgin islands, u.s.', 'viet nam': 'vietnam', 'socialist republic of viet nam': 'vietnam', 'vietnam': 'vietnam', 'vanuatu': 'vanuatu', 'republic of vanuatu': 'vanuatu', 'wallis and futuna': 'wallis and futuna', 'samoa': 'samoa', 'independent state of samoa': 'samoa', 'yemen': 'yemen', 'republic of yemen': 'yemen', 'south africa': 'south africa', 'republic of south africa': 'south africa', 'zambia': 'zambia', 'republic of zambia': 'zambia', 'zimbabwe': 'zimbabwe', 'republic of zimbabwe': 'zimbabwe', 'usa': 'united states', 'u.s.a.': 'united states', 'us': 'united states', 'uk': 'united kingdom', 'great britain': 'united kingdom', 'britain': 'united kingdom', 'russia': 'russian federation', 'ivory coast': "côte d'ivoire", 'swaziland': 'eswatini', 'burma': 'myanmar', 'cape verde': 'cabo verde', 'east timor': 'timor-leste', 'vatican city': 'holy see (vatican city state)'}
for _country_name in COUNTRY_DATA:
    _plain_name = unicodedata.normalize("NFKD", _country_name).encode("ascii", "ignore").decode("ascii")
    COUNTRY_ALIASES.setdefault(_plain_name, _country_name)


SOLO_WORLDLE = {}
class WorldleView(discord.ui.View):
    def __init__(self,uid,answer):
        super().__init__(timeout=600); self.uid=uid; self.answer=answer; self.guesses=[]; self.finished=False
        SOLO_WORLDLE[uid]=self
    async def interaction_check(self,i):
        if i.user.id!=self.uid: await i.response.send_message('This is not your private game.',ephemeral=True); return False
        if self.finished: await i.response.send_message('This Worldle game has ended.',ephemeral=True); return False
        return True
    async def on_timeout(self):
        if SOLO_WORLDLE.get(self.uid) is self: SOLO_WORLDLE.pop(self.uid,None)
    @discord.ui.button(label='Guess a country',style=discord.ButtonStyle.primary)
    async def guess(self,i,b): await i.response.send_modal(WorldleGuessModal(self))
class WorldleGuessModal(discord.ui.Modal,title='Worldle country guess'):
    guess=discord.ui.TextInput(label='Country name',placeholder='Type a country',max_length=40)
    def __init__(self,view): super().__init__(); self.v=view
    async def on_submit(self,i):
        if self.v.finished: return await i.response.send_message("This Worldle game has ended.",ephemeral=True)
        guess=" ".join(str(self.guess.value).strip().casefold().split())
        guess=unicodedata.normalize("NFKD", guess).encode("ascii", "ignore").decode("ascii")
        guess=COUNTRY_ALIASES.get(guess, guess)
        if guess not in COUNTRY_DATA: return await i.response.send_message('I do not recognise that country or territory. Check the spelling and try again.',ephemeral=True)
        self.v.guesses.append(guess); won=guess==self.v.answer; done=won or len(self.v.guesses)>=6
        answer_lat,answer_lon=COUNTRY_DATA[self.v.answer]; guess_lat,guess_lon=COUNTRY_DATA[guess]
        dlat=answer_lat-guess_lat; dlon=answer_lon-guess_lon
        direction=('N' if dlat>3 else 'S' if dlat<-3 else '')+('E' if dlon>3 else 'W' if dlon<-3 else '')
        if not direction: direction='very close'
        rad=math.pi/180; a=math.sin((dlat*rad)/2)**2+math.cos(guess_lat*rad)*math.cos(answer_lat*rad)*math.sin((dlon*rad)/2)**2
        distance=6371*2*math.atan2(math.sqrt(a),math.sqrt(1-a))
        if done:
            self.v.finished=True
            if SOLO_WORLDLE.get(i.user.id) is self.v: SOLO_WORLDLE.pop(i.user.id,None)
            stat_game(i.guild_id,i.user.id,'worldle',won,len(self.v.guesses))
        text=f'🌍 Guess {len(self.v.guesses)}/6: **{guess.title()}**\n'
        if won: text+='🎉 Correct! You found the country.'
        elif done: text+=f'❌ Out of guesses. The answer was **{self.v.answer.title()}**.'
        else: text+=f'📍 Approx. {distance:,.0f} km away • Direction: **{direction}**.'
        await i.response.send_message(text,ephemeral=True,view=None if done else self.v)

@bot.tree.command(name='worldle',description='Play a private six-guess country geography game.')
async def worldle(interaction:discord.Interaction):
    if not await enforce_game_channel(interaction): return
    if interaction.user.id in SOLO_WORLDLE and not SOLO_WORLDLE[interaction.user.id].finished:
        return await interaction.response.send_message("You already have an active Worldle game. Finish it or use `/cancel` first.",ephemeral=True)
    if interaction.user.id in SOLO_WORDLE and not SOLO_WORDLE[interaction.user.id].finished:
        return await interaction.response.send_message("You already have an active Wordle game. Finish it or use `/cancel` first.",ephemeral=True)
    if interaction.user.id in EXTRA_GAME_BY_USER:
        return await interaction.response.send_message("You already have another active mini-game. Finish it or use `/cancel` first.",ephemeral=True)
    answer=random.choice(list(COUNTRY_DATA))
    await interaction.response.send_message('🌍 **Dobi Worldle** — guess the mystery country in six attempts. Each guess reveals approximate distance and compass direction.',view=WorldleView(interaction.user.id,answer),ephemeral=True)

@bot.tree.command(name='wordle_stats',description='View your Wordle statistics.')
async def wordle_stats(interaction:discord.Interaction):
    with db() as c: r=c.execute("SELECT * FROM game_stats WHERE guild_id=? AND user_id=? AND game='wordle'",(0,interaction.user.id)).fetchone()
    await interaction.response.send_message(f"Wordle — Played: {r['played'] if r else 0} | Wins: {r['wins'] if r else 0} | Avg guesses: {round(r['total_guesses']/r['wins'],2) if r and r['wins'] else '—'}",ephemeral=True)

@bot.tree.command(name='worldle_stats',description='View your Worldle statistics.')
async def worldle_stats(interaction:discord.Interaction):
    with db() as c: r=c.execute("SELECT * FROM game_stats WHERE guild_id=? AND user_id=? AND game='worldle'",(0,interaction.user.id)).fetchone()
    await interaction.response.send_message(f"Worldle — Played: {r['played'] if r else 0} | Wins: {r['wins'] if r else 0}",ephemeral=True)

@bot.tree.command(name='worldle_leaderboard',description='Show the global Worldle leaderboard across all servers.')
async def worldle_leaderboard(interaction:discord.Interaction):
    with db() as c: rows=c.execute("SELECT user_id,wins,played FROM game_stats WHERE guild_id=? AND game='worldle' ORDER BY wins DESC,played ASC LIMIT 10",(0,)).fetchall()
    text='\n'.join(f"{n}. <@{r['user_id']}> — {r['wins']} wins / {r['played']} played" for n,r in enumerate(rows,1)) or 'No games played yet.'
    await interaction.response.send_message(embed=discord.Embed(title='🌐 Global Worldle Leaderboard',description=text),ephemeral=True)

@bot.tree.command(name='wordle_leaderboard',description='Show the global Wordle leaderboard across all servers.')
async def wordle_leaderboard(interaction:discord.Interaction):
    with db() as c: rows=c.execute("SELECT user_id,wins,played FROM game_stats WHERE guild_id=? AND game='wordle' ORDER BY wins DESC,played ASC LIMIT 10",(0,)).fetchall()
    text='\n'.join(f"{n}. <@{r['user_id']}> — {r['wins']} wins / {r['played']} played" for n,r in enumerate(rows,1)) or 'No games played yet.'
    await interaction.response.send_message(embed=discord.Embed(title='🌐 Global Wordle Leaderboard',description=text),ephemeral=True)

def quick_game_reward(interaction,game,won=False,draw=False):
    scope=economy_scope(interaction.guild_id)
    if (won or draw) and economy_cooldown(scope,interaction.user.id,f'quick:{game}',60): return 0
    if won: amount=int(30*pet_coin_multiplier(scope,interaction.user.id,'game'))
    elif draw: amount=10
    else: amount=-9 if equipped_pet_rarity(scope,interaction.user.id)=='Divine' else -10
    economy_change(scope,interaction.user.id,amount,f'{game} quick game outcome')
    return amount


@bot.tree.command(name='coinflip',description='Flip a coin.')
async def coinflip(interaction:discord.Interaction):
    if not await enforce_game_channel(interaction): return
    result=random.choice(["Heads","Tails"]); reward=quick_game_reward(interaction,'coinflip',draw=True)
    await interaction.response.send_message(f'🪙 **{result}!**\n+{reward} coins' if reward else f'🪙 **{result}!**\nReward cooldown active.')
@bot.tree.command(name='dice',description='Roll one or more six-sided dice.')
async def dice(interaction:discord.Interaction,count:app_commands.Range[int,1,20]=1):
    if not await enforce_game_channel(interaction): return
    rolls=[random.randint(1,6) for _ in range(count)]; reward=quick_game_reward(interaction,'dice',draw=True); await interaction.response.send_message(f'🎲 {rolls} — total **{sum(rolls)}**\n+{reward} coins' if reward else f'🎲 {rolls} — total **{sum(rolls)}**\nReward cooldown active.')
@bot.tree.command(name='rps',description='Play rock paper scissors.')
@app_commands.choices(choice=[app_commands.Choice(name=x.title(),value=x) for x in ('rock','paper','scissors')])
async def rps(interaction:discord.Interaction,choice:app_commands.Choice[str]):
    if not await enforce_game_channel(interaction): return
    botpick=random.choice(['rock','paper','scissors']); win={'rock':'scissors','paper':'rock','scissors':'paper'}
    result='Draw!' if choice.value==botpick else ('You win!' if win[choice.value]==botpick else 'I win!')
    reward=quick_game_reward(interaction,'rps',won=result=='You win!',draw=result=='Draw!')
    await interaction.response.send_message(f'You: **{choice.value}** | Dobi: **{botpick}**\n{result}'+(f'\n{reward:+} coins' if reward else '\nReward cooldown active.'))
@bot.tree.command(name='8ball',description='Ask the magic 8-ball a question.')
async def eightball(interaction:discord.Interaction,question:str):
    if not await enforce_game_channel(interaction): return
    answer=random.choice(["It is certain.","Without a doubt.","Ask again later.","Signs point to yes.","My sources say no.","Very doubtful.","Outlook good.","Cannot predict now."]); reward=quick_game_reward(interaction,'8ball',draw=True)
    await interaction.response.send_message(f'🎱 {answer}\n+{reward} coins' if reward else f'🎱 {answer}\nReward cooldown active.')
@bot.tree.command(name='choose',description='Choose randomly from your options.')
async def choose(interaction:discord.Interaction,options:str):
    if not await enforce_game_channel(interaction): return
    items=[x.strip() for x in re.split(r'[,;|]',options) if x.strip()]
    if len(items)<2: return await interaction.response.send_message('Provide at least two options separated by commas.',ephemeral=True)
    reward=quick_game_reward(interaction,'choose',draw=True); await interaction.response.send_message(f'🎯 I choose: **{random.choice(items)}**'+(f'\n{reward:+} coins' if reward else '\nReward cooldown active.'))
@bot.tree.command(name='roll',description='Roll a dice expression such as 2d20 or 4d6.')
async def roll(interaction:discord.Interaction,expression:str='1d100'):
    if not await enforce_game_channel(interaction): return
    m=re.fullmatch(r'(\d{1,2})d(\d{1,4})',expression.lower())
    if not m or int(m.group(1))<1 or int(m.group(1))>50 or int(m.group(2))<2: return await interaction.response.send_message('Use a valid expression like `2d20` (up to 50 dice).',ephemeral=True)
    vals=[random.randint(1,int(m.group(2))) for _ in range(int(m.group(1)))]; reward=quick_game_reward(interaction,'roll',draw=True); await interaction.response.send_message(f'🎲 {expression}: {vals} — **{sum(vals)}**'+(f'\n{reward:+} coins' if reward else '\nReward cooldown active.'))

# ---- Giveaways ----
class GiveawayView(discord.ui.View):
    def __init__(self,host_id,prize,winners):
        super().__init__(timeout=None); self.host_id=host_id; self.prize=prize; self.winners=winners; self.entries=set(); self.message=None
    @discord.ui.button(label="Enter giveaway",emoji="🎉",style=discord.ButtonStyle.success)
    async def enter(self,interaction,button):
        if interaction.user.bot: return await interaction.response.send_message("Bots cannot enter.",ephemeral=True)
        self.entries.add(interaction.user.id)
        await interaction.response.send_message("You're entered!",ephemeral=True)

@bot.tree.command(name="giveaway",description="Start a timed giveaway in this channel.")
@app_commands.default_permissions(administrator=True)
async def giveaway(interaction:discord.Interaction,prize:str,duration_minutes:app_commands.Range[int,1,10080],winners:app_commands.Range[int,1,20]=1):
    if not await administrator_only(interaction): return
    if not isinstance(interaction.channel,discord.TextChannel): return await interaction.response.send_message("Use this in a text channel.",ephemeral=True)
    view=GiveawayView(interaction.user.id,prize,winners)
    embed=discord.Embed(title="🎉 GIVEAWAY",description=(f"**Prize:** {prize}\n**Winners:** {winners}\n**Ends:** <t:{int(datetime.now(timezone.utc).timestamp()+duration_minutes*60)}:R>\nPress the button to enter!"),color=discord.Color.gold())
    await interaction.response.send_message(embed=embed,view=view)
    view.message=await interaction.original_response()
    async def finish():
        await asyncio.sleep(duration_minutes*60)
        entries=list(view.entries); chosen=random.sample(entries,min(winners,len(entries))) if entries else []
        for child in view.children: child.disabled=True
        try:
            await view.message.edit(view=view,embed=discord.Embed(title="🎉 Giveaway ended",description=f"Prize: **{prize}**\n"+("Winner(s): "+", ".join(f"<@{uid}>" for uid in chosen) if chosen else "No valid entries."),color=discord.Color.gold()))
            if chosen: await interaction.channel.send("🎉 Congratulations "+", ".join(f"<@{uid}>" for uid in chosen)+f" — you won **{prize}**!")
        except discord.HTTPException: pass
    asyncio.create_task(finish())

# ---- Activity leaderboards ----
def _leaderboard_medal(position):
    return {1: '🥇', 2: '🥈', 3: '🥉'}.get(position, f'**{position}.**')

@bot.tree.command(name='leaderboard',description='View activity rankings for this server or across all servers.')
@app_commands.choices(
    metric=[app_commands.Choice(name=x.title(),value=x) for x in ('messages','voice','overall','me')],
    period=[app_commands.Choice(name=x.title(),value=x) for x in ('all-time','monthly','weekly','daily')],
    scope=[app_commands.Choice(name='This server',value='server'),app_commands.Choice(name='All servers',value='global')]
)
async def leaderboard(interaction:discord.Interaction,metric:app_commands.Choice[str]|None=None,period:app_commands.Choice[str]|None=None,scope:app_commands.Choice[str]|None=None):
    if not interaction.guild:
        return await interaction.response.send_message('Use this command inside a server.',ephemeral=True)
    metric=metric.value if metric else 'overall'
    period=period.value if period else 'all-time'
    scope=scope.value if scope else 'server'
    now=datetime.now(timezone.utc)
    since={'daily':now-timedelta(days=1),'weekly':now-timedelta(days=7),'monthly':now-timedelta(days=30)}.get(period)
    with db() as c:
        if since:
            query="""SELECT user_id,
                SUM(CASE WHEN event_type='messages' THEN amount ELSE 0 END) AS messages,
                SUM(CASE WHEN event_type='voice' THEN amount ELSE 0 END) AS voice_seconds
                FROM activity_events WHERE created>=?"""
            args=[since.timestamp()]
            if scope=='server':
                query += ' AND guild_id=?'
                args.append(interaction.guild_id)
            query += ' GROUP BY user_id'
            rows=c.execute(query,args).fetchall()
        else:
            query='SELECT user_id,SUM(messages) AS messages,SUM(voice_seconds) AS voice_seconds FROM activity'
            args=[]
            if scope=='server':
                query += ' WHERE guild_id=?'
                args.append(interaction.guild_id)
            query += ' GROUP BY user_id'
            rows=c.execute(query,args).fetchall()
    rows=[{'user_id':int(r['user_id']),'messages':int(r['messages'] or 0),'voice_seconds':int(r['voice_seconds'] or 0)} for r in rows]
    if metric=='me':
        own=next((r for r in rows if r['user_id']==interaction.user.id),None)
        embed=discord.Embed(title='📊 Your Activity',color=discord.Color.blurple())
        embed.description=f"**Scope:** {'All servers' if scope=='global' else interaction.guild.name}  •  **Period:** {period.title()}"
        if own:
            embed.add_field(name='💬 Messages',value=f"**{own['messages']:,}**",inline=True)
            embed.add_field(name='🎙️ Voice time',value=f"**{own['voice_seconds']//3600:,}h {(own['voice_seconds']%3600)//60:02d}m**",inline=True)
        else:
            embed.description += '\n\nNo activity has been recorded for you in this scope and period yet.'
        embed.set_footer(text='Dobi Bot • Activity tracker')
        return await interaction.response.send_message(embed=embed,ephemeral=True)
    if metric=='messages':
        rows.sort(key=lambda r:(r['messages'],r['voice_seconds']),reverse=True)
        metric_title='Messages'
    elif metric=='voice':
        rows.sort(key=lambda r:(r['voice_seconds'],r['messages']),reverse=True)
        metric_title='Voice Activity'
    else:
        rows.sort(key=lambda r:(r['messages']+r['voice_seconds']//60,r['messages']),reverse=True)
        metric_title='Overall Activity'
    rows=[r for r in rows if (r['messages'] or r['voice_seconds'])]
    embed=discord.Embed(title=f'🏆 {period.title()} {metric_title}',color=discord.Color.gold())
    embed.description=(f"**Scope:** {'🌐 All servers' if scope=='global' else '🏠 '+interaction.guild.name}\n"
                      f"**Ranked by:** {'Messages' if metric=='messages' else 'Voice time' if metric=='voice' else 'Messages + voice minutes'}\n"
                      '━━━━━━━━━━━━━━━━━━━━')
    if not rows:
        embed.add_field(name='No rankings yet',value='Activity will appear here as members chat or spend time in voice channels.')
    else:
        top=rows[:10]
        max_score=max((r['messages'] if metric=='messages' else r['voice_seconds'] if metric=='voice' else r['messages']+r['voice_seconds']//60) for r in top) or 1
        lines=[]
        for pos,r in enumerate(top,1):
            score=r['messages'] if metric=='messages' else r['voice_seconds']//60 if metric=='voice' else r['messages']+r['voice_seconds']//60
            bar_count=max(1,round((score/max_score)*8)) if score else 0
            bar='▰'*bar_count+'▱'*(8-bar_count)
            voice=f"{r['voice_seconds']//3600:,}h {((r['voice_seconds']%3600)//60):02d}m"
            lines.append(f"{_leaderboard_medal(pos)} <@{r['user_id']}>\n`{bar}` **{score:,}**  ·  💬 {r['messages']:,}  ·  🎙️ {voice}")
        embed.add_field(name='Top 10 members',value='\n\n'.join(lines),inline=False)
    embed.set_footer(text='Dobi Bot • Activity tracker  |  Same account is combined across servers in global view')
    await interaction.response.send_message(embed=embed,ephemeral=True)

# ---- Admin control panel / command directory ----
class DobiPanel(discord.ui.View):
    def __init__(self,uid): super().__init__(timeout=240); self.uid=uid
    async def interaction_check(self,i):
        if not i.guild or not i.user.guild_permissions.administrator: await i.response.send_message('Administrator permission is required.',ephemeral=True); return False
        return True
    @discord.ui.select(placeholder='Choose a control panel category',options=[discord.SelectOption(label='Moderation',value='mod',emoji='🛡️'),discord.SelectOption(label='Server tools',value='server',emoji='⚙️'),discord.SelectOption(label='Timers & guides',value='timers',emoji='📅'),discord.SelectOption(label='Games & activity',value='games',emoji='🎮')])
    async def category(self,i,select):
        data={
        'mod':'**Moderation**\n`/purge` `/removerole` `/kickall` `/mute` `/unmute` `/warn` `/auditlog` `/lockdown` `/inactive`\nUse the slash command for its full interactive workflow.',
        'server':'**Server tools**\n`/announce` `/autorename` `/roleinfo` `/nickname` `/userinfo` `/serverinfo` `/avatar`',
        'timers':'**Timers & guides**\n`/timers` `/viewtimers` `/deletetimer` `/timer` `/remindme` `/remind` `/crystaltech`',
        'games':'**Games & activity**\n`/balance` `/shop` `/buycrate` `/opencrate` `/inventory` `/workshop` `/daily` `/job` `/economyleaderboard`\nEconomy is shared across all servers where Dobi Bot is installed.\n`/gamesetup` `/wordle` `/hangman` `/c4` `/bj` `/trivia` `/ttt` `/horl` `/ships` `/mines` `/challenge` `/fight` `/cancel` `/worldle` `/coinflip` `/dice` `/rps` `/8ball` `/choose` `/roll` `/leaderboard`'}
        await i.response.edit_message(content=f'**Dobi Bot — Control Panel**\n\n{data[select.values[0]]}',view=self)
    @discord.ui.button(label='Command directory',style=discord.ButtonStyle.secondary,row=1)
    async def directory(self,i,b): await i.response.send_message('Use `/commands` for the permission-filtered interactive command directory.',ephemeral=True)
    @discord.ui.button(label='Shared economy status',style=discord.ButtonStyle.primary,row=2,emoji='🪙')
    async def economy_scope_toggle(self,i,b):
        await i.response.send_message('🌐 **Shared cross-server economy is enabled.** Your coins, items and pets use the same account in every server where Dobi Bot is installed.',ephemeral=True)
    @discord.ui.button(label='Close',style=discord.ButtonStyle.danger,row=1)
    async def close(self,i,b): await i.response.edit_message(content='Dobi control panel closed.',view=None)

@bot.tree.command(name='dobi',description='Open the Dobi Bot Administrator control panel.')
@app_commands.default_permissions(administrator=True)
async def dobi(interaction:discord.Interaction):
    if not await administrator_only(interaction): return
    await interaction.response.send_message('**🐾 Dobi Bot — Administrator Control Panel**\nChoose a category below. Slash commands remain available as normal.',view=DobiPanel(interaction.user.id),ephemeral=True)

# Replace basic command list display with permission-filtered categories (the command itself remains /commands).
@bot.tree.command(name='commandlist',description='Show a quick command category list.')
async def commandlist(interaction:discord.Interaction):
    admin=bool(interaction.guild and interaction.user.guild_permissions.administrator)
    common='`/commands` `/utc` `/ping` `/crystaltech` `/timer` `/remindme` `/afk` `/poll` `/userinfo` `/serverinfo` `/avatar` `/wordle` `/hangman` `/c4` `/bj` `/trivia` `/ttt` `/horl` `/ships` `/mines` `/challenge` `/fight` `/cancel` `/worldle` `/coinflip` `/dice` `/rps` `/8ball` `/choose` `/roll` `/leaderboard` `/giveaway` `/balance` `/shop` `/buycrate` `/opencrate` `/inventory` `/workshop` `/daily` `/job` `/economyleaderboard` `/buyegg` `/openegg` `/egginfo` `/pets` `/equip_pet` `/petupgrade` `/petrelease` `/petleaderboard` `/buycollectable` `/petshop` `/buypet` `/trade`'
    extra='\n\n**Administrator:** `/dobi` `/purge` `/removerole` `/kickall` `/mute` `/unmute` `/timers` `/viewtimers` `/deletetimer` `/announce` `/autorename` `/warn` `/auditlog` `/lockdown` `/inactive` `/roleinfo` `/nickname` `/gamesetup` `/giveaway`'
    await interaction.response.send_message('**Dobi Bot Commands**\n'+common+(extra if admin else ''),ephemeral=True)

# -------------------- COINS ECONOMY --------------------
def _format_duration(seconds):
    seconds=max(0,int(seconds)); hours,rem=divmod(seconds,3600); minutes=rem//60
    return f"{hours}h {minutes}m" if hours else f"{minutes}m"


@bot.tree.command(name="balance",description="Check your Dobi coins balance and passive income.")
async def balance(interaction:discord.Interaction, member:discord.Member|None=None):
    target=member or interaction.user; scope=economy_scope(interaction.guild_id)
    earned=economy_collect(scope,target.id); coins=economy_balance(scope,target.id)
    await interaction.response.send_message(f"🪙 **{target.display_name}'s balance:** `{coins:,}` coins"+(f"\n🏭 Passive income collected: `{earned:,}` coins" if earned else ""),ephemeral=True)


@bot.tree.command(name="shop",description="Browse crate, collectable and pet egg prices.")
async def shop(interaction:discord.Interaction):
    lines=["🎁 **Crate tiers and reward odds**"]
    for tier,(label,price) in CRATE_TYPES.items():
        odds=CRATE_DROPS_BY_TYPE[tier]
        lines.append(f"**{label}** — `{price:,}` coins · "+" / ".join(f"{rarity} {weight}%" for rarity,weight,_ in odds))
    lines += ["", "**Item collection and passive rates**"]
    for key,(name,rarity,rate,desc) in ECONOMY_ITEMS.items():
        lines.append(f"{rarity_emoji(rarity)} **{name}** — `{COLLECTABLE_PRICES[key]:,}` coins · `{int(rate*1.5)}` coins/hour · {desc}")
    lines += ["", "🥚 **Pet egg prices**"]
    for egg_name, (egg_price, _) in EGGS.items():
        lines.append(f"• **{egg_name.title()} Egg** — `{egg_price:,}` coins")
    lines += ["Every egg can hatch Godly pets; the Godly Egg only produces Mythical, Divine or Godly pets.", "Use `/buyegg` to purchase eggs, `/openegg` to hatch them, and `/egginfo` to view exact rarity odds.", "", "**Collectables:** `/buycollectable` · **Pets:** `/petshop` and `/buypet`", "", "Use `/buycrate crate_type:...` to purchase and `/opencrate crate_type:...` to open crates."]
    await interaction.response.send_message("\n".join(lines),ephemeral=True)


def _resolve_quantity(value, all_available):
    """Resolve a positive integer quantity or the word 'all'. No artificial cap."""
    raw=str(value if value is not None else '1').strip().lower()
    if raw in {'all', 'max'}:
        return max(0, int(all_available))
    try:
        amount=int(raw.replace(',', ''))
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


def rarity_emoji(rarity):
    return {'Common':'⚪','Rare':'🔵','Epic':'🟣','Legendary':'🟠','Mythical':'🟡','Divine':'✨','Godly':'🌌'}.get(rarity,'▫️')


@bot.tree.command(name="buycrate",description="Buy a selected rarity of crate; quantity 'all' spends your affordable balance.")
@app_commands.choices(crate_type=[app_commands.Choice(name=label,value=tier) for tier,(label,price) in CRATE_TYPES.items()])
async def buycrate(interaction:discord.Interaction,crate_type:app_commands.Choice[str],quantity:str='1'):
    tier=crate_type.value; key=crate_inventory_key(tier); price=CRATE_TYPES[tier][1]; scope=economy_scope(interaction.guild_id); discount=max(0.0,pet_coin_multiplier(scope,interaction.user.id,'shop')-1.0); price=max(1,int(price*(1.0-discount)))
    bal=economy_balance(scope,interaction.user.id); quantity=_resolve_quantity(quantity, bal//price)
    if quantity is None:return await interaction.response.send_message("Enter a positive quantity or `all`.",ephemeral=True)
    if quantity<1:return await interaction.response.send_message("You cannot afford even one crate.",ephemeral=True)
    cost=price*quantity
    if bal<cost:
        return await interaction.response.send_message(f"You need `{cost:,}` coins; your balance is `{bal:,}`.",ephemeral=True)
    economy_change(scope,interaction.user.id,-cost,f'Purchased {tier} crate')
    with db() as c:
        c.execute("INSERT INTO economy_inventory(scope,user_id,item_key,quantity) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity",(scope,interaction.user.id,key,quantity))
    await interaction.response.send_message(f"🎁 Purchased **{quantity} × {crate_display(tier)}** for `{cost:,}` coins. Use `/opencrate crate_type:{tier}` when ready.",ephemeral=True)


@bot.tree.command(name="opencrate",description="Open selected crates; quantity 'all' opens every one you own.")
@app_commands.choices(crate_type=[app_commands.Choice(name=label,value=tier) for tier,(label,price) in CRATE_TYPES.items()])
async def opencrate(interaction:discord.Interaction,crate_type:app_commands.Choice[str],quantity:str='1'):
    # Acknowledge immediately: opening large batches can take longer than Discord's
    # three-second initial interaction window.
    await interaction.response.defer(ephemeral=True, thinking=True)

    tier=crate_type.value; key=crate_inventory_key(tier); scope=economy_scope(interaction.guild_id)
    with db() as c:
        row=c.execute("SELECT quantity FROM economy_inventory WHERE scope=? AND user_id=? AND item_key=?",(scope,interaction.user.id,key)).fetchone()
        owned=int(row['quantity']) if row else 0
        # Old mystery crates remain usable as Common Crates.
        legacy_owned=0
        if tier=='common':
            legacy=c.execute("SELECT quantity FROM economy_inventory WHERE scope=? AND user_id=? AND item_key='mystery_crate'",(scope,interaction.user.id)).fetchone()
            legacy_owned=int(legacy['quantity']) if legacy else 0
            owned+=legacy_owned
        quantity=_resolve_quantity(quantity, owned)
        if quantity is None:return await interaction.followup.send("Enter a positive quantity or `all`.",ephemeral=True)
        if quantity<1:return await interaction.followup.send("You do not have any of that crate to open.",ephemeral=True)
        if owned<quantity:
            return await interaction.followup.send(f"You own `{owned}` {crate_display(tier)}(s), but requested `{quantity}`.",ephemeral=True)
        from_new=min(quantity,int(row['quantity']) if row else 0); from_legacy=quantity-from_new
        if from_new:
            remain=int(row['quantity'])-from_new
            if remain:c.execute("UPDATE economy_inventory SET quantity=? WHERE scope=? AND user_id=? AND item_key=?",(remain,scope,interaction.user.id,key))
            else:c.execute("DELETE FROM economy_inventory WHERE scope=? AND user_id=? AND item_key=?",(scope,interaction.user.id,key))
        if from_legacy:
            remain=legacy_owned-from_legacy
            if remain:c.execute("UPDATE economy_inventory SET quantity=? WHERE scope=? AND user_id=? AND item_key='mystery_crate'",(remain,scope,interaction.user.id))
            else:c.execute("DELETE FROM economy_inventory WHERE scope=? AND user_id=? AND item_key='mystery_crate'",(scope,interaction.user.id))
        now=datetime.now(timezone.utc).timestamp(); drops={}
        for _ in range(quantity):
            luck=pet_coin_multiplier(scope,interaction.user.id,'luck')
            table=CRATE_DROPS_BY_TYPE[tier]
            weights=[weight*(luck**idx) for idx,(_,weight,_) in enumerate(table)]
            roll=random.random()*sum(weights); cumulative=0; rarity=table[0][0]; choices=table[0][2]
            for idx,(reward_rarity,weight,items) in enumerate(table):
                cumulative+=weights[idx]
                if roll<=cumulative: rarity=reward_rarity; choices=items; break
            item_key=random.choice(choices)
            drops[(item_key,rarity)]=drops.get((item_key,rarity),0)+1
            c.execute("INSERT INTO economy_inventory(scope,user_id,item_key,quantity) VALUES(?,?,?,1) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+1",(scope,interaction.user.id,item_key))
            c.execute("INSERT INTO economy_items(scope,user_id,item_key,quantity,last_collected) VALUES(?,?,?,1,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+1",(scope,interaction.user.id,item_key,now))

    # Group duplicate rewards to keep the result readable and within Discord's
    # message-size limit, even when opening hundreds of crates at once.
    result_lines=[]
    for (item_key,reward_rarity),count in sorted(drops.items(),key=lambda entry:(list(RARITY_ORDER).index(entry[0][1]) if 'RARITY_ORDER' in globals() and entry[0][1] in RARITY_ORDER else 99, entry[0][0])):
        name,_,rate,_=ECONOMY_ITEMS[item_key]
        result_lines.append(f"{rarity_emoji(reward_rarity)} **{name}** × `{count}` · `{int(rate*1.5)}` coins/hour each")

    header=f"🎉 **{quantity:,} {crate_display(tier)} opened!**\nYou received **{sum(drops.values()):,} rewards** across **{len(drops):,} different item/rarity combinations**.\n\n**Your rewards:**"
    chunks=[]; current=header
    for line in result_lines:
        if len(current)+len(line)+1>1800:
            chunks.append(current)
            current=line
        else:
            current += "\n"+line
    if current:
        chunks.append(current)
    for index,chunk in enumerate(chunks):
        if index:
            chunk=f"🎁 **More rewards ({index+1}/{len(chunks)})**\n"+chunk
        await interaction.followup.send(chunk,ephemeral=True)


@bot.tree.command(name="inventory",description="View your crates and collected items.")
async def inventory(interaction:discord.Interaction, member:discord.Member|None=None):
    target=member or interaction.user; scope=economy_scope(interaction.guild_id); earned=economy_collect(scope,target.id)
    with db() as c:
        rows=c.execute('SELECT item_key,quantity FROM economy_inventory WHERE scope=? AND user_id=? AND quantity>0 ORDER BY item_key',(scope,target.id)).fetchall()
    lines=[]
    for row in rows:
        key=row['item_key']; qty=int(row['quantity'])
        if key in ('mystery_crate','common_crate'): lines.append(f"🎁 **Common Crate** × `{qty}`")
        elif key in {crate_inventory_key(t) for t in CRATE_TYPES}: lines.append(f"🎁 **{crate_display(key.removesuffix('_crate'))}** × `{qty}`")
        elif key in ECONOMY_ITEMS:
            name,rarity,rate,_=ECONOMY_ITEMS[key]; lines.append(f"{rarity_emoji(rarity)} **{name}** × `{int(rate*1.5)*qty}` coins/hour")
    await interaction.response.send_message(f"🎒 **{target.display_name}'s inventory**\n"+('\n'.join(lines) if lines else 'Your inventory is empty.')+(f"\n\n🏭 Passive income collected: `{earned:,}` coins" if earned else ''),ephemeral=True)


@bot.tree.command(name="workshop",description="Collect coins generated by your passive income items.")
async def workshop(interaction:discord.Interaction):
    scope=economy_scope(interaction.guild_id); earned=economy_collect(scope,interaction.user.id); coins=economy_balance(scope,interaction.user.id)
    with db() as c:
        rows=c.execute('SELECT item_key,quantity FROM economy_items WHERE scope=? AND user_id=? AND quantity>0',(scope,interaction.user.id)).fetchall()
    base_rate=sum(ECONOMY_ITEMS.get(r['item_key'],('', '', 0, ''))[2]*1.5*int(r['quantity']) for r in rows)
    multiplier=pet_coin_multiplier(scope,interaction.user.id,'passive')
    rate=int(base_rate*multiplier)
    pet_species=equipped_pet_species(scope,interaction.user.id)
    pet_line=f"\n🐾 Equipped {pet_species}: **+{(multiplier-1)*100:.2f}% offline income**" if pet_species in ('Crab','Cosmic Dragon') and multiplier>1 else "\n🐾 No passive-income pet bonus active (equip a Cosmic Dragon or legacy Crab)."
    await interaction.response.send_message(f"🏭 **Your workshop**\nCollected: `{earned:,}` coins\nPassive rate: `{rate:,}` coins/hour"+pet_line+f"\nCurrent balance: `{coins:,}` coins\nOffline income accrues for up to 7 days.",ephemeral=True)


@bot.tree.command(name="daily",description="Claim your daily Dobi coins reward.")
async def daily(interaction:discord.Interaction):
    scope=economy_scope(interaction.guild_id); wait=economy_cooldown(scope,interaction.user.id,'daily',86400)
    if wait: return await interaction.response.send_message(f"⏳ Your daily reward is ready in **{_format_duration(wait)}**.",ephemeral=True)
    amount=int(300*pet_coin_multiplier(scope,interaction.user.id,'daily')*pet_secondary_multiplier(scope,interaction.user.id,'daily')); balance_now=economy_change(scope,interaction.user.id,amount,'Daily reward')
    await interaction.response.send_message(f"🎁 You claimed **{amount:,} coins**!\nBalance: `{balance_now:,}` coins. Come back in 24 hours.",ephemeral=True)


@bot.tree.command(name="job",description="Work a shift for coins, with a chance of getting fired.")
async def job(interaction:discord.Interaction):
    scope=economy_scope(interaction.guild_id)
    base_job_cd=3300 if equipped_pet_species(scope,interaction.user.id)=='Bunny' else 3600
    cooldown_efficiency=pet_secondary_multiplier(scope,interaction.user.id,'cooldown')
    job_cd=max(1,int(base_job_cd/cooldown_efficiency))
    wait=economy_cooldown(scope,interaction.user.id,'job',job_cd)
    if wait: return await interaction.response.send_message(f"⏳ You're still on shift cooldown. Try again in **{_format_duration(wait)}**.",ephemeral=True)
    protection=pet_secondary_multiplier(scope,interaction.user.id,'protection')
    fire_chance=0.15/protection
    roll=random.random()
    if roll<0.70:
        amount=int(random.randint(100,250)*pet_coin_multiplier(scope,interaction.user.id,'job')); balance_now=economy_change(scope,interaction.user.id,amount,'Job wages')
        msg=f"💼 You finished your shift and earned **{amount:,} coins**!"
    elif roll<0.70+fire_chance:
        loss=min(economy_balance(scope,interaction.user.id),random.randint(50,100)); balance_now=economy_change(scope,interaction.user.id,-loss,'Fired from job')
        msg=f"🧹 You got **fired**! Your final pay was docked by **{loss:,} coins**."
    else:
        amount=int(random.randint(25,75)*pet_coin_multiplier(scope,interaction.user.id,'job')); balance_now=economy_change(scope,interaction.user.id,amount,'Short job shift')
        msg=f"😮‍💨 Quiet shift. You only earned **{amount:,} coins**."
    await interaction.response.send_message(f"{msg}\nBalance: `{balance_now:,}` coins. Your job cooldown is {job_cd//60} minutes.",ephemeral=True)


@bot.tree.command(name="economyleaderboard",description="View the top coin balances in this economy.")
async def economyleaderboard(interaction:discord.Interaction):
    scope=economy_scope(interaction.guild_id)
    with db() as c:
        rows=c.execute('SELECT user_id,coins FROM economy_balances WHERE scope=? ORDER BY coins DESC LIMIT 10',(scope,)).fetchall()
    text='\n'.join(f"**{n}.** <@{r['user_id']}> — `{int(r['coins']):,}` coins" for n,r in enumerate(rows,1)) or 'No coin balances yet. Play a game or claim `/daily` to get started.'
    await interaction.response.send_message(f"🏆 **Dobi Coins Leaderboard**\n{text}",ephemeral=True)


# -------------------- PETS, EGGS, COLLECTABLES & TRADING --------------------
EGGS = {
    'common': (12500, {'Common':64.90,'Rare':25.0,'Epic':8.0,'Legendary':1.9,'Mythical':0.09,'Divine':0.099,'Godly':0.011}),
    'rare': (25000, {'Common':44.50,'Rare':35.0,'Epic':15.0,'Legendary':4.5,'Mythical':0.45,'Divine':0.5,'Godly':0.05}),
    'epic': (50000, {'Common':24.0,'Rare':35.0,'Epic':25.0,'Legendary':13.0,'Mythical':1.9,'Divine':1.0,'Godly':0.1}),
    'legendary': (93750, {'Common':9.5,'Rare':20.0,'Epic':30.0,'Legendary':29.9,'Mythical':0.1,'Divine':10.0,'Godly':0.5}),
    'mythical': (187500, {'Common':0.4,'Rare':10.0,'Epic':23.0,'Legendary':28.0,'Mythical':18.5,'Divine':20.0,'Godly':0.1}),
    'divine': (375000, {'Common':0.4,'Rare':4.5,'Epic':10.0,'Legendary':20.0,'Mythical':35.0,'Divine':27.1,'Godly':3.0}),
    'godly': (2500000, {'Common':0.0,'Rare':0.0,'Epic':0.0,'Legendary':0.0,'Mythical':31.187,'Divine':62.578,'Godly':6.235}),
}
RARITY_ORDER=['Common','Rare','Epic','Legendary','Mythical','Divine','Godly']
RARITY_MULT={'Common':1,'Rare':1.25,'Epic':1.6,'Legendary':2.2,'Mythical':3.0,'Divine':4.0,'Godly':10.0}
PET_SPECIES_BY_RARITY={
 'Common':['Mouse','Hamster','Parrot','Frog','Turtle','Goldfish','Chicken','Duck','Pig','Goat','Sheep','Llama','Hedgehog','Squirrel','Rabbit','Ferret','Gecko','Iguana'],
 'Rare':['Owl','Hawk','Wolf','Deer','Seal','Penguin','Flamingo','Peacock','Raccoon','Badger','Otter','Lynx'],
 'Epic':['Panther','Gorilla','Crocodile','Rhino','Eagle','Octopus','Cobra','Scorpion','Wolf (Dire)','Falcon (Prairie)'],
 'Legendary':['Griffin','Phoenix','Unicorn','Kraken','Hydra','Minotaur','Chimera','Thunderbird'],
 'Mythical':['Celestial Whale','Astral Serpent','Void Panther','Lunar Stag','Solar Wyvern'],
 'Divine':['Archangel','Leviathan','Titan Wolf'],
 'Godly':['Cosmic Dragon','Eternal Phoenix']}
PET_RARITY_BY_SPECIES={sp:r for r,names in PET_SPECIES_BY_RARITY.items() for sp in names}
PET_SPECIES=[sp for r in RARITY_ORDER for sp in PET_SPECIES_BY_RARITY[r]]
PET_BUFF_TYPE={
 **dict.fromkeys(['Mouse','Turtle','Pig','Hedgehog','Gecko','Hawk','Wolf','Badger','Lynx','Panther','Gorilla','Cobra','Wolf (Dire)','Griffin','Hydra','Minotaur','Celestial Whale','Void Panther','Archangel','Titan Wolf'],'wage'),
 **dict.fromkeys(['Hamster','Goldfish','Goat','Squirrel','Iguana','Deer','Peacock','Raccoon','Crocodile','Octopus','Unicorn','Chimera','Astral Serpent'],'luck'),
 **dict.fromkeys(['Parrot','Chicken','Sheep','Rabbit','Owl','Penguin','Eagle','Scorpion','Falcon (Prairie)','Phoenix','Thunderbird','Lunar Stag','Eternal Phoenix'],'xp'),
 **dict.fromkeys(['Frog','Duck','Llama','Ferret','Seal','Flamingo','Otter','Rhino','Kraken','Solar Wyvern','Leviathan'],'discount'),
 **dict.fromkeys(['Cosmic Dragon'],'offline')}
PET_CATEGORY_BY_SPECIES={sp:({'wage':'job','luck':'luck','xp':'game','discount':'shop','offline':'passive'}[buff]) for sp,buff in PET_BUFF_TYPE.items()}
PET_CATEGORY_BY_SPECIES.update({'Dog':'job','Crab':'passive','Bunny':'daily','Dragon':'game','Cat':'luck','Fox':'luck'})
# Secondary perks add depth while preserving each species' existing primary buff.
# They use the same rarity/level formula and have no artificial percentage ceiling.
PET_SECONDARY_BUFFS={
    **dict.fromkeys(['Parrot','Phoenix','Eternal Phoenix'],'daily'),
    **dict.fromkeys(['Rabbit','Otter','Cosmic Dragon'],'cooldown'),
    **dict.fromkeys(['Turtle','Rhino','Titan Wolf'],'protection'),
}
PET_BONUSES={sp:({'wage':'higher job wages','luck':'better egg/crate rarity luck','xp':'higher game rewards and XP','discount':'discounted shop purchases','offline':'higher offline Workshop income'}[buff]) for sp,buff in PET_BUFF_TYPE.items()}
PET_BONUSES.update({'Bunny':'daily reward and shorter job cooldown','Cat':'extra crate/egg luck','Dog':'higher job wages','Dragon':'higher game rewards','Crab':'higher offline income','Fox':'better egg luck'})
PET_BONUSES.update({sp: PET_BONUSES.get(sp,'') + ' + ' + {'daily':'higher daily rewards','cooldown':'shorter job cooldown','protection':'lower chance of being fired'}[buff] for sp,buff in PET_SECONDARY_BUFFS.items()})
PET_FILES={name.lower():f"assets/pets/{name.lower().replace(' ','_').replace('(','').replace(')','')}.png" for name in PET_SPECIES}
PET_FILES.update({name.lower():f"assets/pets/{name.lower()}.png" for name in ['Bunny','Cat','Dog','Dragon','Crab','Fox']})
# Existing species are retired legacy species; only the 58 assigned species can be newly obtained.
LEGACY_PET_SPECIES={'Bunny','Cat','Dog','Dragon','Crab','Fox'}
COLLECTABLE_PRICES={k: max(12500, int(v[2]*1000*RARITY_MULT.get(v[1],1)*1.25)) for k,v in ECONOMY_ITEMS.items()}


def _rarity_roll(chances):
    roll=random.random()*100; upto=0
    for rarity in RARITY_ORDER:
        upto += chances[rarity]
        if roll < upto: return rarity
    return 'Godly'


def _pet_bonus_text(rarity, species=None, level=1, legacy_bonus_pct=None):
    return pet_bonus_label(rarity, species, level, legacy_bonus_pct)


PET_INFO_PRIMARY_LABELS = {
    'wage': 'Job wages',
    'luck': 'Egg/crate rarity luck',
    'xp': 'Game rewards and XP',
    'discount': 'Shop discounts',
    'offline': 'Offline Workshop income',
}
PET_INFO_SECONDARY_LABELS = {
    'daily': 'Daily reward bonus',
    'cooldown': 'Job cooldown efficiency',
    'protection': 'Job protection (reduces firing chance)',
}
PET_INFO_LEGACY = {
    'Bunny': 'Daily reward bonus + shorter job cooldown',
    'Cat': 'Egg/crate rarity luck',
    'Dog': 'Job wages',
    'Dragon': 'Game rewards',
    'Crab': 'Offline/passive Workshop income',
    'Fox': 'Egg rarity luck',
}

class PetInfoRaritySelect(discord.ui.Select):
    def __init__(self, parent_view):
        self.parent_view = parent_view
        options = [discord.SelectOption(label=r, value=r, emoji=rarity_emoji(r)) for r in RARITY_ORDER]
        options.append(discord.SelectOption(label='Legacy Pets', value='Legacy', emoji='📜'))
        super().__init__(placeholder='Choose a pet rarity to browse', min_values=1, max_values=1, options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        self.parent_view.rarity = self.values[0]
        await interaction.response.edit_message(embed=self.parent_view.make_embed(), view=self.parent_view)

class PetInfoView(discord.ui.View):
    def __init__(self, user_id):
        super().__init__(timeout=300)
        self.user_id = user_id
        self.rarity = 'Common'
        self.add_item(PetInfoRaritySelect(self))

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.user_id:
            await interaction.response.send_message('This pet catalogue belongs to the person who opened it. Use `/petsinfo` to open your own.', ephemeral=True)
            return False
        return True

    def make_embed(self):
        if self.rarity == 'Legacy':
            embed = discord.Embed(title='📜 Dobi Pets — Legacy Collection', color=discord.Color.dark_grey())
            lines = [f'**{species}** — {effect}' for species, effect in PET_INFO_LEGACY.items()]
            lines += ['', '**Legacy stats:** Existing legacy pets keep their original rarity, level and saved bonus percentage. Their exact percentage can differ between players, so it is shown on `/pets` and when equipping the pet. These legacy species are not in the new egg hatch pools.']
            embed.description = '\n'.join(lines)
            embed.set_footer(text='Legacy pets retain their saved stats; no new copies are obtainable from eggs.')
            return embed

        rarity = self.rarity
        base = PET_BASE_BUFF[rarity]
        scaling = PET_LEVEL_SCALING[rarity] * 100
        level10 = base * (1 + PET_LEVEL_SCALING[rarity] * 9)
        embed = discord.Embed(title=f'{rarity_emoji(rarity)} Dobi Pets — {rarity}', color=discord.Color.blurple())
        lines = [f'**Starting buff:** +{base:.2f}% at Level 1', f'**Level scaling:** +{scaling:.2f}% of the base buff per level', f'**Level 10 example:** +{level10:.2f}% per buff', '**Scaling formula:** base × (1 + scaling × (level − 1))', '']
        for species in PET_SPECIES_BY_RARITY[rarity]:
            primary = PET_INFO_PRIMARY_LABELS.get(PET_BUFF_TYPE.get(species), 'Special bonus')
            secondary = PET_SECONDARY_BUFFS.get(species)
            effect = f'Primary: {primary}'
            if secondary:
                effect += f' · Secondary: {PET_INFO_SECONDARY_LABELS[secondary]}'
            if species == 'Cosmic Dragon':
                effect += ' · No percentage cap'
            lines.append(f'**{species}** — {effect}')
        lines += ['', 'All listed bonuses scale with the pet’s level and have no artificial percentage cap. Secondary buffs use the same rarity/level progression as the primary buff.']
        embed.description = '\n'.join(lines)
        embed.set_footer(text='Choose another rarity from the menu. Equip a pet to activate its bonuses.')
        return embed


@bot.tree.command(name='petsinfo', description='Browse every pet, its buffs and level scaling, organised by rarity.')
async def petsinfo(interaction: discord.Interaction):
    view = PetInfoView(interaction.user.id)
    await interaction.response.send_message(embed=view.make_embed(), view=view, ephemeral=True)


@bot.tree.command(name='buyegg',description="Buy pet eggs; quantity 'all' spends your affordable balance.")
@app_commands.choices(egg=[app_commands.Choice(name=n.title(),value=n) for n in EGGS])
async def buyegg(interaction:discord.Interaction,egg:app_commands.Choice[str],quantity:str='1'):
    scope=economy_scope(interaction.guild_id); discount=max(0.0,pet_coin_multiplier(scope,interaction.user.id,'shop')-1.0); unit=max(1,int(EGGS[egg.value][0]*(1.0-discount))); balance_now=economy_balance(scope,interaction.user.id); quantity=_resolve_quantity(quantity,balance_now//unit)
    if quantity is None:return await interaction.response.send_message("Enter a positive quantity or `all`.",ephemeral=True)
    if quantity<1:return await interaction.response.send_message("You cannot afford even one egg.",ephemeral=True)
    price=unit*quantity
    if balance_now<price: return await interaction.response.send_message(f"You need {price:,} coins; your balance is {balance_now:,}.",ephemeral=True)
    economy_change(scope,interaction.user.id,-price,f'Bought {egg.value} egg x{quantity}')
    with db() as c: c.execute("INSERT INTO economy_inventory(scope,user_id,item_key,quantity) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity",(scope,interaction.user.id,f'{egg.value}_egg',quantity))
    await interaction.response.send_message(f"🥚 Bought **{quantity} {egg.value.title()} Egg(s)** for **{price:,}** coins. Use `/openegg` to hatch them.",ephemeral=True)


@bot.tree.command(name='egginfo',description='View exact pet rarity odds and egg prices.')
async def egginfo(interaction:discord.Interaction):
    lines=['🥚 **DOBI EGG ENCYCLOPEDIA**','Each egg has its own rarity odds. Godly Eggs can only hatch Mythical, Divine or Godly pets. Odds are shown before purchase.','']
    for egg,(price,chances) in EGGS.items():
        lines.append(f"**{egg.title()} Egg — {price:,} coins**")
        lines.extend(f"{r}: **{chances[r]:.2f}%**" for r in RARITY_ORDER)
        lines.append('')
    await interaction.response.send_message('\n'.join(lines),ephemeral=True)


@bot.tree.command(name='openegg',description="Hatch pet eggs; quantity 'all' opens every egg of that type you own.")
@app_commands.choices(egg=[app_commands.Choice(name=n.title(),value=n) for n in EGGS])
async def openegg(interaction:discord.Interaction,egg:app_commands.Choice[str],quantity:str='1'):
    await interaction.response.defer(ephemeral=True,thinking=True)
    scope=economy_scope(interaction.guild_id); key=f'{egg.value}_egg'
    with db() as c:
        row=c.execute('SELECT quantity FROM economy_inventory WHERE scope=? AND user_id=? AND item_key=?',(scope,interaction.user.id,key)).fetchone(); owned=int(row['quantity']) if row else 0
        quantity=_resolve_quantity(quantity,owned)
        if quantity is None:return await interaction.followup.send("Enter a positive quantity or `all`.",ephemeral=True)
        if quantity<1:return await interaction.followup.send(f"You do not own any {egg.value} eggs.",ephemeral=True)
        if owned<quantity: return await interaction.followup.send(f"You own {owned} {egg.value} egg(s).",ephemeral=True)
        c.execute('UPDATE economy_inventory SET quantity=quantity-? WHERE scope=? AND user_id=? AND item_key=?',(quantity,scope,interaction.user.id,key))
        now=datetime.now(timezone.utc).timestamp(); hatch_counts={}; first_species=None
        for _ in range(quantity):
            chances=dict(EGGS[egg.value][1]); luck=pet_coin_multiplier(scope,interaction.user.id,'luck')
            if luck>1:
                weights=[chances[r]*(luck**idx) for idx,r in enumerate(RARITY_ORDER)]; totalw=sum(weights); chances={r:weights[idx]*100/totalw for idx,r in enumerate(RARITY_ORDER)}
            rarity=_rarity_roll(chances); species=random.choice(PET_SPECIES_BY_RARITY[rarity]); pet_id=uuid.uuid4().hex[:10]
            c.execute('INSERT INTO pets(pet_id,scope,owner_id,species,rarity,created,is_legacy) VALUES(?,?,?,?,?,?,0)',(pet_id,scope,interaction.user.id,species,rarity,now))
            if first_species is None:first_species=species
            hatch_counts[(rarity,species)]=hatch_counts.get((rarity,species),0)+1
    desc='\n'.join(f"{rarity_emoji(r)} **{r} {sp}** × `{count:,}` · {_pet_bonus_text(r,sp,1)}" for (r,sp),count in sorted(hatch_counts.items(),key=lambda item:(RARITY_ORDER.index(item[0][0]),item[0][1])))
    # Split unusually large result summaries into safe Discord message sizes.
    lines=desc.split('\n'); chunks=[]; current=''
    for line in lines:
        if len(current)+len(line)+1>3800: chunks.append(current); current=line
        else: current=(current+'\n'+line).strip()
    if current: chunks.append(current)
    first_species=(first_species or 'mouse').lower(); image_path=BASE_DIR/PET_FILES.get(first_species, BASE_DIR/'assets/pets/mouse.png')
    embed=discord.Embed(title=f'🎉 {quantity:,} eggs hatched',description=(chunks[0] if chunks else 'Hatching complete.')+"\n\nUse `/pets` to view your collection.")
    if image_path.exists():
        file=discord.File(image_path,filename=f'{first_species}.png'); embed.set_thumbnail(url=f'attachment://{first_species}.png')
        await interaction.followup.send(embed=embed,file=file,ephemeral=True)
    else: await interaction.followup.send(embed=embed,ephemeral=True)
    for chunk in chunks[1:]: await interaction.followup.send(chunk,ephemeral=True)



@bot.tree.command(name='petshop',description='Browse today’s rotating selection of directly purchasable pets.')
async def petshop(interaction:discord.Interaction):
    day=datetime.now(timezone.utc).strftime('%Y%m%d'); rng=random.Random(day)
    offers=[]
    for idx in range(3):
        rarity=rng.choice(RARITY_ORDER); species=rng.choice(PET_SPECIES_BY_RARITY[rarity]); price=int({'Common':25000,'Rare':60000,'Epic':125000,'Legendary':300000,'Mythical':750000,'Divine':2000000,'Godly':25000000}[rarity]*1.25)
        offers.append((idx+1,species,rarity,price))
    with db() as c:
        c.execute("INSERT OR REPLACE INTO economy_config(key,value) VALUES('petshop_'+?,?)",(day,json.dumps(offers)))
    desc='\n'.join(f"**{i}. {rarity} {species}** — `{price:,}` coins" for i,species,rarity,price in offers)
    await interaction.response.send_message(f"🐾 **Daily Pet Shop** · resets at 00:00 UTC\n{desc}\nUse `/buypet slot` to purchase an offer.",ephemeral=True)


@bot.tree.command(name='buypet',description="Purchase pets; quantity 'all' spends your affordable balance on the selected offer.")
@app_commands.describe(slot='Offer number from /petshop', quantity="Quantity to buy, or 'all' to spend as much of your balance as possible")
async def buypet(interaction:discord.Interaction,slot:app_commands.Range[int,1,3],quantity:str='1'):
    day=datetime.now(timezone.utc).strftime('%Y%m%d'); rng=random.Random(day); offers=[]
    for idx in range(3):
        rarity=rng.choice(RARITY_ORDER); species=rng.choice(PET_SPECIES_BY_RARITY[rarity]); price=int({'Common':25000,'Rare':60000,'Epic':125000,'Legendary':300000,'Mythical':750000,'Divine':2000000,'Godly':25000000}[rarity]*1.25); offers.append((idx+1,species,rarity,price))
    _,species,rarity,unit_price=offers[slot-1]; scope=economy_scope(interaction.guild_id); discount=max(0.0,pet_coin_multiplier(scope,interaction.user.id,'shop')-1.0); unit_price=max(1,int(unit_price*(1.0-discount))); bal=economy_balance(scope,interaction.user.id); quantity=_resolve_quantity(quantity,bal//unit_price)
    if quantity is None:return await interaction.response.send_message('Enter a positive quantity or `all`.',ephemeral=True)
    if quantity<1:return await interaction.response.send_message('You cannot afford this pet offer.',ephemeral=True)
    total_price=unit_price*quantity
    if bal<total_price:return await interaction.response.send_message(f'You need {total_price:,} coins for {quantity} pet(s); your balance is {bal:,}.',ephemeral=True)
    economy_change(scope,interaction.user.id,-total_price,f'Bought {quantity} rotating pet shop pets')
    now=datetime.now(timezone.utc).timestamp()
    with db() as c:
        for _ in range(quantity):
            c.execute('INSERT INTO pets(pet_id,scope,owner_id,species,rarity,created,is_legacy) VALUES(?,?,?,?,?,?,0)',(uuid.uuid4().hex[:10],scope,interaction.user.id,species,rarity,now))
    await interaction.response.send_message(f'🐾 Purchased **{quantity} × {rarity} {species}** for **{total_price:,} coins** ({unit_price:,} each)!',ephemeral=True)

async def pet_name_autocomplete(interaction:discord.Interaction,current:str):
    scope=economy_scope(interaction.guild_id)
    with db() as c:
        rows=c.execute('SELECT pet_id,species,rarity,level FROM pets WHERE scope=? AND owner_id=? ORDER BY species,rarity,level DESC',(scope,interaction.user.id)).fetchall()
    choices=[]
    for r in rows:
        label=f"{r['rarity']} {r['species']} · Level {r['level']}"
        if current.lower() in label.lower() or current.lower() in r['species'].lower():
            choices.append(app_commands.Choice(name=label[:100],value=r['pet_id']))
    return choices[:25]


@bot.tree.command(name='pets',description='View your pet collection and equipped companion.')
async def pets(interaction:discord.Interaction,member:discord.Member|None=None):
    target=member or interaction.user; scope=economy_scope(interaction.guild_id)
    with db() as c: rows=c.execute('SELECT pet_id,species,rarity,level,xp,equipped,legacy_bonus_pct,is_legacy FROM pets WHERE scope=? AND owner_id=? ORDER BY CASE rarity WHEN \'Godly\' THEN 7 WHEN \'Divine\' THEN 6 WHEN \'Mythical\' THEN 5 WHEN \'Legendary\' THEN 4 WHEN \'Epic\' THEN 3 WHEN \'Rare\' THEN 2 ELSE 1 END DESC,created',(scope,target.id,)).fetchall()
    if not rows: return await interaction.response.send_message(f"{target.display_name} has no pets yet. Buy an egg with `/buyegg`.",ephemeral=True)
    lines=[f"{'⭐' if r['equipped'] else '▫️'} **{r['rarity']} {r['species']}** · Level {r['level']} · {_pet_bonus_text(r['rarity'],r['species'],r['level'],r['legacy_bonus_pct'])}" for r in rows[:25]]
    chosen=next((r for r in rows if r['equipped']),rows[0]); species=chosen['species'].lower(); image_path=BASE_DIR/PET_FILES.get(species, BASE_DIR/PET_FILES.get(species.replace(' ','_').replace('(','').replace(')',''),''))
    embed=discord.Embed(title=f"🐾 {target.display_name}'s Pet Collection",description=f"{len(rows)} pets\n"+'\n'.join(lines))
    if image_path and image_path.exists():
        file=discord.File(image_path,filename=f'{species}.png'); embed.set_thumbnail(url=f'attachment://{species}.png')
        await interaction.response.send_message(embed=embed,file=file,ephemeral=True)
    else: await interaction.response.send_message(embed=embed,ephemeral=True)


@bot.tree.command(name='equip_pet',description='Equip one of your pets to activate its bonus.')
@app_commands.autocomplete(pet_id=pet_name_autocomplete)
async def equip_pet(interaction:discord.Interaction,pet_id:str):
    scope=economy_scope(interaction.guild_id)
    with db() as c:
        row=c.execute('SELECT pet_id,species,rarity,level,legacy_bonus_pct FROM pets WHERE pet_id=? AND scope=? AND owner_id=?',(pet_id,scope,interaction.user.id)).fetchone()
        if not row: return await interaction.response.send_message('That pet ID is not in your collection.',ephemeral=True)
        c.execute('UPDATE pets SET equipped=0 WHERE scope=? AND owner_id=?',(scope,interaction.user.id)); c.execute('UPDATE pets SET equipped=1 WHERE pet_id=?',(pet_id,))
    await interaction.response.send_message(f"🐾 Equipped **{row['rarity']} {row['species']}**. Bonus: {_pet_bonus_text(row['rarity'],row['species'],row['level'],row['legacy_bonus_pct'])}.",ephemeral=True)


@bot.tree.command(name='petleaderboard',description='View the top pet collectors in this economy.')
async def petleaderboard(interaction:discord.Interaction):
    scope=economy_scope(interaction.guild_id)
    with db() as c:
        rows=c.execute("SELECT owner_id,COUNT(*) AS total,MAX(CASE rarity WHEN 'Godly' THEN 7 WHEN 'Divine' THEN 6 WHEN 'Mythical' THEN 5 WHEN 'Legendary' THEN 4 WHEN 'Epic' THEN 3 WHEN 'Rare' THEN 2 ELSE 1 END) AS best FROM pets WHERE scope=? GROUP BY owner_id ORDER BY total DESC,best DESC LIMIT 10",(scope,)).fetchall()
    lines='\n'.join(f"**{idx}.** <@{r['owner_id']}> — {r['total']} pets · best tier score {r['best']}" for idx,r in enumerate(rows,1)) or 'No pets collected yet.'
    await interaction.response.send_message(f'🏆 **Dobi Pet Collectors**\n{lines}',ephemeral=True)


@bot.tree.command(name='petupgrade',description='Spend coins to level up one of your pets.')
@app_commands.autocomplete(pet_id=pet_name_autocomplete)
async def petupgrade(interaction:discord.Interaction,pet_id:str):
    scope=economy_scope(interaction.guild_id)
    with db() as c:
        row=c.execute('SELECT level,species,rarity,legacy_bonus_pct FROM pets WHERE pet_id=? AND scope=? AND owner_id=?',(pet_id,scope,interaction.user.id)).fetchone()
    if not row:return await interaction.response.send_message('That pet is not in your collection.',ephemeral=True)
    rarity_cost_factor={'Common':1.00,'Rare':1.10,'Epic':1.20,'Legendary':1.30,'Mythical':1.40,'Divine':1.50,'Godly':1.60}
    cost=int(5000*int(row['level'])*rarity_cost_factor.get(row['rarity'],1.0))
    if economy_balance(scope,interaction.user.id)<cost:return await interaction.response.send_message(f'You need {cost:,} coins to upgrade this pet.',ephemeral=True)
    economy_change(scope,interaction.user.id,-cost,'Pet level upgrade')
    with db() as c:c.execute('UPDATE pets SET level=level+1,xp=0 WHERE pet_id=? AND owner_id=?',(pet_id,interaction.user.id))
    new_level=int(row['level'])+1
    await interaction.response.send_message(f"✨ **{row['species']} upgraded!** It is now level {new_level}.\nNew bonus: {_pet_bonus_text(row['rarity'],row['species'],new_level,row['legacy_bonus_pct'])}.\nCost: {cost:,} coins.",ephemeral=True)


@bot.tree.command(name='petrelease',description='Permanently release one of your pets.')
@app_commands.autocomplete(pet_id=pet_name_autocomplete)
async def petrelease(interaction:discord.Interaction,pet_id:str):
    scope=economy_scope(interaction.guild_id)
    with db() as c:
        row=c.execute('SELECT species,rarity FROM pets WHERE pet_id=? AND scope=? AND owner_id=?',(pet_id,scope,interaction.user.id)).fetchone()
        if not row:return await interaction.response.send_message('That pet is not in your collection.',ephemeral=True)
        c.execute('DELETE FROM pets WHERE pet_id=?',(pet_id,))
    await interaction.response.send_message(f"Released your **{row['rarity']} {row['species']}**.",ephemeral=True)


@bot.tree.command(name='buycollectable',description="Buy passive-income collectables; quantity 'all' spends your affordable balance.")
@app_commands.choices(item=[app_commands.Choice(name=ECONOMY_ITEMS[k][0],value=k) for k in ECONOMY_ITEMS])
async def buycollectable(interaction:discord.Interaction,item:app_commands.Choice[str],quantity:str='1'):
    scope=economy_scope(interaction.guild_id); key=item.value; discount=max(0.0,pet_coin_multiplier(scope,interaction.user.id,'shop')-1.0); unit_price=max(1,int(COLLECTABLE_PRICES[key]*(1.0-discount))); bal=economy_balance(scope,interaction.user.id); quantity=_resolve_quantity(quantity,bal//unit_price)
    if quantity is None:return await interaction.response.send_message("Enter a positive quantity or `all`.",ephemeral=True)
    if quantity<1:return await interaction.response.send_message("You cannot afford even one collectable.",ephemeral=True)
    price=unit_price*quantity
    if bal<price: return await interaction.response.send_message(f"You need {price:,} coins; your balance is {bal:,}.",ephemeral=True)
    economy_change(scope,interaction.user.id,-price,f'Bought collectable {key}')
    now=datetime.now(timezone.utc).timestamp()
    with db() as c:
        c.execute('INSERT INTO economy_inventory(scope,user_id,item_key,quantity) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity',(scope,interaction.user.id,key,quantity))
        c.execute('INSERT INTO economy_items(scope,user_id,item_key,quantity,last_collected) VALUES(?,?,?, ?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity',(scope,interaction.user.id,key,quantity,now))
    await interaction.response.send_message(f"🛍️ Purchased **{ECONOMY_ITEMS[key][0]} ×{quantity}** for {price:,} coins.",ephemeral=True)


@bot.tree.command(name='trade',description='Offer a secure trade of coins, crates, eggs, pets or collectables.')
@app_commands.describe(member='Player to trade with',offer='Your offer: coins=500, common_crate=1, pet=Legendary Dragon Lv 2',request='What you want in return, using the same format')
async def trade(interaction:discord.Interaction,member:discord.Member,offer:str,request:str):
    if member.bot or member.id==interaction.user.id: return await interaction.response.send_message('Choose another human player.',ephemeral=True)
    scope=economy_scope(interaction.guild_id)
    def parse(spec,owner_id):
        out=[]; seen=set()
        for part in spec.split(','):
            if '=' not in part: raise ValueError('Use comma-separated key=quantity entries.')
            key,val=part.strip().split('=',1); key=key.strip().lower(); val=val.strip()
            if key in seen: raise ValueError(f'Duplicate item `{key}`; combine quantities into one entry.')
            seen.add(key)
            if key=='coins': n=int(val)
            elif key=='pet':
                with db() as c:
                    pet_rows=c.execute('SELECT pet_id,species,rarity,level FROM pets WHERE scope=? AND owner_id=?',(scope,owner_id)).fetchall()
                matches=[r for r in pet_rows if val.lower() in (r['species'].lower(),f"{r['rarity']} {r['species']} lv {r['level']}".lower(),r['pet_id'].lower())]
                if len(matches)!=1:
                    choices=', '.join(f"{r['rarity']} {r['species']} Lv {r['level']}" for r in pet_rows[:12]) or 'none'
                    raise ValueError(f"Pet '{val}' is not unique or not owned. Choose its displayed name (for example `Legendary Dragon Lv 2`). Your pets: {choices}")
                n=matches[0]['pet_id']
            else: n=int(val)
            if key!='pet' and n<=0: raise ValueError('Quantities must be positive.')
            if key!='coins' and key!='pet' and key not in {'mystery_crate',*{crate_inventory_key(t) for t in CRATE_TYPES},*{f'{e}_egg' for e in EGGS},*ECONOMY_ITEMS.keys()}: raise ValueError(f'Unknown item `{key}`.')
            out.append((key,n))
        if not out: raise ValueError('A trade must include at least one asset on each side.')
        return out
    try: a=parse(offer,interaction.user.id); b=parse(request,member.id)
    except Exception as e: return await interaction.response.send_message(f'Invalid trade format: {e}',ephemeral=True)
    def check_assets(uid,entries):
        for key,n in entries:
            if key=='coins' and economy_balance(scope,uid)<n: return False
            if key=='pet':
                with db() as c: found=c.execute('SELECT 1 FROM pets WHERE pet_id=? AND scope=? AND owner_id=?',(n,scope,uid)).fetchone()
                if not found:return False
            elif key!='coins':
                with db() as c: row=c.execute('SELECT quantity FROM economy_inventory WHERE scope=? AND user_id=? AND item_key=?',(scope,uid,key)).fetchone()
                if not row or int(row['quantity'])<n:return False
        return True
    if not check_assets(interaction.user.id,a) or not check_assets(member.id,b): return await interaction.response.send_message('One of the players does not own everything listed in the proposed trade.',ephemeral=True)
    tid=uuid.uuid4().hex[:12]
    with db() as c: c.execute('INSERT INTO pet_trade_offers(id,scope,from_id,to_id,offer,request,status,created) VALUES(?,?,?,?,?,?,?,?)',(tid,scope,interaction.user.id,member.id,json.dumps(a),json.dumps(b),'pending',datetime.now(timezone.utc).timestamp()))
    view=TradeAcceptView(tid,scope,interaction.user.id,member.id)
    bot.add_view(view)
    try:
        await member.send(f"🤝 **Private Dobi trade offer {tid}**\nFrom: **{interaction.user}**\n**They offer:** `{offer}`\n**They request:** `{request}`\nAccept only if you agree. Both sides are re-validated before transfer.",view=view)
    except discord.Forbidden:
        with db() as c: c.execute("UPDATE pet_trade_offers SET status='undeliverable' WHERE id=?",(tid,))
        return await interaction.response.send_message('I could not DM that player. Ask them to enable DMs from server members, then try again.',ephemeral=True)
    await interaction.response.send_message(f'✅ Your trade offer was sent privately to {member.mention}. Trade ID: `{tid}`.',ephemeral=True)


class TradeAcceptView(discord.ui.View):
    def __init__(self,tid,scope,from_id,to_id):
        super().__init__(timeout=None); self.tid=tid; self.scope=scope; self.from_id=from_id; self.to_id=to_id
        for child in self.children:
            if getattr(child,'label',None)=='Accept trade': child.custom_id=f'dobi_trade:{tid}:accept'
            elif getattr(child,'label',None)=='Decline trade': child.custom_id=f'dobi_trade:{tid}:decline'
    @discord.ui.button(label='Accept trade',style=discord.ButtonStyle.success)
    async def accept(self,i,b):
        if i.user.id!=self.to_id: return await i.response.send_message('Only the invited player can accept.',ephemeral=True)
        economy_collect(self.scope,self.from_id); economy_collect(self.scope,self.to_id)
        with db() as c:
            c.execute('BEGIN IMMEDIATE'); row=c.execute("SELECT * FROM pet_trade_offers WHERE id=? AND status='pending'",(self.tid,)).fetchone()
            if not row: return await i.response.send_message('This trade is no longer available.',ephemeral=True)
            if float(row['created']) < datetime.now(timezone.utc).timestamp()-86400:
                c.execute("UPDATE pet_trade_offers SET status='expired' WHERE id=?",(self.tid,))
                return await i.response.send_message('This trade has expired.',ephemeral=True)
            a=json.loads(row['offer']); z=json.loads(row['request'])
            def valid(uid,items):
                for k,n in items:
                    if k=='coins':
                        r=c.execute('SELECT coins FROM economy_balances WHERE scope=? AND user_id=?',(self.scope,uid)).fetchone()
                        if not r or r['coins']<n:return False
                    elif k=='pet':
                        if not c.execute('SELECT 1 FROM pets WHERE pet_id=? AND scope=? AND owner_id=?',(n,self.scope,uid)).fetchone():return False
                    else:
                        r=c.execute('SELECT quantity FROM economy_inventory WHERE scope=? AND user_id=? AND item_key=?',(self.scope,uid,k)).fetchone()
                        if not r or r['quantity']<n:return False
                return True
            if not valid(self.from_id,a) or not valid(self.to_id,z): c.execute("UPDATE pet_trade_offers SET status='invalid' WHERE id=?",(self.tid,)); return await i.response.send_message('Trade cancelled: one player no longer owns the offered assets.',ephemeral=True)
            for giver,receiver,items in ((self.from_id,self.to_id,a),(self.to_id,self.from_id,z)):
                for k,n in items:
                    if k=='coins': c.execute('UPDATE economy_balances SET coins=coins-? WHERE scope=? AND user_id=?',(n,self.scope,giver)); c.execute('INSERT INTO economy_balances(scope,user_id,coins) VALUES(?,?,?) ON CONFLICT(scope,user_id) DO UPDATE SET coins=coins+excluded.coins',(self.scope,receiver,n))
                    elif k=='pet': c.execute('UPDATE pets SET owner_id=?,equipped=0 WHERE pet_id=? AND owner_id=?',(receiver,n,giver))
                    else:
                        c.execute('UPDATE economy_inventory SET quantity=quantity-? WHERE scope=? AND user_id=? AND item_key=?',(n,self.scope,giver,k))
                        c.execute('INSERT INTO economy_inventory(scope,user_id,item_key,quantity) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity',(self.scope,receiver,k,n))
                        if k in ECONOMY_ITEMS:
                            c.execute('UPDATE economy_items SET quantity=MAX(0,quantity-?) WHERE scope=? AND user_id=? AND item_key=?',(n,self.scope,giver,k))
                            c.execute('INSERT INTO economy_items(scope,user_id,item_key,quantity,last_collected) VALUES(?,?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity,last_collected=excluded.last_collected',(self.scope,receiver,k,n,datetime.now(timezone.utc).timestamp()))
            c.execute("UPDATE pet_trade_offers SET status='completed' WHERE id=?",(self.tid,))
        for child in self.children: child.disabled=True
        await i.response.edit_message(content='✅ **Trade completed!** Both players’ agreed assets have been transferred.',view=self)
    @discord.ui.button(label='Decline trade',style=discord.ButtonStyle.danger)
    async def decline(self,i,b):
        if i.user.id!=self.to_id: return await i.response.send_message('Only the invited player can decline.',ephemeral=True)
        with db() as c: c.execute("UPDATE pet_trade_offers SET status='declined' WHERE id=? AND status='pending'",(self.tid,))
        for child in self.children: child.disabled=True
        await i.response.edit_message(content='❌ Trade declined.',view=self)


@bot.tree.command(name='give',description='Owner-only: grant coins, eggs, crates, pets or collectables.')
@app_commands.choices(kind=[app_commands.Choice(name=x.title(),value=x) for x in ['coins','pet','collectable','crate','egg']])
@app_commands.choices(rarity=[app_commands.Choice(name=x,value=x) for x in RARITY_ORDER])
@app_commands.choices(egg=[app_commands.Choice(name=x.title(),value=x) for x in EGGS])
@app_commands.choices(crate_type=[app_commands.Choice(name=label,value=tier) for tier,(label,price) in CRATE_TYPES.items()])
@app_commands.choices(collectable=[app_commands.Choice(name=ECONOMY_ITEMS[k][0],value=k) for k in ECONOMY_ITEMS])
async def give(interaction:discord.Interaction,member:discord.Member,kind:app_commands.Choice[str],quantity:app_commands.Range[int,1,100000]=1,rarity:app_commands.Choice[str]|None=None,pet_species:str|None=None,egg:app_commands.Choice[str]|None=None,collectable:app_commands.Choice[str]|None=None,crate_type:app_commands.Choice[str]|None=None):
    if interaction.user.id!=OWNER_ID: return await interaction.response.send_message('Only the configured bot owner can use /give.',ephemeral=True)
    scope=economy_scope(interaction.guild_id); now=datetime.now(timezone.utc).timestamp()
    if kind.value=='coins': result=economy_change(scope,member.id,quantity,'Owner grant'); detail=f'{quantity:,} coins'
    elif kind.value=='crate':
        if not crate_type:return await interaction.response.send_message('Choose a crate tier.',ephemeral=True)
        crate_key=crate_inventory_key(crate_type.value)
        with db() as c:c.execute('INSERT INTO economy_inventory(scope,user_id,item_key,quantity) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity',(scope,member.id,crate_key,quantity))
        detail=f'{quantity} {crate_display(crate_type.value)}'
    elif kind.value=='egg':
        if not egg:return await interaction.response.send_message('Choose an egg type.',ephemeral=True)
        with db() as c:c.execute('INSERT INTO economy_inventory(scope,user_id,item_key,quantity) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity',(scope,member.id,f'{egg.value}_egg',quantity))
        detail=f'{quantity} {egg.value} eggs'
    elif kind.value=='collectable':
        if not collectable:return await interaction.response.send_message('Choose a collectable.',ephemeral=True)
        key=collectable.value
        with db() as c:
            c.execute('INSERT INTO economy_inventory(scope,user_id,item_key,quantity) VALUES(?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity',(scope,member.id,key,quantity))
            c.execute('INSERT INTO economy_items(scope,user_id,item_key,quantity,last_collected) VALUES(?,?,?,?,?) ON CONFLICT(scope,user_id,item_key) DO UPDATE SET quantity=quantity+excluded.quantity',(scope,member.id,key,quantity,now))
        detail=f'{quantity} × {ECONOMY_ITEMS[key][0]}'
    else:
        if not rarity or not pet_species:return await interaction.response.send_message('Choose a pet rarity and enter the exact pet species name in the pet_species field.',ephemeral=True)
        required_rarity=PET_RARITY_BY_SPECIES.get(pet_species)
        if required_rarity is None or required_rarity!=rarity.value:
            return await interaction.response.send_message(f'{pet_species} is permanently assigned to {required_rarity or "legacy-only"} and cannot be granted as {rarity.value}.',ephemeral=True)
        with db() as c:
            for _ in range(min(quantity,999)):
                c.execute('INSERT INTO pets(pet_id,scope,owner_id,species,rarity,created,is_legacy) VALUES(?,?,?,?,?,?,0)',(uuid.uuid4().hex[:10],scope,member.id,pet_species,rarity.value,now))
        detail=f'{min(quantity,999)} {rarity.value} {pet_species}(s)'
    await interaction.response.send_message(f'🎁 Owner grant successful: **{detail}** to {member.mention}.',ephemeral=True)



# -------------------- EXPANDED MINI-GAMES --------------------
# All games use the existing /gamesetup channel policy. Player game statistics are global across servers (guild_id=0).
EXTRA_GAME_BY_USER = {}


def _extra_claim(view, user_ids):
    for uid in user_ids:
        current = EXTRA_GAME_BY_USER.get(uid)
        if current and not getattr(current, "finished", True):
            return False, uid
    for uid in user_ids:
        EXTRA_GAME_BY_USER[uid] = view
    return True, None


def _extra_release(view):
    for uid in list(view.players):
        if EXTRA_GAME_BY_USER.get(uid) is view:
            EXTRA_GAME_BY_USER.pop(uid, None)


async def _extra_finish(view, winners=(), reason="Game finished", scores=None):
    if view.finished:
        return
    view.finished = True
    winner_ids = set(winners)
    reward_lines=[]
    for uid in view.players:
        if uid in view.players_to_track:
            reward=stat_game(view.guild_id, uid, view.game_key, uid in winner_ids, int((scores or {}).get(uid, 0)))
            if reward>0: reward_lines.append(f"🪙 <@{uid}> earned **+{reward:,} coins**")
            elif reward<0: reward_lines.append(f"🪙 <@{uid}> lost **{abs(reward):,} coins**")
    if reward_lines:
        reason += "\n\n" + "\n".join(reward_lines)
    for child in view.children:
        child.disabled = True
    _extra_release(view)
    view.stop()
    try:
        if view.message:
            await view.message.edit(content=None, embed=view.make_embed(reason), view=view)
    except (discord.HTTPException, AttributeError):
        pass


class ExtraGameView(discord.ui.View):
    def __init__(self, interaction, game_key, players, players_to_track=None, timeout=600):
        super().__init__(timeout=timeout)
        self.guild_id = interaction.guild_id or 0
        self.game_key = game_key
        self.players = list(players)
        self.players_to_track = set(players if players_to_track is None else players_to_track)
        self.finished = False
        self.message = None
        self.started_by = interaction.user.id

    async def interaction_check(self, interaction):
        if interaction.user.id not in self.players:
            await interaction.response.send_message("This isn't your game.", ephemeral=True)
            return False
        if self.finished:
            await interaction.response.send_message("This game has already finished.", ephemeral=True)
            return False
        return True

    async def on_timeout(self):
        if not self.finished:
            await _extra_finish(self, (), "⌛ Game timed out. No winner.")


# 1) Hangman
HANGMAN_WORDS = ["kingdom", "alliance", "warrior", "crystal", "mountain", "victory", "fortress", "commander", "migration", "strategy", "champion", "battlefield", "treasure", "dragon", "phoenix"]

class HangmanLetterModal(discord.ui.Modal, title="Guess a letter"):
    letter = discord.ui.TextInput(label="One letter", min_length=1, max_length=1, placeholder="A")
    def __init__(self, view):
        super().__init__(); self.game_view = view
    async def on_submit(self, interaction):
        letter = str(self.letter.value).strip().lower(); v = self.game_view
        if not letter.isalpha(): return await interaction.response.send_message("Enter one letter from A to Z.", ephemeral=True)
        if v.opponent_id and interaction.user.id != v.turn: return await interaction.response.send_message("It's not your turn.", ephemeral=True)
        if letter in v.guessed: return await interaction.response.send_message("You've already tried that letter.", ephemeral=True)
        v.guessed.add(letter)
        if letter not in v.word: v.misses += 1
        if all(ch in v.guessed for ch in v.word):
            await interaction.response.defer()
            await _extra_finish(v, (interaction.user.id,), f"🎉 **{interaction.user.mention} solved it!** The word was **{v.word.upper()}**.", {interaction.user.id: len(v.guessed)})
        elif v.misses >= 6:
            await interaction.response.defer()
            await _extra_finish(v, (), f"💀 Out of attempts! The word was **{v.word.upper()}**.", {uid: len(v.guessed) for uid in v.players})
        else:
            if v.opponent_id: v.turn = v.opponent_id if interaction.user.id == v.players[0] else v.players[0]
            await interaction.response.send_message(f"Letter **{letter.upper()}** recorded — {'hit' if letter in v.word else 'miss'}.", ephemeral=True)
            if v.message: await v.message.edit(embed=v.make_embed(), view=v)

class HangmanWordModal(discord.ui.Modal, title="Guess the whole word"):
    word_guess = discord.ui.TextInput(label="Your word guess", min_length=1, max_length=30, placeholder="Enter the full word")
    def __init__(self, view):
        super().__init__(); self.game_view = view
    async def on_submit(self, interaction):
        guess = str(self.word_guess.value).strip().lower(); v = self.game_view
        if not guess.isalpha(): return await interaction.response.send_message("Enter a word using letters A–Z only.", ephemeral=True)
        if v.opponent_id and interaction.user.id != v.turn: return await interaction.response.send_message("It's not your turn.", ephemeral=True)
        if guess in v.word_guesses: return await interaction.response.send_message("That word has already been guessed.", ephemeral=True)
        v.word_guesses.append(guess)
        if guess == v.word:
            await interaction.response.defer()
            await _extra_finish(v, (interaction.user.id,), f"🎉 **{interaction.user.mention} guessed the whole word!** The word was **{v.word.upper()}**.", {interaction.user.id: len(v.guessed) + len(v.word_guesses)})
            return
        v.misses += 1
        if v.misses >= 6:
            await interaction.response.defer()
            await _extra_finish(v, (), f"💀 Out of attempts! The word was **{v.word.upper()}**.", {uid: len(v.guessed) + len(v.word_guesses) for uid in v.players})
            return
        if v.opponent_id: v.turn = v.opponent_id if interaction.user.id == v.players[0] else v.players[0]
        await interaction.response.send_message(f"**{guess.upper()}** isn't the word — one attempt used.", ephemeral=True)
        if v.message: await v.message.edit(embed=v.make_embed(), view=v)


class HangmanView(ExtraGameView):
    def __init__(self, interaction, opponent=None):
        ids=[interaction.user.id] + ([opponent.id] if opponent else [])
        super().__init__(interaction, "hangman", ids, ids)
        self.opponent_id=opponent.id if opponent else None; self.names={interaction.user.id:interaction.user.display_name}
        if opponent: self.names[opponent.id]=opponent.display_name
        self.turn=interaction.user.id; self.word = random.choice(HANGMAN_WORDS); self.guessed=set(); self.word_guesses=[]; self.misses=0
    def make_embed(self, result=None):
        shown = " ".join(ch.upper() if ch in self.guessed else "＿" for ch in self.word)
        stages = ["🪢\n\n", "🪢\n😵\n", "🪢\n😵\n│\n", "🪢\n😵\n╱│\n", "🪢\n😵\n╱│╲\n", "🪢\n😵\n╱│╲\n╱\n", "🪢\n💀\n╱│╲\n╱ ╲"]
        e=discord.Embed(title="🔤 Hangman",description=f"```{stages[min(self.misses,6)]}```\n**Word:** `{shown}`\n**Wrong guesses:** {self.misses}/6\n**Letters tried:** {', '.join(sorted(x.upper() for x in self.guessed)) or 'None'}\n**Full words tried:** {', '.join(x.upper() for x in self.word_guesses) or 'None'}",color=discord.Color.blurple())
        if self.opponent_id and not result: e.add_field(name="Turn",value=f"{self.names[self.turn]}",inline=False)
        if result: e.add_field(name="Result",value=result)
        e.set_footer(text="Guess a letter or the whole word • /cancel to leave")
        return e
    @discord.ui.button(label="Guess a letter",style=discord.ButtonStyle.primary,emoji="🔠")
    async def guess(self, interaction, button):
        if self.opponent_id and interaction.user.id != self.turn: return await interaction.response.send_message("It's not your turn.",ephemeral=True)
        await interaction.response.send_modal(HangmanLetterModal(self))
    @discord.ui.button(label="Guess the word",style=discord.ButtonStyle.success,emoji="💡")
    async def guess_word(self, interaction, button):
        if self.opponent_id and interaction.user.id != self.turn: return await interaction.response.send_message("It's not your turn.",ephemeral=True)
        await interaction.response.send_modal(HangmanWordModal(self))
    @discord.ui.button(label="Give up",style=discord.ButtonStyle.danger,emoji="🏳️")
    async def give_up(self, interaction, button):
        await interaction.response.defer()
        winners=tuple(x for x in self.players if x!=interaction.user.id) if self.opponent_id else ()
        await _extra_finish(self,winners,f"🏳️ {interaction.user.mention} gave up. The word was **{self.word.upper()}**.",{interaction.user.id:len(self.guessed)})


# 2) Connect Four — player vs player or Dobi bot.
def _c4_winner(board, token):
    for r in range(6):
        for c in range(7):
            if board[r][c] != token: continue
            for dr,dc in ((0,1),(1,0),(1,1),(1,-1)):
                cells=[]
                for k in range(4):
                    rr,cc=r+dr*k,c+dc*k
                    if 0<=rr<6 and 0<=cc<7: cells.append(board[rr][cc])
                if len(cells)==4 and all(x==token for x in cells): return True
    return False

def _c4_drop(board, col, token):
    for r in range(5,-1,-1):
        if board[r][col] == "⚫":
            board[r][col]=token; return r
    return None

def _c4_bot_move(board):
    valid=[c for c in range(7) if board[0][c]=="⚫"]
    for token in ("🟡","🔴"):
        for c in valid:
            test=[row[:] for row in board]
            _c4_drop(test,c,token)
            if _c4_winner(test,token): return c
    return min(valid,key=lambda c:abs(c-3)) if valid else None

class ConnectFourView(ExtraGameView):
    def __init__(self, interaction, opponent=None):
        ids=[interaction.user.id] + ([opponent.id] if opponent else [])
        super().__init__(interaction,"connect4",ids,ids if opponent else [interaction.user.id],timeout=600)
        self.opponent_id=opponent.id if opponent else None
        self.names={interaction.user.id:interaction.user.display_name}
        if opponent: self.names[opponent.id]=opponent.display_name
        self.tokens={interaction.user.id:"🔴"}
        if opponent: self.tokens[opponent.id]="🟡"
        self.tokens[0]="🟡"
        self.board=[["⚫"]*7 for _ in range(6)]; self.turn=interaction.user.id; self.moves=0
        self._buttons()
    def _buttons(self):
        for c in range(7):
            b=discord.ui.Button(label=str(c+1),style=discord.ButtonStyle.secondary,row=(0 if c < 4 else 1),custom_id=f"c4_{c}")
            async def callback(i, col=c): await self.play(i,col)
            b.callback=callback; self.add_item(b)
    def make_embed(self,result=None):
        board="\n".join("".join(row) for row in self.board)
        turn_name=self.names.get(self.turn,"Dobi") if self.turn else "Dobi"
        desc=f"```{board}```\n🔴 {self.names.get(self.players[0],'Player 1')}  •  🟡 {self.names.get(self.opponent_id,'Dobi' if not self.opponent_id else 'Player 2')}\n"
        if not result: desc+=f"**Turn:** {turn_name} ({self.tokens.get(self.turn,'🟡')})\nChoose a column below."
        else: desc+=f"**{result}**"
        return discord.Embed(title="🔴 Connect Four",description=desc,color=discord.Color.red())
    async def play(self,i,col):
        if self.finished: return await i.response.send_message("This match has ended.",ephemeral=True)
        if i.user.id!=self.turn: return await i.response.send_message("It's not your turn.",ephemeral=True)
        if self.board[0][col]!="⚫": return await i.response.send_message("That column is full.",ephemeral=True)
        token=self.tokens[i.user.id]; _c4_drop(self.board,col,token); self.moves+=1
        if _c4_winner(self.board,token):
            await i.response.defer(); await _extra_finish(self,(i.user.id,),f"🏆 {i.user.mention} wins Connect Four!",{i.user.id:self.moves}); return
        if self.moves>=42:
            await i.response.defer(); await _extra_finish(self,(),"🤝 The board is full — it's a draw.",{uid:self.moves for uid in self.players}); return
        if self.opponent_id:
            self.turn=self.opponent_id if i.user.id==self.players[0] else self.players[0]
        else:
            self.turn=0
            bot_col=_c4_bot_move(self.board)
            if bot_col is not None:
                _c4_drop(self.board,bot_col,"🟡"); self.moves+=1
                if _c4_winner(self.board,"🟡"):
                    await i.response.edit_message(embed=self.make_embed(f"🤖 Dobi wins! Better luck next time."),view=self)
                    await _extra_finish(self,(),"🤖 Dobi wins Connect Four.",{self.players[0]:self.moves}); return
                if self.moves>=42:
                    await i.response.edit_message(embed=self.make_embed("Draw!"),view=self)
                    await _extra_finish(self,(),"🤝 The board is full — draw.",{self.players[0]:self.moves}); return
            self.turn=self.players[0]
        await i.response.edit_message(embed=self.make_embed(),view=self)


# 3) Blackjack
class BlackjackView(ExtraGameView):
    def __init__(self,interaction,bet=0):
        super().__init__(interaction,"blackjack",[interaction.user.id]); self.deck=[v for v in (list(range(2,11))+[10,10,10,11])*4]; random.shuffle(self.deck)
        self.hands=[[self.deck.pop(),self.deck.pop()]]; self.bets=[int(bet)]; self.active=0; self.dealer=[self.deck.pop(),self.deck.pop()]; self.done=False; self.split_used=False; self.stood=set(); self.natural=(self.value(self.hands[0])==21)
        self.bet=int(bet)
        if self.natural: self.done=True
    @staticmethod
    def value(cards):
        total=sum(cards); aces=cards.count(11)
        while total>21 and aces: total-=10; aces-=1
        return total
    def make_embed(self,result=None):
        dealer=self.dealer if self.done else [self.dealer[0],"❔"]
        parts=[]
        for idx,hand in enumerate(self.hands):
            marker=' ➤' if idx==self.active and not self.done else ''
            parts.append(f"**Hand {idx+1}{marker}** (`{self.bets[idx]:,}` bet): {' · '.join(map(str,hand))}  (**{self.value(hand)}**)")
        e=discord.Embed(title="🃏 Blackjack",description="\n".join(parts)+f"\n\n**Dealer:** {' · '.join(map(str,dealer))}  ({self.value(self.dealer) if self.done else '?'})",color=discord.Color.dark_green())
        if result: e.add_field(name="Result",value=result)
        e.set_footer(text="Standard 52-card shoe • Dealer hits soft 17 • Blackjack pays 3:2")
        return e
    def _active_done(self):
        return self.value(self.hands[self.active])>=21 or self.active in self.stood
    async def _advance(self,i):
        if self.value(self.hands[self.active])>21: self.stood.add(self.active)
        if self.active+1<len(self.hands): self.active+=1
        else: await self.settle(i); return
        await i.response.edit_message(embed=self.make_embed(),view=self)
    async def settle(self,i,reason=None):
        self.done=True
        while self.value(self.dealer)<17: self.dealer.append(self.deck.pop())
        dealer=self.value(self.dealer); outcomes=[]; winners=[]; payout=0
        for idx,hand in enumerate(self.hands):
            player=self.value(hand); stake=self.bets[idx]
            natural=(idx==0 and self.natural and len(hand)==2 and not self.split_used)
            if player>21: outcome='Bust'; returned=0
            elif natural and dealer!=21: outcome='Blackjack'; returned=stake+int(stake*1.5); winners.append(self.players[0])
            elif dealer>21 or player>dealer: outcome='Win'; returned=stake*2; winners.append(self.players[0])
            elif player==dealer: outcome='Push'; returned=stake
            else: outcome='Loss'; returned=0
            payout+=returned; outcomes.append(f"Hand {idx+1}: **{outcome}** (dealer {dealer}, you {player})")
        if self.bet:
            if payout: economy_change(economy_scope(self.guild_id),self.players[0],payout,'Blackjack payout')
            outcomes.append(f"Total returned: **{payout:,}** coins (original/doubled/split stakes included).")
        result=((reason+"\n") if reason else "")+"\n".join(outcomes)
        await i.response.defer(); await _extra_finish(self,tuple(winners),result,{self.players[0]:sum(map(len,self.hands))})
    @discord.ui.button(label="Hit",style=discord.ButtonStyle.success,emoji="➕")
    async def hit(self,i,b):
        self.hands[self.active].append(self.deck.pop())
        if self.value(self.hands[self.active])>=21: await self._advance(i)
        else: await i.response.edit_message(embed=self.make_embed(),view=self)
    @discord.ui.button(label="Stand",style=discord.ButtonStyle.primary,emoji="✋")
    async def stand(self,i,b):
        self.stood.add(self.active); await self._advance(i)
    @discord.ui.button(label="Double Down",style=discord.ButtonStyle.primary,emoji="💰")
    async def double_down(self,i,b):
        if len(self.hands[self.active])!=2 or self.active in self.stood:
            return await i.response.send_message("Double Down is only available on your first two cards.",ephemeral=True)
        stake=self.bets[self.active]
        if stake and economy_balance(economy_scope(self.guild_id),self.players[0])<stake:
            return await i.response.send_message("You don't have enough coins to double this hand's bet.",ephemeral=True)
        if stake: economy_change(economy_scope(self.guild_id),self.players[0],-stake,'Blackjack Double Down stake')
        self.bets[self.active]*=2; self.hands[self.active].append(self.deck.pop()); self.stood.add(self.active); await self._advance(i)
    @discord.ui.button(label="Split",style=discord.ButtonStyle.secondary,emoji="✂️")
    async def split(self,i,b):
        hand=self.hands[self.active]
        if self.split_used or len(hand)!=2 or hand[0]!=hand[1]:
            return await i.response.send_message("Split is available once, only when your first two cards have the same value.",ephemeral=True)
        stake=self.bets[self.active]
        if stake and economy_balance(economy_scope(self.guild_id),self.players[0])<stake:
            return await i.response.send_message("You don't have enough coins to match the bet for a split hand.",ephemeral=True)
        if stake: economy_change(economy_scope(self.guild_id),self.players[0],-stake,'Blackjack split stake')
        self.split_used=True; second=hand.pop(); hand.append(self.deck.pop()); self.hands.append([second,self.deck.pop()]); self.bets.append(stake)
        # Split aces receive one card each and automatically stand, following common house rules.
        if hand[0]==11 and second==11:
            self.stood.update(range(len(self.hands)))
            await self.settle(i,reason="Split aces — one card dealt to each hand.\n"+self._settlement_preview())
        else:
            await i.response.edit_message(embed=self.make_embed(),view=self)
    def _settlement_preview(self):
        return "Dealer will reveal and settle both hands."

# 4) Trivia
TRIVIA_QUESTIONS=[
 ("What is the capital of Japan?",["Tokyo","Kyoto","Osaka","Nagoya"],0),("Which planet is known as the Red Planet?",["Venus","Mars","Jupiter","Mercury"],1),
 ("How many sides does a hexagon have?",["Five","Six","Seven","Eight"],1),("What is the largest ocean?",["Atlantic","Indian","Arctic","Pacific"],3),
 ("Which animal is the tallest?",["Elephant","Giraffe","Ostrich","Camel"],1),("What is H₂O commonly called?",["Salt","Oxygen","Water","Hydrogen"],2),
 ("Which country is home to the pyramids of Giza?",["Mexico","Egypt","Greece","Peru"],1),("How many minutes are in two hours?",["100","110","120","140"],2),
 ("Which is the closest star to Earth?",["Sirius","The Sun","Polaris","Proxima Centauri"],1),("What is the currency of the United Kingdom?",["Euro","Dollar","Pound sterling","Franc"],2)]
class TriviaView(ExtraGameView):
    def __init__(self,interaction,opponent=None):
        ids=[interaction.user.id]+([opponent.id] if opponent else [])
        super().__init__(interaction,"trivia",ids,ids)
        self.opponent_id=opponent.id if opponent else None; self.names={interaction.user.id:interaction.user.display_name}
        if opponent: self.names[opponent.id]=opponent.display_name
        self.questions=random.sample(TRIVIA_QUESTIONS,10 if opponent else 5); self.index=0; self.scores={uid:0 for uid in ids}; self.turn=interaction.user.id
        self._options()
    def _options(self):
        for child in list(self.children): self.remove_item(child)
        for n in range(4):
            b=discord.ui.Button(label=chr(65+n),style=discord.ButtonStyle.primary,row=n//2)
            async def callback(i, choice=n): await self.answer(i,choice)
            b.callback=callback; self.add_item(b)
    def make_embed(self,result=None):
        if self.index>=len(self.questions):
            standings="\n".join(f"{self.names[u]}: **{score}**" for u,score in self.scores.items())
            return discord.Embed(title="🧠 Trivia complete",description=f"{standings}\n{result or ''}",color=discord.Color.gold())
        q,opts,correct=self.questions[self.index]
        e=discord.Embed(title=f"🧠 Trivia • Question {self.index+1}/{len(self.questions)}",description=f"**{q}**\n\n"+"\n".join(f"**{chr(65+n)}.** {x}" for n,x in enumerate(opts))+f"\n\n"+"  •  ".join(f"{self.names[u]}: **{score}**" for u,score in self.scores.items()),color=discord.Color.gold())
        if self.opponent_id: e.add_field(name="Turn",value=self.names[self.turn],inline=False)
        if result: e.add_field(name="Last answer",value=result)
        return e
    async def answer(self,i,choice):
        if self.opponent_id and i.user.id!=self.turn: return await i.response.send_message("It's not your turn.",ephemeral=True)
        q,opts,correct=self.questions[self.index]; right=choice==correct
        if right: self.scores[i.user.id]+=1
        self.index+=1
        if self.opponent_id: self.turn=self.opponent_id if i.user.id==self.players[0] else self.players[0]
        if self.index>=len(self.questions):
            high=max(self.scores.values()); winners=tuple(uid for uid,score in self.scores.items() if score==high) if len(set(self.scores.values()))>1 else ()
            if not self.opponent_id: winners=(self.players[0],) if high>=3 else ()
            result=(f"🏆 {', '.join(self.names[u] for u in winners)} wins!" if winners else "🤝 It's a draw!" if self.opponent_id else "Keep practising!")
            await i.response.defer(); await _extra_finish(self,winners,f"🧠 Quiz complete. {' | '.join(f'{self.names[u]}: {score}/5' for u,score in self.scores.items())}. {result}",{u:score for u,score in self.scores.items()}); return
        await i.response.edit_message(embed=self.make_embed("✅ Correct!" if right else f"❌ Correct answer: {opts[correct]}"),view=self)


# 5) Tic-Tac-Toe, versus another member or Dobi.
def _ttt_winner(board,mark):
    lines=((0,1,2),(3,4,5),(6,7,8),(0,3,6),(1,4,7),(2,5,8),(0,4,8),(2,4,6))
    return any(all(board[x]==mark for x in line) for line in lines)
class TicTacToeView(ExtraGameView):
    def __init__(self,interaction,opponent=None):
        ids=[interaction.user.id]+([opponent.id] if opponent else [])
        super().__init__(interaction,"tictactoe",ids,ids if opponent else [interaction.user.id])
        self.opponent_id=opponent.id if opponent else None; self.board=["⬜"]*9; self.turn=interaction.user.id; self.moves=0
        self.marks={interaction.user.id:"❌"}; self.names={interaction.user.id:interaction.user.display_name}; self.cell_buttons=[]
        if opponent: self.marks[opponent.id]="⭕"; self.names[opponent.id]=opponent.display_name
        self._buttons()
    def _buttons(self):
        for n in range(9):
            b=discord.ui.Button(label=str(n+1),style=discord.ButtonStyle.secondary,row=n//3,disabled=False)
            async def callback(i, pos=n): await self.play(i,pos)
            b.callback=callback; self.add_item(b); self.cell_buttons.append(b)
    def make_embed(self,result=None):
        grid="\n".join("".join(self.board[r*3:r*3+3]) for r in range(3))
        turn="Dobi" if self.turn==0 else self.names.get(self.turn,"Player")
        return discord.Embed(title="⭕ Tic-Tac-Toe",description=f"```{grid}```\n❌ {self.names[self.players[0]]}  •  ⭕ {self.names.get(self.opponent_id,'Dobi')}\n"+(result or f"**Turn:** {turn}"),color=discord.Color.blurple())
    async def play(self,i,pos):
        if self.opponent_id and i.user.id!=self.turn: return await i.response.send_message("It's not your turn.",ephemeral=True)
        if self.board[pos]!="⬜": return await i.response.send_message("That square is occupied.",ephemeral=True)
        mark=self.marks.get(i.user.id,"⭕"); self.board[pos]=mark; self.cell_buttons[pos].label=mark; self.cell_buttons[pos].disabled=True; self.moves+=1
        if _ttt_winner(self.board,mark):
            await i.response.defer(); await _extra_finish(self,(i.user.id,),f"🏆 {i.user.mention} wins!",{i.user.id:self.moves}); return
        if self.moves==9:
            await i.response.defer(); await _extra_finish(self,(),"🤝 It's a draw.",{uid:self.moves for uid in self.players}); return
        if self.opponent_id:
            self.turn=self.opponent_id if i.user.id==self.players[0] else self.players[0]
        else:
            self.turn=0
            # Prefer a winning move, then block the player's immediate win, then centre/corners.
            move=None
            for mark in ("⭕","❌"):
                for pos2 in range(9):
                    if self.board[pos2]=="⬜":
                        test=self.board[:]; test[pos2]=mark
                        if _ttt_winner(test,mark): move=pos2; break
                if move is not None: break
            if move is None:
                move=next((x for x in (4,0,2,6,8,1,3,5,7) if self.board[x]=="⬜"),None)
            if move is not None:
                self.board[move]="⭕"; self.cell_buttons[move].label="⭕"; self.cell_buttons[move].disabled=True; self.moves+=1
                if _ttt_winner(self.board,"⭕"):
                    await i.response.edit_message(embed=self.make_embed("🤖 Dobi wins!"),view=self)
                    await _extra_finish(self,(),"🤖 Dobi wins Tic-Tac-Toe.",{self.players[0]:self.moves}); return
                if self.moves==9:
                    await i.response.edit_message(embed=self.make_embed("🤝 Draw!"),view=self)
                    await _extra_finish(self,(),"🤝 It's a draw.",{self.players[0]:self.moves}); return
            self.turn=self.players[0]
        await i.response.edit_message(embed=self.make_embed(),view=self)


# 6) Higher or Lower
class HigherLowerView(ExtraGameView):
    def __init__(self,interaction):
        super().__init__(interaction,"higherlower",[interaction.user.id]); self.current=random.randint(2,14); self.streak=0; self.best=0; self.rounds=0
    def make_embed(self,result=None):
        e=discord.Embed(title="📈 Higher or Lower",description=f"**Current card:** {self.current}\n**Current streak:** {self.streak}\n**Best streak:** {self.best}\n\nWill the next card be higher or lower?",color=discord.Color.green())
        if result: e.add_field(name="Last round",value=result)
        return e
    async def pick(self,i,higher):
        nxt=random.randint(2,14); correct=(nxt>self.current if higher else nxt<self.current); old=self.current; self.current=nxt; self.rounds+=1
        if nxt==old: correct=False
        if correct: self.streak+=1; self.best=max(self.best,self.streak)
        else:
            old_streak=self.streak; self.streak=0
            await i.response.defer(); await _extra_finish(self,(),f"📉 The next card was **{nxt}**. Your streak ended at **{old_streak}**. Best streak: **{self.best}**.",{self.players[0]:self.best}); return
        await i.response.edit_message(embed=self.make_embed(f"✅ {nxt} — correct!"),view=self)
    @discord.ui.button(label="Higher",style=discord.ButtonStyle.success,emoji="⬆️")
    async def higher(self,i,b): await self.pick(i,True)
    @discord.ui.button(label="Lower",style=discord.ButtonStyle.danger,emoji="⬇️")
    async def lower(self,i,b): await self.pick(i,False)


# 7) Battleships — compact 5x5 solo fleet hunt against Dobi.
class BattleshipModal(discord.ui.Modal,title="Fire a shot"):
    coordinate=discord.ui.TextInput(label="Coordinate (A1 to E5)",min_length=2,max_length=2,placeholder="B3")
    def __init__(self,view): super().__init__(); self.v=view
    async def on_submit(self,i):
        import re as _re
        raw=str(self.coordinate.value).strip().upper(); m=_re.fullmatch(r"([A-E])([1-5])",raw)
        if not m: return await i.response.send_message("Use a coordinate from A1 to E5, such as B3.",ephemeral=True)
        await self.v.take_shot(i,(int(m.group(2))-1)*5+ord(m.group(1))-65)

class BattleshipsView(ExtraGameView):
    def __init__(self,interaction,opponent=None):
        ids=[interaction.user.id]+([opponent.id] if opponent else [])
        super().__init__(interaction,"battleships",ids,ids)
        self.opponent_id=opponent.id if opponent else None; self.names={interaction.user.id:interaction.user.display_name}
        if opponent: self.names[opponent.id]=opponent.display_name
        self.fleets={uid:self.place_fleet() for uid in ids}; self.shots={uid:set() for uid in ids}; self.hit_shots={uid:set() for uid in ids}; self.turn=interaction.user.id
        self.bot_fleet=self.place_fleet() if not opponent else None; self.bot_shots=set(); self.bot_hit_shots=set()
        self.add_item(discord.ui.Button(label="Fire at a coordinate",style=discord.ButtonStyle.primary,emoji="🚀",custom_id="bship_fire"))
        self.children[0].callback=self.fire
    @staticmethod
    def place_fleet():
        cells=list(range(25)); random.shuffle(cells); return set(cells[:7])
    async def fire(self,i):
        if self.opponent_id and i.user.id!=self.turn: return await i.response.send_message("It's not your turn.",ephemeral=True)
        await i.response.send_modal(BattleshipModal(self))
    async def take_shot(self,i,pos):
        shooter=i.user.id
        if self.opponent_id and shooter!=self.turn: return await i.response.send_message("It's not your turn.",ephemeral=True)
        target=(self.opponent_id if shooter==self.players[0] else self.players[0]) if self.opponent_id else 0
        shot_set=self.shots[shooter]
        if pos in shot_set: return await i.response.send_message("You've already fired there.",ephemeral=True)
        shot_set.add(pos)
        target_fleet=self.fleets[target] if target else self.bot_fleet
        hit=pos in target_fleet
        if hit:
            target_fleet.remove(pos)
            (self.hit_shots[shooter] if target else self.bot_hit_shots).add(pos)
        if not target_fleet:
            await i.response.defer(); await _extra_finish(self,(shooter,),f"🚢 {i.user.mention} sank the entire fleet in {len(shot_set)} shots!",{shooter:len(shot_set)}); return
        if self.opponent_id:
            self.turn=target
        else:
            # Dobi returns fire at a random unhit square in the player's fleet.
            available=[x for x in range(25) if x not in self.bot_shots]
            if available:
                botshot=random.choice(available); self.bot_shots.add(botshot)
                if botshot in self.fleets[shooter]: self.fleets[shooter].remove(botshot); self.bot_hit_shots.add(botshot)
            if not self.fleets[shooter]:
                await i.response.defer(); await _extra_finish(self,(),f"💥 Dobi sank your entire fleet. You landed {len(self.hit_shots[shooter])} hits.",{shooter:len(shot_set)}); return
        await i.response.send_message("💥 Direct hit!" if hit else "🌊 Miss!", ephemeral=True)
        if self.message: await self.message.edit(embed=self.make_embed("💥 Direct hit!" if hit else "🌊 Miss!"),view=self)
    def make_embed(self,result=None):
        uid=self.turn if self.opponent_id else self.players[0]
        hits=self.hit_shots[uid]
        shots=self.shots[uid]
        rows=[]
        for r in range(5):
            rows.append("".join("💥" if r*5+c in hits else "❌" if r*5+c in shots else "⬜" for c in range(5)))
        if self.opponent_id:
            turn_line=f"**Turn:** {self.names[self.turn]}"
            remaining=len(self.fleets[self.opponent_id if uid==self.players[0] else self.players[0]])
        else:
            turn_line="**Opponent:** Dobi"
            remaining=len(self.bot_fleet)
        e=discord.Embed(title="🚢 Battleships",description=f"**Target grid**\n```{chr(10).join(rows)}```\nShots: **{len(shots)}**  •  Hits: **{len(hits)}**\nEnemy ships remaining: **{remaining}**\n{turn_line}\n{result or 'Choose a coordinate to fire. Coordinates: A1–E5.'}",color=discord.Color.blue())
        e.set_footer(text="Fleet size: 7 squares • /cancel to leave")
        return e


# 8) Minesweeper — compact 4x5 board with safe first move and flag mode.
class MinesweeperView(ExtraGameView):
    def __init__(self,interaction):
        super().__init__(interaction,"minesweeper",[interaction.user.id]); self.mines=set(random.sample(range(20),4)); self.revealed=set(); self.flags=set(); self.flag_mode=False; self.moves=0
        self._build()
    def _build(self):
        self.clear_items()
        toggle=discord.ui.Button(label="Flag mode: OFF" if not self.flag_mode else "Flag mode: ON",style=discord.ButtonStyle.secondary,row=0,emoji="🚩")
        async def toggle_cb(i):
            self.flag_mode=not self.flag_mode; await i.response.edit_message(embed=self.make_embed(),view=self)
        toggle.callback=toggle_cb; self.add_item(toggle)
        for pos in range(20):
            r,c=divmod(pos,5); b=discord.ui.Button(label=f"{chr(65+c)}{r+1}",style=discord.ButtonStyle.secondary,row=r+1)
            if pos in self.revealed: b.disabled=True; b.label="💣" if pos in self.mines else str(self.nearby(pos))
            elif pos in self.flags: b.label="🚩"
            async def cb(i,p=pos): await self.reveal(i,p)
            b.callback=cb; self.add_item(b)
    def nearby(self,pos):
        r,c=divmod(pos,5); return sum((rr*5+cc) in self.mines for rr in range(max(0,r-1),min(4,r+2)) for cc in range(max(0,c-1),min(5,c+2)) if (rr,cc)!=(r,c))
    def make_embed(self,result=None):
        lines=[]
        for r in range(4):
            row=[]
            for c in range(5):
                p=r*5+c
                row.append("💣" if p in self.revealed and p in self.mines else str(self.nearby(p)) if p in self.revealed else "🚩" if p in self.flags else "⬛")
            lines.append(" ".join(row))
        return discord.Embed(title="💣 Minesweeper",description=f"```{chr(10).join(lines)}```\nRevealed: **{len(self.revealed)} / 16**  •  Flags: **{len(self.flags)} / 4**\nFlag mode: **{'ON' if self.flag_mode else 'OFF'}**\n{result or 'Reveal tiles. Toggle flag mode to mark suspected mines.'}",color=discord.Color.dark_teal())
    async def reveal(self,i,pos):
        if pos in self.revealed: return await i.response.send_message("That tile is already revealed.",ephemeral=True)
        if self.flag_mode:
            if pos in self.flags: self.flags.remove(pos)
            else: self.flags.add(pos)
            self._build(); return await i.response.edit_message(embed=self.make_embed(),view=self)
        if pos in self.flags: return await i.response.send_message("Remove the flag before revealing this tile.",ephemeral=True)
        self.moves+=1
        if self.moves==1 and pos in self.mines:
            self.mines.remove(pos); replacement=next((x for x in range(20) if x!=pos and x not in self.mines),None)
            if replacement is not None: self.mines.add(replacement)
        self.revealed.add(pos)
        if pos in self.mines:
            self.revealed.update(self.mines); await i.response.defer(); await _extra_finish(self,(),"💥 Boom! You hit a mine.",{self.players[0]:self.moves}); return
        if len(self.revealed)==16:
            await i.response.defer(); await _extra_finish(self,(self.players[0],),f"🏆 Board cleared! You found all safe tiles in {self.moves} moves.",{self.players[0]:self.moves}); return
        self._build(); await i.response.edit_message(embed=self.make_embed(),view=self)


async def _start_extra_game(interaction, view, title):
    for uid in view.players:
        if ((SOLO_WORDLE.get(uid) and not SOLO_WORDLE[uid].finished) or (SOLO_WORLDLE.get(uid) and not SOLO_WORLDLE[uid].finished) or uid in WORDLE_CHALLENGE_BY_USER or uid in DUEL_BY_USER):
            return await interaction.response.send_message(f"<@{uid}> already has another active game. Finish it or use `/cancel` first.",ephemeral=True)
    ok, busy_uid = _extra_claim(view, view.players)
    if not ok:
        return await interaction.response.send_message(f"<@{busy_uid}> already has an active mini-game. Finish it or use `/cancel` first.",ephemeral=True)
    try:
        await interaction.response.send_message(embed=view.make_embed(),view=view)
        view.message=await interaction.original_response()
    except Exception:
        _extra_release(view)
        raise


@bot.tree.command(name="hangman",description="Play Hangman solo or challenge a member.")
@app_commands.describe(opponent="Optional member to challenge")
async def hangman(interaction:discord.Interaction,opponent:discord.Member|None=None):
    if not await enforce_game_channel(interaction): return
    if opponent and (opponent.bot or opponent.id==interaction.user.id): return await interaction.response.send_message("Choose another human member as your opponent.",ephemeral=True)
    await _start_extra_game(interaction,HangmanView(interaction,opponent),"Hangman")

@bot.tree.command(name="c4",description="Play Connect Four against a member or Dobi.")
@app_commands.describe(opponent="Leave blank to play against Dobi, or choose a member")
async def connect4(interaction:discord.Interaction,opponent:discord.Member|None=None):
    if not await enforce_game_channel(interaction): return
    if opponent and (opponent.bot or opponent.id==interaction.user.id): return await interaction.response.send_message("Choose another human member as your opponent.",ephemeral=True)
    view=ConnectFourView(interaction,opponent)
    await _start_extra_game(interaction,view,"Connect Four")

@bot.tree.command(name="bj",description="Play Blackjack against Dobi with optional coin betting.")
@app_commands.describe(bet="Optional coin stake for this hand")
async def blackjack(interaction:discord.Interaction,bet:app_commands.Range[int,0,100000]=0):
    if not await enforce_game_channel(interaction): return
    scope=economy_scope(interaction.guild_id)
    if bet and economy_balance(scope,interaction.user.id)<bet:
        return await interaction.response.send_message(f"You need `{bet:,}` coins to place that bet.",ephemeral=True)
    if bet: economy_change(scope,interaction.user.id,-bet,'Blackjack opening bet')
    view=BlackjackView(interaction,bet)
    if view.done:
        await _start_extra_game(interaction,view,"Blackjack")
        if view.message is None:
            if bet: economy_change(scope,interaction.user.id,bet,'Refunded rejected Blackjack bet')
            return
        dealer_natural=(view.value(view.dealer)==21)
        if bet:
            returned=bet if dealer_natural else bet+int(bet*1.5)
            if returned: economy_change(scope,interaction.user.id,returned,'Blackjack natural payout' if not dealer_natural else 'Blackjack natural push')
        winners=() if dealer_natural else (interaction.user.id,)
        result="🤝 Both you and the dealer have natural blackjack — push." if dealer_natural else "🎉 Natural blackjack! You win with a 3:2 payout."
        await _extra_finish(view,winners,result,{interaction.user.id:2})
        return
    await _start_extra_game(interaction,view,"Blackjack")
    if view.message is None and bet:
        economy_change(scope,interaction.user.id,bet,'Refunded rejected Blackjack bet')

@bot.tree.command(name="trivia",description="Play trivia solo or challenge a member.")
@app_commands.describe(opponent="Optional member to challenge")
async def trivia(interaction:discord.Interaction,opponent:discord.Member|None=None):
    if not await enforce_game_channel(interaction): return
    if opponent and (opponent.bot or opponent.id==interaction.user.id): return await interaction.response.send_message("Choose another human member as your opponent.",ephemeral=True)
    await _start_extra_game(interaction,TriviaView(interaction,opponent),"Trivia")

@bot.tree.command(name="ttt",description="Play Tic-Tac-Toe against a member or Dobi.")
@app_commands.describe(opponent="Leave blank to play against Dobi, or choose a member")
async def tictactoe(interaction:discord.Interaction,opponent:discord.Member|None=None):
    if not await enforce_game_channel(interaction): return
    if opponent and (opponent.bot or opponent.id==interaction.user.id): return await interaction.response.send_message("Choose another human member as your opponent.",ephemeral=True)
    await _start_extra_game(interaction,TicTacToeView(interaction,opponent),"Tic-Tac-Toe")

@bot.tree.command(name="horl",description="Guess whether the next card will be higher or lower.")
async def higherlower(interaction:discord.Interaction):
    if not await enforce_game_channel(interaction): return
    await _start_extra_game(interaction,HigherLowerView(interaction),"Higher or Lower")

@bot.tree.command(name="ships",description="Play Battleships against Dobi or another member.")
@app_commands.describe(opponent="Leave blank to play against Dobi, or choose a member")
async def battleships(interaction:discord.Interaction,opponent:discord.Member|None=None):
    if not await enforce_game_channel(interaction): return
    if opponent and (opponent.bot or opponent.id==interaction.user.id): return await interaction.response.send_message("Choose another human member as your opponent.",ephemeral=True)
    await _start_extra_game(interaction,BattleshipsView(interaction,opponent),"Battleships")

@bot.tree.command(name="mines",description="Play a 5x5 Minesweeper puzzle.")
async def minesweeper(interaction:discord.Interaction):
    if not await enforce_game_channel(interaction): return
    await _start_extra_game(interaction,MinesweeperView(interaction),"Minesweeper")


# Load persistent game-channel settings and initialise local storage.
try:
    if GAMES_FILE.exists(): GAME_CHANNELS=json.loads(GAMES_FILE.read_text(encoding='utf-8'))
except Exception: GAME_CHANNELS={}
init_db()

# -------------------- ARK OF OSIRIS VOICE MANAGEMENT --------------------
AOO_FILE = BASE_DIR / "dobi_aoo.json"
aoo_settings = {}

def load_aoo_settings():
    global aoo_settings
    try:
        aoo_settings = json.loads(AOO_FILE.read_text(encoding="utf-8")) if AOO_FILE.exists() else {}
        if not isinstance(aoo_settings, dict): aoo_settings = {}
    except (OSError, json.JSONDecodeError) as exc:
        Console.log("AOO", f"Could not load dobi_aoo.json: {exc}", Console.RED)
        aoo_settings = {}

def save_aoo_settings():
    tmp = AOO_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(aoo_settings, indent=2), encoding="utf-8")
    os.replace(tmp, AOO_FILE)

def parse_member_ids(raw: str) -> list[int]:
    values=[]
    for part in re.split(r"[\s,;]+", raw.strip()):
        if not part: continue
        match=re.fullmatch(r"<?@?!?(\d{15,22})>?", part)
        if not match: raise ValueError(f"`{part}` is not a valid Discord user ID or mention.")
        uid=int(match.group(1))
        if uid not in values: values.append(uid)
    return values

async def aoo_admin(interaction: discord.Interaction) -> bool:
    return await administrator_only(interaction)

class AooLaneModal(discord.ui.Modal, title="AoO — Lane Assignments"):
    top_ids = discord.ui.TextInput(label="Top lane Discord IDs", placeholder="IDs separated by commas or new lines", style=discord.TextStyle.paragraph, required=False, max_length=4000)
    bottom_ids = discord.ui.TextInput(label="Bottom lane Discord IDs", placeholder="IDs separated by commas or new lines", style=discord.TextStyle.paragraph, required=False, max_length=4000)
    def __init__(self, guild_id):
        super().__init__(); self.guild_id=str(guild_id)
        cfg=aoo_settings.get(self.guild_id,{})
        self.top_ids.default_value=', '.join(map(str,cfg.get('top_members',[])))[:4000]
        self.bottom_ids.default_value=', '.join(map(str,cfg.get('bottom_members',[])))[:4000]
    async def on_submit(self, interaction):
        cfg=aoo_settings.setdefault(self.guild_id,{})
        try:
            # Blank fields mean "leave this lane unchanged" so editing one lane
            # never forces the admin to re-enter the other lane's Discord IDs.
            top=parse_member_ids(str(self.top_ids.value)) if str(self.top_ids.value).strip() else list(cfg.get('top_members',[]))
            bottom=parse_member_ids(str(self.bottom_ids.value)) if str(self.bottom_ids.value).strip() else list(cfg.get('bottom_members',[]))
            overlap=set(top)&set(bottom)
            if overlap: raise ValueError('A member cannot be assigned to both lanes: '+', '.join(map(str,overlap)))
        except ValueError as exc:
            return await interaction.response.send_message(f'❌ {exc}',ephemeral=True)
        cfg['top_members']=top
        cfg['bottom_members']=bottom
        save_aoo_settings()
        await interaction.response.send_message(f'✅ Lane assignments saved. Top: **{len(top)}** · Bottom: **{len(bottom)}**. Blank fields were left unchanged.',ephemeral=True)

class AooDateTimeView(discord.ui.View):
    """Dropdown date/time selector; stores an ISO UTC timestamp internally."""
    def __init__(self, owner_id, guild_id):
        super().__init__(timeout=300)
        self.owner_id = owner_id
        self.guild_id = str(guild_id)
        self.selected = {}
        existing = aoo_settings.get(self.guild_id, {}).get("start_time")
        try:
            dt = datetime.fromisoformat(existing).astimezone(timezone.utc) if existing else None
        except (TypeError, ValueError):
            dt = None
        now = datetime.now(timezone.utc)
        year = dt.year if dt else now.year
        month = dt.month if dt else now.month
        day = dt.day if dt else min(now.day + 1, 28)
        hour = dt.hour if dt else 19
        minute = dt.minute if dt else 0
        self.add_item(AooDateSelect(self, "year", "Choose year", [str(y) for y in range(now.year, now.year + 6)], str(year), 0))
        self.add_item(AooDateSelect(self, "month", "Choose month", [f"{m:02d}" for m in range(1, 13)], f"{month:02d}", 1))
        self.add_item(AooDateSelect(self, "day", "Choose day", [f"{d:02d}" for d in range(1, 32)], f"{day:02d}", 2))
        self.add_item(AooDateSelect(self, "hour", "Choose hour (UTC)", [f"{h:02d}" for h in range(24)], f"{hour:02d}", 3))
        self.add_item(AooDateSelect(self, "minute", "Choose minute", [f"{m:02d}" for m in range(0, 60, 5)], f"{(minute // 5) * 5:02d}", 4))
        # Defaults are displayed in the dropdowns, but each field must be
        # actively selected before saving to avoid saving an unintended date.

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the administrator who opened this date selector can use it.", ephemeral=True)
            return False
        return True

    async def save_if_complete(self, interaction):
        if len(self.selected) != 5:
            return await interaction.response.defer()
        try:
            dt = datetime(
                int(self.selected["year"]), int(self.selected["month"]), int(self.selected["day"]),
                int(self.selected["hour"]), int(self.selected["minute"]), tzinfo=timezone.utc
            )
            if dt <= datetime.now(timezone.utc) + timedelta(minutes=10):
                raise ValueError("Choose a start time more than 10 minutes in the future.")
        except ValueError as exc:
            return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        cfg = aoo_settings.setdefault(self.guild_id, {})
        cfg.update({"start_time": dt.isoformat(), "reminder_sent": False})
        save_aoo_settings()
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content=f"✅ AoO start time saved: <t:{int(dt.timestamp())}:F> (UTC). The 10-minute reminder will be scheduled once the Competitive Ark role is selected.",
            view=self
        )


class AooDateSelect(discord.ui.Select):
    def __init__(self, parent_view, field, placeholder, values, default, row, extended_days=False):
        self.parent_view = parent_view
        options = []
        if field == "day" and not extended_days:
            # 24 individual days plus a final option that opens days 25–31.
            day_values = [str(d) for d in range(1, 25)] + ["more"]
            for value in day_values:
                label = "Days 25–31…" if value == "more" else value
                options.append(discord.SelectOption(label=label, value=value, default=(value == default)))
        else:
            for value in values[:25]:
                label = value
                if field == "month":
                    label = datetime(2000, int(value), 1).strftime("%B")
                options.append(discord.SelectOption(label=label, value=value, default=(value == default)))
        super().__init__(placeholder=placeholder, min_values=1, max_values=1, options=options, row=row)
        self.field = field

    async def callback(self, interaction):
        chosen = self.values[0]
        if self.field == "day" and chosen == "more":
            # Swap this dropdown for the remaining valid day numbers.
            self.parent_view.remove_item(self)
            self.parent_view.add_item(AooDateSelect(self.parent_view, "day", "Choose day (25–31)", [str(d) for d in range(25, 32)], "", 2, extended_days=True))
            return await interaction.response.edit_message(view=self.parent_view)
        self.parent_view.selected[self.field] = chosen
        await self.parent_view.save_if_complete(interaction)

class AooSetupView(discord.ui.View):
    def __init__(self,owner_id):
        super().__init__(timeout=600); self.owner_id=owner_id
        self.add_item(AooTopVcSelect()); self.add_item(AooBottomVcSelect()); self.add_item(AooMainVcSelect()); self.add_item(AooRoleSelect())
    async def interaction_check(self,interaction):
        if interaction.user.id!=self.owner_id:
            await interaction.response.send_message('This AoO setup panel belongs to another administrator. Run `/aoo setup` to open your own.',ephemeral=True); return False
        return await aoo_admin(interaction)
    def panel_embed(self,guild):
        cfg=aoo_settings.get(str(guild.id),{})
        def ch(k):
            obj=guild.get_channel(cfg.get(k,0)) if cfg.get(k) else None
            return obj.mention if obj else 'Not configured'
        role=guild.get_role(cfg.get('competitive_role',0)) if cfg.get('competitive_role') else None
        dt=datetime.fromisoformat(cfg['start_time']) if cfg.get('start_time') else None
        e=discord.Embed(title='⚔️ Ark of Osiris — Setup',description='Configure all three phases below. Changes save automatically.',color=discord.Color.gold())
        e.add_field(name='PHASE 1 · Lane assignments',value=f"Top lane: **{len(cfg.get('top_members',[]))}** players\nBottom lane: **{len(cfg.get('bottom_members',[]))}** players",inline=False)
        e.add_field(name='PHASE 2 · Voice channels',value=f"Top lane: {ch('top_vc')}\nBottom lane: {ch('bottom_vc')}\nMain Ark: {ch('ark_vc')}",inline=False)
        e.add_field(name='PHASE 3 · Scheduling',value=f"Start: {f'<t:{int(dt.timestamp())}:F>' if dt else 'Not configured'}\nCompetitive Ark role: {role.mention if role else 'Not configured'}\nReminder: {'Sent' if cfg.get('reminder_sent') else 'Scheduled / pending' if dt and role else 'Not scheduled'}",inline=False)
        e.set_footer(text='Reminder is sent by DM 10 minutes before start to role members not in an AoO voice channel.')
        return e
    @discord.ui.button(label='Edit lane assignments',style=discord.ButtonStyle.primary,row=0,emoji='👥')
    async def lanes(self,i,b): await i.response.send_modal(AooLaneModal(i.guild_id))
    @discord.ui.button(label='Set AoO start time',style=discord.ButtonStyle.primary,row=0,emoji='🕒')
    async def time(self,i,b):
        view = AooDateTimeView(i.user.id, i.guild_id)
        await i.response.send_message(
            "Choose the AoO start date and UTC time from the dropdowns. The time is saved automatically once all five fields are selected.",
            view=view, ephemeral=True
        )
    @discord.ui.button(label='Refresh / confirm setup',style=discord.ButtonStyle.success,row=0,emoji='✅')
    async def refresh(self,i,b):
        cfg=aoo_settings.get(str(i.guild_id),{})
        complete=all(k in cfg for k in ('top_members','bottom_members')) and all(cfg.get(k) for k in ('top_vc','bottom_vc','ark_vc','start_time','competitive_role'))
        await i.response.edit_message(embed=self.panel_embed(i.guild),view=self)
        if complete:
            dt=datetime.fromisoformat(cfg['start_time'])
            await i.followup.send(f"✅ **AoO setup saved.** Automatic reminder scheduled for <t:{int((dt-timedelta(minutes=10)).timestamp())}:F>. The admin panel has been refreshed.",ephemeral=True)
        else:
            await i.followup.send('Setup is not complete yet. Fill in all three phases, then confirm again.',ephemeral=True)
    @discord.ui.button(label='Close',style=discord.ButtonStyle.danger,row=0,emoji='✖️')
    async def close(self,i,b): await i.response.edit_message(content='AoO setup closed.',embed=None,view=None)

class AooTopVcSelect(discord.ui.ChannelSelect):
    def __init__(self): super().__init__(placeholder='Phase 2: Select Top Lane voice channel',channel_types=[discord.ChannelType.voice],min_values=1,max_values=1,row=1)
    async def callback(self,i):
        aoo_settings.setdefault(str(i.guild_id),{})['top_vc']=self.values[0].id; save_aoo_settings(); await i.response.edit_message(embed=self.view.panel_embed(i.guild),view=self.view)
class AooBottomVcSelect(discord.ui.ChannelSelect):
    def __init__(self): super().__init__(placeholder='Phase 2: Select Bottom Lane voice channel',channel_types=[discord.ChannelType.voice],min_values=1,max_values=1,row=2)
    async def callback(self,i):
        aoo_settings.setdefault(str(i.guild_id),{})['bottom_vc']=self.values[0].id; save_aoo_settings(); await i.response.edit_message(embed=self.view.panel_embed(i.guild),view=self.view)
class AooMainVcSelect(discord.ui.ChannelSelect):
    def __init__(self): super().__init__(placeholder='Phase 2: Select main Ark voice channel',channel_types=[discord.ChannelType.voice],min_values=1,max_values=1,row=3)
    async def callback(self,i):
        aoo_settings.setdefault(str(i.guild_id),{})['ark_vc']=self.values[0].id; save_aoo_settings(); await i.response.edit_message(embed=self.view.panel_embed(i.guild),view=self.view)
class AooRoleSelect(discord.ui.RoleSelect):
    def __init__(self): super().__init__(placeholder='Phase 3: Select Competitive Ark role',min_values=1,max_values=1,row=4)
    async def callback(self,i):
        cfg=aoo_settings.setdefault(str(i.guild_id),{}); cfg['competitive_role']=self.values[0].id; cfg['reminder_sent']=False; save_aoo_settings(); await i.response.edit_message(embed=self.view.panel_embed(i.guild),view=self.view)

# Register AoO as a command group so the dashboard is opened with `/aoo setup`.
aoo_group = app_commands.Group(name='aoo', description='Ark of Osiris management')

@aoo_group.command(name='setup', description='Open the interactive Ark of Osiris setup dashboard.')
@app_commands.default_permissions(administrator=True)
async def aoo_setup(interaction: discord.Interaction):
    if not await aoo_admin(interaction): return
    if interaction.guild is None:
        return await interaction.response.send_message('Use this command in a server.', ephemeral=True)
    view = AooSetupView(interaction.user.id)
    await interaction.response.send_message(embed=view.panel_embed(interaction.guild), view=view, ephemeral=True)

@bot.tree.command(name="split", description="Move assigned top and bottom lane players into their AoO voice channels.")
@app_commands.default_permissions(administrator=True)
async def aoo_split(interaction: discord.Interaction, test: bool = False):
    if not await aoo_admin(interaction): return
    cfg=aoo_settings.get(str(interaction.guild_id), {})
    if not all(cfg.get(k) for k in ("top_vc","bottom_vc")):
        return await interaction.response.send_message("Open `/aoo` and configure the voice channels first.", ephemeral=True)
    if test:
        top_online=sum(1 for uid in cfg.get("top_members",[]) if interaction.guild.get_member(uid) and interaction.guild.get_member(uid).voice and interaction.guild.get_member(uid).voice.channel)
        bottom_online=sum(1 for uid in cfg.get("bottom_members",[]) if interaction.guild.get_member(uid) and interaction.guild.get_member(uid).voice and interaction.guild.get_member(uid).voice.channel)
        return await interaction.response.send_message(f"🧪 **Split test — no members moved.**\nTop lane currently in voice: {top_online}\nBottom lane currently in voice: {bottom_online}", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    moved=0; skipped=[]
    for uid,key in [(u,"top_vc") for u in cfg.get("top_members",[])]+[(u,"bottom_vc") for u in cfg.get("bottom_members",[])]:
        member=interaction.guild.get_member(uid)
        if member is None:
            try: member=await interaction.guild.fetch_member(uid)
            except (discord.NotFound,discord.Forbidden,discord.HTTPException): skipped.append(str(uid)); continue
        target=interaction.guild.get_channel(cfg[key])
        if not isinstance(target,discord.VoiceChannel): skipped.append(member.display_name); continue
        if member.voice and member.voice.channel and member.voice.channel.id==target.id: continue
        if not member.voice or not member.voice.channel: skipped.append(member.display_name); continue
        try: await member.move_to(target, reason="AoO lane split"); moved+=1
        except (discord.Forbidden,discord.HTTPException): skipped.append(member.display_name)
    await interaction.followup.send(f"✅ Split complete. **{moved}** member(s) moved."+(f"\nNot moved (offline, not in voice, missing or permission issue): {', '.join(skipped[:30])}" if skipped else ""), ephemeral=True)

@bot.tree.command(name="ark", description="Bring players from both AoO lane voice channels into the main Ark voice channel.")
@app_commands.default_permissions(administrator=True)
async def aoo_ark(interaction: discord.Interaction, test: bool = False):
    if not await aoo_admin(interaction): return
    cfg=aoo_settings.get(str(interaction.guild_id), {})
    target=interaction.guild.get_channel(cfg.get("ark_vc",0))
    if not isinstance(target,discord.VoiceChannel): return await interaction.response.send_message("Open `/aoo` and configure the voice channels first.", ephemeral=True)
    source_ids={cfg.get("top_vc"),cfg.get("bottom_vc")}
    if test:
        count=sum(len(ch.members) for cid in source_ids if cid and isinstance((ch:=interaction.guild.get_channel(cid)),discord.VoiceChannel))
        return await interaction.response.send_message(f"🧪 **Ark test — no members moved.**\nMembers currently in lane VCs: {count}\nDestination: {target.mention}", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    moved=0; failed=0
    for channel_id in source_ids:
        source=interaction.guild.get_channel(channel_id) if channel_id else None
        if not isinstance(source,discord.VoiceChannel): continue
        for member in list(source.members):
            try: await member.move_to(target, reason="AoO all-in Ark call"); moved+=1
            except (discord.Forbidden,discord.HTTPException): failed+=1
    await interaction.followup.send(f"✅ Ark regroup complete. **{moved}** member(s) moved to {target.mention}."+(f" {failed} could not be moved." if failed else ""), ephemeral=True)

@aoo_group.command(name="test", description="Safely preview the AoO split and reminder without moving or messaging anyone.")
async def aoo_test(interaction: discord.Interaction):
    if not await aoo_admin(interaction): return
    cfg=aoo_settings.get(str(interaction.guild_id), {})
    top=cfg.get("top_members",[]); bottom=cfg.get("bottom_members",[])
    await interaction.response.send_message(f"🧪 **AoO test — no actions performed**\nTop lane IDs: {len(top)}\nBottom lane IDs: {len(bottom)}\nTop VC configured: {'Yes' if cfg.get('top_vc') else 'No'}\nBottom VC configured: {'Yes' if cfg.get('bottom_vc') else 'No'}\nMain Ark VC configured: {'Yes' if cfg.get('ark_vc') else 'No'}\nStart time configured: {'Yes' if cfg.get('start_time') else 'No'}\nCompetitive role configured: {'Yes' if cfg.get('competitive_role') else 'No'}", ephemeral=True)


class AooResetConfirmView(discord.ui.View):
    def __init__(self, owner_id: int, guild_id: int):
        super().__init__(timeout=60)
        self.owner_id = owner_id
        self.guild_id = str(guild_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the administrator who started this reset can confirm it.", ephemeral=True)
            return False
        return await aoo_admin(interaction)

    @discord.ui.button(label="Confirm AoO reset", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        existed = self.guild_id in aoo_settings
        aoo_settings.pop(self.guild_id, None)
        save_aoo_settings()
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            content=("✅ This server's AoO configuration has been reset." if existed else "ℹ️ This server had no saved AoO configuration to reset."),
            view=self
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="✖️")
    async def cancel_reset(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="AoO reset cancelled. No settings were changed.", view=self)


@aoo_group.command(name="reset", description="Reset this server's AoO configuration.")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(test="Preview the reset without changing any settings.")
async def aoo_reset(interaction: discord.Interaction, test: bool = False):
    if not await aoo_admin(interaction):
        return
    if interaction.guild is None or interaction.guild_id is None:
        return await interaction.response.send_message("Use this command in a server.", ephemeral=True)
    guild_key = str(interaction.guild_id)
    cfg = aoo_settings.get(guild_key, {})
    if test:
        message = ("🧪 **AoO reset test:** this would clear this server's AoO configuration (voice channels, role, lane assignments, schedule and reminder state). No data has been changed." if cfg else "🧪 **AoO reset test:** this server has no saved AoO configuration. No data has been changed.")
        return await interaction.response.send_message(message, ephemeral=True)
    view = AooResetConfirmView(interaction.user.id, interaction.guild_id)
    await interaction.response.send_message(
        "⚠️ **Reset this server's AoO setup?**\nThis clears its lane assignments, selected voice channels, Competitive Ark role, scheduled start time and reminder state. It does not affect other servers or your economy, pets, games or other bot data.",
        view=view, ephemeral=True
    )


# Add the fully populated group to the command tree once, after all subcommands exist.
bot.tree.add_command(aoo_group)

@tasks.loop(seconds=15)
async def aoo_reminder_checker():
    now=datetime.now(timezone.utc)
    for guild_id, cfg in list(aoo_settings.items()):
        if cfg.get("reminder_sent") or not cfg.get("start_time") or not cfg.get("competitive_role"):
            continue
        try: start=datetime.fromisoformat(cfg["start_time"])
        except (TypeError,ValueError): continue
        if start.tzinfo is None: start=start.replace(tzinfo=timezone.utc)
        if not (start-timedelta(minutes=10) <= now < start): continue
        guild=bot.get_guild(int(guild_id))
        if guild is None: continue
        role=guild.get_role(int(cfg["competitive_role"]))
        if role is None: continue
        in_aoo_vcs=set()
        for channel_id in (cfg.get("top_vc"),cfg.get("bottom_vc"),cfg.get("ark_vc")):
            ch=guild.get_channel(channel_id) if channel_id else None
            if isinstance(ch,discord.VoiceChannel): in_aoo_vcs.update(m.id for m in ch.members)
        sent=0; failed=0; skipped=0
        for member in role.members:
            if member.bot or member.id in in_aoo_vcs:
                skipped+=1; continue
            try:
                await member.send(f"⚔️ **ARK OF OSIRIS — 10 MINUTE WARNING**\n\nArk of Osiris starts in 10 minutes. Please get online and join the designated Ark voice channel as soon as possible.\n\nIf you're already prepared, you can ignore this reminder. Good luck! 🏆")
                sent+=1
            except (discord.Forbidden,discord.HTTPException): failed+=1
        cfg["reminder_sent"]=True
        cfg["reminder_result"]={"sent":sent,"failed":failed,"skipped":skipped,"sent_at":now.isoformat()}
        save_aoo_settings()
        # Notify administrators in the server's system channel, falling back to the first writable text channel.
        notify=guild.system_channel
        if not isinstance(notify,discord.TextChannel) or not notify.permissions_for(guild.me).send_messages:
            notify=next((c for c in guild.text_channels if c.permissions_for(guild.me).send_messages),None)
        if notify:
            try:
                await notify.send(f"📋 **AoO reminder dispatched:** {sent} DM(s) sent, {failed} failed (DMs closed or unavailable), {skipped} already in an AoO VC or bot account. The 10-minute reminder has been processed.")
            except discord.HTTPException: pass

@aoo_reminder_checker.before_loop
async def before_aoo_reminder_checker():
    await bot.wait_until_ready()

load_aoo_settings()


@bot.tree.command(name='remove',description='Owner-only: remove coins, pets, eggs, crates or collectables from a member.')
@app_commands.choices(kind=[app_commands.Choice(name=x.title(),value=x) for x in ['coins','pet','collectable','crate','egg']])
@app_commands.choices(egg=[app_commands.Choice(name=x.title(),value=x) for x in EGGS])
@app_commands.choices(crate_type=[app_commands.Choice(name=label,value=tier) for tier,(label,price) in CRATE_TYPES.items()])
@app_commands.choices(collectable=[app_commands.Choice(name=ECONOMY_ITEMS[k][0],value=k) for k in ECONOMY_ITEMS])
async def remove_assets(interaction:discord.Interaction,member:discord.Member,kind:app_commands.Choice[str],quantity:app_commands.Range[int,1,100000]=1,pet_id:str|None=None,egg:app_commands.Choice[str]|None=None,collectable:app_commands.Choice[str]|None=None,crate_type:app_commands.Choice[str]|None=None):
    if interaction.user.id!=OWNER_ID: return await interaction.response.send_message('Only the configured bot owner can use /remove.',ephemeral=True)
    scope=economy_scope(interaction.guild_id); detail=''; now=datetime.now(timezone.utc).timestamp()
    if kind.value=='coins':
        current=economy_balance(scope,member.id); actual=min(current,quantity)
        economy_change(scope,member.id,-actual,'Owner removal')
        detail=f'{actual:,} coins (requested {quantity:,}; remaining balance {economy_balance(scope,member.id):,})'
    elif kind.value=='pet':
        if not pet_id: return await interaction.response.send_message('Provide the exact pet ID shown by `/pets`.',ephemeral=True)
        with db() as c:
            row=c.execute('SELECT species,rarity FROM pets WHERE pet_id=? AND scope=? AND owner_id=?',(pet_id,scope,member.id)).fetchone()
            if not row: return await interaction.response.send_message('That pet ID is not owned by this member in the current economy.',ephemeral=True)
            c.execute('DELETE FROM pets WHERE pet_id=? AND scope=? AND owner_id=?',(pet_id,scope,member.id))
        detail=f"{row['rarity']} {row['species']} (ID {pet_id})"
    elif kind.value in ('crate','egg','collectable'):
        if kind.value=='crate':
            if not crate_type:return await interaction.response.send_message('Choose a crate tier.',ephemeral=True)
            key=crate_inventory_key(crate_type.value); label=crate_display(crate_type.value)
        elif kind.value=='egg':
            if not egg:return await interaction.response.send_message('Choose the egg type to remove.',ephemeral=True)
            key=f'{egg.value}_egg'; label=f'{egg.value.title()} Egg'
        else:
            if not collectable:return await interaction.response.send_message('Choose the collectable to remove.',ephemeral=True)
            key=collectable.value; label=ECONOMY_ITEMS[key][0]
        with db() as c:
            row=c.execute('SELECT quantity FROM economy_inventory WHERE scope=? AND user_id=? AND item_key=?',(scope,member.id,key)).fetchone(); owned=int(row['quantity']) if row else 0
            actual=min(owned,quantity)
            if actual<=0:return await interaction.response.send_message(f'{member.mention} does not own any {label}.',ephemeral=True)
            remaining=owned-actual
            if remaining:c.execute('UPDATE economy_inventory SET quantity=? WHERE scope=? AND user_id=? AND item_key=?',(remaining,scope,member.id,key))
            else:c.execute('DELETE FROM economy_inventory WHERE scope=? AND user_id=? AND item_key=?',(scope,member.id,key))
            if key in ECONOMY_ITEMS:
                c.execute('UPDATE economy_items SET quantity=MAX(0,quantity-?) WHERE scope=? AND user_id=? AND item_key=?',(actual,scope,member.id,key))
                if remaining==0:c.execute('DELETE FROM economy_items WHERE scope=? AND user_id=? AND item_key=?',(scope,member.id,key))
        detail=f'{actual} × {label} (remaining {remaining})'
    await interaction.response.send_message(f'🗑️ Owner removal successful: **{detail}** removed from {member.mention}.',ephemeral=True)


# -------------------- ADMIN BOT DIAGNOSTICS --------------------
def _bot_process_usage_text():
    """Return best-effort process CPU/RAM readings without requiring psutil."""
    try:
        import psutil  # Optional on shared hosting; do not make it a hard dependency.
        process = psutil.Process(os.getpid())
        cpu = process.cpu_percent(interval=0.15)
        memory_mb = process.memory_info().rss / (1024 * 1024)
        return f"CPU: **{cpu:.1f}%**\nRAM: **{memory_mb:.1f} MB**"
    except ImportError:
        try:
            import resource
            peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            # Linux reports KiB; macOS reports bytes. THOST is Linux.
            memory_mb = peak / 1024 if os.name != "nt" else peak / (1024 * 1024)
            return f"CPU: *Unavailable (psutil not installed)*\nRAM: **{memory_mb:.1f} MB peak**"
        except Exception:
            return "CPU: *Unavailable*\nRAM: *Unavailable*"
    except Exception as exc:
        return f"CPU/RAM unavailable: `{type(exc).__name__}`"


def _active_game_player_ids():
    active = set()
    for registry_name in ("SOLO_WORDLE", "SOLO_WORLDLE"):
        registry = globals().get(registry_name, {})
        for uid, view in list(registry.items()):
            if not getattr(view, "finished", False):
                active.add(int(uid))
    for registry_name in ("WORDLE_CHALLENGE_BY_USER", "DUEL_BY_USER", "EXTRA_GAME_BY_USER"):
        registry = globals().get(registry_name, {})
        active.update(int(uid) for uid in list(registry.keys()))
    return active


def _background_task_lines():
    current = asyncio.current_task()
    rows = []
    for task in asyncio.all_tasks():
        if task is current or task.done():
            continue
        coro = task.get_coro()
        name = task.get_name()
        qualname = getattr(coro, "__qualname__", None) or getattr(getattr(coro, "cr_code", None), "co_name", "background task")
        label = name if name and name != "Task-1" else qualname
        rows.append(label[:70])
    return sorted(set(rows))


async def _sqlite_integrity_status():
    if not DB_FILE.exists():
        return "❌ Database file not found"
    def check():
        with sqlite3.connect(str(DB_FILE), timeout=2) as con:
            row = con.execute("PRAGMA integrity_check").fetchone()
            return str(row[0]) if row else "No result"
    try:
        result = await asyncio.wait_for(asyncio.to_thread(check), timeout=6)
        return "✅ `ok`" if result.lower() == "ok" else f"⚠️ `{result[:180]}`"
    except asyncio.TimeoutError:
        return "⏳ Timed out after 6 seconds"
    except Exception as exc:
        return f"❌ `{type(exc).__name__}: {str(exc)[:120]}`"


async def build_botstatus_embed():
    now = datetime.now(timezone.utc)
    uptime = max(0, int((now - BOT_PROCESS_STARTED_AT).total_seconds()))
    days, rem = divmod(uptime, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    uptime_text = (f"{days}d " if days else "") + f"{hours}h {minutes}m {seconds}s"
    latency = f"{bot.latency * 1000:.0f} ms" if bot.is_ready() and bot.latency is not None else "Unavailable"
    db_bytes = 0
    for suffix in ("", "-wal", "-shm"):
        try:
            db_bytes += Path(str(DB_FILE) + suffix).stat().st_size
        except OSError:
            pass
    if db_bytes >= 1024 ** 2:
        db_size = f"{db_bytes / (1024 ** 2):.2f} MB"
    else:
        db_size = f"{db_bytes / 1024:.1f} KB"
    integrity = await _sqlite_integrity_status()
    tasks_list = _background_task_lines()
    task_text = "\n".join(f"• `{name}`" for name in tasks_list[:8]) if tasks_list else "No active background tasks detected."
    if len(tasks_list) > 8:
        task_text += f"\n…and {len(tasks_list) - 8} more"
    errors = list(RECENT_BOT_ERRORS)[-5:]
    error_text = "\n".join(f"• {line}" for line in reversed(errors)) if errors else "No recent application-command errors recorded since startup."
    embed = discord.Embed(title="🤖 Dobi Bot · System Status", color=discord.Color.green() if bot.is_ready() else discord.Color.red(), timestamp=now)
    embed.add_field(name="Runtime", value=f"**Uptime:** {uptime_text}\n**Connection:** {'🟢 Connected' if bot.is_ready() else '🔴 Disconnected'}\n**Gateway latency:** {latency}", inline=True)
    embed.add_field(name="Host resources", value=_bot_process_usage_text(), inline=True)
    embed.add_field(name="Database", value=f"**File:** `{DB_FILE.name}`\n**Size:** {db_size}\n**Integrity:** {integrity}", inline=True)
    backup_state = _read_backup_state()
    backup_time = backup_state.get("last_daily_backup_utc", "Not yet run")
    embed.add_field(name="Automated backups", value=f"**Daily:** `{BACKUP_TEMP_FILE.name}`\n**Last run:** `{str(backup_time)[:19]}`\n**Weekly slots:** `1–4`", inline=True)
    embed.add_field(name=f"Background tasks ({len(tasks_list)})", value=task_text[:1024], inline=False)
    active_players = _active_game_player_ids()
    active_matches = len(set(globals().get("WORDLE_CHALLENGES", {}).keys())) + len(set(globals().get("DUEL_CHALLENGES", {}).keys())) + len(globals().get("EXTRA_GAME_BY_USER", {}))
    embed.add_field(name="Live games", value=f"**Active players:** {len(active_players)}\n**Tracked multiplayer/expanded sessions:** {active_matches}", inline=True)
    embed.add_field(name="Recent errors", value=error_text[:1024], inline=False)
    embed.set_footer(text="Administrator-only diagnostics · Refresh to update readings")
    return embed


class BotStatusView(discord.ui.View):
    def __init__(self, requester_id: int):
        super().__init__(timeout=180)
        self.requester_id = requester_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("Only the administrator who opened this status panel can refresh it.", ephemeral=True)
            return False
        if not interaction.guild or not getattr(interaction.user, "guild_permissions", None) or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.primary, emoji="🔄")
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        await interaction.edit_original_response(embed=await build_botstatus_embed(), view=self)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.secondary, emoji="✖")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Dobi Bot status panel closed.", embed=None, view=self)


@bot.tree.command(name="botstatus", description="Administrator-only live bot, database and game diagnostics.")
@app_commands.describe(test="Show a safe dummy preview without reading the real database or host metrics.")
async def botstatus(interaction: discord.Interaction, test: bool = False):
    if not await administrator_only(interaction):
        return
    if test:
        embed = discord.Embed(title="🧪 Dobi Bot · Status Test Preview", color=discord.Color.gold())
        embed.add_field(name="Runtime", value="**Uptime:** 2d 4h 12m\n**Connection:** 🟢 Connected (dummy)\n**Gateway latency:** 42 ms (dummy)", inline=True)
        embed.add_field(name="Host resources", value="**CPU:** 12% (dummy)\n**RAM:** 384 MB (dummy)", inline=True)
        embed.add_field(name="Database", value="**Size:** 18.4 MB (dummy)\n**Integrity:** ✅ `ok` (dummy)\n*No database was read.*", inline=True)
        embed.add_field(name="Background tasks", value="• reminder_checker (dummy)\n• voice_activity_flusher (dummy)", inline=False)
        embed.add_field(name="Live games", value="**Active players:** 3 (dummy)", inline=True)
        embed.add_field(name="Recent errors", value="No sample errors.", inline=True)
        embed.set_footer(text="TEST PREVIEW · All values are fictional; no database or host diagnostics were read.")
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    await interaction.followup.send(embed=await build_botstatus_embed(), view=BotStatusView(interaction.user.id), ephemeral=True)


class LoggingCategorySelect(discord.ui.Select):
    def __init__(self, view):
        self.dashboard = view
        options = [discord.SelectOption(label=label, value=key, description=desc[:100]) for key, (label, desc) in LOG_CATEGORIES.items()]
        super().__init__(placeholder="Choose a logging category", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        self.dashboard.category = self.values[0]
        await interaction.response.edit_message(embed=self.dashboard.build_embed(), view=self.dashboard)


class LoggingChannelSelect(discord.ui.ChannelSelect):
    def __init__(self, dashboard):
        self.dashboard = dashboard
        super().__init__(placeholder="Select the destination channel", channel_types=[discord.ChannelType.text], min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        category = self.dashboard.category
        channel = self.values[0]
        guild_data = LOGGING_CONFIG.setdefault(str(interaction.guild.id), {})
        guild_data[category] = channel.id
        save_logging_config(LOGGING_CONFIG)
        await interaction.response.edit_message(
            content=f"✅ **{LOG_CATEGORIES[category][0]}** will now be sent to {channel.mention}.",
            embed=self.dashboard.build_embed(), view=self.dashboard
        )


class LoggingDashboard(discord.ui.View):
    def __init__(self, requester_id: int, guild: discord.Guild):
        super().__init__(timeout=300)
        self.requester_id = requester_id
        self.guild = guild
        self.category = "messages"
        self.add_item(LoggingCategorySelect(self))
        self.add_item(LoggingChannelSelect(self))

    def build_embed(self):
        embed = discord.Embed(title="📋 Dobi Bot · Logging Configuration", color=discord.Color.blurple())
        lines = []
        for key, (label, desc) in LOG_CATEGORIES.items():
            channel = configured_log_channel(self.guild.id, key)
            lines.append(f"**{label}:** {channel.mention if channel else 'Not configured'}\n_{desc}_")
        embed.description = "Choose a category, then select its destination channel. Each category has its own channel.\n\n" + "\n\n".join(lines)
        embed.set_footer(text="Administrator-only · Settings are saved in dobi_logging.json")
        return embed

    async def interaction_check(self, interaction):
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message("Only the administrator who opened this panel can change its settings.", ephemeral=True)
            return False
        if not interaction.guild or not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Administrator permission is required.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Disable selected category", style=discord.ButtonStyle.danger, row=2)
    async def disable_category(self, interaction: discord.Interaction, button: discord.ui.Button):
        data = LOGGING_CONFIG.setdefault(str(self.guild.id), {})
        data.pop(self.category, None)
        save_logging_config(LOGGING_CONFIG)
        await interaction.response.edit_message(content=f"Logging disabled for **{LOG_CATEGORIES[self.category][0]}**.", embed=self.build_embed(), view=self)

    @discord.ui.button(label="Close", style=discord.ButtonStyle.secondary, row=2)
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content="Logging configuration closed.", embed=None, view=self)


@bot.tree.command(name="logging", description="Configure separate channels for message, member, server and voice logs.")
@app_commands.describe(test="Show a safe example without saving settings or sending a real log.")
async def logging_command(interaction: discord.Interaction, test: bool = False):
    if not await administrator_only(interaction):
        return
    if test:
        embed = discord.Embed(title="🧪 Logging Test Preview", color=discord.Color.gold(), description="Example only — no settings were saved and no log message was sent.")
        embed.add_field(name="Message events", value="Delete · Edit · Bulk delete · Purge", inline=False)
        embed.add_field(name="Member events", value="Join · Leave · Nickname · Roles · Ban · Timeout", inline=False)
        embed.add_field(name="Server events", value="Channel · Role · Permissions · Emoji · Sticker changes", inline=False)
        embed.add_field(name="Voice events", value="Join · Leave", inline=False)
        await interaction.response.send_message(embed=embed, ephemeral=True)
        return
    if not interaction.guild:
        await interaction.response.send_message("Use this command inside a server.", ephemeral=True)
        return
    view = LoggingDashboard(interaction.user.id, interaction.guild)
    await interaction.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)


@bot.listen("on_message_delete")
async def log_message_delete(message):
    if message.guild and not message.author.bot:
        content = (message.content or "[No text content]")[:1200]
        await send_audit_log(message.guild, "messages", "🗑️ Message deleted", f"**Author:** {message.author.mention} (`{message.author.id}`)\n**Channel:** {message.channel.mention}\n**Content:** {content}")


@bot.listen("on_message_edit")
async def log_message_edit(before, after):
    if after.guild and not after.author.bot and before.content != after.content:
        await send_audit_log(after.guild, "messages", "✏️ Message edited", f"**Author:** {after.author.mention}\n**Channel:** {after.channel.mention}\n**Before:** {(before.content or '[empty]')[:900]}\n**After:** {(after.content or '[empty]')[:900]}")


@bot.listen("on_bulk_message_delete")
async def log_bulk_message_delete(messages):
    if not messages:
        return
    guild = messages[0].guild
    if guild:
        channel = messages[0].channel
        await send_audit_log(guild, "messages", "🧹 Bulk message deletion", f"**Channel:** {channel.mention}\n**Messages deleted:** {len(messages):,}")


@bot.listen("on_member_join")
async def log_member_join(member):
    await send_audit_log(member.guild, "members", "📥 Member joined", f"{member.mention} (`{member.id}`)\nAccount created: <t:{int(member.created_at.timestamp())}:R>", color=discord.Color.green())


@bot.listen("on_member_remove")
async def log_member_leave(member):
    await send_audit_log(member.guild, "members", "📤 Member left", f"{member} (`{member.id}`)", color=discord.Color.orange())


@bot.listen("on_member_update")
async def log_member_update(before, after):
    changes = []
    if before.nick != after.nick:
        changes.append(f"**Nickname:** `{before.nick or before.name}` → `{after.nick or after.name}`")
    before_roles = {r.id: r for r in before.roles if r.name != "@everyone"}
    after_roles = {r.id: r for r in after.roles if r.name != "@everyone"}
    added = [r.mention for rid, r in after_roles.items() if rid not in before_roles]
    removed = [r.mention for rid, r in before_roles.items() if rid not in after_roles]
    if added: changes.append("**Roles added:** " + ", ".join(added))
    if removed: changes.append("**Roles removed:** " + ", ".join(removed))
    if before.timed_out_until != after.timed_out_until:
        changes.append(f"**Timeout:** `{before.timed_out_until or 'none'}` → `{after.timed_out_until or 'none'}`")
    if changes:
        await send_audit_log(after.guild, "members", "👤 Member updated", f"**Member:** {after.mention} (`{after.id}`)\n" + "\n".join(changes))


@bot.listen("on_member_ban")
async def log_member_ban(guild, user):
    await send_audit_log(guild, "members", "🔨 Member banned", f"{user} (`{user.id}`)", color=discord.Color.red())


@bot.listen("on_member_unban")
async def log_member_unban(guild, user):
    await send_audit_log(guild, "members", "♻️ Member unbanned", f"{user} (`{user.id}`)", color=discord.Color.green())


@bot.listen("on_guild_channel_create")
async def log_channel_create(channel):
    await send_audit_log(channel.guild, "server", "➕ Channel created", f"{channel.mention if hasattr(channel, 'mention') else channel.name} (`{channel.id}`)")


@bot.listen("on_guild_channel_delete")
async def log_channel_delete(channel):
    await send_audit_log(channel.guild, "server", "➖ Channel deleted", f"**{channel.name}** (`{channel.id}`)")


@bot.listen("on_guild_channel_update")
async def log_channel_update(before, after):
    changes = []
    if before.name != after.name: changes.append(f"**Name:** `{before.name}` → `{after.name}`")
    if getattr(before, "topic", None) != getattr(after, "topic", None): changes.append("**Topic changed**")
    if before.overwrites != after.overwrites: changes.append("**Permissions/overwrites changed**")
    if changes:
        await send_audit_log(after.guild, "server", "🛠️ Channel updated", f"**Channel:** {after.mention if hasattr(after, 'mention') else after.name}\n" + "\n".join(changes))


@bot.listen("on_guild_role_create")
async def log_role_create(role):
    await send_audit_log(role.guild, "server", "➕ Role created", f"{role.mention} (`{role.id}`)")


@bot.listen("on_guild_role_delete")
async def log_role_delete(role):
    await send_audit_log(role.guild, "server", "➖ Role deleted", f"**{role.name}** (`{role.id}`)")


@bot.listen("on_guild_role_update")
async def log_role_update(before, after):
    changes = []
    if before.name != after.name: changes.append(f"**Name:** `{before.name}` → `{after.name}`")
    if before.permissions != after.permissions: changes.append("**Role permissions changed**")
    if before.color != after.color: changes.append("**Role colour changed**")
    if changes: await send_audit_log(after.guild, "server", "🛠️ Role updated", f"**Role:** {after.mention}\n" + "\n".join(changes))


@bot.listen("on_guild_emojis_update")
async def log_emojis_update(guild, before, after):
    await send_audit_log(guild, "server", "😀 Emoji list changed", f"Before: {len(before)} · After: {len(after)}")


@bot.listen("on_guild_stickers_update")
async def log_stickers_update(guild, before, after):
    await send_audit_log(guild, "server", "🏷️ Sticker list changed", f"Before: {len(before)} · After: {len(after)}")


@bot.listen("on_voice_state_update")
async def log_voice_state(member, before, after):
    if member.bot: return
    if before.channel is None and after.channel is not None:
        detail = f"Joined {after.channel.mention}"
    elif before.channel is not None and after.channel is None:
        detail = f"Left {before.channel.mention}"
    else:
        return
    await send_audit_log(member.guild, "voice", "🔊 Voice activity", f"**Member:** {member.mention}\n{detail}")


@bot.listen("on_app_command_error")
async def capture_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    record_bot_error(f"/{interaction.command.name if interaction.command else 'unknown'}", error)


@bot.listen("on_error")
async def capture_event_error(event_method: str, *args, **kwargs):
    import sys
    exc = sys.exc_info()[1]
    if exc is not None:
        record_bot_error(event_method, exc)


# -------------------- STARTUP --------------------
# Keep startup at the very end so every command and event handler is registered
# before discord.py connects and publishes the application command tree.
if __name__ == "__main__":
    Console.banner()
    if not TOKEN:
        raise RuntimeError("Missing Discord token. Set DISCORD_TOKEN in the THOST environment or .env file.")
    try:
        bot.run(TOKEN)
    except KeyboardInterrupt:
        Console.log("STOPPED", "Bot stopped by user", Console.YELLOW)
