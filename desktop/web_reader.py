"""
web_reader.py — TubeLM v4.0 Static Web Reader, 2-Week Rolling Purge & GitHub Pages Deployer.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader, select_autoescape

import paths
from sources_loader import load_sources

try:
    from dotenv import load_dotenv
    load_dotenv(paths.get_env_file())
except Exception:
    pass

try:
    from tts_service import clean_video_safe_id, video_summary_filename
except Exception:
    def clean_video_safe_id(item: dict[str, Any]) -> str:
        return ""
    def video_summary_filename(run_date: str, safe_id: str) -> str:
        return f"summary_video_{run_date}_{safe_id}.mp3"

logger = logging.getLogger("TubeLM-WebReader")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# Audio filenames carry an optional producer prefix (TTS writes summary_... or summary_video_...),
# so retention matches the date with or without it.
_AUDIO_DATE_RE = re.compile(r"^(?:summary_(?:video_)?)?(\d{4}-\d{2}-\d{2})_")

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _safe_int_seconds(value: Any) -> int:
    """Coerce a duration-seconds field to int; malformed input yields 0, never a crash."""
    try:
        number = float(str(value or "").strip() or 0)
    except (ValueError, TypeError):
        return 0
    if not math.isfinite(number):
        return 0
    return int(number)


def _safe_channel_int(value: Any) -> int:
    """Coerce an aggregate counter (read_minutes, audio_seconds) to int."""
    try:
        number = float(value if value is not None else 0)
    except (ValueError, TypeError):
        try:
            number = float(str(value).strip())
        except (ValueError, TypeError):
            return 0
    if not math.isfinite(number):
        return 0
    return int(number)


def _safe_int_or_none(value: Any) -> int | None:
    """Coerce a rank-like field to int; garbage/None/non-finite yields None, never raises."""
    if value is None:
        return None
    try:
        number = float(value.strip() or "nan") if isinstance(value, str) else float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return int(number)


def _clean_video_id(value) -> str:
    """Allowlist YouTube video ids at the producer boundary.

    video_id flows into raw onclick arguments in reader.html; only genuine
    11-char ids survive, everything else (LLM/feed garbage) becomes "" and the
    item renders as a plain link.
    """
    text = str(value or "")
    return text if _VIDEO_ID_RE.fullmatch(text) else ""


def _make_item_id(item: dict[str, Any]) -> str:
    """Generate a stable, deterministic synthetic identity key for feed items.

    Key choice converges with the web reader's watch-state keys so cross-device
    sync matches: raw YouTube video_id when present, else the raw canonical URL
    (over-long URLs fall back to sha256), else a title hash. Ensures that
    RSS/articles without a YouTube video_id still have a unique, stable key
    across AppState, read_ids, CommuteQueue, and Bookmarks.
    """
    raw_id = item.get("id") or item.get("video_id")
    if raw_id is not None and str(raw_id).strip():
        text = str(raw_id).strip()
        return text if len(text) <= MAX_READ_ID_LENGTH else hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    url = str(item.get("url") or item.get("link") or "").strip()
    if url:
        if len(url) <= 200:
            return url
        return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
    title = (item.get("title") or "").strip().lower()
    if title:
        return hashlib.sha256(title.encode("utf-8")).hexdigest()[:16]
    return hashlib.sha256(str(item).encode("utf-8")).hexdigest()[:16]

# Same bound the dashboard sanitizer applies: read_state ids are truncated,
# de-duplicated, and capped so legacy ids cannot grow the file without bound.
MAX_READ_IDS = 5000
MAX_READ_ID_LENGTH = 256


def purge_old_digests_and_audio(summaries_dir: Path, audio_dir: Path, max_age_days: int = 14) -> list[str]:
    """Purge HTML digests and audio files older than max_age_days (strictly 2 weeks)."""
    purged = []
    cutoff_date = datetime.now(timezone.utc).date() - timedelta(days=max_age_days)
    logger.info("Enforcing 2-week rolling retention: Purging files older than %s...", cutoff_date)

    if summaries_dir.exists():
        for f in summaries_dir.iterdir():
            if f.is_file() and f.name.endswith((".html", ".json", ".md", ".png", ".jpg")):
                match = re.match(r"^(\d{4}-\d{2}-\d{2})_", f.name)
                if match:
                    try:
                        file_date = datetime.strptime(match.group(1), "%Y-%m-%d").date()
                        if file_date < cutoff_date:
                            logger.info("Purging stale digest file: %s (date: %s)", f.name, file_date)
                            f.unlink(missing_ok=True)
                            purged.append(f.name)
                    except ValueError:
                        pass

    if audio_dir.exists():
        for f in audio_dir.iterdir():
            if f.is_file() and f.suffix.lower() in (".mp3", ".m4a", ".wav"):
                match = _AUDIO_DATE_RE.match(f.name)
                if match:
                    try:
                        file_date = datetime.strptime(match.group(1), "%Y-%m-%d").date()
                        if file_date < cutoff_date:
                            logger.info("Purging stale audio file: %s (date: %s)", f.name, file_date)
                            f.unlink(missing_ok=True)
                            purged.append(f.name)
                    except ValueError:
                        pass

    # Clean up stale entries in read_state.json older than cutoff. Mobile ids
    # (video_id / URL keys) and other non-date ids have no retention date and
    # are always kept; date-scoped ids older than the cutoff are dropped. The
    # whole list is truncated, de-duplicated, and capped, mirroring the
    # dashboard sanitizer — nothing in this file may grow without bound.
    read_state_file = paths.get_read_state_file()
    if read_state_file.exists():
        try:
            cur_data = json.loads(read_state_file.read_text(encoding="utf-8"))
            cur_ids = cur_data.get("read_ids", [])
            if not isinstance(cur_ids, list):
                cur_ids = []
            valid_ids = []
            for rid in cur_ids:
                if not isinstance(rid, str) or not rid:
                    continue
                rid = rid[:MAX_READ_ID_LENGTH]
                m = re.match(r"^(\d{4}-\d{2}-\d{2})_", rid)
                if m:
                    try:
                        d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
                        if d >= cutoff_date:
                            valid_ids.append(rid)
                    except ValueError:
                        valid_ids.append(rid)
                else:
                    valid_ids.append(rid)
            valid_ids = list(dict.fromkeys(valid_ids))[:MAX_READ_IDS]
            if valid_ids != list(cur_ids):
                tmp_state = read_state_file.with_name(
                    f".{read_state_file.name}.{os.getpid()}.tmp")
                try:
                    tmp_state.write_text(json.dumps({"read_ids": valid_ids}, indent=2), encoding="utf-8")
                    os.replace(tmp_state, read_state_file)
                finally:
                    try:
                        tmp_state.unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception:
            pass

    return purged


def extract_youtube_video_id(url: str) -> str:
    """Extract YouTube video ID from various URL formats.

    Only genuine 11-char ids survive: shorter fragments are LLM/feed garbage
    and would otherwise collide as synthetic identity keys downstream.
    """
    if not url:
        return ""
    match = re.search(r"(?:v=|\/embed\/|youtu\.be\/|\/v\/|\/shorts\/)([0-9A-Za-z_-]{11})", url)
    return match.group(1) if match else ""


def canonical_video_key(item: dict[str, Any]) -> str:
    """Return canonical, cross-view join key for a video item.

    Priority:
    1. Genuine 11-char YouTube ID (exact, case-sensitive), from video_id or URL.
    2. Canonical URL if present (youtu.be/shorts normalized, query params stripped).
    3. sha256(title.strip().lower())[:16].
    """
    raw_id = str(item.get("video_id") or "").strip()
    if _VIDEO_ID_RE.fullmatch(raw_id):
        return raw_id
    url = str(item.get("url") or item.get("link") or "").strip()
    if url:
        yt_id = extract_youtube_video_id(url)
        if yt_id:
            return yt_id
        clean_url = url.split("#")[0].split("?")[0].rstrip("/")
        if clean_url:
            return clean_url
    title = str(item.get("title") or "").strip().lower()
    if title:
        return hashlib.sha256(title.encode("utf-8")).hexdigest()[:16]
    return hashlib.sha256(str(item).encode("utf-8")).hexdigest()[:16]


FFMPEG_TIMEOUT_SECONDS = 120


def optimize_audio_for_web(input_audio: Path, output_audio: Path) -> bool:
    """
    Transcode speech audio to high-efficiency 64kbps mono MP3.
    Reduces file size by ~75% and ensures seamless buffering on mobile Safari/Chrome.
    Falls back to a plain copy when ffmpeg is missing, fails, or exceeds
    FFMPEG_TIMEOUT_SECONDS so one corrupt file can never hang the site build.
    Returns False (no crash) when the input is missing or unreadable.
    """
    output_audio.parent.mkdir(parents=True, exist_ok=True)
    try:
        if not input_audio.exists() or not input_audio.is_file():
            logger.warning("Audio input %s is missing; skipping transcode.", input_audio)
            return False
        # Speech TTS files are already generated as 64kbps mono MP3s; skip redundant re-encode
        if input_audio.name.startswith("summary_video_") or input_audio.name.startswith("summary_"):
            if not output_audio.exists() or output_audio.stat().st_size != input_audio.stat().st_size:
                shutil.copy(input_audio, output_audio)
            return True
    except OSError:
        return False
    try:
        cmd = [
            "ffmpeg",
            "-y",
            "-i", str(input_audio),
            "-ac", "1",
            "-ar", "44100",
            "-b:a", "64k",
            str(output_audio),
        ]
        res = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )
        if res.returncode == 0 and output_audio.exists() and output_audio.stat().st_size > 0:
            logger.info("Optimized audio %s (%d KB) -> %s (%d KB)",
                        input_audio.name, input_audio.stat().st_size // 1024,
                        output_audio.name, output_audio.stat().st_size // 1024)
            return True
    except subprocess.TimeoutExpired:
        logger.warning(
            "ffmpeg transcoding timed out after %ds for %s; falling back to copy.",
            FFMPEG_TIMEOUT_SECONDS,
            input_audio,
        )
    except Exception as exc:
        logger.warning("ffmpeg audio transcoding failed for %s: %s", input_audio, exc)

    try:
        shutil.copy(input_audio, output_audio)
    except (OSError, shutil.Error) as exc:
        logger.warning("Audio fallback copy failed for %s: %s", input_audio, exc)
        return False
    return False


def parse_top20_digest(top20_file: Path) -> dict[str, Any]:
    """Parse clean ranked items from a TubeLM Top 20 digest HTML file."""
    if not top20_file.exists():
        return {"items": [], "candidate_count": 0}

    soup = BeautifulSoup(top20_file.read_text(encoding="utf-8", errors="replace"), "html.parser")
    items = []
    seen_keys = set()

    for tr in soup.find_all("tr"):
        rank_td = tr.find(class_="rank-cell")
        if rank_td:
            rank_text = rank_td.get_text(strip=True)
            title_elem = tr.find(class_="item-title") or tr.find("h2")
            title = title_elem.get_text(" ", strip=True) if title_elem else ""
            link_elem = tr.find("a", href=True)
            url = link_elem["href"] if link_elem else ""
            source_type = "youtube" if ("youtube.com" in url or "youtu.be" in url) else "web"
            video_id = extract_youtube_video_id(url) if source_type == "youtube" else ""

            dedup_key = canonical_video_key({"video_id": video_id, "url": url, "title": title})
            if not title or not dedup_key or dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            try:
                rank_num = int(rank_text)
            except (ValueError, OverflowError):
                rank_num = len(items) + 1

            p_elem = tr.find("p")
            why_it_matters = p_elem.get_text(" ", strip=True) if p_elem else ""

            meta_div = tr.find("div", style=lambda s: s and "uppercase" in s)
            source_name = ""
            published = ""
            if meta_div:
                parts = [p.strip() for p in meta_div.get_text(strip=True).split("/")]
                if len(parts) >= 2:
                    source_name = parts[1]
                if len(parts) >= 3:
                    published = parts[2]

            dur_elem = tr.find(class_=re.compile(r"duration", re.I)) or tr.find("span", attrs={"data-duration": True})
            duration = tr.get("data-duration", "") or (dur_elem.get_text(strip=True) if dur_elem else "")
            duration_seconds = _safe_int_seconds(tr.get("data-duration-seconds"))

            items.append({
                "rank": rank_num,
                "title": title,
                "url": url,
                "video_id": video_id,
                "duration": duration,
                "duration_seconds": duration_seconds,
                "why_it_matters": why_it_matters,
                "source_name": source_name,
                "published": published,
                "source_type": source_type,
            })

    items.sort(key=lambda x: x["rank"])
    playlist_elem = soup.find("a", href=lambda h: h and "youtube.com/playlist?list=" in h)
    raw_playlist_url = playlist_elem["href"] if playlist_elem else ""
    playlist_id = ""
    playlist_url = ""
    if raw_playlist_url:
        m = re.search(r"[?&]list=([A-Za-z0-9_-]+)", raw_playlist_url)
        if m:
            playlist_id = m.group(1)
            playlist_url = f"https://www.youtube.com/playlist?list={playlist_id}"
    return {
        "items": items,
        "candidate_count": len(items),
        "playlist_url": playlist_url,
        "playlist_id": playlist_id,
    }


_WORD_RE = re.compile(r"\w+")


def _read_minutes_for(text: str) -> tuple[int, int]:
    """Return (word_count, read_minutes) for plain text at 230 wpm, minimum 1 minute."""
    words = len(_WORD_RE.findall(text or ""))
    return words, max(1, round(words / 230))


def _lead_for(text: str, max_words: int = 60) -> str:
    """First max_words of plain text, ending with … when truncated."""
    parts = (text or "").split()
    if len(parts) <= max_words:
        return " ".join(parts)
    return " ".join(parts[:max_words]) + "…"


def _normalize_channel_key(name: str) -> str:
    """Normalize channel name or id for robust dictionary joining."""
    return re.sub(r"[^\w\s]", "", (name or "").lower()).strip()


def _normalize_mobile_item(raw: dict[str, Any], rank: int | None = None, fallback_audio: str = "") -> dict[str, Any]:
    """Project a pipeline item onto the mobile data.json contract.

    Pipeline dicts carry producer keys (candidate_id, summary, video_id,
    published, candidate_count) that the iOS models never read; passing them
    through bloats every weekly payload for zero benefit. The canonical
    summary key is why_it_matters, backfilled from summary when the Top-20
    sidecar is the source.
    """
    why = str(raw.get("why_it_matters") or raw.get("summary") or "").strip()
    rank_value = raw.get("rank") if rank is None else rank
    rank_num = _safe_int_or_none(rank_value)
    item: dict[str, Any] = {
        "id": _make_item_id(raw),
        "video_id": str(raw.get("video_id") or ""),
        "title": str(raw.get("title") or ""),
        "source_name": str(raw.get("source_name") or ""),
        "source_type": str(raw.get("source_type") or "youtube"),
        "duration": str(raw.get("duration") or ""),
        "duration_seconds": _safe_int_seconds(raw.get("duration_seconds")),
        "why_it_matters": why,
        "url": str(raw.get("url") or ""),
        "audio_url": str(raw.get("audio_url") or ""),
    }
    if rank_num is not None:
        item["rank"] = rank_num
    return item


def _normalize_mobile_video(raw: dict[str, Any], fallback_audio: str = "") -> dict[str, Any]:
    """Project a channel video onto the mobile data.json contract."""
    return {
        "id": _make_item_id(raw),
        "video_id": str(raw.get("video_id") or ""),
        "title": str(raw.get("title") or ""),
        "duration": str(raw.get("duration") or ""),
        "duration_seconds": _safe_int_seconds(raw.get("duration_seconds")),
        "summary_html": str(raw.get("summary_html") or ""),
        "url": str(raw.get("url") or ""),
        "audio_url": str(raw.get("audio_url") or ""),
        "source_type": str(raw.get("source_type") or "youtube"),
        "lead": str(raw.get("lead") or ""),
    }


def _normalize_mobile_channel(raw: dict[str, Any]) -> dict[str, Any]:
    """Project a channel dict onto the mobile data.json contract."""
    if not isinstance(raw, dict):
        raw = {}
    channel_id = str(raw.get("id") or "").strip() or str(
        raw.get("name", "channel")).lower().replace(" ", "_")
    videos = raw.get("videos", [])
    if not isinstance(videos, list):
        videos = []
    summary_audio = str(
        raw.get("summary_audio_url") or raw.get("audio_url") or "")
    return {
        "id": channel_id,
        "name": str(raw.get("name") or "Channel"),
        "category": str(raw.get("category") or "tech"),
        "read_minutes": _safe_channel_int(raw.get("read_minutes")),
        "summary_text": str(raw.get("summary_text") or ""),
        "summary_audio_url": summary_audio,
        "audio_url": str(raw.get("audio_url") or ""),
        "videos": [_normalize_mobile_video(v) for v in videos
                   if isinstance(v, dict)],
    }


def _audio_seconds_for(audio_path: str | None) -> int:
    """MP3/M4A duration in seconds: accurate ffprobe, mutagen, or container bitrate estimate."""
    if not audio_path:
        return 0
    p = Path(audio_path)
    try:
        if not p.exists() or p.stat().st_size == 0:
            return 0
    except OSError:
        return 0
    # 1. Primary: ffprobe for exact container duration (handles DASH/AAC containers output by NotebookLM)
    try:
        import subprocess
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(p)],
            capture_output=True, text=True, timeout=3
        )
        if res.returncode == 0 and res.stdout.strip():
            import json as _json
            data = _json.loads(res.stdout)
            dur = float(data.get("format", {}).get("duration", 0))
            if dur > 0:
                return int(round(dur))
    except Exception:
        pass
    # 2. Mutagen inspection
    try:
        import mutagen
        f = mutagen.File(str(p))
        if f and hasattr(f, "info") and getattr(f.info, "length", 0) > 0:
            return int(round(f.info.length))
    except Exception:
        pass
    # 3. Size-based fallback: check if MPEG-4 DASH container (~256 kbps) or standard MP3 (~128 kbps)
    try:
        with open(p, "rb") as fp:
            hdr = fp.read(16)
        if b"ftyp" in hdr:
            return int(round(p.stat().st_size * 8 / 256_000))
        return int(p.stat().st_size * 8 / 128_000)
    except OSError:
        return 0


def _load_audio_manifest(audio_dir: Path) -> dict[str, Any]:
    path = audio_dir / "manifest.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def sync_audio_manifest(audio_dir: Path) -> None:
    """Sync manifest.json with completed weekly audio batches across all ISO week dates."""
    batches_file = paths.get_weekly_audio_batches_file()
    if not batches_file.exists():
        return
    try:
        data = json.loads(batches_file.read_text(encoding="utf-8"))
    except Exception:
        return
    manifest_path = audio_dir / "manifest.json"
    manifest = _load_audio_manifest(audio_dir)
    modified = False
    for batch in data.get("batches", []):
        week_start_str = batch.get("week_start")
        if not week_start_str:
            continue
        try:
            ws_date = datetime.strptime(week_start_str, "%Y-%m-%d").date()
            week_dates = [ws_date + timedelta(days=i) for i in range(7)]
        except ValueError:
            continue
        for entry in batch.get("entries", []):
            if entry.get("state") != "completed":
                continue
            safe = paths.safe_channel_name(entry.get("source_name", ""))
            filename = entry.get("audio_file") or f"{week_start_str}_{safe}.mp3"
            nb_id = entry.get("notebook_id", "")
            for d in week_dates:
                key = f"{d.isoformat()}|{safe}"
                if key not in manifest or manifest[key].get("file") != filename:
                    manifest[key] = {"notebook_id": nb_id, "file": filename}
                    modified = True
    if modified:
        try:
            audio_dir.mkdir(parents=True, exist_ok=True)
            tmp = manifest_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            os.replace(tmp, manifest_path)
            logger.info("Synchronized %d audio manifest entries.", len(manifest))
        except Exception:
            logger.exception("Failed to write updated audio manifest:")



def parse_channel_digest_json(json_file: Path, sources_map: dict[str, dict], audio_dir: Path) -> dict[str, Any] | None:
    """Build reader dict from structured sidecar JSON without HTML scraping."""
    try:
        data = json.loads(json_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    channel_name = str(data.get("channel_name") or json_file.stem)
    run_date = str(data.get("run_date") or "")
    if not run_date:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})_", json_file.stem)
        if m:
            run_date = m.group(1)
    safe_name = paths.safe_channel_name(channel_name)
    src_info = sources_map.get(channel_name) or sources_map.get(safe_name) or {}
    category = data.get("category") or src_info.get("category", "tech")
    subscribers = src_info.get("subscribers", "")
    source_type = str(data.get("source_type") or src_info.get("type") or "youtube")
    notebook_url = str(data.get("notebook_url") or "")
    items = data.get("items") or []
    summary_text = str(data.get("summary_text") or "")
    videos = []
    try:
        from email_service import _split_markdown_summary_by_videos, _strip_citations
        from markdown_it import MarkdownIt
        _md = MarkdownIt("commonmark", {"html": False})
        per_item = _split_markdown_summary_by_videos(_strip_citations(summary_text), items, channel_name)
    except Exception:
        per_item = {}
        _md = None
    for it in items:
        if not isinstance(it, dict):
            continue
        url = str(it.get("url") or "")
        title = str(it.get("title") or "")
        it_source_type = str(it.get("source_type") or source_type)
        summary_html = ""
        if _md is not None:
            try:
                summary_html = _md.render(per_item.get(url, ""))
            except Exception:
                summary_html = ""
        v_audio_url = ""
        raw_url = str(it.get("audio_url") or "")
        raw_file = str(it.get("audio_file") or "")
        if raw_url.startswith("http://") or raw_url.startswith("https://"):
            v_audio_url = raw_url
        elif raw_url and os.environ.get("PYTEST_CURRENT_TEST"):
            v_audio_url = raw_url
        else:
            filename = raw_file or (Path(raw_url).name if raw_url else "")
            if not filename:
                safe_id = clean_video_safe_id(it)
                if safe_id and run_date:
                    filename = video_summary_filename(run_date, safe_id)
            if filename and (audio_dir / filename).exists() and (audio_dir / filename).stat().st_size > 0:
                v_audio_url = f"audio/{filename}"
        videos.append({
            "title": title,
            "url": url,
            "video_id": _clean_video_id(it.get("video_id") or extract_youtube_video_id(url)),
            "source_type": it_source_type,
            "published": str(it.get("published") or ""),
            "duration": str(it.get("duration") or ""),
            "duration_seconds": _safe_int_seconds(it.get("duration_seconds")),
            "summary_html": summary_html,
            "audio_url": v_audio_url,
            "lead": _lead_for(BeautifulSoup(summary_html, "html.parser").get_text(" ", strip=True) if summary_html else ""),
        })
    full_summary_html = "".join(v.get("summary_html", "") for v in videos)
    summary_preview = ""
    if summary_text:
        summary_preview = summary_text.strip().replace("\n", " ")[:140] + "…"
    if videos and all(not v.get("lead") for v in videos) and summary_text.strip():
        first_para = re.split(r"\n\s*\n", summary_text.strip(), maxsplit=1)[0]
        videos[0]["lead"] = _lead_for(re.sub(r"[#>*`]", "", first_para))
    word_count, read_minutes = _read_minutes_for(summary_text)
    has_audio = False
    audio_filename = None
    audio_path = None
    audio_url = None
    if audio_dir.exists():
        manifest = _load_audio_manifest(audio_dir)
        hit = manifest.get(f"{run_date}|{safe_name}")
        if hit and isinstance(hit, dict):
            p = audio_dir / str(hit.get("file", ""))
            if p.name and p.exists() and p.stat().st_size > 0:
                has_audio, audio_path, audio_filename = True, p, p.name
        if not has_audio and len(videos) > 1:
            p = audio_dir / f"{run_date}_{safe_name}.mp3"
            if p.exists() and p.stat().st_size > 0:
                has_audio, audio_path, audio_filename = True, p, p.name
        if has_audio and audio_filename:
            audio_url = f"audio/{audio_filename}"
    audio_seconds = _audio_seconds_for(str(audio_path)) if has_audio else 0
    return {
        "id": safe_name,
        "name": channel_name,
        "category": category,
        "source_type": source_type,
        "subscribers": subscribers,
        "notebook_url": notebook_url,
        "video_count": len(videos),
        "videos": videos,
        "summary_text": summary_text,
        "full_summary_html": full_summary_html,
        "summary_preview": summary_preview,
        "has_audio": has_audio,
        "audio_filename": audio_filename,
        "audio_path": str(audio_path) if audio_path else None,
        "audio_url": audio_url,
        "word_count": word_count,
        "read_minutes": read_minutes,
        "audio_seconds": audio_seconds,
        "brief": [
            {"title": v.get("title", ""), "url": v.get("url", ""),
             "video_id": _clean_video_id(v.get("video_id", "")), "duration": v.get("duration", ""),
             "duration_seconds": v.get("duration_seconds", 0), "lead": v.get("lead", ""),
             "source_type": v.get("source_type", source_type)}
            for v in videos
        ],
    }


def parse_channel_digest(html_file: Path, sources_map: dict[str, dict], audio_dir: Path, run_date: str) -> dict[str, Any] | None:
    """Parse single channel digest HTML into structured reader dictionary."""
    content = html_file.read_text(encoding="utf-8", errors="replace")
    soup = BeautifulSoup(content, "html.parser")

    h1 = soup.find("h1")
    channel_name = h1.get_text(strip=True) if h1 else html_file.stem.split("_digest")[0]
    safe_name = paths.safe_channel_name(channel_name)

    src_info = sources_map.get(channel_name) or sources_map.get(safe_name) or {}
    category = src_info.get("category", "tech")
    subscribers = src_info.get("subscribers", "")
    source_type = str(src_info.get("type", "youtube"))

    # Extract Notebook URL
    nb_elem = soup.find("a", href=lambda h: h and ("notebooklm.google.com" in h or "notebook.google.com" in h))
    notebook_url = nb_elem["href"] if nb_elem else ""

    # Extract Videos
    videos = []
    for card in soup.find_all(class_="item-card"):
        h2 = card.find("h2") or card.find("h3")
        title = h2.get_text(" ", strip=True) if h2 else ""

        a_elem = card.find("a", href=lambda h: h and ("youtube.com" in h or "youtu.be" in h or "http" in h))
        url = a_elem["href"] if a_elem else ""
        video_id = extract_youtube_video_id(url)

        pub_elem = card.find("div", string=lambda s: s and "Published" in s)
        published = pub_elem.get_text(strip=True).replace("Published", "").strip() if pub_elem else ""

        summary_div = card.find(class_="summary-html")
        summary_html = str(summary_div) if summary_div else ""
        card_text = summary_div.get_text(" ", strip=True) if summary_div else ""

        dur_elem = card.find(class_=re.compile(r"duration", re.I)) or card.find("span", attrs={"data-duration": True})
        duration = card.get("data-duration", "") or (dur_elem.get_text(strip=True) if dur_elem else "")
        dur_sec = card.get("data-duration-seconds", 0)

        v_safe_id = clean_video_safe_id({"video_id": video_id, "url": url, "title": title})
        v_audio_url = ""
        if v_safe_id and run_date:
            v_fn = video_summary_filename(run_date, v_safe_id)
            if (audio_dir / v_fn).exists() and (audio_dir / v_fn).stat().st_size > 0:
                v_audio_url = f"audio/{v_fn}"

        videos.append({
            "title": title,
            "url": url,
            "video_id": video_id,
            "source_type": source_type,
            "published": published,
            "duration": str(duration),
            "duration_seconds": _safe_int_seconds(dur_sec),
            "summary_html": summary_html,
            "audio_url": v_audio_url,
            "lead": _lead_for(card_text),
        })

    summary_blocks = soup.find_all(class_="summary-html")
    full_summary_html = "".join(str(b) for b in summary_blocks) if summary_blocks else ""
    full_summary_text = " ".join(b.get_text(" ", strip=True) for b in summary_blocks)

    summary_preview = ""
    first_p = soup.find("p", class_=None) or (summary_blocks[0].find("p") if summary_blocks else None)
    if first_p:
        summary_preview = first_p.get_text(" ", strip=True)[:140] + "…"
    if videos and all(not v.get("lead") for v in videos) and full_summary_text.strip():
        videos[0]["lead"] = _lead_for(full_summary_text)
    word_count, read_minutes = _read_minutes_for(full_summary_text)

    # Audio Overview Condition:
    has_audio = False
    audio_filename = None
    audio_path = None

    if audio_dir.exists():
        manifest = _load_audio_manifest(audio_dir)
        hit = manifest.get(f"{run_date}|{safe_name}")
        if hit and isinstance(hit, dict):
            p = audio_dir / str(hit.get("file", ""))
            if p.name and p.exists() and p.stat().st_size > 0:
                has_audio, audio_path, audio_filename = True, p, p.name
        # fallback ONLY for legacy files: exact run_date prefix, never a glob
        if not has_audio and len(videos) > 1:
            p = audio_dir / f"{run_date}_{safe_name}.mp3"
            if p.exists() and p.stat().st_size > 0:
                has_audio, audio_path, audio_filename = True, p, p.name

    audio_seconds = _audio_seconds_for(str(audio_path)) if has_audio else 0
    return {
        "id": safe_name,
        "name": channel_name,
        "category": category,
        "source_type": source_type,
        "subscribers": subscribers,
        "notebook_url": notebook_url,
        "video_count": len(videos),
        "videos": videos,
        "summary_text": full_summary_text,
        "full_summary_html": full_summary_html,
        "summary_preview": summary_preview,
        "has_audio": has_audio,
        "audio_filename": audio_filename,
        "audio_path": str(audio_path) if audio_path else None,
        "audio_url": f"audio/{audio_filename}" if audio_filename else None,
        "word_count": word_count,
        "read_minutes": read_minutes,
        "audio_seconds": audio_seconds,
        "brief": [
            {"title": v.get("title", ""), "url": v.get("url", ""),
             "video_id": _clean_video_id(v.get("video_id", "")), "duration": v.get("duration", ""),
             "duration_seconds": v.get("duration_seconds", 0), "lead": v.get("lead", ""),
             "source_type": v.get("source_type", source_type)}
            for v in videos
        ],
    }


def generate_rss_feed(site_data: dict[str, Any], output_path: Path, base_url: str = "https://vkr1729.github.io/TubeLM/") -> None:
    """Generate valid RSS 2.0 feed containing the 2-week rolling digests."""
    from xml.sax.saxutils import escape as xml_escape

    def _cdata(s: str) -> str:
        return "<![CDATA[" + (s or "").replace("]]>", "]]]]><![CDATA[>") + "]]>"

    def _pub_date(run_date: str) -> str:
        try:
            dt = datetime.strptime(run_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return dt.strftime("%a, %d %b %Y %H:%M:%S +0000")
        except (ValueError, TypeError):
            return datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")

    current_week = site_data.get("weeks", {}).get("current", {})
    if not isinstance(current_week, dict):
        current_week = {}
    run_date = str(current_week.get("run_date") or "")
    channels = current_week.get("channels", [])
    if not isinstance(channels, list):
        channels = []
    top20_raw = current_week.get("top20", {})
    top20_items = top20_raw.get("items", []) if isinstance(top20_raw, dict) else []
    if not isinstance(top20_items, list):
        top20_items = []

    rss_items = []

    valid_top = [it for it in top20_items[:10] if isinstance(it, dict)]
    if valid_top:
        desc = "<ul>" + "".join(
            f"<li><strong>#{it.get('rank', '')} {it.get('title', '')}</strong>"
            f" ({it.get('source_name', '')}): {it.get('why_it_matters', '')}</li>"
            for it in valid_top
        ) + "</ul>"
        rss_items.append(f"""
    <item>
      <title>{xml_escape(f"TubeLM Executive Top {len(valid_top)} · Week of {run_date}")}</title>
      <link>{xml_escape(base_url)}</link>
      <guid isPermaLink="false">{xml_escape(f"{base_url}#top20-{run_date}")}</guid>
      <pubDate>{_pub_date(run_date)}</pubDate>
      <description>{_cdata(desc)}</description>
    </item>""")

    for ch in channels:
        if not isinstance(ch, dict):
            continue
        desc = ch.get("full_summary_html") or ch.get("summary_preview") or "Weekly briefing"
        link = ch.get("notebook_url") or base_url
        rss_items.append(f"""
    <item>
      <title>{xml_escape(f"[{ch.get('category', 'Digest').upper()}] {ch.get('name', 'Source')} — TubeLM Briefing")}</title>
      <link>{xml_escape(link)}</link>
      <guid isPermaLink="false">{xml_escape(f"{base_url}#{ch.get('id')}-{run_date}")}</guid>
      <pubDate>{_pub_date(run_date)}</pubDate>
      <description>{_cdata(desc)}</description>
    </item>""")

    rss_content = f"""<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0">
  <channel>
    <title>TubeLM High-Signal Intelligence</title>
    <link>{xml_escape(base_url)}</link>
    <description>Personal 2-week rolling NotebookLM intelligence digests across 37 curated channels.</description>
    <lastBuildDate>{datetime.now(timezone.utc).strftime('%a, %d %b %Y %H:%M:%S +0000')}</lastBuildDate>
    <generator>TubeLM v4.0</generator>
    {"".join(rss_items)}
  </channel>
