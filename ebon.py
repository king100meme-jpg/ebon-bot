import asyncio
from collections import defaultdict
from datetime import timedelta, timezone, datetime
import json
import os
import re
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
    "Apex Legends": "🏆"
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

            await self.conn.execute(
                "PRAGMA journal_mode=WAL;"
            )

            await self.conn.execute(
                "PRAGMA synchronous=NORMAL;"
            )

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
                (guild_id,)
            ) as cur:
                row = await cur.fetchone()

        cfg = json.loads(json.dumps(DEFAULT_CFG))

        if row:
            try:
                loaded = json.loads(row[0])

                cfg.update({
                    k: v for k, v in loaded.items()
                    if k != "modules"
                })

                cfg["modules"].update(
                    loaded.get("modules", {})
                )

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
                "INSERT OR REPLACE INTO configs "
                "(guild_id, data) VALUES (?, ?)",
                (guild_id, json.dumps(cfg))
            )

            await self.conn.commit()

    async def save_backup(self, guild_id, snapshot_dict):
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        payload = json.dumps(snapshot_dict, ensure_ascii=False)

        async with self._lock:
            await self.conn.execute(
                "INSERT INTO backups (guild_id, created_at, snapshot) VALUES (?, ?, ?)",
                (guild_id, created_at, payload)
            )
            await self.conn.execute("""
                DELETE FROM backups
                WHERE guild_id = ? AND id NOT IN (
                    SELECT id FROM backups
                    WHERE guild_id = ?
                    ORDER BY id DESC LIMIT 5
                )
            """, (guild_id, guild_id))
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
                (guild_id,)
            ) as cur:
                return await cur.fetchall()


# ==========================================
# 3. نظام اختيار رولات الألعاب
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
            discord.SelectOption(
                label=game,
                value=game,
                emoji=emoji
            )
            for game, emoji in GAMES.items()
        ]

        super().__init__(
            placeholder="اختار لعبتك",
            custom_id="ebon_games_select_v1",
            min_values=0,
            max_values=len(options),
            options=options
        )

    async def callback(
        self,
        interaction: discord.Interaction
    ):

        await interaction.response.defer(
            ephemeral=True
        )

        guild = interaction.guild

        if guild is None:
            return await interaction.followup.send(
                "هذا النظام يعمل داخل السيرفر فقط.",
                ephemeral=True
            )

        selected = set(self.values)

        async with GAME_LOCKS[
            (guild.id, interaction.user.id)
        ]:

            try:

                member = await guild.fetch_member(
                    interaction.user.id
                )

                added = []
                removed = []
                unavailable = []

                for game in GAMES:

                    matches = [
                        role for role in guild.roles
                        if role.name == game
                    ]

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

                            await member.add_roles(
                                role,
                                reason="EBON Game Roles"
                            )

                        added.append(game)

                    elif role in member.roles:

                        await member.remove_roles(
                            role,
                            reason="EBON Game Roles"
                        )

                        removed.append(game)

                result = "**تم تحديث رتب ألعابك 🎮**\n"

                if added:
                    result += (
                        "\n✅ ألعابك المختارة:\n"
                        + "\n".join(
                            f"{GAMES[g]} {g}"
                            for g in added
                        )
                    )

                if removed:
                    result += (
                        "\n\n🗑️ الرتب التي تمت إزالتها:\n"
                        + "\n".join(removed)
                    )

                if unavailable:
                    result += (
                        "\n\n⚠️ رتب غير متاحة:\n"
                        + "\n".join(unavailable)
                    )

                if not added and not unavailable:
                    result += "\nلا توجد ألعاب مختارة."

                await interaction.followup.send(
                    result,
                    ephemeral=True
                )

            except discord.Forbidden:

                await interaction.followup.send(
                    "❌ تأكد من صلاحيات البوت وترتيب الرتب.",
                    ephemeral=True
                )

            except discord.HTTPException:

                await interaction.followup.send(
                    "❌ تعذر تحديث الرتب، حاول مرة أخرى.",
                    ephemeral=True
                )


class EbonGameView(discord.ui.View):

    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(EbonGameSelect())


# ==========================================
# 4. محرك البوت
# ==========================================

