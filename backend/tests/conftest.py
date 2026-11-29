from ipaddress import ip_address
import socket

import pytest

from danmaku import main
from danmaku.adapters.credentials import MemoryCredentialStore


def _check_loopback(host):
    if host is None or host in {"localhost", b"localhost"}:
        return
    if isinstance(host, bytes):
        host = host.decode("ascii")
    try:
        if ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    pytest.fail("Tests must inject a mock transport for requests outside loopback")


@pytest.fixture(autouse=True)
def isolate_platform_access(monkeypatch):
    monkeypatch.setattr(main, "WindowsCredentialStore", lambda *_args: MemoryCredentialStore())
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo

    def guarded_connect(sock, address):
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            _check_loopback(address[0])
        return connect(sock, address)

    def guarded_connect_ex(sock, address):
        if sock.family in {socket.AF_INET, socket.AF_INET6}:
            _check_loopback(address[0])
        return connect_ex(sock, address)

    def guarded_getaddrinfo(host, *args, **kwargs):
        _check_loopback(host)
        return getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)
