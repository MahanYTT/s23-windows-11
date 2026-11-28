# Native Linux Installation & Development Guide (CachyOS / Arch / Debian / Fedora)

You do **not** need a Windows host PC or Windows VM to partition the S23, pull device firmware, apply Windows 11 ARM64, configure the EFI boot chain (`BCD` / `SanPolicy=4`), flash UEFI to `sda25`, or control live Windows over USB-C (`s23link.py`).

## What's Included in the Driver Pack vs. What You Still Supply

| Component | Source | Notes |
|---|---|---|
| **Open-source S23 Windows drivers** (`s23touch`, `s23batt`, `s23keys`, `s23bthx`, `s23perf`, `s23audio`, `s23mbb`, `s23modem_xprt`, `s23gpu.sys` KMD) + root-devnode installers (`install_root_audio.exe`, `install_root_mbb.exe`, `s23gpu_install.exe`), `s23modemd.exe`, `s23sms.ps1`, `s23perfctl.ps1`, `fix_bt_settings_ui.ps1`, `s23_firstboot.ps1`, `s23test.cer` | **[GitHub Releases](https://github.com/MahanYTT/s23-windows-11/releases)** (`s23-drivers-arm64.zip`) or [`.github/workflows/build-drivers.yml`](../.github/workflows/build-drivers.yml) | Pre-built and test-signed (`CN=S23TouchTest2020`) automatically via GitHub Actions — zero local Windows needed. |
| **Stock Samsung/Qualcomm phone firmware** (`modem`, `apnhlos`, `dsp`, `vendor` GPU/Wi-Fi/BT/audio blobs) | **Pulled from your own phone** via `install_s23_linux.py pull-fw` | Proprietary + bound to your device's TrustZone rollback fuses (bit 8 / bit 9); see [`modem_5g_research/FIRMWARE_GROUND_TRUTH.md`](../modem_5g_research/FIRMWARE_GROUND_TRUTH.md). |
| **Qualcomm Wi-Fi 6E driver** (`qcwlan8280.sys`) | User-supplied proprietary Qualcomm WHQL package | See [`wifi_research/qca6490_bringup/QCA6490_DRIVER_AND_FW_GUIDE.md`](../wifi_research/qca6490_bringup/QCA6490_DRIVER_AND_FW_GUIDE.md) and [`wifi_research/WIFI_BRINGUP_FIXES.md`](../wifi_research/WIFI_BRINGUP_FIXES.md). |
| **Project Mu UEFI `boot.img`** (`Mu-dm1q.img`) | **[`MahanYTT/Mu-Silicium`](https://github.com/MahanYTT/Mu-Silicium)** ([Releases](https://github.com/MahanYTT/Mu-Silicium/releases)) | Built cleanly on Linux from [`Platforms/Samsung/dm1qPkg`](https://github.com/MahanYTT/Mu-Silicium/tree/main/Platforms/Samsung/dm1qPkg) (`S23DisplayFixDxe`, `S23Pcie0Dxe`, `MemoryMapLib`, `AcpiTables`, `dm1q.dtb`) + upstream `Project-Silicium/Device-Binaries` (`dm2q`) XBL DXEs. Prebuilt CI `Mu-dm1q.img` is published on GitHub Releases. |
| **Mesa Freedreno 3D / OpenGL DLLs** (`s23gpu_umd.dll`, `libgallium_wgl.dll`) | Built on Linux from Mesa Freedreno | Optional for basic display; required for D3D11 / OpenGL 4.6 hardware acceleration (`drivers/s23gpu/s23gpu.inf`, [`gpu_research/S23_ADRENO740_ARCHITECTURE.md`](../gpu_research/S23_ADRENO740_ARCHITECTURE.md)). |
| **Windows 11 ARM64 ISO** (`10.0.26100` / 24H2) | Official Microsoft / UUP dump ISO | Applied directly from Linux via `wimlib-imagex`. |

---

## 1. Host Packages

Check what is already installed:

```bash
python3 scripts/linux/install_s23_linux.py check-deps
```

**CachyOS / Arch:**

```bash
sudo pacman -S --needed android-tools wimlib ntfs-3g dosfstools gptfdisk python-hivex libusb p7zip clang lld llvm acpica openssl
```

*(Optional AUR package `osslsigncode` if you want to Authenticode-sign self-compiled Clang `.sys` drivers locally on Linux.)*

**Debian / Ubuntu:**

```bash
sudo apt-get install -y android-tools-adb wimtools ntfs-3g dosfstools gdisk python3-hivex libusb-1.0-0 p7zip-full clang-18 lld-18 llvm-18 acpica-tools osslsigncode openssl
```

**Fedora:**

```bash
sudo dnf install -y android-tools wimlib-utils ntfs-3g dosfstools gdisk python3-hivex libusb1 p7zip-plugins clang lld llvm acpica-tools osslsigncode openssl
```

Install the `udev` rule so `s23link.py` works without `sudo` when the S23 is running Windows:

```bash
sudo cp scripts/linux/99-s23-winusb.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
```

---

## 2. Getting Drivers (Zero-Windows Option vs. Local Clang Build)

### Option A: Prebuilt ARM64 driver bundle (all drivers, no Windows PC needed)
Download `s23-drivers-arm64.zip` from **[GitHub Releases](https://github.com/MahanYTT/s23-windows-11/releases)** and extract to `./dist_s23_drivers`, or download the latest **`Build ARM64 Drivers`** workflow run artifact ([`build-drivers.yml`](../.github/workflows/build-drivers.yml)):

```bash
# Either download from Releases, or via gh CLI:
gh release download --pattern 's23-drivers-arm64.zip' && unzip s23-drivers-arm64.zip -d ./dist_s23_drivers
# Or trigger a fresh cloud build:
gh workflow run build-drivers.yml
```

This contains all signed `.sys` drivers (`s23touch`, `s23batt`, `s23keys`, `s23bthx`, `s23perf`, `s23audio`, `s23mbb`, `s23modem_xprt`, `s23gpu`), root-devnode installers (`install_root_audio.exe`, `install_root_mbb.exe`, `s23gpu_install.exe`), `s23modemd.exe`, `s23sms.ps1`, `s23perfctl.ps1`, `fix_bt_settings_ui.ps1`, `s23test.cer`, and `s23_firstboot.ps1`.

### Option B: Build & sign the Clang drivers locally on Linux

```bash
# Build + __chkstk/.reloc verify + osslsigncode sign into drivers/*/pkg/:
python3 scripts/linux/build_and_sign_linux.py

# Or build + verify only (no osslsigncode needed):
python3 scripts/linux/build_and_sign_linux.py --no-sign
```

Individual drivers also support distro-agnostic invocation:

```bash
python3 drivers/s23touch/build_wsl.py
```

ACPI SSDTs build directly on Linux:

```bash
iasl -tc gpu_research/s23_gpu_bringup/s23_gpu_acpi.asl
```

---

## 3. Installing Windows 11 ARM64 onto the S23 (from Lineage Recovery)

> [!CAUTION]
> Never write to `sdb` or `sde` — they are power-on write-protected bootloader LUNs. `install_s23_linux.py` blocks `sdb`/`sde` targets and restricts boot flashing strictly to `sda25` (`/dev/block/by-name/boot`).

Boot the S23 into **Lineage Recovery** (`adb devices` shows `recovery`), then run:

### Step 1: Backup stock partitions & GPT

```bash
python3 scripts/linux/install_s23_linux.py backup --out ./backups
```

This saves `boot_android.img` (`sda25`), `recovery.img` (`sda27`), and `sda_gpt.bin`.

### Step 2: Pull your own phone's firmware (strictly `-o ro`)

```bash
python3 scripts/linux/install_s23_linux.py pull-fw
```

Extracts OEM-signed GPU, modem/5G/DSP, audio/haptics, and Wi-Fi/BT firmware into their gitignored `s23_vendor_*_fw/` directories so TrustZone rollback fuses match your exact device.

### Step 3: Partition `sda` (`userdata` -> `esp` + `win`)

Back up Android `/data` first! This edits the `sda` GPT directly from Linux (`blockdev` + `dd` + SHA-256 verification), so Recovery does **not** need `sgdisk`, `partprobe`, or `mkfs` installed. Shrinking `userdata` (`sda41`) appends:
- `esp` (`sda42`, 512 MiB, EFI System, GUID `11223344-5566-7788-99AA-BBCCDDEE0042`)
- `win` (`sda43`, Microsoft Basic Data, GUID `11223344-5566-7788-99AA-BBCCDDEE0043`)

```bash
python3 scripts/linux/install_s23_linux.py partition --win-size-gb 64 --confirm-repartition
# If Recovery held sda open, reboot Recovery so kernel sees the new sda42/sda43 nodes:
adb reboot recovery
```

*(If your phone uses encrypted F2FS `/data`, tap **Factory Reset -> Format Data** once in Recovery so Android formats the shrunk `userdata` cleanly; `esp` and `win` are left untouched.)*

### Step 4: Expose `esp` + `win` over USB Mass Storage & deploy Windows 11 ARM64

```bash
python3 scripts/linux/install_s23_linux.py enable-msc
# Inspect the two newly attached USB disks via `lsblk -o NAME,SIZE,TRAN,FSTYPE,LABEL,MODEL`
# Example: LUN0 (~512M esp) = /dev/sdX, LUN1 (~64G win) = /dev/sdY

sudo python3 scripts/linux/install_s23_linux.py deploy-windows \
  --iso /path/to/Win11_ARM64.iso \
  --win-target /dev/sdY \
  --esp-dir /dev/sdX \
  --drivers-dir ./dist_s23_drivers

python3 scripts/linux/install_s23_linux.py disable-msc
```

`deploy-windows` automatically formats unformatted USB `esp` (`FAT32`) / `win` (`NTFS`) targets on your Linux PC, applies the Windows 11 ARM64 WIM via `wimlib-imagex`, sets `SanPolicy = 4` in `SYSTEM` via `python-hivex`, auto-detects `sda` `DiskGUID` from `./backups/sda_gpt.bin` (or Recovery ADB), writes explicit 88-byte GPT partition locators + `testsigning = Yes` + `IgnoreAllFailures` + the 51 MiB MPSS DSM `badmemorylist` (`0xd4d00..0xd7fff`) into `BCD`, and stages drivers/firmware + `SetupComplete.cmd` (`s23_firstboot.ps1`). You can also pass an already-mounted ESP directory to `--esp-dir /mnt/s23_esp`.

### Step 5: Flash Mu-Silicium UEFI boot image to `sda25` (`boot`)

Download prebuilt `Mu-dm1q.img` from [`MahanYTT/Mu-Silicium` Releases](https://github.com/MahanYTT/Mu-Silicium/releases) (or build from source on Linux):

```bash
# Option A: Download prebuilt CI release image:
gh release download --repo MahanYTT/Mu-Silicium --pattern 'Mu-dm1q.img'

# Option B: Build from source cleanly on Ubuntu 24.04 / Linux:
# git clone https://github.com/MahanYTT/Mu-Silicium.git && cd Mu-Silicium
# sudo apt-get update && bash ./setup_env.sh -p apt
# export CLANGPDB_AARCH64_PREFIX=aarch64-linux-gnu-
# python3 ./build_uefi.py -d dm1q -r RELEASE

python3 scripts/linux/install_s23_linux.py flash-boot --image ./Mu-dm1q.img
adb reboot
```

To boot back into Android / Evolution X later from Recovery (keeps Windows partitions intact):

```bash
python3 scripts/linux/install_s23_linux.py restore-android --image ./backups/boot_android.img
adb reboot
```

To completely undo the Windows dual-boot and restore full-size Android `userdata`:

```bash
python3 scripts/linux/install_s23_linux.py restore-android --image ./backups/boot_android.img
python3 scripts/linux/install_s23_linux.py restore-gpt --gpt ./backups/sda_gpt.bin --confirm-restore-gpt
adb reboot recovery
# Then tap Factory Reset -> Format Data in Recovery to format full-size userdata
```

---

## 4. Controlling Live Windows from Linux (`s23link.py`)

Once Windows is running on the S23 and USB-C PC-Link is active, `s23link.py` automatically uses `libusb-1.0` (`VID 1209`, `PID 0001..0004`) on Linux:

```bash
python3 s23link.py ping
python3 s23link.py exec "ver"
python3 s23link.py put ./local_file C:\\s23_drivers\\local_file
```
