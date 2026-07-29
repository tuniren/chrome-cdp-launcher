#!/usr/bin/env python3
"""Launch an isolated Chrome instance and expose its CDP endpoint safely."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import select
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterable


DEFAULT_CHROME_PORT = 9222
DEFAULT_PROXY_PORT = 9223
HEADER_LIMIT = 64 * 1024


def detect_lan_ip() -> str:
    """Return the source address the OS would use for an outbound IPv4 route."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 80))
        return sock.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"
    finally:
        sock.close()


def chrome_candidates() -> Iterable[Path]:
    if sys.platform == "win32":
        roots = [
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
            os.environ.get("LOCALAPPDATA"),
        ]
        relatives = [
            Path("Google/Chrome/Application/chrome.exe"),
            Path("Chromium/Application/chrome.exe"),
            Path("Microsoft/Edge/Application/msedge.exe"),
        ]
        for root in roots:
            if root:
                for relative in relatives:
                    yield Path(root) / relative
    elif sys.platform == "darwin":
        yield Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        yield Path("/Applications/Chromium.app/Contents/MacOS/Chromium")
        yield Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge")

    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "microsoft-edge",
        "msedge",
    ):
        found = shutil.which(name)
        if found:
            yield Path(found)


def find_chrome(explicit: str | None = None) -> Path:
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"浏览器不存在: {path}")
        return path

    for candidate in chrome_candidates():
        if candidate.is_file():
            return candidate.resolve()
    raise FileNotFoundError("未找到 Chrome/Chromium/Edge，请使用 --chrome 指定可执行文件")


def default_profile_dir() -> Path:
    return Path.home() / ".chrome-codex-profile"


def is_loopback(host: str) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"}


def replace_websocket_urls(body: bytes, public_host: str, public_port: int) -> bytes:
    text = body.decode("utf-8", errors="replace")
    replacement = f"ws://{public_host}:{public_port}"
    text = re.sub(
        r"ws://(?:127\.0\.0\.1|localhost|\[::1\]):\d+",
        replacement,
        text,
        flags=re.IGNORECASE,
    )
    return text.encode("utf-8")


def read_headers(sock: socket.socket) -> tuple[bytes, bytes]:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data.extend(chunk)
        if len(data) > HEADER_LIMIT:
            raise ValueError("HTTP 请求头过大")
    head, separator, rest = bytes(data).partition(b"\r\n\r\n")
    if not separator:
        raise ValueError("HTTP 请求头不完整")
    return head, rest


def parse_request(head: bytes) -> tuple[str, str, str, list[tuple[str, str]]]:
    lines = head.decode("iso-8859-1").split("\r\n")
    method, target, version = lines[0].split(" ", 2)
    headers = []
    for line in lines[1:]:
        name, separator, value = line.partition(":")
        if not separator:
            raise ValueError("HTTP 请求头格式错误")
        headers.append((name.strip(), value.strip()))
    return method, target, version, headers


def header_value(headers: list[tuple[str, str]], name: str) -> str | None:
    wanted = name.lower()
    for key, value in headers:
        if key.lower() == wanted:
            return value
    return None


def relay_bidirectional(client: socket.socket, upstream: socket.socket) -> None:
    sockets = [client, upstream]
    while sockets:
        readable, _, exceptional = select.select(sockets, [], sockets, 60)
        if exceptional or not readable:
            return
        for source in readable:
            target = upstream if source is client else client
            data = source.recv(64 * 1024)
            if not data:
                return
            target.sendall(data)


class ThreadingCDPProxy(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        upstream: tuple[str, int],
        public_address: tuple[str, int],
    ) -> None:
        self.upstream = upstream
        self.public_address = public_address
        super().__init__(server_address, CDPProxyHandler)