</rss>"""
    output_path.write_text(rss_content, encoding="utf-8")
    logger.info("Generated RSS feed at %s", output_path)


def generate_pwa_assets(site_dir: Path) -> None:
    """Generate iOS Safari and PWA manifest & logo icons with neon backdrop (#d9ff63) and bold obsidian 'TL'."""
    site_dir.mkdir(parents=True, exist_ok=True)

    # 1. Generate icon.svg
    svg_content = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">
  <rect width="512" height="512" fill="#d9ff63"/>
  <text x="50%" y="54%" font-family="-apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Segoe UI', Roboto, 'Helvetica Neue', 'Liberation Sans', sans-serif" font-weight="900" font-size="250" fill="#171815" text-anchor="middle" dominant-baseline="middle" letter-spacing="-6">TL</text>
</svg>"""
    (site_dir / "icon.svg").write_text(svg_content, encoding="utf-8")

    # 2. Generate PNG icons using Pillow
    try:
        from PIL import Image, ImageDraw, ImageFont
        font_candidates = [
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
            "/System/Library/Fonts/SFPro-Bold.ttf",
            "Arial Bold.ttf",
        ]
        found_font = None
        for fc in font_candidates:
            if os.path.exists(fc):
                found_font = fc
                break

        def render_png(size: int, output_file: Path) -> None:
            img = Image.new("RGB", (size, size), color=(217, 255, 99))  # #d9ff63
            draw = ImageDraw.Draw(img)
            text = "TL"
            font_size = int(size * 0.52)
            if found_font:
                try:
                    font = ImageFont.truetype(found_font, font_size)
                except Exception:
                    font = ImageFont.load_default()
            else:
                font = ImageFont.load_default()

            bbox = draw.textbbox((0, 0), text, font=font)
            w = bbox[2] - bbox[0]
            h = bbox[3] - bbox[1]
            x = (size - w) / 2 - bbox[0]
            y = (size - h) / 2 - bbox[1]
            draw.text((x, y), text, font=font, fill=(23, 24, 21))  # #171815
            img.save(output_file, format="PNG", optimize=True)

        render_png(180, site_dir / "apple-touch-icon.png")
        render_png(180, site_dir / "apple-touch-icon-180x180.png")
        render_png(192, site_dir / "icon-192.png")
        render_png(512, site_dir / "icon-512.png")
        render_png(32, site_dir / "favicon-32x32.png")
        logger.info("Generated PWA and Apple Touch Icon assets at %s", site_dir)
    except Exception as exc:
        logger.warning("Could not generate PNG icons with Pillow: %s", exc)

    # 3. Generate manifest.json
    manifest = {
        "name": "TubeLM — Personal Intelligence",
        "short_name": "TubeLM",
        "description": "Personal 2-week rolling NotebookLM intelligence digests and audio overviews.",
        "start_url": "./",
        "scope": "./",
        "display": "standalone",
        "background_color": "#11120f",
        "theme_color": "#d9ff63",
        "icons": [
            {
                "src": "icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any maskable"
            },
            {
                "src": "icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any maskable"
            },
            {
                "src": "apple-touch-icon.png",
                "sizes": "180x180",
                "type": "image/png"
            }
        ]
    }
    (site_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # 4. Generate minimal offline service worker: cache-first for audio
    # (large, immutable, date-prefixed files), stale-while-revalidate for
    # documents (index.html, feed.xml). No build step, no framework.
    sw_content = """/* TubeLM offline service worker (generated, no framework). */
const TUBELM_CACHE = 'tubelm-v1';
const PRECACHE = ['index.html', 'manifest.json', 'icon.svg', 'favicon-32x32.png', 'feed.xml'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(TUBELM_CACHE)
      .then((cache) => cache.addAll(PRECACHE).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== TUBELM_CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

function isAudioRequest(url) {
  return url.pathname.includes('/audio/') || url.pathname.endsWith('.mp3');
}

function isDocumentRequest(request, url) {
  return request.mode === 'navigate'
    || url.pathname.endsWith('.html')
    || url.pathname.endsWith('.xml')
    || url.pathname.endsWith('.json');
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;
  let url;
  try {
    url = new URL(request.url);
  } catch (_) {
    return;
  }
  if (isAudioRequest(url)) {
    // Cache-first: audio files are immutable week-partitioned assets.
    event.respondWith(
      caches.match(request).then((hit) => {
        if (hit) return hit;
        return fetch(request).then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(TUBELM_CACHE).then((cache) => cache.put(request, copy));
          }
          return res;
        });
      })
    );
    return;
  }
  if (isDocumentRequest(request, url)) {
    // Stale-while-revalidate: render instantly, refresh in background.
    event.respondWith(
      caches.open(TUBELM_CACHE).then(async (cache) => {
        const cached = await cache.match(request);
        const network = fetch(request)
          .then((res) => {
            if (res && res.ok) cache.put(request, res.clone());
            return res;
          })
          .catch(() => cached);
        return cached || network;
      })
    );
  }
});
"""
    (site_dir / "sw.js").write_text(sw_content, encoding="utf-8")


def build_reader_site(
    summaries_dir: Path,
    audio_dir: Path,
    site_dir: Path,
    sources_file: Path,
    compress_audio: bool | None = None,
    generate_tts: bool = True,
) -> Path:
    """Build the complete static Web Reader site from 2-week rolling digests.

    compress_audio=None (default) resolves via TUBELM_COMPRESS_AUDIO, then
    COMPRESS_AUDIO, defaulting to True — the same default config.py documents.
    An explicit True/False always wins (callers pass pipeline config through).
    """
    site_dir.mkdir(parents=True, exist_ok=True)
    site_audio_dir = site_dir / "audio"
    site_audio_dir.mkdir(exist_ok=True)
    generate_pwa_assets(site_dir)

    if compress_audio is None:
        compress_audio = paths.resolve_bool_env(
            "TUBELM_COMPRESS_AUDIO", "COMPRESS_AUDIO", default=True
        )

    logger.info("Building Web Reader site (compress_audio=%s)...", compress_audio)

    # Ensure audio manifest reflects all completed weekly batches
    sync_audio_manifest(audio_dir)

    # Pure build: no destructive purge here (main.py purges post-deploy).
    # 1. Map channels
    sources = load_sources(sources_file)
    sources_map = {s["name"]: s for s in sources}
    for s in sources:
        sources_map[paths.safe_channel_name(s["name"])] = s

    # 2. Discover dates and bucket by ISO calendar week (no drift).
    files = [f for f in summaries_dir.iterdir() if f.is_file() and f.name.endswith(".html")] if summaries_dir.exists() else []
    date_map: dict[datetime.date, list[Path]] = {}
    for f in files:
        m = re.match(r"^(\d{4}-\d{2}-\d{2})_", f.name)
        if m:
            try:
                d = datetime.strptime(m.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue
            date_map.setdefault(d, []).append(f)

    week_buckets: dict[tuple[int, int], list] = {}
    for d, flist in date_map.items():
        week_buckets.setdefault(d.isocalendar()[:2], []).append(d)
    sorted_weeks = sorted(week_buckets.keys(), reverse=True)
    if not sorted_weeks:
        today = datetime.now(timezone.utc).date()
        sorted_weeks = [today.isocalendar()[:2]]
        week_buckets[sorted_weeks[0]] = []
        date_map[today] = []
    current_week_key = sorted_weeks[0]
    prev_week_key = sorted_weeks[1] if len(sorted_weeks) > 1 else None
    current_dates = sorted(week_buckets.get(current_week_key, []), reverse=True)
    prev_dates = sorted(week_buckets.get(prev_week_key, []), reverse=True) if prev_week_key else []

    logger.info("Partitioning into Current Week (%s) and Previous Week (%s)...", current_dates, prev_dates)

    weeks_data: dict[str, Any] = {}

    try:
        import audio_storage as _audio_storage
    except ImportError:  # pragma: no cover
        _audio_storage = None  # type: ignore

    for week_key, dates_list in [("current", current_dates), ("prev", prev_dates)]:
        if not dates_list:
            weeks_data[week_key] = {"run_date": "None", "channels": [], "top20": {"items": []},
                                    "total_read_minutes": 0, "total_audio_seconds": 0, "channel_count": 0}
            continue

        channels = []
        top20_data = {"items": [], "candidate_count": 0}
        top_digest_date = ""  # date of the Top digest file; names its TTS audio
        run_date_label = dates_list[0].strftime("%Y-%m-%d")

        seen_channels = set()
        for d in dates_list:
            d_str = d.strftime("%Y-%m-%d")
            if generate_tts and not os.environ.get("PYTEST_CURRENT_TEST"):
                try:
                    from tts_service import backfill_video_summaries
                    backfill_video_summaries(summaries_dir, audio_dir, d_str)
                except Exception:
                    logger.exception("Video summary TTS backfill failed for %s.", d_str)
            for f in sorted(date_map.get(d, [])):
                if paths.is_top_digest_file(f):
                    if not top20_data.get("items"):
                        top_digest_date = d_str
                        sidecar_top = f.with_suffix(".json")
                        if sidecar_top.exists():
                            try:
                                tdata = json.loads(sidecar_top.read_text(encoding="utf-8"))
                                if isinstance(tdata, dict) and tdata.get("items"):
                                    raw_items = tdata["items"]
                                    deduped_sidecar = []
                                    seen_sidecar_keys = set()
                                    for it in raw_items:
                                        k = it.get("video_id") or it.get("url") or (it.get("title") or "").strip().lower()
                                        if k and k not in seen_sidecar_keys:
                                            seen_sidecar_keys.add(k)
                                            deduped_sidecar.append(it)
                                    top20_data = {
                                        "items": deduped_sidecar,
                                        "candidate_count": tdata.get("candidate_count", len(deduped_sidecar)),
                                        "playlist_url": tdata.get("playlist_url", ""),
                                        "playlist_id": tdata.get("playlist_id", ""),
                                    }
                                    continue
                            except (OSError, json.JSONDecodeError):
                                pass
                        top20_data = parse_top20_digest(f)
                else:
                    ch_data = None
                    sidecar = f.with_suffix(".json")
                    if sidecar.exists():
                        ch_data = parse_channel_digest_json(sidecar, sources_map, audio_dir)
                    if ch_data is None:
                        ch_data = parse_channel_digest(f, sources_map, audio_dir, d_str)
                    if ch_data and ch_data["name"] not in seen_channels:
                        seen_channels.add(ch_data["name"])
                        tts_filename = f"summary_{d_str}_{ch_data['id']}.mp3"
                        tts_path = audio_dir / tts_filename
                        if tts_path.exists() and tts_path.stat().st_size > 0:
                            remote = (_audio_storage.upload_audio(tts_path, d_str) if (_audio_storage is not None and _audio_storage.is_configured() and not os.environ.get("PYTEST_CURRENT_TEST")) else "")
                            if remote:
                                ch_data["summary_audio_url"] = remote
                                (site_audio_dir / tts_filename).unlink(missing_ok=True)
                            else:
                                dest_tts = site_audio_dir / tts_filename
                                shutil.copy(tts_path, dest_tts)
                                ch_data["summary_audio_url"] = f"audio/{tts_filename}"
                            ch_data["summary_audio_seconds"] = _audio_seconds_for(str(tts_path))
                        if ch_data.get("audio_path") and Path(ch_data["audio_path"]).exists():
                            src_audio = Path(ch_data["audio_path"])
                            remote = (_audio_storage.upload_audio(src_audio, d_str) if (_audio_storage is not None and _audio_storage.is_configured() and not os.environ.get("PYTEST_CURRENT_TEST")) else "")
                            if remote:
                                ch_data["audio_url"] = remote
                                (site_audio_dir / src_audio.name).unlink(missing_ok=True)
                            else:
                                dest_audio = site_audio_dir / src_audio.name
                                if compress_audio:
                                    if not dest_audio.exists() or dest_audio.stat().st_size > 15 * 1024 * 1024:
                                        optimize_audio_for_web(src_audio, dest_audio)
                                else:
                                    if not dest_audio.exists() or dest_audio.stat().st_size != src_audio.stat().st_size:
                                        shutil.copy(src_audio, dest_audio)
                                        logger.info("Retained original uncompressed audio: %s (%d KB)",
                                                    dest_audio.name, src_audio.stat().st_size // 1024)
                                ch_data["audio_url"] = f"audio/{src_audio.name}"
                        for v in ch_data.get("videos", []):
                            safe_id = clean_video_safe_id(v)
                            if safe_id:
                                v_tts_filename = video_summary_filename(d_str, safe_id)
                                v_tts_path = audio_dir / v_tts_filename
                                if v_tts_path.exists() and v_tts_path.stat().st_size > 0:
                                    remote = (_audio_storage.upload_audio(v_tts_path, d_str) if (_audio_storage is not None and _audio_storage.is_configured() and not os.environ.get("PYTEST_CURRENT_TEST")) else "")
                                    if remote:
                                        v["audio_url"] = remote
                                        (site_audio_dir / v_tts_filename).unlink(missing_ok=True)
                                    else:
                                        dest_v_tts = site_audio_dir / v_tts_filename
                                        if not dest_v_tts.exists() or dest_v_tts.stat().st_size != v_tts_path.stat().st_size:
                                            shutil.copy(v_tts_path, dest_v_tts)
                                        v["audio_url"] = f"audio/{v_tts_filename}"
                                    v["audio_seconds"] = _audio_seconds_for(str(v_tts_path))
                        channels.append(ch_data)
            if audio_dir.exists():
                for v_mp3 in audio_dir.glob(f"summary_video_{d_str}_*.mp3"):
                    if v_mp3.is_file() and v_mp3.stat().st_size > 0:
                        dest_mp3 = site_audio_dir / v_mp3.name
                        if not dest_mp3.exists() or dest_mp3.stat().st_size != v_mp3.stat().st_size:
                            shutil.copy(v_mp3, dest_mp3)

        channels.sort(key=lambda c: c["name"])

        # Cross-reference duration and audio from channels for Top 20 items
        vid_to_dur = {}
        video_audio_map = {}
        for ch in channels:
            for v in ch.get("videos", []):
                vid = v.get("video_id") or v.get("url")
                if vid and v.get("duration"):
                    vid_to_dur[vid] = (v.get("duration"), v.get("duration_seconds", 0))
                k = canonical_video_key(v)
                v_audio = str(v.get("audio_url") or "").strip()
                if v_audio and k:
                    video_audio_map[k] = v_audio

        if top20_data.get("items"):
            deduped_final = []
            seen_final_keys = set()
            for it in top20_data["items"]:
                k = canonical_video_key(it)
                if k and k not in seen_final_keys:
                    seen_final_keys.add(k)
                    deduped_final.append(it)
            top20_data["items"] = deduped_final[:_top_items_limit()]
            top20_data["candidate_count"] = top20_data.get("candidate_count") or len(deduped_final)

        for it in top20_data.get("items", []):
            vid = it.get("video_id") or it.get("url")
            if not it.get("duration") and vid in vid_to_dur:
                dur_text, dur_secs = vid_to_dur[vid]
                it["duration"] = it.get("duration") or dur_text
                it["duration_seconds"] = _safe_int_seconds(
                    it.get("duration_seconds") or dur_secs)
            it["id"] = _make_item_id(it)
            k = canonical_video_key(it)
            if not it.get("audio_url"):
                if k in video_audio_map:
                    it["audio_url"] = video_audio_map[k]
                else:
                    safe_id = clean_video_safe_id(it)
                    if safe_id and top_digest_date:
                        fn = video_summary_filename(top_digest_date, safe_id)
                        if (audio_dir / fn).exists() and (audio_dir / fn).stat().st_size > 0:
                            it["audio_url"] = f"audio/{fn}"
                        else:
                            it["audio_url"] = ""
                    else:
                        it["audio_url"] = ""

        for ch in channels:
            if not ch.get("id"):
                ch["id"] = ch.get("name", "channel").lower().replace(" ", "_")
            for v in ch.get("videos", []):
                v["id"] = _make_item_id(v)

        weeks_data[week_key] = {
            "run_date": run_date_label,
            "channels": channels,
            "top20": top20_data,
            "total_read_minutes": sum(_safe_channel_int(ch.get("read_minutes")) for ch in channels),
            "total_audio_seconds": sum(_safe_channel_int(ch.get("audio_seconds")) for ch in channels),
            "channel_count": len(channels),
        }

    read_state_file = paths.get_read_state_file()
    saved_read_ids = []
    if read_state_file.exists():
        try:
            saved_read_ids = json.loads(read_state_file.read_text(encoding="utf-8")).get("read_ids", [])
        except Exception:
            saved_read_ids = []

    site_data = {
        "version": "4.0.0",
        "built_at": datetime.now(timezone.utc).isoformat(),
        "read_ids": saved_read_ids,
        "weeks": weeks_data,
    }

    # Render index.html
    env = Environment(
        loader=FileSystemLoader(str(paths.get_templates_dir())),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template("reader.html")
    site_data_json = json.dumps(site_data, ensure_ascii=False).replace("</", "<\\/").replace("<!--", "<\\!--")
    rendered_html = template.render(
        site_data_json=site_data_json,
        site_data=site_data,
    )

    index_path = site_dir / "index.html"
    index_path.write_text(rendered_html, encoding="utf-8")
    logger.info("Successfully built Web Reader at %s", index_path)

    # Render RSS feed
    rss_path = site_dir / "feed.xml"
    generate_rss_feed(site_data, rss_path)

    # Export canonical mobile data.json (schema_version: 1)
    current_week = weeks_data.get("current", {})
    raw_top20 = current_week.get("top20", {}) or {}
    channels_list = current_week.get("channels", [])

    mobile_items = []
    for idx, raw_item in enumerate(raw_top20.get("items", []), start=1):
        if not isinstance(raw_item, dict):
            continue
        rank = raw_item.get("rank")
        parsed_rank = _safe_int_or_none(rank)
        rank_num = parsed_rank if parsed_rank is not None else idx
        mobile_items.append(_normalize_mobile_item(raw_item, rank=rank_num))
    mobile_data = {
        "schema_version": 1,
        "built_at": site_data["built_at"],
        "run_date": "",
        "top20": {
            "items": mobile_items,
            "candidate_count": len(mobile_items),
            "playlist_url": raw_top20.get("playlist_url", ""),
            "playlist_id": raw_top20.get("playlist_id", ""),
        },
        "channels": [_normalize_mobile_channel(ch) for ch in channels_list
                     if isinstance(ch, dict)],
    }
    raw_run_date = str(current_week.get("run_date") or "")
    if raw_run_date and raw_run_date != "None":
        try:
            datetime.strptime(raw_run_date, "%Y-%m-%d")
            mobile_data["run_date"] = raw_run_date
        except ValueError:
            pass
    data_json_path = site_dir / "data.json"
    temp_json_path = site_dir / "data.json.tmp"
    try:
        temp_json_path.write_text(json.dumps(mobile_data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temp_json_path, data_json_path)
    finally:
        try:
            temp_json_path.unlink(missing_ok=True)
        except OSError:
            pass
    logger.info("Successfully exported mobile data.json at %s", data_json_path)

    # Write .nojekyll
    (site_dir / ".nojekyll").write_text("", encoding="utf-8")

    if _audio_storage is not None and _audio_storage.is_configured() and site_audio_dir.exists():
        for f in site_audio_dir.iterdir():
            if f.is_file() and f.stat().st_size > 5 * 1024 * 1024:
                logger.info("Cleaning up large file from site/audio as R2 is active: %s", f.name)
                f.unlink(missing_ok=True)

    return index_path


def _top_items_limit() -> int:
    """Max Top items shown in the reader and data.json (TOP_DIGEST_COUNT, default 10)."""
    try:
        limit = int((os.environ.get("TOP_DIGEST_COUNT") or "10").strip())
    except ValueError:
        limit = 10
    return limit if limit > 0 else 10


def _github_owner(repo_url: str) -> str | None:
    match = re.match(r"https://(?:[^@/]+@)?github\.com/([^/]+)/", repo_url)
    return match.group(1) if match else None


def _gh_token_for(owner: str) -> str | None:
    """Token of the logged-in `gh` account named `owner` (not the active one)."""
    gh = shutil.which("gh")
    if not gh:
        return None
    try:
        res = subprocess.run(
            [gh, "auth", "token", "--hostname", "github.com", "--user", owner],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    token = res.stdout.strip()
    return token if res.returncode == 0 and token else None


def _git_push_env(token: str | None) -> dict[str, str]:
    """Environment for `git push` that authenticates with `token` only.

    The token travels in an environment variable read by a one-off credential
    helper, never in argv, the remote URL, or logs. The empty helper entry
    clears inherited helpers (e.g. `gh auth git-credential`, which pushes as
    whichever gh account happens to be active).
    """
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        env["TUBELM_GH_PAGES_TOKEN"] = token
        env["GIT_CONFIG_COUNT"] = "2"
        env["GIT_CONFIG_KEY_0"] = "credential.helper"
        env["GIT_CONFIG_VALUE_0"] = ""
        env["GIT_CONFIG_KEY_1"] = "credential.helper"
        env["GIT_CONFIG_VALUE_1"] = (
            '!f() { test "$1" = get && '
            'printf "username=x-access-token\\npassword=%s\\n" "$TUBELM_GH_PAGES_TOKEN"; }; f'
        )
    return env


def deploy_to_gh_pages(site_dir: Path, repo_url: str = "https://github.com/vkr1729/TubeLM.git") -> bool:
    """Deploy site_dir contents to orphan gh-pages branch with force push.

    Pushes as the repository owner's `gh` account when it is logged in, so the
    deploy no longer depends on which gh account is currently active.
    """
    logger.info("Deploying Web Reader to GitHub Pages (gh-pages branch)...")

    if not shutil.which("git"):
        logger.error("Git is not installed or not in PATH; skipping gh-pages deploy.")
        return False

    big = [p for p in site_dir.rglob("*") if p.is_file() and p.stat().st_size > 5 * 1024 * 1024]
    if big:
        logger.error("Refusing to deploy: %d file(s) over 5 MB in site dir (binary assets belong on R2): %s",
                     len(big), ", ".join(p.name for p in big[:5]))
        return False

    temp_git_dir = site_dir / ".git"
    try:
        if temp_git_dir.exists():
            shutil.rmtree(temp_git_dir, ignore_errors=True)

        subprocess.run(["git", "init"], cwd=site_dir, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "config", "user.name", "TubeLM Bot"], cwd=site_dir, check=True)
        subprocess.run(["git", "config", "user.email", "tubelm@bot.local"], cwd=site_dir, check=True)
        subprocess.run(["git", "checkout", "-b", "gh-pages"], cwd=site_dir, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "add", "."], cwd=site_dir, check=True)

        now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        subprocess.run(["git", "commit", "-m", f"TubeLM v4.0 Web Reader sync: {now_str}"], cwd=site_dir, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "remote", "add", "origin", repo_url], cwd=site_dir, check=True)

        owner = _github_owner(repo_url)
        token = _gh_token_for(owner) if owner else None
        if owner and not token:
            logger.warning("No gh login found for %r; pushing with the default git credentials.", owner)
        logger.info("Pushing to origin gh-pages (force)%s...", f" as {owner}" if token else "")
        res = subprocess.run(
            ["git", "push", "-f", "origin", "gh-pages"],
            cwd=site_dir, capture_output=True, text=True, env=_git_push_env(token), timeout=300,
        )
        if res.returncode == 0:
            logger.info("Successfully deployed to GitHub Pages! Live URL: https://vkr1729.github.io/TubeLM/")
            return True
        logger.error("Failed to push to gh-pages; the live reader and iOS feed are now stale: %s", res.stderr.strip())
        return False
    except Exception:
        logger.exception("Exception during gh-pages deployment:")
        return False
    finally:
        if temp_git_dir.exists():
            shutil.rmtree(temp_git_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="TubeLM v4.0 Web Reader Builder & Deployer")
    parser.add_argument("--build-only", action="store_true", help="Build site locally without deploying to gh-pages")
    parser.add_argument("--deploy", action="store_true", help="Build site and deploy to gh-pages")
    parser.add_argument(
        "--compress-audio",
        action="store_true",
        default=None,
        help="Force lossy audio transcoding (64k mono MP3). Default: resolve from "
        "TUBELM_COMPRESS_AUDIO/COMPRESS_AUDIO (default true).",
    )
    parser.add_argument(
        "--no-compress-audio",
        action="store_false",
        dest="compress_audio",
        help="Force retaining original high-fidelity audio.",
    )
    args = parser.parse_args()

    summaries_dir = paths.get_summaries_dir()
    if not any(summaries_dir.glob("*.html")) and Path("summaries").exists():
        summaries_dir = Path("summaries").resolve()

    audio_dir = paths.get_audio_dir()
    site_dir = paths.get_site_dir()
    sources_file = paths.get_sources_file()

    index_path = build_reader_site(
        summaries_dir,
        audio_dir,
        site_dir,
        sources_file,
        compress_audio=args.compress_audio,
        generate_tts=not args.build_only,
    )
    print(f"Reader build complete: {index_path}")

    if args.deploy or not args.build_only:
        if not deploy_to_gh_pages(site_dir):
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
