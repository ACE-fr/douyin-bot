#!/usr/bin/env python3
"""
healthcheck.py — 超轻量纯 CDP 综合健康检查（零 Playwright 开销，<300ms）
优先检查 chat Tab 登录态与页面状态，保持全部 JSON 输出字段向后兼容。
仅在显式传 --check-ip 时才临时查浏览器出口 IP。
零 shell=True；跨平台安全探测温度/内存（缺失时回退 /sys/class/thermal 或 null）。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

_BIN_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _BIN_DIR.parent
for _p in (str(_REPO_ROOT), str(_BIN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import douyin_cdp as cdpmod  # noqa: E402
from douyin_bot.runtime import config as runtime_config  # noqa: E402


def select_check_tab(pages):
    for t in pages:
        if cdpmod.is_chat_url(t.get("url", "")):
            return t, "chat", True
    for t in pages:
        if "douyin.com" in (t.get("url") or ""):
            return t, "douyin_other", False
    if pages:
        return pages[0], "other", False
    return None, "none", False


def main() -> None:
    parser = argparse.ArgumentParser(description="Lightweight pure-CDP healthcheck for Douyin CDP browser")
    parser.add_argument("--check-ip", action="store_true", default=False, help="临时打开 ipinfo.io 核查浏览器出口 IP")
    parser.add_argument("--ensure-chat", action="store_true", default=False, help="缺少 /chat Tab 时自动补建并等待就绪")
    args = parser.parse_args()

    mem_info = runtime_config.probe_memory(human=True)
    result = {
        "ok": False,
        "cdp_version": None,
        "browser_egress_ip": None,
        "checked_tab_role": None,
        "chat_tab_found": False,
        "chat_tab_missing": True,
        "logged_in": None,
        "douyin_title": None,
        "douyin_url": None,
        "webdriver_flag": None,
        "tab_count_after": None,
        "tabs": [],
        "error": None,
        "temp": runtime_config.probe_temperature(),
        "throttled": runtime_config.probe_throttled(),
        "mem": mem_info.get("mem"),
        "swap": mem_info.get("swap"),
    }

    try:
        with urllib.request.urlopen(f"{cdpmod.CDP_HTTP}/json/version", timeout=5) as resp:
            v = json.loads(resp.read().decode())
            result["cdp_version"] = v.get("Browser")

        pages = cdpmod.list_page_tabs()
        tab, tab_role, chat_found = select_check_tab(pages)
        if not chat_found and args.ensure_chat:
            ensured = cdpmod.ensure_chat_tab(wait_hydrated=True)
            result["chat_tab_ensured"] = ensured
            pages = cdpmod.list_page_tabs()
            tab, tab_role, chat_found = select_check_tab(pages)

        result["checked_tab_role"] = tab_role
        result["chat_tab_found"] = chat_found
        result["chat_tab_missing"] = not chat_found

        if tab and tab.get("webSocketDebuggerUrl"):
            cdp = cdpmod.CDPClient(
                tab["webSocketDebuggerUrl"],
                timeout=8.0,
                role=tab_role,
                target_id=tab.get("id", ""),
            )
            try:
                result["logged_in"] = cdpmod.check_login_cookies(cdp, retry_delay=0.4, fail_open=None)

                try:
                    info = cdp.eval_js(
                        """(() => ({
                            url: location.href,
                            title: Array.from(String(document.title || '')).slice(0, 80).join(''),
                            webdriver: navigator.webdriver,
                        }))()"""
                    ) or {}
                except Exception:
                    info = {}
                result["douyin_url"] = info.get("url") or tab.get("url")
                result["douyin_title"] = info.get("title") or tab.get("title")
                result["webdriver_flag"] = info.get("webdriver")
            finally:
                cdp.close()

        if args.check_ip:
            ip_tid = None
            try:
                res = cdpmod.browser_cdp_call("Target.createTarget", {"url": "https://ipinfo.io/ip"})
                ip_tid = res.get("targetId")
                if ip_tid:
                    time.sleep(1.8)
                    for t in cdpmod.list_page_tabs():
                        if t.get("id") == ip_tid and t.get("webSocketDebuggerUrl"):
                            ic = cdpmod.CDPClient(t["webSocketDebuggerUrl"], timeout=6.0, role="work", target_id=ip_tid)
                            try:
                                result["browser_egress_ip"] = str(ic.eval_js("(document.body?.innerText || '').trim()") or "")
                            finally:
                                ic.close()
                            break
            except Exception:
                pass
            finally:
                if ip_tid:
                    try:
                        cdpmod.browser_cdp_call("Target.closeTarget", {"targetId": ip_tid})
                    except Exception:
                        pass

        after_pages = cdpmod.list_page_tabs()
        result["tab_count_after"] = len(after_pages)
        result["tabs"] = [t.get("url", "") for t in after_pages]
        result["chat_tab_found"] = any(cdpmod.is_chat_url(t.get("url", "")) for t in after_pages)
        result["chat_tab_missing"] = not result["chat_tab_found"]
        result["ok"] = bool(result["cdp_version"])
    except Exception as exc:
        result["ok"] = False
        result["error"] = str(cdpmod.sanitize_surrogates(str(exc)))[:200]
        print(json.dumps(cdpmod.sanitize_surrogates(result), ensure_ascii=False, indent=2))
        sys.exit(1)

    print(json.dumps(cdpmod.sanitize_surrogates(result), ensure_ascii=False, indent=2))
    sys.exit(0)


if __name__ == "__main__":
    main()
