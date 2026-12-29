"""Tests of the MD5 check, on real (small) SAFE products written on disk."""

import hashlib
import logging
import os
import zipfile

import pytest

from s1ifr import check_SAFE_files, sentinel1_pieuvre

SAFE_NAME = (
    "S1C_WV_OCN__2SSV_20261227T051240_20261227T053723_010955_015F2A_0000.SAFE"
)
FILES = {
    # binary content which is not valid UTF-8
    "measurement/s1c-wv1-ocn-vv-001.nc": b"\x89HDF\r\n\x1a\n\xff\xfe" * 500,
    "measurement/s1c-wv2-ocn-vv-002.nc": b"\x00\x01\x02\xff" * 700,
    "support/s1-level-2-ocn.xsd": b"<schema/>\n",
}


def write_manifest(safe, checksums):
    streams = "".join(
        f'<dataObject><byteStream><fileLocation href="./{name}"/>'
        f"{checksum}</byteStream></dataObject>"
        for name, checksum in checksums.items()
    )
    (safe / "manifest.safe").write_text(
        f"<XFDU><dataObjectSection>{streams}</dataObjectSection></XFDU>"
    )


def md5_tag(content):
    md5 = hashlib.md5(content).hexdigest()
    return f'<checksum checksumName="MD5">{md5}</checksum>'


def make_safe(parent):
    safe = parent / SAFE_NAME
    for name, content in FILES.items():
        path = safe / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    (safe / "preview").mkdir()
    write_manifest(safe, {n: md5_tag(c) for n, c in FILES.items()})
    return safe


@pytest.fixture
def safe(tmp_path):
    return make_safe(tmp_path)


def alter(path):
    """change one byte, same size"""
    content = bytearray(path.read_bytes())
    content[-1] ^= 0xFF
    path.write_bytes(bytes(content))


def truncate(path):
    path.write_bytes(path.read_bytes()[:-10])


MEASUREMENT = "measurement/s1c-wv2-ocn-vv-002.nc"


def test_compute_md5_by_blocks(tmp_path):
    content = bytes(range(256)) * 10
    path = tmp_path / "data.bin"
    path.write_bytes(content)
    expected = hashlib.md5(content).hexdigest()
    assert check_SAFE_files.compute_md5(path) == expected
    assert check_SAFE_files.compute_md5(path, block_size=7) == expected


def test_checksum_valid_safe(safe):
    assert check_SAFE_files.exploit_check_sum(str(safe)) is True


def test_checksum_upper_case_and_spaces(safe):
    write_manifest(
        safe,
        {
            n: f'<checksum checksumName="MD5"> {hashlib.md5(c).hexdigest().upper()} </checksum>'
            for n, c in FILES.items()
        },
    )
    assert check_SAFE_files.exploit_check_sum(str(safe)) is True


@pytest.mark.parametrize("damage", [alter, truncate, os.remove])
def test_checksum_damaged_file(safe, damage, caplog):
    damage(safe / MEASUREMENT)
    with caplog.at_level(logging.ERROR):
        assert check_SAFE_files.exploit_check_sum(str(safe)) is False
    # the faulty file is named, and only this one
    assert len(caplog.records) == 1
    assert MEASUREMENT in caplog.text


def test_checksum_entry_without_md5_does_not_shift_the_others(safe):
    tags = {n: md5_tag(c) for n, c in FILES.items()}
    tags["measurement/s1c-wv1-ocn-vv-001.nc"] = ""
    write_manifest(safe, tags)
    assert check_SAFE_files.exploit_check_sum(str(safe)) is True
    alter(safe / MEASUREMENT)
    assert check_SAFE_files.exploit_check_sum(str(safe)) is False


def test_checksum_read_error_is_not_a_corruption(safe, monkeypatch):
    def io_error(*args, **kwargs):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(check_SAFE_files, "compute_md5", io_error)
    with pytest.raises(OSError):
        check_SAFE_files.exploit_check_sum(str(safe))


@pytest.mark.parametrize("enable_checksum", [True, False])
def test_safe_checker_altered_file(safe, tmp_path, enable_checksum):
    alter(safe / MEASUREMENT)
    result = check_SAFE_files.safe_checker(
        str(safe),
        logpath=str(tmp_path / "log.txt"),
        enable_checksum=enable_checksum,
        security_time=0,
    )
    # the structure checks alone do not see the corruption
    assert result is not enable_checksum


