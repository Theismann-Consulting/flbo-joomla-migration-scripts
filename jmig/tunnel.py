"""Local port forward over the existing SSH/SFTP connection (like `ssh -L`).

The remote end opens a direct-tcpip channel to (host, port), so the DB hostname is
resolved on the server side. Useful when the database is only reachable from the host.
"""
from __future__ import annotations

import select
import socket
import threading

import logging

import paramiko

# jmig reports channel failures itself; keep paramiko's raw log line out of the output
logging.getLogger("paramiko.transport").addHandler(logging.NullHandler())


class Tunnel:
    def __init__(self, transport: paramiko.Transport, remote_host: str, remote_port: int):
        self.transport = transport
        self.remote = (remote_host, remote_port)
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))  # loopback only, random free port
        self.server.listen(5)
        self.local_port = self.server.getsockname()[1]
        self._stop = threading.Event()
        self._channels: set[paramiko.Channel] = set()
        self._lock = threading.Lock()
        self.closed = False

    def check(self) -> None:
        """Open one channel up front so a forwarding refusal fails loudly and early."""
        try:
            ch = self.transport.open_channel("direct-tcpip", self.remote, ("127.0.0.1", 0), timeout=20)
        except paramiko.ChannelException as exc:
            where = f"{self.remote[0]}:{self.remote[1]}"
            if exc.code == 1:  # SSH_OPEN_ADMINISTRATIVELY_PROHIBITED
                raise SystemExit(
                    f"The SSH server refuses port forwarding ({where}): it is disabled for this account "
                    "(common on SFTP-only plans). Check whether your IONOS plan includes SSH access.")
            raise SystemExit(
                f"Port forwarding is allowed, but the SSH server could not connect to {where} "
                f"({exc.text}). Check JMIG_DB_HOST/JMIG_DB_PORT. If the hostname can't be resolved "
                "server-side (chrooted SFTP sessions often have no DNS), use the DB server's IP address.")
        except paramiko.SSHException as exc:
            raise SystemExit(f"SSH tunnel to {self.remote[0]}:{self.remote[1]} failed: {exc}")
        ch.close()

    def start(self) -> "Tunnel":
        self.check()
        threading.Thread(target=self._accept_loop, daemon=True).start()
        return self

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, addr = self.server.accept()
            except OSError:
                return
            try:
                chan = self.transport.open_channel("direct-tcpip", self.remote, addr, timeout=20)
            except Exception:
                client.close()
                continue
            with self._lock:
                self._channels.add(chan)
            threading.Thread(target=self._pipe, args=(client, chan), daemon=True).start()

    def _pipe(self, sock: socket.socket, chan: paramiko.Channel) -> None:
        try:
            while True:
                r, _, _ = select.select([sock, chan], [], [], 60)
                if sock in r:
                    data = sock.recv(65536)
                    if not data:
                        break
                    chan.sendall(data)
                if chan in r:
                    data = chan.recv(65536)
                    if not data:
                        break
                    sock.sendall(data)
        except Exception:
            # Closing the tunnel mid-transfer surfaces as OSError/ValueError/EOFError/SSHException.
            pass
        finally:
            chan.close()
            sock.close()
            with self._lock:
                self._channels.discard(chan)

    def close(self) -> None:
        """Stop listening and close every forwarded channel. Safe to call twice."""
        if self.closed:
            return
        self.closed = True
        self._stop.set()
        try:
            self.server.close()
        except OSError:
            pass
        with self._lock:
            chans, self._channels = list(self._channels), set()
        for ch in chans:
            try:
                ch.close()
            except Exception:
                pass

    def __enter__(self) -> "Tunnel":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()
