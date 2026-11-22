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

async def activate_panic(guild: discord.Guild, data: dict, reason: str = "وضع الطوارئ"):
    """تفعيل وضع الطوارئ (Panic Mode)"""
    if data.get("panic"):
        return
    data["panic"] = True
    await bot.set_cfg(guild.id, data)
    await diag_log(guild, f"🚨 تم تفعيل وضع الطوارئ (Panic Mode) في السيرفر: {reason}")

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
        emb = discord.Embed(
            title=title,
            description=desc,
            color=discord.Color.from_rgb(43, 45, 49),
        )
        emb.set_footer(text="Night")
        await interaction.response.edit_message(embed=emb, view=self.view)

class OtherCommandsView(discord.ui.View):
    def __init__(self, timeout: float | None = 180):
        super().__init__(timeout=timeout)
        self.add_item(OtherCommandsSelect())

@bot.command(name="chelp")
async def chelp_cmd(ctx: commands.Context):
    await ctx.send(embed=build_chelp_embed(), view=OtherCommandsView())

@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not message.guild:
        return

    guild = message.guild
    data = await bot.cfg(guild.id)
    mods = data.get("modules", {})

    # 1. فحص الروابط: حذف فوري + تايم أوت لغير الإداريين (وغير الموثوقين)
    is_admin = isinstance(message.author, discord.Member) and (
        message.author.guild_permissions.administrator
        or message.author.guild_permissions.manage_messages
    )
    is_ignored_ch = message.channel.id in data.get("ignored_channels", [])
    trusted = await is_trusted(guild, message.author)

    if (
        mods.get("anti_links", True)
        and not is_admin
        and not trusted
        and not is_ignored_ch
        and LINK_REGEX.search(message.content)
    ):
        timeout_mins = data.get("timeout_minutes", 30)
        try:
            await message.delete()
        except discord.HTTPException:
            pass

        if isinstance(message.author, discord.Member) and guild.me:
            if message.author.top_role.position < guild.me.top_role.position:
                try:
                    await message.author.timeout(
                        discord.utils.utcnow() + timedelta(minutes=timeout_mins),
                        reason="[Fox Guard] إرسال رابط غير مسموح به",
                    )
                except discord.HTTPException:
                    pass

        try:
            await message.channel.send(
                f"🚫 {message.author.mention} تم حذف رسالتك وإعطاؤك تايم أوت لمدة **{timeout_mins}** دقيقة بسبب إرسال رابط.",
                delete_after=5,
            )
        except discord.HTTPException:
            pass

        await diag_log(
            guild,
            f"منع رابط وتايم أوت | {message.author} (`{message.author.id}`) في <#{message.channel.id}>",
        )
        return

    # 2. الرياكشن التلقائي المحدد في الإعدادات الثابتة
    if message.channel.id == REACTION_CHANNEL_ID and _message_has_media(message):
        for em in get_reaction_emojis(guild):
            try:
                await message.add_reaction(em)
            except discord.HTTPException:
                pass

    # 3. الرياكشن التلقائي المضاف عبر caddreaction
    auto_react_emoji = data.get("auto_reactions", {}).get(str(message.channel.id))
    if auto_react_emoji and _message_has_media(message):
        try:
            await message.add_reaction(auto_react_emoji)
        except discord.HTTPException:
            pass

    # 4. الحذف التلقائي للرسائل غير الميديا عبر caddclearchat
    if message.channel.id in data.get("auto_clear", []) and not _message_has_media(message):
        try:
            await message.delete()
            return
        except discord.HTTPException:
            pass

    # 5. نظام الخط التلقائي عبر cline
    line_url = data.get("lines", {}).get(str(message.channel.id))
    if line_url:
        try:
            await message.channel.send(line_url)
        except discord.HTTPException:
            pass

    # 6. مكافحة السبام
    if mods.get("anti_spam", True) and not is_admin and not trusted and not is_ignored_ch:
        now = time.time()
        bucket = (guild.id, message.author.id)
        bot.spam[bucket] = [t for t in bot.spam[bucket] if now - t < data.get("spam_window", 4)]
        bot.spam[bucket].append(now)
        if len(bot.spam[bucket]) >= data.get("spam_msgs", 5):
            bot.spam[bucket].clear()
            if isinstance(message.author, discord.Member) and guild.me:
                if message.author.top_role.position < guild.me.top_role.position:
                    try:
                        await message.author.timeout(
                            discord.utils.utcnow() + timedelta(minutes=data.get("timeout_minutes", 30)),
                            reason="[Fox Guard] سبام متكرر",
                        )
                    except discord.HTTPException:
                        pass

    # 7. الرد بالذكاء الاصطناعي عند منشن البوت
    if bot.user and bot.user.mentioned_in(message) and not message.mention_everyone:
        clean_prompt = re.sub(rf"<@!?{bot.user.id}>", "", message.content).strip()
        if clean_prompt:
            is_father = message.author.id == OWNER_FATHER_ID
            async with message.channel.typing():
                reply = await generate_rough_reply(message.author.display_name, clean_prompt, is_father)
            await message.reply(reply, mention_author=False)

    await bot.process_commands(message)

if __name__ == "__main__":
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_TOKEN غير مضبوط في متغيرات البيئة.")
    bot.run(DISCORD_TOKEN)
