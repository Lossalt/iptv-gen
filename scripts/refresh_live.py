#!/usr/bin/env python3
"""刷新播放列表：只对模板频道候选流做探测，结果复制为仓库根 live.m3u。

用法（在仓库根目录）：
    python3 scripts/refresh_live.py            # 全量：采集 → 探测 → 校验 → 出片
    python3 scripts/refresh_live.py --from-report   # 复用 output/check-report.json，跳过联网探测
    python3 scripts/refresh_live.py --no-verify     # 跳过 ffprobe 深度校验

比 `python3 -m iptv_gen run` 快得多：采集到的全量流只做模板匹配，
不探测无关频道；适合每天/每周定时刷新订阅文件。
"""
from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from iptv_gen.alias import load_alias_map  # noqa: E402
from iptv_gen.check import probe_stream  # noqa: E402
from iptv_gen.models import ProbeResult, Stream  # noqa: E402
from iptv_gen.collect import collect  # noqa: E402
from iptv_gen.config import AppConfig  # noqa: E402
from iptv_gen.generate import write_outputs  # noqa: E402
from iptv_gen.normalize import group_channels, sort_channels  # noqa: E402
from iptv_gen.rank import build_ranked_items  # noqa: E402
from iptv_gen.template import apply_template, load_template  # noqa: E402

# 短视频 / 点播 CDN：HTTP 探测也会返回 200，但内容不是直播频道，必须排掉。
VOD_HOST_MARKERS = (
    "kwimgs.com",
    "kuaishou",
    "douyinvod",
    "douyin",
    "ixigua",
    "hdslb.com",
    "bilivideo",
    "youku",
    "iqiyi",
    "v.qq.com",
    "v.mgtv.com",
    "yximgs.com",
    "tiktokcdn",
    "snssdk",
)

# 部分发行版自带的 ffprobe 缺 libOpenCL 符号，这里给出可用的库目录候选。
FFPROBE_LIB_HINTS = ("/opt/ovms-2026.3.0/lib",)

# 官方/直连 CDN：不经过转售跳转，播放器兼容性最好，排在前面。
OFFICIAL_HOST_MARKERS = (
    "cztv.com",
    "hebtv.com",
    "bestv.cn",
    "zohi.tv",
    "mgtv.com",
    "hunantv.com",
    "cctv.com",
    "cctv.cn",
    "wasu.cn",
    "kankanews.com",
    "migu.cn",
    "cmvideo.cn",
    "chinaunicom",
    "chinamobile",
    "chinatelecom",
)

# 手工确认可用、需要固定优先的源（频道名 → 地址）。同样要过解码校验，失效会被自动剔除。
PINNED_SOURCES: dict[str, list[str]] = {
    "湖南卫视": [
        "http://hlsal-ldvt.qing.mgtv.com/nn_live/nn_x64/dWlwPTEyNy4wLjAuMSZ1aWQ9cWluZy1jbXMmbm5fdGltZXpvbmU9OCZjZG5leF9pZD1hbF9obHNfbGR2dCZ1dWlkPTliODY4NmU5ZTM2YzYwMmMmZT02OTE0NjA0JnY9MSZpZD1ITldTWkdTVCZzPTcwN2RiYTc2YzJjNmJmMTQ4MmUyZGYzOWU2NWM3YWFi/HNWSZGST.m3u8",
    ],
}


def is_vod_url(url: str) -> bool:
    low = url.lower()
    return any(marker in low for marker in VOD_HOST_MARKERS)


def probe_bounded(streams, cfg, chunk: int = 120, chunk_timeout: float = 90.0):
    """分块探测并给整块设总时限；超时的流直接判死，避免个别慢速源拖住整轮。"""
    results: dict[str, ProbeResult] = {}
    total = len(streams)
    for start in range(0, total, chunk):
        part = streams[start:start + chunk]
        pool = ThreadPoolExecutor(max_workers=max(1, cfg.concurrency))
        futs = {pool.submit(probe_stream, s, cfg): s for s in part}
        try:
            for fut in as_completed(futs, timeout=chunk_timeout):
                s = futs[fut]
                try:
                    results[s.url] = fut.result()
                except Exception as e:  # noqa: BLE001
                    results[s.url] = ProbeResult(url=s.url, online=False, error=str(e))
        except FutureTimeout:
            for fut, s in futs.items():
                if s.url not in results:
                    results[s.url] = ProbeResult(url=s.url, online=False, error="probe timeout")
            logging.warning("本块超时，跳过剩余 %d 条", sum(1 for s in part if s.url not in results))
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        online = sum(1 for r in results.values() if r.online)
        print(f"探测进度 {min(start + chunk, total)}/{total}，可用 {online}", flush=True)
    return results