@pytest.fixture
def spool(tmp_path, monkeypatch):
    """isolated spool / archive / quarantine directories"""
    dirs = {n: tmp_path / n for n in ("spool", "archive", "quarantine")}
    for path in dirs.values():
        path.mkdir()
    module = "s1ifr.sentinel1_pieuvre."
    monkeypatch.setattr(
        module + "load_config",
        lambda **kw: {"paths": {"scratch": {"satwave": str(tmp_path)}}},
    )
    monkeypatch.setattr(
        module + "which_archive_dir", lambda *a, **kw: str(dirs["archive"])
    )
    monkeypatch.setattr(
        module + "which_spool_dir", lambda *a, **kw: str(dirs["spool"])
    )
    monkeypatch.setattr(
        module + "product_is_present_at_ifremer",
        lambda *a, **kw: (True, None, None),
    )
    monkeypatch.setattr(module + "check_duplicate", lambda *a, **kw: 0)
    monkeypatch.setattr(module + "time.sleep", lambda s: None)
    monkeypatch.setattr(
        "s1ifr.quarantine_management.whichquarantinedir",
        lambda **kw: str(dirs["quarantine"]),
    )
    return dirs


def sort(path, enable_checksum):
    flag, _ = sentinel1_pieuvre.sort_one_safe(
        str(path),
        config_path="unused.yml",
        security_second=0,
        enable_checksum=enable_checksum,
    )
    return flag


def names(directory):
    return sorted(p.name for p in directory.iterdir())


@pytest.mark.parametrize("enable_checksum", [True, False])
def test_sort_valid_safe(spool, enable_checksum):
    safe = make_safe(spool["spool"])
    assert sort(safe, enable_checksum) == sentinel1_pieuvre.NORMAL
    assert names(spool["archive"]) == [SAFE_NAME]
    assert names(spool["quarantine"]) == []


def test_sort_altered_safe_with_checksum(spool):
    safe = make_safe(spool["spool"])
    alter(safe / MEASUREMENT)
    assert sort(safe, True) == sentinel1_pieuvre.QUARANTINED
    assert names(spool["archive"]) == []
    assert names(spool["quarantine"]) == [SAFE_NAME]
    assert names(spool["spool"]) == []


def test_sort_read_error_keeps_the_safe(spool, monkeypatch):
    def io_error(*args, **kwargs):
        raise OSError(5, "Input/output error")

    safe = make_safe(spool["spool"])
    monkeypatch.setattr(check_SAFE_files, "compute_md5", io_error)
    assert sort(safe, True) == sentinel1_pieuvre.FAILED
    assert safe.is_dir()
    assert names(spool["archive"]) == []
    assert names(spool["quarantine"]) == []


def make_zip(spool, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    safe = make_safe(source)
    path = spool["spool"] / (SAFE_NAME + ".zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(f"{SAFE_NAME}/preview/", "")
        for file in sorted(safe.rglob("*")):
            if file.is_file():
                zf.write(file, file.relative_to(source))
    return path


def test_sort_valid_zip(spool, tmp_path):
    path = make_zip(spool, tmp_path)
    assert sort(path, True) == sentinel1_pieuvre.NORMAL
    assert names(spool["archive"]) == [SAFE_NAME]
    assert names(spool["spool"]) == []


def test_sort_zip_with_bad_crc(spool, tmp_path):
    """quarantined even without the MD5 check, nothing left in the spool"""
    path = make_zip(spool, tmp_path)
    content = path.read_bytes()
    # last file of the zip: all the others are extracted before the error
    last = FILES["support/s1-level-2-ocn.xsd"]
    assert content.count(last) == 1
    path.write_bytes(content.replace(last, last[::-1]))
    assert sort(path, False) == sentinel1_pieuvre.QUARANTINED
    assert names(spool["archive"]) == []
    assert names(spool["quarantine"]) == [path.name]
    assert names(spool["spool"]) == []


def test_sort_zip_disk_full_keeps_the_zip(spool, tmp_path, monkeypatch):
    path = make_zip(spool, tmp_path)
    (spool["spool"] / SAFE_NAME).mkdir()  # partial extraction

    def disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(zipfile.ZipFile, "extractall", disk_full)
    assert sort(path, False) == sentinel1_pieuvre.FAILED
    assert names(spool["spool"]) == [path.name]
    assert names(spool["archive"]) == []
    assert names(spool["quarantine"]) == []


def test_main_checksum_option(monkeypatch):
    calls = []
    monkeypatch.setattr(
        sentinel1_pieuvre,
        "sort_one_safe",
        lambda *a, **kw: (
            calls.append(kw["enable_checksum"])
            or (sentinel1_pieuvre.NORMAL, 0)
        ),
    )
    for extra in ([], ["--checksum"]):
        monkeypatch.setattr(
            "sys.argv", ["archivesafe", "--input-safe", "x.SAFE", *extra]
        )
        sentinel1_pieuvre.main()
    assert calls == [False, True]