class FoxGuardBot(commands.Bot):

    def __init__(self):

        super().__init__(
            command_prefix=COMMAND_PREFIX,
            intents=intents
        )

        self.db = GuardDB(DB_PATH)
        self.cfg_cache = {}
        self.nuke_hits = defaultdict(list)
        self.joins = defaultdict(list)
        self.spam = defaultdict(list)
        self.recent_punished = set()
        self.actor_locks = defaultdict(asyncio.Lock)
        self.voice_lock = asyncio.Lock()

    async def setup_hook(self):

        await self.db.init()

        self.cleanup_task.start()
        self.keep_voice_alive_task.start()
        self.auto_backup_task.start()

        # استمرار قائمة الألعاب بعد إعادة التشغيل
        self.add_view(EbonGameView())

    async def close(self):

        self.cleanup_task.cancel()
        self.keep_voice_alive_task.cancel()
        self.auto_backup_task.cancel()

        await self.db.close()
        await super().close()

    async def cfg(self, guild_id, force_reload=False):

        now = time.time()
        cached = self.cfg_cache.get(guild_id)

        if (
            not force_reload
            and cached
            and now - cached[0] < 3.0
        ):
            return cached[1]

        data = await self.db.get_cfg(guild_id)

        self.cfg_cache[guild_id] = (now, data)

        return data

    async def set_cfg(self, guild_id, data):

        for uid in PERMANENT_WHITELIST_USERS:

            if uid not in data["trusted_users"]:
                data["trusted_users"].append(uid)

        await self.db.save_cfg(guild_id, data)

        self.cfg_cache[guild_id] = (
            time.time(), data
        )

    @tasks.loop(minutes=5)
    async def cleanup_task(self):

        now = time.time()

        for store, window in [
            (self.nuke_hits, 30),
            (self.joins, 30),
            (self.spam, 15)
        ]:

            for key in list(store.keys()):

                store[key] = [
                    t for t in store[key]
                    if now - t < window
                ]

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
# 5. أدوات الحماية واللوق
# ==========================================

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

    return (
        user.id in data["trusted_users"]
        or user.id in data["trusted_bots"]
    )


