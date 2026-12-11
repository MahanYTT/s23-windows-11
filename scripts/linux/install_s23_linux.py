#!/usr/bin/env python3
"""Native Linux installer & dual-boot helper for Windows 11 ARM64 on Samsung Galaxy S23 (dm1q / SM-S911B).

Designed to run from any Linux distro (CachyOS / Arch, Debian / Ubuntu, Fedora)
without requiring a Windows host PC or VM, and without requiring sgdisk,
partprobe, mkfs.fat, or mkfs.ntfs inside the Android Recovery ramdisk.

Subcommands:
  check-deps      Inspect Linux host dependencies & print distro install command
  backup          Strictly read-only backup of sda25 (boot), sda27 (recovery), and sda GPT
  pull-fw         Pull stock GPU, 5G modem/DSP/audio, and Wi-Fi/BT firmware (strictly -o ro)
  partition       Shrink sda userdata & create esp (512M EFI) + win (Basic Data) in pure Python
  restore-gpt     Restore sda Primary + Backup GPT from a backed-up sda_gpt.bin
  enable-msc      Expose ONLY esp and win over USB Mass Storage in Recovery
  disable-msc     Tear down the USB Mass Storage gadget and restore ADB in Recovery
  deploy-windows  Format/mount USB targets if needed, apply Win11 ARM64 WIM, patch hives/BCD, stage drivers/fw
  flash-boot      Flash Mu-Silicium UEFI boot.img strictly to sda25 (boot)
  restore-android Flash backed-up Android/EvoX boot.img strictly to sda25 (boot)

SAFETY GUARDRAILS:
  - Never writes to sdb or sde (power-on write-protected bootloader LUNs).
  - Never flashes boot images anywhere other than /dev/block/by-name/boot (sda25).
  - Never touches internal host disks (host block targets must be USB-attached & unmounted).
  - Never calls Set-Date on the phone.
"""
import argparse
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
import zlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FORBIDDEN_DISK_RE = re.compile(r"(^|/)(sd[be]\d*|mmcblk\d*)$", re.IGNORECASE)
EXPECTED_GPT_NAMES = {
    24: "modem",
    25: "boot",
    26: "init_boot",
    27: "recovery",
    41: "userdata",
}
DEFAULT_DISK_GUID = "98101B32-BBE2-4BF2-A06E-2BB33D000C2A"
ESP_PART_GUID = "11223344-5566-7788-99AA-BBCCDDEE0042"
WIN_PART_GUID = "11223344-5566-7788-99AA-BBCCDDEE0043"
BCD_BOOTMGR_GUID = "{9dea862c-5cdd-4e70-acc1-f32b344d4795}"

GPT_SECTOR_SIZE = 4096
GPT_PRIMARY_DUMP_SECTORS = 34
GPT_TYPE_EFI_SYSTEM = "C12A7328-F81F-11D2-BA4B-00A0C93EC93B"
GPT_TYPE_MICROSOFT_BASIC = "EBD0A0A2-B9E5-4433-87C0-68B6B72699C7"
PROTECTED_MOUNTPOINTS = {"/", "/boot", "/boot/efi", "/home", "/usr", "/var", "/etc"}

# MPSS DSM carve-out from modem_5g_research/FIRMWARE_GROUND_TRUTH.md (0xD4D00000..0xD7FFFFFF, 51 MiB)
MPSS_DSM_START_PFN = 0xD4D00
MPSS_DSM_END_PFN = 0xD7FFF
MAX_BOOT_PART_BYTES = 96 * 1024 * 1024


class SafetyError(ValueError):
    """Raised when an operation targets a forbidden or unexpected disk/partition."""


def assert_safe_target(target: str, *, allow_dev_names=None) -> None:
    """Block any target referencing sdb, sde, or non-allowlisted raw disks (phone side)."""
    norm = os.path.realpath(target) if os.path.exists(target) else target
    for chk in (target, norm):
        base = os.path.basename(chk.rstrip("/"))
        if FORBIDDEN_DISK_RE.search(base) or base.lower().startswith(("sdb", "sde")):
            raise SafetyError(
                f"REFUSED: target '{target}' resolves to hardware-protected disk/partition ({base})"
            )
    if allow_dev_names is not None:
        base = os.path.basename(norm.rstrip("/"))
        if base not in allow_dev_names and target not in allow_dev_names:
            raise SafetyError(
                f"REFUSED: target '{target}' ({base}) not in allowed set {sorted(allow_dev_names)}"
            )


def _mounted_sources_and_targets():
    mounts = []
    if not os.path.isfile("/proc/mounts"):
        return mounts
    with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2:
                mounts.append((parts[0], parts[1]))
    return mounts


def assert_safe_host_target(target: str) -> None:
    """Verify a Linux host directory or USB-attached block device is safe to write to."""
    norm = os.path.realpath(target) if os.path.exists(target) else target
    if "/dev/block/" in target or "/dev/block/" in norm:
        raise SafetyError(f"REFUSED: '{target}' looks like an Android phone path, not a Linux host target.")

    mounts = _mounted_sources_and_targets()
    if target in PROTECTED_MOUNTPOINTS or norm in PROTECTED_MOUNTPOINTS:
        raise SafetyError(f"REFUSED: '{target}' resolves to protected host mountpoint '{norm}'.")

    if target.startswith("/dev/") or norm.startswith("/dev/"):
        kname = os.path.basename(norm)
        for src, mp in mounts:
            if mp in PROTECTED_MOUNTPOINTS:
                src_real = os.path.realpath(src) if os.path.exists(src) else src
                src_base = os.path.basename(src_real)
                if kname == src_base or src_base.startswith(kname) or kname.startswith(src_base):
                    raise SafetyError(
                        f"REFUSED: host device '{target}' backs protected mountpoint '{mp}' ({src})."
                    )
        sys_block = os.path.join("/sys/class/block", kname)
        if os.path.exists(sys_block):
            bus_path = os.path.realpath(sys_block)
            if not kname.startswith("loop") and "/usb" not in bus_path.lower():
                raise SafetyError(
                    f"REFUSED: host device '{target}' is NOT USB-attached ({bus_path}). "
                    "Only USB Mass Storage devices from the S23 (or loop devices) are allowed."
                )


def parse_gpt(raw: bytes, sector_size: int = GPT_SECTOR_SIZE) -> dict:
    """Parse and CRC-verify a 4 KiB-sector raw Primary GPT dump (LBA 0..N)."""
    if len(raw) < 2 * sector_size:
        raise ValueError(f"GPT dump too small ({len(raw)} bytes; expected >= {2 * sector_size})")
    hdr_off = sector_size
    if raw[hdr_off : hdr_off + 8] != b"EFI PART":
        raise ValueError(
            "Invalid GPT dump (missing 'EFI PART' at LBA 1 — if you have an sgdisk --backup file, "
            "restore it directly with `sgdisk --load-backup=...`)"
        )
    (
        _sig,
        revision,
        hdr_size,
        hdr_crc,
        reserved,
        current_lba,
        backup_lba,
        first_usable_lba,
        last_usable_lba,
        disk_guid_b,
        part_entry_lba,
        num_entries,
        entry_size,
        ent_crc,
    ) = struct.unpack_from("<8sIIIIQQQQ16sQIII", raw, hdr_off)
    if hdr_size < 92 or hdr_size > sector_size:
        raise ValueError(f"Unsupported GPT header size: {hdr_size}")

    hdr_check = bytearray(raw[hdr_off : hdr_off + hdr_size])
    hdr_check[16:20] = b"\x00\x00\x00\x00"
    if (zlib.crc32(hdr_check) & 0xFFFFFFFF) != hdr_crc:
        raise ValueError("Primary GPT header CRC32 mismatch")

    ent_off = part_entry_lba * sector_size
    ent_len = num_entries * entry_size
    if part_entry_lba < 2 or ent_off + ent_len > len(raw):
        raise ValueError(
            f"GPT partition array out of bounds (lba={part_entry_lba}, bytes={ent_len}, dump={len(raw)})"
        )
    raw_entries = raw[ent_off : ent_off + ent_len]
    if (zlib.crc32(raw_entries) & 0xFFFFFFFF) != ent_crc:
        raise ValueError("GPT partition entries CRC32 mismatch")
    if entry_size < 128:
        raise ValueError(f"Unsupported GPT entry size: {entry_size}")

    entries = []
    for idx in range(num_entries):
        off = idx * entry_size
        type_b, uniq_b, first_lba, last_lba, attrs, name_b = struct.unpack_from(
            "<16s16sQQQ72s", raw_entries, off
        )
        if type_b == b"\x00" * 16:
            continue
        entries.append({
            "slot": idx + 1,
            "type_guid": str(uuid.UUID(bytes_le=type_b)).upper(),
            "unique_guid": str(uuid.UUID(bytes_le=uniq_b)).upper(),
            "first_lba": first_lba,
            "last_lba": last_lba,
            "attrs": attrs,
            "name": name_b.decode("utf-16-le", errors="replace").split("\x00", 1)[0],
        })

    return {
        "sector_size": sector_size,
        "revision": revision,
        "header_size": hdr_size,
        "reserved": reserved,
        "current_lba": current_lba,
        "backup_lba": backup_lba,
        "first_usable_lba": first_usable_lba,
        "last_usable_lba": last_usable_lba,
        "disk_guid": str(uuid.UUID(bytes_le=disk_guid_b)).upper(),
        "part_entry_lba": part_entry_lba,
        "num_entries": num_entries,
        "entry_size": entry_size,
        "entries": entries,
        "raw_header": raw[hdr_off : hdr_off + hdr_size],
        "raw_entries": raw_entries,
    }


