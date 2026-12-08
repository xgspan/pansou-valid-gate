#!/usr/bin/env python3
"""PanSou 有效链接前置网关 (pansou-valid-gate)

作用
----
挂在 PanSou 前面，只对「带 Bearer 令牌」的调用（QQ 机器人）生效：

    搜索 -> 只保留前 N 条夸克链接，逐条送 PanSou 的 /api/check/links 检测，
            只把「链接有效」的返回；失效的直接丢掉。

网页等其他调用（不带 Bearer）原样透传，行为和直接访问 PanSou 完全一致。

设计要点
--------
* 只依赖 Python 标准库，内存占用 ~25MB。
* 只检测前 MAX_CHECK 条，凑够 RETURN_VALID 条就停，绝不全量校验。
* 检测结果由 PanSou 自己缓存（24h），本服务不重复建缓存。
* 检测服务不可用时 fail-open：原样返回，不让机器人整条链路挂掉。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _env_str(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env_str(name, str(default)))
    except ValueError:
        return default


UPSTREAM = _env_str("UPSTREAM", "http://127.0.0.1:8888").rstrip("/")
UPSTREAM_AUTH = _env_str("UPSTREAM_AUTH", "")  # user:pass，可选
LISTEN_HOST = _env_str("LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = _env_int("LISTEN_PORT", 8899)
GATE_TOKEN = _env_str("GATE_TOKEN", "")  # 机器人用的 Bearer 令牌
RETURN_VALID = _env_int("RETURN_VALID", 5)  # 最终最多返回几条有效链接
MAX_CHECK = _env_int("MAX_CHECK", 18)  # 最多送检几条
CHUNK_SIZE = max(1, _env_int("CHUNK_SIZE", 6))  # 每批送检几条
TOTAL_BUDGET = float(_env_int("TOTAL_BUDGET", 20))  # 检测总时间预算（秒）
CHECK_TYPES = {
    t.strip() for t in _env_str("CHECK_TYPES", "quark").split(",") if t.strip()
}
SEARCH_TIMEOUT = float(_env_int("SEARCH_TIMEOUT", 30))
CHECK_TIMEOUT = float(_env_int("CHECK_TIMEOUT", 20))

_lock = threading.Lock()


def log(msg: str) -> None:
    sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    sys.stderr.flush()


def _http(url: str, *, method: str = "GET", body: bytes | None = None,
          headers: dict[str, str] | None = None, timeout: float = 30.0):
    req = urllib.request.Request(url, data=body, method=method)
    if UPSTREAM_AUTH:
        import base64

        token = base64.b64encode(UPSTREAM_AUTH.encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read(), dict(resp.headers)


def check_links(items: list[dict], timeout: float) -> dict[str, str] | None:
    """返回 {url: state}；失败返回 None。"""
    if not items:
        return {}
    payload = json.dumps({"items": items}, ensure_ascii=False).encode()
    try:
        status, raw, _ = _http(
            f"{UPSTREAM}/api/check/links",
            method="POST",
            body=payload,
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"[check] 请求失败: {exc}")
        return None
    if status != 200:
        log(f"[check] 上游状态码 {status}")
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        log("[check] 响应不是 JSON")
        return None
    out: dict[str, str] = {}
    for row in data.get("results") or []:
        url = (row.get("url") or "").strip()
        if url:
            out[url] = (row.get("state") or "uncertain").strip()
    return out


def filter_quark(data: dict) -> dict:
    """把 data.merged_by_type.quark 换成「检测有效」的那几条。

    分批送检：每批 CHUNK_SIZE 条，凑够 RETURN_VALID 条或超过总截止时间就停，
    所以最坏情况也不会把整批链接全测一遍。
    """
    merged = data.get("merged_by_type")
    if not isinstance(merged, dict):
        return data

    deadline = time.monotonic() + TOTAL_BUDGET

    for dtype in CHECK_TYPES:
        items = merged.get(dtype)
        if not isinstance(items, list) or not items:
            continue

        # 按 url 去重，保持原顺序（PanSou 已按时间倒序）
        seen: set[str] = set()
        candidates: list[dict] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            url = (it.get("url") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            candidates.append(it)
            if len(candidates) >= MAX_CHECK:
                break

        keep: list[dict] = []
        checked = 0
        failed = 0
        for start in range(0, len(candidates), CHUNK_SIZE):
            if len(keep) >= RETURN_VALID:
                break
            left = deadline - time.monotonic()
            if left <= 1.0:
                log(f"[filter] {dtype}: 时间预算用完，停止送检")
                break
            chunk = candidates[start:start + CHUNK_SIZE]
            states = check_links(
                [{"disk_type": dtype, "url": it["url"].strip(),
                  "password": it.get("password") or ""} for it in chunk],
                timeout=min(CHECK_TIMEOUT, left),
            )
            if states is None:
                failed += len(chunk)
                continue
            checked += len(chunk)
            for it in chunk:
                if states.get(it["url"].strip()) == "ok" and len(keep) < RETURN_VALID:
                    keep.append(it)

        if failed and not checked:  # 一条都没测成 -> fail-open
            log(f"[filter] 检测不可用，{dtype} 原样返回")
            continue

        merged[dtype] = keep
        log(f"[filter] {dtype}: 送检 {checked}，有效 {len(keep)}，失败 {failed}")

    total = 0
    for v in merged.values():
        if isinstance(v, list):
            total += len(v)
    data["total"] = total
    return data


class Handler(BaseHTTPRequestHandler):
    server_version = "pansou-valid-gate"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音默认访问日志
        pass

    # ---------- 内部 ----------
    def _should_filter(self) -> bool:
        """判断这次请求要不要过滤。

        * UA 像 python/httpx（QQ 机器人、脚本）-> 过滤
        * 带匹配的 Bearer 令牌 -> 过滤
        * 其余（浏览器网页）-> 原样透传
        """
        ua = (self.headers.get("User-Agent") or "").lower()
        if "httpx" in ua or ua.startswith("python"):
            return True
        authz = self.headers.get("Authorization", "")
        if authz.lower().startswith("bearer "):
            token = authz[7:].strip()
            if not GATE_TOKEN:
                return bool(token)
            return token == GATE_TOKEN
        return False

    def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def _proxy_search(self, method: str, body: bytes) -> None:
        url = f"{UPSTREAM}{self.path}"
        try:
            status, raw, headers = _http(
                url, method=method, body=body or None,
                headers={"Content-Type": self.headers.get("Content-Type", "application/json")},
                timeout=SEARCH_TIMEOUT,
            )
        except urllib.error.HTTPError as exc:
            self._send(exc.code, exc.read() or b"{}")
            return
        except Exception as exc:  # noqa: BLE001
            log(f"[search] 上游失败: {exc}")
            self._send(502, json.dumps({"code": -1, "message": "upstream unreachable"}).encode())
            return

        if not self._should_filter():
            self._send(status, raw)
            return

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            self._send(status, raw)
            return
        data = payload.get("data")
        if not isinstance(data, dict):
            self._send(status, raw)
            return

        try:
            filter_quark(data)
        except Exception as exc:  # noqa: BLE001
            log(f"[filter] 异常，原样返回: {exc}")
            self._send(status, raw)
            return

        out = json.dumps(payload, ensure_ascii=False).encode()
        self._send(status, out)

    # ---------- 路由 ----------
    def do_GET(self):  # noqa: N802
        if self.path == "/health":
            self._send(200, b'{"status":"ok"}')
            return
        if self.path.startswith("/api/search"):
            self._proxy_search("GET", b"")
            return
        self._send(404, b'{"message":"not found"}')

    def do_POST(self):  # noqa: N802
        if self.path.startswith("/api/search"):
            self._proxy_search("POST", self._read_body())
            return
        self._send(404, b'{"message":"not found"}')


def main() -> None:
    log(f"启动: 监听 {LISTEN_HOST}:{LISTEN_PORT} -> 上游 {UPSTREAM}")
    log(f"配置: 检测类型={sorted(CHECK_TYPES)} 返回={RETURN_VALID} 最多送检={MAX_CHECK} 每批={CHUNK_SIZE} 预算={TOTAL_BUDGET}s")
    if not GATE_TOKEN:
        log("警告: 未设置 GATE_TOKEN，任何 Bearer 都会走过滤")
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
