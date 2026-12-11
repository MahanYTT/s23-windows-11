"""Unit tests for native Linux installation helper, pure-Python GPT handling, and safety guardrails."""
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
import zlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts", "linux"))
import install_s23_linux as inst  # noqa: E402


def _has_hivex():
    try:
        import hivex  # noqa: F401
        return True
    except ImportError:
        return False


def _make_synthetic_s23_gpt(total_sectors: int = 31035392, num_entries: int = 48):
    sec = inst.GPT_SECTOR_SIZE
    ent_sz = 128
    ent_len = num_entries * ent_sz
    ent_secs = (ent_len + sec - 1) // sec
    part_lba = 2
    first_usable = part_lba + ent_secs + 2
    bak_lba = total_sectors - 1
    last_usable = bak_lba - ent_secs - 1

    raw_entries = bytearray(ent_len)
    ud_guid = "AAAAAAAA-BBBB-CCCC-DDDD-111111111141"
    boot_guid = "AAAAAAAA-BBBB-CCCC-DDDD-111111111125"
    # Slot 25: boot, Slot 41: userdata extending to last_usable
    raw_entries[24 * ent_sz : 25 * ent_sz] = inst._encode_gpt_entry(
        inst.GPT_TYPE_MICROSOFT_BASIC, boot_guid, first_usable, first_usable + 24575, 0, "boot", ent_sz
    )
    ud_first = first_usable + 200000
    raw_entries[40 * ent_sz : 41 * ent_sz] = inst._encode_gpt_entry(
        inst.GPT_TYPE_MICROSOFT_BASIC, ud_guid, ud_first, last_usable, 0, "userdata", ent_sz
    )

    ent_crc = zlib.crc32(raw_entries) & 0xFFFFFFFF
    hdr = bytearray(92)
    struct.pack_into(
        "<8sIIIIQQQQ16sQIII",
        hdr,
        0,
        b"EFI PART",
        0x00010000,
        92,
        0,
        0,
        1,
        bak_lba,
        first_usable,
        last_usable,
        uuid.UUID(inst.DEFAULT_DISK_GUID).bytes_le,
        part_lba,
        num_entries,
        ent_sz,
        ent_crc,
    )
    struct.pack_into("<I", hdr, 16, zlib.crc32(hdr) & 0xFFFFFFFF)

    dump = bytearray(inst.GPT_PRIMARY_DUMP_SECTORS * sec)
    dump[sec : sec + 92] = hdr
    dump[part_lba * sec : part_lba * sec + ent_len] = raw_entries
    return bytes(dump), total_sectors * sec, ud_guid


class SafetyGuardrailsTest(unittest.TestCase):
    def test_refuses_sdb_and_sde(self):
        for bad in ("/dev/sdb", "/dev/sdb1", "/dev/sde", "sde2", "/dev/mmcblk0"):
            with self.assertRaises(inst.SafetyError):
                inst.assert_safe_target(bad)

    def test_allows_win_partition_or_dir(self):
        inst.assert_safe_target("/dev/sda43")
        inst.assert_safe_target("/mnt/s23_win")

    def test_host_target_guardrails(self):
        with self.assertRaises(inst.SafetyError):
            inst.assert_safe_host_target("/dev/block/sda43")
        with self.assertRaises(inst.SafetyError):
            inst.assert_safe_host_target("/")
        with tempfile.TemporaryDirectory() as tmpd:
            inst.assert_safe_host_target(tmpd)

    def test_validate_android_boot_image(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"BADMAGIC" + b"\x00" * 4096)
            bad_path = f.name
        self.addCleanup(os.unlink, bad_path)
        with self.assertRaises(ValueError):
            inst.validate_android_boot_image(bad_path)

        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"ANDROID!" + b"\x00" * 4096)
            good_path = f.name
        self.addCleanup(os.unlink, good_path)
        self.assertEqual(inst.validate_android_boot_image(good_path), 4104)


