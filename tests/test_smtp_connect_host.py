"""SMTP: TCP goes to monitoring_smtp_connect_host, TLS name stays smtp_host."""

import socket

import pytest

from nobrainr import monitoring
from nobrainr.config import settings


@pytest.fixture
def smtp_env(monkeypatch):
    monkeypatch.setattr(settings, "monitoring_smtp_host", "mail.example.org")
    monkeypatch.setattr(settings, "monitoring_smtp_connect_host", "10.0.0.1")
    monkeypatch.setattr(settings, "monitoring_smtp_to", "a@example.org")
    monkeypatch.setattr(settings, "monitoring_smtp_from", "b@example.org")
    seen = []

    def fake_create_connection(addr, *a, **kw):
        seen.append(addr)
        raise ConnectionRefusedError("stop here")

    monkeypatch.setattr(socket, "create_connection", fake_create_connection)
    return seen


@pytest.mark.parametrize("port", [587, 465])
def test_socket_goes_to_connect_host(smtp_env, monkeypatch, port):
    monkeypatch.setattr(settings, "monitoring_smtp_port", port)
    with pytest.raises(ConnectionRefusedError):
        monitoring._send_smtp("s", "b")
    assert smtp_env == [("10.0.0.1", port)]


def test_empty_connect_host_uses_smtp_host(smtp_env, monkeypatch):
    monkeypatch.setattr(settings, "monitoring_smtp_connect_host", "")
    monkeypatch.setattr(settings, "monitoring_smtp_port", 587)
    with pytest.raises(ConnectionRefusedError):
        monitoring._send_smtp("s", "b")
    assert smtp_env == [("mail.example.org", 587)]


def test_smtp_generates_date_and_unique_message_id(smtp_env, monkeypatch):
    from email import message_from_string
    from email.utils import parsedate_to_datetime
    from unittest.mock import MagicMock

    server = MagicMock()
    monkeypatch.setattr(monitoring, "_RoutedSMTP_SSL", lambda **kw: server)
    monkeypatch.setattr(settings, "monitoring_smtp_port", 465)
    monitoring._send_smtp("s", "b")
    monitoring._send_smtp("s", "b")
    messages = [message_from_string(call.args[2]) for call in server.sendmail.call_args_list]
    assert len({msg["Message-ID"] for msg in messages}) == 2
    for msg in messages:
        assert parsedate_to_datetime(msg["Date"]).utcoffset().total_seconds() == 0
        assert msg["Message-ID"].startswith("<") and msg["Message-ID"].endswith(">")
        assert "@" in msg["Message-ID"]
