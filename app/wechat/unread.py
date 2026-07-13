from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import Vision
from Foundation import NSURL
from PIL import Image
from Quartz import CGRectMake

from app.wechat.ocr import normalize_text


class UnreadDetectionError(RuntimeError):
    """Raised when the unread chat list cannot be inspected."""


@dataclass(frozen=True)
class SidebarText:
    text: str
    confidence: float
    x: float
    top: float
    width: float
    height: float


@dataclass(frozen=True)
class UnreadChat:
    title: str
    row_y: float
    confidence: float


SIDEBAR_REGION = (0.068, 0.0, 0.272, 0.92)
BADGE_X_RANGE = (0.105, 0.14)


def detect_unread_chats(
    image_path: Path,
    *,
    languages: Sequence[str] = ("zh-Hans", "en-US"),
    min_confidence: float = 0.25,
) -> tuple[UnreadChat, ...]:
    if not image_path.is_file():
        raise UnreadDetectionError(f"Screenshot does not exist: {image_path}")

    badge_centers = detect_red_badge_centers(image_path)
    if not badge_centers:
        return ()
    sidebar_items = recognize_sidebar(
        image_path,
        languages=languages,
        min_confidence=min_confidence,
    )
    return match_badges_to_titles(badge_centers, sidebar_items)


def detect_red_badge_centers(image_path: Path) -> tuple[float, ...]:
    try:
        image = Image.open(image_path).convert("RGB")
    except OSError as exc:
        raise UnreadDetectionError(f"Could not read screenshot: {exc}") from exc

    width, height = image.size
    x_start = int(width * BADGE_X_RANGE[0])
    x_end = int(width * BADGE_X_RANGE[1])
    y_start = int(height * 0.08)
    y_end = int(height * 0.99)
    red_rows: list[tuple[int, int]] = []

    for y in range(y_start, y_end):
        red_count = 0
        for x in range(x_start, x_end):
            red, green, blue = image.getpixel((x, y))
            if (
                red > 210
                and green < 125
                and blue < 125
                and red - green > 90
                and red - blue > 90
            ):
                red_count += 1
        if red_count >= 3:
            red_rows.append((y, red_count))

    groups: list[list[tuple[int, int]]] = []
    for y, count in red_rows:
        if not groups or y - groups[-1][-1][0] > 4:
            groups.append([])
        groups[-1].append((y, count))

    min_red_pixels = max(15, int(width * height * 0.00001))
    centers: list[float] = []
    for group in groups:
        top = group[0][0]
        bottom = group[-1][0]
        normalized_height = (bottom - top + 1) / height
        red_pixels = sum(count for _, count in group)
        if not 0.004 <= normalized_height <= 0.03:
            continue
        if red_pixels < min_red_pixels:
            continue
        centers.append((top + bottom) / (2 * height))

    return tuple(centers)


def recognize_sidebar(
    image_path: Path,
    *,
    languages: Sequence[str],
    min_confidence: float,
) -> tuple[SidebarText, ...]:
    x, y, width, height = SIDEBAR_REGION
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    request.setRecognitionLanguages_(list(languages))
    request.setUsesLanguageCorrection_(True)
    request.setRegionOfInterest_(CGRectMake(x, y, width, height))
    handler = Vision.VNImageRequestHandler.alloc().initWithURL_options_(
        NSURL.fileURLWithPath_(str(image_path)), {}
    )
    success, error = handler.performRequests_error_([request], None)
    if not success:
        raise UnreadDetectionError(f"Sidebar OCR failed: {error}")

    screen_top = 1.0 - y - height
    items: list[SidebarText] = []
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
        relative_top = 1.0 - float(box.origin.y) - float(box.size.height)
        items.append(
            SidebarText(
                text=text,
                confidence=confidence,
                x=x + float(box.origin.x) * width,
                top=screen_top + relative_top * height,
                width=float(box.size.width) * width,
                height=float(box.size.height) * height,
            )
        )
    return tuple(sorted(items, key=lambda item: (item.top, item.x)))


def match_badges_to_titles(
    badge_centers: Sequence[float],
    sidebar_items: Sequence[SidebarText],
) -> tuple[UnreadChat, ...]:
    matches: list[UnreadChat] = []
    for center in badge_centers:
        candidates = [
            item
            for item in sidebar_items
            if 0.12 <= item.x <= 0.25 and abs(item.top - center) <= 0.027
        ]
        if not candidates:
            continue
        title = max(
            candidates,
            key=lambda item: (
                -abs(item.top - center),
                item.height,
                item.confidence,
            ),
        )
        matches.append(
            UnreadChat(
                title=title.text,
                row_y=center,
                confidence=title.confidence,
            )
        )
    return tuple(matches)