async def diag_log(guild, text):

    channel = guild.get_channel(
        NUKE_LOG_CHANNEL_ID
    )

    if not isinstance(channel, discord.TextChannel):

        data = await bot.cfg(guild.id)

        channel = (
            guild.get_channel(data["log_channel_id"])
            or discord.utils.get(
                guild.text_channels,
                name="logs"
            )
        )

    if isinstance(channel, discord.TextChannel):

        try:

            timestamp = datetime.now(
                timezone.utc
            ).strftime("%H:%M:%S")

            await channel.send(
                f"`[{timestamp}]` {text[:1800]}",
                allowed_mentions=discord.AllowedMentions.none()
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

            await channel.connect(
                reconnect=True,
                self_deaf=True
            )

        except Exception as e:

            await diag_log(
                channel.guild,
                f"VOICE ERROR | {e}"
            )


async def get_actor(
    guild,
    action,
    target_id=None,
    window=5.0
):

    if (
        not guild.me
        or not guild.me.guild_permissions.view_audit_log
    ):
        return None

    try:

        async for entry in guild.audit_logs(
            limit=4,
            action=action
        ):

            age = (
                discord.utils.utcnow()
                - entry.created_at
            ).total_seconds()

            if age <= window:

                if (
                    target_id is None
                    or getattr(
                        entry.target, "id", None
                    ) == target_id
                ):

                    return entry.user

    except discord.HTTPException:
        pass

    return None


async def strip_roles_only(
    guild,
    member,
    reason,
    timeout_min=30
):

    if (
        not member
        or member.bot
        or member.id == guild.owner_id
        or not guild.me
    ):
        return

    removable = [
        role for role in member.roles
        if role != guild.default_role
        and not role.managed
        and role < guild.me.top_role
    ]

    try:

        if removable:

            await member.remove_roles(
                *removable,
                reason=f"[Fox Guard] {reason}"
            )

        if (
            timeout_min > 0
            and member.top_role < guild.me.top_role
        ):

            await member.timeout(
                discord.utils.utcnow()
                + timedelta(minutes=timeout_min),
                reason=f"[Fox Guard] {reason}"
            )

    except discord.HTTPException:
        pass


async def activate_panic(guild, data, reason):

    if data.get("panic"):
        return

    data["panic"] = True

    await bot.set_cfg(guild.id, data)

    await diag_log(
        guild,
        f"🚨 تم تفعيل حالة الطوارئ: {reason}"
    )


async def enforce_defense(
    guild,
    actor,
    module_key,
    reason,
    critical=False,
    trigger_panic_on_multi=False
):

    if not actor or await is_trusted(guild, actor):
        return False

    data = await bot.cfg(guild.id)

    modules = data["modules"]

    if (
        not modules.get("anti_nuke", True)
        or not modules.get(module_key, True)
    ):
        return False

    async with bot.actor_locks[
        (guild.id, actor.id)
    ]:

        now = time.time()

        bucket = (
            guild.id,
            actor.id,
            module_key
        )

        bot.nuke_hits[bucket] = [
            t for t in bot.nuke_hits[bucket]
            if now - t < 15
        ]

        bot.nuke_hits[bucket].append(now)

        total_recent = sum(
            1
            for (gid, uid, _), timestamps
            in bot.nuke_hits.items()
            if gid == guild.id
            and uid == actor.id
            and any(now - x < 10 for x in timestamps)
        )

        if (
            not critical
            and len(bot.nuke_hits[bucket])
            < data["nuke_limit"]
            and total_recent < 3
        ):
            return False

        mark = (guild.id, actor.id)

        if mark in bot.recent_punished:
            return True

        bot.recent_punished.add(mark)

        bot.loop.call_later(
            8,
            lambda: bot.recent_punished.discard(mark)
        )

        member = guild.get_member(actor.id)

        if member:

            await strip_roles_only(
                guild,
                member,
                reason,
                data.get("timeout_minutes", 30)
            )

        if (
            trigger_panic_on_multi
            and total_recent >= 3
            and not data["panic"]
        ):

            await activate_panic(
                guild,
                data,
                f"هجوم متزامن من {actor.id}"
            )

        await diag_log(
            guild,
            f"🚨 محاولة تخريب | {actor.id} | {reason}"
        )

        return True


def has_dangerous_perms(perms):

    return any([
        perms.administrator,
        perms.manage_guild,
        perms.ban_members,
        perms.kick_members,
        perms.manage_roles,
        perms.manage_channels,
        perms.manage_webhooks,
        perms.moderate_members
    ])


# ==========================================
# 6. أحداث البوت والحماية
# ==========================================

@bot.event
async def on_ready():

    print(f"✅ Fox Guard ONLINE: {bot.user}")

    await bot.change_presence(
        activity=discord.Game(
            name="انا من صنع العم فوكس"
        )
    )

    await asyncio.sleep(3)
    await ensure_voice_channel()


@bot.event
async def on_voice_state_update(member, before, after):

    if bot.user and member.id == bot.user.id:

        if (
            after.channel is None
            or after.channel.id != VOICE_CHANNEL_ID
        ):

            await asyncio.sleep(2)
            await ensure_voice_channel()

        return

    if before.channel and after.channel is None:

        actor = await get_actor(
            member.guild,
            discord.AuditLogAction.member_disconnect,
            member.id,
            window=4.0
        )

        await enforce_defense(
            member.guild,
            actor,
            "anti_nuke",
            "فصل غير مصرح من الصوت"
        )


@bot.event
async def on_guild_channel_delete(channel):

    guild = channel.guild

    actor = await get_actor(
        guild,
        discord.AuditLogAction.channel_delete,
        channel.id
    )

    punished = await enforce_defense(
        guild,
        actor,
        "anti_channel",
        "حذف روم بدون وايت ليست",
        critical=True,
        trigger_panic_on_multi=True
    )

    if punished:

        try:
            await channel.clone(
                reason="[Fox Guard] استعادة روم محذوف"
            )

        except discord.HTTPException:
            pass


@bot.event
async def on_guild_channel_create(channel):

    actor = await get_actor(
        channel.guild,
        discord.AuditLogAction.channel_create,
        channel.id
    )

    await enforce_defense(
        channel.guild,
        actor,
        "anti_channel",
        "إنشاء رومات بدون وايت ليست",
        trigger_panic_on_multi=True
    )


@bot.event
async def on_guild_channel_update(before, after):

    actor = await get_actor(
        after.guild,
        discord.AuditLogAction.channel_update,
        after.id
    )

    await enforce_defense(
        after.guild,
        actor,
        "anti_channel",
        "تعديل روم بدون وايت ليست"
    )


@bot.event
async def on_member_update(before, after):

    if before.roles == after.roles:
        return

    added = [
        role for role in after.roles
        if role not in before.roles
    ]

    dangerous = [
        role for role in added
        if role.permissions.administrator
    ]

    if not dangerous:
        return

    actor = await get_actor(
        after.guild,
        discord.AuditLogAction.member_role_update,
        after.id
    )

    if actor and not await is_trusted(
        after.guild, actor
    ):

        try:

            await after.remove_roles(
                *dangerous,
                reason="[Fox Guard] منع إعطاء إدارة"
            )

        except discord.HTTPException:
            pass

        await enforce_defense(
            after.guild,
            actor,
            "anti_admin",
            "إعطاء Administrator بدون وايت ليست",
            critical=True,
            trigger_panic_on_multi=True
        )


@bot.event
async def on_guild_role_delete(role):

    guild = role.guild
    data = await bot.cfg(guild.id)

    actor = await get_actor(
        guild,
        discord.AuditLogAction.role_delete,
        role.id
    )

    critical = (
        role.id in data["protected_roles"]
        or role.permissions.administrator
    )

    punished = await enforce_defense(
        guild,
        actor,
        "anti_role",
        "حذف رتبة بدون وايت ليست",
        critical=critical,
        trigger_panic_on_multi=True
    )

    if punished:

        try:

            await guild.create_role(
                name=role.name,
                permissions=role.permissions,
                color=role.color,
                hoist=role.hoist,
                mentionable=role.mentionable,
                reason="[Fox Guard] استعادة رتبة"
            )

        except discord.HTTPException:
            pass


@bot.event
async def on_guild_role_update(before, after):

    guild = after.guild
    data = await bot.cfg(guild.id)

    actor = await get_actor(
        guild,
        discord.AuditLogAction.role_update,
        after.id
    )

    escalated = (
        not has_dangerous_perms(before.permissions)
        and has_dangerous_perms(after.permissions)
    )

    if (
        escalated
        and actor
        and not await is_trusted(guild, actor)
    ):

        try:

            await after.edit(
                permissions=before.permissions,
                reason="[Fox Guard] منع تصعيد الصلاحيات"
            )

        except discord.HTTPException:
            pass

        await enforce_defense(
            guild,
            actor,
            "anti_admin",
            "تصعيد صلاحيات رتبة",
            critical=True
        )

    elif after.id in data["protected_roles"]:

        await enforce_defense(
            guild,
            actor,
            "anti_role",
            "تعديل رتبة محمية",
            critical=True
        )


@bot.event
async def on_member_ban(guild, user):

    actor = await get_actor(
        guild,
        discord.AuditLogAction.ban,
        user.id
    )

    await enforce_defense(
        guild,
        actor,
        "anti_admin",
        "حظر بدون وايت ليست",
        critical=True
    )


@bot.event
async def on_member_remove(member):

    actor = await get_actor(
        member.guild,
        discord.AuditLogAction.kick,
        member.id,
        window=4.0
    )

    await enforce_defense(
        member.guild,
        actor,
        "anti_admin",
        "طرد بدون وايت ليست",
        critical=True
    )


@bot.event
async def on_webhooks_update(channel):

    guild = channel.guild

    actor = await get_actor(
        guild,
        discord.AuditLogAction.webhook_create
    )

    if actor and not await is_trusted(guild, actor):

        try:

            for webhook in await channel.webhooks():

                if webhook.user and webhook.user.id == actor.id:

                    await webhook.delete(
                        reason="Fox Guard"
                    )

        except discord.HTTPException:
            pass

        await enforce_defense(
            guild,
            actor,
            "anti_nuke",
            "إنشاء Webhook غير مصرح",
            critical=True
        )


@bot.event
async def on_member_join(member):

    guild = member.guild
    data = await bot.cfg(guild.id)

    if member.bot:

        if member.id not in data["trusted_bots"]:

            actor = await get_actor(
                guild,
                discord.AuditLogAction.bot_add,
                member.id
            )

            await enforce_defense(
                guild,
                actor,
                "anti_bot",
                f"إضافة بوت غير مصرح: {member.name}",
                critical=True
            )

        return

    if data["modules"].get("anti_raid", True):

        now = time.time()

        bot.joins[guild.id] = [
            t for t in bot.joins[guild.id]
            if now - t < data["raid_window"]
        ]

        bot.joins[guild.id].append(now)

        if (
            len(bot.joins[guild.id])
            >= data["raid_joins"]
            and not data["panic"]
        ):

            await activate_panic(
                guild,
                data,
                "دخول جماعي سريع"
            )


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
        color=0x4263A8
    )

    if ctx.guild.icon:
        embed.set_thumbnail(
            url=ctx.guild.icon.url
        )

    embed.set_footer(
        text="EBON • Gaming Community"
    )

    await ctx.send(
        embed=embed,
        view=EbonGameView()
    )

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
async def say_cmd(
    ctx,
    channel: discord.TextChannel,
    *,
    message: str
):

    if len(message) > 2000:

        return await ctx.reply(
            "❌ الرسالة يجب ألا تتجاوز 2000 حرف."
        )

    if not channel.permissions_for(ctx.author).send_messages:

        return await ctx.reply(
            "❌ لا تملك صلاحية الإرسال في الروم."
        )

    try:

        await channel.send(
            message,
            allowed_mentions=discord.AllowedMentions.none()
        )

    except discord.Forbidden:

        return await ctx.reply(
            "❌ البوت لا يملك صلاحية الإرسال بهذا الروم."
        )

    except discord.HTTPException:

        return await ctx.reply(
            "❌ تعذر إرسال الرسالة."
        )

    try:

        await ctx.message.add_reaction("✅")

    except discord.HTTPException:
        pass

    await diag_log(
        ctx.guild,
        f"أمر قول | المستخدم {ctx.author.id} "
        f"| الروم {channel.id}"
    )


