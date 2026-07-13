#!/usr/bin/env python3
"""Read-only Accessibility probe for the macOS WeChat desktop client."""

from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any, Sequence


EXIT_NOT_TRUSTED = 2
EXIT_WECHAT_NOT_RUNNING = 3
EXIT_NO_WINDOWS = 4

TEXT_ROLES = {"AXStaticText", "AXTextArea", "AXTextField", "AXButton"}
INPUT_ROLES = {"AXTextArea", "AXTextField", "AXComboBox"}
CHILD_ATTRIBUTES = ("AXChildren", "AXVisibleChildren", "AXRows", "AXContents")


@dataclass(frozen=True)
class AXBindings:
    copy_attribute_value: Any
    create_application: Any
    is_process_trusted: Any
    is_process_trusted_with_options: Any
    trusted_prompt_key: Any


@dataclass
class Candidate:
    path: str
    role: str
    title: str | None
    description: str | None
    value: str | None


@dataclass
class ProbeState:
    visited: int = 0
    truncated: bool = False
    role_counts: Counter[str] | None = None
    text_candidates: list[Candidate] | None = None
    input_candidates: list[Candidate] | None = None

    def __post_init__(self) -> None:
        self.role_counts = Counter()
        self.text_candidates = []
        self.input_candidates = []


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Inspect the macOS Accessibility tree exposed by the desktop "
            "WeChat client. This command is read-only."
        )
    )
    parser.add_argument(
        "--process-name",
        default="WeChat",
        help="exact macOS process name (default: WeChat)",
    )
    parser.add_argument("--pid", type=int, help="inspect a specific process ID")
    parser.add_argument(
        "--request-access",
        action="store_true",
        help="ask macOS to show the Accessibility permission prompt",
    )
    parser.add_argument(
        "--show-text",
        action="store_true",
        help="show titles, values, and descriptions; may reveal private messages",
    )
    parser.add_argument(
        "--max-depth",
        type=positive_int,
        default=12,
        help="maximum tree depth to visit (default: 12)",
    )
    parser.add_argument(
        "--max-nodes",
        type=positive_int,
        default=1200,
        help="maximum number of UI elements to visit (default: 1200)",
    )
    return parser.parse_args(argv)


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def load_bindings() -> AXBindings:
    try:
        from ApplicationServices import (  # type: ignore[import-not-found]
            AXIsProcessTrusted,
            AXIsProcessTrustedWithOptions,
            AXUIElementCopyAttributeValue,
            AXUIElementCreateApplication,
            kAXTrustedCheckOptionPrompt,
        )
    except ImportError as exc:
        print(
            "Missing PyObjC dependency. Run:\n"
            "  python3 -m venv .venv\n"
            "  .venv/bin/python -m pip install -r requirements.txt",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc

    return AXBindings(
        copy_attribute_value=AXUIElementCopyAttributeValue,
        create_application=AXUIElementCreateApplication,
        is_process_trusted=AXIsProcessTrusted,
        is_process_trusted_with_options=AXIsProcessTrustedWithOptions,
        trusted_prompt_key=kAXTrustedCheckOptionPrompt,
    )


def find_process_ids(process_name: str) -> list[int]:
    result = subprocess.run(
        ["/usr/bin/pgrep", "-x", process_name],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode not in (0, 1):
        detail = result.stderr.strip() or f"exit code {result.returncode}"
        raise RuntimeError(f"pgrep failed: {detail}")

    return [int(line) for line in result.stdout.splitlines() if line.strip()]


def copy_attribute(bindings: AXBindings, element: Any, name: str) -> Any | None:
    try:
        result = bindings.copy_attribute_value(element, name, None)
    except Exception:
        return None

    if not isinstance(result, tuple) or len(result) != 2:
        return None

    error, value = result
    return value if error == 0 else None


def element_identity(element: Any) -> int | str:
    try:
        return hash(element)
    except (TypeError, ValueError):
        return repr(element)


def collection_items(value: Any) -> list[Any]:
    if value is None or isinstance(value, (str, bytes)):
        return []
    try:
        return list(value)
    except TypeError:
        return []


def scalar_text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (str, int, float)):
        text = " ".join(str(value).split())
        return text or None
    return None


def format_scalar(value: Any, show_text: bool, limit: int = 120) -> str | None:
    text = scalar_text(value)
    if text is None:
        return None
    if not show_text:
        return f"<redacted:{len(text)} chars>"
    if len(text) > limit:
        text = f"{text[: limit - 3]}..."
    return repr(text)


def element_children(bindings: AXBindings, element: Any) -> list[Any]:
    children: list[Any] = []
    seen: set[int | str] = set()

    for attribute in CHILD_ATTRIBUTES:
        value = copy_attribute(bindings, element, attribute)
        items = collection_items(value)
        if not items:
            continue
        for child in items:
            marker = element_identity(child)
            if marker not in seen:
                seen.add(marker)
                children.append(child)
        if children and attribute == "AXChildren":
            break

    return children


def describe_element(
    bindings: AXBindings,
    element: Any,
    path: str,
    depth: int,
    show_text: bool,
) -> tuple[str, Candidate]:
    role = scalar_text(copy_attribute(bindings, element, "AXRole")) or "AXUnknown"
    subrole = scalar_text(copy_attribute(bindings, element, "AXSubrole"))
    title = scalar_text(copy_attribute(bindings, element, "AXTitle"))
    description = scalar_text(copy_attribute(bindings, element, "AXDescription"))
    value = scalar_text(copy_attribute(bindings, element, "AXValue"))
    focused = copy_attribute(bindings, element, "AXFocused")
    enabled = copy_attribute(bindings, element, "AXEnabled")

    details: list[str] = []
    if subrole:
        details.append(f"subrole={subrole}")
    for label, raw_value in (
        ("title", title),
        ("description", description),
        ("value", value),
    ):
        rendered = format_scalar(raw_value, show_text)
        if rendered:
            details.append(f"{label}={rendered}")
    if isinstance(focused, bool):
        details.append(f"focused={str(focused).lower()}")
    if isinstance(enabled, bool):
        details.append(f"enabled={str(enabled).lower()}")

    suffix = f" {' '.join(details)}" if details else ""
    line = f"{'  ' * depth}{path} {role}{suffix}"
    candidate = Candidate(path, role, title, description, value)
    return line, candidate


def walk_tree(
    bindings: AXBindings,
    element: Any,
    path: str,
    depth: int,
    args: argparse.Namespace,
    state: ProbeState,
    seen: set[int | str],
) -> None:
    if state.visited >= args.max_nodes:
        state.truncated = True
        return

    marker = element_identity(element)
    if marker in seen:
        return
    seen.add(marker)

    line, candidate = describe_element(
        bindings, element, path, depth, args.show_text
    )
    print(line)
    state.visited += 1
    assert state.role_counts is not None
    assert state.text_candidates is not None
    assert state.input_candidates is not None
    state.role_counts[candidate.role] += 1

    if candidate.role in TEXT_ROLES and any(
        (candidate.title, candidate.description, candidate.value)
    ):
        state.text_candidates.append(candidate)
    if candidate.role in INPUT_ROLES:
        state.input_candidates.append(candidate)

    if depth >= args.max_depth:
        if element_children(bindings, element):
            state.truncated = True
        return

    for index, child in enumerate(element_children(bindings, element)):
        walk_tree(
            bindings,
            child,
            f"{path}.{index}",
            depth + 1,
            args,
            state,
            seen,
        )
        if state.visited >= args.max_nodes:
            state.truncated = True
            return


def print_candidate(candidate: Candidate, show_text: bool) -> None:
    parts = [f"{candidate.path} {candidate.role}"]
    for label, value in (
        ("title", candidate.title),
        ("description", candidate.description),
        ("value", candidate.value),
    ):
        rendered = format_scalar(value, show_text, limit=80)
        if rendered:
            parts.append(f"{label}={rendered}")
    print("  " + " ".join(parts))


def print_summary(state: ProbeState, show_text: bool) -> None:
    assert state.role_counts is not None
    assert state.text_candidates is not None
    assert state.input_candidates is not None

    print("\nSummary")
    print(f"  visited nodes: {state.visited}")
    print(f"  traversal truncated: {str(state.truncated).lower()}")
    print("  roles:")
    for role, count in state.role_counts.most_common():
        print(f"    {role}: {count}")

    print("\nCandidates")
    print(f"  editable controls: {len(state.input_candidates)}")
    for candidate in state.input_candidates[:20]:
        print_candidate(candidate, show_text)

    print(f"  text-bearing controls: {len(state.text_candidates)}")
    for candidate in state.text_candidates[-30:]:
        print_candidate(candidate, show_text)

    if not state.input_candidates:
        print(
            "\nNo editable control was exposed. This WeChat build may require "
            "a different UI path or an OCR fallback."
        )
    if not state.text_candidates:
        print(
            "\nNo readable text control was exposed. The next experiment should "
            "use a local screenshot/OCR probe."
        )


def discover_windows(bindings: AXBindings, app_element: Any) -> list[Any]:
    windows: list[Any] = []
    seen: set[int | str] = set()

    def add(element: Any) -> None:
        if element is None:
            return
        marker = element_identity(element)
        if marker not in seen:
            seen.add(marker)
            windows.append(element)

    exposed_windows = copy_attribute(bindings, app_element, "AXWindows")
    for window in collection_items(exposed_windows):
        add(window)

    # WeChat 4.1.x can expose an empty AXWindows list while still publishing
    # its standard window through these two scalar attributes.
    add(copy_attribute(bindings, app_element, "AXMainWindow"))
    add(copy_attribute(bindings, app_element, "AXFocusedWindow"))
    return windows


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    if platform.system() != "Darwin":
        print("This probe only supports macOS.", file=sys.stderr)
        return 1

    bindings = load_bindings()
    if args.request_access:
        bindings.is_process_trusted_with_options(
            {bindings.trusted_prompt_key: True}
        )

    if not bindings.is_process_trusted():
        executable = os.path.relpath(sys.executable, os.getcwd())
        print(
            "Accessibility permission is not enabled for the application that "
            "launched Python.\n"
            "Open System Settings > Privacy & Security > Accessibility, enable "
            "Codex/Terminal/iTerm as appropriate, restart it, then run:\n"
            f"  {executable} scripts/inspect_wechat_ui.py --show-text",
            file=sys.stderr,
        )
        return EXIT_NOT_TRUSTED

    if args.pid is not None:
        pids = [args.pid]
    else:
        pids = find_process_ids(args.process_name)
    if not pids:
        print(
            f"No running process named {args.process_name!r} was found. "
            "Start the desktop WeChat client and try again.",
            file=sys.stderr,
        )
        return EXIT_WECHAT_NOT_RUNNING

    pid = pids[0]
    app_element = bindings.create_application(pid)
    windows = discover_windows(bindings, app_element)
    if not windows:
        print(
            f"WeChat PID {pid} exposed no Accessibility windows. Bring its main "
            "window on screen and try again.",
            file=sys.stderr,
        )
        return EXIT_NO_WINDOWS

    print("WeChat Accessibility probe (read-only)")
    print(f"process: {args.process_name} (PID {pid})")
    print(f"windows: {len(windows)}")
    print(f"text visible: {str(args.show_text).lower()}")
    print()

    state = ProbeState()
    seen: set[int | str] = set()
    for index, window in enumerate(windows):
        walk_tree(
            bindings,
            window,
            f"window[{index}]",
            0,
            args,
            state,
            seen,
        )
        if state.visited >= args.max_nodes:
            break

    print_summary(state, args.show_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
