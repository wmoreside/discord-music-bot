import asyncio
import unittest
import wave
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import Mock

import discord

import bot


class AudioTests(unittest.TestCase):
    def test_local_stream_decodes_to_a_discord_audio_frame(self):
        with TemporaryDirectory() as directory:
            path = Path(directory, "track.wav")
            with wave.open(str(path), "wb") as track:
                track.setparams((1, 2, 48000, 0, "NONE", "uncompressed"))
                track.writeframes(b"\x00\x10\x00\xf0" * 4800)

            handler = partial(SimpleHTTPRequestHandler, directory=directory)
            with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
                thread = Thread(target=server.serve_forever)
                thread.start()
                try:
                    url = f"http://127.0.0.1:{server.server_port}/{path.name}"
                    voice = Mock(spec=discord.VoiceClient)
                    voice.is_connected.return_value = True
                    asyncio.run(bot.play_looped(voice, url, bot.current_playback_id))
                    source = voice.play.call_args.args[0]
                    try:
                        self.assertFalse(source.produced_audio)
                        frame = source.read()
                        self.assertTrue(source.produced_audio)
                    finally:
                        source.cleanup()
                finally:
                    server.shutdown()
                    thread.join()

        # One 20 ms frame of 48 kHz, stereo, 16-bit PCM.
        self.assertEqual(len(frame), 3840)
        self.assertTrue(any(frame))