# ==========================================
# 9. نظام الإعلانات
# ==========================================

@bot.command(name="bc")
@commands.guild_only()
@commands.has_permissions(administrator=True)
@commands.cooldown(1, 20, commands.BucketType.guild)
async def bc_cmd(ctx, *, message: str):

    await ctx.send(
        message,
        allowed_mentions=discord.AllowedMentions.none()
    )


@bot.command(name="bcadmin")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def bcadmin_cmd(
    ctx,
    channel: discord.TextChannel,
    *,
    message: str
):

    if channel.permissions_for(
        ctx.guild.default_role
    ).view_channel:

        return await ctx.reply(
            "❌ اختر روم إدارة خاصاً."
        )

    await channel.send(
        message,
        allowed_mentions=discord.AllowedMentions.none()
    )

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

        return await ctx.reply(
            "❌ أرسل رابط صورة صالحاً."
        )

    data = await bot.cfg(ctx.guild.id)

    data["lines"][str(ctx.channel.id)] = url

    await bot.set_cfg(ctx.guild.id, data)

    await ctx.reply("✅ تم تفعيل الخط.")


@bot.command(name="cunlike")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def cunlike_cmd(ctx):

    data = await bot.cfg(ctx.guild.id)

    data["lines"].pop(
        str(ctx.channel.id), None
    )

    await bot.set_cfg(ctx.guild.id, data)

    await ctx.reply("✅ تم إلغاء الخط.")


