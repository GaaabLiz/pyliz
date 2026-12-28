from pylizlib.core.os import system


def test_machine_identifier_uses_native_value(monkeypatch):
    monkeypatch.setattr(system.sys, "platform", "darwin")
    monkeypatch.setattr(system, "_macos_host_id", lambda: " ABC123 ")
    assert system.machine_identifier() == "ABC123"
