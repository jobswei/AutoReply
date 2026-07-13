#!/usr/bin/env python3
"""Extract verified WeChat 4.x database keys from the local WeChat process."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import lldb


PAGE_SIZE = 4096
KEY_SIZE = 32
SALT_SIZE = 16
KEY_PATTERN = re.compile(rb"x'([0-9a-fA-F]{64,192})'")
DEFAULT_ROOT = (
    Path.home()
    / "Library"
    / "Containers"
    / "com.tencent.xinWeChat"
    / "Data"
    / "Documents"
    / "xwechat_files"
)
DEFAULT_WECHAT_EXECUTABLE = Path("/Applications/微信.app/Contents/MacOS/WeChat")
DEFAULT_WECHAT_MODULE = Path("/Applications/微信.app/Contents/Resources/wechat.dylib")


def find_db_storage(root: Path) -> Path:
    candidates = sorted(
        path
        for path in root.glob("wxid_*/db_storage")
        if path.is_dir()
    )
    if not candidates:
        raise FileNotFoundError(f"No WeChat db_storage found under {root}")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def collect_databases(db_storage: Path) -> list[tuple[str, bytes, bytes]]:
    databases: list[tuple[str, bytes, bytes]] = []
    for path in sorted(db_storage.rglob("*.db")):
        if path.name.endswith(("-wal", "-shm")) or path.stat().st_size < PAGE_SIZE:
            continue
        with path.open("rb") as stream:
            page = stream.read(PAGE_SIZE)
        databases.append((str(path.relative_to(db_storage)), page[:SALT_SIZE], page))
    return databases


def verifies_database_key(key: bytes, page: bytes) -> bool:
    salt = page[:SALT_SIZE]
    mac_salt = bytes(value ^ 0x3A for value in salt)
    mac_key = hashlib.pbkdf2_hmac("sha512", key, mac_salt, 2, dklen=KEY_SIZE)
    encrypted_page = page[SALT_SIZE : PAGE_SIZE - 80 + 16]
    expected = page[PAGE_SIZE - 64 : PAGE_SIZE]
    digest = hmac.new(mac_key, encrypted_page, hashlib.sha512)
    digest.update(struct.pack("<I", 1))
    return hmac.compare_digest(digest.digest(), expected)


def text_candidate_keys(data: bytes) -> set[bytes]:
    candidates: set[bytes] = set()
    for match in KEY_PATTERN.finditer(data):
        value = match.group(1)
        if len(value) < 64:
            continue
        try:
            candidates.add(bytes.fromhex(value[:64].decode("ascii")))
        except ValueError:
            continue
    return candidates


def nearby_salt_candidate_keys(data: bytes, salts: set[str]) -> set[bytes]:
    candidates: set[bytes] = set()
    for salt_hex in salts:
        salt = bytes.fromhex(salt_hex)
        position = data.find(salt)
        while position >= 0:
            start = max(0, position - 128)
            end = min(len(data), position + len(salt) + 128)
            for offset in range(start, max(start, end - KEY_SIZE + 1)):
                candidates.add(data[offset : offset + KEY_SIZE])
            position = data.find(salt, position + 1)

        encoded_salt = salt_hex.encode("ascii")
        position = data.find(encoded_salt)
        while position >= 0:
            encoded_key = data[max(0, position - 64) : position]
            if len(encoded_key) == 64:
                try:
                    candidates.add(bytes.fromhex(encoded_key.decode("ascii")))
                except ValueError:
                    pass
            position = data.find(encoded_salt, position + 1)
    return candidates


def readable_regions(process: lldb.SBProcess) -> list[tuple[int, int]]:
    regions: list[tuple[int, int]] = []
    info = lldb.SBMemoryRegionInfo()
    address = 0
    while True:
        error = process.GetMemoryRegionInfo(address, info)
        if error.Fail():
            break
        base = info.GetRegionBase()
        end = info.GetRegionEnd()
        if end <= base:
            break
        size = end - base
        if info.IsReadable() and not info.IsExecutable() and 0 < size < 500 * 1024 * 1024:
            regions.append((base, size))
        address = end
        if address == 0:
            break
    return regions


def scan_running_process(databases: list[tuple[str, bytes, bytes]]) -> dict[str, str]:
    debugger = lldb.SBDebugger.Create()
    debugger.SetAsync(False)
    target = debugger.CreateTarget("")
    error = lldb.SBError()
    process = target.AttachToProcessWithName(
        debugger.GetListener(), "WeChat", False, error
    )
    if not error.Success():
        raise RuntimeError(f"Could not attach to WeChat: {error.GetCString()}")

    unresolved = {salt.hex(): [] for _, salt, _ in databases}
    for relative_path, salt, page in databases:
        unresolved[salt.hex()].append((relative_path, page))
    keys_by_salt: dict[str, str] = {}
    text_matches = 0
    salt_matches = 0

    try:
        regions = readable_regions(process)
        total = sum(size for _, size in regions)
        scanned = 0
        print(f"Scanning {len(regions)} readable regions ({total // (1024 * 1024)} MB)")
        for region_index, (base, size) in enumerate(regions, start=1):
            offset = 0
            while offset < size:
                read_size = min(8 * 1024 * 1024, size - offset)
                chunk_error = lldb.SBError()
                data = process.ReadMemory(base + offset, read_size, chunk_error)
                offset += read_size
                scanned += read_size
                if chunk_error.Fail() or not data:
                    continue
                text_candidates = text_candidate_keys(data)
                nearby_candidates = nearby_salt_candidate_keys(data, set(unresolved))
                text_matches += len(text_candidates)
                salt_matches += len(nearby_candidates)
                for key in text_candidates | nearby_candidates:
                    for salt_hex, entries in list(unresolved.items()):
                        if verifies_database_key(key, entries[0][1]):
                            keys_by_salt[salt_hex] = key.hex()
                            del unresolved[salt_hex]
                            print(
                                f"Verified {len(entries)} database(s); "
                                f"{len(unresolved)} salt(s) remaining"
                            )
                if not unresolved:
                    break
            if region_index % 50 == 0 or region_index == len(regions):
                percent = scanned / total * 100 if total else 100
                print(
                    f"Progress {percent:.1f}% ({len(keys_by_salt)} salts verified, "
                    f"{text_matches} text and {salt_matches} nearby candidates)"
                )
            if not unresolved:
                break
    finally:
        process.Detach()
        lldb.SBDebugger.Destroy(debugger)

    result: dict[str, str] = {}
    for relative_path, salt, _ in databases:
        key = keys_by_salt.get(salt.hex())
        if key:
            result[relative_path] = key
    return result


def find_set_cipher_key_address(
    debugger: lldb.SBDebugger,
    target: lldb.SBTarget,
    process: lldb.SBProcess,
) -> int:
    module = next(
        (
            item
            for item in target.module_iter()
            if item.GetFileSpec().GetFilename() == "WeChat"
        ),
        None,
    )
    if module is None:
        raise RuntimeError("WeChat executable module was not loaded")

    text_address = 0
    text_size = 0
    for index in range(module.GetNumSections()):
        section = module.GetSectionAtIndex(index)
        if section.GetName() != "__TEXT":
            continue
        for sub_index in range(section.GetNumSubSections()):
            subsection = section.GetSubSectionAtIndex(sub_index)
            if subsection.GetName() == "__text":
                text_address = subsection.GetLoadAddress(target)
                text_size = subsection.GetByteSize()
                break
    if not text_address:
        raise RuntimeError("Could not locate WeChat __TEXT,__text")

    malloc_address = None
    for context in target.FindSymbols("malloc"):
        symbol = context.GetSymbol()
        if symbol.IsValid():
            malloc_address = symbol.GetStartAddress().GetLoadAddress(target)
            break
    candidates: list[int] = []
    interpreter = debugger.GetCommandInterpreter()
    for instruction in (0x52800860, 0xD2800860):
        search_start = text_address
        search_end = text_address + text_size
        while search_start < search_end:
            response = lldb.SBCommandReturnObject()
            interpreter.HandleCommand(
                "memory find -e (uint32_t)"
                f"{hex(instruction)} -- {hex(search_start)} {hex(search_end)}",
                response,
            )
            output = response.GetOutput() or ""
            if not response.Succeeded() or "data found" not in output:
                break
            found = None
            for line in output.splitlines():
                if "0x" not in line or "data found" in line:
                    continue
                found = int(line.strip().split("0x")[-1].split()[0].rstrip(":"), 16)
                break
            if found is None:
                break
            candidates.append(found)
            search_start = found + 4

    error = lldb.SBError()
    for address in candidates:
        for offset in range(4, 20, 4):
            instruction_address = address + offset
            raw = process.ReadMemory(instruction_address, 4, error)
            if error.Fail() or len(raw) != 4:
                continue
            instruction = int.from_bytes(raw, "little")
            if instruction >> 26 != 0b100101:
                continue
            immediate = instruction & 0x03FFFFFF
            if immediate & 0x02000000:
                immediate -= 0x04000000
            branch_target = (instruction_address + (immediate << 2)) & 0xFFFFFFFFFFFFFFFF
            symbol = target.ResolveLoadAddress(branch_target).GetSymbol()
            calls_malloc = (
                malloc_address is not None and branch_target == malloc_address
            ) or (symbol.IsValid() and symbol.GetName() == "malloc")
            if not calls_malloc:
                continue
            containing_symbol = target.ResolveLoadAddress(address).GetSymbol()
            if containing_symbol.IsValid():
                return containing_symbol.GetStartAddress().GetLoadAddress(target)
            return address
    raise RuntimeError(
        f"Could not locate setCipherKey (checked {len(candidates)} allocation sites)"
    )


def find_set_cipher_key_file_address(
    debugger: lldb.SBDebugger,
    module_path: Path,
) -> int:
    target = debugger.CreateTarget(str(module_path))
    module = target.GetModuleAtIndex(0)
    if not module.IsValid():
        raise RuntimeError(f"Could not load WeChat module: {module_path}")

    text_section = None
    for index in range(module.GetNumSections()):
        section = module.GetSectionAtIndex(index)
        if section.GetName() != "__TEXT":
            continue
        for sub_index in range(section.GetNumSubSections()):
            subsection = section.GetSubSectionAtIndex(sub_index)
            if subsection.GetName() == "__text":
                text_section = subsection
                break
    if text_section is None:
        raise RuntimeError("Could not locate module __TEXT,__text")

    error = lldb.SBError()
    text = text_section.GetSectionData().ReadRawData(
        error, 0, text_section.GetByteSize()
    )
    if error.Fail() or not text:
        raise RuntimeError(f"Could not read module text: {error.GetCString()}")
    text_base = text_section.GetFileAddress()
    allocation = bytes.fromhex("60088052")
    position = text.find(allocation)
    checked = 0
    while position >= 0:
        checked += 1
        address = text_base + position
        for offset in range(4, 20, 4):
            instruction = int.from_bytes(
                text[position + offset : position + offset + 4], "little"
            )
            if instruction >> 26 != 0b100101:
                continue
            immediate = instruction & 0x03FFFFFF
            if immediate & 0x02000000:
                immediate -= 0x04000000
            branch_target = (address + offset + (immediate << 2)) & 0xFFFFFFFFFFFFFFFF
            symbol = target.ResolveFileAddress(branch_target).GetSymbol()
            if not symbol.IsValid() or symbol.GetName() != "malloc":
                continue
            containing_symbol = target.ResolveFileAddress(address).GetSymbol()
            if containing_symbol.IsValid():
                return containing_symbol.GetStartAddress().GetFileAddress()
            return address
        position = text.find(allocation, position + 1)
    raise RuntimeError(
        f"Could not locate setCipherKey in {module_path} ({checked} sites checked)"
    )


def key_values_from_frame(
    process: lldb.SBProcess,
    frame: lldb.SBFrame,
) -> set[str]:
    values: set[str] = set()
    for register_name in ("x0", "x1", "x2", "x3", "x4", "x5", "x6", "x7"):
        address = frame.FindRegister(register_name).GetValueAsUnsigned()
        if not address:
            continue
        candidate_addresses = [address]
        for offset in (0, 8, 16, 24, 32):
            error = lldb.SBError()
            pointer = process.ReadPointerFromMemory(address + offset, error)
            if error.Success() and pointer:
                candidate_addresses.append(pointer)
        for candidate_address in candidate_addresses:
            error = lldb.SBError()
            try:
                raw_value = process.ReadCStringFromMemory(
                    candidate_address, 192, error
                )
            except Exception:
                continue
            if error.Fail() or not raw_value:
                continue
            for match in re.finditer(r"x'([0-9a-fA-F]{96})'", raw_value):
                values.add(match.group(1).lower())
    return values


def verified_frame_keys(
    process: lldb.SBProcess,
    frame: lldb.SBFrame,
    pages_by_salt: dict[str, bytes],
) -> dict[str, str]:
    candidates: set[bytes] = set()
    memory_addresses: set[int] = set()
    for register_name in ("x0", "x1", "x2", "x3", "x4", "x5", "x6", "x7"):
        address = frame.FindRegister(register_name).GetValueAsUnsigned()
        if not address:
            continue
        memory_addresses.add(address)
        for offset in range(0, 65, 8):
            error = lldb.SBError()
            pointer = process.ReadPointerFromMemory(address + offset, error)
            if error.Success() and pointer:
                memory_addresses.add(pointer)

    for address in memory_addresses:
        try:
            error = lldb.SBError()
            data = process.ReadMemory(address, 256, error)
        except Exception:
            continue
        if error.Fail() or not data:
            continue
        for match in re.finditer(rb"[0-9a-fA-F]{64}", data):
            try:
                candidates.add(bytes.fromhex(match.group(0).decode("ascii")))
            except ValueError:
                pass
        for offset in range(0, len(data) - KEY_SIZE + 1):
            candidates.add(data[offset : offset + KEY_SIZE])

    verified: dict[str, str] = {}
    for candidate in candidates:
        for salt_hex, page in pages_by_salt.items():
            if salt_hex in verified:
                continue
            if verifies_database_key(candidate, page):
                verified[salt_hex] = candidate.hex()
    return verified


def pbkdf_key_from_frame(
    process: lldb.SBProcess,
    frame: lldb.SBFrame,
    pages_by_salt: dict[str, bytes],
) -> tuple[str, str] | None:
    password_address = frame.FindRegister("x1").GetValueAsUnsigned()
    password_length = frame.FindRegister("x2").GetValueAsUnsigned()
    salt_address = frame.FindRegister("x3").GetValueAsUnsigned()
    salt_length = frame.FindRegister("x4").GetValueAsUnsigned()
    prf = frame.FindRegister("x5").GetValueAsUnsigned()
    rounds = frame.FindRegister("x6").GetValueAsUnsigned()
    if not (
        password_address
        and salt_address
        and 0 < password_length <= 128
        and 0 < salt_length <= 64
        and 0 < rounds <= 1_000_000
    ):
        return None

    error = lldb.SBError()
    password = process.ReadMemory(password_address, password_length, error)
    if error.Fail() or len(password) != password_length:
        return None
    error = lldb.SBError()
    salt = process.ReadMemory(salt_address, salt_length, error)
    if error.Fail() or len(salt) != salt_length:
        return None

    hash_names = {1: "sha1", 2: "sha224", 3: "sha256", 4: "sha384", 5: "sha512"}
    for salt_hex, page in pages_by_salt.items():
        database_salt = bytes.fromhex(salt_hex)
        hmac_salt = bytes(value ^ 0x3A for value in database_salt)
        candidates: list[bytes] = []
        if salt == hmac_salt and len(password) == KEY_SIZE:
            candidates.append(password)
        if salt == database_salt and prf in hash_names:
            candidates.append(
                hashlib.pbkdf2_hmac(
                    hash_names[prf], password, salt, rounds, dklen=KEY_SIZE
                )
            )
        for candidate in candidates:
            if verifies_database_key(candidate, page):
                return salt_hex, candidate.hex()
    return None


def click_enter_wechat(timeout: float = 20.0) -> None:
    activate_script = 'tell application id "com.tencent.xinWeChat" to activate'
    bounds_script = (
        'tell application "System Events" to tell process "WeChat" to get '
        '{position, size} of button "进入微信" of group 1 of group 1 of window 1'
    )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            subprocess.run(
                ["osascript", "-e", activate_script], capture_output=True, timeout=3
            )
            result = subprocess.run(
                ["osascript", "-e", bounds_script], capture_output=True, timeout=3
            )
        except subprocess.TimeoutExpired:
            continue
        if result.returncode == 0:
            numbers = [int(value) for value in re.findall(r"\d+", result.stdout.decode())]
            if len(numbers) >= 4:
                x, y, width, height = numbers[:4]
                click = subprocess.run(
                    ["cliclick", f"c:{x + width // 2},{y + height // 2}"],
                    capture_output=True,
                    timeout=3,
                )
                if click.returncode == 0:
                    print("Clicked Enter WeChat; waiting for account databases")
                    return
        time.sleep(0.5)
    print("Enter WeChat button was not available during capture")


def quit_wechat_normally(timeout: float = 12.0) -> bool:
    running = subprocess.run(
        ["pgrep", "-x", "WeChat"], capture_output=True, timeout=3
    )
    if running.returncode != 0:
        return True
    script = """