class CDPProxyHandler(socketserver.BaseRequestHandler):
    server: ThreadingCDPProxy

    def handle(self) -> None:
        self.request.settimeout(30)
        try:
            head, initial_body = read_headers(self.request)
            method, target, version, headers = parse_request(head)
            upgrade = (header_value(headers, "Upgrade") or "").lower()
            if upgrade == "websocket":
                self._handle_websocket(method, target, version, headers, initial_body)
            else:
                self._handle_http(method, target, headers, initial_body)
        except (ConnectionError, OSError, ValueError, http.client.HTTPException) as error:
            self._send_error(502, str(error))

    def _handle_websocket(
        self,
        method: str,
        target: str,
        version: str,
        headers: list[tuple[str, str]],
        initial_body: bytes,
    ) -> None:
        upstream_host, upstream_port = self.server.upstream
        lines = [f"{method} {target} {version}"]
        for name, value in headers:
            if name.lower() == "host":
                value = f"{upstream_host}:{upstream_port}"
            lines.append(f"{name}: {value}")
        payload = ("\r\n".join(lines) + "\r\n\r\n").encode("iso-8859-1") + initial_body
        with socket.create_connection(self.server.upstream, timeout=10) as upstream:
            upstream.sendall(payload)
            relay_bidirectional(self.request, upstream)

    def _handle_http(
        self,
        method: str,
        target: str,
        headers: list[tuple[str, str]],
        initial_body: bytes,
    ) -> None:
        content_length = int(header_value(headers, "Content-Length") or "0")
        body = bytearray(initial_body)
        while len(body) < content_length:
            chunk = self.request.recv(min(64 * 1024, content_length - len(body)))
            if not chunk:
                break
            body.extend(chunk)

        upstream_host, upstream_port = self.server.upstream
        forwarded_headers = {
            name: value
            for name, value in headers
            if name.lower()
            not in {
                "accept-encoding",
                "connection",
                "host",
                "proxy-connection",
                "content-length",
            }
        }
        connection = http.client.HTTPConnection(upstream_host, upstream_port, timeout=15)
        try:
            connection.request(
                method,
                target,
                body=bytes(body) if content_length else None,
                headers=forwarded_headers,
            )
            response = connection.getresponse()
            response_body = response.read()
            content_type = response.getheader("Content-Type", "")
            if "json" in content_type or target.startswith("/json"):
                public_host, public_port = self.server.public_address
                response_body = replace_websocket_urls(response_body, public_host, public_port)

            response_headers = [
                (name, value)
                for name, value in response.getheaders()
                if name.lower()
                not in {"connection", "content-length", "content-encoding", "transfer-encoding"}
            ]
            response_headers.extend(
                [("Content-Length", str(len(response_body))), ("Connection", "close")]
            )
            status = f"HTTP/1.1 {response.status} {response.reason}\r\n"
            encoded_headers = "".join(f"{name}: {value}\r\n" for name, value in response_headers)
            self.request.sendall(
                status.encode("iso-8859-1")
                + encoded_headers.encode("iso-8859-1")
                + b"\r\n"
                + response_body
            )
        finally:
            connection.close()

    def _send_error(self, status: int, message: str) -> None:
        body = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
        try:
            self.request.sendall(
                f"HTTP/1.1 {status} Proxy Error\r\n".encode("ascii")
                + b"Content-Type: application/json; charset=utf-8\r\n"
                + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                + body
            )
        except OSError:
            pass


def wait_for_cdp(port: int, timeout: float = 15) -> dict[str, object]:
    url = f"http://127.0.0.1:{port}/json/version"
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                return json.load(response)
        except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
            last_error = error
            time.sleep(0.25)
    raise RuntimeError(f"Chrome CDP 未在 {timeout:g} 秒内就绪: {last_error}")


def launch_chrome(args: argparse.Namespace, chrome: Path) -> subprocess.Popen[bytes]:
    profile = Path(args.profile).expanduser().resolve()
    profile.mkdir(parents=True, exist_ok=True)
    command = [
        str(chrome),
        f"--remote-debugging-port={args.chrome_port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={profile}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        args.url,
    ]
    creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    start_new_session = sys.platform != "win32"
    return subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        start_new_session=start_new_session,
    )