def load_probes_from_report(path: Path) -> dict[str, ProbeResult]:
    """把上一轮 check-report.json 的探测结果读回来，避免重复联网探测。"""
    if not path.exists():
        raise SystemExit(f"找不到报告：{path}，去掉 --from-report 重新探测")
    data = json.loads(path.read_text(encoding="utf-8"))
    fields = {f.name for f in dataclasses.fields(ProbeResult)}
    probes: dict[str, ProbeResult] = {}
    for row in data.get("streams", []):
        kwargs = {k: v for k, v in row.items() if k in fields}
        if "url" not in kwargs:
            continue
        pr = ProbeResult(**kwargs)
        probes[pr.url] = pr
    return probes


def _ffprobe_env() -> dict[str, str]:
    """ffprobe 能跑就直接用；跑不起来时依次试候选库目录。"""
    env = dict(os.environ)
    if shutil.which("ffprobe") is None:
        return env
    try:
        if subprocess.run(["ffprobe", "-version"], capture_output=True, timeout=10, env=env).returncode == 0:
            return env
    except Exception:  # noqa: BLE001
        pass
    for hint in FFPROBE_LIB_HINTS:
        if Path(hint, "libOpenCL.so.1").exists():
            env["LD_LIBRARY_PATH"] = hint
            break
    return env


VIDEO_SIZE_RE = re.compile(r"Video: [^,]*.*?,\s*(\d{2,4})x(\d{2,4})")


def verify_decode(url: str, env: dict[str, str], frames: int = 30, timeout: float = 30.0):
    """实际解码若干帧：能连续出画面才算真能播。返回 (ok, 秒, 宽, 高, 错误)。"""
    cmd = [
        "ffmpeg", "-hide_banner", "-v", "info",
        "-rw_timeout", "8000000",
        "-i", url, "-frames:v", str(frames), "-f", "null", "-",
    ]
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, timeout, None, None, "decode timeout"
    except Exception as exc:  # noqa: BLE001
        return False, 0.0, None, None, f"ffmpeg error: {exc}"
    elapsed = round(time.monotonic() - t0, 2)
    err = proc.stderr or ""
    if proc.returncode != 0:
        lines = [ln for ln in err.strip().splitlines() if ln.strip()]
        return False, elapsed, None, None, (lines[-1][:120] if lines else "decode failed")
    match = VIDEO_SIZE_RE.search(err)
    width = int(match.group(1)) if match else None
    height = int(match.group(2)) if match else None
    return True, elapsed, width, height, None


def decode_bounded(urls, workers: int = 12, timeout: float = 30.0):
    """并发跑真解码校验，返回 {url: (ok, 秒, 宽, 高, 错误)}。"""
    env = _ffprobe_env()
    results = {}
    total = len(urls)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(verify_decode, u, env, 30, timeout): u for u in urls}
        for i, fut in enumerate(as_completed(futs), 1):
            u = futs[fut]
            try:
                results[u] = fut.result()
            except Exception as exc:  # noqa: BLE001
                results[u] = (False, 0.0, None, None, str(exc))
            if i % 40 == 0:
                print(f"解码校验 {i}/{total}", flush=True)
    return results


def _retest(url: str, env: dict[str, str], attempts: int, frames: int, timeout: float):
    """同一条源连测若干次：返回 (url, 成功次数, 最快起播秒数)。"""
    oks = []
    for _ in range(attempts):
        ok, secs, _w, _h, _err = verify_decode(url, env, frames, timeout)
        if ok:
            oks.append(secs)
    return url, len(oks), (min(oks) if oks else 99.0)


