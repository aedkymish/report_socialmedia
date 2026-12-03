"""Manual content (file and/or note) added per link next to the collected evidence."""
import hashlib
import shutil
import tempfile
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from reports.models import ActionRequest, LinkAttachment, RequestLink

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


class LinkAttachmentTests(TestCase):
    def setUp(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = self.settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)

        self.owner = User.objects.create_user("M1", password="x")
        self.other = User.objects.create_user("M2", password="x")
        self.boss = User.objects.create_user("A1", password="x", role=User.Role.APPROVER)
        self.req = ActionRequest.objects.create(description="d", monitor=self.owner, uploader=self.owner,
                                                created_by=self.owner)
        self.link = RequestLink.objects.create(request=self.req, url="https://x.com/acc",
                                               evidence_status=RequestLink.EvidenceStatus.DONE)
        self.url = reverse("reports:link_content", args=[self.req.pk, self.link.pk])

    def test_add_file_and_note_with_hash(self):
        self.client.force_login(self.owner)
        resp = self.client.post(self.url, {"file": SimpleUploadedFile("shot.png", PNG, "image/png"),
                                           "note": "لقطة يدوية للمنشور"})
        self.assertRedirects(resp, f"{self.req.get_absolute_url()}#link-{self.link.pk}",
                             fetch_redirect_response=False)
        item = LinkAttachment.objects.get()
        self.assertEqual(item.kind, "image")
        self.assertEqual(item.file_sha256, hashlib.sha256(PNG).hexdigest())
        self.assertEqual(item.original_name, "shot.png")
        self.assertEqual(item.created_by, self.owner)
        self.assertIn(f"link_{self.link.pk}/manual/", item.file.name)
        page = self.client.get(self.req.get_absolute_url())
        self.assertContains(page, "لقطة يدوية للمنشور")
        self.assertContains(page, item.file_sha256)
        self.assertContains(page, "إضافة محتوى")

    def test_note_only_and_empty_rejected(self):
        self.client.force_login(self.owner)
        self.client.post(self.url, {"note": "نص المنشور"})
        self.assertEqual(LinkAttachment.objects.get().kind, "note")
        self.client.post(self.url, {"note": "  "})
        self.assertEqual(LinkAttachment.objects.count(), 1)

    def test_disallowed_type_rejected(self):
        self.client.force_login(self.owner)
        self.client.post(self.url, {"file": SimpleUploadedFile("x.exe", b"MZ")})
        self.assertFalse(LinkAttachment.objects.exists())

    def test_permissions_and_locked_after_approval(self):
        self.client.force_login(self.other)  # not creator / approver
        self.client.post(self.url, {"note": "x"})
        self.assertFalse(LinkAttachment.objects.exists())
        self.assertNotContains(self.client.get(self.req.get_absolute_url()), "إضافة محتوى")

        self.client.force_login(self.boss)
        self.client.post(self.url, {"note": "من المعتمد"})
        self.assertEqual(LinkAttachment.objects.count(), 1)
        self.req.approve(self.boss)
        self.client.post(self.url, {"note": "بعد الاعتماد"})
        self.assertEqual(LinkAttachment.objects.count(), 1)

    def test_delete_removes_file(self):
        self.client.force_login(self.owner)
        self.client.post(self.url, {"file": SimpleUploadedFile("v.mp4", b"video")})
        item = LinkAttachment.objects.get()
        path = Path(item.file.path)
        self.assertEqual(item.kind, "video")
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.url, {"delete": item.pk})
        self.assertFalse(LinkAttachment.objects.exists())
        self.assertFalse(path.exists())

    def test_link_of_other_request_404(self):
        other_req = ActionRequest.objects.create(description="d", monitor=self.owner, uploader=self.owner,
                                                 created_by=self.owner)
        self.client.force_login(self.owner)
        resp = self.client.post(reverse("reports:link_content", args=[other_req.pk, self.link.pk]),
                                {"note": "x"})
        self.assertEqual(resp.status_code, 404)