class PurePythonGptTest(unittest.TestCase):
    def test_repartition_and_restore_roundtrip(self):
        raw_gpt, disk_bytes, ud_guid = _make_synthetic_s23_gpt()
        pri, bak, bak_lba, info = inst.repartition_gpt_for_windows(
            raw_gpt, win_size_gb=64, disk_bytes=disk_bytes
        )
        self.assertEqual(info["disk_guid"], inst.DEFAULT_DISK_GUID)
        self.assertEqual(info["userdata_slot"], 41)
        self.assertEqual(info["esp_slot"], 42)
        self.assertEqual(info["win_slot"], 43)

        re_dump = bytearray(inst.GPT_PRIMARY_DUMP_SECTORS * inst.GPT_SECTOR_SIZE)
        re_dump[inst.GPT_SECTOR_SIZE : inst.GPT_SECTOR_SIZE + len(pri)] = pri
        reparsed = inst.parse_gpt(bytes(re_dump))
        by_name = {e["name"]: e for e in reparsed["entries"]}
        self.assertEqual(by_name["userdata"]["unique_guid"], ud_guid)
        self.assertEqual(by_name["esp"]["type_guid"], inst.GPT_TYPE_EFI_SYSTEM)
        self.assertEqual(by_name["esp"]["unique_guid"], inst.ESP_PART_GUID)
        self.assertEqual(by_name["win"]["type_guid"], inst.GPT_TYPE_MICROSOFT_BASIC)
        self.assertEqual(by_name["win"]["unique_guid"], inst.WIN_PART_GUID)
        self.assertEqual(by_name["userdata"]["last_lba"] + 1, by_name["esp"]["first_lba"])
        self.assertEqual(by_name["esp"]["last_lba"] + 1, by_name["win"]["first_lba"])
        self.assertEqual(bak_lba, reparsed["backup_lba"] - 2)

        # Refuse double repartition when esp/win exist
        with self.assertRaises(RuntimeError):
            inst.repartition_gpt_for_windows(bytes(re_dump), win_size_gb=16, disk_bytes=disk_bytes)

        # Refuse oversized Windows partition leaving < 4 GiB userdata
        with self.assertRaises(ValueError):
            inst.repartition_gpt_for_windows(raw_gpt, win_size_gb=115, disk_bytes=disk_bytes)

        # Round-trip restore produces original primary/entries CRCs
        rest_pri, _rest_bak, _rest_bak_lba, _ = inst.prepare_restore_gpt(raw_gpt, bytes(re_dump))
        orig_parsed = inst.parse_gpt(raw_gpt)
        rest_dump = bytearray(inst.GPT_PRIMARY_DUMP_SECTORS * inst.GPT_SECTOR_SIZE)
        rest_dump[inst.GPT_SECTOR_SIZE : inst.GPT_SECTOR_SIZE + len(rest_pri)] = rest_pri
        rest_parsed = inst.parse_gpt(bytes(rest_dump))
        self.assertEqual(len(rest_parsed["entries"]), len(orig_parsed["entries"]))
        self.assertEqual(rest_parsed["raw_entries"], orig_parsed["raw_entries"])

        # Refuse restore if DiskGUID differs
        bad_raw = bytearray(raw_gpt)
        bad_raw[inst.GPT_SECTOR_SIZE + 56] ^= 0xFF
        with self.assertRaises(ValueError):
            inst.parse_gpt(bytes(bad_raw))

    @unittest.skipUnless(
        os.path.isfile(os.path.join(REPO_ROOT, "backups", "gpt_sda.bin")),
        "Local phone backup backups/gpt_sda.bin not present",
    )
    def test_real_s23_gpt_repartition(self):
        with open(os.path.join(REPO_ROOT, "backups", "gpt_sda.bin"), "rb") as f:
            raw = f.read()
        pri, bak, bak_lba, info = inst.repartition_gpt_for_windows(raw, win_size_gb=64)
        self.assertEqual(info["esp_slot"], 42)
        self.assertEqual(info["win_slot"], 43)
        re_dump = bytearray(len(raw))
        re_dump[inst.GPT_SECTOR_SIZE : inst.GPT_SECTOR_SIZE + len(pri)] = pri
        parsed = inst.parse_gpt(bytes(re_dump))
        self.assertEqual(len(parsed["entries"]), 43)
        self.assertEqual(bak_lba, parsed["backup_lba"] - 2)
        self.assertEqual(len(bak), 3 * inst.GPT_SECTOR_SIZE)

    @unittest.skipUnless(shutil.which("fdisk") is not None, "fdisk only checked on Linux hosts")
    def test_fdisk_validates_sparse_4k_image(self):
        total_sectors = 20000000  # ~76.3 GiB sparse file
        raw_gpt, disk_bytes, _ = _make_synthetic_s23_gpt(total_sectors=total_sectors)
        # Write standard GPT Protective MBR (type 0xEE) at LBA 0 so util-linux fdisk recognizes GPT
        pmbr = bytearray(inst.GPT_SECTOR_SIZE)
        struct.pack_into("<B3sB3sII", pmbr, 446, 0x00, b"\x00\x02\x00", 0xEE, b"\xFF\xFF\xFF", 1, total_sectors - 1)
        pmbr[510:512] = b"\x55\xAA"

        pri, bak, bak_lba, info = inst.repartition_gpt_for_windows(
            raw_gpt, win_size_gb=32, disk_bytes=disk_bytes
        )
        with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as f:
            img_path = f.name
        self.addCleanup(os.unlink, img_path)
        sec = inst.GPT_SECTOR_SIZE
        with open(img_path, "wb") as f:
            f.truncate(disk_bytes)
            f.seek(0)
            f.write(pmbr)
            f.seek(sec)
            f.write(pri)
            f.seek(bak_lba * sec)
            f.write(bak)
        r = subprocess.run(
            ["fdisk", "-b", str(sec), "-l", img_path],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        self.assertEqual(r.stderr.strip(), "", msg=f"fdisk reported GPT warnings: {r.stderr}")
        self.assertIn("Disklabel type: gpt", r.stdout)
        self.assertIn(info["disk_guid"], r.stdout)
        self.assertIn("512M EFI System", r.stdout)
        self.assertIn("32G Microsoft basic data", r.stdout)


class UsbMscScriptTest(unittest.TestCase):
    def test_preflight_never_unbinds_udc_and_detached_traps_hup(self):
        pre, det = inst.build_msc_enable_scripts("/dev/block/by-name/esp", "/dev/block/by-name/win", msc_only=False)
        self.assertIn("mass_storage.0", pre)
        self.assertIn("/dev/block/by-name/esp", pre)
        self.assertIn("/dev/block/by-name/win", pre)
        self.assertNotIn('> "$CFG/UDC"', pre)
        self.assertIn("trap '' HUP", det)
        self.assertIn('echo "none" > "$CFG/UDC"', det)
        self.assertIn("ln -s \"$M\" \"$ACTIVE_CFG/f2\"", det)
        self.assertIn("MSC_ERR failed linking", det)
        self.assertIn("MSC_DONE", det)
        self.assertNotIn('rm -f "$ACTIVE_CFG"/f*', det)

        _pre2, det_only = inst.build_msc_enable_scripts("/dev/block/sda42", "/dev/block/sda43", msc_only=True)
        self.assertIn('rm -f "$ACTIVE_CFG"/f*', det_only)
        self.assertIn("msc_only=1", det_only)

    def test_whole_device_mkfs_commands(self):
        ntfs_cmd = inst.build_mkfs_ntfs_cmd("/usr/bin/mkfs.ntfs", "/dev/sdb")
        self.assertEqual(ntfs_cmd, ["/usr/bin/mkfs.ntfs", "-F", "-f", "-L", "WIN", "/dev/sdb"])
        fat_cmd = inst.build_mkfs_fat_cmd("/usr/bin/mkfs.fat", "/dev/sda")
        self.assertEqual(fat_cmd, ["/usr/bin/mkfs.fat", "-I", "-F", "32", "-n", "ESP", "/dev/sda"])

    def test_deploy_windows_cleans_temp_mount_dir_when_mount_fails(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmpd:
            fake_esp = os.path.join(tmpd, "esp.img")
            with open(fake_esp, "wb") as f:
                f.write(b"\x00" * 4096)
            win_dir = os.path.join(tmpd, "win_root")
            os.makedirs(win_dir, exist_ok=True)
            created_dirs = []
            real_mkdtemp = tempfile.mkdtemp

            def tracking_mkdtemp(*a, **kw):
                d = real_mkdtemp(*a, **kw)
                if str(kw.get("prefix", "")).startswith("s23_"):
                    created_dirs.append(d)
                return d

            args = mock.Mock(
                win_target=win_dir,
                esp_dir=fake_esp,
                iso=os.path.join(tmpd, "dummy.iso"),
                wim=fake_esp,
                index=1,
                disk_guid=inst.DEFAULT_DISK_GUID,
                bcd_template=None,
                drivers_dir=None,
                fw_dir=None,
            )
            with open(args.iso, "wb") as f:
                f.write(b"iso")

            def fake_check_call(cmd, *a, **kw):
                if cmd and cmd[0] == "mount":
                    raise subprocess.CalledProcessError(32, cmd)
                return 0

            with mock.patch.object(inst, "assert_safe_host_target"), \
                 mock.patch.object(inst, "_probe_fstype", return_value="vfat"), \
                 mock.patch.object(inst.shutil, "which", return_value="/usr/bin/wimlib-imagex"), \
                 mock.patch.object(inst.tempfile, "mkdtemp", side_effect=tracking_mkdtemp), \
                 mock.patch.object(inst.subprocess, "check_call", side_effect=fake_check_call):
                with self.assertRaises(subprocess.CalledProcessError):
                    inst.cmd_deploy_windows(args)

            self.assertEqual(len(created_dirs), 1)
            self.assertFalse(os.path.exists(created_dirs[0]))


class PullFwAndSuperMountTest(unittest.TestCase):
    def test_apnhlos_mount_script_handles_already_mounted_rw_recovery(self):
        sys.path.insert(0, os.path.join(REPO_ROOT, "modem_5g_research"))
        import pull_s23_5g_and_subsys_fw as mdm_pull  # noqa: E402

        script = mdm_pull.build_part_mount_ro_script()
        self.assertIn("mount_ro_or_bind apnhlos /tmp/ap_ro /vendor/firmware_mnt vfat", script)
        self.assertIn('mount -t "$FST" -o ro "$DEV" "$DST"', script)
        self.assertIn('mount --bind "$EX" "$DST"', script)
        self.assertIn('mount --bind "$FB" "$DST"', script)

    def test_parse_vendor_offset_from_super_header_and_mount_script(self):
        hdr = bytearray(4096)
        idx = 4096
        raw = bytearray(8192)
        raw[idx : idx + 4] = b"0PLA"
        hdr_sz = 128
        part_off, part_cnt, part_esz = 0, 2, 52
        ext_off, ext_cnt, ext_esz = 104, 2, 24
        struct.pack_into("<I", raw, idx + 8, hdr_sz)
        struct.pack_into("<3I", raw, idx + 80, part_off, part_cnt, part_esz)
        struct.pack_into("<3I", raw, idx + 92, ext_off, ext_cnt, ext_esz)
        tbl = idx + hdr_sz
        # Partition 0: system_a -> extent 0
        raw[tbl + 0 : tbl + 8] = b"system_a"
        struct.pack_into("<4I", raw, tbl + 36, 0, 0, 1, 0)
        # Partition 1: vendor_a -> extent 1 (sector 20480 -> byte offset 10485760)
        raw[tbl + 52 : tbl + 60] = b"vendor_a"
        struct.pack_into("<4I", raw, tbl + 52 + 36, 0, 1, 1, 0)
        # Extent 0 & Extent 1
        struct.pack_into("<QIQI", raw, tbl + ext_off + 0, 1000, 0, 2048, 0)
        struct.pack_into("<QIQI", raw, tbl + ext_off + 24, 2000, 0, 20480, 0)

        offset = inst.parse_vendor_offset_from_super_header(bytes(raw))
        self.assertEqual(offset, 20480 * 512)

        mnt_script = inst.build_vendor_ro_mount_script(offset)
        self.assertIn(f"losetup -r -o {20480 * 512} /dev/block/loop7 /dev/block/by-name/super", mnt_script)
        self.assertIn("mount -t erofs -o ro /dev/block/loop7 /tmp/v_ro", mnt_script)
        self.assertIn("lptools_new --super /dev/block/by-name/super", mnt_script)
        self.assertIn("VENDOR_RO_OK", mnt_script)


class BcdAndHiveEncodingTest(unittest.TestCase):
    def test_gpt_bcd_locator_layout(self):
        blob = inst.make_gpt_bcd_locator(inst.ESP_PART_GUID, inst.DEFAULT_DISK_GUID)
        self.assertEqual(len(blob), 88)
        self.assertEqual(struct.unpack_from("<I", blob, 16)[0], 6)
        self.assertEqual(struct.unpack_from("<I", blob, 24)[0], 72)
        self.assertEqual(blob[32:48], uuid.UUID(inst.ESP_PART_GUID).bytes_le)
        self.assertEqual(blob[48:56], b"\x00" * 8)
        self.assertEqual(blob[56:72], uuid.UUID(inst.DEFAULT_DISK_GUID).bytes_le)

    def test_badmemorylist_mpss_dsm_pfns(self):
        blob = inst.encode_badmemorylist_pfns()
        expected_pages = inst.MPSS_DSM_END_PFN - inst.MPSS_DSM_START_PFN + 1
        self.assertEqual(expected_pages, 13056)  # 51 MiB @ 4 KiB
        self.assertEqual(len(blob), 104448)
        self.assertEqual(struct.unpack_from("<Q", blob, 0)[0], 0xD4D00)
        self.assertEqual(struct.unpack_from("<Q", blob, len(blob) - 8)[0], 0xD7FFF)

    @unittest.skipUnless(_has_hivex(), "python-hivex only available on Linux")
    def test_hivex_patches_bcd_and_sanpolicy_against_real_hives(self):
        import hivex  # type: ignore

        bcd_tpl = "/mnt/c/Windows/System32/config/BCD-Template"
        if not os.path.isfile(bcd_tpl):
            self.skipTest("BCD-Template not mounted")
        with tempfile.TemporaryDirectory() as tmpd:
            dst = os.path.join(tmpd, "BCD")
            shutil.copy2(bcd_tpl, dst)
            stats = inst.patch_bcd_hive(dst, inst.DEFAULT_DISK_GUID)
            self.assertEqual(stats["bootmgr"], 1)
            self.assertEqual(stats["loaders"], 1)
            self.assertIsNotNone(stats["default_loader"])
            h = hivex.Hivex(dst)
            objs = h.node_get_child(h.root(), "Objects")
            bm = h.node_get_child(objs, inst.BCD_BOOTMGR_GUID)
            elems = h.node_get_child(bm, "Elements")
            _, badmem = inst._hivex_read_value(h, h.node_get_child(elems, "1700000a"), "Element")
            self.assertEqual(len(badmem), 104448)
            _, dev_loc = inst._hivex_read_value(h, h.node_get_child(elems, "11000001"), "Element")
            self.assertEqual(dev_loc, inst.make_gpt_bcd_locator(inst.ESP_PART_GUID, inst.DEFAULT_DISK_GUID))
            _, bm_def = inst._hivex_read_value(h, h.node_get_child(elems, "23000003"), "Element")
            self.assertEqual(bm_def.decode("utf-16-le").rstrip("\x00"), stats["default_loader"])
            ldr_elems = h.node_get_child(h.node_get_child(objs, stats["default_loader"]), "Elements")
            _, ldr_path = inst._hivex_read_value(h, h.node_get_child(ldr_elems, "12000002"), "Element")
            self.assertEqual(ldr_path.decode("utf-16-le").rstrip("\x00"), r"\windows\system32\winload.efi")


if __name__ == "__main__":
    unittest.main()
