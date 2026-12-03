"""Per-platform cookies from the settings page + images-only re-capture."""
import shutil
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
from reports.models import ActionRequest, PlatformCookies, RequestLink
from reports.services import EvidenceCollector
from reports.services.cookies import CookieFile, resolve_cookies_file

from .test_workflow import FakeDownloader, FakeScreenshotter

TMP = tempfile.mkdtemp()
EMPTY_DIR = tempfile.mkdtemp()
FAR = 4102444800  # 2100-01-01


def netscape(*rows):
    return "# Netscape HTTP Cookie File\n" + "".join(
        f"{d}\tTRUE\t/\tTRUE\t{exp}\t{n}\t{v}\n" for d, n, v, exp in rows)


TIKTOK = netscape((".tiktok.com", "sessionid", "SECRET-VALUE-1", FAR), (".tiktok.com", "tt_csrf", "a", FAR),
                  (".google.com", "NID", "zzz", FAR))


@override_settings(MEDIA_ROOT=TMP, EVIDENCE={**settings.EVIDENCE, "ASYNC": False,
                                               "COOKIES_FILE": "", "COOKIES_DIR": EMPTY_DIR})
class CookieSettingsTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TMP, ignore_errors=True)
        shutil.rmtree(EMPTY_DIR, ignore_errors=True)

    def setUp(self):
        self.admin = User.objects.create_superuser("S1", "", "x")
        self.mon = User.objects.create_user("M1", password="x")
        self.url = reverse("reports:cookies")

    def test_superuser_only(self):
        self.client.force_login(self.mon)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"platform": "tiktok", "text": TIKTOK}).status_code, 403)
        self.assertFalse(PlatformCookies.objects.exists())

    def test_upload_keeps_only_platform_cookies_and_never_shows_values(self):
        self.client.force_login(self.admin)
        f = SimpleUploadedFile("c.txt", TIKTOK.encode())
        resp = self.client.post(self.url, {"platform": "tiktok", "file": f}, follow=True)
        entry = PlatformCookies.objects.get(platform="tiktok")
        self.assertEqual(entry.cookie_count, 2)
        self.assertNotIn("google.com", entry.content)
        self.assertEqual(entry.updated_by, self.admin)
        self.assertContains(resp, "جلسة دخول صالحة")
        self.assertNotContains(resp, "SECRET-VALUE-1")

    def test_rejects_wrong_platform_and_missing_session(self):
        self.client.force_login(self.admin)
        resp = self.client.post(self.url, {"platform": "facebook", "text": TIKTOK})
        self.assertContains(resp, "لا يحتوي أي cookie")
        no_session = netscape((".tiktok.com", "tt_csrf", "a", FAR))
        resp = self.client.post(self.url, {"platform": "tiktok", "text": no_session})
        self.assertContains(resp, "لا يحتوي جلسة دخول")
        self.assertFalse(PlatformCookies.objects.exists())

    def test_json_export_accepted(self):
        self.client.force_login(self.admin)
        text = '[{"domain": ".x.com", "name": "auth_token", "value": "t", "expirationDate": %d}]' % FAR
        self.client.post(self.url, {"platform": "x", "text": text})
        self.assertEqual(PlatformCookies.objects.get(platform="x").cookie_count, 1)

    def test_delete(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, {"platform": "tiktok", "text": TIKTOK})
        self.client.post(self.url, {"delete": "tiktok"})
        self.assertFalse(PlatformCookies.objects.exists())

    def test_resolver_merges_platforms_and_overrides_legacy_file(self):
        legacy = Path(EMPTY_DIR) / "old.txt"
        legacy.write_text(netscape((".tiktok.com", "sessionid", "OLD", FAR),
                                   (".instagram.com", "sessionid", "IG", FAR)), encoding="utf-8")
        try:
            self.assertEqual(resolve_cookies_file(), str(legacy))  # nothing saved in the UI yet
            self.client.force_login(self.admin)
            self.client.post(self.url, {"platform": "tiktok", "text": TIKTOK})
            cookies = CookieFile(resolve_cookies_file()).load()
            values = {(c["domain"], c["value"]) for c in cookies}
            self.assertIn((".tiktok.com", "SECRET-VALUE-1"), values)
            self.assertNotIn((".tiktok.com", "OLD"), values)      # UI replaces the file for TikTok
            self.assertIn((".instagram.com", "IG"), values)        # other platforms still from the file
        finally:
            legacy.unlink()