@bot.command(name="caddreaction")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def caddreaction_cmd(
    ctx,
    emoji: str,
    channel: discord.TextChannel = None
):

    channel = channel or ctx.channel

    data = await bot.cfg(ctx.guild.id)

    data["auto_reactions"][
        str(channel.id)
    ] = emoji

    await bot.set_cfg(ctx.guild.id, data)

    await ctx.reply(
        f"✅ تم تفعيل الرياكشن في {channel.mention}"
    )


@bot.command(name="cremovereaction")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def cremovereaction_cmd(
    ctx,
    channel: discord.TextChannel = None
):

    channel = channel or ctx.channel

    data = await bot.cfg(ctx.guild.id)

    data["auto_reactions"].pop(
        str(channel.id), None
    )

    await bot.set_cfg(ctx.guild.id, data)

    await ctx.reply("✅ تم إلغاء الرياكشن.")


@bot.command(name="creactionlist")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def creactionlist_cmd(ctx):

    data = await bot.cfg(ctx.guild.id)

    result = "\n".join(
        f"<#{channel}> — {emoji}"
        for channel, emoji
        in data["auto_reactions"].items()
    )

    await ctx.send(
        result or "لا توجد رومات مفعلة."
    )


# ==========================================
# 11. نظام حذف الرسائل النصية من الميديا
# ==========================================

@bot.command(name="caddclearchat")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def caddclearchat_cmd(
    ctx,
    channel: discord.TextChannel = None
):

    channel = channel or ctx.channel

    data = await bot.cfg(ctx.guild.id)

    if channel.id not in data["auto_clear"]:
        data["auto_clear"].append(channel.id)

    await bot.set_cfg(ctx.guild.id, data)

    await ctx.reply("✅ تم تفعيل حذف النصوص.")


@bot.command(name="cremoveclearchat")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def cremoveclearchat_cmd(
    ctx,
    channel: discord.TextChannel = None
):

    channel = channel or ctx.channel

    data = await bot.cfg(ctx.guild.id)

    if channel.id in data["auto_clear"]:
        data["auto_clear"].remove(channel.id)

    await bot.set_cfg(ctx.guild.id, data)

    await ctx.reply("✅ تم إيقاف حذف النصوص.")


@bot.command(name="cclearchatlist")
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def cclearchatlist_cmd(ctx):

    data = await bot.cfg(ctx.guild.id)

    result = "\n".join(
        f"<#{channel_id}>"
        for channel_id in data["auto_clear"]
    )

    await ctx.send(
        result or "لا توجد رومات مفعلة."
    )


# ==========================================
# 12. أوامر الوايت ليست
# ==========================================

@bot.command(name="caddwhitelist")
@commands.guild_only()
async def add_whitelist_cmd(
    ctx,
    member: discord.Member
):

    if ctx.author.id != ctx.guild.owner_id:
        return

    data = await bot.cfg(ctx.guild.id)

    if member.id not in data["trusted_users"]:
        data["trusted_users"].append(member.id)
        await bot.set_cfg(ctx.guild.id, data)

    await ctx.reply(f"✅ تمت إضافة {member.mention} إلى الوايت ليست.")


