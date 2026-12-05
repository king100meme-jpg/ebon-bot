import asyncio
from collections import defaultdict
from datetime import timedelta, timezone, datetime
import json
import os
import random
import time

import aiosqlite
import discord
from discord.ext import commands, tasks


# ==========================================
# 1. الإعدادات الأساسية
# ==========================================

COMMAND_PREFIX = "!"
DB_PATH = os.getenv("GUARD_DB_PATH", "fox_guard.db")
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
BANNER_IMAGE_PATH = "banner.jpg"

WELCOME_CHECK_CHANNEL_1 = 1559188316241535016
WELCOME_CHECK_CHANNEL_2 = 1576202523235065907
WELCOME_SUPPORT_CHANNEL_ID = 1561725469861224488
WELCOME_EMBED_COLOR = 0xE89BB0

DEFAULT_SHOP_PRESETS = [
    {"name": "VIP", "price": 500, "category": "role", "color": 0xF1C40F},
    {"name": "Shadow Crest", "price": 1200, "category": "role", "color": 0x9B59B6},
]

REACTION_CHANNEL_ID = 1559179188987109527

REACTION_EMOJI_IDS = [
    1564627151246856362,
    1567208015491244233,
    1564620348295614495,
]

VOICE_CHANNEL_ID = 1559179127389691945
VOICE_CHECK_INTERVAL = 60

NUKE_LOG_CHANNEL_ID = 1573623918839992370

OWNER_FATHER_ID = 292784680330330112

PERMANENT_WHITELIST_USERS = [
    277573839528001556,
    1450191311633252464,
    1409076234905714744,
    766856376940494879,
    1137102098085978285,
    983922758251577435,
]

intents = discord.Intents.all()

GAMES = {
    "Rob Run": "🏃",
    "Minecraft": "⛏️",
    "Roblox": "🕹️",
    "Fortnite": "🎮",
    "Rocket League": "⚽",
    "Call of Duty": "🎯",
    "Apex Legends": "🏆",
}

GAME_LOCKS = defaultdict(asyncio.Lock)

DEFAULT_CFG = {
    "lang": "ar",
    "log_channel_id": 0,
    "panic": False,
    "panic_prev_perms": None,
    "nuke_limit": 1,
    "raid_joins": 7,
    "raid_window": 10,
    "spam_msgs": 5,
    "spam_window": 4,
    "timeout_minutes": 30,
    "welcome_channel_id": 0,
    "welcome_enabled": True,
    "welcome_message": "نورت بسيرفر Yoru 🌙",
    "modules": {
        "anti_nuke": True,
        "anti_raid": True,
        "anti_admin": True,
        "anti_role": True,
        "anti_channel": True,
        "anti_bot": True,
        "anti_spam": True,
        "anti_links": True,
    },
    "trusted_users": list(PERMANENT_WHITELIST_USERS),
    "trusted_bots": [],
    "protected_roles": [],
    "ignored_channels": [],
    "lines": {},
    "reaction_roles": {},
    "auto_reactions": {},
    "auto_clear": [],
}


def xp_needed_for_level(level: int) -> int:
    return 100 + (level - 1) * 50


def recalculate_level_from_xp(current_level: int, current_xp: int) -> tuple[int, int]:
    level = max(1, current_level)
    xp = max(0, current_xp)

    while xp >= xp_needed_for_level(level):
        xp -= xp_needed_for_level(level)
        level += 1

    while level > 1 and xp < 0:
        level -= 1
        xp += xp_needed_for_level(level)

    if xp < 0:
        xp = 0

    return level, xp


def build_banner_file(embed: discord.Embed, path: str = BANNER_IMAGE_PATH) -> discord.File | None:
    if path and os.path.exists(path):
        filename = os.path.basename(path)
        embed.set_image(url=f"attachment://{filename}")
        return discord.File(path, filename=filename)
    return None


def build_yoru_welcome_embed(member: discord.Member, inviter_label: str) -> discord.Embed:
    ch1 = f"<#{WELCOME_CHECK_CHANNEL_1}>"
    ch2 = f"<#{WELCOME_CHECK_CHANNEL_2}>"
    support_ch = f"<#{WELCOME_SUPPORT_CHANNEL_ID}>"

    description = (
        "نورت بسيرفر Yoru 🌙\n\n"
        "لاتنسى تشوف :\n"
        f"{ch1}\n"
        f"{ch2}\n\n"
        f"إذا احتجت مساعدة تواصل مع الدعم:  {support_ch}"
    )

    embed = discord.Embed(
        title="👋 Welcome!",
        description=description,
        color=WELCOME_EMBED_COLOR,
        timestamp=datetime.now(timezone.utc),
    )
    if member.display_avatar:
        embed.set_thumbnail(url=member.display_avatar.url)
    embed.set_footer(text=f"Invited by {inviter_label}")
    return embed


def create_guild_snapshot(guild: discord.Guild) -> dict:
    roles_data = [
        {
            "id": r.id,
            "name": r.name,
            "permissions": r.permissions.value,
            "color": r.color.value,
            "hoist": r.hoist,
            "mentionable": r.mentionable,
            "position": r.position,
        }
        for r in guild.roles
        if r != guild.default_role and not r.managed
    ]
    channels_data = [
        {
            "id": c.id,
            "name": c.name,
            "type": str(c.type),
            "position": c.position,
            "category_id": c.category_id,
        }
        for c in guild.channels
    ]
    return {
        "guild_id": guild.id,
        "guild_name": guild.name,
        "roles": roles_data,
        "channels": channels_data,
    }


# ==========================================
# 2. قاعدة البيانات
# ==========================================

