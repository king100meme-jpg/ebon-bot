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

    await ctx.reply(
        f"✅ تم إلغاء الرياكشن من {channel.mention}"
    )


if __name__ == "__main__":
    bot.run(DISCORD_TOKEN)
