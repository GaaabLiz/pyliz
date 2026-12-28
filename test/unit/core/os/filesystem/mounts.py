from pylizlib.core.os.filesystem.mounts import MountIdentity, _linux_entries, network_share_key


def test_share_keys_preserve_protocol_rules():
    assert network_share_key("CIFS", "//user@HOST/Data/") == network_share_key("smbfs", r"\\host\data")
    assert network_share_key("nfs4", "host:/Data/") == ("nfs", "host:/Data")
    assert network_share_key("apfs", "/dev/Disk") == ("apfs", "/dev/Disk")


def test_mountinfo_decodes_escaped_mountpoints():
    point, source = next(_linux_entries(r"4 2 0:12 / /media/my\040share rw - cifs //server/share rw"))
    assert point.as_posix() == "/media/my share"
    assert source == MountIdentity("cifs", "//server/share")
