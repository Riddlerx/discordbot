import shutil
import os
import random
import discord
from discord.ext import commands
from dotenv import load_dotenv
import asyncio
import time
import logging

from bot_access import owner_only, send_private

# Load environment variables
load_dotenv(override=True)
STARTUP_MONOTONIC = time.perf_counter()

# Configuration
ROLE_NAME = os.getenv("ROLE_NAME", "Demigods")
WELCOME_CHANNEL = os.getenv("WELCOME_CHANNEL", "text")
DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")

WELCOME_MESSAGES = [
    "⚔️ A new hero enters Azeroth! Welcome {user}!",
    "🍺 Another adventurer joins the tavern! Welcome {user}!",
    "🔥 Reinforcements have arrived! Welcome {user}!",
    "🏹 The guild grows stronger today! Welcome {user}!",
    "🛡️ The guild welcomes a new champion! {user}!"
]

def setup_logging() -> None:
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    logging.getLogger("discord").setLevel(logging.INFO)
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)

setup_logging()
logger = logging.getLogger("discordbot")

# Intents
intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.voice_states = True

bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    case_insensitive=True,
    help_command=None
)

CATEGORIES = {
    "music": ("🎵", "Music"),
    "ai": ("🤖", "AI"),
    "wow": ("⚔️", "WoW"),
    "general": ("🎲", "General"),
    "admin": ("🛡️", "Admin"),
}


def help_pages(ctx):
    """Group registered commands without running channel/voice checks in DMs."""
    pages = {}
    for cmd in sorted(ctx.bot.walk_commands(), key=lambda c: c.qualified_name):
        chain = [cmd, *cmd.parents]
        if any(c.hidden or not c.enabled for c in chain):
            continue
        restricted = any(owner_only in c.checks for c in chain)
        if restricted and not owner_only(ctx):
            continue
        key = "admin" if restricted else {"Music": "music", "AIChat": "ai", "WoW": "wow"}.get(cmd.cog_name, "general")
        usage = f"!{cmd.qualified_name} {cmd.signature}".strip()
        aliases = ", ".join(f"`!{alias}`" for alias in cmd.aliases)
        line = f"`{usage}`" + (f" ({aliases})" if aliases else "")
        if cmd.short_doc:
            line += f" — {cmd.short_doc}"
        pages.setdefault(key, []).append(line)
    return pages


class HelpMenu(discord.ui.View):
    def __init__(self, ctx):
        super().__init__(timeout=300)
        self.requester = ctx.author.id
        self.pages = help_pages(ctx)
        for key, (emoji, label) in CATEGORIES.items():
            if key in self.pages:
                button = discord.ui.Button(label=label, emoji=emoji, custom_id=f"help:{key}")
                button.callback = self.select_category
                self.add_item(button)

    def page(self, category):
        if category in self.pages:
            emoji, label = CATEGORIES[category]
            title = f"{emoji} {label} commands"
            lines = self.pages[category]
        else:
            title = "WHO • Command center"
            lines = ["Choose a category below or use a shortcut.\n"]
            for key, (emoji, label) in CATEGORIES.items():
                if key in self.pages:
                    lines.append(f"{emoji} **{label}** · `!help {key}` · {len(self.pages[key])} commands")
        embed = discord.Embed(title=title, description="\n".join(lines), color=discord.Color.blurple())
        embed.set_footer(text="Buttons work for 5 minutes • <required> [optional]")
        return embed

    async def interaction_check(self, interaction):
        if interaction.user.id == self.requester:
            return True
        await interaction.response.send_message("Use `!help` to open your own menu.", ephemeral=True)
        return False

    async def select_category(self, interaction):
        key = interaction.data["custom_id"].split(":", 1)[1]
        await interaction.response.edit_message(embed=self.page(key), view=self)


