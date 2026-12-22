from __future__ import annotations

import asyncio
import time
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands
import edge_tts

from command_help import apply_parameter_descriptions, describe_parameters
from db import get_database_service
from guild_command_access import GuildCommandChannelAccess
from logger import get_logger
from tts import SpeakerIntroductions, TtsEnqueueResult, TtsPreferences, match_voices, speakable


VOICE_CACHE_SECONDS = 24 * 60 * 60
VOICE_PICK_SECONDS = 60
NUMBER_EMOJIS = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]


class EdgeTtsVoiceCatalog:
    async def list_voices(self) -> list[dict]:
        return await edge_tts.list_voices()


class VoiceListView(discord.ui.View):
    PAGE_SIZE = 20

    def __init__(self, voices: list[dict]):
        super().__init__(timeout=120)
        self._voices = voices
        self._page = 0

    def _embed(self) -> discord.Embed:
        start = self._page * self.PAGE_SIZE
        page = self._voices[start : start + self.PAGE_SIZE]
        lines = [
            f"`{voice['ShortName']}` — {voice.get('Locale', 'Unknown')} ({voice.get('Gender', 'Unknown')})"
            for voice in page
        ]
        pages = max(1, (len(self._voices) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        embed = discord.Embed(
            title="Available TTS voices",
            description="\n".join(lines) or "No voices match that language.",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text=f"Page {self._page + 1} of {pages} • Use !setvoice <voice name, e.g. ryan>")
        return embed

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.secondary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        pages = max(1, (len(self._voices) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self._page = (self._page - 1) % pages
        await interaction.response.edit_message(embed=self._embed(), view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        pages = max(1, (len(self._voices) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self._page = (self._page + 1) % pages
        await interaction.response.edit_message(embed=self._embed(), view=self)


class TtsCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        apply_parameter_descriptions(self)
        self.logger = get_logger()
        self.preferences = TtsPreferences(get_database_service())
        self.command_access: GuildCommandChannelAccess = bot.guild_command_access
        self.synthesizer = EdgeTtsVoiceCatalog()
        self._voice_cache: list[dict] = []
        self._voices_cached_at = 0.0
        self._voice_lock = asyncio.Lock()
        self.introductions = SpeakerIntroductions()
        # shortcut: auto-announce channels live in memory and reset on restart; persist them if that matters.
        self.auto_channels: set[int] = set()

    async def cog_check(self, ctx):
        decision = await self.command_access.evaluate(
            str(ctx.guild.id) if ctx.guild else None,
            str(ctx.channel.id) if ctx.channel else None,
        )
        if not decision.allowed:
            await ctx.send(decision.detail)
            return False
        return True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        decision = await self.command_access.evaluate(
            str(interaction.guild.id) if interaction.guild else None,
            str(interaction.channel_id) if interaction.channel_id else None,
        )
        if decision.allowed:
            return True
        if interaction.response.is_done():
            await interaction.followup.send(decision.detail, ephemeral=True)
        else:
            await interaction.response.send_message(decision.detail, ephemeral=True)
        return False

    async def cog_command_error(self, ctx, error):
        if isinstance(error, commands.CheckFailure):
            return
        raise error

    async def _voices(self) -> list[dict]:
        now = time.monotonic()
        if self._voice_cache and now - self._voices_cached_at < VOICE_CACHE_SECONDS:
            return self._voice_cache
        async with self._voice_lock:
            now = time.monotonic()
            if not self._voice_cache or now - self._voices_cached_at >= VOICE_CACHE_SECONDS:
                self._voice_cache = sorted(
                    await self.synthesizer.list_voices(), key=lambda voice: voice["ShortName"].casefold()
                )
                self._voices_cached_at = now
        return self._voice_cache

    async def _ensure_voice_channel(self, ctx) -> bool:
        voice_state = getattr(ctx.author, "voice", None)
        channel = voice_state.channel if voice_state else None
        if not channel:
            await ctx.send("You are not connected to a voice channel.")
            return False
        client = ctx.guild.voice_client
        if client and client.is_connected() and client.channel != channel:
            await ctx.send("I am already being used in a different voice channel.")
            return False
        if not client:
            try:
                await self._audio(ctx.guild).ensure_connected(channel)
            except discord.DiscordException as error:
                self.logger.warning("Unable to join voice channel %s: %s", channel.id, error)
                await ctx.send(f"I could not join your voice channel: {error}")
                return False
        return True

    def _audio(self, guild: discord.Guild):
        return self.bot.guild_audio.for_guild(guild)

    async def _speak(self, member: discord.Member, message: str):
        if not speakable(message):
            return TtsEnqueueResult(False, detail="There is nothing to speak in that message")
        guild_id, user_id = str(member.guild.id), str(member.id)
        voice = await self.preferences.voice_for(guild_id, user_id)
        text = self.introductions.text(guild_id, user_id, member.display_name, message)
        return await self._audio(member.guild).enqueue_speech(user_id, voice, text)

    @commands.hybrid_command(name="ttsstop", help="Stop the current TTS message and clear the TTS queue.")
    async def ttsstop(self, ctx):
        await self._audio(ctx.guild).stop_speech()
        await ctx.send("Stopped TTS and cleared the queue.")

    @commands.hybrid_command(name="ttsmode", help="Toggle speaking every message sent in this channel.")
    async def ttsmode(self, ctx):
        channel_id = ctx.channel.id
        if channel_id in self.auto_channels:
            self.auto_channels.discard(channel_id)
            await ctx.send("TTS mode is off. Only !tts messages will be spoken.")
        else:
            self.auto_channels.add(channel_id)
            await ctx.send("TTS mode is on. Every message in this channel will be spoken.")

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild or message.channel.id not in self.auto_channels:
            return
        prefixes = await self.bot.get_prefix(message)
        prefixes = (prefixes,) if isinstance(prefixes, str) else tuple(prefixes)
        if not speakable(message.clean_content) or message.content.startswith(prefixes):
            return
        decision = await self.command_access.evaluate(str(message.guild.id), str(message.channel.id))
        voice_state = getattr(message.author, "voice", None)
        channel = voice_state.channel if voice_state else None
        client = message.guild.voice_client
        # Chat from people outside the bot's voice channel is silently left unspoken.
        if not decision.allowed or not channel or (client and client.is_connected() and client.channel != channel):
            return
        if not client:
            try:
                await self._audio(message.guild).ensure_connected(channel)
            except discord.DiscordException as error:
                self.logger.warning("Unable to join voice channel %s: %s", channel.id, error)
                await message.channel.send(f"I could not join your voice channel: {error}")
                return
        result = await self._speak(message.author, message.clean_content)
        if not result.accepted:
            await message.reply(f"TTS request rejected: {result.detail}", mention_author=False)

    @describe_parameters(message="Text for the bot to speak in your voice channel.")
    @commands.hybrid_command(name="tts", help="Speak a message in your voice channel.")
    @app_commands.describe(message="Text for the bot to speak in your voice channel.")
    async def tts(self, ctx, *, message: str):
        if not await self._ensure_voice_channel(ctx):
            return
        result = await self._speak(ctx.author, message)
        if not result.accepted:
            await ctx.send(f"TTS request rejected: {result.detail}")
        elif ctx.interaction:
            # Discord requires a slash command to be answered, so only the invoker sees this.
            await ctx.send("TTS message queued." if result.queued else "Speaking your message.", ephemeral=True)

    async def _pick_voice(self, ctx, names: list[str]) -> Optional[str]:
        """Lists the matches and returns the one the invoker reacts with, or None on timeout."""
        emojis = NUMBER_EMOJIS[: len(names)]
        lines = [f"{emoji} `{name}`" for emoji, name in zip(emojis, names)]
        prompt = await ctx.send("Several voices match. React to pick one:\n" + "\n".join(lines))

        def check(reaction, user):
            return reaction.message.id == prompt.id and user.id == ctx.author.id and str(reaction.emoji) in emojis

        # Listen before adding reactions so a quick pick is not missed.
        waiter = asyncio.ensure_future(self.bot.wait_for("reaction_add", check=check, timeout=VOICE_PICK_SECONDS))
        try:
            for emoji in emojis:
                await prompt.add_reaction(emoji)
            reaction, _ = await waiter
        except asyncio.TimeoutError:
            await prompt.edit(content="Voice selection timed out.")
            return None
        except discord.Forbidden:
            waiter.cancel()
            await ctx.send("I cannot add reactions here. Please use the full voice ID instead.")
            return None
        return names[emojis.index(str(reaction.emoji))]

    @describe_parameters(voice="Voice ID or part of one, such as ryan.")
    @commands.hybrid_command(name="setvoice", help="Set your TTS voice for this server.")
    @app_commands.describe(voice="Voice ID or part of one, such as ryan.")
    async def setvoice(self, ctx, *, voice: str):
        try:
            voices = await self._voices()
        except Exception as error:
            self.logger.warning("Unable to fetch Edge TTS voices: %s", error)
            await ctx.send("I could not fetch the TTS voice catalogue. Please try again later.")
            return
        matches = match_voices([item["ShortName"] for item in voices], voice)
        if not matches:
            await ctx.send(f"Unknown voice `{voice}`. Use !listvoice to see the options.")
            return
        if len(matches) > len(NUMBER_EMOJIS):
            await ctx.send(f"{len(matches)} voices match `{voice}`. Please be more specific.")
            return
        selected = matches[0] if len(matches) == 1 else await self._pick_voice(ctx, matches)
        if not selected:
            return
        await self.preferences.set_voice(str(ctx.guild.id), str(ctx.author.id), selected)
        await ctx.send(f"Your TTS voice for this server is now `{selected}`.")

    @describe_parameters(language="Optional language or locale filter, such as en or en-GB.")
    @commands.hybrid_command(name="listvoice", help="List voices available for TTS.")
    @app_commands.describe(language="Optional language or locale filter, such as en or en-GB.")
    async def listvoice(self, ctx, language: Optional[str] = None):
        try:
            voices = await self._voices()
        except Exception as error:
            self.logger.warning("Unable to fetch Edge TTS voices: %s", error)
            await ctx.send("I could not fetch the TTS voice catalogue. Please try again later.")
            return
        if language:
            language = language.casefold()
            voices = [
                voice
                for voice in voices
                if voice.get("Locale", "").casefold() == language
                or voice.get("Locale", "").casefold().startswith(f"{language}-")
            ]
        selected = await self.preferences.selected_voice(str(ctx.guild.id), str(ctx.author.id))
        view = VoiceListView(voices)
        await ctx.send(f"Your selected voice: `{selected}`" if selected else None, embed=view._embed(), view=view)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if not member.guild:
            return
        guild_id = str(member.guild.id)
        if self.bot.user and member.id == self.bot.user.id and before.channel and not after.channel:
            if not await self.bot.guild_audio.survived_voice_drop(member.guild):
                await self.bot.guild_audio.discard(guild_id)
            return
        client = member.guild.voice_client
        if not client or not client.channel:
            return
        if any(not channel_member.bot for channel_member in client.channel.members):
            return
        await self.bot.guild_audio.discard(guild_id)

    def cog_unload(self):
        self.bot.loop.create_task(self.bot.guild_audio.close_all())


async def setup(bot):
    await bot.add_cog(TtsCommands(bot))