def build_gpt_images(parsed: dict, raw_entries_bytes: bytes) -> tuple[bytes, bytes, int]:
    """Rebuild Primary (at LBA 1) and Backup (at backup_entries_lba) GPT blobs with valid CRC32s."""
    sector_size = parsed["sector_size"]
    hdr_sz = parsed["header_size"]
    expected_len = parsed["num_entries"] * parsed["entry_size"]
    if len(raw_entries_bytes) != expected_len:
        raise ValueError(f"Entries length {len(raw_entries_bytes)} != expected {expected_len}")

    entries_crc = zlib.crc32(raw_entries_bytes) & 0xFFFFFFFF
    entries_sectors = (len(raw_entries_bytes) + sector_size - 1) // sector_size
    padded_entries = raw_entries_bytes.ljust(entries_sectors * sector_size, b"\x00")

    part_lba = parsed["part_entry_lba"]
    if part_lba < 2 or part_lba + entries_sectors - 1 >= parsed["first_usable_lba"]:
        raise ValueError("Primary GPT partition entries collide with first_usable_lba")

    pri_hdr = bytearray(parsed["raw_header"][:hdr_sz])
    struct.pack_into("<I", pri_hdr, 16, 0)
    struct.pack_into("<Q", pri_hdr, 24, 1)
    struct.pack_into("<Q", pri_hdr, 32, parsed["backup_lba"])
    struct.pack_into("<Q", pri_hdr, 72, part_lba)
    struct.pack_into("<I", pri_hdr, 88, entries_crc)
    struct.pack_into("<I", pri_hdr, 16, zlib.crc32(pri_hdr) & 0xFFFFFFFF)

    gap_bytes = b"\x00" * ((part_lba - 2) * sector_size)
    primary_lba1_blob = bytes(pri_hdr).ljust(sector_size, b"\x00") + gap_bytes + padded_entries

    backup_entries_lba = parsed["backup_lba"] - entries_sectors
    if backup_entries_lba <= parsed["last_usable_lba"]:
        raise ValueError(
            f"Backup GPT entries (LBA {backup_entries_lba}) collide with last_usable_lba ({parsed['last_usable_lba']})"
        )

    bak_hdr = bytearray(parsed["raw_header"][:hdr_sz])
    struct.pack_into("<I", bak_hdr, 16, 0)
    struct.pack_into("<Q", bak_hdr, 24, parsed["backup_lba"])
    struct.pack_into("<Q", bak_hdr, 32, 1)
    struct.pack_into("<Q", bak_hdr, 72, backup_entries_lba)
    struct.pack_into("<I", bak_hdr, 88, entries_crc)
    struct.pack_into("<I", bak_hdr, 16, zlib.crc32(bak_hdr) & 0xFFFFFFFF)

    backup_blob = padded_entries + bytes(bak_hdr).ljust(sector_size, b"\x00")
    return primary_lba1_blob, backup_blob, backup_entries_lba


def _encode_gpt_entry(
    type_guid: str, unique_guid: str, first_lba: int, last_lba: int, attrs: int, name: str, entry_size: int
) -> bytes:
    buf = bytearray(entry_size)
    name_utf16 = name.encode("utf-16-le")[:72].ljust(72, b"\x00")
    struct.pack_into(
        "<16s16sQQQ72s",
        buf,
        0,
        uuid.UUID(type_guid).bytes_le,
        uuid.UUID(unique_guid).bytes_le,
        first_lba,
        last_lba,
        attrs,
        name_utf16,
    )
    return bytes(buf)


