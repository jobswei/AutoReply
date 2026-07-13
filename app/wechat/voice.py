from __future__ import annotations

import hashlib
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path

from app.config import VoiceTranscriptionConfig


class VoiceTranscriptionError(RuntimeError):
    """Raised when a WeChat voice message cannot be transcribed."""


def extract_wechat_voice_transcript(value: object) -> str:
    """Extract the transcript written by WeChat into packed_info_data.

    WeChat 4.x stores voice-to-text data in protobuf field 5.2.  A tiny
    wire-format reader keeps this independent from an unavailable .proto file.
    """

    if not isinstance(value, (bytes, bytearray, memoryview)):
        return ""
    packed = bytes(value)
    for outer in _length_delimited_fields(packed, 5):
        for transcript in _length_delimited_fields(outer, 2):
            try:
                text = transcript.decode("utf-8").strip()
            except UnicodeDecodeError:
                continue
            if text and not any(ord(character) < 32 for character in text):
                return text
    return ""


def _length_delimited_fields(data: bytes, wanted_field: int) -> tuple[bytes, ...]:
    results: list[bytes] = []
    position = 0
    try:
        while position < len(data):
            key, position = _read_varint(data, position)
            field_number = key >> 3
            wire_type = key & 7
            if field_number == 0:
                return ()
            if wire_type == 0:
                _, position = _read_varint(data, position)
            elif wire_type == 1:
                position += 8
            elif wire_type == 2:
                size, position = _read_varint(data, position)
                end = position + size
                if end > len(data):
                    return ()
                if field_number == wanted_field:
                    results.append(data[position:end])
                position = end
            elif wire_type == 5:
                position += 4
            else:
                return ()
            if position > len(data):
                return ()
    except ValueError:
        return ()
    return tuple(results)