# ==========================================
# 13. نظام النسخ الاحتياطي والاستعادة الكاملة
# ==========================================

def serialize_overwrites(guild, channel):
    result = []
    for target, overwrite in channel.overwrites.items():
        allow, deny = overwrite.pair()
        if isinstance(target, discord.Role):
            result.append({
                "type": "role",
                "id": target.id,
                "name": target.name,
                "is_everyone": target == guild.default_role,
                "allow": allow.value,
                "deny": deny.value
            })
        elif isinstance(target, discord.Member):
            result.append({
                "type": "member",
                "id": target.id,
                "allow": allow.value,
                "deny": deny.value
            })
    return result


def create_guild_snapshot(guild: discord.Guild):
    # 1. حفظ الرتب (من الأدنى للأعلى)
    roles_data = []
    for role in sorted(guild.roles, key=lambda r: r.position):
        if role.managed:
            continue
        roles_data.append({
            "id": role.id,
            "name": role.name,
            "is_everyone": role == guild.default_role,
            "permissions": role.permissions.value,
            "color": role.color.value,
            "hoist": role.hoist,
            "mentionable": role.mentionable,
            "position": role.position
        })

    # 2. حفظ الكاتيجوري
    categories_data = []
    for cat in sorted(guild.categories, key=lambda c: c.position):
        categories_data.append({
            "id": cat.id,
            "name": cat.name,
            "position": cat.position,
            "overwrites": serialize_overwrites(guild, cat)
        })

    # 3. حفظ الرومات النصية والصوتية
    channels_data = []
    for ch in sorted(guild.channels, key=lambda c: c.position):
        if isinstance(ch, discord.CategoryChannel):
            continue
        if isinstance(ch, discord.TextChannel):
            channels_data.append({
                "type": "text",
                "id": ch.id,
                "name": ch.name,
                "category_id": ch.category_id,
                "category_name": ch.category.name if ch.category else None,
                "position": ch.position,
                "topic": ch.topic,
                "slowmode": ch.slowmode_delay,
                "nsfw": ch.nsfw,
                "overwrites": serialize_overwrites(guild, ch)
            })
        elif isinstance(ch, discord.VoiceChannel):
            channels_data.append({
                "type": "voice",
                "id": ch.id,
                "name": ch.name,
                "category_id": ch.category_id,
                "category_name": ch.category.name if ch.category else None,
                "position": ch.position,
                "bitrate": ch.bitrate,
                "user_limit": ch.user_limit,
                "overwrites": serialize_overwrites(guild, ch)
            })

    # 4. حفظ رتب الأعضاء
    members_roles = {}
    for member in guild.members:
        if member.bot:
            continue
        user_roles = [
            r.name for r in member.roles
            if r != guild.default_role and not r.managed
        ]
        if user_roles:
            members_roles[str(member.id)] = user_roles

    return {
        "guild_name": guild.name,
        "roles": roles_data,
        "categories": categories_data,
        "channels": channels_data,
        "members_roles": members_roles
    }


def build_overwrites(guild, raw_overwrites, role_map_by_id, role_map_by_name):
    overwrites = {}
    for ow in raw_overwrites:
        allow = discord.Permissions(ow["allow"])
        deny = discord.Permissions(ow["deny"])
        target = None

        if ow["type"] == "role":
            if ow.get("is_everyone"):
                target = guild.default_role
            else:
                target = (
                    role_map_by_id.get(ow["id"])
                    or role_map_by_name.get(ow["name"])
                )
        elif ow["type"] == "member":
            target = guild.get_member(ow["id"])

        if target:
            overwrites[target] = discord.PermissionOverwrite.from_pair(allow, deny)

    return overwrites