def repartition_gpt_for_windows(
    raw_primary: bytes,
    win_size_gb: int,
    esp_size_mb: int = 512,
    disk_bytes: int | None = None,
) -> tuple[bytes, bytes, int, dict]:
    """Shrink userdata and append esp + win in pure Python without sgdisk."""
    parsed = parse_gpt(raw_primary)
    sector_size = parsed["sector_size"]
    if disk_bytes is not None:
        if disk_bytes % sector_size != 0:
            raise ValueError(f"Disk size {disk_bytes} is not a multiple of {sector_size}")
        expected_bak = (disk_bytes // sector_size) - 1
        if parsed["backup_lba"] != expected_bak:
            raise RuntimeError(
                f"GPT backup_lba {parsed['backup_lba']} != disk sectors - 1 ({expected_bak})"
            )

    entries = parsed["entries"]
    if not entries:
        raise RuntimeError("GPT contains no partitions")

    by_name = {e["name"].lower(): e for e in entries}
    for dup in ("esp", "win"):
        if dup in by_name:
            raise RuntimeError(
                f"Partition '{by_name[dup]['name']}' (sda{by_name[dup]['slot']}) already exists; "
                "remove or reuse existing Windows partitions instead."
            )

    if "userdata" not in by_name:
        raise RuntimeError("Unexpected sda GPT layout (missing 'userdata'). Aborting safely.")

    ud = by_name["userdata"]
    tail_entry = max(entries, key=lambda e: e["last_lba"])
    if tail_entry["slot"] != ud["slot"]:
        raise RuntimeError(
            f"Refusing to shrink userdata (sda{ud['slot']}) because partition "
            f"'{tail_entry['name']}' (sda{tail_entry['slot']}) sits at a higher LBA."
        )

    esp_sectors = (esp_size_mb * 1024 * 1024) // sector_size
    win_sectors = (win_size_gb * 1024 * 1024 * 1024) // sector_size
    new_ud_end = ud["last_lba"] - esp_sectors - win_sectors
    remaining_ud_bytes = (new_ud_end - ud["first_lba"] + 1) * sector_size
    if remaining_ud_bytes < 4 * 1024 * 1024 * 1024:
        raise ValueError(f"--win-size-gb {win_size_gb} leaves < 4 GiB for Android userdata.")

    esp_start = new_ud_end + 1
    esp_end = esp_start + esp_sectors - 1
    win_start = esp_end + 1
    win_end = ud["last_lba"]

    used_slots = {e["slot"] for e in entries}
    max_slot = max(used_slots)
    tail_free = [s for s in range(max_slot + 1, parsed["num_entries"] + 1) if s not in used_slots]
    if len(tail_free) < 2:
        all_free = [s for s in range(1, parsed["num_entries"] + 1) if s not in used_slots]
        tail_free = all_free
    if len(tail_free) < 2:
        raise RuntimeError(
            f"GPT only has {parsed['num_entries']} slots and fewer than 2 free entries for esp + win."
        )
    esp_slot, win_slot = tail_free[0], tail_free[1]

    ent_sz = parsed["entry_size"]
    raw_entries = bytearray(parsed["raw_entries"])
    struct.pack_into("<Q", raw_entries, (ud["slot"] - 1) * ent_sz + 40, new_ud_end)
    raw_entries[(esp_slot - 1) * ent_sz : esp_slot * ent_sz] = _encode_gpt_entry(
        GPT_TYPE_EFI_SYSTEM, ESP_PART_GUID, esp_start, esp_end, 0, "esp", ent_sz
    )
    raw_entries[(win_slot - 1) * ent_sz : win_slot * ent_sz] = _encode_gpt_entry(
        GPT_TYPE_MICROSOFT_BASIC, WIN_PART_GUID, win_start, win_end, 0, "win", ent_sz
    )

    primary_lba1, backup_blob, backup_entries_lba = build_gpt_images(parsed, bytes(raw_entries))
    info = {
        "disk_guid": parsed["disk_guid"],
        "userdata_slot": ud["slot"],
        "userdata_first_lba": ud["first_lba"],
        "userdata_last_lba": new_ud_end,
        "userdata_mb": round(remaining_ud_bytes / (1024 * 1024), 1),
        "esp_slot": esp_slot,
        "esp_first_lba": esp_start,
        "esp_last_lba": esp_end,
        "esp_mb": round((esp_sectors * sector_size) / (1024 * 1024), 1),
        "win_slot": win_slot,
        "win_first_lba": win_start,
        "win_last_lba": win_end,
        "win_mb": round((win_sectors * sector_size) / (1024 * 1024), 1),
    }
    return primary_lba1, backup_blob, backup_entries_lba, info


def prepare_restore_gpt(raw_backup: bytes, live_primary: bytes) -> tuple[bytes, bytes, int, dict]:
    """Validate backed-up Primary GPT against live sda DiskGUID/size and build Primary+Backup restore blobs."""
    bak = parse_gpt(raw_backup)
    live = parse_gpt(live_primary)
    if bak["disk_guid"] != live["disk_guid"]:
        raise ValueError(
            f"Backup DiskGUID {bak['disk_guid']} != connected phone DiskGUID {live['disk_guid']} — refusing."
        )
    if bak["backup_lba"] != live["backup_lba"]:
        raise ValueError(
            f"Backup total size LBA ({bak['backup_lba']}) != phone LBA ({live['backup_lba']}) — refusing."
        )
    primary_lba1, backup_blob, backup_entries_lba = build_gpt_images(bak, bak["raw_entries"])
    return primary_lba1, backup_blob, backup_entries_lba, bak


def validate_android_boot_image(img_path: str, max_bytes: int = MAX_BOOT_PART_BYTES) -> int:
    """Verify ANDROID! header and size <= sda25 (96 MiB). Returns byte size."""
    if not os.path.isfile(img_path):
        raise FileNotFoundError(f"Boot image not found: {img_path}")
    size = os.path.getsize(img_path)
    if size < 4096 or size > max_bytes:
        raise ValueError(f"Boot image size {size} bytes out of range (4096..{max_bytes})")
    with open(img_path, "rb") as f:
        magic = f.read(8)
    if magic != b"ANDROID!":
        raise ValueError(f"Invalid boot image magic {magic!r} (expected b'ANDROID!')")
    return size


def make_gpt_bcd_locator(part_guid_str: str, disk_guid_str: str) -> bytes:
    """Build the 88-byte Windows BCD GPT partition device locator binary blob."""
    part_le = uuid.UUID(part_guid_str).bytes_le
    disk_le = uuid.UUID(disk_guid_str).bytes_le
    b = bytearray(88)
    b[16:20] = b"\x06\x00\x00\x00"  # Partition device
    b[24:28] = b"\x48\x00\x00\x00"  # 72-byte inner descriptor
    b[32:48] = part_le
    b[48:56] = b"\x00" * 8          # GPT partition style = 0
    b[56:72] = disk_le
    return bytes(b)


def encode_badmemorylist_pfns(
    start_pfn: int = MPSS_DSM_START_PFN, end_pfn: int = MPSS_DSM_END_PFN
) -> bytes:
    """Encode BCD badmemorylist (element 1700000a) as packed little-endian uint64 PFNs."""
    if end_pfn < start_pfn:
        raise ValueError("end_pfn must be >= start_pfn")
    count = end_pfn - start_pfn + 1
    buf = bytearray(count * 8)
    for i in range(count):
        struct.pack_into("<Q", buf, i * 8, start_pfn + i)
    return bytes(buf)


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            blk = f.read(1048576)
            if not blk:
                break
            h.update(blk)
    return h.hexdigest()


def run_adb(args, timeout=180, check=True):
    r = subprocess.run(["adb", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed ({r.returncode}): {r.stderr or r.stdout}")
    return r


def adb_shell(cmd: str, timeout=120, check=True) -> str:
    r = run_adb(["shell", cmd], timeout=timeout, check=check)
    return (r.stdout + "\n" + r.stderr).strip()


def ensure_recovery_ready() -> None:
    r = run_adb(["devices"], timeout=15)
    lines = [ln.strip() for ln in r.stdout.splitlines()[1:] if ln.strip() and not ln.startswith("*")]
    rec = [ln for ln in lines if "\trecovery" in ln or "\tsideload" in ln]
    if not rec:
        raise RuntimeError(
            "No S23 detected in Recovery (`adb devices` output:\n"
            f"{r.stdout.strip() or '(none)'}\nBoot into Lineage / AOSP Recovery with USB connected and retry)."
        )


def read_phone_sda_gpt() -> tuple[bytes, int, int]:
    """Pull sda sectors 0..33 cleanly from Recovery using only blockdev + dd."""
    ensure_recovery_ready()
    sector_size = int(adb_shell("blockdev --getss /dev/block/sda").strip().splitlines()[-1])
    if sector_size != GPT_SECTOR_SIZE:
        raise RuntimeError(f"Unexpected /dev/block/sda sector size: {sector_size} (expected {GPT_SECTOR_SIZE})")
    disk_bytes = int(adb_shell("blockdev --getsize64 /dev/block/sda").strip().splitlines()[-1])
    remote = "/tmp/s23_gpt_pri.bin"
    with tempfile.TemporaryDirectory(prefix="s23_gpt_") as tmpd:
        local = os.path.join(tmpd, "gpt.bin")
        adb_shell(f"dd if=/dev/block/sda of={remote} bs={sector_size} count={GPT_PRIMARY_DUMP_SECTORS}")
        run_adb(["pull", remote, local])
        adb_shell(f"rm -f {remote}", check=False)
        with open(local, "rb") as f:
            raw = f.read()
    return raw, sector_size, disk_bytes


def write_and_verify_phone_sda_gpt(primary_lba1: bytes, backup_blob: bytes, backup_entries_lba: int) -> None:
    """Write Primary (LBA 1+) and Backup GPT blobs to /dev/block/sda via dd and SHA256-verify readback."""
    pri_sha = hashlib.sha256(primary_lba1).hexdigest()
    bak_sha = hashlib.sha256(backup_blob).hexdigest()
    pri_secs = len(primary_lba1) // GPT_SECTOR_SIZE
    bak_secs = len(backup_blob) // GPT_SECTOR_SIZE

    with tempfile.TemporaryDirectory(prefix="s23_gpt_wr_") as tmpd:
        p_loc = os.path.join(tmpd, "p.bin")
        b_loc = os.path.join(tmpd, "b.bin")
        with open(p_loc, "wb") as f:
            f.write(primary_lba1)
        with open(b_loc, "wb") as f:
            f.write(backup_blob)
        p_rem = "/tmp/s23_gpt_p.bin"
        b_rem = "/tmp/s23_gpt_b.bin"
        run_adb(["push", p_loc, p_rem])
        run_adb(["push", b_loc, b_rem])

    try:
        adb_shell(
            f"umount /data /sdcard 2>/dev/null || true; "
            f"dd if={p_rem} of=/dev/block/sda bs={GPT_SECTOR_SIZE} seek=1 && "
            f"dd if={b_rem} of=/dev/block/sda bs={GPT_SECTOR_SIZE} seek={backup_entries_lba} && "
            "sync"
        )
        got_pri = adb_shell(
            f"dd if=/dev/block/sda bs={GPT_SECTOR_SIZE} skip=1 count={pri_secs} 2>/dev/null | sha256sum"
        ).split()[0].lower()
        got_bak = adb_shell(
            f"dd if=/dev/block/sda bs={GPT_SECTOR_SIZE} skip={backup_entries_lba} count={bak_secs} 2>/dev/null | sha256sum"
        ).split()[0].lower()
        if got_pri != pri_sha or got_bak != bak_sha:
            raise RuntimeError(
                f"GPT read-back verification failed! pri={got_pri}/{pri_sha} bak={got_bak}/{bak_sha}"
            )
        adb_shell("blockdev --rereadpt /dev/block/sda 2>/dev/null || true", check=False)
    finally:
        adb_shell(f"rm -f {p_rem} {b_rem}", check=False)


def patch_system_sanpolicy(system_hive_path: str, value: int = 4) -> None:
    """Set ControlSet001\\Services\\partmgr\\Parameters\\SanPolicy = REG_DWORD(4) via hivex."""
    import hivex  # type: ignore

    h = hivex.Hivex(system_hive_path, write=True)
    node = h.root()
    for part in ("ControlSet001", "Services", "partmgr", "Parameters"):
        nxt = h.node_get_child(node, part)
        if nxt is None:
            nxt = h.node_add_child(node, part)
        node = nxt
    h.node_set_value(node, {
        "key": "SanPolicy",
        "t": 4,  # REG_DWORD
        "value": struct.pack("<I", value),
    })
    h.commit(system_hive_path)


def _hivex_read_value(h, node, key: str):
    """Return (type_int, raw_bytes) from a hivex node value, handling python-hivex value handles."""
    vh = h.node_get_value(node, key)
    return h.value_value(vh)


def patch_bcd_hive(
    bcd_path: str,
    disk_guid_str: str,
    esp_guid_str: str = ESP_PART_GUID,
    win_guid_str: str = WIN_PART_GUID,
    reserve_mpss_dsm: bool = True,
) -> dict:
    """Update BCD object locators (ESP/Win), default loader, and boot policy flags via python-hivex."""
    import hivex  # type: ignore

    esp_blob = make_gpt_bcd_locator(esp_guid_str, disk_guid_str)
    win_blob = make_gpt_bcd_locator(win_guid_str, disk_guid_str)
    dsm_blob = encode_badmemorylist_pfns() if reserve_mpss_dsm else None

    h = hivex.Hivex(bcd_path, write=True)
    objs = h.node_get_child(h.root(), "Objects")
    if objs is None:
        raise RuntimeError(f"Invalid BCD hive (missing Objects): {bcd_path}")

    stats = {"bootmgr": 0, "loaders": 0, "default_loader": None}
    obj_children = list(h.node_children(objs))
    all_guids = {h.node_name(o).lower() for o in obj_children}

    def set_bin_elem(elems_node, elem_id: str, data: bytes):
        el = h.node_get_child(elems_node, elem_id)
        if el is None:
            el = h.node_add_child(elems_node, elem_id)
        h.node_set_value(el, {"key": "Element", "t": 3, "value": data})

    def set_sz_elem(elems_node, elem_id: str, text: str):
        el = h.node_get_child(elems_node, elem_id)
        if el is None:
            el = h.node_add_child(elems_node, elem_id)
        h.node_set_value(el, {"key": "Element", "t": 1, "value": (text + "\x00").encode("utf-16-le")})

    def set_multisz_elem(elems_node, elem_id: str, items: list[str]):
        el = h.node_get_child(elems_node, elem_id)
        if el is None:
            el = h.node_add_child(elems_node, elem_id)
        raw = ("\x00".join(items) + "\x00\x00").encode("utf-16-le")
        h.node_set_value(el, {"key": "Element", "t": 7, "value": raw})

    def read_elem_str(elems_node, elem_id: str) -> str:
        n = h.node_get_child(elems_node, elem_id)
        if n is None:
            return ""
        try:
            _, raw_v = _hivex_read_value(h, n, "Element")
            return raw_v.decode("utf-16-le", errors="ignore").rstrip("\x00")
        except Exception:
            return ""

    def read_elem_multisz(elems_node, elem_id: str) -> list[str]:
        n = h.node_get_child(elems_node, elem_id)
        if n is None:
            return []
        try:
            _, raw_v = _hivex_read_value(h, n, "Element")
            return [s for s in raw_v.decode("utf-16-le", errors="ignore").split("\x00") if s]
        except Exception:
            return []

    bootmgr_elems = None
    primary_loader_guid = None

    for obj in obj_children:
        guid = h.node_name(obj).lower()
        elems = h.node_get_child(obj, "Elements")
        if elems is None:
            continue

        obj_type = None
        desc_meta = h.node_get_child(obj, "Description")
        if desc_meta is not None:
            try:
                _, raw_t = _hivex_read_value(h, desc_meta, "Type")
                if len(raw_t) >= 4:
                    obj_type = struct.unpack_from("<I", raw_t, 0)[0]
            except Exception:
                pass

        is_bootmgr = (guid == BCD_BOOTMGR_GUID)
        has_sysroot = h.node_get_child(elems, "22000002") is not None
        has_wim_path = h.node_get_child(elems, "42000003") is not None
        desc = read_elem_str(elems, "12000004")
        is_recovery = "recovery" in desc.lower()

        if is_bootmgr:
            bootmgr_elems = elems
            set_bin_elem(elems, "11000001", esp_blob)
            if not read_elem_str(elems, "12000002"):
                set_sz_elem(elems, "12000002", r"\EFI\Microsoft\Boot\bootmgfw.efi")
            if dsm_blob is not None:
                set_bin_elem(elems, "1600000b", b"\x00")
                set_bin_elem(elems, "1700000a", dsm_blob)
            stats["bootmgr"] += 1
        elif (obj_type in (None, 0x10200003)) and has_sysroot and not has_wim_path and not is_recovery:
            set_bin_elem(elems, "11000001", win_blob)
            set_bin_elem(elems, "21000001", win_blob)
            if not read_elem_str(elems, "12000002"):
                set_sz_elem(elems, "12000002", r"\windows\system32\winload.efi")
            if not desc:
                set_sz_elem(elems, "12000004", "Windows 11")
            set_bin_elem(elems, "16000049", b"\x01")                  # testsigning Yes
            set_bin_elem(elems, "250000e0", struct.pack("<Q", 1))     # IgnoreAllFailures
            if dsm_blob is not None:
                set_bin_elem(elems, "1600000b", b"\x00")              # badmemoryaccess No
                set_bin_elem(elems, "1700000a", dsm_blob)
            if primary_loader_guid is None:
                primary_loader_guid = guid
            stats["loaders"] += 1
        elif obj_type == 0x10200004:
            # Windows Resume Application
            set_bin_elem(elems, "11000001", win_blob)
            if not read_elem_str(elems, "12000002"):
                set_sz_elem(elems, "12000002", r"\windows\system32\winresume.efi")

    if bootmgr_elems is not None and primary_loader_guid is not None:
        cur_default = read_elem_str(bootmgr_elems, "23000003").lower()
        if not cur_default or cur_default not in all_guids:
            set_sz_elem(bootmgr_elems, "23000003", primary_loader_guid)
        cur_order = [g.lower() for g in read_elem_multisz(bootmgr_elems, "24000001")]
        if not any(g in all_guids for g in cur_order):
            set_multisz_elem(bootmgr_elems, "24000001", [primary_loader_guid])
        stats["default_loader"] = primary_loader_guid

    h.commit(bcd_path)
    return stats


def _detect_pkg_mgr():
    for pm, line in (
        ("pacman", "sudo pacman -S --needed android-tools wimlib ntfs-3g dosfstools gptfdisk python-hivex libusb p7zip clang lld llvm acpica openssl"),
        ("apt-get", "sudo apt-get install -y android-tools-adb wimtools ntfs-3g dosfstools gdisk python3-hivex libusb-1.0-0 p7zip-full clang-18 lld-18 llvm-18 acpica-tools osslsigncode openssl"),
        ("dnf", "sudo dnf install -y android-tools wimlib-utils ntfs-3g dosfstools gdisk python3-hivex libusb1 p7zip-plugins clang lld llvm acpica-tools osslsigncode openssl"),
    ):
        if shutil.which(pm):
            return pm, line
    return "unknown", "Install: adb, wimlib-imagex, ntfs-3g, mkfs.fat, mkfs.ntfs, sgdisk, python-hivex, libusb-1.0, 7z/bsdtar, clang, lld-link, iasl, osslsigncode"


def cmd_check_deps(_args) -> int:
    pm, cmd_hint = _detect_pkg_mgr()
    print(f"Detected package manager: {pm}")
    checks = [
        ("adb", "Android Debug Bridge (Recovery/firmware pull)", ["adb"]),
        ("wimlib-imagex", "Apply Windows 11 ARM64 install.wim on Linux", ["wimlib-imagex"]),
        ("ntfs-3g / mount.ntfs", "Mount NTFS Windows partition RW", ["ntfs-3g", "mount.ntfs-3g"]),
        ("mkfs.fat", "Format FAT32 ESP", ["mkfs.fat", "mkfs.vfat"]),
        ("mkfs.ntfs", "Format NTFS Windows partition", ["mkfs.ntfs"]),
        ("sgdisk", "Optional GPT inspection/verification", ["sgdisk"]),
        ("7z / bsdtar", "Extract Windows 11 ARM64 ISO", ["7z", "bsdtar", "xorriso"]),
        ("clang", "Build Clang ARM64 drivers", ["clang-18", "clang"]),
        ("lld-link", "Link ARM64 .sys binaries", ["lld-link", "lld-link-18"]),
        ("llvm-dlltool", "Generate ARM64 import libs", ["llvm-dlltool", "llvm-dlltool-18"]),
        ("iasl", "Compile ACPI SSDTs", ["iasl"]),
        ("osslsigncode", "Authenticode sign .sys on Linux (optional)", ["osslsigncode"]),
        ("openssl", "Create CN=S23TouchTest2020 test cert", ["openssl"]),
    ]
    missing_req = []
    for label, purpose, bins in checks:
        hit = next((shutil.which(b) for b in bins if shutil.which(b)), None)
        print(f"  {label:<22} : {hit or 'MISSING':<34} ({purpose})")
        if not hit and "osslsigncode" not in label:
            missing_req.append(label)

    try:
        import hivex  # noqa: F401
        print(f"  {'python-hivex':<22} : {'OK':<34} (Offline SYSTEM/BCD hive edits)")
    except ImportError:
        print(f"  {'python-hivex':<22} : {'MISSING':<34} (Offline SYSTEM/BCD hive edits)")
        missing_req.append("python-hivex")

    has_libusb = bool(ctypes_find_libusb())
    print(f"  {'libusb-1.0':<22} : {'OK' if has_libusb else 'MISSING':<34} (Linux USB transport for s23link.py)")
    print("\nInstall command for this system:\n  " + cmd_hint)
    return 1 if missing_req else 0


def ctypes_find_libusb():
    import ctypes.util
    return ctypes.util.find_library("usb-1.0")


def cmd_backup(args) -> int:
    ensure_recovery_ready()
    os.makedirs(args.out, exist_ok=True)
    items = (
        ("/dev/block/by-name/boot", "boot_android.img"),
        ("/dev/block/by-name/recovery", "recovery.img"),
    )
    for dev, fname in items:
        tmp_r = f"/tmp/{fname}"
        out_l = os.path.join(args.out, fname)
        print(f"Dumping {dev} -> {out_l} ...")
        adb_shell(f"dd if={dev} of={tmp_r} bs=1048576 && sync")
        run_adb(["pull", tmp_r, out_l])
        adb_shell(f"rm -f {tmp_r}")
        print(f"  sha256={sha256_file(out_l)} ({os.path.getsize(out_l)} bytes)")

    raw_gpt, _ss, _db = read_phone_sda_gpt()
    parsed = parse_gpt(raw_gpt)
    gpt_l = os.path.join(args.out, "sda_gpt.bin")
    with open(gpt_l, "wb") as f:
        f.write(raw_gpt)
    print(
        f"Saved raw sda GPT -> {gpt_l} (sha256={sha256_file(gpt_l)}, "
        f"DiskGUID={parsed['disk_guid']}, partitions={len(parsed['entries'])})"
    )
    return 0


def parse_vendor_offset_from_super_header(raw: bytes) -> int | None:
    """Parse 0PLA LpMetadataHeader from the first 64 KB of super to locate vendor byte offset."""
    idx = raw.find(b"0PLA")
    if idx < 0 or idx + 104 > len(raw):
        return None
    hdr_sz = struct.unpack_from("<I", raw, idx + 8)[0]
    part_off, part_cnt, part_esz = struct.unpack_from("<3I", raw, idx + 80)
    ext_off, ext_cnt, ext_esz = struct.unpack_from("<3I", raw, idx + 92)
    tbl_base = idx + hdr_sz
    extents = []
    for i in range(ext_cnt):
        e_off = tbl_base + ext_off + i * ext_esz
        if e_off + 24 > len(raw):
            break
        extents.append(struct.unpack_from("<QIQI", raw, e_off))
    for i in range(part_cnt):
        p_off = tbl_base + part_off + i * part_esz
        if p_off + 52 > len(raw):
            break
        name = raw[p_off : p_off + 36].split(b"\x00", 1)[0].decode("ascii", errors="ignore")
        _attrs, first_ext, num_ext, _grp = struct.unpack_from("<4I", raw, p_off + 36)
        if name in ("vendor", "vendor_a", "vendor_b") and num_ext > 0 and first_ext < len(extents):
            _ns, target_type, target_data, _ts = extents[first_ext]
            if target_type == 0:
                return int(target_data) * 512
    return None


def parse_vendor_offset_from_super() -> int | None:
    """Dump the first 64 KB of /dev/block/by-name/super over ADB and return the vendor byte offset."""
    adb_shell("dd if=/dev/block/by-name/super of=/tmp/super_hdr.bin bs=4096 count=16 2>/dev/null", check=False)
    with tempfile.TemporaryDirectory(prefix="s23_super_") as tmpd:
        local_hdr = os.path.join(tmpd, "super_hdr.bin")
        r = run_adb(["pull", "/tmp/super_hdr.bin", local_hdr], timeout=30, check=False)
        if r.returncode != 0 or not os.path.isfile(local_hdr):
            return None
        with open(local_hdr, "rb") as f:
            raw = f.read()
    return parse_vendor_offset_from_super_header(raw)


def build_vendor_ro_mount_script(offset: int | None) -> str:
    """Build shell command to mount logical vendor partition read-only at /tmp/v_ro.

    Tries super loop-offset mount first (when offset is available), then falls back
    to lptools_new / /dev/block/mapper/vendor*, and finally bind-mounts /vendor if
    recovery already mounted it.
    """
    loop_block = ""
    if offset is not None:
        loop_block = f"""
  setenforce 0 2>/dev/null || true
  chcon u:object_r:block_device:s0 /dev/block/sda30 2>/dev/null || true
  losetup -d /dev/block/loop7 2>/dev/null || true
  if losetup -r -o {int(offset)} /dev/block/loop7 /dev/block/by-name/super 2>/dev/null; then
    mount -t erofs -o ro /dev/block/loop7 /tmp/v_ro 2>/dev/null || mount -o ro /dev/block/loop7 /tmp/v_ro 2>/dev/null || true
  fi
""".rstrip()
    return f"""
mkdir -p /tmp/v_ro
if ! grep -q ' /tmp/v_ro ' /proc/mounts; then{loop_block}
fi
if ! grep -q ' /tmp/v_ro ' /proc/mounts; then
  lptools_new --super /dev/block/by-name/super --slot 0 --suffix _a --map 2>/dev/null || \\
    lptools_new --super /dev/block/by-name/super --slot 1 --suffix _b --map 2>/dev/null || true
  for d in /dev/block/mapper/vendor_a /dev/block/mapper/vendor_b /dev/block/mapper/vendor; do
    if [ -b "$d" ]; then
      mount -t erofs -o ro "$d" /tmp/v_ro 2>/dev/null || mount -o ro "$d" /tmp/v_ro 2>/dev/null
      grep -q ' /tmp/v_ro ' /proc/mounts && break
    fi
  done
fi
if ! grep -q ' /tmp/v_ro ' /proc/mounts && grep -q ' /vendor ' /proc/mounts; then
  mount --bind /vendor /tmp/v_ro 2>/dev/null || true
fi
grep -q ' /tmp/v_ro ' /proc/mounts && echo "VENDOR_RO_OK"
""".strip()


def cmd_pull_fw(_args) -> int:
    ensure_recovery_ready()
    gpu_script = os.path.join(REPO_ROOT, "gpu_research", "s23_gpu_bringup", "fw", "pull_s23_gpu_fw.py")
    modem_script = os.path.join(REPO_ROOT, "modem_5g_research", "pull_s23_5g_and_subsys_fw.py")
    subprocess.check_call([sys.executable, gpu_script])
    subprocess.check_call([sys.executable, modem_script])

    wifi_out = os.path.join(REPO_ROOT, "wifi_research", "s23_vendor_wifi_fw")
    wifi_qca_out = os.path.join(wifi_out, "qca6490")
    os.makedirs(wifi_out, exist_ok=True)
    os.makedirs(wifi_qca_out, exist_ok=True)

    offset = parse_vendor_offset_from_super()
    mount_cmd = build_vendor_ro_mount_script(offset)
    try:
        mnt_out = adb_shell(mount_cmd, check=False)
        if "VENDOR_RO_OK" not in mnt_out:
            raise RuntimeError(f"Failed mounting vendor partition read-only at /tmp/v_ro:\n{mnt_out}")

        list_cmd = (
            "find /tmp/v_ro \\( "
            "-iname '*bdwlan*' -o -iname '*wlanfw*' -o -iname '*amss*' -o -iname '*m3.bin*' "
            "-o -iname '*Data.msc*' -o -iname 'msnv*' -o -iname 'crnv*' -o -iname '*regdb*' "
            "-o -iname 'hpbtfw*' -o -iname 'hpnv*' "
            "\\) 2>/dev/null | sort -u"
        )
        found = adb_shell(list_cmd, check=False).splitlines()
        pulled = 0
        for rpath in found:
            rpath = rpath.strip()
            if not rpath.startswith("/tmp/v_ro/"):
                continue
            base = os.path.basename(rpath)
            dst = os.path.join(wifi_out, base)
            if run_adb(["pull", rpath, dst], check=False).returncode == 0 and os.path.isfile(dst):
                pulled += 1
                if "/qca6490/" in rpath:
                    shutil.copy2(dst, os.path.join(wifi_qca_out, base))
    finally:
        adb_shell(
            "umount /tmp/v_ro 2>/dev/null || true; "
            "losetup -d /dev/block/loop7 2>/dev/null || true; "
            "rm -f /tmp/super_hdr.bin",
            check=False,
        )

    print(f"Pulled {pulled} Wi-Fi/BT firmware files into {wifi_out}")
    return 0


def cmd_partition(args) -> int:
    if not args.confirm_repartition:
        raise SafetyError(
            "Re-running with --confirm-repartition is required (destructive change to sda userdata)."
        )
    raw_gpt, _ss, disk_bytes = read_phone_sda_gpt()

    # Always preserve a safety backup before touching the GPT
    bkp_dir = os.path.join(os.getcwd(), "backups")
    pre_bkp = os.path.join(bkp_dir, "sda_gpt.bin")
    if os.path.isfile(pre_bkp):
        pre_bkp = os.path.join(bkp_dir, "sda_gpt_pre_partition.bin")
    if not os.path.exists(pre_bkp):
        os.makedirs(bkp_dir, exist_ok=True)
        with open(pre_bkp, "wb") as f:
            f.write(raw_gpt)
        print(f"Saved pre-partition sda GPT backup -> {pre_bkp}")

    primary_lba1, backup_blob, backup_entries_lba, info = repartition_gpt_for_windows(
        raw_gpt, win_size_gb=args.win_size_gb, disk_bytes=disk_bytes
    )
    print(
        f"Applying sda GPT layout (DiskGUID={info['disk_guid']}):\n"
        f"  sda{info['userdata_slot']} userdata : {info['userdata_mb']:.1f} MiB "
        f"(LBA {info['userdata_first_lba']}..{info['userdata_last_lba']})\n"
        f"  sda{info['esp_slot']} esp      : {info['esp_mb']:.1f} MiB "
        f"(LBA {info['esp_first_lba']}..{info['esp_last_lba']}, GUID {ESP_PART_GUID})\n"
        f"  sda{info['win_slot']} win      : {info['win_mb']:.1f} MiB "
        f"(LBA {info['win_first_lba']}..{info['win_last_lba']}, GUID {WIN_PART_GUID})"
    )
    write_and_verify_phone_sda_gpt(primary_lba1, backup_blob, backup_entries_lba)

    esp_dev = f"/dev/block/sda{info['esp_slot']}"
    win_dev = f"/dev/block/sda{info['win_slot']}"
    dev_vis = adb_shell(f"[ -b {esp_dev} ] && [ -b {win_dev} ] && echo yes || echo no", check=False).strip()
    if dev_vis == "yes":
        has_mkfs = adb_shell(
            "command -v mkfs.fat >/dev/null 2>&1 && command -v mkfs.ntfs >/dev/null 2>&1 && echo yes || echo no",
            check=False,
        ).strip()
        if has_mkfs == "yes":
            adb_shell(f"mkfs.fat -F 32 -n ESP {esp_dev} && mkfs.ntfs -f -L WIN {win_dev}")
            print(f"Formatted {esp_dev} (FAT32 ESP) and {win_dev} (NTFS WIN) inside Recovery.")
        else:
            print(
                f"Recovery does not include mkfs.fat/mkfs.ntfs — no problem, "
                f"`deploy-windows` will format both on your Linux PC over USB Mass Storage."
            )
    else:
        print(
            f"NOTE: {esp_dev}/{win_dev} didn't reload dynamically (Recovery still holds sda). "
            f"Run `adb reboot recovery` first before running `enable-msc`!"
        )
    print(
        "\nIMPORTANT for encrypted /data: in Recovery tap Factory Reset -> Format Data once "
        "(formats only the resized userdata + metadata; leaves esp & win intact)."
    )
    return 0


def cmd_restore_gpt(args) -> int:
    if not args.confirm_restore_gpt:
        raise SafetyError("Re-running with --confirm-restore-gpt is required (overwrites sda GPT table).")
    if not os.path.isfile(args.gpt):
        raise FileNotFoundError(f"GPT backup file not found: {args.gpt}")
    with open(args.gpt, "rb") as f:
        raw_bak = f.read()
    live_raw, _ss, _db = read_phone_sda_gpt()
    primary_lba1, backup_blob, backup_entries_lba, bak = prepare_restore_gpt(raw_bak, live_raw)
    print(f"Restoring sda GPT (DiskGUID={bak['disk_guid']}, {len(bak['entries'])} partitions) ...")
    write_and_verify_phone_sda_gpt(primary_lba1, backup_blob, backup_entries_lba)
    print(
        "Restored & verified Primary + Backup sda GPT! "
        "Now run `adb reboot recovery` and Format Data in Recovery if you are reverting Android userdata to full size."
    )
    return 0


def _resolve_phone_esp_win_devs() -> tuple[str, str, dict]:
    raw_gpt, _ss, _db = read_phone_sda_gpt()
    parsed = parse_gpt(raw_gpt)
    by_name = {e["name"].lower(): e for e in parsed["entries"]}
    if "esp" not in by_name or "win" not in by_name:
        raise RuntimeError("Missing 'esp' or 'win' partition on phone sda GPT — run `partition` first.")
    esp_e, win_e = by_name["esp"], by_name["win"]
    esp_cands = f"/dev/block/by-name/esp /dev/block/sda{esp_e['slot']}"
    win_cands = f"/dev/block/by-name/win /dev/block/sda{win_e['slot']}"
    resolved = adb_shell(
        f"E=''; W=''; "
        f"for p in {esp_cands}; do [ -b \"$p\" ] && E=\"$p\" && break; done; "
        f"for p in {win_cands}; do [ -b \"$p\" ] && W=\"$p\" && break; done; "
        f"echo \"E=$E\"; echo \"W=$W\""
    )
    e_path = w_path = ""
    for ln in resolved.splitlines():
        if ln.startswith("E="):
            e_path = ln[2:].strip()
        elif ln.startswith("W="):
            w_path = ln[2:].strip()
    if not e_path or not w_path:
        raise RuntimeError(
            f"esp/win block nodes (/dev/block/sda{esp_e['slot']}, /dev/block/sda{win_e['slot']}) "
            "are not visible to the recovery kernel yet. Run `adb reboot recovery` and retry `enable-msc`."
        )
    sec_sz = parsed["sector_size"]
    meta = {
        "disk_guid": parsed["disk_guid"],
        "esp_mb": ((esp_e["last_lba"] - esp_e["first_lba"] + 1) * sec_sz) // (1024 * 1024),
        "win_gb": ((win_e["last_lba"] - win_e["first_lba"] + 1) * sec_sz) / (1024 ** 3),
    }
    return e_path, w_path, meta


def build_msc_enable_scripts(esp_dev: str, win_dev: str, msc_only: bool = False) -> tuple[str, str]:
    """Return (preflight_script, detached_rebind_script) for Recovery configfs USB Mass Storage.

    Running UDC unbind synchronously inside `adb shell` kills `adbd` mid-script (exit 255 / SIGHUP),
    so preflight validates and programs lun.0/lun.1 while ADB is alive, then detached_rebind_script
    waits 1s for `adb shell` to return 0 before rebinding the USB gadget.
    """
    preflight = f"""
set -e
CFG=/config/usb_gadget/g1
if [ ! -d "$CFG/configs" ]; then
  CFG=""
  for g in /config/usb_gadget/*; do
    [ -d "$g/configs" ] && CFG="$g" && break
  done
fi
[ -n "$CFG" ] || {{ echo "No configfs usb_gadget found under /config/usb_gadget"; exit 1; }}
ACTIVE_CFG=""
for c in "$CFG"/configs/*.1; do
  [ -d "$c" ] && ACTIVE_CFG="$c" && break
done
[ -n "$ACTIVE_CFG" ] || {{ echo "No active gadget config under $CFG/configs"; exit 1; }}
UDC=$(cat "$CFG/UDC" 2>/dev/null || true)
[ -n "$UDC" ] || UDC=$(ls /sys/class/udc 2>/dev/null | head -n1 || true)
[ -n "$UDC" ] || {{ echo "No USB Device Controller found under /sys/class/udc"; exit 1; }}
M="$CFG/functions/mass_storage.0"
mkdir -p "$M" 2>/dev/null || {{ echo "CONFIG_USB_CONFIGFS_MASS_STORAGE not enabled in this Recovery kernel"; exit 1; }}
mkdir -p "$M/lun.0" "$M/lun.1"
echo 1 > "$M/lun.0/removable" 2>/dev/null || true
echo 0 > "$M/lun.0/ro" 2>/dev/null || true
echo {esp_dev} > "$M/lun.0/file"
echo 1 > "$M/lun.1/removable" 2>/dev/null || true
echo 0 > "$M/lun.1/ro" 2>/dev/null || true
echo {win_dev} > "$M/lun.1/file"
echo "CFG=$CFG"
echo "ACTIVE_CFG=$ACTIVE_CFG"
echo "UDC=$UDC"
""".strip()

    unlink_cmd = 'rm -f "$ACTIVE_CFG"/f* 2>/dev/null || true' if msc_only else ""
    detached = f"""#!/system/bin/sh
trap '' HUP INT TERM
sleep 1
CFG=/config/usb_gadget/g1
if [ ! -d "$CFG/configs" ]; then
  for g in /config/usb_gadget/*; do
    [ -d "$g/configs" ] && CFG="$g" && break
  done
fi
ACTIVE_CFG=""
for c in "$CFG"/configs/*.1; do
  [ -d "$c" ] && ACTIVE_CFG="$c" && break
done
UDC=$(cat "$CFG/UDC" 2>/dev/null || true)
[ -n "$UDC" ] || UDC=$(ls /sys/class/udc 2>/dev/null | head -n1 || true)
M="$CFG/functions/mass_storage.0"

echo "none" > "$CFG/UDC" 2>/dev/null || true
CUR=$(cat "$CFG/UDC" 2>/dev/null || true)
if [ -n "$CUR" ] && [ "$CUR" != "none" ]; then
  printf '' > "$CFG/UDC" 2>/dev/null || true
  CUR=$(cat "$CFG/UDC" 2>/dev/null || true)
fi
if [ -n "$CUR" ] && [ "$CUR" != "none" ]; then
  echo "MSC_ERR failed to unbind UDC (still '$CUR')"
  echo "MSC_DONE"
  exit 1
fi

sleep 1
{unlink_cmd}
rm -f "$ACTIVE_CFG/f2" "$ACTIVE_CFG/f9" 2>/dev/null || true
if ! ln -s "$M" "$ACTIVE_CFG/f2"; then
  echo "MSC_ERR failed linking $M -> $ACTIVE_CFG/f2"
  echo "$UDC" > "$CFG/UDC" 2>/dev/null || true
  echo "MSC_DONE"
  exit 1
fi
if [ ! -L "$ACTIVE_CFG/f2" ]; then
  echo "MSC_ERR symlink missing after ln -s at $ACTIVE_CFG/f2"
  echo "$UDC" > "$CFG/UDC" 2>/dev/null || true
  echo "MSC_DONE"
  exit 1
fi

BOUND=0
for _i in 1 2 3 4 5; do
  if echo "$UDC" > "$CFG/UDC" 2>/tmp/s23_msc_bind.err; then
    BOUND=1
    break
  fi
  sleep 1
done
if [ "$BOUND" = "1" ]; then
  echo "MSC_OK UDC=$UDC cfg=$ACTIVE_CFG link=$ACTIVE_CFG/f2 lun0={esp_dev} lun1={win_dev} msc_only={int(msc_only)}"
else
  echo "MSC_ERR failed binding $UDC: $(cat /tmp/s23_msc_bind.err 2>/dev/null || true)"
  dmesg | tail -n 15 2>/dev/null || true
fi
echo "MSC_DONE"
""".lstrip()
    return preflight, detached


def cmd_enable_msc(args) -> int:
    esp_dev, win_dev, meta = _resolve_phone_esp_win_devs()
    msc_only = bool(getattr(args, "msc_only", False))
    preflight, detached = build_msc_enable_scripts(esp_dev, win_dev, msc_only=msc_only)
    print(adb_shell(preflight))

    with tempfile.TemporaryDirectory(prefix="s23_msc_") as tmpd:
        sh_loc = os.path.join(tmpd, "msc_en.sh")
        with open(sh_loc, "w", encoding="ascii", newline="\n") as f:
            f.write(detached)
        run_adb(["push", sh_loc, "/tmp/s23_msc_toggle.sh"])

    adb_shell("rm -f /tmp/s23_msc.log && chmod +x /tmp/s23_msc_toggle.sh")
    adb_shell(
        "(setsid sh /tmp/s23_msc_toggle.sh >/tmp/s23_msc.log 2>&1 </dev/null &) "
        "|| (nohup sh /tmp/s23_msc_toggle.sh >/tmp/s23_msc.log 2>&1 </dev/null &)"
    )
    print("Rebinding Recovery USB gadget to expose esp & win (waiting for Linux USB enumeration)...")
    time.sleep(3)

    log_out = ""
    adb_reachable = False
    deadline = time.monotonic() + 9.0
    while True:
        r = run_adb(["shell", "cat /tmp/s23_msc.log 2>/dev/null || true"], timeout=8, check=False)
        if r.returncode == 0:
            adb_reachable = True
            log_out = (r.stdout + "\n" + r.stderr).strip()
            if "MSC_DONE" in log_out or "MSC_ERR" in log_out or "MSC_OK" in log_out:
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(1)

    if log_out:
        print(log_out)
    if (
        "MSC_ERR" in log_out
        or "cannot create symbolic link" in log_out
        or "Invalid argument" in log_out
        or (not msc_only and adb_reachable and "MSC_OK" not in log_out)
    ):
        raise RuntimeError(
            "Recovery failed to attach/bind Mass Storage gadget.\n"
            f"{log_out or '(no /tmp/s23_msc.log output)'}\n"
            "If composite ADB+MSC is rejected by Recovery's DWC3 gadget, retry with `--msc-only`."
        )
    if msc_only:
        print("(Note: --msc-only drops ADB while Mass Storage is active; reboot Recovery from the phone UI afterward.)")

    print(
        f"\nDetected DiskGUID={meta['disk_guid']}\n"
        f"Your Linux PC should now see TWO separate USB disks: "
        f"LUN0 (~{meta['esp_mb']} MiB esp) and LUN1 (~{meta['win_gb']:.1f} GiB win).\n"
        f"Inspect them with: lsblk -o NAME,SIZE,TRAN,FSTYPE,LABEL,MODEL"
    )
    return 0


def cmd_disable_msc(_args) -> int:
    ensure_recovery_ready()
    detached = """#!/system/bin/sh
trap '' HUP INT TERM
sleep 1
CFG=/config/usb_gadget/g1
if [ ! -d "$CFG/configs" ]; then
  for g in /config/usb_gadget/*; do
    [ -d "$g/configs" ] && CFG="$g" && break
  done
fi
UDC=$(cat "$CFG/UDC" 2>/dev/null || true)
[ -n "$UDC" ] || UDC=$(ls /sys/class/udc 2>/dev/null | head -n1 || true)
echo "none" > "$CFG/UDC" 2>/dev/null || true
CUR=$(cat "$CFG/UDC" 2>/dev/null || true)
if [ -n "$CUR" ] && [ "$CUR" != "none" ]; then
  printf '' > "$CFG/UDC" 2>/dev/null || true
fi
sleep 1
rm -f "$CFG"/configs/*/f2 "$CFG"/configs/*/f9 2>/dev/null || true
echo "" > "$CFG/functions/mass_storage.0/lun.0/file" 2>/dev/null || true
echo "" > "$CFG/functions/mass_storage.0/lun.1/file" 2>/dev/null || true
for _i in 1 2 3 4 5; do
  echo "$UDC" > "$CFG/UDC" 2>/dev/null && break
  sleep 1
done
echo "MSC_DISABLED UDC=$UDC"
""".lstrip()
    with tempfile.TemporaryDirectory(prefix="s23_msc_") as tmpd:
        sh_loc = os.path.join(tmpd, "msc_dis.sh")
        with open(sh_loc, "w", encoding="ascii", newline="\n") as f:
            f.write(detached)
        run_adb(["push", sh_loc, "/tmp/s23_msc_disable.sh"])
    adb_shell("chmod +x /tmp/s23_msc_disable.sh")
    adb_shell(
        "(setsid sh /tmp/s23_msc_disable.sh >/tmp/s23_msc_dis.log 2>&1 </dev/null &) "
        "|| (nohup sh /tmp/s23_msc_disable.sh >/tmp/s23_msc_dis.log 2>&1 </dev/null &)"
    )
    print("Restoring normal Recovery ADB gadget (waiting 3s)...")
    time.sleep(3)
    log_out = adb_shell("cat /tmp/s23_msc_dis.log 2>/dev/null || true", timeout=8, check=False)
    if log_out:
        print(log_out)
    return 0


def _extract_from_iso(iso_path: str, member: str, out_path: str) -> None:
    tool7z = shutil.which("7z") or shutil.which("7zz")
    if tool7z:
        out_dir = os.path.dirname(out_path)
        subprocess.check_call([tool7z, "e", "-y", f"-o{out_dir}", iso_path, member],
                              stdout=subprocess.DEVNULL)
        extracted = os.path.join(out_dir, os.path.basename(member))
        if extracted != out_path and os.path.isfile(extracted):
            os.replace(extracted, out_path)
        return
    bsdtar = shutil.which("bsdtar")
    if bsdtar:
        with open(out_path, "wb") as f:
            subprocess.check_call([bsdtar, "-xOf", iso_path, member], stdout=f)
        return
    raise FileNotFoundError("Neither 7z/7zz nor bsdtar found to extract install.wim from ISO")


def _probe_fstype(dev_path: str) -> str:
    blkid = shutil.which("blkid")
    if not blkid:
        return ""
    r = subprocess.run([blkid, "-o", "value", "-s", "TYPE", dev_path], capture_output=True, text=True)
    return r.stdout.strip().lower() if r.returncode == 0 else ""


def _resolve_disk_guid(explicit_guid: str | None) -> str:
    if explicit_guid:
        return str(uuid.UUID(explicit_guid)).upper()
    for cand in (
        os.path.join(os.getcwd(), "backups", "sda_gpt.bin"),
        os.path.join(os.getcwd(), "backups", "sda_gpt_pre_partition.bin"),
    ):
        if os.path.isfile(cand):
            try:
                with open(cand, "rb") as f:
                    parsed = parse_gpt(f.read())
                print(f"Auto-detected sda DiskGUID={parsed['disk_guid']} from {cand}")
                return parsed["disk_guid"]
            except Exception:
                pass
    try:
        raw_gpt, _ss, _db = read_phone_sda_gpt()
        parsed = parse_gpt(raw_gpt)
        print(f"Auto-detected sda DiskGUID={parsed['disk_guid']} from Recovery ADB")
        return parsed["disk_guid"]
    except Exception:
        pass
    raise RuntimeError(
        "Could not auto-detect sda DiskGUID (no ./backups/sda_gpt.bin and no Recovery ADB). "
        "Pass --disk-guid <GUID> (printed by `backup` or `partition`)."
    )


def build_mkfs_ntfs_cmd(mkfs_ntfs: str, target: str) -> list[str]:
    """Return mkfs.ntfs argv safe for whole-device USB Mass Storage LUNs (-F forces non-partition)."""
    return [mkfs_ntfs, "-F", "-f", "-L", "WIN", target]


def build_mkfs_fat_cmd(mkfs_fat: str, target: str) -> list[str]:
    """Return mkfs.fat argv safe for whole-device USB Mass Storage LUNs (-I allows unpartitioned device)."""
    return [mkfs_fat, "-I", "-F", "32", "-n", "ESP", target]


def cmd_deploy_windows(args) -> int:
    assert_safe_host_target(args.win_target)
    assert_safe_host_target(args.esp_dir)

    wimlib = shutil.which("wimlib-imagex")
    if not wimlib:
        raise FileNotFoundError("wimlib-imagex not found (install wimlib / wimtools)")
    if not os.path.isfile(args.iso):
        raise FileNotFoundError(f"Windows 11 ARM64 ISO not found: {args.iso}")

    disk_guid = _resolve_disk_guid(args.disk_guid)

    win_is_block = os.path.exists(args.win_target) and not os.path.isdir(args.win_target)
    if win_is_block and _probe_fstype(args.win_target) != "ntfs":
        mkfs_ntfs = shutil.which("mkfs.ntfs")
        if not mkfs_ntfs:
            raise FileNotFoundError(f"{args.win_target} is unformatted and mkfs.ntfs was not found")
        print(f"Formatting {args.win_target} as NTFS (WIN) ...")
        subprocess.check_call(build_mkfs_ntfs_cmd(mkfs_ntfs, args.win_target))

    with tempfile.TemporaryDirectory(prefix="s23_wim_") as tmpd:
        wim_path = os.path.join(tmpd, "install.wim")
        if args.iso.lower().endswith((".wim", ".esd")):
            wim_path = args.iso
        else:
            print(f"Extracting sources/install.wim from {args.iso} ...")
            try:
                _extract_from_iso(args.iso, "sources/install.wim", wim_path)
            except subprocess.CalledProcessError:
                wim_path = os.path.join(tmpd, "install.esd")
                _extract_from_iso(args.iso, "sources/install.esd", wim_path)

        print(f"Applying Windows 11 ARM64 (index {args.index}) -> {args.win_target} ...")
        subprocess.check_call([wimlib, "apply", wim_path, str(args.index), args.win_target])

    mounted_win = False
    mounted_esp = False
    created_win_mnt = None
    created_esp_mnt = None
    win_root = args.win_target
    esp_root = args.esp_dir
    try:
        if win_is_block:
            ntfs3g = shutil.which("ntfs-3g") or shutil.which("mount.ntfs-3g") or "mount"
            created_win_mnt = tempfile.mkdtemp(prefix="s23_win_mnt_")
            win_root = created_win_mnt
            subprocess.check_call([ntfs3g, args.win_target, win_root])
            mounted_win = True

        if os.path.exists(args.esp_dir) and not os.path.isdir(args.esp_dir):
            if _probe_fstype(args.esp_dir) != "vfat":
                mkfs_fat = shutil.which("mkfs.fat") or shutil.which("mkfs.vfat")
                if not mkfs_fat:
                    raise FileNotFoundError(f"{args.esp_dir} is unformatted and mkfs.fat was not found")
                print(f"Formatting {args.esp_dir} as FAT32 (ESP) ...")
                subprocess.check_call(build_mkfs_fat_cmd(mkfs_fat, args.esp_dir))
            created_esp_mnt = tempfile.mkdtemp(prefix="s23_esp_mnt_")
            esp_root = created_esp_mnt
            subprocess.check_call(["mount", "-t", "vfat", args.esp_dir, esp_root])
            mounted_esp = True

        sys_hive = os.path.join(win_root, "Windows", "System32", "config", "SYSTEM")
        print(f"Patching SanPolicy=4 in {sys_hive} ...")
        patch_system_sanpolicy(sys_hive, 4)

        bootmgfw = os.path.join(win_root, "Windows", "Boot", "EFI", "bootmgfw.efi")
        efi_ms = os.path.join(esp_root, "EFI", "Microsoft", "Boot")
        efi_boot = os.path.join(esp_root, "EFI", "Boot")
        os.makedirs(efi_ms, exist_ok=True)
        os.makedirs(efi_boot, exist_ok=True)
        shutil.copy2(bootmgfw, os.path.join(efi_ms, "bootmgfw.efi"))
        shutil.copy2(bootmgfw, os.path.join(efi_boot, "bootaa64.efi"))
        fonts_src = os.path.join(win_root, "Windows", "Boot", "Fonts")
        if os.path.isdir(fonts_src):
            shutil.copytree(fonts_src, os.path.join(efi_ms, "Fonts"), dirs_exist_ok=True)

        bcd_dst = os.path.join(efi_ms, "BCD")
        bcd_src = args.bcd_template or os.path.join(win_root, "Windows", "System32", "config", "BCD-Template")
        if os.path.isfile(bcd_src):
            shutil.copy2(bcd_src, bcd_dst)
            stats = patch_bcd_hive(bcd_dst, disk_guid)
            print(f"Patched BCD ({stats}) with disk GUID {disk_guid}")
        else:
            print(f"[WARN] BCD template not found at {bcd_src}; supply --bcd-template to populate ESP BCD.")

        drv_dst = os.path.join(win_root, "s23_drivers")
        os.makedirs(drv_dst, exist_ok=True)
        if args.drivers_dir and os.path.isdir(args.drivers_dir):
            shutil.copytree(args.drivers_dir, drv_dst, dirs_exist_ok=True)
        else:
            for d in sorted(os.listdir(os.path.join(REPO_ROOT, "drivers"))):
                pkg = os.path.join(REPO_ROOT, "drivers", d, "pkg")
                if os.path.isdir(pkg):
                    shutil.copytree(pkg, os.path.join(drv_dst, d), dirs_exist_ok=True)
        for script_src in (
            os.path.join(REPO_ROOT, "drivers", "s23mbb", "s23sms.ps1"),
            os.path.join(REPO_ROOT, "drivers", "s23perf", "s23perfctl.ps1"),
            os.path.join(REPO_ROOT, "scripts", "linux", "s23_firstboot.ps1"),
        ):
            if os.path.isfile(script_src):
                shutil.copy2(script_src, os.path.join(drv_dst, os.path.basename(script_src)))

        fw_dst = os.path.join(win_root, "s23_fw")
        os.makedirs(fw_dst, exist_ok=True)
        if args.fw_dir and os.path.isdir(args.fw_dir):
            shutil.copytree(args.fw_dir, fw_dst, dirs_exist_ok=True)
        else:
            for sub in (
                os.path.join(REPO_ROOT, "wifi_research", "s23_vendor_wifi_fw"),
                os.path.join(REPO_ROOT, "gpu_research", "s23_gpu_bringup", "fw", "s23_vendor_gpu_fw"),
                os.path.join(REPO_ROOT, "modem_5g_research", "s23_vendor_5g_fw"),
                os.path.join(REPO_ROOT, "audio_sensors_research", "s23_vendor_audio_haptics_fw"),
            ):
                if os.path.isdir(sub):
                    shutil.copytree(sub, os.path.join(fw_dst, os.path.basename(sub)), dirs_exist_ok=True)

        setup_dir = os.path.join(win_root, "Windows", "Setup", "Scripts")
        os.makedirs(setup_dir, exist_ok=True)
        with open(os.path.join(setup_dir, "SetupComplete.cmd"), "w", encoding="ascii") as f:
            f.write("@echo off\r\npowershell -NoProfile -ExecutionPolicy Bypass -File C:\\s23_drivers\\s23_firstboot.ps1 > C:\\Users\\Public\\s23_firstboot.log 2>&1\r\n")
        print(f"Windows 11 + drivers/firmware staged cleanly in {args.win_target} and {args.esp_dir}")
    finally:
        if mounted_esp:
            subprocess.run(["sync"], check=False)
            subprocess.run(["umount", esp_root], check=False)
        if created_esp_mnt and os.path.isdir(created_esp_mnt):
            try:
                os.rmdir(created_esp_mnt)
            except OSError:
                pass
        if mounted_win:
            subprocess.run(["sync"], check=False)
            subprocess.run(["umount", win_root], check=False)
        if created_win_mnt and os.path.isdir(created_win_mnt):
            try:
                os.rmdir(created_win_mnt)
            except OSError:
                pass
    return 0


def cmd_flash_boot(args) -> int:
    size = validate_android_boot_image(args.image)
    expected_sha = sha256_file(args.image)
    ensure_recovery_ready()
    tmp_r = "/tmp/s23_boot_flash.img"
    print(f"Pushing {args.image} ({size} bytes) -> /dev/block/by-name/boot (sda25)...")
    run_adb(["push", args.image, tmp_r])
    # Strictly /dev/block/by-name/boot ONLY (sda25, 96 MiB)
    adb_shell(f"dd if={tmp_r} of=/dev/block/by-name/boot bs=4096 && sync")
    got_sha = adb_shell(f"head -c {size} /dev/block/by-name/boot | sha256sum").split()[0]
    adb_shell(f"rm -f {tmp_r}")
    if got_sha.strip().lower() != expected_sha.lower():
        raise RuntimeError(f"Read-back sha256 mismatch! expected={expected_sha} got={got_sha}")
    print(f"Verified sda25 boot write sha256={expected_sha}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check-deps", help="Check Linux packages & print distro install command").set_defaults(fn=cmd_check_deps)

    b = sub.add_parser("backup", help="Backup sda25 boot, sda27 recovery, and raw sda GPT")
    b.add_argument("--out", default="./backups", help="Output backup directory")
    b.set_defaults(fn=cmd_backup)

    sub.add_parser("pull-fw", help="Pull S23 GPU, modem, DSP, audio, Wi-Fi/BT firmware (-o ro)").set_defaults(fn=cmd_pull_fw)

    pt = sub.add_parser("partition", help="Shrink userdata & create esp + win in pure Python (no Recovery sgdisk)")
    pt.add_argument("--win-size-gb", type=int, default=64, help="Windows partition size in GiB (default 64)")
    pt.add_argument("--confirm-repartition", action="store_true", help="Confirm destructive userdata shrink")
    pt.set_defaults(fn=cmd_partition)

    rg = sub.add_parser("restore-gpt", help="Restore sda Primary + Backup GPT from sda_gpt.bin")
    rg.add_argument("--gpt", required=True, help="Path to backed-up sda_gpt.bin")
    rg.add_argument("--confirm-restore-gpt", action="store_true", help="Confirm overwriting sda GPT table")
    rg.set_defaults(fn=cmd_restore_gpt)

    em = sub.add_parser("enable-msc", help="Expose esp & win over USB Mass Storage in Recovery")
    em.add_argument(
        "--msc-only",
        action="store_true",
        help="Detach ADB interface and expose only USB Mass Storage (use if composite ADB+MSC fails to bind)",
    )
    em.set_defaults(fn=cmd_enable_msc)
    sub.add_parser("disable-msc", help="Restore ADB gadget in Recovery").set_defaults(fn=cmd_disable_msc)

    dp = sub.add_parser("deploy-windows", help="Apply Win11 ARM64 WIM & patch hives/BCD on Linux")
    dp.add_argument("--iso", required=True, help="Path to Windows 11 ARM64 .iso or install.wim/.esd")
    dp.add_argument("--win-target", required=True, help="USB block dev (/dev/sdY) or mounted win dir")
    dp.add_argument("--esp-dir", required=True, help="USB block dev (/dev/sdX) or mounted FAT32 ESP dir")
    dp.add_argument("--index", type=int, default=1, help="WIM image index (default 1)")
    dp.add_argument("--disk-guid", default=None, help="sda GPT disk GUID (auto-detected from backup/phone if omitted)")
    dp.add_argument("--bcd-template", default=None, help="Optional custom BCD template hive")
    dp.add_argument("--drivers-dir", default=None, help="Directory with extracted CI drivers (s23-drivers-arm64)")
    dp.add_argument("--fw-dir", default=None, help="Directory with pulled device firmware")
    dp.set_defaults(fn=cmd_deploy_windows)

    fb = sub.add_parser("flash-boot", help="Flash Mu-Silicium UEFI boot.img to sda25")
    fb.add_argument("--image", required=True, help="Path to Mu-dm1q.img")
    fb.set_defaults(fn=cmd_flash_boot)

    ra = sub.add_parser("restore-android", help="Restore Android boot.img backup to sda25")
    ra.add_argument("--image", required=True, help="Path to backed-up Android/EvoX boot.img")
    ra.set_defaults(fn=cmd_flash_boot)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (SafetyError, RuntimeError, FileNotFoundError, ValueError, subprocess.CalledProcessError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