class FailingVideo(FakeDownloader):
    def download(self, url, dest):
        raise RuntimeError("blocked")


@override_settings(MEDIA_ROOT=TMP, EVIDENCE={**settings.EVIDENCE, "ASYNC": False})
class RecaptureImagesTests(TestCase):
    def setUp(self):
        media = tempfile.mkdtemp()  # ids restart per test: keep each test's files apart
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = self.settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.user = User.objects.create_user("M2", password="x")
        self.req = ActionRequest.objects.create(description="d", monitor=self.user, uploader=self.user,
                                                created_by=self.user)
        self.shots = FakeScreenshotter()
        factory = lambda: EvidenceCollector(downloader=FakeDownloader(), screenshotter=self.shots)
        from reports import views
        self._orig = views.EvidenceDispatcher
        views.EvidenceDispatcher = lambda: self._orig(collector_factory=factory)
        self.client.force_login(self.user)

    def tearDown(self):
        from reports import views
        views.EvidenceDispatcher = self._orig

    def test_recapture_done_link_keeps_video_and_replaces_screenshot(self):
        link = RequestLink.objects.create(request=self.req, url="https://www.tiktok.com/@bad/video/1")
        EvidenceCollector(downloader=FakeDownloader(), screenshotter=self.shots).collect(link)
        link.refresh_from_db()
        old_shot, video, video_hash = link.profile_screenshot.name, link.video_file.name, link.video_sha256
        self.assertEqual(link.evidence_status, RequestLink.EvidenceStatus.DONE)

        self.client.post(reverse("reports:retry", args=[self.req.pk]), {"mode": "images", "link": link.pk})
        link.refresh_from_db()
        self.assertEqual(link.evidence_status, RequestLink.EvidenceStatus.DONE)
        self.assertEqual((link.video_file.name, link.video_sha256), (video, video_hash))
        self.assertEqual(len(self.shots.urls), 2)                 # captured again
        self.assertTrue(link.profile_screenshot)
        self.assertEqual(len(link.screenshot_sha256), 64)
        self.assertTrue(Path(link.profile_screenshot.path).exists())
        self.assertEqual(sorted(p.name for p in Path(link.profile_screenshot.path).parent.glob("profile_*")),
                         [Path(link.profile_screenshot.name).name])  # old image removed, no orphan left
        del old_shot
        self.assertIn("إعادة التقاط الصور", link.evidence_log)
        self.assertIn("السجل السابق", link.evidence_log)

    def test_recapture_after_failed_video_stays_partial(self):
        link = RequestLink.objects.create(request=self.req, url="https://www.tiktok.com/@bad/video/2")
        EvidenceCollector(downloader=FailingVideo(), screenshotter=self.shots).collect(link)
        link.refresh_from_db()
        self.assertEqual(link.evidence_status, RequestLink.EvidenceStatus.PARTIAL)
        self.client.post(reverse("reports:retry", args=[self.req.pk]), {"mode": "images"})
        link.refresh_from_db()
        self.assertEqual(link.evidence_status, RequestLink.EvidenceStatus.PARTIAL)
        self.assertFalse(link.video_file)

    def test_cookie_problem_shown_with_recapture_button(self):
        link = RequestLink.objects.create(request=self.req, url="https://x.com/acc",
                                          evidence_status=RequestLink.EvidenceStatus.DONE,
                                          evidence_log="لم تُضبط cookies؛ المتصفح يزور x.com كزائر غير مسجّل")
        self.assertTrue(link.cookie_problem)
        resp = self.client.get(self.req.get_absolute_url())
        self.assertContains(resp, "مشكلة cookies")
        self.assertContains(resp, "إعادة التقاط الصور")
