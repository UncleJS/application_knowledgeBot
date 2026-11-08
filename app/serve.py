# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Run uvicorn on one dual-stack socket, so the app answers on IPv4 and IPv6.

`uvicorn --host ::` is IPv6-only (asyncio sets IPV6_V6ONLY), and `--host 0.0.0.0` is
IPv4-only, which breaks http://localhost when it resolves to ::1.
"""

import os
import socket

import uvicorn


def dual_stack_socket(port: int) -> socket.socket:
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        addr: tuple = ("::", port)
    except OSError:  # no IPv6 in this network namespace
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        addr = ("0.0.0.0", port)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(addr)
    sock.listen(2048)
    sock.set_inheritable(True)
    return sock


def main() -> None:
    sock = dual_stack_socket(int(os.environ.get("KBOT_PORT", "10010")))
    config = uvicorn.Config("app.main:app", fd=sock.fileno(), proxy_headers=True,
                            forwarded_allow_ips="*")
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