async def execute_full_restore(guild: discord.Guild, snapshot: dict):
    bot_top_pos = guild.me.top_role.position if guild.me else 0
    role_map_by_id = {}
    role_map_by_name = {}

    # ------------------------------------------
    # المرحلة 1: استرجاع الرتب وصلاحياتها
    # ------------------------------------------
    for r_data in snapshot.get("roles", []):
        perms = discord.Permissions(r_data["permissions"])

        if r_data.get("is_everyone"):
            try:
                await guild.default_role.edit(
                    permissions=perms,
                    reason="[Fox Guard] استعادة صلاحيات everyone"
                )
            except discord.HTTPException:
                pass
            role_map_by_id[r_data["id"]] = guild.default_role
            role_map_by_name[guild.default_role.name] = guild.default_role
            continue

        existing = (
            guild.get_role(r_data["id"])
            or discord.utils.get(guild.roles, name=r_data["name"])
        )

        if existing:
            if existing.position < bot_top_pos and not existing.managed:
                try:
                    await existing.edit(
                        name=r_data["name"],
                        permissions=perms,
                        color=discord.Color(r_data["color"]),
                        hoist=r_data["hoist"],
                        mentionable=r_data["mentionable"],
                        reason="[Fox Guard] استعادة إعدادات الرتبة"
                    )
                except discord.HTTPException:
                    pass
            role_map_by_id[r_data["id"]] = existing
            role_map_by_name[existing.name] = existing
        else:
            try:
                new_role = await guild.create_role(
                    name=r_data["name"],
                    permissions=perms,
                    color=discord.Color(r_data["color"]),
                    hoist=r_data["hoist"],
                    mentionable=r_data["mentionable"],
                    reason="[Fox Guard] استعادة رتبة محذوفة"
                )
                role_map_by_id[r_data["id"]] = new_role
                role_map_by_name[new_role.name] = new_role
                await asyncio.sleep(0.35)
            except discord.HTTPException:
                pass

    # إعادة ترتيب الرتب
    positions = {}
    for r_data in snapshot.get("roles", []):
        if r_data.get("is_everyone"):
            continue
        role_obj = role_map_by_id.get(r_data["id"])
        if role_obj and role_obj.position < bot_top_pos:
            target_pos = min(r_data["position"], max(1, bot_top_pos - 1))
            positions[role_obj] = target_pos

    if positions:
        try:
            await guild.edit_role_positions(positions=positions)
        except discord.HTTPException:
            pass

    # ------------------------------------------
    # المرحلة 2: استرجاع الكاتيجوري وصلاحياتها
    # ------------------------------------------
    cat_map_by_id = {}
    cat_map_by_name = {}

    for c_data in snapshot.get("categories", []):
        ow = build_overwrites(
            guild, c_data["overwrites"], role_map_by_id, role_map_by_name
        )
        existing_cat = (
            guild.get_channel(c_data["id"])
            or discord.utils.get(guild.categories, name=c_data["name"])
        )

        if isinstance(existing_cat, discord.CategoryChannel):
            try:
                await existing_cat.edit(
                    name=c_data["name"],
                    overwrites=ow,
                    position=c_data["position"],
                    reason="[Fox Guard] استعادة كاتيجوري"
                )
            except discord.HTTPException:
                pass
            cat_map_by_id[c_data["id"]] = existing_cat
            cat_map_by_name[existing_cat.name] = existing_cat
        else:
            try:
                new_cat = await guild.create_category(
                    name=c_data["name"],
                    overwrites=ow,
                    reason="[Fox Guard] استعادة كاتيجوري محذوف"
                )
                cat_map_by_id[c_data["id"]] = new_cat
                cat_map_by_name[new_cat.name] = new_cat
                await asyncio.sleep(0.35)
            except discord.HTTPException:
                pass

    # ------------------------------------------
    # المرحلة 3: استرجاع الرومات وصلاحياتها
    # ------------------------------------------
    for ch_data in snapshot.get("channels", []):
        ow = build_overwrites(
            guild, ch_data["overwrites"], role_map_by_id, role_map_by_name
        )
        category = (
            cat_map_by_id.get(ch_data.get("category_id"))
            or cat_map_by_name.get(ch_data.get("category_name"))
        )

        existing_ch = guild.get_channel(ch_data["id"])
        if not existing_ch:
            pool = guild.text_channels if ch_data["type"] == "text" else guild.voice_channels
            existing_ch = discord.utils.get(
                pool, name=ch_data["name"], category=category
            )

        if existing_ch:
            try:
                if ch_data["type"] == "text" and isinstance(existing_ch, discord.TextChannel):
                    await existing_ch.edit(
                        name=ch_data["name"],
                        category=category,
                        topic=ch_data.get("topic"),
                        slowmode_delay=ch_data.get("slowmode", 0),
                        nsfw=ch_data.get("nsfw", False),
                        overwrites=ow,
                        reason="[Fox Guard] استعادة روم نصي"
                    )
                elif ch_data["type"] == "voice" and isinstance(existing_ch, discord.VoiceChannel):
                    await existing_ch.edit(
                        name=ch_data["name"],
                        category=category,
                        bitrate=min(ch_data.get("bitrate", 64000), guild.bitrate_limit),
                        user_limit=ch_data.get("user_limit", 0),
                        overwrites=ow,
                        reason="[Fox Guard] استعادة روم صوتي"
                    )
            except discord.HTTPException:
                pass
        else:
            try:
                if ch_data["type"] == "text":
                    await guild.create_text_channel(
                        name=ch_data["name"],
                        category=category,
                        topic=ch_data.get("topic"),
                        slowmode_delay=ch_data.get("slowmode", 0),
                        nsfw=ch_data.get("nsfw", False),
                        overwrites=ow,
                        reason="[Fox Guard] استعادة روم نصي محذوف"
                    )
                elif ch_data["type"] == "voice":
                    await guild.create_voice_channel(
                        name=ch_data["name"],
                        category=category,
                        bitrate=min(ch_data.get("bitrate", 64000), guild.bitrate_limit),
                        user_limit=ch_data.get("user_limit", 0),
                        overwrites=ow,
                        reason="[Fox Guard] استعادة روم صوتي محذوف"
                    )
                await asyncio.sleep(0.35)
            except discord.HTTPException:
                pass

    # ------------------------------------------
    # المرحلة 4: إرجاع الرتب لجميع الأعضاء
    # ------------------------------------------
    restored_members = 0
    members_roles = snapshot.get("members_roles", {})

    for uid_str, role_names in members_roles.items():
        member = guild.get_member(int(uid_str))
        if not member or member.bot:
            continue

        roles_to_add = []
        for r_name in role_names:
            role_obj = role_map_by_name.get(r_name)
            if (
                role_obj
                and role_obj != guild.default_role
                and not role_obj.managed
                and role_obj.position < bot_top_pos
                and role_obj not in member.roles
            ):
                roles_to_add.append(role_obj)

        if roles_to_add:
            try:
                await member.add_roles(
                    *roles_to_add,
                    reason="[Fox Guard] استعادة رتب الأعضاء"
                )
                restored_members += 1
                await asyncio.sleep(0.4)
            except discord.HTTPException:
                pass

    return restored_members


