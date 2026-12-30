"""Douyin adapter — cookie-less share-page extraction + local-first ASR, with optional Douyin AI fallback.

Modes (ONEFETCH_DOUYIN_MODE):
- auto (default): if cookie exists, try Douyin AI first, then fall back to cookie-less share page + ASR;
                  without cookie, go straight to cookie-less share page + ASR.
- share: always use cookie-less share page (iesdouyin.com) + local-first ASR (ignores cookie).
- ai: only use Douyin AI assistant (requires cookie).
"""

from __future__ import annotations

import json
import os
import re
from urllib.parse import parse_qs, unquote, urlparse

from onefetch.adapters.base import BaseAdapter
from onefetch.credentials import get_cookie_for_domains
from onefetch.http import create_async_client
from onefetch.models import FeedEntry
from onefetch.transcribe import transcribe_url

_ID_PATTERNS = [
    re.compile(r"/(?:video|note|slides|share/video|share/note|share/slides)/(\d{15,21})"),
    re.compile(r"[?&](?:modal_id|aweme_id|item_id|vid)=(\d{15,21})"),
]
_SHORT_LINK_RE = re.compile(r"(?:^|\.)(?:v\.douyin\.com|iesdouyin\.com)$", re.I)
_ROUTER_RE = re.compile(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", re.S)

_MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
)
_BASE_URL = "https://so-landing.douyin.com"
_AID = "6383"
_DEVICE_ID = "7621538686223533610"


