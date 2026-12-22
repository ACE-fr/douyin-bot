#!/opt/seestars/venv/bin/python
"""
video-digest.py — 低耗读取分享视频文案/前排热评，可选 ffmpeg 均匀抽 1-6 帧（480px JPEG）
双 Tab 隔离：强制使用 work Tab，绝不触碰 /chat；结束后自动停播并停泊 about:blank，切回 chat Tab 前台。
薄封装共享 douyin_cdp.py 底座与 run-with-lock.sh 互斥锁。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import douyin_cdp as cdpmod  # noqa: E402

CDP_HTTP = cdpmod.CDP_HTTP
WORK_PARK_URL = cdpmod.WORK_PARK_URL
FRAME_DIR = (
    cdpmod.TMP_DIR / "seestars-frames"
    if (os.environ.get("SEESTARS_TMP_DIR") or "").strip()
    else Path("/tmp/seestars-frames")
)

is_chat_url = cdpmod.is_chat_url


def main() -> None:
    p = argparse.ArgumentParser(description="Lightweight Douyin video text/comment digest + optional ffmpeg frames")
    p.add_argument("url")
    p.add_argument("--frames", type=int, default=0, help="0=仅文案与热评; 1-6=抽取低分辨率关键帧")
    p.add_argument("--keep-page", action="store_true", help="结束后保留页面，不停泊到 about:blank")
    p.add_argument("--lock-wait", type=float, default=60.0, help="自动套锁等待秒数（默认 60）")
    p.add_argument("--lock-timeout", type=float, default=180.0, help="自动套锁超时秒数（默认 180）")
    p.add_argument("--no-lock", action="store_true", default=False, help="跳过自动经 run-with-lock.sh 套锁")
    args = p.parse_args()
    n_frames = max(0, min(6, args.frames))

    raw_url = str(args.url or "").strip()
    if re.fullmatch(r"\d{15,25}", raw_url):
        target_url = f"https://www.douyin.com/video/{raw_url}"
    else:
        target_url = raw_url

    if is_chat_url(target_url):
        cdpmod.out_json({"ok": False, "error": "refused_chat_url_on_work_tab"}, cdpmod.EXIT_INVALID_ARG)

    if not args.no_lock:
        cdpmod.ensure_locked(
            owner="video-digest",
            lock_wait=float(args.lock_wait),
            lock_timeout=float(args.lock_timeout),
            env_flag="DOUYIN_DIGEST_LOCKED",
        )

    page = cdpmod.get_work_tab()
    if is_chat_url(page.get("url", "")):
        raise RuntimeError("Safety abort: selected tab is a /chat tab")

    work_tid = page.get("id", "")
    cdp = cdpmod.CDPClient(
        page["webSocketDebuggerUrl"],
        timeout=15.0,
        role="work",
        target_id=work_tid,
        tab_url=page.get("url", ""),
    )
    try:
        cdp.bring_to_front()
        cdp.call("Page.navigate", {"url": target_url}, timeout=15.0)
        time.sleep(1.5)

        meta: dict = {}
        dl = time.time() + 8.0
        while True:
            meta = cdp.eval_js(
                """(() => {
                    // Immediately pause & mute so Pi CPU stays cool and autoplay cannot drift
                    const media = [...document.querySelectorAll('video,audio')];
                    let videoSrc = '';
                    for (const m of media) {
                        try { m.pause(); m.muted = true; } catch(e){}
                        if (m.tagName === 'VIDEO' && !videoSrc && (m.currentSrc || m.src) && !(m.currentSrc || m.src).startsWith('blob:')) {
                            videoSrc = m.currentSrc || m.src;
                        }
                    }
                    const descEl = document.querySelector('[data-e2e="detail-video-info"], h1');
                    const authorEl = document.querySelector('[data-e2e="video-author-uniqueid"], [data-e2e="user-info-nickname"]');
                    const comments = [...document.querySelectorAll('[data-e2e="comment-item"]')]
                        .slice(0, 8)
                        .map(c => (c.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 140))
                        .filter(Boolean);
                    return {
                        title: document.title || '',
                        url: location.href,
                        desc: descEl ? descEl.innerText.trim().slice(0, 400) : '',
                        author: authorEl ? authorEl.innerText.trim().slice(0, 80) : '',
                        videoSrc,
                        top_comments: comments
                    };
                })()""",
                timeout=15.0,
            ) or {}
            title_s = str(meta.get("title") or "").strip()
            hydrated = bool(
                meta.get("desc")
                or meta.get("author")
                or (title_s and title_s not in ("抖音", "抖音-记录美好生活"))
            )
            if hydrated or time.time() >= dl:
                break
            time.sleep(0.5)

        frame_paths = []
        if n_frames > 0 and meta.get("videoSrc"):
            if FRAME_DIR.exists():
                shutil.rmtree(FRAME_DIR, ignore_errors=True)
            FRAME_DIR.mkdir(parents=True, exist_ok=True)
            out_pattern = str(FRAME_DIR / "frame_%02d.jpg")
            cmd = [
                "ffmpeg", "-loglevel", "error", "-y",
                "-i", meta["videoSrc"],
                "-vf", "fps=1/3,scale=480:-2",
                "-frames:v", str(n_frames),
                "-q:v", "6",
                out_pattern,
            ]
            subprocess.run(cmd, timeout=25, check=False)
            frame_paths = sorted(str(f) for f in FRAME_DIR.glob("frame_*.jpg"))

        meta.pop("videoSrc", None)
        print(json.dumps(cdpmod.sanitize_surrogates({
            "ok": True,
            "tab_role": "work",
            "target_id": work_tid,
            "parked": not args.keep_page,
            **meta,
            "frames": frame_paths,
        }), ensure_ascii=False, indent=2))
    finally:
        if not args.keep_page:
            try:
                cdpmod.park_work_and_refocus_chat(cdp, work_target_id=work_tid)
            except Exception:
                pass
        cdp.close()


if __name__ == "__main__":
    main()
