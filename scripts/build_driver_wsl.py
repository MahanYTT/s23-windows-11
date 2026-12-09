#!/usr/bin/env python3
"""Shared ARM64 freestanding Clang/LLD WDM driver builder for S23 (SM8550).

Supports native Linux Clang/LLD, Windows LLVM, and transparent Windows -> WSL fallback.
"""
import os
import shutil
import struct
import subprocess
import sys


DEFAULT_EXPORTS = [
    "MmMapIoSpace",
    "MmUnmapIoSpace",
    "KeStallExecutionProcessor",
    "IoCreateDevice",
    "IoDeleteDevice",
    "IoCreateSymbolicLink",
    "IoDeleteSymbolicLink",
    "IofCompleteRequest",
    "RtlInitUnicodeString",
    "ZwCreateFile",
    "ZwWriteFile",
    "ZwOpenKey",
    "ZwQueryValueKey",
    "ZwClose",
]


def _find_tool(env_name: str, candidates: list[str]) -> str:
    v = os.environ.get(env_name)
    if v:
        return v
    for c in candidates:
        p = shutil.which(c)
        if p:
            return p
        if os.name == "nt":
            win_llvm = os.path.join(r"C:\Program Files\LLVM\bin", c + ".exe")
            if os.path.isfile(win_llvm):
                return win_llvm
    return candidates[0]


def _have_tool(path_or_name: str) -> bool:
    return os.path.isfile(path_or_name) or shutil.which(path_or_name) is not None


def build_wdm_driver(
    driver_name: str,
    drv_dir: str,
    caller_file: str | None = None,
    extra_exports: list[str] | None = None,
    sources: list[str] | None = None,
) -> str:
    cc = _find_tool("S23_CC", ["clang-18", "clang-19", "clang-17", "clang"])
    lld = _find_tool("S23_LLD", ["lld-link", "lld-link-18", "lld-link-19"])
    dlltool = _find_tool("S23_DLLTOOL", ["llvm-dlltool", "llvm-dlltool-18", "llvm-dlltool-19"])

    if os.name == "nt" and not (_have_tool(cc) and _have_tool(lld) and _have_tool(dlltool)):
        if shutil.which("wsl") and caller_file:
            wsl_script = os.path.abspath(caller_file).replace("\\", "/")
            if len(wsl_script) >= 2 and wsl_script[1] == ":":
                wsl_script = f"/mnt/{wsl_script[0].lower()}{wsl_script[2:]}"
            raise SystemExit(subprocess.call(["wsl", "python3", wsl_script]))

    resolved_dir = os.environ.get("S23_DRV_DIR") or os.path.abspath(drv_dir)
    out_dir = os.path.join(resolved_dir, "out")
    os.makedirs(out_dir, exist_ok=True)

    exports = list(dict.fromkeys(DEFAULT_EXPORTS + list(extra_exports or [])))
    def_path = os.path.join(out_dir, "ntoskrnl.def")
    lib_path = os.path.join(out_dir, "ntoskrnl.lib")
    with open(def_path, "w", encoding="utf-8") as f:
        f.write("LIBRARY ntoskrnl.exe\nEXPORTS\n")
        for sym in exports:
            f.write(f"  {sym}\n")

    subprocess.check_call([dlltool, "-m", "arm64", "-d", def_path, "-l", lib_path])

    c_files = sources or [f"{driver_name}.c"]
    obj_paths = []
    for src in c_files:
        src_path = src if os.path.isabs(src) else os.path.join(resolved_dir, src)
        stem = os.path.splitext(os.path.basename(src_path))[0]
        obj_path = os.path.join(out_dir, f"{stem}.obj")
        cc_cmd = [
            cc,
            "--target=aarch64-pc-windows-msvc",
            "-ffreestanding",
            "-fno-builtin",
            "-fno-stack-protector",
            "-mno-stack-arg-probe",
            "-O2",
            "-Wall",
            "-Wextra",
            "-Werror",
            f"-I{resolved_dir}",
            "-c",
            src_path,
            "-o",
            obj_path,
        ]
        print("CC:", " ".join(cc_cmd))
        subprocess.check_call(cc_cmd)
        obj_paths.append(obj_path)

    sys_path = os.path.join(out_dir, f"{driver_name}.sys")
    ld_cmd = [
        lld,
        "/NOLOGO",
        "/DRIVER:WDM",
        "/SUBSYSTEM:NATIVE,10.00",
        "/OSVERSION:10.0",
        "/BASE:0x1C0000000",
        "/DYNAMICBASE",
        "/HIGHENTROPYVA",
        "/FIXED:NO",
        "/NXCOMPAT",
        "/TSAWARE:NO",
        "/INCREMENTAL:NO",
        "/ENTRY:DriverEntry",
        "/NODEFAULTLIB",
        "/MACHINE:ARM64",
        "/OPT:REF",
        "/OPT:ICF",
        f"/OUT:{sys_path}",
        *obj_paths,
        lib_path,
    ]
    print("LD:", " ".join(ld_cmd))
    subprocess.check_call(ld_cmd)

    with open(sys_path, "rb") as f:
        data = bytearray(f.read())
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    csum_off = pe + 24 + 64
    struct.pack_into("<I", data, csum_off, 0)
    s = 0
    n = len(data)
    if n & 1:
        data.append(0)
    for i in range(0, len(data), 2):
        s += data[i] | (data[i + 1] << 8)
        s = (s & 0xFFFF) + (s >> 16)
    s = (s & 0xFFFF) + (s >> 16)
    csum = (s + n) & 0xFFFFFFFF
    struct.pack_into("<I", data, csum_off, csum)
    with open(sys_path, "wb") as f:
        f.write(data[:n])

    machine = struct.unpack_from("<H", data, pe + 4)[0]
    reloc_rva, reloc_sz = struct.unpack_from("<2I", data, pe + 24 + 112 + 5 * 8)
    print(
        f"BUILT {driver_name}.sys: {n} bytes, Machine=0x{machine:04X}, "
        f"Reloc=0x{reloc_rva:X}+{reloc_sz}, CheckSum=0x{csum:08X}"
    )
    assert machine == 0xAA64, f"Expected ARM64 machine 0xAA64, got 0x{machine:04X}"
    assert reloc_sz > 0, "Missing .reloc section!"
    return sys_path


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python3 scripts/build_driver_wsl.py <driver_name> [drv_dir]")
    name = sys.argv[1]
    ddir = sys.argv[2] if len(sys.argv) > 2 else os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "drivers", name)
    build_wdm_driver(name, ddir)