def stop_chrome(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        process.terminate()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="启动隔离的 Chrome，并通过局域网代理暴露 DevTools Protocol。"
    )
    parser.add_argument("--chrome", help="Chrome/Chromium/Edge 可执行文件路径")
    parser.add_argument("--chrome-port", type=int, default=DEFAULT_CHROME_PORT, help="Chrome 本机 CDP 端口")
    parser.add_argument("--proxy-port", type=int, default=DEFAULT_PROXY_PORT, help="远程连接代理端口")
    parser.add_argument(
        "--listen-host",
        default="auto",
        help="代理监听地址；auto 表示自动选择局域网 IPv4，0.0.0.0 表示全部接口",
    )
    parser.add_argument("--public-host", help="写入 CDP WebSocket URL 的客户端可达主机名或 IP")
    parser.add_argument("--profile", default=str(default_profile_dir()), help="隔离用户数据目录")
    parser.add_argument("--url", default="about:blank", help="Chrome 启动后打开的 URL")
    parser.add_argument("--dry-run", action="store_true", help="仅显示解析后的配置，不启动进程")
    parser.add_argument("--leave-browser", action="store_true", help="退出代理时不关闭本次启动的浏览器")
    return parser


def validate_port(port: int, name: str) -> None:
    if not 1 <= port <= 65535:
        raise ValueError(f"{name} 必须在 1 到 65535 之间")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        validate_port(args.chrome_port, "--chrome-port")
        validate_port(args.proxy_port, "--proxy-port")
        if args.chrome_port == args.proxy_port:
            raise ValueError("Chrome 端口与代理端口不能相同")
        chrome = find_chrome(args.chrome)
        detected_ip = detect_lan_ip()
        listen_host = detected_ip if args.listen_host == "auto" else args.listen_host
        public_host = args.public_host or (detected_ip if listen_host == "0.0.0.0" else listen_host)
        if is_loopback(public_host) and not is_loopback(listen_host):
            raise ValueError("对外监听时 --public-host 不能是回环地址")
    except (FileNotFoundError, ValueError) as error:
        print(f"错误: {error}", file=sys.stderr)
        return 2

    print(f"浏览器: {chrome}")
    print(f"配置目录: {Path(args.profile).expanduser().resolve()}")
    print(f"Chrome CDP: http://127.0.0.1:{args.chrome_port}")
    print(f"远程代理: http://{public_host}:{args.proxy_port}")
    if args.dry_run:
        return 0

    process: subprocess.Popen[bytes] | None = None
    proxy: ThreadingCDPProxy | None = None
    try:
        process = launch_chrome(args, chrome)
        version = wait_for_cdp(args.chrome_port)
        proxy = ThreadingCDPProxy(
            (listen_host, args.proxy_port),
            ("127.0.0.1", args.chrome_port),
            (public_host, args.proxy_port),
        )
        thread = threading.Thread(target=proxy.serve_forever, name="cdp-proxy", daemon=True)
        thread.start()

        with urllib.request.urlopen(
            f"http://{public_host}:{args.proxy_port}/json/version", timeout=3
        ) as response:
            proxied = json.load(response)

        print(f"Chrome: {version.get('Browser', 'unknown')}")
        print("状态: 已就绪。按 Ctrl+C 停止。")
        print(f"目标列表: http://{public_host}:{args.proxy_port}/json/list")
        print(f"Browser WebSocket: {proxied.get('webSocketDebuggerUrl', '未返回')}")
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n正在停止代理和 Chrome...")
        return 0
    except (OSError, RuntimeError, urllib.error.URLError, json.JSONDecodeError) as error:
        print(f"启动失败: {error}", file=sys.stderr)
        return 1
    finally:
        if proxy is not None:
            proxy.shutdown()
            proxy.server_close()
        if process is not None and not args.leave_browser:
            stop_chrome(process)


if __name__ == "__main__":
    raise SystemExit(main())
