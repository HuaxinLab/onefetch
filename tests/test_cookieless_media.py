from __future__ import annotations

import pytest

from onefetch.adapters.bilibili import BilibiliAdapter
from onefetch.adapters.douyin import DouyinAdapter
from onefetch.adapters.wechat import WechatAdapter
from onefetch.adapters.zhihu import ZhihuAdapter
from onefetch.transcribe import TranscribeResult


def test_bilibili_supports_short_and_read_urls() -> None:
    adapter = BilibiliAdapter()
    assert adapter.supports("https://b23.tv/abc1234")
    assert adapter.supports("https://www.bilibili.com/read/cv12345678")
    assert adapter.supports("https://www.bilibili.com/opus/12345678")
    assert adapter.supports("https://www.bilibili.com/video/BV1uv411q7Mv")


def test_douyin_supports_video_note_short_and_modal_id() -> None:
    adapter = DouyinAdapter()
    assert adapter.supports("https://v.douyin.com/iRNBho6/")
    assert adapter.supports("https://www.iesdouyin.com/share/video/7159502937705270562/")
    assert adapter.supports("https://www.douyin.com/note/7159502937705270562")
    assert adapter.supports("https://www.douyin.com/jingxuan?modal_id=7159502937705270562")


async def test_douyin_cookieless_share_page_with_asr(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = DouyinAdapter()
    monkeypatch.setattr(adapter, "_load_cookie", lambda: "")

    async def fake_share_item(aweme_id: str) -> dict:
        return {
            "aweme_id": aweme_id,
            "desc": "测试抖音标题 #标签",
            "author": {"nickname": "测试作者"},
            "video": {
                "duration": 15000,
                "cover": {"url_list": ["https://example.com/cover.jpg"]},
                "play_addr": {
                    "uri": "v0200fg10000test",
                    "url_list": ["https://example.com/playwm/?video_id=v0200fg10000test"],
                },
            },
        }

    async def fake_transcribe_url(url: str, **kwargs) -> TranscribeResult:
        assert "playwm" not in url
        return TranscribeResult(text="大家好这是语音识别出来的文案", backend="mlx-whisper", language="zh")

    monkeypatch.setattr(adapter, "_fetch_share_item", fake_share_item)
    monkeypatch.setattr("onefetch.adapters.douyin.transcribe_url", fake_transcribe_url)

    feed = await adapter.crawl("https://www.douyin.com/video/7159502937705270562")
    assert feed.title == "测试抖音标题"
    assert feed.author == "测试作者"
    assert "语音识别出来的文案" in feed.body
    assert feed.metadata["render_mode"] == "share_page"
    assert feed.metadata["asr_backend"] == "mlx-whisper"


def test_wechat_extract_embedded_videos_prefers_compact_h264() -> None:
    raw_html = """
    <script>
    var video_page_infos = [{
      mp_video_trans_info: [
        {format_id: '10102', filesize: 5000000, url: 'https://mpvideo.qpic.cn/testvid.f10102.mp4?a=1\\x26b=2'},
        {format_id: '10002', filesize: 8000000, url: 'https://mpvideo.qpic.cn/testvid.f10002.mp4?a=1\\x26b=2'},
        {format_id: '10004', filesize: 2000000, url: 'https://mpvideo.qpic.cn/testvid.f10004.mp4?a=1\\x26b=2'}
      ]
    }];
    </script>
    """
    urls = WechatAdapter._extract_embedded_videos(raw_html)
    assert len(urls) == 1
    assert urls[0] == "https://mpvideo.qpic.cn/testvid.f10004.mp4?a=1&b=2"


async def test_zhihu_jina_reader_fallback_when_challenged(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = ZhihuAdapter()

    async def fake_fetch_html(url: str):
        return (
            "https://www.zhihu.com/account/unhuman?need_login=true",
            "<html><title>安全验证 - 知乎</title><body>请您登录后查看更多专业优质内容</body></html>",
            200,
            {},
            "http",
            {"status": "skipped", "reason": "test"},
        )

    async def fake_reader(url: str):
        return "测试知乎问题", "这是通过 jina reader 免登录兜底拿到的完整正文内容，长度足够通过检查。" * 3

    monkeypatch.setattr(adapter, "_fetch_html", fake_fetch_html)
    monkeypatch.setattr(adapter, "_fetch_via_reader_fallback", fake_reader)

    feed = await adapter.crawl("https://www.zhihu.com/question/19550225")
    assert feed.title == "测试知乎问题"
    assert "免登录兜底" in feed.body
    assert feed.metadata["render_mode"] == "jina_reader"
    assert feed.metadata["fallback_source"] == "r.jina.ai"
