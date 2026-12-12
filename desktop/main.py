"""
main.py — TubeLM Weekly Sync

Entry point. Orchestrates:
  1. Pre-run cookie refresh
  2. Auth gate
  3. RSS video discovery + multi-layer Shorts filtering
  4. NotebookLM notebook creation, source upload, and summary
  5. Per-source email delivery and checkpointing
  6. Optional cross-source Top 10 selection and email
  7. Independent conditional weekly Audio Overview generation
  8. Durable background resume when compute is limited

Usage:
  python main.py              # Full run
  python main.py --dry-run    # Discover videos only, no API calls
  python main.py --skip-email # Full run but skip email delivery
"""

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import ConfigurationError, email_config_attempted, load_config, require_email_config, require_youtube_api_key
from email_service import send_artifact_completion_email, send_channel_email
import paths
from notebooklm_service import (
    NotebookLMAuthExpiredError,
    process_source_items,
    schedule_artifacts_after_delivery,
    verify_notebooklm_auth,
)
from notebooklm import NotebookLMClient
from notebooklm.exceptions import NotebookLimitError
from sources_loader import load_sources
from source_handlers.factory import create_handler
from run_control import (
    PipelineAlreadyRunningError,
    PipelineRunLock,
    clear_resume_request,
    load_compute_deferral,
    load_resume_request,
    request_system_shutdown,
    save_compute_deferral,
    save_resume_request,
)
from weekly_audio_service import (
    mark_audio_completion_email_sent,
    pending_weekly_audio_count,
    resume_weekly_audio_batches,
    seal_weekly_audio_batch,
    unnotified_completed_audio_batches,
)
from top10_service import (
    generate_and_send_top10_digest,
    prepare_top10_batch,
    record_top10_source,
)

# ── Logging setup ──────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
    stream=sys.stdout,
)
logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────────

DEFAULT_LOOKBACK_DAYS = 7

# Inter-channel cooldown to avoid NotebookLM rate-limiting (seconds)
INTER_CHANNEL_COOLDOWN = 120

# Discovery is network-bound (RSS, webpages, YouTube feeds). Keep a modest
# ceiling so a large source list is fast without creating a request burst.
DISCOVERY_CONCURRENCY = 6


# ── Cookie refresh ─────────────────────────────────────────────────────────────

def _get_notebooklm_bin() -> str:
    return paths.get_notebooklm_bin()


def refresh_cookies() -> bool:
    """Refresh NotebookLM cookies before the run.

    Loads the custom browser setting and performs cookie extraction in-process.
    Returns True if successful, False otherwise.
    """
    try:
        browser = os.getenv("NOTEBOOKLM_BROWSER", "chrome")
        from notebooklm.paths import get_storage_path
        from notebooklm.cli.services.login.refresh import _login_with_browser_cookies

        storage_path = get_storage_path()
        logger.info("Refreshing NotebookLM cookies from %s in-process...", browser)

        try:
            _login_with_browser_cookies(storage_path, browser)
            logger.info("Cookie refresh successful.")
            return True
        except SystemExit as e:
            success = (e.code == 0 or e.code is None)
            if success:
                logger.info("Cookie refresh successful.")
            else:
                logger.warning("Cookie refresh failed.")
            return success
        except Exception as e:
            logger.warning("Cookie refresh failed: %s", e)
            return False
    except Exception:
        logger.exception("Unexpected error during cookie refresh.")
        return False


# ── State management ───────────────────────────────────────────────────────────

def parse_checkpoint_timestamp(ts: str) -> datetime:
    """Parse a checkpoint timestamp defensively (UTC, timezone-aware).

    Accepts both `+00:00` offsets and the `Z` (Zulu) suffix the dashboard used
    to store, so a `Z` checkpoint is honored instead of silently falling back
    to the default lookback.
    """
    dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def load_source_state(state_file: Path, state_key: str) -> datetime:
    """Return the last-run datetime for a specific source (UTC, timezone-aware).

    Lookup priority:
      1. state["sources"][state_key]
      2. state["last_run_time"] (global fallback)
      3. DEFAULT_LOOKBACK_DAYS ago (hard fallback)
    """
    default = datetime.now(timezone.utc) - timedelta(days=DEFAULT_LOOKBACK_DAYS)
    try:
        if not state_file.exists():
            return default
        text = state_file.read_text(encoding="utf-8")
        data = json.loads(text)

        sources_state = data.get("sources", {})
        if isinstance(sources_state, dict):
            ts = sources_state.get(state_key)
            if ts:
                return parse_checkpoint_timestamp(ts)

        ts = data.get("last_run_time")
        if ts:
            return parse_checkpoint_timestamp(ts)

        return default
    except Exception as exc:
        logger.warning("Could not parse state for %s (%s) — using %d-day lookback.", state_key, exc, DEFAULT_LOOKBACK_DAYS)
        return default


def save_state(state_file: Path, processed_keys: list[str]) -> None:
    """Update state.json with the current UTC timestamp for processed sources."""
    now = datetime.now(timezone.utc).isoformat()
    data = {}
    try:
        if state_file.exists():
            data = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        pass

    if "sources" not in data or not isinstance(data["sources"], dict):
        data["sources"] = {}
    data.pop("channels", None)

    for key in processed_keys:
        data["sources"][key] = now

    data["last_run_time"] = now
    _write_state_file(state_file, data)
    logger.info("state.json updated for keys: %s", ", ".join(processed_keys))


