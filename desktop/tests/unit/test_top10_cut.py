"""Top list is cut to 10 and Top audio resolves against the Top digest's own date."""
import json

import tts_service
from web_reader import build_reader_site


def _vid(n: int) -> str:
    return f"{n:011d}"


def test_data_json_caps_top_items_and_uses_top_digest_date_for_audio(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "1")
    monkeypatch.delenv("TOP_DIGEST_COUNT", raising=False)
    summaries, audio, site = tmp_path / "summaries", tmp_path / "audio", tmp_path / "site"
    for d in (summaries, audio, site):
        d.mkdir()
    sources = tmp_path / "sources.json"
    sources.write_text("[]")

    top_date, earlier_date = "2026-10-09", "2026-10-08"
    # Dates are walked newest-first, so the older channel day used to leak into Top audio paths.
    (summaries / f"{earlier_date}_Other_digest.html").write_text("<html><body><h1>Other</h1></body></html>")
    (summaries / f"{top_date}_Top_20_digest.html").write_text("<html><body><table></table></body></html>")
    (summaries / f"{top_date}_Top_20_digest.json").write_text(json.dumps({"items": [
        {"rank": i, "title": f"Video {i}", "video_id": _vid(i),
         "url": f"https://www.youtube.com/watch?v={_vid(i)}", "source_name": "Src"}
        for i in range(1, 16)
    ]}))
    (audio / f"summary_video_{top_date}_{_vid(1)}.mp3").write_bytes(b"mp3")

    build_reader_site(summaries, audio, site, sources)
    items = json.loads((site / "data.json").read_text())["top20"]["items"]

    assert [it["rank"] for it in items] == list(range(1, 11))
    assert items[0]["audio_url"] == f"audio/summary_video_{top_date}_{_vid(1)}.mp3"


def test_top_digest_count_env_overrides_cap(tmp_path, monkeypatch):
    import web_reader

    monkeypatch.setenv("TOP_DIGEST_COUNT", "5")
    assert web_reader._top_items_limit() == 5
    monkeypatch.setenv("TOP_DIGEST_COUNT", "bogus")
    assert web_reader._top_items_limit() == 10


def test_tts_finds_top_sidecar_for_any_count(tmp_path):
    (tmp_path / "2026-12-05_TubeLM_Top_10_digest.json").write_text("{}")
    (tmp_path / "2026-12-04_TubeLM_Top_20_digest.json").write_text("{}")
    (tmp_path / "2026-12-05_Physionic_digest.json").write_text("{}")

    found = tts_service._top_digest_sidecar(tmp_path, "2026-12-05")
    assert found is not None and found.name == "2026-12-05_TubeLM_Top_10_digest.json"
    assert tts_service._top_digest_sidecar(tmp_path, "2026-12-06") is None


def test_config_default_is_ten():
    import config
    import top10_service

    assert config.Config.__dataclass_fields__["top_digest_count"].default == 10
    assert top10_service.DEFAULT_TOP_DIGEST_COUNT == 10


def test_top_candidates_recover_missing_video_id_from_url():
    import top10_service

    cands = top10_service._source_candidates({
        "channel_name": "Src", "source_type": "youtube", "summary_text": "",
        "videos": [
            {"title": "No id", "url": "https://www.youtube.com/watch?v=abcdefghijk"},
            {"title": "Short", "url": "https://youtu.be/ABCDEFGHIJK", "video_id": ""},
            {"title": "Has id", "url": "https://www.youtube.com/watch?v=zzzzzzzzzzz", "video_id": "zzzzzzzzzzz"},
        ],
    })
    assert [c.get("video_id") for c in cands] == ["abcdefghijk", "ABCDEFGHIJK", "zzzzzzzzzzz"]
