"""Orchestrates evidence collection for each link of a request:
   1. analyse the link (platform / post or profile / profile URL)
   2. if it is a video -> download & store it
   3. screenshot the owner's profile page and store it
"""
from __future__ import annotations

import hashlib
import logging
import tempfile
import threading
from pathlib import Path

from django.conf import settings
from django.core.files import File
from django.db import close_old_connections
from django.utils import timezone

from ..models import ActionRequest, RequestLink
from .link_analyzer import LinkAnalyzer
from .screenshotter import ProfileScreenshotter
from .cookies import resolve_cookies_file
from .profile_videos import ProfileVideoLister, VideosSheetRenderer
from .video_downloader import VideoDownloader

logger = logging.getLogger(__name__)

# Logged when a post turned out to have no video; an images-only re-capture reads it
# back to know the missing video is expected (not a failed download).
NO_VIDEO_NOTE = "لا يحتوي الرابط على فيديو."


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class EvidenceCollector:
    def __init__(self, analyzer=None, downloader=None, screenshotter=None,
                 video_lister=None, sheet_renderer=None):
        cfg = settings.EVIDENCE
        cookies = resolve_cookies_file()
        self.video_lister = video_lister or ProfileVideoLister(cookies)
        self.sheet_renderer = sheet_renderer or VideosSheetRenderer(
            cfg["CHROMIUM_EXECUTABLE"], cookies,
        )
        self.analyzer = analyzer or LinkAnalyzer()
        self.downloader = downloader or VideoDownloader(
            cookies, cfg["MAX_VIDEO_MB"],
            chromium_executable=cfg["CHROMIUM_EXECUTABLE"], timeout_ms=cfg["SCREENSHOT_TIMEOUT_MS"],
            browser_cookies_file=cookies,
        )
        self.screenshotter = screenshotter or ProfileScreenshotter(
            cfg["CHROMIUM_EXECUTABLE"], cfg["SCREENSHOT_TIMEOUT_MS"], cookies,
            cfg["CONTENT_WAIT_SECONDS"],
        )

    def collect_request(self, action_request: ActionRequest) -> None:
        for link in action_request.links.all():
            self.collect(link)

    def collect(self, link: RequestLink, images_only: bool = False) -> RequestLink:
        """Collect the evidence of one link. images_only re-captures the screenshots
        (e.g. after the cookies were fixed) and keeps the downloaded video as is."""
        log: list[str] = []
        previous_log = link.evidence_log
        link.evidence_status = RequestLink.EvidenceStatus.PROCESSING
        link.save(update_fields=["evidence_status"])

        analysis = self.analyzer.analyze(link.url)
        link.platform = analysis.platform
        if not (images_only and link.profile_url and not analysis.profile_url):
            link.profile_url = analysis.profile_url or ""  # keep the uploader URL found by the video step
        video_ok: bool | None = None  # None = no video applicable for this link
        if images_only:
            log.append(f"إعادة التقاط الصور ({timezone.localtime():%Y-%m-%d %H:%M}) — الفيديو لم يُعَد تحميله.")
            if link.video_file:
                video_ok = True
            elif link.is_video or (analysis.is_post and NO_VIDEO_NOTE not in previous_log):
                video_ok = False  # the video is still missing: the link stays partial until a full retry
            self._drop_images(link)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)

            # 1) video
            if images_only:
                pass
            elif analysis.is_post:
                video_ok = self._collect_video(link, tmp_dir / "video", log)
            else:
                log.append("الرابط صفحة شخصية/قناة وليس منشوراً - لا يوجد فيديو للتحميل.")

            # 2) profile screenshot (fall back to the link itself)
            target = link.profile_url or link.url
            if not link.profile_url:
                log.append("تعذر تحديد رابط الصفحة الشخصية؛ سيتم تصوير الرابط نفسه.")
            screenshot_ok = self._collect_screenshot(link, target, tmp_dir / "profile.png", log)

        expected = [screenshot_ok] if video_ok is None else [screenshot_ok, video_ok]
        if all(expected):
            link.evidence_status = RequestLink.EvidenceStatus.DONE
        elif any(expected):
            link.evidence_status = RequestLink.EvidenceStatus.PARTIAL
        else:
            link.evidence_status = RequestLink.EvidenceStatus.FAILED
        if images_only and previous_log:
            log += ["", "— السجل السابق —", previous_log]
        link.evidence_log = "\n".join(log)
        link.processed_at = timezone.now()
        link.save()
        return link

    @staticmethod
    def _drop_images(link: RequestLink) -> None:
        """Remove the old screenshots so a stale login-wall image never survives a re-capture."""
        for name in ("profile_screenshot", "profile_videos_image"):
            f = getattr(link, name)
            if f:
                f.delete(save=False)
        link.screenshot_sha256 = link.profile_videos_sha256 = ""

    # --- steps -----------------------------------------------------------------
    def _collect_video(self, link: RequestLink, dest: Path, log: list[str]) -> bool | None:
        try:
            result = self.downloader.download(link.url, dest)
        except Exception as exc:  # network / extractor / login-wall errors
            logger.exception("video download failed for %s", link.url)
            log.append(f"فشل تحميل الفيديو: {exc}")
            return False
        if not result.is_video:
            link.is_video = False
            log.append(NO_VIDEO_NOTE)
            return None
        link.is_video = True
        link.video_title = result.title
        if result.uploader_url and not link.profile_url:
            link.profile_url = result.uploader_url
        if not result.file_path:
            log.append("تم التعرف على الفيديو لكن لم يُحفظ أي ملف.")
            return False
        link.video_sha256 = sha256_of(result.file_path)
        with open(result.file_path, "rb") as fh:
            link.video_file.save(result.file_path.name, File(fh), save=False)
        via = "المتصفح" if result.method == "browser" else result.method
        log.append(f"تم تحميل الفيديو عبر {via} ({result.file_path.stat().st_size // 1024} KB) SHA-256={link.video_sha256}")
        return True

    def _collect_screenshot(self, link: RequestLink, url: str, out: Path, log: list[str]) -> bool:
        try:
            result = self.screenshotter.capture(url, out)
        except Exception as exc:
            logger.exception("screenshot failed for %s", url)
            log.append(f"فشل تصوير الصفحة الشخصية ({url}): {exc}")
            return False
        link.screenshot_sha256 = sha256_of(out)
        stamp = timezone.now().strftime("%Y%m%d_%H%M%S")
        with open(out, "rb") as fh:
            link.profile_screenshot.save(f"profile_{stamp}.png", File(fh), save=False)
        log.append(f"تم تصوير الصفحة الشخصية: {url} SHA-256={link.screenshot_sha256}")
        log.extend(getattr(result, "notes", []))
        self._maybe_videos_sheet(link, url, out, getattr(result, "content_ready", True), log)
        return True

    def _maybe_videos_sheet(self, link, url: str, screenshot: Path, grid_ready: bool, log: list[str]) -> None:
        mode = settings.EVIDENCE.get("VIDEOS_SHEET", "auto")
        if mode == "never":
            return
        if mode == "always":
            self._collect_videos_sheet(link, url, screenshot, log)
        elif not grid_ready:
            log.append("شبكة الفيديوهات لم تظهر في لقطة الشاشة؛ جارٍ إنشاء قائمة فيديوهات الحساب بديلاً.")
            self._collect_videos_sheet(link, url, screenshot, log)
        else:
            log.append("شبكة الفيديوهات ظاهرة في لقطة الشاشة؛ لا حاجة لقائمة الفيديوهات البديلة "
                       "(لإنشائها دائماً: EVIDENCE_VIDEOS_SHEET=always).")

    def _collect_videos_sheet(self, link: RequestLink, profile_url: str, screenshot: Path, log: list[str]) -> None:
        """Fallback when the platform hid the video grid from the screenshot."""
        try:
            videos = self.video_lister.list(profile_url)
        except Exception as exc:
            logger.warning("video listing failed for %s: %s", profile_url, exc)
            log.append(f"تعذر استخراج قائمة فيديوهات الحساب: {VideoDownloader._short(exc)}")
            return
        if not videos:
            log.append("لم تُرجع المنصة أي فيديو في قائمة الحساب.")
            return
        sheet = screenshot.with_name("profile_videos.png")
        try:
            self.sheet_renderer.render(screenshot, profile_url, videos, sheet)
        except Exception as exc:
            logger.exception("sheet render failed")
            log.append(f"تعذر إنشاء صورة قائمة الفيديوهات: {exc}")
            return
        link.profile_videos_sha256 = sha256_of(sheet)
        stamp = timezone.now().strftime("%Y%m%d_%H%M%S")
        with open(sheet, "rb") as fh:
            link.profile_videos_image.save(f"profile_videos_{stamp}.png", File(fh), save=False)
        log.append(f"تم إنشاء صورة قائمة فيديوهات الحساب ({len(videos)} فيديو) "
                   f"SHA-256={link.profile_videos_sha256}")


class EvidenceDispatcher:
    """Runs collection in a background thread (or inline when ASYNC is off)."""

    def __init__(self, collector_factory=EvidenceCollector):
        self.collector_factory = collector_factory

    def dispatch(self, action_request: ActionRequest, links=None, images_only: bool = False) -> None:
        link_ids = [l.pk for l in (links if links is not None else action_request.links.all())]
        if settings.EVIDENCE["ASYNC"]:
            threading.Thread(target=self._run, args=(link_ids, True, images_only), daemon=True).start()
        else:
            self._run(link_ids, close_connections=False, images_only=images_only)

    def _run(self, link_ids: list[int], close_connections: bool = True, images_only: bool = False) -> None:
        if close_connections:
            close_old_connections()
        try:
            collector = self.collector_factory()
            for link in RequestLink.objects.filter(pk__in=link_ids):
                try:
                    collector.collect(link, images_only=images_only)
                except Exception:
                    logger.exception("evidence collection crashed for link %s", link.pk)
                    RequestLink.objects.filter(pk=link.pk).update(
                        evidence_status=RequestLink.EvidenceStatus.FAILED,
                    )
        finally:
            if close_connections:
                close_old_connections()