def stabilize(items, workers: int = 12, attempts: int = 2, frames: int = 5,
              timeout: float = 25.0, head: int = 3):
    """对每个频道前几条源连测：两次都过的排最前，一次过的其次，两次都失败的直接剔除。"""
    env = _ffprobe_env()
    urls = []
    for _ch, ranked in items:
        urls.extend(p.url for p in ranked[:head] if p.online)
    urls = list(dict.fromkeys(urls))
    stats: dict[str, tuple[int, float]] = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = [pool.submit(_retest, u, env, attempts, frames, timeout) for u in urls]
        for i, fut in enumerate(as_completed(futs), 1):
            u, count, secs = fut.result()
            stats[u] = (count, secs)
            if i % 30 == 0:
                print(f"稳定性复测 {i}/{len(urls)}", flush=True)
    out = []
    dropped = 0
    for ch, ranked in items:
        def key(p: ProbeResult):
            count, secs = stats.get(p.url, (-1, 99.0))
            return (-count, secs)
        keep = []
        for p in ranked:
            count, secs = stats.get(p.url, (-1, 99.0))
            if count == 0:
                p.online = False
                p.error = "unstable: 连测两次都失败"
                dropped += 1
                continue
            keep.append(p)
        out.append((ch, sorted(keep, key=key)))
    print(f"稳定性复测 {len(urls)} 条，剔除 {dropped} 条不稳定源", flush=True)
    return out


def redirect_map(urls, workers: int = 16) -> dict[str, str]:
    """取不跟随跳转的 HTTP 状态码：200=直连，30x=先跳转（部分播放器会失败）。"""
    def one(u: str):
        try:
            proc = subprocess.run(
                ["curl", "-s", "-m", "10", "-o", "/dev/null", "-D", "-",
                 "-A", "VLC/3.0.20 LibVLC/3.0.20", u],
                capture_output=True, text=True, timeout=15,
            )
        except Exception:  # noqa: BLE001
            return u, "ERR"
        match = re.search(r"^HTTP/\S+\s+(\d{3})", proc.stdout, re.M)
        return u, match.group(1) if match else "ERR"

    out: dict[str, str] = {}
    urls = list(urls)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for u, code in pool.map(one, urls):
            out[u] = code
    return out


PINNED_URLS = {u for urls in PINNED_SOURCES.values() for u in urls}


def prepend_pinned(live_path: Path) -> int:
    """把固定源插到对应频道的第一条：播放器从第一条开始播，确保先试最可靠的源。"""
    if not PINNED_SOURCES:
        return 0
    env = _ffprobe_env()
    text = live_path.read_text(encoding="utf-8").splitlines()
    inserted = 0
    for name, urls in PINNED_SOURCES.items():
        ok_urls = []
        for url in urls:
            if url in text:
                ok_urls.append(url)
                continue
            ok, secs, _w, _h, err = verify_decode(url, env)
            if ok:
                print(f"固定源可用 {name}（解码 {secs}s）", flush=True)
                ok_urls.append(url)
            else:
                print(f"固定源失效 {name}: {err}", flush=True)
        if not ok_urls:
            continue
        for idx, line in enumerate(text):
            if line.startswith("#EXTINF") and line.rsplit(",", 1)[-1].strip() == name:
                block = []
                for url in ok_urls:
                    block.append(line)
                    block.append(url)
                text[idx:idx] = block
                inserted += len(block)
                break
    if inserted:
        live_path.write_text("\n".join(text) + "\n", encoding="utf-8")
    return inserted


def inject_pinned(channels, probes) -> int:
    """把 PINNED_SOURCES 里的源挂到对应频道最前面（仍要过解码校验）。"""
    by_name = {ch.name.strip(): ch for ch in channels}
    added = 0
    for name, urls in PINNED_SOURCES.items():
        ch = by_name.get(name)
        if ch is None:
            candidates = [c.name for c in channels if name[:2] in c.name]
            print(f"⚠️ 固定源频道「{name}」未匹配到，相近频道：{candidates}")
            continue
        for url in urls:
            if any(s.url == url for s in ch.streams):
                continue
            ch.add_stream(Stream(url=url, name=name, group=ch.group, logo=ch.logo, source="pinned"))
            probes.setdefault(url, ProbeResult(url=url, online=True, http_status=200, protocol="hls"))
            added += 1
    if added:
        print(f"注入固定源 {added} 条")
    return added


