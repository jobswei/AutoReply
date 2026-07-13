from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.config import VoiceTranscriptionConfig
from app.wechat.voice import (
    MacOSSpeechTranscriber,
    VoiceTranscriptionError,
    extract_wechat_voice_transcript,
)


def _varint(value: int) -> bytes:
    encoded = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        encoded.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(encoded)


def protobuf_text(field: int, text: str | bytes) -> bytes:
    value = text.encode() if isinstance(text, str) else text
    return _varint((field << 3) | 2) + _varint(len(value)) + value


class WeChatVoiceTests(unittest.TestCase):
    def test_extracts_wechat_transcript_from_packed_info(self) -> None:
        packed = protobuf_text(5, protobuf_text(2, "明天下午见"))

        self.assertEqual(
            extract_wechat_voice_transcript(packed),
            "明天下午见",
        )

    def test_rejects_invalid_or_control_character_transcript(self) -> None:
        self.assertEqual(extract_wechat_voice_transcript(b"not protobuf"), "")
        packed = protobuf_text(5, protobuf_text(2, "不能\x00使用"))
        self.assertEqual(extract_wechat_voice_transcript(packed), "")

    def test_local_transcriber_decodes_recognizes_and_caches(self) -> None:
        transcriber = MacOSSpeechTranscriber(
            VoiceTranscriptionConfig(retry_delay_seconds=10)
        )
        with (
            patch("app.wechat.voice._decode_silk_to_wav") as decode,
            patch(
                "app.wechat.voice._recognize_wav",
                return_value="  转写结果  ",
            ) as recognize,
        ):
            first = transcriber.transcribe_silk(b"silk data")
            second = transcriber.transcribe_silk(b"silk data")

        self.assertEqual(first, "转写结果")
        self.assertEqual(second, "转写结果")
        decode.assert_called_once()
        recognize.assert_called_once()

    def test_local_transcriber_applies_failure_retry_delay(self) -> None:
        clock = [100.0]
        transcriber = MacOSSpeechTranscriber(
            VoiceTranscriptionConfig(retry_delay_seconds=10),
            monotonic=lambda: clock[0],
        )
        with (
            patch("app.wechat.voice._decode_silk_to_wav"),
            patch(
                "app.wechat.voice._recognize_wav",
                side_effect=VoiceTranscriptionError("permission denied"),
            ) as recognize,
        ):
            with self.assertRaisesRegex(VoiceTranscriptionError, "permission"):
                transcriber.transcribe_silk(b"silk data")
            with self.assertRaisesRegex(VoiceTranscriptionError, "permission"):
                transcriber.transcribe_silk(b"silk data")
            clock[0] += 11
            with self.assertRaisesRegex(VoiceTranscriptionError, "permission"):
                transcriber.transcribe_silk(b"silk data")

        self.assertEqual(recognize.call_count, 2)


if __name__ == "__main__":
    unittest.main()