def _write_state_file(state_file: Path, data: dict) -> None:
    """Atomically replace the state file so interrupted runs cannot truncate it."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    temp_path = state_file.with_name(f".{state_file.name}.{os.getpid()}.tmp")
    try:
        temp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temp_path, state_file)
    finally:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass


def materialize_source_checkpoints(state_file: Path, handlers: list) -> None:
    """Give every selected source an explicit checkpoint before discovery.

    Without this, a failed new source can inherit a newer global timestamp when
    another source succeeds, silently skipping content on its retry.
    """
    data = {}
    try:
        if state_file.exists():
            data = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        logger.warning("Could not read state while materializing source checkpoints.")

    sources_state = data.setdefault("sources", {})
    if not isinstance(sources_state, dict):
        sources_state = {}
        data["sources"] = sources_state

    changed = False
    for handler in handlers:
        state_key = handler.state_key()
        if sources_state.get(state_key):
            continue
        sources_state[state_key] = load_source_state(state_file, state_key).isoformat()
        changed = True

    if changed:
        _write_state_file(state_file, data)
        logger.info("Materialized explicit checkpoints for selected sources.")


def load_seen_urls(state_file: Path, state_key: str) -> set[str]:
    """Load previously seen URLs for a source key from state.json."""
    try:
        if not state_file.exists():
            return set()
        data = json.loads(state_file.read_text(encoding="utf-8"))
        seen = data.get("seen_urls", {})
        if isinstance(seen, dict):
            return set(seen.get(state_key, []))
    except Exception:
        pass
    return set()


def save_seen_urls(state_file: Path, state_key: str, urls: set[str]) -> None:
    """Save seen URLs for a source key to state.json."""
    data = {}
    try:
        if state_file.exists():
            data = json.loads(state_file.read_text(encoding="utf-8"))
    except Exception:
        pass
    if "seen_urls" not in data or not isinstance(data["seen_urls"], dict):
        data["seen_urls"] = {}
    existing = set(data["seen_urls"].get(state_key, []))
    existing.update(urls)
    data["seen_urls"][state_key] = sorted(existing)
    _write_state_file(state_file, data)


async def discover_sources(handlers: list, state_file: Path) -> list[tuple]:
    """Discover source items concurrently while preserving handler order."""
    semaphore = asyncio.Semaphore(DISCOVERY_CONCURRENCY)

    async def discover_one(handler):
        state_key = handler.state_key()
        since_dt = load_source_state(state_file, state_key)
        seen_urls = load_seen_urls(state_file, state_key) if handler.source_type == "webpage" else None
        logger.info("[%s] Discovering content published after %s…", handler.name, since_dt.isoformat())
        try:
            async with semaphore:
                items = await asyncio.to_thread(handler.discover, since_dt, seen_urls)
        except Exception:
            logger.exception("[%s] Discovery failed unexpectedly.", handler.name)
            items = None
        return handler, items

    return await asyncio.gather(*(discover_one(handler) for handler in handlers))


# ── Markdown digest writer ─────────────────────────────────────────────────────

def write_markdown_digest(sources_data: list[dict], run_date: str) -> Path:
    """Write a Markdown digest file to summaries/{date}_digest.md.

    Args:
        sources_data: List of source result dicts.
        run_date: Date string for the filename (YYYY-MM-DD).

    Returns:
        Path to the written file.
    """
    summaries_dir = paths.get_summaries_dir()
    summaries_dir.mkdir(parents=True, exist_ok=True)
    out_path = summaries_dir / f"{run_date}_digest.md"

    total_items = sum(len(ch.get("videos", [])) for ch in sources_data)
    lines = [
        f"# TubeLM Digest — {run_date}",
        "",
        f"**{len(sources_data)} source(s) · {total_items} new item(s)**",
        "",
        "---",
        "",
    ]

    for ch in sources_data:
        lines.append(f"## {ch['channel_name']}")
        lines.append("")
        if ch.get("notebook_url"):
            lines.append(f"📒 [Open in NotebookLM]({ch['notebook_url']})")
            lines.append("")
        if ch.get("error"):
            lines.append(f"> ⚠️ **Error:** {ch['error']}")
            lines.append("")
        items_list = ch.get("videos", ch.get("items", []))
        lines.append(f"### New Items ({len(items_list)})")
        lines.append("")
        for item in items_list:
            if item.get("url"):
                lines.append(f"- [{item['title']}]({item['url']}) — {item['published']}")
            else:
                lines.append(f"- {item['title']} — {item['published']}")
        lines.append("")
        if ch.get("summary_text"):
            lines.append("### AI Summary")
            lines.append("")
            lines.append(ch["summary_text"])
        else:
            lines.append("*Summary unavailable.*")
        lines.append("")
        lines.append("---")
        lines.append("")

    out_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info("Markdown digest written: %s", out_path)
    return out_path


# ── Main orchestration ─────────────────────────────────────────────────────────

def _audio_inventory() -> set[str]:
    d = paths.get_audio_dir()
    try:
        return {p.name for p in d.glob("*.mp3")} if d.exists() else set()
    except OSError:
        return set()


# Exit status for a run whose work completed but whose reader/feed deploy
# failed. Distinct from 1 (incomplete; durable resume kept) so the weekly chain
# alerts on it without re-running the whole pipeline.
EXIT_READER_DEPLOY_FAILED = 4
_reader_deploy_failed = False


def _build_and_deploy_reader(cfg) -> bool:
    global _reader_deploy_failed
    from web_reader import build_reader_site, deploy_to_gh_pages, purge_old_digests_and_audio
    _reader_deploy_failed = True  # stays set if the build itself raises
    build_reader_site(paths.get_summaries_dir(), paths.get_audio_dir(), paths.get_site_dir(),
                      cfg.sources_file, compress_audio=getattr(cfg, "compress_audio", False))
    deployed = True
    if getattr(cfg, "deploy_to_gh_pages", True):
        deployed = deploy_to_gh_pages(paths.get_site_dir())
    _reader_deploy_failed = not deployed
    if deployed:
        try:
            purge_old_digests_and_audio(paths.get_summaries_dir(), paths.get_audio_dir(), max_age_days=14)
            import audio_storage
            if audio_storage.is_configured():
                audio_storage.purge_audio(max_age_days=14)
        except Exception:
            logger.exception("Post-deploy purge failed.")
    return deployed


async def _finish_background_artifacts(
    cfg, *, seal_audio_batch: bool, send_completion_emails: bool = True
) -> tuple[bool, bool]:
    """Advance background weekly audio overviews if any are queued."""
    before = _audio_inventory()
    if seal_audio_batch:
        seal_weekly_audio_batch()

    audio_batch = {"pending": 0, "deferred_until": None, "rate_limited": False}
    if pending_weekly_audio_count():
        async with NotebookLMClient.from_storage(keepalive=600) as client:
            audio_batch = await resume_weekly_audio_batches(client)

    if audio_batch["pending"]:
        logger.info(
            "%d weekly Audio Overview(s) remain; background resume is scheduled.",
            audio_batch["pending"],
        )

    notification_failed = False
    audio_notifications = unnotified_completed_audio_batches()
    if not send_completion_emails:
        for batch in audio_notifications:
            mark_audio_completion_email_sent(batch["week_start"])
        if audio_notifications:
            logger.info("Artifact completion emails were skipped by configuration.")
    else:
        for batch in audio_notifications:
            try:
                send_artifact_completion_email("audio", batch, cfg)
            except Exception:
                logger.exception("Audio completion email failed and will be retried.")
                notification_failed = True
            else:
                mark_audio_completion_email_sent(batch["week_start"])

    pending = bool(audio_batch["pending"] or notification_failed)
    if pending:
        deferred_until = audio_batch.get("deferred_until") or (
            datetime.now(timezone.utc) + timedelta(minutes=15)
        )
        save_compute_deferral(
            paths.get_compute_deferral_file(),
            deferred_until,
            "Background audio overviews or their completion email are waiting to resume.",
        )
        new_audio = bool(_audio_inventory() - before)
        return (False, new_audio)
    new_audio = bool(_audio_inventory() - before)
    return (True, new_audio)


async def async_main(
    dry_run: bool,
    skip_email: bool,
    channels_filter: str | None = None,
    artifacts_only: bool = False,
) -> bool:
    """Async entry point.

    Args:
        dry_run: If True, only discover and print videos — no NotebookLM calls.
        skip_email: If True, skip email delivery after processing.
        channels_filter: Comma-separated list of channel IDs to run selectively.
    """
    # ── Load configuration ─────────────────────────────────────────────────
    try:
        cfg = load_config()
    except ConfigurationError as exc:
        logger.critical("Configuration error: %s", exc)
        sys.exit(1)

    completion_emails_enabled = not skip_email
    if artifacts_only:
        skip_email = True

    # ── Validate SMTP connection ───────────────────────────────────────────
    has_smtp = all([cfg.smtp_server, cfg.smtp_username, cfg.smtp_password, cfg.sender_email, cfg.recipient_email])
    if not skip_email and not dry_run and email_config_attempted(cfg):
        # Partial email config means a typo or omission: abort loudly naming
        # the missing keys instead of running "green" while delivering nothing.
        # Fully-absent email keeps the historical warn-and-skip below, so
        # local-only installs (incl. the shipped weekly cron) keep working.
        try:
            require_email_config(cfg)
        except ConfigurationError as exc:
            logger.critical("Configuration error: %s", exc)
            sys.exit(1)
    if not has_smtp:
        logger.warning("SMTP configuration is incomplete. Automatically skipping email delivery.")
        skip_email = True
        completion_emails_enabled = False

    if not dry_run and not skip_email:
        try:
            from email_service import verify_smtp_connection
            verify_smtp_connection(cfg)
        except Exception as exc:
            logger.warning(
                "SMTP validation failed: %s. "
                "Local digests will still be written, but email delivery will be skipped.",
                exc,
            )
            skip_email = True
            completion_emails_enabled = False


    # ── Auth gate & Cookie refresh ─────────────────────────────────────────
    if not dry_run:
        logger.info("Checking existing NotebookLM authentication…")
        if await verify_notebooklm_auth():
            logger.info("Authentication verified with existing cached session. Skipping cookie refresh.")
        else:
            logger.info("Existing auth invalid or expired. Attempting cookie refresh...")
            # The notebooklm helper runs its own asyncio.run(); call it off-loop.
            await asyncio.to_thread(refresh_cookies)
            logger.info("Verifying authentication after cookie refresh…")
            if not await verify_notebooklm_auth():
                print("AUTH_REQUIRED", flush=True)
                sys.exit(2)
            logger.info("Authentication verified after cookie refresh.")

        try:
            from notebooklm_service import prune_stale_digest_notebooks
            async with NotebookLMClient.from_storage(keepalive=15) as _prune_client:
                await prune_stale_digest_notebooks(_prune_client, max_age_days=14)
        except Exception:
            logger.exception("Notebook retention sweep failed.")

        if artifacts_only:
            logger.info("Resuming Studio artifacts only; source discovery is skipped.")
            ok, new_audio = await _finish_background_artifacts(
                cfg,
                seal_audio_batch=False,
                send_completion_emails=completion_emails_enabled,
            )
            if new_audio:
                try:
                    _build_and_deploy_reader(cfg)
                except Exception:
                    logger.exception("Reader rebuild after audio completion failed.")
            return ok

    # ── Load sources and state ────────────────────────────────────────────
    sources = load_sources(cfg.sources_file)
    # Per-source isolation: one unbuildable source must not abort the whole run.
    # `sources` and `handlers` stay aligned for the zip() uses below.
    valid_sources: list[dict] = []
    handlers = []
    for src in sources:
        try:
            handlers.append(create_handler(src, cfg))
        except Exception:
            logger.exception(
                "Skipping source %r: handler construction failed.", src.get("name", "?")
            )
            continue
        valid_sources.append(src)
    sources = valid_sources
    channel_orders = {
        handler.state_key(): index
        for index, handler in enumerate(handlers, start=1)
    }
    podcast_selection = {
        handler.state_key(): bool(
            source.get("generate_podcast", getattr(cfg, "generate_podcasts", False))
            if isinstance(source, dict)
            else getattr(cfg, "generate_podcasts", False)
        )
        for source, handler in zip(sources, handlers)
    }

    if channels_filter:
        selected = {s.strip() for s in channels_filter.split(",") if s.strip()}
        filtered_handlers = []
        for h in handlers:
            match = h.state_key() in selected or h.name in selected
            if not match and hasattr(h, 'channel_id'):
                match = h.channel_id in selected
            if match:
                filtered_handlers.append(h)
        handlers = filtered_handlers
        logger.info(
            "Running selectively for %d source(s): %s",
            len(handlers),
            ", ".join(h.name for h in handlers),
        )
        if not handlers:
            logger.error("No configured sources matched the selective run filter.")
            return False

    if not dry_run and any(h.source_type == "youtube" for h in handlers):
        # Without the key, Shorts filtering is silently skipped (wrong results).
        try:
            require_youtube_api_key(cfg)
        except ConfigurationError as exc:
            logger.critical("Configuration error: %s", exc)
            sys.exit(1)

    if not dry_run:
        materialize_source_checkpoints(cfg.state_file, handlers)

    run_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    top10_enabled = bool(
        getattr(cfg, "generate_top10_digest", False)
        and not dry_run
        and not skip_email
    )
    top10_run_date = (
        prepare_top10_batch(run_date) if top10_enabled else run_date
    )

    retry_stages = [
        {"name": "Initial Run", "delay_seconds": 0},
        {"name": "Fast Retry 1", "delay_seconds": 30},
        {"name": "Fast Retry 2", "delay_seconds": 60},
    ]

    total_initial_handlers = len(handlers)
    completed_source_keys: set[str] = set()
    successful_keys: list[str] = []
    active_handlers = list(handlers)
    quota_deferred_until = None

    # Stale-artifact sweep: Purge legacy interim digest artifacts if present
    try:
        for p in paths.get_summaries_dir().glob("*_interim_digest.*"):
            p.unlink(missing_ok=True)
            logger.info("Purged stale interim digest: %s", p.name)
    except Exception:
        logger.debug("Failed checking/purging stale interim digests.")

    for stage_idx, stage in enumerate(retry_stages):
        if not active_handlers:
            break

        delay_sec = stage.get("delay_seconds", stage.get("delay_hours", 0) * 3600)
        if delay_sec > 0:
            if dry_run:
                logger.info(
                    "[%s] DRY-RUN: Simulating delay of %ds. Sleeping 1s for dry-run.",
                    stage["name"], delay_sec,
                )
                await asyncio.sleep(1)
            else:
                logger.info(
                    "[%s] Waiting %ds before retry run...",
                    stage["name"], delay_sec,
                )
                await asyncio.sleep(delay_sec)

        logger.info("=== Starting Stage: %s ===", stage["name"])

        successful_keys = []
        failed_handlers = []
        stage_handler_items: list[tuple] = []

        discovered_sources = await discover_sources(active_handlers, cfg.state_file)
        for handler, items in discovered_sources:
            state_key = handler.state_key()

            if items is None:
                logger.warning("[%s] Skipping source in this stage due to transient failure.", handler.name)
                failed_handlers.append(handler)
                continue

            if not items:
                logger.info("[%s] No new content found.", handler.name)
                successful_keys.append(state_key)
                completed_source_keys.add(state_key)
                if not dry_run:
                    save_state(cfg.state_file, [state_key])
                continue

            logger.info("[%s] %d new item(s) to process.", handler.name, len(items))
            stage_handler_items.append((handler, items))

        if dry_run:
            if not stage_handler_items:
                logger.info("[%s] [DRY-RUN] No new content found across sources.", stage["name"])
            else:
                logger.info("[%s] [DRY-RUN] Would process sources:", stage["name"])
                for handler, items in stage_handler_items:
                    logger.info("  📂 [%s] %s (%d item(s))", handler.source_type, handler.name, len(items))
                    for item in items:
                        logger.info("      • %s (%s)", item.title, item.published)
                        logger.info("        %s", item.url)
            if successful_keys:
                logger.info("[%s] [DRY-RUN] Would mark %d source(s) as successful.", stage["name"], len(successful_keys))
            active_handlers = failed_handlers
            continue

        stage_results: list[dict] = []
        if not stage_handler_items:
            logger.info("[%s] No sources have new content in this stage.", stage["name"])
        else:
            for idx, (handler, items) in enumerate(stage_handler_items):
                if idx > 0:
                    logger.info("Cooling down %ds before next source…", INTER_CHANNEL_COOLDOWN)
                    await asyncio.sleep(INTER_CHANNEL_COOLDOWN)

                try:
                    result = await process_source_items(handler, items, cfg)
                    stage_results.append(result)
                except NotebookLMAuthExpiredError:
                    logger.critical(
                        "NotebookLM authentication expired and cookie refresh failed — stopping run."
                    )
                    print("AUTH_REQUIRED", flush=True)
                    sys.exit(2)
                except NotebookLimitError:
                    logger.critical("Notebook quota exceeded — stopping source processing.")
                    failed_handlers.extend(pair[0] for pair in stage_handler_items[idx:])
                    break

                if result.get("error"):
                    logger.warning(
                        "[%s] Channel is incomplete and will be retried: %s",
                        handler.name,
                        result["error"],
                    )
                    failed_handlers.append(handler)
                    if result.get("rate_limited"):
                        quota_deferred_until = result.get("deferred_until")
                        logger.warning(
                            "NotebookLM compute is limited; deferring the remaining %d source(s) until the next refresh.",
                            len(stage_handler_items) - idx - 1,
                        )
                        failed_handlers.extend(pair[0] for pair in stage_handler_items[idx + 1:])
                        break
                    continue

                try:
                    from email_service import _render_channel_html

                    safe_name = paths.safe_channel_name(result.get("channel_name", "source"))
                    html_body = _render_channel_html(result, run_date, None)
                    html_path = paths.get_summaries_dir() / f"{run_date}_{safe_name}_digest.html"
                    html_path.write_text(html_body, encoding="utf-8")
                    logger.info("Local HTML digest saved to %s", html_path)
                    try:
                        from tts_service import clean_video_safe_id, video_summary_filename, generate_video_summary_tts
                        from email_service import _split_markdown_summary_by_videos, _strip_citations
                        summary_text = result.get("summary_text", "")
                        items = result.get("items", [])
                        per_item = _split_markdown_summary_by_videos(_strip_citations(summary_text), items, handler.name)
                        audio_dir = paths.get_audio_dir()
                        for v in items:
                            if isinstance(v, dict):
                                safe_id = clean_video_safe_id(v)
                                if safe_id:
                                    v_file = video_summary_filename(run_date, safe_id)
                                    v_path = audio_dir / v_file
                                    v_url = v.get("url", "")
                                    v_sum = per_item.get(v_url, "")
                                    if not v_sum and len(items) == 1:
                                        v_sum = summary_text
                                    if not v_path.exists() or v_path.stat().st_size == 0:
                                        generate_video_summary_tts(
                                            title=str(v.get("title") or ""),
                                            channel_name=handler.name,
                                            summary_md=v_sum,
                                            output_path=v_path,
                                        )
                                    if v_path.exists() and v_path.stat().st_size > 0:
                                        v["audio_file"] = v_file
                                        v["audio_url"] = f"audio/{v_file}"
                        sidecar = {
                            "run_date": run_date,
                            "channel_name": result.get("channel_name", "") or handler.name,
                            "source_type": result.get("source_type"),
                            "category": handler.category,
                            "notebook_url": result.get("notebook_url", ""),
                            "notebook_id": result.get("notebook_id", ""),
                            "summary_text": result.get("summary_text", ""),
                            "items": result.get("items", []),
                        }
                        html_path.with_suffix(".json").write_text(json.dumps(sidecar, ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        logger.exception("Failed to write channel digest sidecar for %s.", handler.name)

                    if top10_enabled:
                        record_top10_source(
                            handler.state_key(), result, top10_run_date
                        )

                    if skip_email or not getattr(cfg, "send_channel_emails", False):
                        logger.info(
                            "[%s] Channel email skipped (send_channel_emails=%s, skip_email=%s).",
                            handler.name,
                            getattr(cfg, "send_channel_emails", False),
                            skip_email,
                        )
                    else:
                        send_channel_email(result, cfg)
                except Exception:
                    logger.exception(
                        "[%s] Finalization/email failed; its checkpoint will not advance.",
                        handler.name,
                    )
                    failed_handlers.append(handler)
                    continue

                if handler.source_type == "webpage":
                    urls = {item.url for item in items}
                    if urls:
                        save_seen_urls(cfg.state_file, handler.state_key(), urls)

                schedule_artifacts_after_delivery(
                    result,
                    channel_order=channel_orders[handler.state_key()],
                    generate_audio_overview=podcast_selection.get(
                        handler.state_key(), getattr(cfg, "generate_podcasts", False)
                    ),
                )

                # Checkpoint immediately after this channel is fully finalized.
                # A shutdown now resumes at the next channel instead of
                # recreating every notebook from the stage.
                save_state(cfg.state_file, [handler.state_key()])
                successful_keys.append(handler.state_key())
                completed_source_keys.add(handler.state_key())
                logger.info(
                    "[%s] Summary delivered; background artifacts are durably queued.",
                    handler.name,
                )

            if not stage_results:
                logger.warning("[%s] No sources were successfully processed in this stage.", stage["name"])
            else:
                md_path = write_markdown_digest(stage_results, f"{run_date}_stage_{stage_idx}")
                logger.info("[%s] Markdown digest saved to %s", stage["name"], md_path)

        seen_failed_keys = set()
        active_handlers = []
        for handler in failed_handlers:
            key = handler.state_key()
            if key not in seen_failed_keys:
                seen_failed_keys.add(key)
                active_handlers.append(handler)
        logger.info(
            "=== Finished Stage: %s. Succeeded/Skipped: %d, Failed (to be retried): %d ===",
            stage["name"],
            len(successful_keys),
            len(active_handlers),
        )

        if not dry_run and completed_source_keys:
            try:
                await _finish_background_artifacts(
                    cfg,
                    seal_audio_batch=False,
                    send_completion_emails=False,
                )
            except Exception:
                logger.warning("Could not advance background artifacts during %s.", stage["name"])

        if quota_deferred_until:
            break

        # Dynamic retry threshold gating (evaluated cumulatively after background artifact advancement)
        if not dry_run and total_initial_handlers > 0:
            cumulative_rate = len(completed_source_keys) / total_initial_handlers
            if stage_idx == 0 and cumulative_rate >= 1.0:
                logger.info(
                    "Iteration 1 reached 100%% success (%d/%d sources). Proceeding to digest generation.",
                    len(completed_source_keys),
                    total_initial_handlers,
                )
                break
            elif stage_idx == 1 and cumulative_rate >= 0.90:
                logger.info(
                    "Iteration 2 reached %.1f%% success (%d/%d sources >= 90%% threshold). Proceeding to digest generation.",
                    cumulative_rate * 100,
                    len(completed_source_keys),
                    total_initial_handlers,
                )
                break
            elif stage_idx == 2:
                logger.info(
                    "Iteration 3 completed at %.1f%% success (%d/%d sources). Proceeding to digest generation unconditionally.",
                    cumulative_rate * 100,
                    len(completed_source_keys),
                    total_initial_handlers,
                )
                break

    if quota_deferred_until:
        save_compute_deferral(
            paths.get_compute_deferral_file(),
            quota_deferred_until,
            "Gemini Notebook compute limit reached; TubeLM will resume automatically.",
        )
        logger.warning(
            "Run paused until %s; completed summaries and emails will not be repeated.",
            quota_deferred_until.astimezone().strftime("%Y-%m-%d %H:%M %Z"),
        )

    if dry_run:
        logger.info("Dry run complete; no notebooks or artifacts were created or resumed.")
        return True

    if active_handlers:
        logger.warning(
            "Run incomplete after all retry stages; %d source(s) remain safely checkpointed for resume: %s",
            len(active_handlers),
            ", ".join(h.name for h in active_handlers),
        )

    if top10_enabled:
        coverage_note = ""
        if total_initial_handlers > 0 and len(completed_source_keys) < total_initial_handlers:
            deferred_count = total_initial_handlers - len(completed_source_keys)
            coverage_note = (
                f"Digest compiled from {len(completed_source_keys)} of {total_initial_handlers} channels "
                f"({deferred_count} channel{'s' if deferred_count != 1 else ''} unavailable or deferred)."
            )
        try:
            generate_and_send_top10_digest(
                cfg,
                top10_run_date,
                coverage_note=coverage_note,
            )
        except Exception:
            logger.exception(
                "The optional Top 10 digest failed; its durable batch is preserved for retry."
            )

    # Studio work starts only after every summary/email has been finalized.
    # Audio and selected Cinematic Videos then advance as independent queues.
    artifacts_ok = True
    new_audio = False
    try:
        artifacts_ok, new_audio = await _finish_background_artifacts(
            cfg,
            seal_audio_batch=True,
            send_completion_emails=completion_emails_enabled,
        )
    except Exception:
        logger.exception("Error finishing background studio artifacts.")
        artifacts_ok = False

    if not dry_run and completed_source_keys:
        try:
            logger.info("Building static web reader site from latest digests...")
            _build_and_deploy_reader(cfg)
        except Exception:
            logger.exception("Failed to build or deploy web reader site.")
    elif new_audio:
        try:
            logger.info("New audio landed; rebuilding static web reader site...")
            _build_and_deploy_reader(cfg)
        except Exception:
            logger.exception("Reader rebuild after audio completion failed.")

    if active_handlers or not artifacts_ok or quota_deferred_until:
        logger.warning(
            "Weekly sync finished with remaining work. Incomplete sources: %d, artifacts ok: %s, quota deferred: %s.",
            len(active_handlers),
            artifacts_ok,
            bool(quota_deferred_until),
        )
        return False

    logger.info("Weekly sync complete. Summaries and all queued artifacts are finalized.")
    return True


def is_scheduled_run_completed_recently(
    run_date: str | None = None,
    max_age_hours: float = 36.0,
) -> bool:
    """Return True if a scheduled run has completed for run_date or within max_age_hours."""
    now = datetime.now(timezone.utc)

    # Check 1: Top 10/20 batch marked sent_at
    batch_file = paths.get_data_dir() / "top10_digest_batch.json"
    if batch_file.exists():
        try:
            batch = json.loads(batch_file.read_text(encoding="utf-8"))
            if isinstance(batch, dict) and batch.get("sent_at"):
                # Exact date match
                if run_date and batch.get("run_date") == run_date:
                    return True
                # Sliding window match across midnight
                sent_at_str = batch.get("sent_at")
                if sent_at_str and max_age_hours > 0:
                    sent_dt = datetime.fromisoformat(str(sent_at_str).replace("Z", "+00:00"))
                    if sent_dt.tzinfo is None:
                        sent_dt = sent_dt.replace(tzinfo=timezone.utc)
                    if (now - sent_dt).total_seconds() < max_age_hours * 3600:
                        return True
        except Exception:
            pass

    # Check 2: HTML Top digest in summaries dir
    summaries_dir = paths.get_summaries_dir()
    if summaries_dir.exists():
        if run_date and list(summaries_dir.glob(f"{run_date}_TubeLM_Top_*_digest.html")):
            return True
        if max_age_hours > 0:
            for f in summaries_dir.glob("*_TubeLM_Top_*_digest.html"):
                try:
                    mtime = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
                    if (now - mtime).total_seconds() < max_age_hours * 3600:
                        return True
                except Exception:
                    pass

    return False


# Backward-compatible alias
is_scheduled_run_completed_for_date = is_scheduled_run_completed_recently


def main() -> None:
    paths.ensure_data_dir()
    parser = argparse.ArgumentParser(
        description="TubeLM: Premium YouTube to NotebookLM Weekly Sync",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  python main.py              # Full sync run\n"
            "  python main.py --dry-run    # Discover videos only, no API calls\n"
            "  python main.py --skip-email # Full run, skip email delivery\n"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch RSS feeds and print new videos without calling NotebookLM.",
    )
    parser.add_argument(
        "--skip-email",
        action="store_true",
        help="Run full pipeline but skip email delivery.",
    )
    parser.add_argument(
        "--shutdown-after-run",
        action="store_true",
        help="Power off the computer only after every selected source finishes successfully.",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume the durable request left by an interrupted live run.",
    )
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="Queue a durable scheduled run and wait for any active dashboard run.",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Launch the TubeLM Local Web Dashboard GUI.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=5000,
        help="Port to run the GUI server on (default: 5000).",
    )
    parser.add_argument(
        "--channels",
        type=str,
        help="Comma-separated list of YouTube Channel IDs to run selectively.",
    )
    parser.add_argument(
        "--sources",
        type=str,
        help="Comma-separated list of source state keys or names to run selectively.",
    )
    parser.add_argument(
        "--youtube-auth",
        action="store_true",
        help="Run the interactive one-time Google OAuth authorization for YouTube playlist publishing.",
    )
    parser.add_argument(
        "--publish-playlist",
        nargs="*",
        metavar="RUN_DATE",
        help="Publish or backfill YouTube playlist(s) for specified date(s) (e.g. 2026-09-18 2026-09-25 or 'last-2-weeks').",
    )
    args = parser.parse_args()

    if args.youtube_auth:
        from youtube_playlist_service import run_interactive_oauth_login
        try:
            cfg = load_config()
        except Exception:
            cfg = None
        try:
            run_interactive_oauth_login(cfg)
        except Exception as exc:
            print(f"Error during YouTube authorization: {exc}")
            sys.exit(1)
        sys.exit(0)

    if args.publish_playlist is not None:
        from youtube_playlist_service import backfill_playlists
        try:
            cfg = load_config()
        except ConfigurationError as exc:
            logger.critical("Configuration error: %s", exc)
            sys.exit(1)
        except Exception:
            cfg = None
        raw_dates = list(args.publish_playlist)
        run_dates = []
        if not raw_dates or "last-2-weeks" in raw_dates:
            summaries_dir = paths.get_summaries_dir()
            top_files = sorted(summaries_dir.glob("*_TubeLM_Top_*_digest.json"), reverse=True)
            detected_dates = []
            for tf in top_files:
                m = re.match(r"^(\d{4}-\d{2}-\d{2})_", tf.name)
                if m and m.group(1) not in detected_dates:
                    detected_dates.append(m.group(1))
                if len(detected_dates) >= 2:
                    break
            run_dates.extend(detected_dates)
            raw_dates = [d for d in raw_dates if d != "last-2-weeks"]

        run_dates.extend(raw_dates)
        run_dates = sorted(set(run_dates))

        valid_dates = [d for d in run_dates if re.match(r"^\d{4}-\d{2}-\d{2}$", d)]
        invalid_dates = [d for d in run_dates if not re.match(r"^\d{4}-\d{2}-\d{2}$", d)]
        if invalid_dates:
            print(f"Warning: Skipping invalid date formats: {', '.join(invalid_dates)}")

        if not valid_dates:
            print("No valid run dates found to backfill.")
            sys.exit(1)

        print(f"Publishing YouTube playlist(s) for run dates: {', '.join(valid_dates)}")
        try:
            results = backfill_playlists(valid_dates, cfg=cfg)
            published_dates = {res.get("run_date") for res in results}
            skipped_dates = [d for d in valid_dates if d not in published_dates]

            print(f"Done! Published/verified {len(results)} playlist(s):")
            for res in results:
                print(f"  - {res.get('title')}: {res.get('playlist_url')}")
            if skipped_dates:
                print(f"  - Skipped (no items or error): {', '.join(skipped_dates)}")

            try:
                from web_reader import build_reader_site
                build_reader_site(
                    paths.get_summaries_dir(),
                    paths.get_audio_dir(),
                    paths.get_site_dir(),
                    paths.get_sources_file(),
                    compress_audio=getattr(cfg, "compress_audio", False) if cfg else False,
                )
                print("Rebuilt static Web Reader with updated playlist links.")
            except Exception as e:
                logger.warning("Could not rebuild web reader: %s", e)
        except Exception as exc:
            print(f"Error publishing playlists: {exc}")
            sys.exit(1)
        sys.exit(0)

    if args.gui:
        try:
            import flask  # noqa: F401 — availability probe, gui.py does the real import
        except ImportError:
            print("Error: TubeLM GUI requires additional dependencies to run.")
            print("Please install them by running:\n")
            print("    pip install -r desktop/requirements.txt")
            print()
            sys.exit(1)
        
        # Import and run GUI server
        try:
            from gui import run_gui
            run_gui(port=args.port)
        except Exception as e:
            print(f"Error launching GUI: {e}")
            sys.exit(1)
        sys.exit(0)

    if args.dry_run and args.shutdown_after_run:
        parser.error("--shutdown-after-run cannot be used with --dry-run")
    if args.resume and args.scheduled:
        parser.error("--resume and --scheduled cannot be used together")
    if args.dry_run and args.scheduled:
        parser.error("--scheduled cannot be used with --dry-run")

    resume_file = paths.get_resume_request_file()
    scheduled_file = paths.get_scheduled_request_file()
    request_file = resume_file
    wait_for_lock = False

    if args.resume:
        resume_request = load_resume_request(resume_file)
        if not resume_request:
            resume_request = load_resume_request(scheduled_file)
            request_file = scheduled_file
        if not resume_request:
            logger.info("No interrupted or scheduled TubeLM run is waiting to resume.")
            return
        dry_run = False
        skip_email = bool(resume_request.get("skip_email", False))
        sources_filter = resume_request.get("sources_filter") or None
        shutdown_after_run = bool(resume_request.get("shutdown_after_run", False))
        artifacts_only = bool(resume_request.get("artifacts_only", False))
        wait_for_lock = True
        logger.info("Resuming the durable TubeLM request from %s.", request_file)
    elif args.scheduled:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if is_scheduled_run_completed_recently(today_str):
            logger.info(
                "TubeLM weekly scheduled run was already completed recently. Skipping duplicate run.",
            )
            return
        request_file = scheduled_file
        resume_request = load_resume_request(scheduled_file)
        if not resume_request:
            resume_request = {
                "request_kind": "scheduled",
                "skip_email": args.skip_email,
                "sources_filter": args.sources or args.channels,
                "shutdown_after_run": args.shutdown_after_run,
            }
            save_resume_request(scheduled_file, resume_request)
            logger.info("Queued the scheduled TubeLM request in %s.", scheduled_file)
        else:
            logger.info("Coalescing with the scheduled TubeLM request already queued.")
        dry_run = False
        skip_email = bool(resume_request.get("skip_email", False))
        sources_filter = resume_request.get("sources_filter") or None
        shutdown_after_run = bool(resume_request.get("shutdown_after_run", False))
        artifacts_only = False
        wait_for_lock = True
    else:
        dry_run = args.dry_run
        skip_email = args.skip_email
        sources_filter = args.sources or args.channels
        shutdown_after_run = args.shutdown_after_run
        artifacts_only = False

    if dry_run or skip_email:
        os.environ["SKIP_EMAIL"] = "1"

    if dry_run:
        completed = asyncio.run(
            async_main(dry_run=True, skip_email=skip_email, channels_filter=sources_filter)
        )
        if not completed:
            sys.exit(1)
        return

    lock = PipelineRunLock(paths.get_pipeline_lock_file())
    completed = True
    try:
        if wait_for_lock:
            lock.acquire(
                wait=True,
                on_wait=lambda: logger.info(
                    "Another TubeLM run is active; the durable request will start when it finishes."
                ),
            )
        else:
            lock.acquire()

        try:
            if not args.resume and not args.scheduled:
                save_resume_request(
                    resume_file,
                    {
                        "request_kind": "interactive",
                        "skip_email": skip_email,
                        "sources_filter": sources_filter,
                        "shutdown_after_run": shutdown_after_run,
                    },
                )
                request_file = resume_file
            else:
                # A second scheduled/resume process may have completed this
                # coalesced request while we were waiting for the lock.
                active_request = load_resume_request(request_file)
                if not active_request:
                    logger.info(
                        "The queued TubeLM request was already completed by another process."
                    )
                    completed = True
                    shutdown_after_run = False
                else:
                    skip_email = bool(active_request.get("skip_email", False))
                    sources_filter = active_request.get("sources_filter") or None
                    shutdown_after_run = bool(active_request.get("shutdown_after_run", False))
                    artifacts_only = bool(active_request.get("artifacts_only", False))

            if load_resume_request(request_file):
                compute_deferral = load_compute_deferral(paths.get_compute_deferral_file())
                if compute_deferral:
                    completed = False
                    logger.info(
                        "NotebookLM compute refresh is pending; TubeLM will resume after %s.",
                        compute_deferral["not_before_dt"].astimezone().strftime(
                            "%Y-%m-%d %H:%M %Z"
                        ),
                    )
                else:
                    completed = asyncio.run(
                        async_main(
                            dry_run=False,
                            skip_email=skip_email,
                            channels_filter=sources_filter,
                            artifacts_only=artifacts_only,
                        )
                    )
                    if not completed:
                        deferral = load_compute_deferral(
                            paths.get_compute_deferral_file()
                        )
                        if deferral and not deferral.get("reason", "").startswith(
                            "Gemini Notebook compute limit reached"
                        ):
                            active_request = load_resume_request(request_file) or {}
                            active_request["artifacts_only"] = True
                            save_resume_request(request_file, active_request)
                if completed:
                    clear_resume_request(request_file)

            # At boot, an interrupted dashboard request and a pending scheduled
            # request can coexist. Finish the dashboard selection first, then
            # consume the scheduled request under the same lock. Any concurrently
            # waiting scheduler will see the cleared marker and exit without a
            # duplicate run.
            if completed and args.resume and request_file == resume_file:
                pending_scheduled = load_resume_request(scheduled_file)
                if pending_scheduled:
                    logger.info(
                        "The interrupted request is complete; starting the queued scheduled run."
                    )
                    scheduled_shutdown = bool(
                        pending_scheduled.get("shutdown_after_run", False)
                    )
                    completed = asyncio.run(
                        async_main(
                            dry_run=False,
                            skip_email=bool(pending_scheduled.get("skip_email", False)),
                            channels_filter=pending_scheduled.get("sources_filter") or None,
                            artifacts_only=bool(
                                pending_scheduled.get("artifacts_only", False)
                            ),
                        )
                    )
                    if completed:
                        clear_resume_request(scheduled_file)
                        shutdown_after_run = shutdown_after_run or scheduled_shutdown
        except KeyboardInterrupt:
            logger.info("Run cancelled by user (KeyboardInterrupt). Clearing resume marker.")
            clear_resume_request(request_file)
            sys.exit(130)
        finally:
            lock.release()
    except PipelineAlreadyRunningError as exc:
        logger.error("%s", exc)
        sys.exit(3)

    if not completed:
        compute_deferral = load_compute_deferral(paths.get_compute_deferral_file())
        if compute_deferral:
            logger.warning(
                "Run is safely deferred; the durable request was preserved for background resume."
            )
            if sys.platform.startswith("linux") and not os.getenv("INVOCATION_ID"):
                started = subprocess.run(
                    [
                        "systemctl",
                        "--user",
                        "start",
                        "--no-block",
                        "tubelm-resume.service",
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                )
                if started.returncode != 0:
                    delay_seconds = max(
                        60,
                        int(
                            (
                                compute_deferral["not_before_dt"]
                                - datetime.now(timezone.utc)
                            ).total_seconds()
                        ),
                    )
                    subprocess.run(
                        [
                            "systemd-run",
                            "--user",
                            "--collect",
                            "--unit=tubelm-deferred-resume",
                            f"--on-active={delay_seconds}s",
                            sys.executable,
                            str(Path(__file__).resolve()),
                            "--resume",
                        ],
                        check=False,
                        capture_output=True,
                        text=True,
                    )
            sys.exit(75)
        logger.error("Run remains incomplete; the durable resume request was preserved.")
        sys.exit(1)

    if shutdown_after_run:
        logger.info("All work completed successfully. Requesting system shutdown…")
        try:
            request_system_shutdown()
        except RuntimeError as exc:
            logger.error("%s", exc)
            sys.exit(1)

    if _reader_deploy_failed:
        logger.error(
            "Run completed, but the web reader build or deploy failed; the iOS feed and reader still show "
            "the previous week. Redeploy with: .venv/bin/python desktop/web_reader.py --deploy"
        )
        sys.exit(EXIT_READER_DEPLOY_FAILED)


if __name__ == "__main__":
    main()
