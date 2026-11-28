from __future__ import annotations

import http.client
import logging
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .config import AppConfig
from .m3u import parse_m3u_file, parse_m3u_text
from .models import Stream

log = logging.getLogger(__name__)


def load_remote_urls(cfg: AppConfig) -> list[str]:
    path = cfg.remote_sources_file
    if not path.exists():
        log.warning("远程源列表不存在: %s", path)
        return []
    urls: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(line)
    return urls


def load_local_streams(cfg: AppConfig) -> list[Stream]:
    streams: list[Stream] = []
    d = cfg.local_sources_dir
    if not d.exists():
        return streams
    for p in sorted(d.rglob("*")):
        if p.suffix.lower() not in {".m3u", ".m3u8", ".txt"}:
            continue
        try:
            found = parse_m3u_file(str(p))
            log.info("本地源 %s → %d 条", p.name, len(found))
            streams.extend(found)
        except OSError as e:
            log.warning("读取本地源失败 %s: %s", p, e)
    return streams


def fetch_url_text(
    url: str, timeout: float, user_agent: str, retries: int = 3
) -> str:
    """下载订阅文本，带重试；读取中断时保留已下载的大部分内容。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "*/*",
        },
        method="GET",
    )
    last_error: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                raw = _read_with_deadline(resp, timeout)
                if not raw:
                    raise urllib.error.URLError("empty body")
                expected = resp.headers.get("Content-Length")
                if expected and expected.isdigit() and len(raw) < int(expected) * 0.5:
                    log.warning(
                        "%s 只下载到 %d/%s 字节，内容可能不完整",
                        url, len(raw), expected,
                    )
                return raw.decode(charset, errors="replace")
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as e:
            last_error = e
            if attempt < retries:
                log.warning("第 %d 次拉取失败 %s: %s，重试…", attempt, url, e)
                time.sleep(attempt)
    assert last_error is not None
    raise last_error


def _sock_of(resp):
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    return getattr(raw, "_sock", None)


def _read_with_deadline(resp, timeout: float) -> bytes:
    """分块读取并限制总时长，避免 CDN 慢速滴灌把一次拉取拖成十几分钟。"""
    budget = max(timeout, 8.0) * 3
    deadline = time.monotonic() + budget
    reader = getattr(resp, "read1", None) or resp.read
    sock = _sock_of(resp)
    chunks: list[bytes] = []
    size = 0
    while True:
        remain = deadline - time.monotonic()
        if remain <= 0.05:
            log.warning("下载超过 %.0fs，使用已读取的 %d 字节", budget, size)
            break
        if sock is not None:
            try:
                sock.settimeout(remain)
            except OSError:
                sock = None
        try:
            chunk = reader(65536)
        except http.client.IncompleteRead as e:
            chunks.append(e.partial)
            log.warning("连接提前关闭，已读取 %d 字节", size + len(e.partial))
            break
        except (TimeoutError, OSError) as e:
            log.warning("下载中断（%s），使用已读取的 %d 字节", e, size)
            break
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def collect(cfg: AppConfig) -> list[Stream]:
    """采集远程订阅 + 本地文件中的全部频道流。"""
    streams: list[Stream] = []
    remote_urls = load_remote_urls(cfg)
    log.info("远程订阅 %d 个，开始拉取…", len(remote_urls))

    def _one(url: str) -> list[Stream]:
        try:
            text = fetch_url_text(url, cfg.fetch_timeout_sec, cfg.check.user_agent)
            items = parse_m3u_text(text, source=url)
            log.info("远程 %s → %d 条", url, len(items))
            return items
        except (
            urllib.error.URLError,
            TimeoutError,
            ValueError,
            OSError,
            http.client.HTTPException,
        ) as e:
            log.warning("远程源失败 %s: %s", url, e)
            return []

    if remote_urls:
        with ThreadPoolExecutor(max_workers=min(8, len(remote_urls))) as pool:
            futs = [pool.submit(_one, u) for u in remote_urls]
            for f in as_completed(futs):
                streams.extend(f.result())

    streams.extend(load_local_streams(cfg))
    # 去重 URL，保持首次出现的元数据
    seen: set[str] = set()
    unique: list[Stream] = []
    for s in streams:
        k = s.url.strip()
        if not k or k in seen:
            continue
        seen.add(k)
        unique.append(s)
    http_n = sum(1 for s in unique if s.url.lower().startswith(("http://", "https://")))
    log.info("合计采集 %d 条流（HTTP(S) %d，其它协议 %d）", len(unique), http_n, len(unique) - http_n)
    return unique