@bot.command(name="help")
@commands.cooldown(2, 5, commands.BucketType.user)
async def help_command(ctx, category: str = ""):
    """Open the command menu, or choose a category like !help music."""
    menu = HelpMenu(ctx)
    await send_private(ctx, embed=menu.page(category.casefold()), view=menu)


@bot.command()
@commands.check(owner_only)
async def admin(ctx):
    """List owner-only management commands."""
    menu = HelpMenu(ctx)
    await send_private(ctx, embed=menu.page("admin"), view=menu)


def _system_stats():
    """Read Linux VM metrics off the event loop, without external packages."""
    def cpu_sample():
        with open("/proc/stat") as stats:
            ticks = [int(n) for n in stats.readline().split()[1:9]]
        return sum(ticks), ticks[3] + ticks[4]

    fields = {}
    try:
        total, idle = cpu_sample()
        time.sleep(0.25)
        end, idle_end = cpu_sample()
        if end > total:
            fields["CPU"] = f"{1 - (idle_end - idle) / (end - total):.1%}"
        with open("/proc/meminfo") as stats:
            memory = {line.split(':')[0]: int(line.split()[1]) for line in stats}
        for label, capacity, free in (("RAM", "MemTotal", "MemAvailable"), ("Swap", "SwapTotal", "SwapFree")):
            fields[label] = f"{(memory[capacity] - memory[free]) / 1024:.0f} / {memory[capacity] / 1024:.0f} MiB"
    except (OSError, KeyError, ValueError, IndexError):
        logger.debug("Linux resource counters unavailable", exc_info=True)
    disk = shutil.disk_usage(os.path.expanduser("~"))
    fields["Disk free"] = f"{disk.free / 1024**3:.1f} / {disk.total / 1024**3:.1f} GiB"
    return fields


@bot.command()
@commands.check(owner_only)
@commands.cooldown(1, 5, commands.BucketType.user)
async def status(ctx):
    """Check bot uptime, Discord latency and host resource usage."""
    minutes = int(time.perf_counter() - STARTUP_MONOTONIC) // 60
    embed = discord.Embed(title="WHO • System status", color=discord.Color.blurple())
    embed.add_field(name="Bot uptime", value=f"{minutes // 1440}d {minutes // 60 % 24}h {minutes % 60}m")
    embed.add_field(name="Discord latency", value=f"{ctx.bot.latency * 1000:.0f} ms")
    for label, value in (await asyncio.to_thread(_system_stats)).items():
        embed.add_field(name=label, value=value)
    embed.add_field(name="Loaded modules", value=", ".join(ctx.bot.cogs) or "None", inline=False)
    await send_private(ctx, embed=embed)


def ensure_voice_dependencies() -> None:
    """Check for Opus and Davey libraries required for Discord voice."""
    if not discord.opus.is_loaded():
        for candidate in ("libopus.so.0", "libopus.so"):
            try:
                discord.opus.load_opus(candidate)
                logger.info("Loaded Opus library: %s", candidate)
                break
            except OSError:
                continue
        else:
            logger.warning("Opus library could not be loaded. Voice playback may fail.")

@bot.event
async def on_ready():
    startup_elapsed = time.perf_counter() - STARTUP_MONOTONIC
    logger.info("Bot connected as %s in %.2fs", bot.user, startup_elapsed)
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name="!help for commands"))

@bot.event
async def on_disconnect():
    logger.warning("Discord gateway disconnected")

@bot.event
async def on_resumed():
    logger.info("Discord gateway session resumed")

@bot.event
async def on_member_join(member):
    role = discord.utils.get(member.guild.roles, name=ROLE_NAME)
    if role:
        await member.add_roles(role)

    channel = discord.utils.get(member.guild.text_channels, name=WELCOME_CHANNEL)
    if channel:
        message = random.choice(WELCOME_MESSAGES)
        await channel.send(message.format(user=member.mention))

@bot.command()
async def roll(ctx, max_num: int = 100):
    number = random.randint(1, max_num)
    await ctx.send(f"🎲 {ctx.author.mention} rolled **{number}** (1-{max_num})")

