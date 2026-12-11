from app.services.playback.stream_accel import rewrite_playlist


async def test_get_segment_chunked_uses_parallel_fetch(monkeypatch):
    from app.services.playback import stream_accel as sa

    calls: list[str] = []

    async def fake_chunked(url, headers, concurrency, chunks=None):
        calls.append("chunked")
        return b"chunked-bytes", "video/mp2t"

    async def fake_once(url, headers, concurrency, byte_range=None):
        calls.append("once")
        return b"single-bytes", "video/mp2t"

    monkeypatch.setattr(sa, "_fetch_segment_chunked", fake_chunked)
    monkeypatch.setattr(sa, "_fetch_segment_once", fake_once)
    sa._segments.clear()
    sa._inflight.clear()

    content, content_type = await sa.get_segment(
        "https://cdn.example.com/seg0.ts", {}, 16, chunked=True
    )

    assert content == b"chunked-bytes"
    assert content_type == "video/mp2t"
    assert calls == ["chunked"]
    sa._segments.clear()


def test_rewrites_relative_key_and_map_to_local_proxy():
    text = "\n".join(
        [
            "#EXTM3U",
            '#EXT-X-KEY:METHOD=AES-128,URI="key.key"',
            '#EXT-X-MAP:URI="init.mp4"',
            "#EXTINF:10,",
            "seg.ts",
        ]
    )
    rewritten, segments = rewrite_playlist(
        text,
        "https://cdn.example.com/20240408/wWDEE1OU/1000kb/hls/index.m3u8",
        30,
        "pl1",
    )

    assert "accel/resource?site_id=30&url=https%3A%2F%2Fcdn.example.com" in rewritten
    assert "key.key" in rewritten
    assert "init.mp4" in rewritten
    assert "/api/play/accel/segment?pl=pl1&i=0" in rewritten
    assert segments == [
        "https://cdn.example.com/20240408/wWDEE1OU/1000kb/hls/seg.ts"
    ]


def test_rewrites_absolute_key_path_to_local_proxy():
    text = "\n".join(
        [
            "#EXTM3U",
            '#EXT-X-KEY:METHOD=AES-128,URI="/20240408/wWDEE1OU/1000kb/hls/key.key"',
            "#EXTINF:10,",
            "seg.ts",
        ]
    )
    rewritten, _ = rewrite_playlist(
        text,
        "https://cdn.example.com/20240408/wWDEE1OU/1000kb/hls/index.m3u8",
        30,
        "pl1",
    )

    assert 'URI="/api/play/accel/resource?site_id=30&url=' in rewritten
    assert (
        "%2F20240408%2FwWDEE1OU%2F1000kb%2Fhls%2Fkey.key"
        in rewritten
    )
    assert "http://127.0.0.1:8000/20240408" not in rewritten


def test_rewrites_media_playlist_uri_to_m3u8_proxy():
    text = "#EXTM3U\n" '#EXT-X-MEDIA:TYPE=AUDIO,URI="audio.m3u8"\n'
    rewritten, _ = rewrite_playlist(
        text,
        "https://cdn.example.com/20240408/wWDEE1OU/1000kb/hls/index.m3u8",
        30,
        "pl1",
    )

    assert "/api/play/accel/m3u8?site_id=30&url=" in rewritten
