from io import BytesIO
import json
import os
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from PIL import Image, ImageDraw, ImageFilter


def load_config() -> dict:
    config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")
    if os.path.isfile(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


CONFIG = load_config()
BOT_DIR = os.path.dirname(os.path.abspath(__file__))

BOT_TOKEN: str = (os.getenv("DISCORD_TOKEN") or str(CONFIG.get("bot_token", ""))).strip()
COMMANDS_CHANNEL_ID: int = int(CONFIG.get("commands_channel_id", 0))
WELCOME_CHANNEL_ID: int = int(CONFIG.get("welcome_channel_id", 0))
TICKET_PANEL_CHANNEL_ID: int = int(CONFIG.get("ticket_panel_channel_id", 1578297547032629308))
TICKET_CATEGORY_ID: int = int(CONFIG.get("ticket_category_id", 1578520453071507676))
TICKET_STAFF_ROLE_ID: int = int(CONFIG.get("ticket_staff_role_id", 0))
TICKET_START_NUMBER: int = int(CONFIG.get("ticket_start_number", 19))
TICKET_IMAGE_FILE: str = str(CONFIG.get("ticket_image_file", "ticket_banner.png")).strip()
TICKET_IMAGE_URL: str = str(CONFIG.get("ticket_image_url", "")).strip()
EMBED_COLOR_HEX: str = str(CONFIG.get("embed_color", "#202225")).lstrip("#")
WELCOME_ACCENT_HEX: str = str(CONFIG.get("welcome_accent_color", "#e11d48")).lstrip("#")


def parse_hex_rgb(hex_str: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    try:
        clean = hex_str.lstrip("#")
        if len(clean) == 6:
            return tuple(int(clean[i : i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        pass
    return fallback


def get_embed_color() -> discord.Color:
    try:
        return discord.Color(int(EMBED_COLOR_HEX, 16))
    except ValueError:
        return discord.Color.dark_theme()


def get_next_ticket_number(guild: discord.Guild) -> int:
    highest = TICKET_START_NUMBER - 1
    for channel in guild.text_channels:
        if channel.name.startswith(("ticket-", "closed-")):
            parts = channel.name.split("-", 2)
            if len(parts) >= 2 and parts[1].isdigit():
                num = int(parts[1])
                if num > highest:
                    highest = num
    return highest + 1


def extract_ticket_owner_id(channel: discord.TextChannel) -> int | None:
    if not channel.topic:
        return None
    for part in channel.topic.split("|"):
        part = part.strip()
        if part.startswith("owner_id:"):
            raw_id = part.removeprefix("owner_id:").strip()
            if raw_id.isdigit():
                return int(raw_id)
    return None


def resolve_local_image(filename: str) -> discord.File | None:
    clean_name = os.path.basename(filename.strip())
    if not clean_name:
        return None
    candidate_path = os.path.join(BOT_DIR, clean_name)
    if os.path.isfile(candidate_path):
        return discord.File(candidate_path, filename=clean_name)
    return None


async def build_welcome_card(member: discord.Member) -> discord.File:
    size = 640
    accent = parse_hex_rgb(WELCOME_ACCENT_HEX, (225, 29, 72))

    canvas = Image.new("RGBA", (size, size), (10, 14, 22, 255))
    draw = ImageDraw.Draw(canvas)

    for y in range(size):
        ratio = y / size
        r = int(10 + ratio * 16)
        g = int(15 + ratio * 22)
        b = int(26 + ratio * 34)
        draw.line([(0, y), (size, y)], fill=(r, g, b, 255))

    center = size // 2
    outer_ring = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ring_draw = ImageDraw.Draw(outer_ring)

    ring_draw.ellipse(
        [center - 255, center - 255, center + 255, center + 255],
        outline=(accent[0], accent[1], accent[2], 70),
        width=3,
    )
    ring_draw.ellipse(
        [center - 232, center - 232, center + 232, center + 232],
        outline=(accent[0], accent[1], accent[2], 235),
        width=18,
    )
    ring_draw.ellipse(
        [center - 216, center - 216, center + 216, center + 216],
        outline=(255, 220, 225, 140),
        width=4,
    )
    canvas = Image.alpha_composite(canvas, outer_ring)

    avatar_asset = member.display_avatar.replace(size=512, static_format="png")
    avatar_bytes: bytes | None = None
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(str(avatar_asset.url), timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    avatar_bytes = await resp.read()
    except Exception:
        avatar_bytes = None

    avatar_diam = 420
    avatar_pos = (center - avatar_diam // 2, center - avatar_diam // 2)

    if avatar_bytes:
        avatar_img = Image.open(BytesIO(avatar_bytes)).convert("RGBA").resize((avatar_diam, avatar_diam), Image.Resampling.LANCZOS)
    else:
        avatar_img = Image.new("RGBA", (avatar_diam, avatar_diam), (38, 44, 58, 255))

    mask = Image.new("L", (avatar_diam, avatar_diam), 0)
    mask_draw = ImageDraw.Draw(mask)
    mask_draw.ellipse([0, 0, avatar_diam, avatar_diam], fill=255)

    canvas.paste(avatar_img, avatar_pos, mask)

    badge_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    b_draw = ImageDraw.Draw(badge_layer)
    bx, by, br = center + 148, center + 148, 48
    b_draw.ellipse([bx - br - 6, by - br - 6, bx + br + 6, by + br + 6], fill=(12, 16, 24, 245))
    b_draw.ellipse([bx - br, by - br, bx + br, by + br], fill=(accent[0], accent[1], accent[2], 255))
    b_draw.line([(bx - 16, by - 10), (bx + 18, by - 10)], fill=(255, 255, 255, 255), width=8)
    b_draw.line([(bx - 16, by + 10), (bx + 8, by + 10)], fill=(255, 255, 255, 255), width=8)
    canvas = Image.alpha_composite(canvas, badge_layer.filter(ImageFilter.GaussianBlur(radius=0.3)))

    output = BytesIO()
    canvas.convert("RGB").save(output, format="PNG", optimize=True)
    output.seek(0)
    return discord.File(output, filename=f"welcome_{member.id}.png")


class ClosedTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="إعادة فتح التذكرة",
        style=discord.ButtonStyle.success,
        emoji="🔓",
        custom_id="fox_store_reopen_ticket_btn",
    )
    async def reopen_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        guild = interaction.guild
        if not isinstance(channel, discord.TextChannel) or guild is None:
            await interaction.response.send_message("هذا الزر يعمل داخل روم التذكرة فقط.", ephemeral=True)
            return

        owner_id = extract_ticket_owner_id(channel)
        if owner_id:
            member = guild.get_member(owner_id)
            if member is not None:
                try:
                    await channel.set_permissions(
                        member,
                        view_channel=True,
                        send_messages=True,
                        read_message_history=True,
                        attach_files=True,
                        embed_links=True,
                    )
                except discord.Forbidden:
                    pass

        new_name = channel.name.replace("closed-", "ticket-", 1) if channel.name.startswith("closed-") else channel.name
        try:
            await channel.edit(name=new_name, reason=f"أعاد فتحها {interaction.user}")
        except discord.Forbidden:
            pass

        await interaction.response.send_message(
            f"🔓 تم إعادة فتح التذكرة بواسطة {interaction.user.mention}.",
            view=CloseTicketView(),
        )

    @discord.ui.button(
        label="حذف التذكرة نهائياً",
        style=discord.ButtonStyle.danger,
        emoji="🗑️",
        custom_id="fox_store_delete_ticket_btn",
    )
    async def delete_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message("هذا الزر يعمل داخل روم التذكرة فقط.", ephemeral=True)
            return

        await interaction.response.send_message("🗑️ جاري حذف التذكرة نهائياً خلال 3 ثوانٍ...")
        await discord.utils.sleep_until(discord.utils.utcnow() + discord.timedelta(seconds=3))
        try:
            await channel.delete(reason=f"حذفها نهائياً {interaction.user}")
        except discord.Forbidden:
            await channel.send("❌ لا أملك صلاحية حذف هذا الروم.")
        except discord.HTTPException:
            pass


class CloseTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="إغلاق التذكرة",
        style=discord.ButtonStyle.secondary,
        emoji="🔒",
        custom_id="fox_store_close_ticket_btn",
    )
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        guild = interaction.guild
        if not isinstance(channel, discord.TextChannel) or guild is None:
            await interaction.response.send_message("هذا الزر يعمل داخل روم التذكرة فقط.", ephemeral=True)
            return

        owner_id = extract_ticket_owner_id(channel)
        if owner_id:
            member = guild.get_member(owner_id)
            if member is not None:
                try:
                    await channel.set_permissions(
                        member,
                        view_channel=False,
                        send_messages=False,
                    )
                except discord.Forbidden:
                    pass

        new_name = channel.name.replace("ticket-", "closed-", 1) if channel.name.startswith("ticket-") else channel.name
        try:
            await channel.edit(name=new_name, reason=f"أغلقها {interaction.user}")
        except discord.Forbidden:
            pass

        close_embed = discord.Embed(
            title="🔒 التذكرة مغلقة",
            description=(
                f"تم إغلاق التذكرة بواسطة {interaction.user.mention}.\n"
                "يمكنك إعادة فتحها أو حذفها نهائياً من الأزرار بالأسفل."
            ),
            color=get_embed_color(),
        )
        await interaction.response.send_message(embed=close_embed, view=ClosedTicketView())


class TicketTypeSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(
                label="شراء",
                description="فتح تذكرة لطلب خدمة أو منتج من المتجر",
                emoji="🛒",
                value="purchase",
            ),
            discord.SelectOption(
                label="استفسار",
                description="فتح تذكرة لطرح سؤال أو طلب مساعدة",
                emoji="❓",
                value="inquiry",
            ),
        ]
        super().__init__(
            custom_id="fox_store_ticket_select",
            placeholder="اختر نوع التذكرة",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        guild = interaction.guild
        if guild is None:
            await interaction.followup.send("❌ لا يمكن إنشاء تذكرة خارج السيرفر.", ephemeral=True)
            return

        category = guild.get_channel(TICKET_CATEGORY_ID)
        if not isinstance(category, discord.CategoryChannel):
            category = None

        ticket_num = get_next_ticket_number(guild)
        selected_value = self.values[0]
        type_label = "شراء" if selected_value == "purchase" else "استفسار"
        channel_name = f"ticket-{ticket_num}-{selected_value}"

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                embed_links=True,
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                manage_channels=True,
                read_message_history=True,
                attach_files=True,
                embed_links=True,
            ),
        }

        if TICKET_STAFF_ROLE_ID:
            staff_role = guild.get_role(TICKET_STAFF_ROLE_ID)
            if staff_role is not None:
                overwrites[staff_role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    attach_files=True,
                    embed_links=True,
                )

        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=category,
                overwrites=overwrites,
                topic=f"owner_id:{interaction.user.id} | type:{selected_value}",
                reason=f"تذكرة {type_label} بواسطة {interaction.user}",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                "❌ البوت لا يملك صلاحية **Manage Channels** لإنشاء روم التذكرة.",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            await interaction.followup.send(f"❌ حدث خطأ أثناء إنشاء التذكرة: `{e}`", ephemeral=True)
            return

        ticket_embed = discord.Embed(
            title=f"تذكرة #{ticket_num} — {type_label}",
            description=(
                f"أهلاً بك {interaction.user.mention}\n"
                f"تم فتح تذكرة من نوع **{type_label}**.\n"
                "اكتب تفاصيل طلبك أو استفسارك هنا وسيقوم فريقنا بالرد عليك بأقرب وقت."
            ),
            color=get_embed_color(),
        )
        await ticket_channel.send(
            content=interaction.user.mention,
            embed=ticket_embed,
            view=CloseTicketView(),
        )

        await interaction.followup.send(
            f"✅ تم إنشاء تذكرتك بنجاح: {ticket_channel.mention}",
            ephemeral=True,
        )


class TicketPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(TicketTypeSelect())


def build_panel_payload() -> tuple[discord.Embed, discord.File | None]:
    embed = discord.Embed(
        title="نظام التذاكر",
        description="اختر نوع التذكرة من القائمة بالأسفل.",
        color=get_embed_color(),
    )

    file_obj: discord.File | None = None
    if TICKET_IMAGE_FILE:
        file_obj = resolve_local_image(TICKET_IMAGE_FILE)
        if file_obj is not None:
            embed.set_image(url=f"attachment://{file_obj.filename}")
        elif TICKET_IMAGE_URL.startswith(("http://", "https://")):
            embed.set_image(url=TICKET_IMAGE_URL)
    elif TICKET_IMAGE_URL.startswith(("http://", "https://")):
        embed.set_image(url=TICKET_IMAGE_URL)

    return embed, file_obj


class StoreBot(commands.Bot):
    FALLBACK_OWNER_ID: int = 292784680330330112

    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.invites = True
        super().__init__(command_prefix="!", intents=intents)
        self.invites_cache: dict[int, dict[str, int]] = {}

    async def get_owner_mention(self, guild: discord.Guild) -> str:
        owner_id = guild.owner_id or self.FALLBACK_OWNER_ID
        if guild.owner is not None:
            return guild.owner.mention
        if owner_id:
            member = guild.get_member(owner_id)
            if member is not None:
                return member.mention
            try:
                fetched_guild = await self.fetch_guild(guild.id)
                if fetched_guild.owner_id:
                    return f"<@{fetched_guild.owner_id}>"
            except discord.HTTPException:
                pass
            return f"<@{owner_id}>"
        return f"<@{self.FALLBACK_OWNER_ID}>"

    async def refresh_guild_invites(self, guild: discord.Guild):
        try:
            invites = await guild.invites()
            self.invites_cache[guild.id] = {inv.code: (inv.uses or 0) for inv in invites}
        except (discord.Forbidden, discord.HTTPException):
            self.invites_cache.setdefault(guild.id, {})

    async def detect_inviter(self, member: discord.Member) -> tuple[str, bool]:
        guild = member.guild
        before_map = self.invites_cache.get(guild.id, {})
        try:
            current_invites = await guild.invites()
        except (discord.Forbidden, discord.HTTPException):
            return "Unknown", True

        inviter_mention: str | None = None
        after_map: dict[str, int] = {}

        for inv in current_invites:
            uses = inv.uses or 0
            after_map[inv.code] = uses
            prev_uses = before_map.get(inv.code, 0)
            if uses > prev_uses and inv.inviter:
                inviter_mention = inv.inviter.mention

        self.invites_cache[guild.id] = after_map
        if inviter_mention:
            return inviter_mention, False
        return "Unknown", True

    async def setup_hook(self):
        self.add_view(TicketPanelView())
        self.add_view(CloseTicketView())
        self.add_view(ClosedTicketView())
        await self.tree.sync()

    async def on_ready(self):
        for guild in self.guilds:
            await self.refresh_guild_invites(guild)
        print(f"Logged in as {self.user} (ID: {self.user.id})")

    async def on_invite_create(self, invite: discord.Invite):
        if invite.guild:
            guild_invites = self.invites_cache.setdefault(invite.guild.id, {})
            guild_invites[invite.code] = invite.uses or 0

    async def on_invite_delete(self, invite: discord.Invite):
        if invite.guild and invite.guild.id in self.invites_cache:
            self.invites_cache[invite.guild.id].pop(invite.code, None)

    async def on_member_join(self, member: discord.Member):
        if member.bot or not WELCOME_CHANNEL_ID:
            return

        channel = member.guild.get_channel(WELCOME_CHANNEL_ID)
        if not isinstance(channel, discord.TextChannel):
            try:
                fetched = await self.fetch_channel(WELCOME_CHANNEL_ID)
                channel = fetched if isinstance(fetched, discord.TextChannel) else None
            except discord.HTTPException:
                channel = None

        if channel is None:
            return

        inviter_text, is_unknown = await self.detect_inviter(member)
        welcome_card = await build_welcome_card(member)

        lines = [
            f"hey: {member.mention}",
            f"Invited by: {inviter_text}",
        ]
        if is_unknown:
            owner_mention = await self.get_owner_mention(member.guild)
            lines.append(f"⚠️ لم يظهر من أرسل العضو — {owner_mention}")

        message_text = "\n".join(f"**{line}**" for line in lines)

        try:
            await channel.send(content=message_text, file=welcome_card)
        except (discord.Forbidden, discord.HTTPException):
            pass


bot = StoreBot()


@bot.tree.command(name="welcome_test", description="اختبار رسالة وصورة الترحيب في روم الترحيب")
@app_commands.describe(member="العضو المراد تجربة الترحيب به (اختياري)")
async def welcome_test(interaction: discord.Interaction, member: discord.Member | None = None):
    if interaction.guild is None:
        await interaction.response.send_message("❌ هذا الأمر يعمل داخل السيرفر فقط.", ephemeral=True)
        return

    if not WELCOME_CHANNEL_ID:
        await interaction.response.send_message(
            "❌ أضف `welcome_channel_id` داخل ملف `config.json` أولاً.",
            ephemeral=True,
        )
        return

    channel = interaction.guild.get_channel(WELCOME_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
        await interaction.response.send_message(
            f"❌ لم يتم العثور على روم الترحيب بالآيدي `{WELCOME_CHANNEL_ID}`.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)
    target = member if isinstance(member, discord.Member) else interaction.user
    if not isinstance(target, discord.Member):
        await interaction.followup.send("❌ تعذر تحديد العضو.", ephemeral=True)
        return

    welcome_card = await build_welcome_card(target)
    text = f"**hey: {target.mention}\nInvited by: {interaction.user.mention}**"
    await channel.send(content=text, file=welcome_card)
    await interaction.followup.send(f"✅ تم إرسال تجربة الترحيب إلى {channel.mention}.", ephemeral=True)


@bot.tree.command(name="ticket_setup", description="إرسال لوحة التذاكر إلى روم التذاكر")
async def ticket_setup(interaction: discord.Interaction):
    if COMMANDS_CHANNEL_ID and interaction.channel_id != COMMANDS_CHANNEL_ID:
        await interaction.response.send_message(
            f"❌ استخدم هذا الأمر داخل روم الأوامر <#{COMMANDS_CHANNEL_ID}>.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    if guild is None:
        await interaction.followup.send("❌ هذا الأمر يعمل داخل السيرفر فقط.", ephemeral=True)
        return

    target_channel = guild.get_channel(TICKET_PANEL_CHANNEL_ID)
    if not isinstance(target_channel, discord.TextChannel):
        try:
            fetched = await bot.fetch_channel(TICKET_PANEL_CHANNEL_ID)
            target_channel = fetched if isinstance(fetched, discord.TextChannel) else None
        except discord.HTTPException:
            target_channel = None

    if target_channel is None:
        await interaction.followup.send(
            f"❌ لم يتم العثور على روم لوحة التذاكر بالآيدي `{TICKET_PANEL_CHANNEL_ID}`.",
            ephemeral=True,
        )
        return

    embed, file_obj = build_panel_payload()

    try:
        if file_obj is not None:
            await target_channel.send(embed=embed, file=file_obj, view=TicketPanelView())
        else:
            await target_channel.send(embed=embed, view=TicketPanelView())
    except discord.Forbidden:
        await interaction.followup.send(
            f"❌ البوت لا يملك صلاحية الإرسال أو إرفاق الملفات في {target_channel.mention}.",
            ephemeral=True,
        )
        return
    except discord.HTTPException as e:
        await interaction.followup.send(f"❌ فشل إرسال اللوحة: `{e}`", ephemeral=True)
        return

    image_status = "مع الصورة" if file_obj is not None or TICKET_IMAGE_URL else "بدون صورة (تأكد من وجود الملف في مجلد البوت)"
    await interaction.followup.send(
        f"✅ تم إرسال لوحة التذاكر في {target_channel.mention} ({image_status}).",
        ephemeral=True,
    )


@bot.tree.command(name="say", description="إرسال رسالة أو صورة باسم البوت إلى روم محدد (للأونر فقط)")
@app_commands.describe(
    channel="اختر الروم الذي يرسل فيه البوت",
    message="الكلام الذي يكتبه البوت (اختياري إذا أرسلت صورة)",
    image_url="رابط صورة مباشر (اختياري)",
    image_file="اسم ملف صورة داخل مجلد البوت مثلاً ticket_banner.png (اختياري)",
)
async def say(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    message: str | None = None,
    image_url: str | None = None,
    image_file: str | None = None,
):
    is_owner = interaction.guild is not None and interaction.user.id == interaction.guild.owner_id
    if not is_owner:
        await interaction.response.send_message(
            "❌ هذا الأمر مخصص للأونر فقط.",
            ephemeral=True,
        )
        return

    if COMMANDS_CHANNEL_ID and interaction.channel_id != COMMANDS_CHANNEL_ID:
        await interaction.response.send_message(
            f"❌ استخدم هذا الأمر داخل روم الأوامر <#{COMMANDS_CHANNEL_ID}>.",
            ephemeral=True,
        )
        return

    clean_message = message.strip() if message and message.strip() else None
    clean_url = image_url.strip() if image_url and image_url.strip() else None
    local_file = resolve_local_image(image_file) if image_file else None

    if image_file and local_file is None:
        await interaction.response.send_message(
            f"❌ لم يتم العثور على الملف `{os.path.basename(image_file.strip())}` داخل مجلد البوت.",
            ephemeral=True,
        )
        return

    if clean_url and not clean_url.startswith(("http://", "https://")):
        await interaction.response.send_message(
            "❌ رابط الصورة يجب أن يبدأ بـ `http://` أو `https://`.",
            ephemeral=True,
        )
        return

    if not clean_message and not clean_url and local_file is None:
        await interaction.response.send_message(
            "❌ اكتب كلاماً في `message` أو ضع رابط صورة في `image_url` أو اسم ملف في `image_file`.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True)

    try:
        if local_file is not None:
            if clean_message:
                await channel.send(content=clean_message, file=local_file)
            else:
                await channel.send(file=local_file)
            if clean_url:
                await channel.send(clean_url)
        elif clean_url:
            if clean_message:
                await channel.send(f"{clean_message}\n{clean_url}")
            else:
                await channel.send(clean_url)
        else:
            await channel.send(clean_message)
    except discord.Forbidden:
        await interaction.followup.send(
            f"❌ البوت لا يملك صلاحية الإرسال أو إرفاق الملفات في {channel.mention}.",
            ephemeral=True,
        )
        return
    except discord.HTTPException as e:
        await interaction.followup.send(f"❌ حدث خطأ أثناء الإرسال: `{e}`", ephemeral=True)
        return

    await interaction.followup.send(
        f"✅ تم الإرسال بنجاح إلى {channel.mention}.",
        ephemeral=True,
    )


if __name__ == "__main__":
    if not BOT_TOKEN or BOT_TOKEN == "توكني":
        raise RuntimeError("ضع توكن البوت الصحيح داخل config.json أو متغير البيئة DISCORD_TOKEN.")
    bot.run(BOT_TOKEN)