def _read_varint(data: bytes, position: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while position < len(data) and shift < 70:
        byte = data[position]
        position += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, position
        shift += 7
    raise ValueError("invalid protobuf varint")


class MacOSSpeechTranscriber:
    def __init__(
        self,
        config: VoiceTranscriptionConfig,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.monotonic = monotonic
        self._successes: dict[str, str] = {}
        self._failures: dict[str, tuple[float, str]] = {}

    def transcribe_silk(self, voice_data: bytes) -> str:
        if not voice_data:
            raise VoiceTranscriptionError("微信语音数据为空")
        fingerprint = hashlib.sha256(voice_data).hexdigest()
        if fingerprint in self._successes:
            return self._successes[fingerprint]
        failed = self._failures.get(fingerprint)
        if failed is not None:
            failed_at, detail = failed
            if self.monotonic() - failed_at < self.config.retry_delay_seconds:
                raise VoiceTranscriptionError(detail)

        try:
            with tempfile.TemporaryDirectory(prefix="auto-reply-voice-") as directory:
                root = Path(directory)
                silk_path = root / "message.silk"
                pcm_path = root / "message.pcm"
                wav_path = root / "message.wav"
                silk_path.write_bytes(voice_data)
                _decode_silk_to_wav(silk_path, pcm_path, wav_path)
                transcript = _recognize_wav(
                    wav_path,
                    locale=self.config.locale,
                    timeout_seconds=self.config.timeout_seconds,
                    require_on_device=self.config.require_on_device,
                ).strip()
            if not transcript:
                raise VoiceTranscriptionError("系统语音识别返回了空文本")
        except VoiceTranscriptionError as exc:
            self._failures[fingerprint] = (self.monotonic(), str(exc))
            raise
        except Exception as exc:
            detail = f"语音转写失败：{exc}"
            self._failures[fingerprint] = (self.monotonic(), detail)
            raise VoiceTranscriptionError(detail) from exc

        self._successes[fingerprint] = transcript
        self._failures.pop(fingerprint, None)
        return transcript


def _decode_silk_to_wav(silk_path: Path, pcm_path: Path, wav_path: Path) -> None:
    try:
        import pilk
    except ImportError as exc:
        raise VoiceTranscriptionError(
            "缺少 pilk，无法解码微信 SILK 语音；请重新安装 requirements.txt"
        ) from exc

    try:
        pilk.decode(str(silk_path), str(pcm_path), pcm_rate=24000)
    except Exception as exc:
        raise VoiceTranscriptionError(f"微信 SILK 解码失败：{exc}") from exc

    import wave

    with pcm_path.open("rb") as pcm, wave.open(str(wav_path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(24000)
        wav.writeframes(pcm.read())


def _recognize_wav(
    wav_path: Path,
    *,
    locale: str,
    timeout_seconds: float,
    require_on_device: bool,
) -> str:
    try:
        import Speech
        from Foundation import NSDate, NSLocale, NSRunLoop, NSURL
    except ImportError as exc:
        raise VoiceTranscriptionError(
            "缺少 macOS Speech 框架；请重新安装 requirements.txt"
        ) from exc

    _ensure_speech_authorized(Speech, NSDate, NSRunLoop, timeout_seconds)
    recognizer = Speech.SFSpeechRecognizer.alloc().initWithLocale_(
        NSLocale.localeWithLocaleIdentifier_(locale)
    )
    if recognizer is None or not recognizer.isAvailable():
        raise VoiceTranscriptionError(f"macOS 语音识别当前不可用：{locale}")

    request = Speech.SFSpeechURLRecognitionRequest.alloc().initWithURL_(
        NSURL.fileURLWithPath_(str(wav_path))
    )
    request.setShouldReportPartialResults_(False)
    if require_on_device:
        if not recognizer.supportsOnDeviceRecognition():
            raise VoiceTranscriptionError(
                f"macOS 不支持 {locale} 的设备端语音识别"
            )
        request.setRequiresOnDeviceRecognition_(True)

    finished = threading.Event()
    result_text: list[str] = []
    errors: list[str] = []

    def handle_result(result: object, error: object) -> None:
        if result is not None:
            transcription = result.bestTranscription()
            if transcription is not None:
                result_text[:] = [str(transcription.formattedString())]
            if result.isFinal():
                finished.set()
        if error is not None:
            description = getattr(error, "localizedDescription", lambda: str(error))()
            errors[:] = [str(description)]
            finished.set()

    task = recognizer.recognitionTaskWithRequest_resultHandler_(
        request, handle_result
    )
    _wait_for_callback(finished, NSDate, NSRunLoop, timeout_seconds)
    if not finished.is_set():
        task.cancel()
        raise VoiceTranscriptionError("macOS 语音识别超时")
    if errors and not result_text:
        raise VoiceTranscriptionError(f"macOS 语音识别失败：{errors[0]}")
    return result_text[0] if result_text else ""


def _ensure_speech_authorized(
    Speech: object,
    NSDate: object,
    NSRunLoop: object,
    timeout_seconds: float,
) -> None:
    status = Speech.SFSpeechRecognizer.authorizationStatus()
    if status == Speech.SFSpeechRecognizerAuthorizationStatusAuthorized:
        return
    if status == Speech.SFSpeechRecognizerAuthorizationStatusNotDetermined:
        finished = threading.Event()
        statuses: list[int] = []

        def authorized(new_status: int) -> None:
            statuses[:] = [int(new_status)]
            finished.set()

        Speech.SFSpeechRecognizer.requestAuthorization_(authorized)
        _wait_for_callback(finished, NSDate, NSRunLoop, timeout_seconds)
        if not finished.is_set():
            raise VoiceTranscriptionError("等待 macOS 语音识别授权超时")
        status = statuses[0]
    if status != Speech.SFSpeechRecognizerAuthorizationStatusAuthorized:
        raise VoiceTranscriptionError(
            "没有 macOS 语音识别权限；请在系统设置的隐私与安全性中授权"
        )


def _wait_for_callback(
    finished: threading.Event,
    NSDate: object,
    NSRunLoop: object,
    timeout_seconds: float,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while not finished.is_set() and time.monotonic() < deadline:
        NSRunLoop.currentRunLoop().runUntilDate_(
            NSDate.dateWithTimeIntervalSinceNow_(0.05)
        )
