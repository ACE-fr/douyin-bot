#!/usr/bin/env python3
"""douyin_bot.features.read.captions — Soft caption parsing, remote fetch caps, chapters & stickers."""
from __future__ import annotations

import html
import json
import re
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from .common import (
    CAPTION_FETCH_TIMEOUT,
    CAPTION_MAX_BYTES,
    ReadBudget,
    _safe_int,
    cdpmod,
)

_CAPTION_TIME_LINE_RE = re.compile(
    r"((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})\s*-->\s*((?:\d{1,2}:)?\d{1,2}:\d{2}[.,]\d{1,3})"
)
_CAPTION_TAG_RE = re.compile(r"<[^>]+>")
_CAPTION_ASS_TAG_RE = re.compile(r"\{[^}]*\}")


def _is_http_url(u: Any) -> bool:
    return isinstance(u, str) and u.strip().startswith(("http://", "https://"))


def _parse_caption_timestamp(ts_str: str) -> Optional[float]:
    """Parse WebVTT/SRT timestamp ('HH:MM:SS.mmm', 'HH:MM:SS,mmm', 'MM:SS.mmm') into seconds."""
    s = str(ts_str or "").strip().replace(",", ".")
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return None
    except (TypeError, ValueError):
        return None


def _clean_caption_text(raw: str) -> str:
    s = _CAPTION_TAG_RE.sub("", str(raw or ""))
    s = _CAPTION_ASS_TAG_RE.sub("", s)
    s = html.unescape(s)
    s = cdpmod.sanitize_surrogates(s)
    s = re.sub(r"[\u200b\u200c\u200d\ufeff]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def parse_vtt_or_srt(raw_text: str) -> List[Dict[str, Any]]:
    """Parse WebVTT or SRT subtitle text into normalized [{'start', 'end', 'text'}] segments."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return []
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    segments: List[Dict[str, Any]] = []
    n = len(lines)
    i = 0

    while i < n:
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        # Skip WebVTT header / metadata blocks
        upper = line.upper()
        if upper.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            i += 1
            while i < n and lines[i].strip() and not _CAPTION_TIME_LINE_RE.match(lines[i]):
                i += 1
            continue

        m = _CAPTION_TIME_LINE_RE.match(line)
        if not m:
            i += 1
            continue

        start_s = _parse_caption_timestamp(m.group(1))
        end_s = _parse_caption_timestamp(m.group(2))
        i += 1

        cue_lines: List[str] = []
        while i < n:
            cur = lines[i].strip()
            if not cur:
                i += 1
                break
            if _CAPTION_TIME_LINE_RE.match(cur):
                break
            # Handle adjacent SRT cue without blank line: pure index followed by timestamp line
            if cur.isdigit() and i + 1 < n and _CAPTION_TIME_LINE_RE.match(lines[i + 1].strip()):
                i += 1
                break
            cue_lines.append(cur)
            i += 1

        if start_s is None or end_s is None:
            continue
        clean = _clean_caption_text(" ".join(cue_lines))
        if not clean:
            continue
        segments.append({
            "start": round(max(0.0, start_s), 3),
            "end": round(max(start_s, end_s), 3),
            "text": clean,
        })

    return segments


def parse_json_captions(raw_text: Any) -> List[Dict[str, Any]]:
    """Parse Douyin/ByteDance JSON caption payloads (utterances/segments/body/events) into segments."""
    obj = raw_text
    if isinstance(raw_text, str):
        trimmed = raw_text.lstrip("\ufeff").strip()
        if not trimmed or not trimmed.startswith(("{", "[")):
            return []
        try:
            obj = json.loads(trimmed)
        except Exception:
            return []

    items: Optional[List[Any]] = None
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        for key in ("utterances", "segments", "body", "captions", "subtitles", "events"):
            val = obj.get(key)
            if isinstance(val, list):
                items = val
                break
        if items is None and isinstance(obj.get("data"), dict):
            data_obj = obj["data"]
            for key in ("utterances", "segments", "body", "captions", "subtitles", "events"):
                val = data_obj.get(key)
                if isinstance(val, list):
                    items = val
                    break
    if not items:
        return []

    dict_items = [it for it in items if isinstance(it, dict)]
    if not dict_items:
        return []

    # Detect whether start_time/end_time are in milliseconds (Douyin standard) vs fractional seconds
    has_fractional_st = False
    max_st_val = 0.0
    for it in dict_items:
        for k in ("start_time", "end_time"):
            v = it.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                fv = float(v)
                max_st_val = max(max_st_val, fv)
                if isinstance(v, float) and not fv.is_integer():
                    has_fractional_st = True
    start_time_is_sec = has_fractional_st and max_st_val <= 3600.0

    def _to_float(val: Any) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    segments: List[Dict[str, Any]] = []
    for it in dict_items:
        start_s: Optional[float] = None
        end_s: Optional[float] = None

        if "start_ms" in it or "end_ms" in it:
            s_v = _to_float(it.get("start_ms"))
            e_v = _to_float(it.get("end_ms"))
            start_s = (s_v / 1000.0) if s_v is not None else 0.0
            end_s = (e_v / 1000.0) if e_v is not None else start_s
        elif "tStartMs" in it:
            s_v = _to_float(it.get("tStartMs"))
            d_v = _to_float(it.get("dDurationMs")) or 0.0
            start_s = (s_v / 1000.0) if s_v is not None else 0.0
            end_s = start_s + max(0.0, d_v / 1000.0)
        elif "start_time" in it or "end_time" in it:
            s_v = _to_float(it.get("start_time"))
            e_v = _to_float(it.get("end_time"))
            div = 1.0 if start_time_is_sec else 1000.0
            start_s = (s_v / div) if s_v is not None else 0.0
            end_s = (e_v / div) if e_v is not None else start_s
        elif "start" in it or "end" in it:
            s_v = _to_float(it.get("start"))
            e_v = _to_float(it.get("end"))
            start_s = s_v if s_v is not None else 0.0
            end_s = e_v if e_v is not None else start_s
        elif "from" in it or "to" in it:
            s_v = _to_float(it.get("from"))
            e_v = _to_float(it.get("to"))
            start_s = s_v if s_v is not None else 0.0
            end_s = e_v if e_v is not None else start_s
        else:
            start_s = 0.0
            end_s = 0.0

        raw_txt = it.get("text")
        if not isinstance(raw_txt, str) or not raw_txt.strip():
            raw_txt = it.get("content")
        if (not isinstance(raw_txt, str) or not raw_txt.strip()) and isinstance(it.get("words"), list):
            raw_txt = "".join(
                str(w.get("text") or w.get("word") or "")
                for w in it["words"]
                if isinstance(w, dict)
            )
        if (not isinstance(raw_txt, str) or not raw_txt.strip()) and isinstance(it.get("segs"), list):
            raw_txt = "".join(
                str(sg.get("utf8") or sg.get("text") or "")
                for sg in it["segs"]
                if isinstance(sg, dict)
            )
        clean = _clean_caption_text(str(raw_txt or ""))
        if not clean:
            continue
        start_s = max(0.0, float(start_s or 0.0))
        end_s = max(start_s, float(end_s if end_s is not None else start_s))
        segments.append({
            "start": round(start_s, 3),
            "end": round(end_s, 3),
            "text": clean,
        })

    return segments


def parse_caption_content(raw_text: str, fmt_hint: str = "") -> List[Dict[str, Any]]:
    """Auto-detect and parse WebVTT, SRT, or JSON caption text into normalized segments."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return []
    trimmed = raw_text.lstrip("\ufeff").strip()
    hint = str(fmt_hint or "").lower()
    if trimmed.startswith(("{", "[")) or "json" in hint:
        segs = parse_json_captions(trimmed)
        if segs:
            return segs
    if "-->" in trimmed or any(k in hint for k in ("vtt", "webvtt", "srt")):
        segs = parse_vtt_or_srt(trimmed)
        if segs:
            return segs
    return parse_json_captions(trimmed) or parse_vtt_or_srt(trimmed)


def extract_caption_tracks(detail_obj: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Defensively extract soft caption/subtitle track descriptors from aweme/detail XHR.
    Inspects video.cla_info.caption_infos[], video.caption_infos[], caption_infos[],
    video.subtitle_infos[], and subtitle_infos[]. Pure helper, zero network calls.
    """
    if not isinstance(detail_obj, dict):
        return []
    vobj = detail_obj.get("video") if isinstance(detail_obj.get("video"), dict) else {}
    cla_info = vobj.get("cla_info") if isinstance(vobj.get("cla_info"), dict) else {}
    orig_lang_info = cla_info.get("original_language_info") if isinstance(cla_info.get("original_language_info"), dict) else {}
    orig_lang = str(
        orig_lang_info.get("lang")
        or orig_lang_info.get("language_code")
        or cla_info.get("original_language")
        or ""
    ).strip().lower()

    raw_lists = [
        cla_info.get("caption_infos"),
        vobj.get("caption_infos"),
        detail_obj.get("caption_infos"),
        vobj.get("subtitle_infos"),
        detail_obj.get("subtitle_infos"),
    ]

    tracks: List[Dict[str, Any]] = []
    seen_track_keys = set()

    def _collect_track_urls(item: Dict[str, Any]) -> List[str]:
        urls: List[str] = []
        seen_u = set()

        def _add(u: Any) -> None:
            if _is_http_url(u):
                cu = u.strip()
                if cu not in seen_u:
                    seen_u.add(cu)
                    urls.append(cu)

        for key in ("url_list", "UrlList"):
            val = item.get(key)
            if isinstance(val, list):
                for u in val:
                    _add(u)
            elif isinstance(val, dict):
                for subk in ("main_url", "backup_url", "fallback_url"):
                    _add(val.get(subk))
                if isinstance(val.get("url_list"), list):
                    for u in val["url_list"]:
                        _add(u)
        for key in ("url", "Url", "src"):
            _add(item.get(key))
        return urls

    for raw_list in raw_lists:
        if not isinstance(raw_list, list):
            continue
        for idx, raw_item in enumerate(raw_list):
            item = raw_item
            if isinstance(item, str) and item.strip().startswith("{"):
                try:
                    item = json.loads(item)
                except Exception:
                    continue
            if not isinstance(item, dict):
                continue

            urls = _collect_track_urls(item)
            inline_raw = item.get("utterances") or item.get("segments")
            inline_text = item.get("caption_text") or item.get("content") or ""
            if not urls and not inline_raw and not (isinstance(inline_text, str) and inline_text.strip()):
                continue

            lang = str(
                item.get("lang")
                or item.get("language")
                or item.get("language_code")
                or item.get("LanguageCodeName")
                or item.get("LanguageCode")
                or ""
            ).strip()
            fmt = str(
                item.get("caption_format")
                or item.get("format")
                or item.get("Format")
                or ""
            ).strip().lower()
            is_auto = bool(item.get("is_auto_generated", False))
            is_orig = bool(
                item.get("is_original_caption")
                or item.get("is_original")
                or (orig_lang and lang.lower() == orig_lang)
            )
            track_key = (tuple(urls), lang.lower(), fmt)
            if track_key in seen_track_keys:
                continue
            seen_track_keys.add(track_key)

            tracks.append({
                "urls": urls,
                "language": cdpmod.sanitize_surrogates(lang),
                "format": fmt,
                "is_auto_generated": is_auto,
                "is_original": is_orig,
                "inline_segments": inline_raw if isinstance(inline_raw, list) else None,
                "inline_text": inline_text if isinstance(inline_text, str) else "",
                "_order": len(tracks) + idx * 0.001,
            })

    def _track_priority(t: Dict[str, Any]) -> Tuple[int, int, int, int, float]:
        lang_l = (t.get("language") or "").lower()
        is_zh = 1 if (lang_l.startswith(("zh", "cmn")) or lang_l in ("cn", "chinese")) else 0
        is_orig = 1 if t.get("is_original") else 0
        not_auto = 0 if t.get("is_auto_generated") else 1
        fmt_l = t.get("format") or ""
        good_fmt = 1 if any(k in fmt_l for k in ("webvtt", "vtt", "srt", "json")) else 0
        return (-is_orig, -is_zh, -not_auto, -good_fmt, float(t.get("_order", 0)))

    tracks.sort(key=_track_priority)
    for t in tracks:
        t.pop("_order", None)
    return tracks


def _fetch_caption_text(
    url: str,
    user_agent: str = "Mozilla/5.0",
    timeout: float = CAPTION_FETCH_TIMEOUT,
    max_bytes: int = CAPTION_MAX_BYTES,
) -> str:
    """Fetch a remote soft-caption track with strict timeout (<=5s) and size (<=512KB) caps."""
    if not _is_http_url(url):
        raise ValueError("invalid_caption_url")
    eff_timeout = max(0.5, min(CAPTION_FETCH_TIMEOUT, float(timeout)))
    eff_max = max(1024, min(CAPTION_MAX_BYTES, int(max_bytes)))
    req = urllib.request.Request(
        url.strip(),
        headers={
            "User-Agent": user_agent or "Mozilla/5.0",
            "Referer": "https://www.douyin.com/",
        },
    )
    with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
        cl_hdr = resp.headers.get("Content-Length") if hasattr(resp, "headers") and resp.headers else None
        if cl_hdr is not None:
            try:
                if int(cl_hdr) > eff_max:
                    raise ValueError("caption_too_large")
            except ValueError as e:
                if str(e) == "caption_too_large":
                    raise
        raw = resp.read(eff_max + 1)
    if len(raw) > eff_max:
        raise ValueError("caption_too_large")
    return raw.decode("utf-8", errors="replace")


def fetch_xhr_transcript(
    detail_obj: Optional[Dict[str, Any]],
    user_agent: str = "Mozilla/5.0",
    budget: Optional[ReadBudget] = None,
) -> Dict[str, Any]:
    """
    Attempt to obtain spoken transcript from already-captured aweme/detail soft caption tracks.
    Zero network calls when no soft caption tracks exist (typical on Douyin CN Web).
    Returns {"source": "xhr_caption"|"none", "language": str, "text": str, "segments": [...]}.
    """
    empty: Dict[str, Any] = {
        "source": "none",
        "language": "",
        "text": "",
        "segments": [],
    }
    tracks = extract_caption_tracks(detail_obj)
    if not tracks:
        return empty

    for track in tracks[:2]:
        # Support inline utterances/text if ever embedded directly in detail_obj
        segments: List[Dict[str, Any]] = []
        if track.get("inline_segments"):
            segments = parse_json_captions(track["inline_segments"])
        elif track.get("inline_text"):
            segments = parse_caption_content(track["inline_text"], fmt_hint=track.get("format", ""))

        if not segments:
            for url in (track.get("urls") or [])[:2]:
                if budget is not None and budget.expired():
                    return empty
                req_timeout = (
                    min(CAPTION_FETCH_TIMEOUT, budget.cap_timeout(CAPTION_FETCH_TIMEOUT, floor_s=0.5))
                    if budget is not None
                    else CAPTION_FETCH_TIMEOUT
                )
                if req_timeout <= 0:
                    return empty
                try:
                    raw_text = _fetch_caption_text(
                        url,
                        user_agent=user_agent,
                        timeout=req_timeout,
                        max_bytes=CAPTION_MAX_BYTES,
                    )
                    segments = parse_caption_content(raw_text, fmt_hint=track.get("format", ""))
                    if segments:
                        break
                except Exception:
                    continue

        if segments:
            joined = "\n".join(seg["text"] for seg in segments if seg.get("text")).strip()
            if joined:
                res: Dict[str, Any] = {
                    "source": "xhr_caption",
                    "language": str(track.get("language") or ""),
                    "text": cdpmod.sanitize_surrogates(joined),
                    "segments": segments,
                }
                if track.get("format"):
                    res["format"] = track["format"]
                return res

    return empty


def _extract_interaction_sticker_texts(stickers: Any) -> List[str]:
    """Extract clean readable text strings from aweme_detail.interaction_stickers."""
    if not isinstance(stickers, list):
        return []
    texts: List[str] = []
    seen = set()

    def _add(val: Any) -> None:
        if not isinstance(val, str):
            return
        s = cdpmod.sanitize_surrogates(re.sub(r"\s+", " ", val).strip())
        if s and s not in seen:
            seen.add(s)
            texts.append(s[:300])

    def _scan_obj(obj: Any) -> None:
        if isinstance(obj, str):
            trimmed = obj.strip()
            if trimmed.startswith(("{", "[")):
                try:
                    parsed = json.loads(trimmed)
                    _scan_obj(parsed)
                    return
                except Exception:
                    pass
            _add(trimmed)
        elif isinstance(obj, dict):
            for k in ("text", "title", "content", "label", "question", "option_text", "desc"):
                if isinstance(obj.get(k), str):
                    _add(obj[k])
            for k in ("options", "texts", "items"):
                if isinstance(obj.get(k), list):
                    for sub in obj[k]:
                        _scan_obj(sub)
        elif isinstance(obj, list):
            for sub in obj:
                _scan_obj(sub)

    for st in stickers:
        if not isinstance(st, dict):
            continue
        for key in ("text_info", "vote_info", "poll_struct", "flash_mob_info"):
            if st.get(key) is not None:
                _scan_obj(st[key])
        for key in ("text", "title", "content", "label"):
            if isinstance(st.get(key), str):
                _add(st[key])

    return texts


def extract_chapters_and_metadata(detail_obj: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Pure helper (zero network calls) extracting verified Douyin CN chapter/summary metadata
    from aweme/detail: chapter_abstract, chapter_list[], recommend_chapter_info, caption,
    and interaction_stickers text.
    """
    empty: Dict[str, Any] = {
        "chapter_abstract": "",
        "chapters": [],
        "chapter_source": "",
        "caption": "",
        "sticker_texts": [],
    }
    if not isinstance(detail_obj, dict):
        return empty

    rec_info = detail_obj.get("recommend_chapter_info")
    if isinstance(rec_info, str) and rec_info.strip().startswith("{"):
        try:
            rec_info = json.loads(rec_info)
        except Exception:
            rec_info = {}
    if not isinstance(rec_info, dict):
        rec_info = {}

    chapter_abstract = cdpmod.sanitize_surrogates(
        str(detail_obj.get("chapter_abstract") or rec_info.get("chapter_abstract") or "").strip()
    )

    raw_chapters = detail_obj.get("chapter_list")
    chapter_source = "chapter_list" if isinstance(raw_chapters, list) and raw_chapters else ""
    if not chapter_source:
        rec_list = rec_info.get("recommend_chapter_list") or rec_info.get("chapter_list")
        if isinstance(rec_list, list) and rec_list:
            raw_chapters = rec_list
            chapter_source = "recommend_chapter_info"
        else:
            raw_chapters = []

    duration_ms = _safe_int(detail_obj.get("duration") or (detail_obj.get("video") or {}).get("duration"), 0)
    duration_sec = (duration_ms / 1000.0) if duration_ms > 0 else 0.0

    # Determine whether chapter timestamps are in milliseconds or seconds uniformly across the list
    numeric_ts: List[float] = []
    for ch in raw_chapters:
        if not isinstance(ch, dict):
            continue
        raw_t = ch.get("timestamp")
        if raw_t is None or isinstance(raw_t, bool):
            continue
        try:
            numeric_ts.append(float(raw_t))
        except (TypeError, ValueError):
            pass
    max_ts = max(numeric_ts) if numeric_ts else 0.0
    ts_in_ms = (duration_sec > 0 and max_ts > duration_sec * 1.1) or (duration_sec == 0 and max_ts > 86400.0)

    chapters: List[Dict[str, Any]] = []
    for ch in raw_chapters:
        if not isinstance(ch, dict):
            continue
        desc_s = cdpmod.sanitize_surrogates(str(ch.get("desc") or "").strip())
        detail_s = cdpmod.sanitize_surrogates(str(ch.get("detail") or "").strip())
        if not desc_s and not detail_s:
            continue
        raw_t = ch.get("timestamp")
        ts_sec: Optional[float] = None
        if raw_t is not None and not isinstance(raw_t, bool):
            try:
                tv = float(raw_t)
                ts_sec = round((tv / 1000.0) if ts_in_ms else tv, 2)
            except (TypeError, ValueError):
                ts_sec = None
        chapters.append({
            "index": len(chapters) + 1,
            "timestamp_sec": ts_sec,
            "desc": desc_s,
            "detail": detail_s,
        })

    caption_text = cdpmod.sanitize_surrogates(str(detail_obj.get("caption") or "").strip())
    sticker_texts = _extract_interaction_sticker_texts(detail_obj.get("interaction_stickers"))

    return {
        "chapter_abstract": chapter_abstract,
        "chapters": chapters,
        "chapter_source": chapter_source if chapters else "",
        "caption": caption_text,
        "sticker_texts": sticker_texts,
    }


__all__ = [
    "_is_http_url",
    "_parse_caption_timestamp",
    "_clean_caption_text",
    "parse_vtt_or_srt",
    "parse_json_captions",
    "parse_caption_content",
    "extract_caption_tracks",
    "_fetch_caption_text",
    "fetch_xhr_transcript",
    "_extract_interaction_sticker_texts",
    "extract_chapters_and_metadata",
]
