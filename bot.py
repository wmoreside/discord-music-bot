import asyncio
import os

import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv
from yt_dlp.utils import DownloadError

FFMPEG_BEFORE = "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
FFMPEG_OPTIONS = "-vn"

YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,
    "quiet": True,
    "no_warnings": True,
}

# Incremented whenever /play or /stop is called to invalidate the current session.
# Tracks will only loop after stopping if the session has not changed.
session = 0


class MusicBot(discord.Client):
    def __init__(self, guild_id: int):
        super().__init__(intents=discord.Intents.default())
        self.command_guild = discord.Object(guild_id)
        self.tree = app_commands.CommandTree(self)
        self.tree.command(
            description="Play a song from a YouTube link",
            guild=self.command_guild,
        )(play)
        self.tree.command(
            description="Stop playing and disconnect",
            guild=self.command_guild,
        )(stop)

    async def setup_hook(self):
        await self.tree.sync(guild=self.command_guild)


def get_stream_url(url: str) -> str:
    with yt_dlp.YoutubeDL(YTDL_OPTIONS) as ydl:  # type: ignore
        info = ydl.extract_info(url, download=False)

    stream_url = None if info is None else info.get("url")

    if not isinstance(stream_url, str):
        raise DownloadError("No playable audio stream found.")

    return stream_url


async def play_looped(voice: discord.VoiceClient, url: str, my_session: int):
    # Stream URLs expire after a while, so re-resolve on every loop iteration.
    stream_url = await asyncio.to_thread(get_stream_url, url)

    if my_session != session or not voice.is_connected():
        return

    source = discord.FFmpegPCMAudio(
        stream_url,
        before_options=FFMPEG_BEFORE,
        options=FFMPEG_OPTIONS,
    )

    loop = asyncio.get_running_loop()

    def restart(_):
        if my_session == session and voice.is_connected():
            asyncio.run_coroutine_threadsafe(
                play_looped(voice, url, my_session),
                loop,
            )

    voice.play(source, after=restart)


@app_commands.describe(url="A YouTube link")
async def play(interaction: discord.Interaction, url: str):
    global session

    user = interaction.user
    if not isinstance(user, discord.Member):
        return

    guild = interaction.guild
    if guild is None:
        return

    if user.voice is None or user.voice.channel is None:
        await interaction.response.send_message(
            "You need to be in a voice channel to use /play.",
            ephemeral=True,
        )
        return

    # Resolving the URL can take a few seconds, so acknowledge early.
    await interaction.response.defer()

    session += 1

    voice = guild.voice_client
    channel = user.voice.channel
    if not isinstance(voice, discord.VoiceClient):
        voice = await channel.connect()
    elif voice.channel != channel:
        await voice.move_to(channel)

    if voice.is_playing():
        voice.stop()

    try:
        await play_looped(voice, url, session)
    except DownloadError:
        await interaction.followup.send(
            "Couldn't play that link. Make sure it's a valid YouTube URL.",
        )
        return

    await interaction.followup.send(f"Now playing: {url}")


async def stop(interaction: discord.Interaction):
    global session

    session += 1

    guild = interaction.guild
    voice = None if guild is None else guild.voice_client
    if not isinstance(voice, discord.VoiceClient):
        await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        return

    voice.stop()
    await voice.disconnect()
    await interaction.response.send_message("Bye!")


if __name__ == "__main__":
    load_dotenv()
    client = MusicBot(int(os.environ["GUILD_ID"]))
    client.run(os.environ["DISCORD_TOKEN"])