tell application id "com.tencent.xinWeChat" to activate
tell application "System Events"
    tell process "WeChat"
        repeat 40 times
            if frontmost then exit repeat
            delay 0.1
        end repeat
        click menu item "退出微信" of menu 1 of menu bar item 2 of menu bar 1
    end tell
end tell
"""
    try:
        subprocess.run(
            ["osascript", "-e", script], capture_output=True, timeout=8
        )
    except subprocess.TimeoutExpired:
        pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        running = subprocess.run(
            ["pgrep", "-x", "WeChat"], capture_output=True, timeout=3
        )
        if running.returncode != 0:
            return True
        time.sleep(0.25)
    return False


def launch_and_capture_keys(
    databases: list[tuple[str, bytes, bytes]],
    executable: Path,
    timeout: float,
) -> dict[str, str]:
    if not quit_wechat_normally():
        subprocess.run(["pkill", "-x", "WeChat"], capture_output=True, timeout=3)
    time.sleep(1)
    started = False
    started_pid = ""
    for _ in range(10):
        subprocess.run(["open", "-a", "微信"], capture_output=True, timeout=10)
        for _ in range(10):
            running = subprocess.run(
                ["pgrep", "-x", "WeChat"], capture_output=True, timeout=3
            )
            if running.returncode == 0:
                started = True
                started_pid = running.stdout.decode().splitlines()[0].strip()
                break
            time.sleep(0.5)
        if started:
            break
        time.sleep(1)
    if not started:
        raise RuntimeError("Could not start WeChat through LaunchServices")
    subprocess.run(["kill", "-STOP", started_pid], check=True, timeout=3)

    debugger = lldb.SBDebugger.Create()
    debugger.SetAsync(False)
    target = debugger.CreateTarget("")
    error = lldb.SBError()
    process = target.AttachToProcessWithName(
        debugger.GetListener(), "WeChat", False, error
    )
    if not error.Success():
        raise RuntimeError(f"Could not attach to WeChat: {error.GetCString()}")

    pbkdf_breakpoint = target.BreakpointCreateByName("CCKeyDerivationPBKDF")
    if not pbkdf_breakpoint.IsValid():
        process.Detach()
        raise RuntimeError("Could not create CCKeyDerivationPBKDF breakpoint")

    entries_by_salt: dict[str, list[str]] = {}
    pages_by_salt: dict[str, bytes] = {}
    for relative_path, salt, page in databases:
        entries_by_salt.setdefault(salt.hex(), []).append(relative_path)
        pages_by_salt[salt.hex()] = page
    keys_by_salt: dict[str, str] = {}
    stop_count = 0
    pbkdf_hit_count = 0

    try:
        print(
            f"Capturing database keys while entering WeChat (timeout {timeout:.0f}s, "
            f"PBKDF locations {pbkdf_breakpoint.GetNumLocations()})"
        )

        listener = debugger.GetListener()
        debugger.SetAsync(True)
        process.Continue()
        threading.Thread(target=click_enter_wechat, daemon=True).start()
        capture_deadline = time.monotonic() + timeout
        event = lldb.SBEvent()
        while time.monotonic() < capture_deadline:
            if not listener.WaitForEvent(1, event):
                continue
            state = lldb.SBProcess.GetStateFromEvent(event)
            if state in (lldb.eStateExited, lldb.eStateCrashed, lldb.eStateDetached):
                raise RuntimeError(f"WeChat ended during key capture (state {state})")
            if state != lldb.eStateStopped:
                continue
            stop_count += 1

            hit_thread = None
            for index in range(process.GetNumThreads()):
                thread = process.GetThreadAtIndex(index)
                if thread.GetStopReason() == lldb.eStopReasonBreakpoint:
                    hit_thread = thread
                    break
            if hit_thread is not None:
                frame = hit_thread.GetFrameAtIndex(0)
                breakpoint_id = hit_thread.GetStopReasonDataAtIndex(0)
                captured_items: dict[str, str] = {}
                if breakpoint_id == pbkdf_breakpoint.GetID():
                    captured = pbkdf_key_from_frame(process, frame, pages_by_salt)
                    if captured is not None:
                        captured_items[captured[0]] = captured[1]
                for salt_hex, key_hex in captured_items.items():
                    if salt_hex not in keys_by_salt:
                        keys_by_salt[salt_hex] = key_hex
                        print(
                            f"Captured {len(entries_by_salt[salt_hex])} "
                            f"database(s); {len(keys_by_salt)} salt(s) verified"
                        )
            process.Continue()
            if len(keys_by_salt) == len(pages_by_salt):
                break
    finally:
        pbkdf_hit_count = pbkdf_breakpoint.GetHitCount()
        if process.IsValid() and process.GetState() not in (
            lldb.eStateExited,
            lldb.eStateDetached,
        ):
            process.Detach()
        lldb.SBDebugger.Destroy(debugger)

    print(
        f"Capture diagnostics: {pbkdf_hit_count} PBKDF hits, "
        f"{stop_count} stopped events"
    )

    result: dict[str, str] = {}
    for relative_path, salt, _ in databases:
        key = keys_by_salt.get(salt.hex())
        if key:
            result[relative_path] = key
    return result


def write_keys(path: Path, keys: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    descriptor = os.open(temporary, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(keys, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    temporary.chmod(0o600)
    temporary.replace(path)
    path.chmod(0o600)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "wechat_keys.json",
    )
    parser.add_argument(
        "--launch",
        action="store_true",
        help="restart WeChat under LLDB and capture database keys as they are opened",
    )
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument(
        "--wechat-executable", type=Path, default=DEFAULT_WECHAT_EXECUTABLE
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    db_storage = find_db_storage(args.root.expanduser())
    databases = collect_databases(db_storage)
    if not databases:
        print("No WeChat databases found.", file=sys.stderr)
        return 1
    print(f"Account storage: {db_storage.parent.name}")
    print(f"Database files: {len(databases)}")
    if args.launch:
        keys = launch_and_capture_keys(
            databases,
            args.wechat_executable.expanduser(),
            args.timeout,
        )
    else:
        keys = scan_running_process(databases)
    if not keys:
        print("No verified keys captured; existing key file was left unchanged.")
        return 1
    write_keys(args.output.expanduser(), keys)
    print(f"Saved {len(keys)} verified database keys to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