@bot.command(name="backup")
@commands.guild_only()
async def backup_cmd(ctx):
    if not await is_trusted(ctx.guild, ctx.author):
        return await ctx.reply("❌ هذا الأمر متاح للموثوقين فقط.")

    msg = await ctx.reply("⏳ جاري التقاط نسخة احتياطية كاملة للسيرفر...")
    snapshot = create_guild_snapshot(ctx.guild)
    await bot.db.save_backup(ctx.guild.id, snapshot)

    await msg.edit(
        content=(
            f"✅ **تم حفظ النسخة الاحتياطية الكاملة بنجاح**\n"
            f"• الرتب المحفوظة: `{len(snapshot['roles'])}`\n"
            f"• الكاتيجوري: `{len(snapshot['categories'])}`\n"
            f"• الرومات: `{len(snapshot['channels'])}`\n"
            f"• الأعضاء المحفوظة رتبهم: `{len(snapshot['members_roles'])}`"
        )
    )


@bot.command(name="backups")
@commands.guild_only()
async def backups_list_cmd(ctx):
    if not await is_trusted(ctx.guild, ctx.author):
        return await ctx.reply("❌ هذا الأمر متاح للموثوقين فقط.")

    rows = await bot.db.list_backups(ctx.guild.id)
    if not rows:
        return await ctx.reply("⚠️ لا توجد أي نسخ احتياطية محفوظة حتى الآن.")

    lines = [f"• **رقم النسخة:** `{r[0]}` — 📅 `{r[1]}`" for r in rows]
    await ctx.reply("📦 **آخر النسخ الاحتياطية المحفوظة:**\n" + "\n".join(lines))


@bot.command(name="restore")
@commands.guild_only()
async def restore_cmd(ctx, backup_id: int = None):
    if ctx.author.id != ctx.guild.owner_id and ctx.author.id != OWNER_FATHER_ID:
        return await ctx.reply("❌ أمر الاسترجاع الكامل محصور لصاحب السيرفر فقط.")

    backup = await bot.db.get_backup(ctx.guild.id, backup_id)
    if not backup:
        return await ctx.reply("❌ لم يتم العثور على نسخة احتياطية.")

    status_msg = await ctx.reply(
        f"🔄 **بدأت عملية الاستعادة الكاملة من النسخة `{backup['id']}` (`{backup['created_at']}`)**\n"
        "جاري استرجاع الرتب، الرومات، الصلاحيات، ورتب الأعضاء..."
    )

    restored_members = await execute_full_restore(ctx.guild, backup["data"])

    await diag_log(
        ctx.guild,
        f"✅ تمت الاستعادة الكاملة للسيرفر من النسخة #{backup['id']} بواسطة {ctx.author.id}"
    )

    try:
        await status_msg.edit(
            content=(
                f"✅ **تم استرجاع السيرفر بالكامل بنجاح!**\n"
                f"• النسخة المستخدمة: `#{backup['id']}`\n"
                f"• عدد الأعضاء الذين أُعيدت لهم رتبهم: `{restored_members}`"
            )
        )
    except discord.HTTPException:
        await ctx.send(f"✅ تم استرجاع السيرفر بالكامل بنجاح! (أُعيدت رتب `{restored_members}` عضو).")


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
