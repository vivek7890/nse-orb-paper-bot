"""Test package.

Importing this package installs a hard network guard: any attempt to open a
socket connection or resolve a hostname during the test run raises
``RuntimeError``. This proves the suite is fully offline.
"""

import socket


class NetworkAccessBlocked(RuntimeError):
    pass


def _blocked(*_args, **_kwargs):
    raise NetworkAccessBlocked("network access is forbidden in the offline test suite")


socket.socket.connect = _blocked  # type: ignore[method-assign]
socket.socket.connect_ex = _blocked  # type: ignore[method-assign]
socket.create_connection = _blocked  # type: ignore[assignment]
socket.getaddrinfo = _blocked  # type: ignore[assignment]
