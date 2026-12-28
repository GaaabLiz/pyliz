from pylizlib.core.os.filesystem.mounts import network_share_key


def test_share_keys_preserve_protocol_rules():
    assert network_share_key("CIFS", "//user@HOST/Data/") == network_share_key("smbfs", r"\\host\data")
    assert network_share_key("nfs4", "host:/Data/") == ("nfs", "host:/Data")
    assert network_share_key("apfs", "/dev/Disk") == ("apfs", "/dev/Disk")