def source_order(probes_ranked, status: dict[str, str], elapsed: dict[str, float]):
    """排序键：官方直连 > 直连 > 跳转源；同类里按起播耗时。"""
    def key(p: ProbeResult):
        if p.url in PINNED_URLS:
            return (-1, -1, 0.0, -(p.speed_mbps or 0.0))
        url = p.url.lower()
        official = 0 if any(marker in url for marker in OFFICIAL_HOST_MARKERS) else 1
        direct = 0 if status.get(p.url) == "200" else 1
        return (official, direct, elapsed.get(p.url, 99.0), -(p.speed_mbps or 0.0))
    return key


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )
    from_report = "--from-report" in sys.argv
    skip_verify = "--no-verify" in sys.argv

    cfg = AppConfig.load(ROOT / "config" / "config.json")
    streams = collect(cfg)
    alias_map = load_alias_map(cfg.alias_file if cfg.open_alias else None)
    template = load_template(cfg.template_file if cfg.open_template else None)
    channels = sort_channels(group_channels(streams, alias_map=alias_map))
    channels = apply_template(channels, template, alias_map)
    wanted = [s for ch in channels for s in ch.streams]
    vod = [s for s in wanted if is_vod_url(s.url)]
    if vod:
        wanted = [s for s in wanted if not is_vod_url(s.url)]
        print(f"排除点播/短视频 CDN 流 {len(vod)} 条")
    print(f"候选频道 {len(channels)} 个，待探测流 {len(wanted)} 条")

    if from_report:
        cached = load_probes_from_report(cfg.output_dir / cfg.output_report)
        probes = {s.url: cached[s.url] for s in wanted if s.url in cached}
        print(f"复用探测结果 {len(probes)} 条（其余 {len(wanted) - len(probes)} 条未探测，不参与）")
    else:
        probes = probe_bounded(wanted, cfg.check)

    elapsed: dict[str, float] = {}
    status: dict[str, str] = {}
    if not skip_verify:
        online_urls = [u for u, p in probes.items() if p.online]
        checks = decode_bounded(online_urls, workers=max(4, min(16, cfg.check.concurrency)), timeout=30.0)
        dropped = 0
        for url, (ok, secs, width, height, err) in checks.items():
            p = probes[url]
            if ok:
                elapsed[url] = secs
                if width:
                    p.width = width
                if height:
                    p.height = height
                continue
            p.online = False
            p.error = f"decode: {err}" if err else "decode failed"
            dropped += 1
        print(f"真解码校验 {len(checks)} 条，剔除 {dropped} 条")

    items = build_ranked_items(channels, probes, cfg.rank)
    if not skip_verify:
        items = stabilize(items, workers=max(4, min(16, cfg.check.concurrency)))
        live_urls = [p.url for _ch, ranked in items for p in ranked]
        status = redirect_map(live_urls)
        items = [(ch, sorted(ranked, key=source_order(None, status, elapsed)))
                 for ch, ranked in items]
        direct = sum(1 for code in status.values() if code == "200")
        print(f"播放地址直连 {direct} 条 / 需跳转 {len(status) - direct} 条")
    paths = write_outputs(cfg, items, probes)
    live = ROOT / "live.m3u"
    shutil.copyfile(paths["m3u"], live)
    pinned_added = prepend_pinned(live)
    if pinned_added:
        print(f"已在 live.m3u 插入固定源 {pinned_added} 行", flush=True)
    online = sum(1 for p in probes.values() if p.online)
    with_live = sum(1 for _, ranked in items if any(p.online for p in ranked))
    print(f"探测 {len(probes)} 条 → 在线 {online}；{len(items)} 个频道中有可用源 {with_live}")
    print(f"已写入 {live}")
    sys.stdout.flush()
    logging.shutdown()
    # 个别探测线程可能仍卡在死链 socket 上；直接退出，不等待线程回收
    os._exit(0)


if __name__ == "__main__":
    raise SystemExit(main())