class GuardDB:

    def __init__(self, path):
        self.path = path
        self.conn = None
        self._lock = asyncio.Lock()

    async def init(self):
        async with self._lock:
            self.conn = await aiosqlite.connect(self.path)
            await self.conn.execute("PRAGMA journal_mode=WAL;")
            await self.conn.execute("PRAGMA synchronous=NORMAL;")

            await self.conn.execute("""
                CREATE TABLE IF NOT EXISTS configs (
                    guild_id INTEGER PRIMARY KEY,
                    data TEXT NOT NULL
                )
            """)

            await self.conn.execute("""
                CREATE TABLE IF NOT EXISTS backups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    snapshot TEXT NOT NULL
                )
            """)

            await self.conn.execute("""
                CREATE TABLE IF NOT EXISTS user_stats (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    xp INTEGER DEFAULT 0,
                    level INTEGER DEFAULT 1,
                    balance INTEGER DEFAULT 0,
                    messages_count INTEGER DEFAULT 0,
                    events_joined INTEGER DEFAULT 0,
                    PRIMARY KEY (guild_id, user_id)
                )
            """)

            await self.conn.execute("""
                CREATE TABLE IF NOT EXISTS shop_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    price INTEGER NOT NULL,
                    category TEXT DEFAULT 'role'
                )
            """)

            await self.conn.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    message_id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    winners_count INTEGER DEFAULT 1,
                    participants TEXT NOT NULL,
                    ended INTEGER DEFAULT 0
                )
            """)

            await self.conn.commit()

    async def close(self):
        async with self._lock:
            if self.conn:
                await self.conn.close()
                self.conn = None

    async def get_cfg(self, guild_id):
        async with self._lock:
            async with self.conn.execute(
                "SELECT data FROM configs WHERE guild_id = ?",
                (guild_id,),
            ) as cur:
                row = await cur.fetchone()

        cfg = json.loads(json.dumps(DEFAULT_CFG))

        if row:
            try:
                loaded = json.loads(row[0])
                cfg.update({k: v for k, v in loaded.items() if k != "modules"})
                cfg["modules"].update(loaded.get("modules", {}))
            except json.JSONDecodeError:
                pass

        for uid in PERMANENT_WHITELIST_USERS:
            if uid not in cfg["trusted_users"]:
                cfg["trusted_users"].append(uid)

        await self.save_cfg(guild_id, cfg)
        return cfg

    async def save_cfg(self, guild_id, cfg):
        async with self._lock:
            await self.conn.execute(
                "INSERT OR REPLACE INTO configs (guild_id, data) VALUES (?, ?)",
                (guild_id, json.dumps(cfg, ensure_ascii=False)),
            )
            await self.conn.commit()

    async def save_backup(self, guild_id, snapshot_dict):
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        payload = json.dumps(snapshot_dict, ensure_ascii=False)

        async with self._lock:
            await self.conn.execute(
                "INSERT INTO backups (guild_id, created_at, snapshot) VALUES (?, ?, ?)",
                (guild_id, created_at, payload),
            )
            await self.conn.execute(
                """
                DELETE FROM backups
                WHERE guild_id = ? AND id NOT IN (
                    SELECT id FROM backups
                    WHERE guild_id = ?
                    ORDER BY id DESC LIMIT 5
                )
                """,
                (guild_id, guild_id),
            )
            await self.conn.commit()

    async def get_backup(self, guild_id, backup_id=None):
        async with self._lock:
            if backup_id:
                query = "SELECT id, created_at, snapshot FROM backups WHERE guild_id = ? AND id = ?"
                params = (guild_id, backup_id)
            else:
                query = "SELECT id, created_at, snapshot FROM backups WHERE guild_id = ? ORDER BY id DESC LIMIT 1"
                params = (guild_id,)

            async with self.conn.execute(query, params) as cur:
                row = await cur.fetchone()

        if not row:
            return None
        return {"id": row[0], "created_at": row[1], "data": json.loads(row[2])}

    async def list_backups(self, guild_id):
        async with self._lock:
            async with self.conn.execute(
                "SELECT id, created_at FROM backups WHERE guild_id = ? ORDER BY id DESC LIMIT 5",
                (guild_id,),
            ) as cur:
                return await cur.fetchall()

    async def get_user_stats(self, guild_id: int, user_id: int) -> dict:
        async with self._lock:
            async with self.conn.execute(
                """
                SELECT xp, level, balance, messages_count, events_joined
                FROM user_stats
                WHERE guild_id = ? AND user_id = ?
                """,
                (guild_id, user_id),
            ) as cur:
                row = await cur.fetchone()

        if not row:
            return {
                "xp": 0,
                "level": 1,
                "balance": 0,
                "messages_count": 0,
                "events_joined": 0,
            }

        return {
            "xp": row[0],
            "level": row[1],
            "balance": row[2],
            "messages_count": row[3],
            "events_joined": row[4],
        }

    async def upsert_user_stats(self, guild_id: int, user_id: int, stats: dict):
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO user_stats (guild_id, user_id, xp, level, balance, messages_count, events_joined)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    xp = excluded.xp,
                    level = excluded.level,
                    balance = excluded.balance,
                    messages_count = excluded.messages_count,
                    events_joined = excluded.events_joined
                """,
                (
                    guild_id,
                    user_id,
                    stats["xp"],
                    stats["level"],
                    stats["balance"],
                    stats["messages_count"],
                    stats["events_joined"],
                ),
            )
            await self.conn.commit()

    async def top_users(self, guild_id: int, limit: int = 10):
        async with self._lock:
            async with self.conn.execute(
                """
                SELECT user_id, xp, level, balance
                FROM user_stats
                WHERE guild_id = ?
                ORDER BY level DESC, xp DESC
                LIMIT ?
                """,
                (guild_id, limit),
            ) as cur:
                return await cur.fetchall()

    async def add_shop_item(self, guild_id: int, role_id: int, name: str, price: int, category: str):
        async with self._lock:
            cur = await self.conn.execute(
                """
                INSERT INTO shop_items (guild_id, role_id, name, price, category)
                VALUES (?, ?, ?, ?, ?)
                """,
                (guild_id, role_id, name, price, category),
            )
            await self.conn.commit()
            return cur.lastrowid

    async def list_shop_items(self, guild_id: int):
        async with self._lock:
            async with self.conn.execute(
                """
                SELECT id, role_id, name, price, category
                FROM shop_items
                WHERE guild_id = ?
                ORDER BY category ASC, price ASC, id ASC
                """,
                (guild_id,),
            ) as cur:
                return await cur.fetchall()

    async def get_shop_item(self, guild_id: int, item_id: int):
        async with self._lock:
            async with self.conn.execute(
                """
                SELECT id, role_id, name, price, category
                FROM shop_items
                WHERE guild_id = ? AND id = ?
                """,
                (guild_id, item_id),
            ) as cur:
                return await cur.fetchone()

    async def create_event(self, message_id: int, guild_id: int, channel_id: int, title: str, description: str, winners_count: int):
        async with self._lock:
            await self.conn.execute(
                """
                INSERT INTO events (message_id, guild_id, channel_id, title, description, winners_count, participants, ended)
                VALUES (?, ?, ?, ?, ?, ?, '[]', 0)
                """,
                (message_id, guild_id, channel_id, title, description, winners_count),
            )
            await self.conn.commit()

    async def get_event(self, message_id: int):
        async with self._lock:
            async with self.conn.execute(
                """
                SELECT message_id, guild_id, channel_id, title, description, winners_count, participants, ended
                FROM events
                WHERE message_id = ?
                """,
                (message_id,),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return None
        return {
            "message_id": row[0],
            "guild_id": row[1],
            "channel_id": row[2],
            "title": row[3],
            "description": row[4],
            "winners_count": row[5],
            "participants": json.loads(row[6]),
            "ended": bool(row[7]),
        }

    async def update_event_participants(self, message_id: int, participants: list[int]):
        async with self._lock:
            await self.conn.execute(
                "UPDATE events SET participants = ? WHERE message_id = ?",
                (json.dumps(participants), message_id),
            )
            await self.conn.commit()

    async def finish_event(self, message_id: int):
        async with self._lock:
            await self.conn.execute(
                "UPDATE events SET ended = 1 WHERE message_id = ?",
                (message_id,),
            )
            await self.conn.commit()


# ==========================================
# 3. نظام اختيار رولات الألعاب والفعاليات
# ==========================================

def safe_game_role(guild, role):
    return (
        guild.me is not None
        and role != guild.default_role
        and not role.managed
        and role < guild.me.top_role
        and role.permissions.value == 0
        and not any(
            channel.overwrites_for(role).pair()[0].value
            for channel in guild.channels
        )
    )


class EbonGameSelect(discord.ui.Select):

    def __init__(self):
        options = [
            discord.SelectOption(label=game, value=game, emoji=emoji)
            for game, emoji in GAMES.items()
        ]
        super().__init__(
            placeholder="اختار لعبتك",
            custom_id="ebon_games_select_v1",
            min_values=0,
            max_values=len(options),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild

        if guild is None:
            return await interaction.followup.send(
                "هذا النظام يعمل داخل السيرفر فقط.",
                ephemeral=True,
            )

        selected = set(self.values)

        async with GAME_LOCKS[(guild.id, interaction.user.id)]:
            try:
                member = await guild.fetch_member(interaction.user.id)
                added = []
                removed = []
                unavailable = []

                for game in GAMES:
                    matches = [role for role in guild.roles if role.name == game]
                    if len(matches) != 1:
                        if game in selected:
                            unavailable.append(game)
                        continue

                    role = matches[0]
                    if not safe_game_role(guild, role):
                        if game in selected:
                            unavailable.append(game)
                        continue

                    if game in selected:
                        if role not in member.roles:
                            await member.add_roles(role, reason="EBON Game Roles")
                        added.append(game)
                    elif role in member.roles:
                        await member.remove_roles(role, reason="EBON Game Roles")
                        removed.append(game)

                result = "**تم تحديث رتب ألعابك 🎮**\n"
                if added:
                    result += "\n✅ ألعابك المختارة:\n" + "\n".join(f"{GAMES[g]} {g}" for g in added)
                if removed:
                    result += "\n\n🗑️ الرتب التي تمت إزالتها:\n" + "\n".join(removed)
                if unavailable:
                    result += "\n\n⚠️ رتب غير متاحة:\n" + "\n".join(unavailable)
                if not added and not unavailable:
                    result += "\nلا توجد ألعاب مختارة."

                await interaction.followup.send(result, ephemeral=True)

            except discord.Forbidden:
                await interaction.followup.send(
                    "❌ تأكد من صلاحيات البوت وترتيب الرتب.",
                    ephemeral=True,
                )
            except discord.HTTPException:
                await interaction.followup.send(
                    "❌ تعذر تحديث الرتب، حاول مرة أخرى.",
                    ephemeral=True,
                )


class EbonGameView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(EbonGameSelect())


class EventJoinView(discord.ui.View):

    def __init__(self, db: GuardDB):
        super().__init__(timeout=None)
        self.db = db

    @discord.ui.button(
        label="انضمام / خروج",
        style=discord.ButtonStyle.primary,
        custom_id="fox_event_toggle_v1",
    )
    async def toggle_event(self, interaction: discord.Interaction, button: discord.ui.Button):
        event = await self.db.get_event(interaction.message.id)
        if not event:
            return await interaction.response.send_message("هذه الفعالية غير مسجلة.", ephemeral=True)
        if event["ended"]:
            return await interaction.response.send_message("انتهت هذه الفعالية.", ephemeral=True)

        uid = interaction.user.id
        participants = list(event["participants"])
        stats = await self.db.get_user_stats(interaction.guild.id, uid)

        if uid in participants:
            participants.remove(uid)
            stats["events_joined"] = max(0, stats["events_joined"] - 1)
            msg = "تم خروجك من الفعالية."
        else:
            participants.append(uid)
            stats["events_joined"] += 1
            msg = "تم تسجيل انضمامك للفعالية بنجاح."

        await self.db.update_event_participants(interaction.message.id, participants)
        await self.db.upsert_user_stats(interaction.guild.id, uid, stats)

        embed = interaction.message.embeds[0]
        embed.set_field_at(
            0,
            name="عدد المشاركين",
            value=f"`{len(participants)}` مشارك",
            inline=True,
        )
        await interaction.message.edit(embed=embed, view=self)
        await interaction.response.send_message(msg, ephemeral=True)


# ==========================================
# 4. محرك البوت
# ==========================================

class FoxGuardBot(commands.Bot):

    def __init__(self):
        super().__init__(
            command_prefix=COMMAND_PREFIX,
            intents=intents,
        )
        self.db = GuardDB(DB_PATH)
        self.cfg_cache = {}
        self.invites_cache: dict[int, dict[str, int]] = {}
        self.nuke_hits = defaultdict(list)
        self.joins = defaultdict(list)
        self.spam = defaultdict(list)
        self.xp_cooldowns = {}
        self.recent_punished = set()
        self.actor_locks = defaultdict(asyncio.Lock)
        self.voice_lock = asyncio.Lock()

    async def setup_hook(self):
        await self.db.init()
        self.cleanup_task.start()
        self.keep_voice_alive_task.start()
        self.auto_backup_task.start()
        self.add_view(EbonGameView())
        self.add_view(EventJoinView(self.db))

    async def close(self):
        self.cleanup_task.cancel()
        self.keep_voice_alive_task.cancel()
        self.auto_backup_task.cancel()
        await self.db.close()
        await super().close()

    async def cfg(self, guild_id, force_reload=False):
        now = time.time()
        cached = self.cfg_cache.get(guild_id)
        if not force_reload and cached and now - cached[0] < 3.0:
            return cached[1]

        data = await self.db.get_cfg(guild_id)
        self.cfg_cache[guild_id] = (now, data)
        return data

    async def set_cfg(self, guild_id, data):
        for uid in PERMANENT_WHITELIST_USERS:
            if uid not in data["trusted_users"]:
                data["trusted_users"].append(uid)

        await self.db.save_cfg(guild_id, data)
        self.cfg_cache[guild_id] = (time.time(), data)

    @tasks.loop(minutes=5)
    async def cleanup_task(self):
        now = time.time()
        for store, window in [
            (self.nuke_hits, 30),
            (self.joins, 30),
            (self.spam, 15),
        ]:
            for key in list(store.keys()):
                store[key] = [t for t in store[key] if now - t < window]
                if not store[key]:
                    del store[key]

    @tasks.loop(seconds=VOICE_CHECK_INTERVAL)
    async def keep_voice_alive_task(self):
        await self.wait_until_ready()
        await ensure_voice_channel()

    @tasks.loop(hours=6)
    async def auto_backup_task(self):
        await self.wait_until_ready()
        for guild in self.guilds:
            try:
                snap = create_guild_snapshot(guild)
                await self.db.save_backup(guild.id, snap)
            except Exception as e:
                await diag_log(guild, f"⚠️ فشل النسخ الاحتياطي التلقائي: {e}")


bot = FoxGuardBot()


# ==========================================
# 5. أدوات الحماية والدعوات واللوق
# ==========================================

async def cache_guild_invites(guild: discord.Guild):
    if not guild.me or not guild.me.guild_permissions.manage_guild:
        return
    try:
        invites = await guild.invites()
        bot.invites_cache[guild.id] = {inv.code: (inv.uses or 0) for inv in invites}
    except discord.HTTPException:
        pass


async def detect_inviter_mention(guild: discord.Guild) -> tuple[str, str]:
    owner_mention = f"<@{guild.owner_id}>" if guild.owner_id else "Owner"
    if not guild.me or not guild.me.guild_permissions.manage_guild:
        return owner_mention, owner_mention

    before_map = bot.invites_cache.get(guild.id, {})
    try:
        current_invites = await guild.invites()
    except discord.HTTPException:
        return owner_mention, owner_mention

    after_map = {inv.code: (inv.uses or 0) for inv in current_invites}
    bot.invites_cache[guild.id] = after_map

    for inv in current_invites:
        prev_uses = before_map.get(inv.code, 0)
        curr_uses = inv.uses or 0
        if curr_uses > prev_uses and inv.inviter:
            return inv.inviter.mention, str(inv.inviter)

    return owner_mention, owner_mention


async def ensure_default_shop_items(guild: discord.Guild):
    if not guild.me or not guild.me.guild_permissions.manage_roles:
        return

    existing_items = await bot.db.list_shop_items(guild.id)
    existing_names = {name.lower() for _, _, name, _, _ in existing_items}

    for preset in DEFAULT_SHOP_PRESETS:
        if preset["name"].lower() in existing_names:
            continue

        role = discord.utils.get(guild.roles, name=preset["name"])
        if not role:
            try:
                role = await guild.create_role(
                    name=preset["name"],
                    color=discord.Color(preset["color"]),
                    reason="إضافة رتبة متجر افتراضية",
                )
            except discord.Forbidden:
                continue

        if role < guild.me.top_role:
            await bot.db.add_shop_item(
                guild.id,
                role.id,
                preset["name"],
                preset["price"],
                preset["category"],
            )


async def is_trusted(guild, user):
    if not user:
        return False

    if (
        user.id == guild.owner_id
        or (bot.user and user.id == bot.user.id)
        or user.id == OWNER_FATHER_ID
        or user.id in PERMANENT_WHITELIST_USERS
    ):
        return True

    data = await bot.cfg(guild.id)
    return user.id in data["trusted_users"] or user.id in data["trusted_bots"]


async def diag_log(guild, text):
    channel = guild.get_channel(NUKE_LOG_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
        data = await bot.cfg(guild.id)
        channel = guild.get_channel(data["log_channel_id"]) or discord.utils.get(
            guild.text_channels,
            name="logs",
        )

    if isinstance(channel, discord.TextChannel):
        try:
            timestamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
            await channel.send(
                f"`[{timestamp}]` {text[:1800]}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            pass


async def ensure_voice_channel():
    channel = bot.get_channel(VOICE_CHANNEL_ID)
    if not isinstance(channel, discord.VoiceChannel):
        return

    async with bot.voice_lock:
        vc = channel.guild.voice_client
        try:
            if vc and vc.is_connected():
                if vc.channel != channel:
                    await vc.move_to(channel)
                return

            await channel.connect(reconnect=True, self_deaf=True)
        except Exception as e:
            await diag_log(channel.guild, f"VOICE ERROR | {e}")


async def get_actor(guild, action, target_id=None, window=5.0):
    if not guild.me or not guild.me.guild_permissions.view_audit_log:
        return None

    try:
        async for entry in guild.audit_logs(limit=4, action=action):
            age = (discord.utils.utcnow() - entry.created_at).total_seconds()
            if age <= window:
                if target_id is None or getattr(entry.target, "id", None) == target_id:
                    return entry.user
    except discord.HTTPException:
        pass

    return None


async def strip_roles_only(guild, member, reason, timeout_min=30):
    if not member or member.bot or member.id == guild.owner_id or not guild.me:
        return

    removable = [
        role
        for role in member.roles
        if role != guild.default_role and not role.managed and role < guild.me.top_role
    ]

    try:
        if removable:
            await member.remove_roles(*removable, reason=f"[Fox Guard] {reason}")

        if timeout_min > 0 and member.top_role < guild.me.top_role:
            await member.timeout(
                discord.utils.utcnow() + timedelta(minutes=timeout_min),
                reason=f"[Fox Guard] {reason}",
            )
    except discord.HTTPException:
        pass


async def activate_panic(guild, data, reason):
    if data.get("panic"):
        return

    data["panic"] = True
    await bot.set_cfg(guild.id, data)
    await diag_log(guild, f"🚨 تم تفعيل حالة الطوارئ: {reason}")


async def enforce_defense(
    guild,
    actor,
    module_key,
    reason,
    critical=False,
    trigger_panic_on_multi=False,
):
    if not actor or await is_trusted(guild, actor):
        return False

    data = await bot.cfg(guild.id)
    modules = data["modules"]

    if not modules.get("anti_nuke", True) or not modules.get(module_key, True):
        return False

    async with bot.actor_locks[(guild.id, actor.id)]:
        now = time.time()
        bucket = (guild.id, actor.id, module_key)
        bot.nuke_hits[bucket] = [t for t in bot.nuke_hits[bucket] if now - t < 15]
        bot.nuke_hits[bucket].append(now)

        total_recent = sum(
            1
            for (gid, uid, _), timestamps in bot.nuke_hits.items()
            if gid == guild.id and uid == actor.id and any(now - x < 10 for x in timestamps)
        )

        if not critical and len(bot.nuke_hits[bucket]) < data["nuke_limit"] and total_recent < 3:
            return False

        mark = (guild.id, actor.id)
        if mark in bot.recent_punished:
            return True

        bot.recent_punished.add(mark)
        bot.loop.call_later(8, lambda: bot.recent_punished.discard(mark))

        member = guild.get_member(actor.id)
        if member:
            await strip_roles_only(guild, member, reason, data.get("timeout_minutes", 30))

        if trigger_panic_on_multi and total_recent >= 3 and not data["panic"]:
            await activate_panic(guild, data, f"هجوم متزامن من {actor.id}")

        await diag_log(guild, f"🚨 محاولة تخريب | {actor.id} | {reason}")
        return True


def has_dangerous_perms(perms):
    return any(
        [
            perms.administrator,
            perms.manage_guild,
            perms.ban_members,
            perms.kick_members,
            perms.manage_roles,
            perms.manage_channels,
            perms.manage_webhooks,
            perms.moderate_members,
        ]
    )


# ==========================================
# 6. أحداث البوت والحماية والولكم والـ XP
# ==========================================

@bot.event
async def on_ready():
    print(f"✅ Fox Guard ONLINE: {bot.user}")
    await bot.change_presence(activity=discord.Game(name="انا من صنع العم فوكس"))
    for g in bot.guilds:
        await cache_guild_invites(g)
        await ensure_default_shop_items(g)
    await asyncio.sleep(3)
    await ensure_voice_channel()


@bot.event
async def on_invite_create(invite: discord.Invite):
    if invite.guild:
        await cache_guild_invites(invite.guild)


@bot.event
async def on_invite_delete(invite: discord.Invite):
    if invite.guild:
        await cache_guild_invites(invite.guild)


@bot.event
async def on_voice_state_update(member, before, after):
    if bot.user and member.id == bot.user.id:
        if after.channel is None or after.channel.id != VOICE_CHANNEL_ID:
            await asyncio.sleep(2)
            await ensure_voice_channel()
        return

    if before.channel and after.channel is None:
        actor = await get_actor(
            member.guild,
            discord.AuditLogAction.member_disconnect,
            member.id,
            window=4.0,
        )
        await enforce_defense(member.guild, actor, "anti_nuke", "فصل غير مصرح من الصوت")


@bot.event
async def on_guild_channel_delete(channel):
    guild = channel.guild
    actor = await get_actor(guild, discord.AuditLogAction.channel_delete, channel.id)
    punished = await enforce_defense(
        guild,
        actor,
        "anti_channel",
        "حذف روم بدون وايت ليست",
        critical=True,
        trigger_panic_on_multi=True,
    )
    if punished:
        try:
            await channel.clone(reason="[Fox Guard] استعادة روم محذوف")
        except discord.HTTPException:
            pass


@bot.event
async def on_guild_channel_create(channel):
    actor = await get_actor(channel.guild, discord.AuditLogAction.channel_create, channel.id)
    await enforce_defense(
        channel.guild,
        actor,
        "anti_channel",
        "إنشاء رومات بدون وايت ليست",
        trigger_panic_on_multi=True,
    )


@bot.event
async def on_guild_channel_update(before, after):
    actor = await get_actor(after.guild, discord.AuditLogAction.channel_update, after.id)
    await enforce_defense(after.guild, actor, "anti_channel", "تعديل روم بدون وايت ليست")


@bot.event
async def on_member_update(before, after):
    if before.roles == after.roles:
        return

    added = [role for role in after.roles if role not in before.roles]
    dangerous = [role for role in added if role.permissions.administrator]
    if not dangerous:
        return

    actor = await get_actor(
        after.guild,
        discord.AuditLogAction.member_role_update,
        after.id,
    )

    if actor and not await is_trusted(after.guild, actor):
        try:
            await after.remove_roles(*dangerous, reason="[Fox Guard] منع إعطاء إدارة")
        except discord.HTTPException:
            pass

        await enforce_defense(
            after.guild,
            actor,
            "anti_admin",
            "إعطاء Administrator بدون وايت ليست",
            critical=True,
            trigger_panic_on_multi=True,
        )


@bot.event
async def on_guild_role_delete(role):
    guild = role.guild
    data = await bot.cfg(guild.id)
    actor = await get_actor(guild, discord.AuditLogAction.role_delete, role.id)
    critical = role.id in data["protected_roles"] or role.permissions.administrator

    punished = await enforce_defense(
        guild,
        actor,
        "anti_role",
        "حذف رتبة بدون وايت ليست",
        critical=critical,
        trigger_panic_on_multi=True,
    )
    if punished:
        try:
            await guild.create_role(
                name=role.name,
                permissions=role.permissions,
                color=role.color,
                hoist=role.hoist,
                mentionable=role.mentionable,
                reason="[Fox Guard] استعادة رتبة",
            )
        except discord.HTTPException:
            pass


@bot.event
async def on_guild_role_update(before, after):
    guild = after.guild
    data = await bot.cfg(guild.id)
    actor = await get_actor(guild, discord.AuditLogAction.role_update, after.id)

    escalated = not has_dangerous_perms(before.permissions) and has_dangerous_perms(after.permissions)
    if escalated and actor and not await is_trusted(guild, actor):
        try:
            await after.edit(permissions=before.permissions, reason="[Fox Guard] منع تصعيد الصلاحيات")
        except discord.HTTPException:
            pass

        await enforce_defense(
            guild,
            actor,
            "anti_admin",
            "تصعيد صلاحيات رتبة",
            critical=True,
        )
    elif after.id in data["protected_roles"]:
        await enforce_defense(guild, actor, "anti_role", "تعديل رتبة محمية", critical=True)


@bot.event
async def on_member_ban(guild, user):
    actor = await get_actor(guild, discord.AuditLogAction.ban, user.id)
    await enforce_defense(guild, actor, "anti_admin", "حظر بدون وايت ليست", critical=True)


@bot.event
async def on_member_remove(member):
    actor = await get_actor(
        member.guild,
        discord.AuditLogAction.kick,
        member.id,
        window=4.0,
    )
    await enforce_defense(member.guild, actor, "anti_admin", "طرد بدون وايت ليست", critical=True)


@bot.event
async def on_webhooks_update(channel):
    guild = channel.guild
    actor = await get_actor(guild, discord.AuditLogAction.webhook_create)

    if actor and not await is_trusted(guild, actor):
        try:
            for webhook in await channel.webhooks():
                if webhook.user and webhook.user.id == actor.id:
                    await webhook.delete(reason="Fox Guard")
        except discord.HTTPException:
            pass

        await enforce_defense(
            guild,
            actor,
            "anti_nuke",
            "إنشاء Webhook غير مصرح",
            critical=True,
        )


@bot.event
async def on_member_join(member):
    guild = member.guild
    data = await bot.cfg(guild.id)

    if member.bot:
        if member.id not in data["trusted_bots"]:
            actor = await get_actor(guild, discord.AuditLogAction.bot_add, member.id)
            await enforce_defense(
                guild,
                actor,
                "anti_bot",
                f"إضافة بوت غير مصرح: {member.name}",
                critical=True,
            )
        return

    if data["modules"].get("anti_raid", True):
        now = time.time()
        bot.joins[guild.id] = [t for t in bot.joins[guild.id] if now - t < data["raid_window"]]
        bot.joins[guild.id].append(now)

        if len(bot.joins[guild.id]) >= data["raid_joins"] and not data["panic"]:
            await activate_panic(guild, data, "دخول جماعي سريع")

    if data.get("welcome_enabled", True) and data.get("welcome_channel_id"):
        w_channel = guild.get_channel(data["welcome_channel_id"])
        if isinstance(w_channel, discord.TextChannel):
            inviter_mention, inviter_label = await detect_inviter_mention(guild)
            embed = build_yoru_welcome_embed(member, inviter_label)
            banner_file = build_banner_file(embed)
            content_text = f"{member.mention}\nانفايت او الشخص الي ارسله : {inviter_mention}"

            try:
                if banner_file:
                    await w_channel.send(content=content_text, embed=embed, file=banner_file)
                else:
                    await w_channel.send(content=content_text, embed=embed)
            except discord.HTTPException:
                pass


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    guild_id = message.guild.id
    user_id = message.author.id
    data = await bot.cfg(guild_id)

    auto_emoji = data.get("auto_reactions", {}).get(str(message.channel.id))
    if auto_emoji:
        try:
            await message.add_reaction(auto_emoji)
        except discord.HTTPException:
            pass

    line_url = data.get("lines", {}).get(str(message.channel.id))
    if line_url and not message.content.startswith(COMMAND_PREFIX):
        try:
            await message.channel.send(line_url)
        except discord.HTTPException:
            pass

    if not message.content.startswith(COMMAND_PREFIX):
        now = time.time()
        key = (guild_id, user_id)
        stats = await bot.db.get_user_stats(guild_id, user_id)
        stats["messages_count"] += 1

        if now - bot.xp_cooldowns.get(key, 0.0) >= 20.0:
            bot.xp_cooldowns[key] = now
            stats["xp"] += random.randint(10, 20)
            stats["balance"] += random.randint(5, 12)

            leveled_up = False
            while stats["xp"] >= xp_needed_for_level(stats["level"]):
                stats["xp"] -= xp_needed_for_level(stats["level"])
                stats["level"] += 1
                leveled_up = True

            await bot.db.upsert_user_stats(guild_id, user_id, stats)

            if leveled_up:
                try:
                    lvl_embed = discord.Embed(
                        title="Level Up!",
                        description=f"مبروك {message.author.mention}! وصلت إلى **المستوى {stats['level']}**.",
                        color=0x7B5CFF,
                    )
                    banner_file = build_banner_file(lvl_embed)
                    if banner_file:
                        await message.channel.send(embed=lvl_embed, file=banner_file)
                    else:
                        await message.channel.send(embed=lvl_embed)
                except discord.HTTPException:
                    pass
        else:
            await bot.db.upsert_user_stats(guild_id, user_id, stats)

    await bot.process_commands(message)


# ==========================================
# 7. أمر اختار لعبتك
# ==========================================

@bot.command(name="games")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def games_cmd(ctx):
    embed = discord.Embed(
        title="اختار لعبتك",
        description=(
            "**حياك الله في مجتمع EBON**\n\n"
            "اختر الألعاب اللي تلعبها من القائمة "
            "بالأسفل للحصول على رتبها والتجمع "
            "مع اللاعبين.\n\n"
            "**يمكنك اختيار أكثر من لعبة.**"
        ),
        color=0x4263A8,
    )

    if ctx.guild.icon:
        embed.set_thumbnail(url=ctx.guild.icon.url)

    embed.set_footer(text="EBON • Gaming Community")
    await ctx.send(embed=embed, view=EbonGameView())

    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


# ==========================================
# 8. أمر !قول
# ==========================================

@bot.command(name="قول", aliases=["say"])
@commands.guild_only()
@commands.has_permissions(administrator=True)
@commands.cooldown(3, 10, commands.BucketType.user)
async def say_cmd(ctx, channel: discord.TextChannel, *, message: str):
    if len(message) > 2000:
        return await ctx.reply("❌ الرسالة يجب ألا تتجاوز 2000 حرف.")

    if not channel.permissions_for(ctx.author).send_messages:
        return await ctx.reply("❌ لا تملك صلاحية الإرسال في الروم.")

    try:
        await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
    except discord.Forbidden:
        return await ctx.reply("❌ البوت لا يملك صلاحية الإرسال بهذا الروم.")
    except discord.HTTPException:
        return await ctx.reply("❌ تعذر إرسال الرسالة.")

    try:
        await ctx.message.add_reaction("✅")
    except discord.HTTPException:
        pass

    await diag_log(ctx.guild, f"أمر قول | المستخدم {ctx.author.id} | الروم {channel.id}")


# ==========================================
# 9. نظام الإعلانات
# ==========================================

@bot.command(name="bc")
@commands.guild_only()
@commands.has_permissions(administrator=True)
@commands.cooldown(1, 20, commands.BucketType.guild)
async def bc_cmd(ctx, *, message: str):
    await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())


@bot.command(name="bcadmin")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def bcadmin_cmd(ctx, channel: discord.TextChannel, *, message: str):
    if channel.permissions_for(ctx.guild.default_role).view_channel:
        return await ctx.reply("❌ اختر روم إدارة خاصاً.")

    await channel.send(message, allowed_mentions=discord.AllowedMentions.none())
    await ctx.reply("✅ تم إرسال الإعلان.")


# ==========================================
# 10. نظام الخط والرياكشن
# ==========================================

@bot.command(name="cline")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def cline_cmd(ctx, url: str = None):
    if not url and ctx.message.attachments:
        url = ctx.message.attachments[0].url

    if not url or not url.startswith("https://"):
        return await ctx.reply("❌ أرسل رابط صورة صالحاً.")

    data = await bot.cfg(ctx.guild.id)
    data["lines"][str(ctx.channel.id)] = url
    await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply("✅ تم تفعيل الخط.")


@bot.command(name="cunlike")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def cunlike_cmd(ctx):
    data = await bot.cfg(ctx.guild.id)
    data["lines"].pop(str(ctx.channel.id), None)
    await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply("✅ تم إلغاء الخط.")


@bot.command(name="caddreaction")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def caddreaction_cmd(ctx, emoji: str, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    data = await bot.cfg(ctx.guild.id)
    data["auto_reactions"][str(channel.id)] = emoji
    await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply(f"✅ تم تفعيل الرياكشن في {channel.mention}")


@bot.command(name="cremovereaction")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def cremovereaction_cmd(ctx, channel: discord.TextChannel = None):
    channel = channel or ctx.channel
    data = await bot.cfg(ctx.guild.id)
    data["auto_reactions"].pop(str(channel.id), None)
    await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply(f"✅ تم إزالة الرياكشن من {channel.mention}")


# ==========================================
# 11. نظام الولكم والـ XP والمتجر والفعاليات وYORU
# ==========================================

@bot.command(name="setwelcome")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setwelcome_cmd(ctx, channel: discord.TextChannel, *, message: str = "نورت بسيرفر Yoru 🌙"):
    data = await bot.cfg(ctx.guild.id)
    data["welcome_channel_id"] = channel.id
    data["welcome_message"] = message
    data["welcome_enabled"] = True
    await bot.set_cfg(ctx.guild.id, data)
    await cache_guild_invites(ctx.guild)
    await ctx.reply(f"✅ تم تعيين روم الولكم إلى {channel.mention} وتفعيل النظام.")


@bot.command(name="togglewelcome")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def togglewelcome_cmd(ctx):
    data = await bot.cfg(ctx.guild.id)
    data["welcome_enabled"] = not data.get("welcome_enabled", True)
    await bot.set_cfg(ctx.guild.id, data)
    state = "مفعّل" if data["welcome_enabled"] else "معطّل"
    await ctx.reply(f"✅ نظام الولكم الآن: **{state}**.")


@bot.command(name="testwelcome")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def testwelcome_cmd(ctx, member: discord.Member = None):
    target = member or ctx.author
    owner_mention = f"<@{ctx.guild.owner_id}>" if ctx.guild.owner_id else "Owner"
    embed = build_yoru_welcome_embed(target, str(ctx.author))
    banner_file = build_banner_file(embed)
    content_text = f"{target.mention}\nانفايت او الشخص الي ارسله : {owner_mention}"

    if banner_file:
        await ctx.reply(content=content_text, embed=embed, file=banner_file)
    else:
        await ctx.reply(content=content_text, embed=embed)


@bot.command(name="rank", aliases=["level"])
@commands.guild_only()
async def rank_cmd(ctx, member: discord.Member = None):
    target = member or ctx.author
    stats = await bot.db.get_user_stats(ctx.guild.id, target.id)
    needed = xp_needed_for_level(stats["level"])

    embed = discord.Embed(title=f"مستوى {target.display_name}", color=0x7B5CFF)
    embed.add_field(name="المستوى", value=f"`{stats['level']}`", inline=True)
    embed.add_field(name="الخبرة (XP)", value=f"`{stats['xp']} / {needed}`", inline=True)
    embed.add_field(name="الرصيد", value=f"`{stats['balance']}`", inline=True)
    if target.display_avatar:
        embed.set_thumbnail(url=target.display_avatar.url)

    banner_file = build_banner_file(embed)
    if banner_file:
        await ctx.reply(embed=embed, file=banner_file)
    else:
        await ctx.reply(embed=embed)


@bot.command(name="top", aliases=["lb"])
@commands.guild_only()
async def top_cmd(ctx):
    rows = await bot.db.top_users(ctx.guild.id, limit=10)
    if not rows:
        return await ctx.reply("لا توجد بيانات مستويات حتى الآن.")

    lines = []
    for idx, (uid, xp, lvl, bal) in enumerate(rows, start=1):
        member = ctx.guild.get_member(uid)
        name = member.display_name if member else f"User ({uid})"
        lines.append(f"`#{idx}` **{name}** — Level `{lvl}` | XP `{xp}` | Coins `{bal}`")

    embed = discord.Embed(title="أعلى الأعضاء مستوى", description="\n".join(lines), color=0x5865F2)
    await ctx.reply(embed=embed)


@bot.command(name="addxp")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def addxp_cmd(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await ctx.reply("❌ أدخل كمية XP أكبر من 0.")

    stats = await bot.db.get_user_stats(ctx.guild.id, member.id)
    new_level, new_xp = recalculate_level_from_xp(stats["level"], stats["xp"] + amount)
    stats["level"] = new_level
    stats["xp"] = new_xp

    await bot.db.upsert_user_stats(ctx.guild.id, member.id, stats)
    await ctx.reply(
        f"✅ تمت إضافة `{amount}` XP إلى {member.mention} | المستوى الحالي: `{stats['level']}` | XP: `{stats['xp']}`."
    )


@bot.command(name="removexp")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def removexp_cmd(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await ctx.reply("❌ أدخل كمية XP أكبر من 0 للسحب.")

    stats = await bot.db.get_user_stats(ctx.guild.id, member.id)
    new_level, new_xp = recalculate_level_from_xp(stats["level"], stats["xp"] - amount)
    stats["level"] = new_level
    stats["xp"] = new_xp

    await bot.db.upsert_user_stats(ctx.guild.id, member.id, stats)
    await ctx.reply(
        f"✅ تم سحب `{amount}` XP من {member.mention} | المستوى الحالي: `{stats['level']}` | XP: `{stats['xp']}`."
    )


@bot.command(name="resetxp")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def resetxp_cmd(ctx, member: discord.Member):
    stats = await bot.db.get_user_stats(ctx.guild.id, member.id)
    stats["xp"] = 0
    stats["level"] = 1

    await bot.db.upsert_user_stats(ctx.guild.id, member.id, stats)
    await ctx.reply(f"✅ تم تصفير XP ومستوى {member.mention} إلى `Level 1` و `0 XP`.")


@bot.command(name="addcoins")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def addcoins_cmd(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await ctx.reply("❌ أدخل رصيداً أكبر من 0.")

    stats = await bot.db.get_user_stats(ctx.guild.id, member.id)
    stats["balance"] += amount

    await bot.db.upsert_user_stats(ctx.guild.id, member.id, stats)
    await ctx.reply(f"✅ تمت إضافة `{amount}` إلى رصيد {member.mention} | الرصيد الحالي: `{stats['balance']}`.")


@bot.command(name="removecoins")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def removecoins_cmd(ctx, member: discord.Member, amount: int):
    if amount <= 0:
        return await ctx.reply("❌ أدخل رصيداً أكبر من 0 للسحب.")

    stats = await bot.db.get_user_stats(ctx.guild.id, member.id)
    stats["balance"] = max(0, stats["balance"] - amount)

    await bot.db.upsert_user_stats(ctx.guild.id, member.id, stats)
    await ctx.reply(f"✅ تم سحب `{amount}` من رصيد {member.mention} | الرصيد الحالي: `{stats['balance']}`.")


@bot.command(name="resetcoins")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def resetcoins_cmd(ctx, member: discord.Member):
    stats = await bot.db.get_user_stats(ctx.guild.id, member.id)
    stats["balance"] = 0

    await bot.db.upsert_user_stats(ctx.guild.id, member.id, stats)
    await ctx.reply(f"✅ تم تصفير رصيد {member.mention} إلى `0`.")


@bot.command(name="additem")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def additem_cmd(ctx, category: str, role: discord.Role, price: int, *, name: str):
    category_clean = category.lower().strip()
    if category_clean not in ("role", "color"):
        return await ctx.reply("❌ النوع يجب أن يكون `role` أو `color`.")
    if price < 0:
        return await ctx.reply("❌ السعر يجب أن يكون رقماً موجباً.")
    if ctx.guild.me and role >= ctx.guild.me.top_role:
        return await ctx.reply("❌ رتبة السلعة أعلى من أو تساوي أعلى رتبة للبوت.")

    item_id = await bot.db.add_shop_item(ctx.guild.id, role.id, name, price, category_clean)
    await ctx.reply(f"✅ تمت إضافة السلعة رقم `#{item_id}` ({name}) بسعر `{price}`.")


@bot.command(name="shop")
@commands.guild_only()
async def shop_cmd(ctx):
    items = await bot.db.list_shop_items(ctx.guild.id)
    if not items:
        return await ctx.reply("المتجر فارغ حالياً.")

    roles_lines = []
    colors_lines = []
    for item_id, role_id, name, price, category in items:
        line = f"`#{item_id}` **{name}** — <@&{role_id}> | السعر: `{price}`"
        if category == "color":
            colors_lines.append(line)
        else:
            roles_lines.append(line)

    embed = discord.Embed(title="متجر الرتب والألوان", color=0x2ECC71)
    embed.add_field(
        name="الرتب",
        value="\n".join(roles_lines) if roles_lines else "لا توجد رتب.",
        inline=False,
    )
    embed.add_field(
        name="الألوان",
        value="\n".join(colors_lines) if colors_lines else "لا توجد ألوان.",
        inline=False,
    )
    embed.set_footer(text="للشراء استخدم: !buy <رقم_السلعة>")
    await ctx.reply(embed=embed)


@bot.command(name="buy")
@commands.guild_only()
async def buy_cmd(ctx, item_id: int):
    item = await bot.db.get_shop_item(ctx.guild.id, item_id)
    if not item:
        return await ctx.reply("❌ رقم السلعة غير موجود في المتجر.")

    _, role_id, name, price, category = item
    role = ctx.guild.get_role(role_id)
    if not role:
        return await ctx.reply("❌ الرتبة المرتبطة بهذه السلعة تم حذفها من السيرفر.")
    if ctx.guild.me and role >= ctx.guild.me.top_role:
        return await ctx.reply("❌ لا أستطيع إعطاء هذه الرتبة بسبب ترتيب الرتب.")
    if role in ctx.author.roles:
        return await ctx.reply("❌ تملك هذه الرتبة بالفعل.")

    stats = await bot.db.get_user_stats(ctx.guild.id, ctx.author.id)
    if stats["balance"] < price:
        return await ctx.reply(f"❌ رصيدك غير كافٍ. رصيدك الحالي: `{stats['balance']}` والمطلوب: `{price}`.")

    try:
        if category == "color":
            all_items = await bot.db.list_shop_items(ctx.guild.id)
            color_role_ids = {r_id for _, r_id, _, _, cat in all_items if cat == "color"}
            existing_colors = [r for r in ctx.author.roles if r.id in color_role_ids]
            if existing_colors:
                await ctx.author.remove_roles(*existing_colors, reason="تبديل رتبة لون من المتجر")

        await ctx.author.add_roles(role, reason=f"شراء من المتجر: {name}")
    except discord.Forbidden:
        return await ctx.reply("❌ أحتاج صلاحية Manage Roles لإعطاء الرتب.")

    stats["balance"] -= price
    await bot.db.upsert_user_stats(ctx.guild.id, ctx.author.id, stats)
    await ctx.reply(f"✅ تم شراء **{name}** (<@&{role.id}>) بنجاح! رصيدك المتبقي: `{stats['balance']}`.")


@bot.command(name="event")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def event_cmd(ctx, winners_count: int, title: str, *, description: str):
    if winners_count < 1:
        return await ctx.reply("❌ عدد الفائزين يجب أن يكون 1 أو أكثر.")

    embed = discord.Embed(
        title=f"فعالية: {title}",
        description=description,
        color=0xE67E22,
    )
    embed.add_field(name="عدد المشاركين", value="`0` مشارك", inline=True)
    embed.add_field(name="عدد الفائزين", value=f"`{winners_count}`", inline=True)

    view = EventJoinView(bot.db)
    msg = await ctx.send(embed=embed, view=view)
    await bot.db.create_event(msg.id, ctx.guild.id, ctx.channel.id, title, description, winners_count)


@bot.command(name="endevent")
@commands.guild_only()
@commands.has_permissions(manage_guild=True)
async def endevent_cmd(ctx, message_id: int):
    event = await bot.db.get_event(message_id)
    if not event or event["guild_id"] != ctx.guild.id:
        return await ctx.reply("❌ لم يتم العثور على فعالية بهذا الرقم.")
    if event["ended"]:
        return await ctx.reply("❌ تم إنهاء هذه الفعالية مسبقاً.")

    await bot.db.finish_event(message_id)
    pool = list(dict.fromkeys(event["participants"]))
    count = min(event["winners_count"], len(pool))
    winners = random.sample(pool, k=count) if count > 0 else []

    if winners:
        mentions = ", ".join(f"<@{uid}>" for uid in winners)
        await ctx.reply(f"🎉 انتهت فعالية **{event['title']}**! الفائزون: {mentions}")
    else:
        await ctx.reply(f"انتهت فعالية **{event['title']}** ولم يكن هناك مشاركون.")


@bot.command(name="yoru", aliases=["profile"])
@commands.guild_only()
async def yoru_cmd(ctx, member: discord.Member = None):
    target = member or ctx.author
    stats = await bot.db.get_user_stats(ctx.guild.id, target.id)
    needed = xp_needed_for_level(stats["level"])
    progress_pct = min(100, int((stats["xp"] / max(1, needed)) * 100))

    top_roles = [r.mention for r in reversed(target.roles) if r != ctx.guild.default_role][:4]
    roles_text = " • ".join(top_roles) if top_roles else "لا توجد رتب إضافية"

    embed = discord.Embed(
        title=f"YORU // {target.display_name}",
        description=f"`{target}` • ID: `{target.id}`",
        color=0x1E2430,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="LEVEL", value=f"`{stats['level']}` (`{progress_pct}%`)", inline=True)
    embed.add_field(name="XP", value=f"`{stats['xp']}/{needed}`", inline=True)
    embed.add_field(name="COINS", value=f"`{stats['balance']}`", inline=True)
    embed.add_field(name="MESSAGES", value=f"`{stats['messages_count']}`", inline=True)
    embed.add_field(name="EVENTS", value=f"`{stats['events_joined']}`", inline=True)
    embed.add_field(name="STATUS", value="`ACTIVE`", inline=True)
    embed.add_field(name="TOP ROLES", value=roles_text, inline=False)

    if target.display_avatar:
        embed.set_thumbnail(url=target.display_avatar.url)
    embed.set_footer(text="YORU PROFILE SYSTEM")

    banner_file = build_banner_file(embed)
    if banner_file:
        await ctx.reply(embed=embed, file=banner_file)
    else:
        await ctx.reply(embed=embed)


# ==========================================
# 12. تشغيل البوت
# ==========================================

if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN غير مضبوط في متغيرات البيئة.")
    bot.run(DISCORD_TOKEN)
