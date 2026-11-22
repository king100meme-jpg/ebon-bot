import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import os
import re
import time

import aiosqlite
import discord
from discord.ext import commands, tasks
from google import genai
from google.genai import types

# ==========================================
# 1. الإعدادات الأساسية
# ==========================================

COMMAND_PREFIX = "!"
DB_PATH = os.getenv("GUARD_DB_PATH", "fox_guard.db")
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")

# الرياكشن التلقائي
REACTION_CHANNEL_ID = 1559179188987109527
REACTION_EMOJI_IDS = [
    1564627151246856362,
    1567208015491244233,
    1564620348295614495,
]

# الروم الصوتي للثبات 24 ساعة
VOICE_CHANNEL_ID = 1559179127389691945
VOICE_CHECK_INTERVAL = 60

# روم لوق محاولات التخريب (لوق-تخريب)
NUKE_LOG_CHANNEL_ID = 1573623918839992370

# آيدي الأب اللي يتكلم معاه البوت ويناديه بابا
OWNER_FATHER_ID = 292784680330330112

# قائمة الوايت ليست الدائمة (تُدمج تلقائياً في قاعدة البيانات)
PERMANENT_WHITELIST_USERS = [
    277573839528001556,
    1450191311633252464,
    1409076234905714744,
    766856376940494879,
    1137102098085978285,
    983922758251577435,
]

ai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

AI_SYSTEM_PROMPT = (
    "أنت 'فوكس'، حارس السيرفر ومساعده الذكي. "
    "أسلوبك خشن وله هيبة وثقة عالية، بلهجة خليجية شبابية حماسية، لكنك خفيف، ذكي، سريع بديهة، وإيجابي ومفعم بالطاقة—أبداً مو سلبي ولا ثقيل دم ولا كئيب. "
    "إذا كان المتحدث هو أبوك، تناديه دايم 'بابا' وتحترمه وتنفّذ أوامره وتجاوبه بنفس الهيبة والخشونة المحببة مع روح حماسية وخفة ظل بدون مياعة. "
    "إذا كان المتحدث شخص ثاني غير أبوك، ترد عليه بجلافة وبرود خفيف ومختصر وتوضح له إنك ما تسولف إلا مع أبوك، بدون سب أو قذف أو مخالفات لقوانين دسكورد."
)

intents = discord.Intents.all()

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
    # إضافات الأوامر الجديدة (cline / creactrole / caddreaction / caddclearchat)
    "lines": {},           # {channel_id_str: image_url}
    "reaction_roles": {},  # {message_id_str: {emoji_str: role_id}}
    "auto_reactions": {},  # {channel_id_str: emoji_str}
    "auto_clear": [],      # [channel_id_int, ...]
}

# ==========================================
# 2. قاعدة البيانات (خفيفة وسريعة)
# ==========================================

class GuardDB:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None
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
            await self.conn.commit()

    async def close(self):
        async with self._lock:
            if self.conn:
                await self.conn.close()
                self.conn = None

    async def get_cfg(self, guild_id: int) -> dict:
        async with self._lock:
            async with self.conn.execute("SELECT data FROM configs WHERE guild_id = ?", (guild_id,)) as cur:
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

    async def save_cfg(self, guild_id: int, cfg: dict):
        payload = json.dumps(cfg)
        async with self._lock:
            await self.conn.execute(
                "INSERT OR REPLACE INTO configs (guild_id, data) VALUES (?, ?)",
                (guild_id, payload),
            )
            await self.conn.commit()

    async def save_backup(self, guild_id: int, snap: dict) -> int:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        payload = json.dumps(snap)
        async with self._lock:
            cur = await self.conn.execute(
                "INSERT INTO backups (guild_id, created_at, snapshot) VALUES (?, ?, ?)",
                (guild_id, stamp, payload),
            )
            await self.conn.execute(
                "DELETE FROM backups WHERE guild_id = ? AND id NOT IN (SELECT id FROM backups WHERE guild_id = ? ORDER BY id DESC LIMIT 10)",
                (guild_id, guild_id),
            )
            await self.conn.commit()
            return cur.lastrowid

    async def get_backup(self, guild_id: int, backup_id: int | None = None):
        if backup_id is not None:
            q, p = "SELECT snapshot FROM backups WHERE guild_id = ? AND id = ?", (guild_id, backup_id)
        else:
            q, p = "SELECT snapshot FROM backups WHERE guild_id = ? ORDER BY id DESC LIMIT 1", (guild_id,)
        async with self._lock:
            async with self.conn.execute(q, p) as cur:
                row = await cur.fetchone()
        if not row:
            return None
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return None

# ==========================================
# 3. محرك الحماية والذاكرة المؤقتة
# ==========================================

class FoxGuardBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix=COMMAND_PREFIX, intents=intents)
        self.db = GuardDB(DB_PATH)
        self.cfg_cache: dict[int, tuple[float, dict]] = {}
        self.nuke_hits: dict[tuple, list[float]] = defaultdict(list)
        self.joins: dict[int, list[float]] = defaultdict(list)
        self.spam: dict[tuple, list[float]] = defaultdict(list)
        self.recent_punished: set[tuple] = set()
        self.actor_locks: dict[tuple, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.voice_lock = asyncio.Lock()

    async def setup_hook(self):
        await self.db.init()
        self.cleanup_task.start()
        self.keep_voice_alive_task.start()

    async def close(self):
        self.cleanup_task.cancel()
        self.keep_voice_alive_task.cancel()
        await self.db.close()
        await super().close()

    async def cfg(self, guild_id: int, force_reload: bool = False) -> dict:
        now = time.time()
        cached = self.cfg_cache.get(guild_id)
        if not force_reload and cached and (now - cached[0]) < 3.0:
            return cached[1]
        data = await self.db.get_cfg(guild_id)
        self.cfg_cache[guild_id] = (now, data)
        return data

    async def set_cfg(self, guild_id: int, data: dict):
        for uid in PERMANENT_WHITELIST_USERS:
            if uid not in data["trusted_users"]:
                data["trusted_users"].append(uid)
        await self.db.save_cfg(guild_id, data)
        self.cfg_cache[guild_id] = (time.time(), data)

    @tasks.loop(minutes=5)
    async def cleanup_task(self):
        now = time.time()
        for k in list(self.nuke_hits.keys()):
            self.nuke_hits[k] = [t for t in self.nuke_hits[k] if now - t < 30]
            if not self.nuke_hits[k]:
                del self.nuke_hits[k]
        for gid in list(self.joins.keys()):
            self.joins[gid] = [t for t in self.joins[gid] if now - t < 30]
            if not self.joins[gid]:
                del self.joins[gid]
        for k in list(self.spam.keys()):
            self.spam[k] = [t for t in self.spam[k] if now - t < 15]
            if not self.spam[k]:
                del self.spam[k]

    @tasks.loop(seconds=VOICE_CHECK_INTERVAL)
    async def keep_voice_alive_task(self):
        await self.wait_until_ready()
        await ensure_voice_channel()

bot = FoxGuardBot()

# ==========================================
# 4. أدوات التنفيذ السريع والذكاء الاصطناعي واللوق
# ==========================================

async def generate_rough_reply(user_name: str, prompt_text: str, is_father: bool) -> str:
    if not ai_client:
        return (
            "بابا، مفتاح الذكاء الاصطناعي مو مضاف في الخادم الحين، نركّبه ونولّعها."
            if is_father
            else "ما أتكلم إلا مع أبوي."
        )

    role_context = (
        f"المتحدث هو أبوك ({user_name})، نادِه 'بابا' وجاوبه بحماس وهيبة وخفة بدون سلبية أو ثقل: {prompt_text}"
        if is_father
        else f"المتحدث شخص عادي ({user_name}) وليس أبوك، رد عليه ببرود وجلافة مختصرة إنك ما تتكلم إلا مع أبوك: {prompt_text}"
    )

    max_retries = 5
    for attempt in range(max_retries):
        try:
            response = await asyncio.wait_for(
                ai_client.aio.models.generate_content(
                    model=GEMINI_MODEL,
                    contents=role_context,
                    config=types.GenerateContentConfig(
                        system_instruction=AI_SYSTEM_PROMPT,
                        temperature=0.85,
                        max_output_tokens=250,
                    ),
                ),
                timeout=15.0,
            )
            text = (response.text or "").strip()
            if text:
                return text[:1900]
        except asyncio.TimeoutError:
            print(f"AI Error: Timeout on {GEMINI_MODEL} (attempt {attempt + 1}/{max_retries})")
            if attempt < max_retries - 1:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
        except Exception as e:
            err_str = str(e)
            print(f"AI Error: {GEMINI_MODEL} (attempt {attempt + 1}/{max_retries}) -> {err_str}")
            if ("503" in err_str or "UNAVAILABLE" in err_str or "429" in err_str) and attempt < max_retries - 1:
                await asyncio.sleep(1.5 * (attempt + 1))
                continue
            break

    return (
        "بابا، سيرفرات قوقل مضغوطة حالياً، عطني شوي وجرّب مرة ثانية."
        if is_father
        else "ما عندي كلام لك."
    )

def get_reaction_emojis(guild: discord.Guild):
    emojis = []
    for eid in REACTION_EMOJI_IDS:
        em = guild.get_emoji(eid)
        emojis.append(em if em is not None else discord.PartialEmoji(name="emoji", id=eid))
    return emojis

async def is_trusted(guild: discord.Guild, user: discord.abc.User | None) -> bool:
    if not user:
        return False
    if (
        user.id == guild.owner_id
        or (bot.user and user.id == bot.user.id)
        or (OWNER_FATHER_ID and user.id == OWNER_FATHER_ID)
        or user.id in PERMANENT_WHITELIST_USERS
    ):
        return True
    data = await bot.cfg(guild.id)
    return user.id in data["trusted_users"] or user.id in data["trusted_bots"]

async def can_manage_trust(guild: discord.Guild, member: discord.Member) -> bool:
    if await is_trusted(guild, member):
        return True
    if guild.me and member.top_role.position > guild.me.top_role.position:
        return True
    return False

async def diag_log(guild: discord.Guild, text: str):
    """لوق محاولات التخريب والأحداث الأمنية"""
    ch = None
    if NUKE_LOG_CHANNEL_ID:
        ch = bot.get_channel(NUKE_LOG_CHANNEL_ID) or guild.get_channel(NUKE_LOG_CHANNEL_ID)
    if not isinstance(ch, discord.TextChannel):
        data = await bot.cfg(guild.id)
        ch = guild.get_channel(data["log_channel_id"]) if data["log_channel_id"] else discord.utils.get(guild.text_channels, name="logs")
    if isinstance(ch, discord.TextChannel):
        try:
            await ch.send(f"`[{datetime.now(timezone.utc).strftime('%H:%M:%S')}]` {text[:1800]}")
        except discord.HTTPException:
            pass

async def ensure_voice_channel():
    """دخول الروم الصوتي المحدد والبقاء فيه 24 ساعة مع إعادة الاتصال تلقائياً"""
    if not VOICE_CHANNEL_ID:
        return
    channel = bot.get_channel(VOICE_CHANNEL_ID)
    if not isinstance(channel, discord.VoiceChannel):
        return

    guild = channel.guild
    async with bot.voice_lock:
        vc = guild.voice_client
        try:
            if vc and vc.is_connected():
                if vc.channel != channel:
                    await vc.move_to(channel)
                return

            await channel.connect(reconnect=True, self_deaf=True)
        except Exception as e:
            await diag_log(guild, f"VOICE ERROR | ch={channel.id} | err={e}")

async def get_actor(guild: discord.Guild, action: discord.AuditLogAction, target_id: int | None = None, window: float = 5.0):
    if not guild.me or not guild.me.guild_permissions.view_audit_log:
        return None
    try:
        async for entry in guild.audit_logs(limit=4, action=action):
            if (discord.utils.utcnow() - entry.created_at).total_seconds() <= window:
                if target_id is None or getattr(entry.target, "id", None) == target_id:
                    return entry.user
    except (discord.Forbidden, discord.HTTPException):
        return None
    return None

async def strip_roles_only(guild: discord.Guild, member: discord.Member, reason: str, timeout_min: int = 30):
    """سحب الرتب فقط بدون طرد أو باند"""
    if not member or member.bot or member.id == guild.owner_id or not guild.me:
        return
    removable = [
        r for r in member.roles
        if r != guild.default_role and not r.managed and r.position < guild.me.top_role.position
    ]
    if removable:
        try:
            await member.remove_roles(*removable, reason=f"[Fox Guard] {reason}")
        except discord.HTTPException:
            pass
    if timeout_min > 0 and member.top_role.position < guild.me.top_role.position:
        try:
            await member.timeout(discord.utils.utcnow() + timedelta(minutes=timeout_min), reason=f"[Fox Guard] {reason}")
        except discord.HTTPException:
            pass

async def enforce_defense(
    guild: discord.Guild,
    actor: discord.abc.User | None,
    module_key: str,
    reason: str,
    critical: bool = False,
    trigger_panic_on_multi: bool = False,
):
    if not actor or await is_trusted(guild, actor):
        return False

    data = await bot.cfg(guild.id)
    mods = data["modules"]
    if not mods.get("anti_nuke", True) or not mods.get(module_key, True):
        return False

    lock = bot.actor_locks[(guild.id, actor.id)]
    async with lock:
        now = time.time()
        bucket = (guild.id, actor.id, module_key)
        bot.nuke_hits[bucket] = [t for t in bot.nuke_hits[bucket] if now - t < 15]
        bot.nuke_hits[bucket].append(now)

        total_recent = sum(
            1 for (gid, uid, _), ts_list in bot.nuke_hits.items()
            if gid == guild.id and uid == actor.id and any(now - x < 10 for x in ts_list)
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
            await activate_panic(guild, data, reason=f"هجوم متزامن من {actor.id}")

        await diag_log(guild, f"تنبيه أمني: محاولة تخريب | <@{actor.id}> (`{actor.id}`) | {reason}")
        return True

def _has_dangerous_perms(perms: discord.Permissions) -> bool:
    return any([
        perms.administrator,
        perms.manage_guild,
        perms.ban_members,
        perms.manage_roles,
        perms.manage_channels,
    ])

def snapshot_guild(guild: discord.Guild) -> dict:
    roles = [
        {
            "name": r.name,
            "permissions": r.permissions.value,
            "color": r.color.value,
            "hoist": r.hoist,
            "mentionable": r.mentionable,
            "position": r.position,
        }
        for r in sorted(guild.roles, key=lambda x: x.position)
        if not r.is_default() and not r.managed
    ]
    categories = [{"name": c.name, "position": c.position} for c in sorted(guild.categories, key=lambda x: x.position)]
    channels = [
        {
            "name": c.name,
            "type": "voice" if isinstance(c, discord.VoiceChannel) else "text",
            "category": c.category.name if c.category else None,
            "position": c.position,
            "topic": getattr(c, "topic", None),
            "slowmode": getattr(c, "slowmode_delay", 0),
        }
        for c in sorted(guild.channels, key=lambda x: x.position)
        if not isinstance(c, discord.CategoryChannel)
    ]
    return {
        "name": guild.name,
        "verification_level": guild.verification_level.value,
        "roles": roles,
        "categories": categories,
        "channels": channels,
    }

async def apply_guild_restore(guild: discord.Guild, snap: dict):
    role_map = {r.name: r for r in guild.roles}
    for r_data in snap.get("roles", []):
        r_obj = role_map.get(r_data["name"])
        perms = discord.Permissions(r_data["permissions"])
        color = discord.Color(r_data["color"])
        if not r_obj:
            try:
                created = await guild.create_role(
                    name=r_data["name"],
                    permissions=perms,
                    color=color,
                    hoist=r_data.get("hoist", False),
                    mentionable=r_data.get("mentionable", False),
                    reason="[Fox Guard] استعادة رتبة",
                )
                role_map[created.name] = created
            except discord.HTTPException:
                pass
        else:
            try:
                await r_obj.edit(
                    permissions=perms,
                    color=color,
                    hoist=r_data.get("hoist", r_obj.hoist),
                    mentionable=r_data.get("mentionable", r_obj.mentionable),
                    reason="[Fox Guard] استعادة رتبة",
                )
            except discord.HTTPException:
                pass

    cat_map = {c.name: c for c in guild.categories}
    for c_data in snap.get("categories", []):
        if c_data["name"] not in cat_map:
            try:
                created_cat = await guild.create_category(name=c_data["name"], reason="[Fox Guard] استعادة تصنيف")
                cat_map[created_cat.name] = created_cat
            except discord.HTTPException:
                pass

    existing_ch = {c.name for c in guild.channels if not isinstance(c, discord.CategoryChannel)}
    for ch_data in snap.get("channels", []):
        if ch_data["name"] not in existing_ch:
            parent = cat_map.get(ch_data.get("category"))
            try:
                if ch_data["type"] == "voice":
                    await guild.create_voice_channel(name=ch_data["name"], category=parent, reason="[Fox Guard] استعادة روم صوتي")
                else:
                    await guild.create_text_channel(
                        name=ch_data["name"],
                        category=parent,
                        topic=ch_data.get("topic"),
                        slowmode_delay=ch_data.get("slowmode", 0),
                        reason="[Fox Guard] استعادة روم نصي",
                    )
            except discord.HTTPException:
                pass

# ==========================================
# 5. أحداث الحماية والبقاء الصوتي
# ==========================================

@bot.event
async def on_ready():
    print(f"✅ Fox Guard شغال: {bot.user}")
    await bot.change_presence(activity=discord.Game(name="انا من صنع العم فوكس"))
    await asyncio.sleep(3)
    await ensure_voice_channel()

@bot.event
async def on_voice_state_update(member, before, after):
    if bot.user and member.id == bot.user.id:
        if before.channel and after.channel is None:
            await asyncio.sleep(2)
            await ensure_voice_channel()
        elif after.channel and after.channel.id != VOICE_CHANNEL_ID:
            await asyncio.sleep(2)
            await ensure_voice_channel()
        return

    if before.channel and after.channel is None:
        actor = await get_actor(member.guild, discord.AuditLogAction.member_disconnect, member.id, window=4.0)
        await enforce_defense(member.guild, actor, "anti_nuke", "فصل جماعي من الصوت")

@bot.event
async def on_guild_channel_delete(channel):
    guild = channel.guild
    actor = await get_actor(guild, discord.AuditLogAction.channel_delete, channel.id)
    if await enforce_defense(guild, actor, "anti_channel", "حذف روم بدون وايت ليست", critical=True, trigger_panic_on_multi=True):
        try:
            await channel.clone(reason="[Fox Guard] استعادة روم محذوف")
        except discord.HTTPException:
            pass

@bot.event
async def on_guild_channel_create(channel):
    actor = await get_actor(channel.guild, discord.AuditLogAction.channel_create, channel.id)
    await enforce_defense(channel.guild, actor, "anti_channel", "إنشاء رومات عشوائي/جماعي", trigger_panic_on_multi=True)

@bot.event
async def on_guild_channel_update(before, after):
    actor = await get_actor(after.guild, discord.AuditLogAction.channel_update, after.id)
    await enforce_defense(after.guild, actor, "anti_channel", "تعديل روم بدون وايت ليست")

@bot.event
async def on_member_update(before, after):
    if before.roles == after.roles:
        return
    added = [r for r in after.roles if r not in before.roles]
    admin_added = [r for r in added if r.permissions.administrator]
    if not admin_added:
        return

    actor = await get_actor(after.guild, discord.AuditLogAction.member_role_update, after.id)
    if actor and not await is_trusted(after.guild, actor):
        try:
            await after.remove_roles(*admin_added, reason="[Fox Guard] منع إعطاء Administrator بدون وايت ليست")
        except discord.HTTPException:
            pass
        await enforce_defense(after.guild, actor, "anti_admin", "إعطاء رتبة Administrator بدون وايت ليست", critical=True, trigger_panic_on_multi=True)

@bot.event
async def on_guild_role_delete(role):
    guild = role.guild
    data = await bot.cfg(guild.id)
    actor = await get_actor(guild, discord.AuditLogAction.role_delete, role.id)
    is_crit = role.id in data["protected_roles"] or role.permissions.administrator
    if await enforce_defense(guild, actor, "anti_role", "حذف رتبة بدون وايت ليست", critical=is_crit, trigger_panic_on_multi=True):
        try:
            await guild.create_role(
                name=role.name,
                permissions=role.permissions,
                color=role.color,
                hoist=role.hoist,
                mentionable=role.mentionable,
                reason="[Fox Guard] استعادة رتبة محذوفة",
            )
        except discord.HTTPException:
            pass

@bot.event
async def on_guild_role_update(before, after):
    guild = after.guild
    data = await bot.cfg(guild.id)
    actor = await get_actor(guild, discord.AuditLogAction.role_update, after.id)
    escalated = (not _has_dangerous_perms(before.permissions)) and _has_dangerous_perms(after.permissions)
    if escalated and actor and not await is_trusted(guild, actor):
        try:
            await after.edit(permissions=before.permissions, reason="[Fox Guard] منع تصعيد صلاحيات رتبة")
        except discord.HTTPException:
            pass
        await enforce_defense(guild, actor, "anti_admin", "تصعيد صلاحيات خطيرة لرتبة", critical=True, trigger_panic_on_multi=True)
    elif after.id in data["protected_roles"]:
        await enforce_defense(guild, actor, "anti_role", "تعديل رتبة محمية", critical=True)

@bot.event
async def on_member_ban(guild, user):
    actor = await get_actor(guild, discord.AuditLogAction.ban, user.id)
    await enforce_defense(guild, actor, "anti_admin", "محاولة حظر بدون وايت ليست", critical=True, trigger_panic_on_multi=True)

@bot.event
async def on_member_remove(member):
    actor = await get_actor(member.guild, discord.AuditLogAction.kick, member.id, window=4.0)
    if actor:
        await enforce_defense(member.guild, actor, "anti_admin", "محاولة طرد بدون وايت ليست", critical=True, trigger_panic_on_multi=True)

@bot.event
async def on_webhooks_update(channel):
    guild = channel.guild
    actor = await get_actor(guild, discord.AuditLogAction.webhook_create)
    if actor and not await is_trusted(guild, actor):
        try:
            for wh in await channel.webhooks():
                if wh.user and wh.user.id == actor.id:
                    await wh.delete(reason="[Fox Guard] حذف ويب هوك غير مصرح")
        except discord.HTTPException:
            pass
        await enforce_defense(guild, actor, "anti_nuke", "إنشاء ويب هوك غير مصرح", critical=True)

@bot.event
async def on_member_join(member):
    guild = member.guild
    data = await bot.cfg(guild.id)

    if member.bot:
        if member.id not in data["trusted_bots"]:
            actor = await get_actor(guild, discord.AuditLogAction.bot_add, member.id)
            if actor and not await is_trusted(guild, actor):
                await enforce_defense(guild, actor, "anti_bot", f"إضافة بوت غير مصرح ({member.name})", critical=True)
        return

    if data["modules"].get("anti_raid", True):
        now = time.time()
        bot.joins[guild.id] = [t for t in bot.joins[guild.id] if now - t < data["raid_window"]]
        bot.joins[guild.id].append(now)
        if len(bot.joins[guild.id]) >= data["raid_joins"] and not data["panic"]:
            await activate_panic(guild, data, reason="دخول جماعي سريع (Anti-Raid)")

# ==========================================
# 6. الرياكشن التلقائي + الذكاء الاصطناعي + Anti-Spam + Anti-Link + الإضافات
# ==========================================

LINK_REGEX = re.compile(
    r"(https?://|www\.|discord\.gg/|discord\.com/invite/|discordapp\.com/invite/)",
    re.IGNORECASE,
)

MEDIA_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".mov", ".webm")

def _message_has_media(message: discord.Message) -> bool:
    if message.attachments:
        return True
    lowered = message.content.lower()
    return any(ext in lowered for ext in MEDIA_EXTS)

def build_chelp_embed() -> discord.Embed:
    embed = discord.Embed(
        title="أوامر أخرى — Commands List",
        color=discord.Color.from_rgb(43, 45, 49),
    )

    items = [
        ("`cline`", "ترسل بعد كل رسالة في الروم line يحدد صورة"),
        ("`cunlike`", "من الروم الحالي line يلغي نظام"),
        ("`creactrole`", "يربط رياكشن في رسالة مع رول"),
        ("`cremovereactrole`", "يحذف ربط رياكشن رول من رسالة"),
        ("`caddreaction`", "تفعيل رياكشن تلقائي على الميديا في الروم الحالي أو روم محدد"),
        ("`cremovereaction`", "ايقاف الرياكشن التلقائي في الروم الحالي أو روم محدد"),
        ("`creactionlist`", "عرض رومات الرياكشن التلقائي"),
        ("`caddclearchat`", "حذف الرسائل النصية تلقائيا في روم الميديا"),
        ("`cremoveclearchat`", "ايقاف الحذف التلقائي في روم"),
        ("`cclearchatlist`", "عرض رومات الحذف التلقائي"),
        ("`cclear`", "هذا الامر يساعد على مسح رسائل من الروم"),
        ("`cclearme`", "يحذف جميع رسائلك التي يستطيع البوت الوصول إليها في السيرفر"),
        ("`caddwhitelist`", "هذا الامر يساعد على اضافة عضو للوايت ليست"),
        ("`cremovewhitelist`", "هذا الامر يساعد على ازالة عضو من الوايت ليست"),
        ("`cviewwhitelist`", "هذا الامر يساعد على استعراض جميع الوايت ليست"),
        ("`cclearwhitelist`", "هذا الامر يساعد على ازالة جميع الوايت ليست"),
        ("`cunbanall`", "هذا الامر يساعد على فك الباند عن الجميع"),
        ("`cunmuteall`", "هذا الامر يساعد على فك الميوت عن الجميع"),
    ]

    embed.description = "\n\n".join(f"{cmd} - **{desc}**" for cmd, desc in items)
    embed.set_thumbnail(url="https://cdn-icons-png.flaticon.com/512/2991/2991108.png")
    embed.set_footer(text="Night")
    return embed

class OtherCommandsSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="أوامر أخرى", value="all_other", description="عرض جميع أوامر القائمة الإضافية"),
            discord.SelectOption(label="نظام الخط (cline / cunlike)", value="line_sys", description="cline <رابط/صورة> | cunlike"),
            discord.SelectOption(label="الرياكشن رول", value="react_role", description="creactrole <msg_id> <emoji> <@role>"),
            discord.SelectOption(label="رياكشن الميديا التلقائي", value="auto_react", description="caddreaction <emoji> [#channel]"),
            discord.SelectOption(label="الحذف التلقائي للميديا", value="auto_clear", description="caddclearchat [#channel]"),
            discord.SelectOption(label="المسح والوايت ليست والحماية", value="mod_wl", description="cclear | cclearme | caddwhitelist | cunbanall | cunmuteall"),
        ]
        super().__init__(placeholder="أوامر أخرى", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        choice = self.values[0]
        if choice == "all_other":
            await interaction.response.edit_message(embed=build_chelp_embed(), view=self.view)
            return

        detail_map = {
            "line_sys": (
                "نظام الخط — Line System",
                "`cline <رابط أو صورة>` — إرسال الخط بعد كل رسالة في الروم\n"
                "`cunlike` — إلغاء الخط من الروم الحالي",
            ),
            "react_role": (
                "الرياكشن رول — Reaction Roles",
                "`creactrole <آيدي الرسالة> <إيموجي> <@رتبة>` — ربط رياكشن برتبة\n"
                "`cremovereactrole <آيدي الرسالة> <إيموجي>` — إزالة الربط",
            ),
            "auto_react": (
                "الرياكشن التلقائي على الميديا",
                "`caddreaction <إيموجي> [#روم]` — تفعيل الرياكشن التلقائي\n"
                "`cremovereaction [#روم]` — إيقاف الرياكشن التلقائي\n"
                "`creactionlist` — عرض الرومات المفعلة",
            ),
            "auto_clear": (
                "الحذف التلقائي للرسائل النصية",
                "`caddclearchat [#روم]` — حذف الرسائل غير الميديا تلقائياً\n"
                "`cremoveclearchat [#روم]` — إيقاف الحذف التلقائي\n"
                "`cclearchatlist` — عرض الرومات المفعلة",
            ),
            "mod_wl": (
                "المسح، الوايت ليست، وفك الباند والميوت",
                "`cclear [عدد]` — مسح رسائل من الروم\n"
                "`cclearme [عدد]` — حذف رسائلك في السيرفر\n"
                "`caddwhitelist <@عضو/آيدي>` — إضافة للوايت ليست\n"
                "`cremovewhitelist <@عضو/آيدي>` — إزالة من الوايت ليست\n"
                "`cviewwhitelist` — عرض الوايت ليست\n"
                "`cclearwhitelist` — مسح الوايت ليست الإضافية\n"
                "`cunbanall` — فك الباند عن الجميع\n"
                "`cunmuteall` — فك الميوت عن الجميع",
            ),
        }

        title, desc = detail_map[choice]
        sub_embed = discord.Embed(
            title=title,
            description=desc,
            color=discord.Color.from_rgb(43, 45, 49),
        )
        sub_embed.set_thumbnail(url="https://cdn-icons-png.flaticon.com/512/2991/2991108.png")
        sub_embed.set_footer(text="Night")
        await interaction.response.edit_message(embed=sub_embed, view=self.view)

class OtherCommandsView(discord.ui.View):
    def __init__(self, timeout: float = 180):
        super().__init__(timeout=timeout)
        self.add_item(OtherCommandsSelect())

@bot.event
async def on_message(message):
    if message.author.bot or message.guild is None:
        await bot.process_commands(message)
        return

    # استجابة مباشرة لكلمة chelp بدون بادئة !
    if message.content.strip().lower() == "chelp":
        await message.reply(embed=build_chelp_embed(), view=OtherCommandsView(), mention_author=False)
        return

    data = await bot.cfg(message.guild.id)
    cid_str = str(message.channel.id)
    has_media = _message_has_media(message)
    is_cmd = message.content.startswith(COMMAND_PREFIX) or message.content.lower().startswith("c")

    # الرياكشن التلقائي الأساسي للبوت
    if message.channel.id == REACTION_CHANNEL_ID:
        for idx, emoji in enumerate(get_reaction_emojis(message.guild), start=1):
            try:
                await message.add_reaction(emoji)
                await asyncio.sleep(0.3)
            except discord.HTTPException as err:
                print(f"❌ خطأ الرياكشن رقم {idx} ({emoji}) | status={err.status} | code={err.code}: {err.text}")

    # الرياكشن التلقائي المضاف عبر caddreaction
    if cid_str in data.get("auto_reactions", {}) and has_media:
        try:
            await message.add_reaction(data["auto_reactions"][cid_str])
        except discord.HTTPException:
            pass

    # الرد بالذكاء الاصطناعي عند منشن البوت أو الرد على رسالته
    is_mentioned = bot.user in message.mentions
    is_reply_to_bot = (
        message.reference
        and isinstance(message.reference.resolved, discord.Message)
        and message.reference.resolved.author.id == bot.user.id
    )

    if is_mentioned or is_reply_to_bot:
        is_father = OWNER_FATHER_ID != 0 and message.author.id == OWNER_FATHER_ID
        clean_text = message.content.replace(f"<@{bot.user.id}>", "").replace(f"<@!{bot.user.id}>", "").strip()
        if not clean_text:
            clean_text = "سم يا بابا؟" if is_father else "وش تبي؟"
        async with message.channel.typing():
            reply_text = await generate_rough_reply(message.author.display_name, clean_text, is_father)
        await message.reply(reply_text, mention_author=True)
        await bot.process_commands(message)
        return

    mods = data["modules"]

    # حذف الرسائل النصية تلقائياً في رومات الميديا المفعّل فيها caddclearchat
    if (
        message.channel.id in data.get("auto_clear", [])
        and not has_media
        and not is_cmd
        and not await is_trusted(message.guild, message.author)
    ):
        try:
            await message.delete()
            return
        except discord.HTTPException:
            pass

    if await is_trusted(message.guild, message.author) or message.channel.id in data["ignored_channels"]:
        if cid_str in data.get("lines", {}) and not is_cmd:
            try:
                await message.channel.send(data["lines"][cid_str])
            except discord.HTTPException:
                pass
        await bot.process_commands(message)
        return

    if mods.get("anti_links", True) and LINK_REGEX.search(message.content) and not message.author.guild_permissions.administrator:
        try:
            await message.delete()
            await message.channel.send(f"⚠️ {message.author.mention}، يمنع إرسال الروابط أو الدعوات هنا!", delete_after=5)
        except discord.HTTPException:
            pass
        return

    if mods.get("anti_spam", True):
        now = time.time()
        ukey = (message.guild.id, message.author.id)
        bot.spam[ukey] = [t for t in bot.spam[ukey] if now - t < data["spam_window"]]
        bot.spam[ukey].append(now)
        mass_mention = len(message.mentions) >= 5 or message.mention_everyone
        if len(bot.spam[ukey]) >= data["spam_msgs"] or mass_mention:
            try:
                await message.delete()
                await message.channel.send(f"⚠️ {message.author.mention}، توقف عن التكرار أو المنشن الجماعي!", delete_after=5)
                if mass_mention and message.author.top_role.position < message.guild.me.top_role.position:
                    await message.author.timeout(discord.utils.utcnow() + timedelta(minutes=10), reason="[Fox Guard] منشن جماعي")
            except discord.HTTPException:
                pass
            return

    # إرسال الخط بعد كل رسالة في الروم المحدد عبر cline
    if cid_str in data.get("lines", {}) and not is_cmd:
        try:
            await message.channel.send(data["lines"][cid_str])
        except discord.HTTPException:
            pass

    await bot.process_commands(message)

@bot.event
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    if not payload.guild_id or (bot.user and payload.user_id == bot.user.id):
        return
    data = await bot.cfg(payload.guild_id)
    mid = str(payload.message_id)
    emoji_str = str(payload.emoji)
    role_id = data.get("reaction_roles", {}).get(mid, {}).get(emoji_str)
    if not role_id:
        return
    guild = bot.get_guild(payload.guild_id)
    if not guild:
        return
    role = guild.get_role(role_id)
    member = payload.member or guild.get_member(payload.user_id)
    if role and member:
        try:
            await member.add_roles(role, reason="[Fox Guard] Reaction Role")
        except discord.HTTPException:
            pass

@bot.event
async def on_raw_reaction_remove(payload: discord.RawReactionActionEvent):
    if not payload.guild_id or (bot.user and payload.user_id == bot.user.id):
        return
    data = await bot.cfg(payload.guild_id)
    mid = str(payload.message_id)
    emoji_str = str(payload.emoji)
    role_id = data.get("reaction_roles", {}).get(mid, {}).get(emoji_str)
    if not role_id:
        return
    guild = bot.get_guild(payload.guild_id)
    if not guild:
        return
    role = guild.get_role(role_id)
    member = guild.get_member(payload.user_id)
    if role and member:
        try:
            await member.remove_roles(role, reason="[Fox Guard] Reaction Role Removed")
        except discord.HTTPException:
            pass

# ==========================================
# 7. Panic Mode + Trust System + Backup/Restore
# ==========================================

async def activate_panic(guild: discord.Guild, data: dict, reason: str = "Manual Panic"):
    if data.get("panic_prev_perms") is None:
        data["panic_prev_perms"] = guild.default_role.permissions.value
    data["panic"] = True
    await bot.set_cfg(guild.id, data)

    locked_perms = discord.Permissions(data["panic_prev_perms"])
    locked_perms.update(send_messages=False)
    try:
        await guild.default_role.edit(permissions=locked_perms, reason=f"[Fox Guard] {reason}")
    except discord.HTTPException:
        pass
    await diag_log(guild, f"PANIC ON | reason={reason}")

async def deactivate_panic(guild: discord.Guild, data: dict):
    prev = data.get("panic_prev_perms")
    if prev is not None:
        try:
            await guild.default_role.edit(permissions=discord.Permissions(prev), reason="[Fox Guard] استرجاع صلاحيات @everyone")
        except discord.HTTPException:
            pass
    data["panic"] = False
    data["panic_prev_perms"] = None
    await bot.set_cfg(guild.id, data)
    await diag_log(guild, "PANIC OFF | restored @everyone permissions")

def trust_guard():
    async def pred(ctx):
        if not ctx.guild or not isinstance(ctx.author, discord.Member):
            return False
        if await can_manage_trust(ctx.guild, ctx.author):
            return True
        await ctx.reply("❌ هذا الأمر متاح للأونر أو الموثوقين أو أصحاب الرتب الأعلى من البوت فقط.")
        return False
    return commands.check(pred)

def _extract_user_id(raw: str) -> int | None:
    cleaned = re.sub(r"[<@!>]", "", raw).strip()
    return int(cleaned) if cleaned.isdigit() else None

@bot.command(name="panic")
@trust_guard()
async def panic_cmd(ctx):
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    if not data["panic"]:
        await activate_panic(ctx.guild, data, reason=f"تفعيل بواسطة {ctx.author.id}")
        await ctx.reply("🔒 تم تفعيل **وضع الطوارئ** وحفظ الصلاحيات السابقة.")
    else:
        await deactivate_panic(ctx.guild, data)
        await ctx.reply("🔓 تم إيقاف **وضع الطوارئ** واسترجاع الصلاحيات السابقة.")

@bot.command(name="trust")
@trust_guard()
async def trust_cmd(ctx, kind: str, action: str, target: str):
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    kind_map = {
        "user": "trusted_users",
        "bot": "trusted_bots",
        "role": "protected_roles",
        "channel": "ignored_channels",
    }
    key = kind_map.get(kind.lower())
    if not key:
        return await ctx.reply("❌ استخدم: `user` أو `bot` أو `role` أو `channel`.")

    tid = _extract_user_id(target)
    if tid is None:
        return await ctx.reply("❌ آيدي أو منشن غير صالح.")

    act = action.lower()
    if act in ("add", "+"):
        if tid not in data[key]:
            data[key].append(tid)
            await bot.set_cfg(ctx.guild.id, data)
        await ctx.reply(f"✅ تمت الإضافة (`{tid}`) إلى `{key}`.")
    elif act in ("remove", "del", "-"):
        if key == "trusted_users" and tid in PERMANENT_WHITELIST_USERS:
            return await ctx.reply("⚠️ هذا المستخدم ضمن الوايت ليست الدائمة ولا يمكن حذفه من هنا.")
        if tid in data[key]:
            data[key].remove(tid)
            await bot.set_cfg(ctx.guild.id, data)
        await ctx.reply(f"✅ تمت الإزالة (`{tid}`) من `{key}`.")
    else:
        await ctx.reply("❌ استخدم `add` أو `remove`.")

@bot.command(name="backup")
@trust_guard()
async def backup_cmd(ctx):
    snap = snapshot_guild(ctx.guild)
    bid = await bot.db.save_backup(ctx.guild.id, snap)
    await ctx.reply(f"💾 تم حفظ نسخة احتياطية برقم **`#{bid}`**.")

@bot.command(name="restore")
@trust_guard()
async def restore_cmd(ctx, backup_id: int | None = None):
    snap = await bot.db.get_backup(ctx.guild.id, backup_id)
    if not snap:
        return await ctx.reply("❌ لم يتم العثور على نسخة احتياطية.")
    status = await ctx.reply("♻️ جاري استعادة الرتب والرومات...")
    await apply_guild_restore(ctx.guild, snap)
    await status.edit(content="✅ تمت عملية الاستعادة بنجاح.")

# ==========================================
# 8. قائمة المساعدة (chelp) والأوامر الإضافية
# ==========================================

@bot.command(name="chelp")
async def chelp_cmd(ctx):
    await ctx.reply(embed=build_chelp_embed(), view=OtherCommandsView(), mention_author=False)


# --- نظام الخط (cline / cunlike) ---
@bot.command(name="cline")
@trust_guard()
async def cline_cmd(ctx, image_url: str | None = None):
    if not image_url and ctx.message.attachments:
        image_url = ctx.message.attachments[0].url
    if not image_url:
        return await ctx.reply("⚠️ أرفق صورة أو اكتب رابط الصورة: `cline <رابط الصورة>`")

    data = await bot.cfg(ctx.guild.id, force_reload=True)
    data.setdefault("lines", {})[str(ctx.channel.id)] = image_url
    await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply(f"✅ تم تفعيل نظام الخط في {ctx.channel.mention}.")


@bot.command(name="cunlike")
@trust_guard()
async def cunlike_cmd(ctx):
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    cid = str(ctx.channel.id)
    if cid in data.get("lines", {}):
        del data["lines"][cid]
        await bot.set_cfg(ctx.guild.id, data)
        await ctx.reply(f"✅ تم إلغاء نظام الخط من {ctx.channel.mention}.")
    else:
        await ctx.reply("⚠️ لا يوجد خط مفعل في هذا الروم.")


# --- رياكشن رول (creactrole / cremovereactrole) ---
@bot.command(name="creactrole")
@trust_guard()
async def creactrole_cmd(ctx, message_id: int, emoji: str, role: discord.Role):
    try:
        msg = await ctx.channel.fetch_message(message_id)
    except discord.NotFound:
        return await ctx.reply("❌ لم يتم العثور على الرسالة في هذا الروم.")

    try:
        await msg.add_reaction(emoji)
    except discord.HTTPException:
        return await ctx.reply("❌ تعذر إضافة الرياكشن على الرسالة، تأكد من الإيموجي.")

    data = await bot.cfg(ctx.guild.id, force_reload=True)
    mid = str(message_id)
    data.setdefault("reaction_roles", {}).setdefault(mid, {})[emoji] = role.id
    await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply(f"✅ تم ربط {emoji} بالرتبة {role.mention} في الرسالة `{message_id}`.")


@bot.command(name="cremovereactrole")
@trust_guard()
async def cremovereactrole_cmd(ctx, message_id: int, emoji: str):
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    mid = str(message_id)
    r_roles = data.get("reaction_roles", {})
    if mid in r_roles and emoji in r_roles[mid]:
        del r_roles[mid][emoji]
        if not r_roles[mid]:
            del r_roles[mid]
        await bot.set_cfg(ctx.guild.id, data)
        await ctx.reply(f"✅ تم حذف ربط الرياكشن {emoji} من الرسالة `{message_id}`.")
    else:
        await ctx.reply("⚠️ هذا الرياكشن غير مرتبط بأي رتبة في هذه الرسالة.")


# --- رياكشن تلقائي على الميديا ---
@bot.command(name="caddreaction")
@trust_guard()
async def caddreaction_cmd(ctx, emoji: str, channel: discord.TextChannel | None = None):
    target = channel or ctx.channel
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    data.setdefault("auto_reactions", {})[str(target.id)] = emoji
    await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply(f"✅ تم تفعيل الرياكشن التلقائي {emoji} على الميديا في {target.mention}.")


@bot.command(name="cremovereaction")
@trust_guard()
async def cremovereaction_cmd(ctx, channel: discord.TextChannel | None = None):
    target = channel or ctx.channel
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    cid = str(target.id)
    if cid in data.get("auto_reactions", {}):
        del data["auto_reactions"][cid]
        await bot.set_cfg(ctx.guild.id, data)
        await ctx.reply(f"✅ تم إيقاف الرياكشن التلقائي في {target.mention}.")
    else:
        await ctx.reply("⚠️ لا يوجد رياكشن تلقائي مفعل في هذا الروم.")


@bot.command(name="creactionlist")
@trust_guard()
async def creactionlist_cmd(ctx):
    data = await bot.cfg(ctx.guild.id)
    auto_r = data.get("auto_reactions", {})
    if not auto_r:
        return await ctx.reply("ℹ️ لا توجد رومات مفعّل فيها الرياكشن التلقائي حالياً.")
    lines = []
    for cid, emoji in auto_r.items():
        ch = ctx.guild.get_channel(int(cid))
        lines.append(f"• {ch.mention if ch else f'ID: {cid}'} — {emoji}")
    await ctx.reply("**رومات الرياكشن التلقائي:**\n" + "\n".join(lines), mention_author=False)


# --- حذف الرسائل النصية تلقائياً في رومات الميديا ---
@bot.command(name="caddclearchat")
@trust_guard()
async def caddclearchat_cmd(ctx, channel: discord.TextChannel | None = None):
    target = channel or ctx.channel
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    auto_c = data.setdefault("auto_clear", [])
    if target.id not in auto_c:
        auto_c.append(target.id)
        await bot.set_cfg(ctx.guild.id, data)
        await ctx.reply(f"✅ تم تفعيل حذف الرسائل النصية تلقائياً في {target.mention}.")
    else:
        await ctx.reply("⚠️ الحذف التلقائي مفعل بالفعل في هذا الروم.")


@bot.command(name="cremoveclearchat")
@trust_guard()
async def cremoveclearchat_cmd(ctx, channel: discord.TextChannel | None = None):
    target = channel or ctx.channel
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    auto_c = data.setdefault("auto_clear", [])
    if target.id in auto_c:
        auto_c.remove(target.id)
        await bot.set_cfg(ctx.guild.id, data)
        await ctx.reply(f"✅ تم إيقاف الحذف التلقائي في {target.mention}.")
    else:
        await ctx.reply("⚠️ الحذف التلقائي غير مفعل في هذا الروم.")


@bot.command(name="cclearchatlist")
@trust_guard()
async def cclearchatlist_cmd(ctx):
    data = await bot.cfg(ctx.guild.id)
    auto_c = data.get("auto_clear", [])
    if not auto_c:
        return await ctx.reply("ℹ️ لا توجد رومات مفعّل فيها الحذف التلقائي حالياً.")
    lines = []
    for cid in auto_c:
        ch = ctx.guild.get_channel(cid)
        lines.append(f"• {ch.mention if ch else f'ID: {cid}'}")
    await ctx.reply("**رومات الحذف التلقائي:**\n" + "\n".join(lines), mention_author=False)


# --- مسح الرسائل (cclear / cclearme) ---
@bot.command(name="cclear")
@trust_guard()
async def cclear_cmd(ctx, amount: int = 10):
    if amount < 1 or amount > 100:
        return await ctx.reply("⚠️ حدد رقماً بين 1 و 100.")
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    deleted = await ctx.channel.purge(limit=amount)
    await ctx.send(f"🗑️ تم مسح **{len(deleted)}** رسالة.", delete_after=4)


@bot.command(name="cclearme")
async def cclearme_cmd(ctx, limit: int = 200):
    status = await ctx.reply("⏳ جاري حذف رسائلك التي يستطيع البوت الوصول إليها...", mention_author=False)
    deleted_count = 0
    for channel in ctx.guild.text_channels:
        try:
            async for m in channel.history(limit=limit):
                if m.author.id == ctx.author.id and m.id != status.id:
                    try:
                        await m.delete()
                        deleted_count += 1
                    except (discord.Forbidden, discord.NotFound):
                        pass
        except discord.Forbidden:
            continue
    await status.edit(content=f"✅ تم حذف **{deleted_count}** من رسائلك.")


# --- الوايت لست (caddwhitelist / cremovewhitelist / cviewwhitelist / cclearwhitelist) ---
@bot.command(name="caddwhitelist")
@trust_guard()
async def caddwhitelist_cmd(ctx, target: str):
    uid = _extract_user_id(target)
    if uid is None:
        return await ctx.reply("❌ منشن العضو أو اكتب آيديه بشكل صحيح.")
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    if uid not in data["trusted_users"]:
        data["trusted_users"].append(uid)
        await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply(f"✅ تمت إضافة <@{uid}> (`{uid}`) إلى الوايت ليست.")


@bot.command(name="cremovewhitelist")
@trust_guard()
async def cremovewhitelist_cmd(ctx, target: str):
    uid = _extract_user_id(target)
    if uid is None:
        return await ctx.reply("❌ منشن العضو أو اكتب آيديه بشكل صحيح.")
    if uid in PERMANENT_WHITELIST_USERS:
        return await ctx.reply("⚠️ هذا العضو ضمن الوايت ليست الدائمة.")
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    if uid in data["trusted_users"]:
        data["trusted_users"].remove(uid)
        await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply(f"✅ تمت إزالة <@{uid}> (`{uid}`) من الوايت ليست.")


@bot.command(name="cviewwhitelist")
@trust_guard()
async def cviewwhitelist_cmd(ctx):
    data = await bot.cfg(ctx.guild.id)
    users = data.get("trusted_users", [])
    if not users:
        return await ctx.reply("ℹ️ الوايت ليست فارغة حالياً.")
    lines = [f"• <@{uid}> (`{uid}`)" for uid in users]
    await ctx.reply("**قائمة الوايت ليست:**\n" + "\n".join(lines), mention_author=False)


@bot.command(name="cclearwhitelist")
@trust_guard()
async def cclearwhitelist_cmd(ctx):
    data = await bot.cfg(ctx.guild.id, force_reload=True)
    data["trusted_users"] = list(PERMANENT_WHITELIST_USERS)
    await bot.set_cfg(ctx.guild.id, data)
    await ctx.reply("✅ تم تنظيف الوايت ليست مع الإبقاء على الوايت ليست الدائمة.")


# --- فك الباند والميوت عن الجميع ---
@bot.command(name="cunbanall")
@trust_guard()
async def cunbanall_cmd(ctx):
    status = await ctx.reply("⏳ جاري فك الباند عن الجميع...", mention_author=False)
    unbanned = 0
    async for ban_entry in ctx.guild.bans():
        try:
            await ctx.guild.unban(ban_entry.user, reason=f"[Fox Guard] cunbanall by {ctx.author}")
            unbanned += 1
        except discord.HTTPException:
            pass
    await status.edit(content=f"✅ تم فك الباند عن **{unbanned}** عضو.")


@bot.command(name="cunmuteall")
@trust_guard()
async def cunmuteall_cmd(ctx):
    status = await ctx.reply("⏳ جاري فك الميوت عن الجميع...", mention_author=False)
    unmuted = 0
    for member in ctx.guild.members:
        if member.is_timed_out():
            try:
                await member.timeout(None, reason=f"[Fox Guard] cunmuteall by {ctx.author}")
                unmuted += 1
            except discord.Forbidden:
                pass
    await status.edit(content=f"✅ تم فك الميوت عن **{unmuted}** عضو.")


# ==========================================
# 9. التشغيل
# ==========================================

if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN غير مضبوط في متغيرات البيئة.")
    bot.run(DISCORD_TOKEN)
