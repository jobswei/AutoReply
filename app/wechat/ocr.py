from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Sequence

import Vision
from Foundation import NSURL
from Quartz import CGRectMake


Direction = Literal["incoming", "outgoing", "system", "header", "input"]
VOICE_DURATION_PATTERN = re.compile(r"^\d+(?:\.\d+)?\s*[\"'\u2033\u201d\u79d2]$")


class OCRError(RuntimeError):
    """Raised when macOS Vision cannot recognize the screenshot."""


@dataclass(frozen=True)
class Region:
    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True)
class OCRItem:
    text: str
    confidence: float
    x: float
    top: float
    width: float
    height: float
    direction: Direction

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.top + self.height

    @property
    def signature(self) -> tuple[str, str, float]:
        return (self.direction, normalize_text(self.text), round(self.top, 2))


@dataclass(frozen=True)
class ChatScan:
    title: str
    header_items: tuple[OCRItem, ...]
    message_items: tuple[OCRItem, ...]
    input_items: tuple[OCRItem, ...] = ()

    @property
    def conversation_messages(self) -> tuple[OCRItem, ...]:
        return tuple(
            item
            for item in self.message_items
            if item.direction in ("incoming", "outgoing")
            and is_text_message(item.text)
        )

    @property
    def latest_incoming(self) -> OCRItem | None:
        messages = self.conversation_messages
        if not messages or messages[-1].direction != "incoming":
            return None
        return messages[-1]

    @property
    def input_text(self) -> str:
        return " ".join(item.text for item in self.input_items).strip()


# Ratios measured from WeChat 4.1.x. Vision reports boxes relative to each ROI.
HEADER_REGION = Region(x=0.34, y=0.92, width=0.66, height=0.08)
MESSAGE_REGION = Region(x=0.34, y=0.25, width=0.66, height=0.67)
INPUT_REGION = Region(x=0.34, y=0.0, width=0.66, height=0.25)


def normalize_text(text: str) -> str:
    return " ".join(text.split()).strip()


def is_text_message(text: str) -> bool:
    normalized = normalize_text(text)
    return bool(normalized) and VOICE_DURATION_PATTERN.fullmatch(normalized) is None


def classify_direction(x: float, width: float) -> Direction:
    right = x + width
    if x <= 0.26:
        return "incoming"
    if right >= 0.78:
        return "outgoing"
    return "system"


def _make_request(region: Region, languages: Sequence[str]) -> object:
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(list(languages))
    request.setUsesLanguageCorrection_(True)
    request.setRegionOfInterest_(
        CGRectMake(region.x, region.y, region.width, region.height)
    )
    return request


def _items_from_request(
    request: object,
    *,
    direction: Direction | None,
    min_confidence: float,
) -> tuple[OCRItem, ...]:
    items: list[OCRItem] = []
    for observation in list(request.results() or []):
        candidates = list(observation.topCandidates_(1) or [])
        if not candidates:
            continue
        candidate = candidates[0]
        confidence = float(candidate.confidence())
        text = normalize_text(str(candidate.string()))
        if not text or confidence < min_confidence:
            continue
        box = observation.boundingBox()
        x = float(box.origin.x)
        width = float(box.size.width)
        item_direction = direction or classify_direction(x, width)
        items.append(
            OCRItem(
                text=text,
                confidence=confidence,
                x=x,
                top=1.0 - float(box.origin.y) - float(box.size.height),
                width=width,
                height=float(box.size.height),
                direction=item_direction,
            )
        )
    return tuple(sorted(items, key=lambda item: (item.top, item.x)))


def _extract_title(items: Sequence[OCRItem]) -> str:
    if not items:
        return ""
    # The title is left-aligned in the conversation header. Menu icons on the
    # right are normally not recognized as text, but x ordering keeps them last.
    return items[0].text


def scan_chat_image(
    image_path: Path,
    *,
    languages: Sequence[str] = ("zh-Hans", "en-US"),
    min_confidence: float = 0.25,
) -> ChatScan:
    if not image_path.is_file():
        raise OCRError(f"Screenshot does not exist: {image_path}")

    header_request = _make_request(HEADER_REGION, languages)
    message_request = _make_request(MESSAGE_REGION, languages)
    input_request = _make_request(INPUT_REGION, languages)
    handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(
        NSURL.fileURLWithPath_(str(image_path)), {}
    )
    success, error = handler.performRequests_error_(
        [header_request, message_request, input_request], None
    )
    if not success:
        raise OCRError(f"Vision text recognition failed: {error}")

    header_items = _items_from_request(
        header_request, direction="header", min_confidence=min_confidence
    )
    message_items = _items_from_request(
        message_request, direction=None, min_confidence=min_confidence
    )
    input_items = _items_from_request(
        input_request, direction="input", min_confidence=min_confidence
    )
    return ChatScan(
        title=_extract_title(header_items),
        header_items=header_items,
        message_items=message_items,
        input_items=input_items,
    )


def scan_send_surface_image(
    image_path: Path,
    *,
    languages: Sequence[str] = ("zh-Hans", "en-US"),
    min_confidence: float = 0.25,
) -> ChatScan:
    """Read only the chat title and input area used by send safety checks."""
    if not image_path.is_file():
        raise OCRError(f"Screenshot does not exist: {image_path}")

    header_request = _make_request(HEADER_REGION, languages)
    input_request = _make_request(INPUT_REGION, languages)
    handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(
        NSURL.fileURLWithPath_(str(image_path)), {}
    )
    success, error = handler.performRequests_error_(
        [header_request, input_request], None
    )
    if not success:
        raise OCRError(f"Vision text recognition failed: {error}")

    header_items = _items_from_request(
        header_request, direction="header", min_confidence=min_confidence
    )
    input_items = _items_from_request(
        input_request, direction="input", min_confidence=min_confidence
    )
    return ChatScan(
        title=_extract_title(header_items),
        header_items=header_items,
        message_items=(),
        input_items=input_items,
    )


def titles_match(expected: str, detected: str) -> bool:
    def compact(value: str) -> str:
        return "".join(character.casefold() for character in value if character.isalnum())

    expected_compact = compact(expected)
    detected_compact = compact(detected)
    if not expected_compact or not detected_compact:
        return False
    return (
        expected_compact in detected_compact
        or detected_compact in expected_compact
    )


def titles_match_exact(expected: str, detected: str) -> bool:
    def compact(value: str) -> str:
        return "".join(
            character.casefold() for character in value if character.isalnum()
        )

    expected_compact = compact(expected)
    detected_compact = compact(detected)
    return bool(expected_compact) and expected_compact == detected_compact
