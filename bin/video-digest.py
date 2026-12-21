#!/opt/seestars/venv/bin/python
"""
video-digest.py — 借鉴 dsh-douyin：低耗读取分享视频文案/前排热评，可选 ffmpeg 均匀抽 4-6 帧（480px JPEG in /tmp）
双 Tab 隔离：强制使用 work Tab，绝不触碰 /chat；结束后自动停播并停泊 about:blank，切回 chat Tab 前台。
"""
import argparse
import json
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, "/opt/seestars/bin")
import websocket

CDP_HTTP = "http://127.0.0.1:9222"
WORK_PARK_URL = "about:blank"
FRAME_DIR = Path("/tmp/seestars-frames")


def is_chat_url(url: str) -> bool:
    if not url:
        return False
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if host != "douyin.com" and not host.endswith(".douyin.com"):
        return False
    path = parsed.path or ""
    return path == "/chat" or path.startswith("/chat/")


def cdp_call(ws, seq, method, params=None, timeout=15.0):
    ws.settimeout(timeout)
    ws.send(json.dumps({"id": seq, "method": method, "params": params or {}}))
    deadline = time.time() + timeout
    while True:
        rem = deadline - time.time()
        if rem <= 0:
            raise TimeoutError(f"CDP timeout on {method}")
        ws.settimeout(rem)
        msg = json.loads(ws.recv())
        if msg.get("id") == seq:
            if "error" in msg:
                raise RuntimeError(f"CDP error {method}: {msg['error']}")
            return msg.get("result", {})


def list_page_tabs():
    with urllib.request.urlopen(f"{CDP_HTTP}/json/list", timeout=4) as r:
        tabs = json.loads(r.read().decode())
    return [
        t for t in tabs
        if t.get("type") == "page"
        and not (t.get("url") or "").startswith(("devtools://", "chrome://", "chrome-extension://"))
    ]


def browser_cdp_call(method, params=None, timeout=8.0):
    with urllib.request.urlopen(f"{CDP_HTTP}/json/version", timeout=4) as r:
        ver = json.loads(r.read().decode())
    bws = websocket.create_connection(ver["webSocketDebuggerUrl"], timeout=timeout, suppress_origin=True)
    try:
        return cdp_call(bws, 1, method, params or {}, timeout=timeout)
    finally:
        try:
            bws.close()
        except Exception:
            pass


def get_work_tab():
    pages = list_page_tabs()
    work_pages = [t for t in pages if not is_chat_url(t.get("url", ""))]
    if work_pages:
        for t in work_pages:
            if "douyin.com" in (t.get("url") or ""):
                return t
        for t in work_pages:
            if (t.get("url") or "") == WORK_PARK_URL:
                return t
        return work_pages[0]
    res = browser_cdp_call("Target.createTarget", {"url": WORK_PARK_URL})
    target_id = res.get("targetId")
    if not target_id:
        raise RuntimeError("Failed to create work tab via Target.createTarget")
    deadline = time.time() + 4.0
    while time.time() < deadline:
        for t in list_page_tabs():
            if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                return t
        time.sleep(0.1)
    raise RuntimeError(f"Created work tab {target_id} did not appear in /json/list")


def refocus_chat_tab():
    try:
        chat_pages = [t for t in list_page_tabs() if is_chat_url(t.get("url", ""))]
        if not chat_pages:
            return False
        ctab = chat_pages[0]
        browser_cdp_call("Target.activateTarget", {"targetId": ctab["id"]})
        cws = websocket.create_connection(ctab["webSocketDebuggerUrl"], timeout=5, suppress_origin=True)
        try:
            cdp_call(cws, 1, "Page.bringToFront", {}, timeout=5.0)
        finally:
            try:
                cws.close()
            except Exception:
                pass
        return True
    except Exception:
        return False


def main():
    p = argparse.ArgumentParser()
    p.add_argument("url")
    p.add_argument("--frames", type=int, default=0, help="0=仅文案与热评; 1-6=抽取低分辨率关键帧")
    p.add_argument("--keep-page", action="store_true", help="结束后保留页面，不停泊到 about:blank")
    args = p.parse_args()
    n_frames = max(0, min(6, args.frames))

    if is_chat_url(args.url):
        print(json.dumps({"ok": False, "error": "refused_chat_url_on_work_tab"}, ensure_ascii=False))
        sys.exit(2)

    page = get_work_tab()
    if is_chat_url(page.get("url", "")):
        raise RuntimeError("Safety abort: selected tab is a /chat tab")

    ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=15, suppress_origin=True)
    seq = 0
    try:
        seq += 1
        cdp_call(ws, seq, "Page.bringToFront")
        seq += 1
        cdp_call(ws, seq, "Page.navigate", {"url": args.url})
        time.sleep(3.5)

        seq += 1
        meta = cdp_call(ws, seq, "Runtime.evaluate", {
            "returnByValue": True,
            "expression": """(() => {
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
                    title: document.title,
                    url: location.href,
                    desc: descEl ? descEl.innerText.trim().slice(0, 400) : '',
                    author: authorEl ? authorEl.innerText.trim().slice(0, 80) : '',
                    videoSrc,
                    top_comments: comments
                };
            })()"""
        }).get("result", {}).get("value", {}) or {}

        frame_paths = []
        if n_frames > 0 and meta.get("videoSrc"):
            if FRAME_DIR.exists():
                shutil.rmtree(FRAME_DIR, ignore_errors=True)
            FRAME_DIR.mkdir(parents=True, exist_ok=True)
            # Extract up to n_frames low-res JPEGs into tmpfs using direct ffmpeg read (no proxy)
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
        print(json.dumps({
            "ok": True,
            "tab_role": "work",
            "target_id": page.get("id", ""),
            "parked": not args.keep_page,
            **meta,
            "frames": frame_paths,
        }, ensure_ascii=False, indent=2))
    finally:
        if not args.keep_page:
            try:
                seq += 1
                cdp_call(ws, seq, "Runtime.evaluate", {
                    "returnByValue": True,
                    "expression": "document.querySelectorAll('video,audio').forEach(m => { try { m.pause(); m.muted = true; } catch(e){} }); true;",
                }, timeout=5.0)
            except Exception:
                pass
            try:
                seq += 1
                cdp_call(ws, seq, "Page.navigate", {"url": WORK_PARK_URL}, timeout=8.0)
                time.sleep(0.5)
            except Exception:
                pass
        try:
            ws.close()
        except Exception:
            pass
        if not args.keep_page:
            refocus_chat_tab()


if __name__ == "__main__":
    main()