class DouyinAdapter(BaseAdapter):
    id = "douyin"
    priority = 200

    def supports(self, url: str) -> bool:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not (host.endswith("douyin.com") or host.endswith("iesdouyin.com")):
            return False
        if _SHORT_LINK_RE.search(host):
            return True
        return bool(self._find_id(url))

    async def crawl(self, url: str) -> FeedEntry:
        mode = (os.environ.get("ONEFETCH_DOUYIN_MODE") or "auto").strip().lower()
        cookie = self._load_cookie() if mode != "share" else ""
        aweme_id = await self._resolve_aweme_id(url)

        if not aweme_id:
            raise RuntimeError(f"Cannot extract aweme_id from: {url}")

        # 1) Optional Douyin AI path when cookie is available and mode allows it
        if cookie and mode in {"auto", "ai"}:
            ai_feed = await self._crawl_via_ai(url, aweme_id, cookie)
            if ai_feed is not None:
                return ai_feed
            if mode == "ai":
                raise RuntimeError("Douyin AI assistant returned empty response (cookie may have expired).")

        if mode == "ai" and not cookie:
            raise RuntimeError(
                "Douyin AI requires login cookie. "
                "Run: bash scripts/setup_cookie.sh douyin.com"
            )

        # 2) Cookie-less share page extraction + local-first ASR
        return await self._crawl_via_share_page(url, aweme_id)

    async def _crawl_via_ai(self, url: str, aweme_id: str, cookie: str) -> FeedEntry | None:
        try:
            summary = await self._ai_stream(aweme_id, "总结视频内容", cookie)
            transcript = await self._ai_stream(
                aweme_id,
                "给我完整的视频文字版/字幕，不要省略任何内容",
                cookie,
                deep_think=True,
            )
        except Exception:
            return None

        parts = []
        if summary:
            parts.append("## 视频总结\n")
            parts.append(summary)
        if transcript:
            parts.append("\n\n## 完整文字版\n")
            parts.append(transcript)
        body = "\n".join(parts).strip()
        if not body:
            return None

        title = self._extract_title(summary or transcript)
        return FeedEntry(
            source_url=url,
            canonical_url=f"https://www.douyin.com/video/{aweme_id}",
            crawler_id=self.id,
            title=title or f"抖音视频 {aweme_id}",
            body=body,
            metadata={"platform": "douyin", "aweme_id": aweme_id, "render_mode": "douyin_ai"},
        )

    async def _crawl_via_share_page(self, url: str, aweme_id: str) -> FeedEntry:
        item = await self._fetch_share_item(aweme_id)
        desc = (item.get("desc") or "").strip()
        author = ((item.get("author") or {}).get("nickname") or "").strip() or None
        video = item.get("video") or {}
        images_raw = item.get("images") or []
        cover_list = ((video.get("cover") or video.get("origin_cover") or {}).get("url_list")) or []
        cover = cover_list[0] if cover_list else ""

        # Image-note (图集)
        if images_raw:
            images: list[str] = []
            for img in images_raw:
                lst = img.get("url_list") or []
                pick = next((u for u in lst if "jpeg" in u or ".jpg" in u), None) or (lst[0] if lst else "")
                if pick:
                    images.append(pick)
            parts: list[str] = []
            if desc:
                parts.append(desc)
            for idx in range(1, len(images) + 1):
                parts.append(f"[IMG:{idx}]")
            return FeedEntry(
                source_url=url,
                canonical_url=f"https://www.douyin.com/note/{aweme_id}",
                crawler_id=self.id,
                title=self._clean_title(desc) or f"抖音图文 {aweme_id}",
                author=author,
                body="\n\n".join(parts),
                images=images,
                metadata={
                    "platform": "douyin",
                    "content_type": "images",
                    "aweme_id": aweme_id,
                    "render_mode": "share_page",
                    "image_count": len(images),
                },
            )

        # Video: build watermark-free candidate URLs (prefer 540p/720p for fast audio extraction)
        play = video.get("play_addr") or {}
        uri = play.get("uri") or ""
        raw_urls = [u.replace("playwm", "play") for u in (play.get("url_list") or []) if u]
        candidates: list[str] = []
        if uri:
            candidates.append(f"https://aweme.snssdk.com/aweme/v1/play/?video_id={uri}&ratio=540p&line=0")
            candidates.append(f"https://www.iesdouyin.com/aweme/v1/play/?video_id={uri}&ratio=720p&line=0")
        for u in raw_urls:
            if u not in candidates:
                candidates.append(u)

        transcript_text = ""
        asr_backend = "none"
        asr_error = ""
        dl_headers = {"User-Agent": _MOBILE_UA, "Referer": "https://www.douyin.com/"}
        for cand_url in candidates:
            res = await transcribe_url(cand_url, use_ytdlp=False, headers=dl_headers)
            asr_backend = res.backend
            asr_error = res.error
            if res.text:
                transcript_text = res.text
                break
            if res.backend in {"none", "off"}:
                break

        sections: list[str] = []
        if desc:
            sections.append(f"文案：\n{desc}")
        if transcript_text:
            sections.append(f"语音转文字（{asr_backend}）：\n{transcript_text}")
        elif asr_error:
            sections.append(f"（未获取到语音转文字：{asr_error}）")

        images_out = [cover] if cover and cover.startswith("http") else []
        duration_raw = video.get("duration") or 0
        duration = round(duration_raw / 1000) if duration_raw > 1000 else duration_raw

        return FeedEntry(
            source_url=url,
            canonical_url=f"https://www.douyin.com/video/{aweme_id}",
            crawler_id=self.id,
            title=self._clean_title(desc) or f"抖音视频 {aweme_id}",
            author=author,
            body="\n\n".join(sections),
            images=images_out,
            metadata={
                "platform": "douyin",
                "content_type": "video",
                "aweme_id": aweme_id,
                "duration": duration,
                "render_mode": "share_page",
                "asr_backend": asr_backend,
            },
        )

    async def _fetch_share_item(self, aweme_id: str) -> dict:
        headers = {
            "User-Agent": _MOBILE_UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://www.douyin.com/",
        }
        last_err = "抖音分享页解析失败"
        async with create_async_client(timeout=20, follow_redirects=True, headers=headers) as client:
            for kind in ("video", "note"):
                try:
                    resp = await client.get(f"https://www.iesdouyin.com/share/{kind}/{aweme_id}/")
                    resp.raise_for_status()
                except Exception as exc:
                    last_err = f"请求抖音分享页失败: {exc}"
                    continue
                m = _ROUTER_RE.search(resp.text)
                if not m:
                    last_err = "分享页未包含 _ROUTER_DATA"
                    continue
                data = json.loads(m.group(1))
                for page in (data.get("loaderData") or {}).values():
                    if not isinstance(page, dict):
                        continue
                    res = page.get("videoInfoRes")
                    if not res:
                        continue
                    items = res.get("item_list") or []
                    if items:
                        return items[0]
                    flt = res.get("filter_list") or []
                    if flt:
                        reason = flt[0].get("detail_msg") or flt[0].get("notice") or flt[0].get("filter_reason") or "作品不可见"
                        raise RuntimeError(f"抖音返回：{reason}")
                last_err = "分享页里没有作品数据"
        raise RuntimeError(last_err)

    @staticmethod
    def _find_id(url: str) -> str:
        for pat in _ID_PATTERNS:
            m = pat.search(url)
            if m:
                return m.group(1)
        return ""

    async def _resolve_aweme_id(self, url: str) -> str:
        """Extract aweme_id from URL, following redirects for short links."""
        aid = self._find_id(url) or self._find_id(unquote(url))
        if aid:
            return aid

        headers = {"User-Agent": _MOBILE_UA, "Accept-Language": "zh-CN,zh;q=0.9"}
        try:
            async with create_async_client(timeout=15, follow_redirects=True, headers=headers) as client:
                resp = await client.get(url)
                final = str(resp.url)
                aid = self._find_id(final) or self._find_id(unquote(final))
                if aid:
                    return aid
                q = parse_qs(urlparse(final).query)
                for vals in q.values():
                    if vals:
                        aid = self._find_id(unquote(vals[0]))
                        if aid:
                            return aid
        except Exception:
            pass
        return ""

    async def _ai_stream(
        self, aweme_id: str, keyword: str, cookie: str, *, deep_think: bool = False
    ) -> str:
        """Call Douyin AI stream API and return text response."""
        import httpx

        params = {
            "keyword": keyword,
            "ai_search_enter_from_group_id": aweme_id,
            "aid": _AID,
            "device_id": _DEVICE_ID,
            "search_channel": "aweme_ai_chat",
            "search_type": "ai_chat_search",
            "ai_page_type": "ai_chat",
            "token": "search",
            "count": "5",
            "cursor": "0",
            "version_code": "32.1.0",
            "enter_from": "search_result",
            "enter_method": "ai_input",
            "search_source": "ai_input",
            "enable_ai_tab_new_framework": "1",
            "need_integration_card": "1",
            "enable_ai_search_deep_think": "1" if deep_think else "0",
            "ai_chat_message_use_lynx": "1",
            "pc_ai_search_enable_ruyi": "1",
            "pc_ai_search_enable_rich_media": "0",
        }

        headers = {
            "Cookie": cookie,
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Referer": f"{_BASE_URL}/",
        }

        full_text = ""
        with httpx.Client(timeout=120, verify=False) as client:
            with client.stream(
                "GET",
                f"{_BASE_URL}/douyin/select/v1/ai/stream/",
                params=params,
                headers=headers,
            ) as resp:
                if resp.status_code != 200:
                    return ""
                for line in resp.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        d = json.loads(line[5:])
                    except json.JSONDecodeError:
                        continue
                    spans = _find_key_deep(d, "generation_spans")
                    for span_list in spans:
                        if not isinstance(span_list, list):
                            continue
                        for span in span_list:
                            if not isinstance(span, dict) or span.get("type") != 2:
                                continue
                            text_obj = span.get("text")
                            if isinstance(text_obj, dict):
                                content = text_obj.get("content", "")
                                if content:
                                    full_text += content
                            elif isinstance(text_obj, str) and text_obj:
                                full_text += text_obj

        return full_text

    @staticmethod
    def _load_cookie() -> str:
        return get_cookie_for_domains(
            ["douyin.com", "www.douyin.com"],
            parse_json_cookie=True,
        )

    @staticmethod
    def _clean_title(desc: str) -> str:
        text = re.sub(r"#\S+", "", desc or "").strip()
        text = re.sub(r"\s+", " ", text)
        return text[:80] if text else (desc or "")[:80]

    @staticmethod
    def _extract_title(text: str) -> str:
        """Try to extract a title from the AI response."""
        for line in text.splitlines():
            line = line.strip().lstrip("#").strip().strip("*").strip()
            if len(line) > 5:
                return line[:80]
        return ""


def _find_key_deep(obj, target_key, depth=0):
    results = []
    if depth > 15:
        return results
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == target_key:
                results.append(v)
            results.extend(_find_key_deep(v, target_key, depth + 1))
    elif isinstance(obj, list):
        for item in obj:
            results.extend(_find_key_deep(item, target_key, depth + 1))
    return results
