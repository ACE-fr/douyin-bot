#!/usr/bin/env python3
"""douyin_bot.features.read.media — Storyboard grid, seek/ffmpeg frame extraction & 3-tier mono audio."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .captions import _is_http_url
from .common import (
    DEFAULT_AUDIO_MAX_SEC,
    DEFAULT_MAX_FRAMES,
    HARD_MAX_AUDIO_SEC,
    HARD_MAX_FRAMES,
    STORYBOARD_MODES,
    STORYBOARD_TARGET_MAX_BYTES,
    CDPClient,
    ReadBudget,
    _safe_int,
)

_AUDIO_NETWORK_ERR_RE = re.compile(
    r"HTTP error|403 Forbidden|404 Not Found|410 Gone|416 Requested|Connection|"
    r"timed out|Name or service|Server returned|End of file|I/O error|"
    r"Error opening input|Protocol not found",
    re.IGNORECASE,
)
_AUDIO_CODEC_ERR_RE = re.compile(
    r"does not contain any stream|No such stream|Decoder|codec|Invalid data found|"
    r"could not find codec|Output file .* does not contain|no audio",
    re.IGNORECASE,
)


def plan_video_timestamps(
    duration: float,
    explicit_frames: int = 0,
    max_frames: int = DEFAULT_MAX_FRAMES,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    cap = max(3, min(HARD_MAX_FRAMES, int(max_frames)))
    if explicit_frames > 0:
        n = max(1, min(HARD_MAX_FRAMES, int(explicit_frames)))
        rule = f"explicit({n})"
    else:
        if duration <= 20.0:
            n = 3
        else:
            n = min(cap, 3 + math.ceil((duration - 20.0) / 30.0))
        rule = f"<=20s:3; >20s:3+ceil((duration-20)/30), capped at {cap}"

    if duration < 3.0:
        start_t = max(0.05, duration * 0.10)
        end_t = max(start_t, duration * 0.90)
    else:
        start_t = min(1.0, max(0.2, duration * 0.05))
        end_t = max(start_t, duration - min(1.5, max(0.3, duration * 0.05)))

    plan: List[Dict[str, Any]] = []
    for k in range(n):
        if n == 1:
            ts = duration * 0.5
            seg = "middle"
        else:
            ts = start_t + (end_t - start_t) * (k / (n - 1))
            seg = "start" if k == 0 else ("end" if k == n - 1 else "middle")
        ratio = round(ts / duration, 3) if duration > 0 else 0.0
        plan.append({
            "index": k + 1,
            "segment": seg,
            "timestamp_sec": round(ts, 2),
            "ratio": ratio,
        })
    return plan, {"planned": n, "max_frames": cap, "rule": rule}


def _browser_seek_and_check(
    cdp: CDPClient,
    ts: float,
    prev_grid: Optional[List[int]] = None,
    timeout: float = 14.0,
) -> Dict[str, Any]:
    return cdp.call_js_fn(
        """(async function(args) {
            const prevGrid = (args && Array.isArray(args.prev_grid)) ? args.prev_grid : null;
            const targetTs = Number((args && args.ts) || 0);
            const v = [...document.querySelectorAll('video')].find(x => {
                const r = x.getBoundingClientRect();
                return r.width > 100 && r.height > 100 && Number.isFinite(x.duration) && x.duration > 0;
            }) || [...document.querySelectorAll('video')].find(x => Number.isFinite(x.duration) && x.duration > 0);
            if (!v) return {ok: false, reason: 'no_video_element'};
            v.muted = true;
            if (!v.paused) v.pause();

            function sampleCanvas() {
                try {
                    const c = document.createElement('canvas');
                    c.width = 32; c.height = 18;
                    const ctx = c.getContext('2d');
                    ctx.drawImage(v, 0, 0, 32, 18);
                    const data = ctx.getImageData(0, 0, 32, 18).data;
                    const grid = [];
                    let sum = 0, nz = 0;
                    for (let i = 0; i < data.length; i += 4) {
                        const lum = Math.round((data[i] + data[i+1] + data[i+2]) / 3);
                        grid.push(lum);
                        sum += lum;
                        if (lum > 5) nz++;
                    }
                    return {
                        grid,
                        luma: +(sum / grid.length).toFixed(2),
                        nonZeroPct: +(nz * 100 / grid.length).toFixed(1),
                        err: null
                    };
                } catch(e) {
                    return {grid: null, luma: null, nonZeroPct: null, err: String(e).slice(0, 120)};
                }
            }

            function gridMad(a, b) {
                if (!a || !b || a.length !== b.length) return 999;
                let s = 0;
                for (let i = 0; i < a.length; i++) s += Math.abs(a[i] - b[i]);
                return +(s / a.length).toFixed(2);
            }

            const prevT = v.currentTime;
            const target = Math.max(0.05, Math.min(targetTs, Math.max(0.05, v.duration - 0.15)));
            const seeked = await new Promise(resolve => {
                let done = false;
                const finish = (val) => { if (!done) { done = true; resolve(val); } };
                if (Math.abs(v.currentTime - target) < 0.08 && v.readyState >= 2) {
                    finish(true);
                    return;
                }
                v.addEventListener('seeked', () => finish(true), {once: true});
                setTimeout(() => finish(false), 5000);
                try { v.currentTime = target; } catch(e) { finish(false); }
            });

            const tStart = Date.now();
            while (v.readyState < 2 && Date.now() - tStart < 3000) {
                await new Promise(r => setTimeout(r, 80));
            }
            await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
            if (!v.paused) v.pause();

            let sample = sampleCanvas();
            let mad = prevGrid ? gridMad(sample.grid, prevGrid) : 999;
            let kicked = false;

            if (prevGrid && sample.grid && Math.abs(target - prevT) >= 1.5 && mad < 0.8) {
                for (let i = 0; i < 6; i++) {
                    await new Promise(r => setTimeout(r, 150));
                    sample = sampleCanvas();
                    mad = gridMad(sample.grid, prevGrid);
                    if (mad >= 0.8) break;
                }
                if (mad < 0.8) {
                    kicked = true;
                    try {
                        v.muted = true;
                        const playPromise = v.play();
                        if (playPromise && typeof playPromise.catch === 'function') playPromise.catch(() => {});
                        await new Promise(resolve => {
                            let done = false;
                            const fin = () => { if (!done) { done = true; resolve(); } };
                            if (typeof v.requestVideoFrameCallback === 'function') {
                                v.requestVideoFrameCallback(() => fin());
                            }
                            setTimeout(fin, 450);
                        });
                        v.pause();
                        await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
                    } catch(e) {}
                    sample = sampleCanvas();
                    mad = gridMad(sample.grid, prevGrid);
                }
            }

            const staleFrame = Boolean(prevGrid && sample.grid && Math.abs(target - prevT) >= 1.5 && mad < 0.5);
            const r = v.getBoundingClientRect();
            return {
                ok: seeked && v.readyState >= 2 && v.videoWidth > 0,
                seeked,
                target_t: +target.toFixed(2),
                actual_t: +v.currentTime.toFixed(2),
                readyState: v.readyState,
                vw: v.videoWidth,
                vh: v.videoHeight,
                luma_mean: sample.luma,
                non_zero_pct: sample.nonZeroPct,
                canvas_err: sample.err,
                grid: sample.grid,
                diff_from_prev: prevGrid ? mad : null,
                kicked,
                stale_frame: staleFrame,
                rect: {x: r.x, y: r.y, width: r.width, height: r.height},
            };
        })""",
        args={"ts": float(ts), "prev_grid": prev_grid},
        timeout=max(3.0, timeout),
    ) or {"ok": False, "reason": "eval_none"}


def _ffmpeg_extract_frame(
    play_urls: List[str],
    ts: float,
    out_path: Path,
    user_agent: str,
    timeout: float = 18.0,
) -> Optional[Dict[str, Any]]:
    headers = f"Referer: https://www.douyin.com/\r\nUser-Agent: {user_agent}\r\n"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    for url in play_urls[:4]:
        if not url or url.startswith("blob:"):
            continue
        tmp = out_path.with_suffix(".tmp.jpg")
        cmd = [
            "ffmpeg", "-loglevel", "error", "-y",
            "-headers", headers,
            "-ss", f"{ts:.2f}",
            "-i", url,
            "-frames:v", "1",
            "-vf", "scale='min(960,iw)':-2",
            "-q:v", "4",
            str(tmp),
        ]
        try:
            proc = subprocess.run(cmd, timeout=max(2.0, timeout), capture_output=True)
            if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 2048:
                data = tmp.read_bytes()
                tmp.replace(out_path)
                return {
                    "screenshot_path": str(out_path),
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest()[:16],
                    "method": "ffmpeg",
                }
        except Exception:
            pass
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except Exception:
                    pass
    return None


def _collect_play_urls(detail_obj: Optional[Dict[str, Any]], dom_video: Dict[str, Any]) -> List[str]:
    urls: List[str] = []
    seen = set()

    def add(u: str) -> None:
        if u and not u.startswith("blob:") and u not in seen:
            seen.add(u)
            urls.append(u)

    if detail_obj:
        vobj = detail_obj.get("video") or {}
        h264_brs = [br for br in (vobj.get("bit_rate") or []) if int(br.get("is_h265") or 0) == 0]
        other_brs = [br for br in (vobj.get("bit_rate") or []) if int(br.get("is_h265") or 0) != 0]
        for br in h264_brs:
            for u in ((br.get("play_addr") or {}).get("url_list") or []):
                add(u)
        for u in ((vobj.get("play_addr") or {}).get("url_list") or []):
            add(u)
        for br in other_brs:
            for u in ((br.get("play_addr") or {}).get("url_list") or []):
                add(u)

    add(dom_video.get("current_src") or "")
    for u in (dom_video.get("sources") or []):
        add(u)
    return urls


def compute_storyboard_grid(frame_count: int, mode: str = "auto") -> Optional[Tuple[int, int]]:
    """
    Pure helper mapping (frame_count, mode) to (cols, rows) for ffmpeg tile filter.
    Returns None when mode=='off' or frame_count<=1.
    """
    m = str(mode or "off").strip().lower()
    if m == "off":
        return None
    n = int(frame_count or 0)
    if n <= 1:
        return None
    if m == "auto":
        if n <= 4:
            return (2, 2)
        if n <= 6:
            return (3, 2)
        if n <= 9:
            return (3, 3)
        if n <= 12:
            return (4, 3)
        if n <= 16:
            return (4, 4)
        if n <= 20:
            return (5, 4)
        return (5, math.ceil(n / 5))
    match = re.fullmatch(r"(\d+)x(\d+)", m)
    if match:
        cols, rows = int(match.group(1)), int(match.group(2))
        if cols >= 1 and rows >= 1 and cols * rows >= 2:
            return (cols, rows)
    raise ValueError(f"invalid_storyboard_mode:{mode}")


def _select_storyboard_frames(frame_paths: List[Path], capacity: int) -> List[Path]:
    """Select up to `capacity` frames evenly across start..end when explicit grid is smaller than frame count."""
    n = len(frame_paths)
    if n <= capacity or capacity <= 0:
        return list(frame_paths)
    if capacity == 1:
        return [frame_paths[0]]
    chosen_idxs: List[int] = []
    used = set()
    for i in range(capacity):
        idx = int(round(i * (n - 1) / (capacity - 1)))
        while idx in used and idx + 1 < n:
            idx += 1
        used.add(idx)
        chosen_idxs.append(idx)
    return [frame_paths[i] for i in chosen_idxs]


def _read_jpeg_size(path: Path) -> Optional[Tuple[int, int]]:
    """Read (width, height) from a JPEG SOF marker in pure Python (zero Pillow dependency)."""
    try:
        with path.open("rb") as f:
            if f.read(2) != b"\xff\xd8":
                return None
            while True:
                b = f.read(1)
                if not b:
                    return None
                if b != b"\xff":
                    continue
                while True:
                    marker = f.read(1)
                    if not marker:
                        return None
                    if marker != b"\xff":
                        break
                code = marker[0]
                if code in (0xD8, 0xD9, 0x01) or (0xD0 <= code <= 0xD7):
                    continue
                seg_len_b = f.read(2)
                if len(seg_len_b) < 2:
                    return None
                seg_len = int.from_bytes(seg_len_b, "big")
                if seg_len < 2:
                    return None
                if code in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    sof = f.read(5)
                    if len(sof) < 5:
                        return None
                    h = int.from_bytes(sof[1:3], "big")
                    w = int.from_bytes(sof[3:5], "big")
                    return (w, h) if w > 0 and h > 0 else None
                f.seek(seg_len - 2, os.SEEK_CUR)
    except Exception:
        return None


def build_storyboard_ffmpeg_cmd(
    concat_list_path: Path,
    out_path: Path,
    cols: int,
    rows: int,
    qscale: int = 5,
    frame_paths: Optional[List[Path]] = None,
    mixed_target_h: int = 0,
) -> List[str]:
    """Build lightweight ffmpeg tile command (-threads 2, scale=320:-2 + pad + tile=CxR, -q:v 5)."""
    if mixed_target_h > 0 and frame_paths:
        target_h = int(mixed_target_h)
        if target_h % 2 != 0:
            target_h += 1
        cmd: List[str] = ["ffmpeg", "-loglevel", "error", "-y", "-threads", "2"]
        for fp in frame_paths:
            cmd.extend(["-i", str(fp)])
        fc_parts: List[str] = []
        labels: List[str] = []
        for idx in range(len(frame_paths)):
            fc_parts.append(
                f"[{idx}:v]scale=320:{target_h}:force_original_aspect_ratio=decrease,"
                f"pad=320:{target_h}:(ow-iw)/2:(oh-ih)/2[v{idx}]"
            )
            labels.append(f"[v{idx}]")
        fc_parts.append(f"{''.join(labels)}concat=n={len(frame_paths)}:v=1:a=0,tile={cols}x{rows}[out]")
        cmd.extend([
            "-filter_complex", ";".join(fc_parts),
            "-map", "[out]",
            "-frames:v", "1",
            "-q:v", str(int(qscale)),
            str(out_path),
        ])
        return cmd

    vf = (
        "scale=320:-2:force_original_aspect_ratio=decrease,"
        "pad=320:ceil(ih/2)*2:(ow-iw)/2:(oh-ih)/2,"
        f"tile={cols}x{rows}"
    )
    return [
        "ffmpeg", "-loglevel", "error", "-y",
        "-threads", "2",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_list_path),
        "-vf", vf,
        "-frames:v", "1",
        "-q:v", str(int(qscale)),
        str(out_path),
    ]


def _build_video_storyboard(
    frames: List[Dict[str, Any]],
    out_dir: Path,
    aweme_id: str,
    mode: str = "auto",
    budget: Optional[ReadBudget] = None,
) -> Dict[str, Any]:
    """Stitch extracted frame JPEGs into a single compact storyboard_<aweme_id>.jpg using ffmpeg tile."""
    empty: Dict[str, Any] = {"path": None, "grid": None, "bytes": 0}
    try:
        grid = compute_storyboard_grid(len(frames), mode=mode)
    except ValueError as e:
        return {**empty, "error": str(e)}
    if grid is None:
        return empty

    valid_paths = [
        Path(f["screenshot_path"])
        for f in frames
        if isinstance(f, dict) and f.get("screenshot_path") and Path(f["screenshot_path"]).exists()
    ]
    grid = compute_storyboard_grid(len(valid_paths), mode=mode)
    if grid is None:
        return empty

    cols, rows = grid
    selected = _select_storyboard_frames(valid_paths, cols * rows)
    if len(selected) < 2:
        return empty
    if budget is not None and budget.expired():
        return {**empty, "error": "timeout_exceeded"}

    # Detect mixed JPEG dimensions (e.g. mixed browser_seek + ffmpeg fallback frames)
    dims = [d for d in (_read_jpeg_size(p) for p in selected) if d is not None]
    mixed_target_h = 0
    if len(dims) >= 2 and len(set(dims)) > 1:
        scaled_hs = [max(2, int(round(h * (320.0 / w)))) for w, h in dims if w > 0]
        if scaled_hs:
            max_h = max(scaled_hs)
            mixed_target_h = max_h + (max_h % 2)

    out_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(aweme_id or "unknown")) or "unknown"
    out_path = out_dir / f"storyboard_{safe_id}.jpg"
    tmp_path = out_dir / f"storyboard_{safe_id}.tmp.jpg"
    list_path = out_dir / f".storyboard_{safe_id}.ffconcat.txt"

    try:
        if mixed_target_h == 0:
            lines = []
            for p in selected:
                escaped = str(p.resolve()).replace("'", "'\\''")
                lines.append(f"file '{escaped}'")
            list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        cmd = build_storyboard_ffmpeg_cmd(
            list_path,
            tmp_path,
            cols=cols,
            rows=rows,
            qscale=5,
            frame_paths=selected if mixed_target_h > 0 else None,
            mixed_target_h=mixed_target_h,
        )
        run_timeout = budget.cap_timeout(15.0, floor_s=2.0) if budget is not None else 15.0
        if run_timeout <= 0:
            return {**empty, "error": "timeout_exceeded"}
        proc = subprocess.run(cmd, timeout=max(2.0, run_timeout), capture_output=True)
        if proc.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size <= 512:
            err_msg = (proc.stderr or b"").decode("utf-8", errors="replace").strip()[:160]
            return {**empty, "error": err_msg or f"ffmpeg_rc_{proc.returncode}"}

        tmp_path.replace(out_path)
        out_bytes = out_path.stat().st_size

        # If stitched JPEG exceeds 120KB target, run one fast re-encode pass at -q:v 8
        if out_bytes > STORYBOARD_TARGET_MAX_BYTES and not (budget is not None and budget.expired()):
            reenc_tmp = out_dir / f"storyboard_{safe_id}.q8.tmp.jpg"
            try:
                reenc_timeout = budget.cap_timeout(8.0, floor_s=2.0) if budget is not None else 8.0
                if reenc_timeout > 0:
                    reenc_cmd = [
                        "ffmpeg", "-loglevel", "error", "-y",
                        "-threads", "2",
                        "-i", str(out_path),
                        "-frames:v", "1",
                        "-q:v", "8",
                        str(reenc_tmp),
                    ]
                    rproc = subprocess.run(reenc_cmd, timeout=max(2.0, reenc_timeout), capture_output=True)
                    if rproc.returncode == 0 and reenc_tmp.exists():
                        nsz = reenc_tmp.stat().st_size
                        if 512 < nsz < out_bytes:
                            reenc_tmp.replace(out_path)
                            out_bytes = nsz
            except Exception:
                pass
            finally:
                if reenc_tmp.exists():
                    try:
                        reenc_tmp.unlink()
                    except Exception:
                        pass

        return {
            "path": str(out_path),
            "grid": f"{cols}x{rows}",
            "bytes": out_bytes,
            "frames_used": len(selected),
        }
    except Exception as e:
        return {**empty, "error": str(e)[:160]}
    finally:
        for cleanup_p in (tmp_path, list_path):
            if cleanup_p.exists():
                try:
                    cleanup_p.unlink()
                except Exception:
                    pass


def _empty_audio_info(skipped_reason: str = "off") -> Dict[str, Any]:
    return {
        "path": None,
        "bytes": 0,
        "duration_sec": 0.0,
        "codec": "",
        "source_kind": "",
        "skipped_reason": str(skipped_reason or ""),
    }


def _collect_audio_urls(
    detail_obj: Optional[Dict[str, Any]],
    dom_video: Optional[Dict[str, Any]] = None,
) -> List[Tuple[str, str]]:
    """
    Pure URL prioritization helper for on-demand mono audio extraction:
      1) video.bit_rate_audio[*].audio_meta.url_list.{main_url, backup_url, fallback_url} ('dash_audio')
      2) music.play_url.url_list[] ONLY when music.is_original_sound is True ('original_music')
      3) Muxed video play_urls fallback via _collect_play_urls ('muxed_video')
    """
    candidates: List[Tuple[str, str]] = []
    seen = set()

    def _add(url: Any, kind: str) -> None:
        if not _is_http_url(url):
            return
        cu = url.strip()
        if cu not in seen:
            seen.add(cu)
            candidates.append((cu, kind))

    if isinstance(detail_obj, dict):
        # Tier 1: DASH audio-only stream (lowest bandwidth on Pi)
        vobj = detail_obj.get("video") if isinstance(detail_obj.get("video"), dict) else {}
        for bra in (vobj.get("bit_rate_audio") or []):
            if not isinstance(bra, dict):
                continue
            ameta = bra.get("audio_meta") if isinstance(bra.get("audio_meta"), dict) else {}
            ul = ameta.get("url_list")
            if isinstance(ul, dict):
                for key in ("main_url", "backup_url", "fallback_url"):
                    _add(ul.get(key), "dash_audio")
                if isinstance(ul.get("url_list"), list):
                    for u in ul["url_list"]:
                        _add(u, "dash_audio")
            elif isinstance(ul, list):
                for u in ul:
                    _add(u, "dash_audio")
            # Defensive fallback if url_list sits directly under bit_rate_audio entry
            direct_ul = bra.get("url_list") or (bra.get("play_addr") or {}).get("url_list")
            if isinstance(direct_ul, dict):
                for key in ("main_url", "backup_url", "fallback_url"):
                    _add(direct_ul.get(key), "dash_audio")
            elif isinstance(direct_ul, list):
                for u in direct_ul:
                    _add(u, "dash_audio")

        # Tier 2: Original sound MP3 ONLY when is_original_sound is strictly True
        music = detail_obj.get("music") if isinstance(detail_obj.get("music"), dict) else {}
        if music.get("is_original_sound") is True:
            play_url = music.get("play_url") if isinstance(music.get("play_url"), dict) else {}
            for u in (play_url.get("url_list") or []):
                _add(u, "original_music")
            _add(play_url.get("uri"), "original_music")

    # Tier 3: Muxed video streams fallback
    for u in _collect_play_urls(detail_obj, dom_video or {}):
        _add(u, "muxed_video")

    return candidates


def build_audio_ffmpeg_cmd(
    url: str,
    out_path: Path,
    user_agent: str,
    max_sec: int = DEFAULT_AUDIO_MAX_SEC,
    codec: str = "libopus",
) -> List[str]:
    """Build lightweight mono 16kHz 24kbps ffmpeg audio extraction command (-threads 2)."""
    headers = f"Referer: https://www.douyin.com/\r\nUser-Agent: {user_agent or 'Mozilla/5.0'}\r\n"
    clamped_sec = max(1, min(HARD_MAX_AUDIO_SEC, int(max_sec or DEFAULT_AUDIO_MAX_SEC)))
    if codec == "libopus":
        codec_args = ["-c:a", "libopus", "-b:a", "24k"]
    else:
        codec_args = ["-c:a", "libmp3lame", "-b:a", "24k"]
    return [
        "ffmpeg", "-loglevel", "error", "-y",
        "-threads", "2",
        "-headers", headers,
        "-i", url,
        "-vn",
        "-ac", "1",
        "-ar", "16000",
        "-t", str(clamped_sec),
        *codec_args,
        str(out_path),
    ]


def _ffmpeg_extract_audio(
    audio_candidates: List[Tuple[str, str]],
    out_dir: Path,
    aweme_id: str,
    user_agent: str,
    max_sec: int = DEFAULT_AUDIO_MAX_SEC,
    duration_hint: float = 0.0,
    budget: Optional[ReadBudget] = None,
) -> Dict[str, Any]:
    """
    Extract tiny mono 16kHz 24kbps audio track trying libopus (.ogg) with automatic fallback
    to libmp3lame (.mp3). Bounded by budget and tries up to 2 URLs per source tier (max 6).
    """
    if not audio_candidates:
        return _empty_audio_info("no_audio_urls")
    if budget is not None and budget.expired():
        return _empty_audio_info("timeout_exceeded")

    out_dir.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_-]+", "", str(aweme_id or "unknown")) or "unknown"
    clamped_sec = max(1, min(HARD_MAX_AUDIO_SEC, int(max_sec or DEFAULT_AUDIO_MAX_SEC)))
    if duration_hint and duration_hint > 0:
        # Cap ffmpeg -t to the video's actual duration (+1s pad) so full-length background/original
        # music tracks don't inflate a 10s video's audio into a 300s (~940KB) download.
        clamped_sec = min(clamped_sec, max(1, math.ceil(float(duration_hint)) + 1))
    eff_dur = round(min(float(duration_hint), float(clamped_sec)), 2) if duration_hint and duration_hint > 0 else 0.0

    # Cap to at most 2 URLs per tier (max 6 total) so dead hosts in tier 1 don't starve tier 2/3
    tier_counts: Dict[str, int] = {}
    selected_cands: List[Tuple[str, str]] = []
    for url, kind in audio_candidates:
        if not _is_http_url(url):
            continue
        if tier_counts.get(kind, 0) >= 2:
            continue
        tier_counts[kind] = tier_counts.get(kind, 0) + 1
        selected_cands.append((url, kind))
        if len(selected_cands) >= 6:
            break

    if not selected_cands:
        return _empty_audio_info("no_audio_urls")

    libopus_unavailable = False
    for url, source_kind in selected_cands:
        if budget is not None and budget.expired():
            return _empty_audio_info("timeout_exceeded")

        codec_order = [("libmp3lame", ".mp3")] if libopus_unavailable else [("libopus", ".ogg"), ("libmp3lame", ".mp3")]
        for codec, ext in codec_order:
            if budget is not None and budget.expired():
                return _empty_audio_info("timeout_exceeded")
            out_path = out_dir / f"audio_{safe_id}{ext}"
            tmp_path = out_dir / f"audio_{safe_id}.tmp{ext}"
            run_timeout = budget.cap_timeout(20.0, floor_s=2.0) if budget is not None else 20.0
            if run_timeout <= 0:
                return _empty_audio_info("timeout_exceeded")
            cmd = build_audio_ffmpeg_cmd(
                url,
                tmp_path,
                user_agent=user_agent,
                max_sec=clamped_sec,
                codec=codec,
            )
            try:
                proc = subprocess.run(cmd, timeout=max(2.0, run_timeout), capture_output=True)
                if proc.returncode == 0 and tmp_path.exists() and tmp_path.stat().st_size > 256:
                    sz = tmp_path.stat().st_size
                    tmp_path.replace(out_path)
                    # Clean alternate extension if stale
                    alt_ext = ".mp3" if ext == ".ogg" else ".ogg"
                    alt_path = out_dir / f"audio_{safe_id}{alt_ext}"
                    if alt_path.exists():
                        try:
                            alt_path.unlink()
                        except Exception:
                            pass
                    return {
                        "path": str(out_path),
                        "bytes": sz,
                        "duration_sec": eff_dur,
                        "codec": codec,
                        "source_kind": source_kind,
                        "skipped_reason": "",
                    }
                stderr_txt = (proc.stderr or b"").decode("utf-8", errors="replace")
                if codec == "libopus":
                    if _AUDIO_CODEC_ERR_RE.search(stderr_txt):
                        libopus_unavailable = True
                        continue  # Immediately fall back to libmp3lame on same URL
                    if _AUDIO_NETWORK_ERR_RE.search(stderr_txt):
                        break  # Dead URL -> move to next candidate URL instead of retrying mp3
                    # Non-network failure -> allow fallback to libmp3lame on this URL
                    continue
            except subprocess.TimeoutExpired:
                break
            except Exception:
                break
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except Exception:
                        pass

    return _empty_audio_info("ffmpeg_failed")


__all__ = [
    "plan_video_timestamps",
    "_browser_seek_and_check",
    "_ffmpeg_extract_frame",
    "_collect_play_urls",
    "compute_storyboard_grid",
    "_select_storyboard_frames",
    "_read_jpeg_size",
    "build_storyboard_ffmpeg_cmd",
    "_build_video_storyboard",
    "_empty_audio_info",
    "_collect_audio_urls",
    "build_audio_ffmpeg_cmd",
    "_ffmpeg_extract_audio",
]