@bot.command()
async def coin(ctx):
    result = random.choice(["Heads", "Tails"])
    await ctx.send(f"🪙 {ctx.author.mention} flipped **{result}**!")

def _command_usage(ctx: commands.Context) -> str | None:
    if not ctx.command:
        return None
    signature = ctx.command.signature.strip()
    if signature:
        return f"{ctx.clean_prefix}{ctx.command.qualified_name} {signature}"
    return f"{ctx.clean_prefix}{ctx.command.qualified_name}"


@bot.event
async def on_command_error(ctx, error):
    if ctx.command and ctx.command.has_error_handler():
        return

    cog = ctx.cog
    if cog and cog.has_error_handler():
        return

    original = getattr(error, "original", error)

    if isinstance(original, commands.CommandNotFound):
        return

    usage = _command_usage(ctx)

    if isinstance(original, commands.MissingRequiredArgument):
        message = "⚠️ Missing required argument."
        if usage:
            message = f"{message} Usage: `{usage}`"
        await ctx.send(message)
        return

    if isinstance(original, (commands.BadArgument, commands.UserInputError)):
        message = "⚠️ Invalid command arguments."
        if usage:
            message = f"{message} Usage: `{usage}`"
        await ctx.send(message)
        return

    if isinstance(original, commands.CommandOnCooldown):
        await ctx.send(f"⏳ Slow down. Try again in {original.retry_after:.1f}s.")
        return

    if isinstance(original, commands.MissingPermissions):
        missing = ", ".join(original.missing_permissions)
        await ctx.send(f"⛔ You are missing permissions for that command: `{missing}`")
        return

    if isinstance(original, commands.BotMissingPermissions):
        missing = ", ".join(original.missing_permissions)
        await ctx.send(f"⛔ I am missing permissions for that command: `{missing}`")
        return

    if isinstance(original, commands.NoPrivateMessage):
        await ctx.send("⛔ This command can only be used in a server.")
        return

    if isinstance(original, commands.DisabledCommand):
        await ctx.send("⛔ That command is currently disabled.")
        return

    if isinstance(original, commands.CheckFailure):
        message = getattr(original, "public_message", None) or "⛔ You cannot use that command here."
        await ctx.send(message, delete_after=15, allowed_mentions=discord.AllowedMentions.none())
        return

    logger.exception(
        "Unhandled command error guild=%s channel=%s author=%s command=%s",
        getattr(ctx.guild, "id", None),
        getattr(ctx.channel, "id", None),
        getattr(ctx.author, "id", None),
        getattr(ctx.command, "qualified_name", None),
        exc_info=original,
    )
    await ctx.send("⚠️ Something went wrong while running that command.")

if __name__ == "__main__":
    if not DISCORD_BOT_TOKEN:
        logger.error("DISCORD_BOT_TOKEN not found in environment.")
    else:
        async def main():
            async with bot:
                ensure_voice_dependencies()
                
                # Load WoW Cog
                try:
                    await bot.load_extension('wow')
                    logger.info("WoW extension loaded")
                except Exception as e:
                    logger.exception("Failed to load WoW extension: %s", e)

                # Load AI Cog
                try:
                    await bot.load_extension('ai_chat')
                    logger.info("AI extension loaded")
                except Exception as e:
                    logger.exception("Failed to load AI extension: %s", e)

                # Load Music Cog
                enable_music = os.getenv("ENABLE_MUSIC_FEATURES", "true").lower() in ("true", "1", "yes", "on")
                if enable_music:
                    try:
                        await bot.load_extension('music')
                        logger.info("Music extension loaded")
                    except Exception as e:
                        logger.exception("Failed to load music extension: %s", e)
                # (Booster tracker removed)
                
                await bot.start(DISCORD_BOT_TOKEN)
        
        asyncio.run(main())
