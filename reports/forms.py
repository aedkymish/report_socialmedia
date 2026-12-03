from django import forms
from django.contrib.auth import get_user_model
from django.core.validators import URLValidator

from .models import ActionRequest, ActionType, Platform
from .services.url_normalizer import normalize_url
from .widgets import LinksWidget


def find_existing_links(urls, exclude_request=None):
    """[(submitted url, existing RequestLink)] for links already used in another request."""
    from .models import RequestLink

    keys = {normalize_url(u): u for u in urls}
    qs = RequestLink.objects.filter(normalized_url__in=keys).select_related("request").order_by("request_id")
    if exclude_request is not None:
        qs = qs.exclude(request=exclude_request)
    found = {}
    for link in qs:
        found.setdefault(link.normalized_url, link)
    return [(keys[k], link) for k, link in found.items()]

User = get_user_model()


class UserCodeField(forms.ModelChoiceField):
    """Accepts an employee code (= username) and resolves it to a User."""

    default_error_messages = {"invalid_choice": "الكود غير موجود أو الحساب غير مفعّل."}

    def __init__(self, **kwargs):
        super().__init__(
            queryset=User.objects.filter(is_active=True),
            to_field_name="username",
            widget=forms.TextInput(attrs={"list": "user-codes", "autocomplete": "off", "dir": "ltr"}),
            **kwargs,
        )


class ActionRequestForm(forms.ModelForm):
    MAX_LINKS = 50

    platforms = forms.MultipleChoiceField(
        label="أولاً: المنصات المستهدفة",
        choices=[c for c in Platform.choices if c[0] != Platform.OTHER],
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": "اختر منصة واحدة على الأقل."},
    )
    actions = forms.MultipleChoiceField(
        label="ثانياً: نوع الإجراء المطلوب",
        choices=ActionType.choices,
        widget=forms.CheckboxSelectMultiple,
        error_messages={"required": "اختر إجراءً واحداً على الأقل."},
    )
    links = forms.CharField(
        label="ثالثاً: رابط الصفحة أو القناة المراد العمل عليها",
        help_text="أضف رابطاً في كل حقل (أو الصق عدة روابط دفعة واحدة فتُقسَّم تلقائياً). "
                  "روابط الفيديو تُحمَّل تلقائياً وتُصوَّر الصفحة الشخصية لصاحبها.",
        widget=LinksWidget(),
        error_messages={"required": "أدخل رابطاً واحداً على الأقل."},
    )
    monitor = UserCodeField(label="1. مسؤول الرصد - الكود")
    uploader = UserCodeField(label="2. المسؤول عن التحميل في القناة - الكود")
    declaration_accepted = forms.BooleanField(
        label="أقر أنا المسؤول المعتمد بصحة البيانات الواردة في هذا النموذج وبعد مراجعة كافة الشروط",
    )
    consent_accepted = forms.BooleanField(label="أوافق على اتخاذ الإجراءات اللازمة عبر المنصة رسمياً")

    class Meta:
        model = ActionRequest
        fields = [
            "platforms", "actions", "description",
            "monitor", "uploader",
            "declaration_accepted", "consent_accepted",
        ]
        labels = {"description": "رابعاً: شرح مبسط عن الحالة / سبب الطلب"}
        widgets = {"description": forms.Textarea(attrs={"rows": 4})}

    def clean_links(self) -> list[str]:
        validator = URLValidator(schemes=["http", "https"])
        urls, seen = [], set()  # seen = normalized forms: same link in another spelling is a repeat
        raw = self.cleaned_data["links"].replace(",", "\n").replace("،", "\n")
        for line in raw.split():
            url = line.strip()
            if not url:
                continue
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            try:
                validator(url)
            except forms.ValidationError:
                raise forms.ValidationError(f"رابط غير صالح: {line.strip()}")
            key = normalize_url(url)
            if key in seen:
                continue
            seen.add(key)
            urls.append(url)
        if not urls:
            raise forms.ValidationError("أدخل رابطاً واحداً على الأقل.")
        if len(urls) > self.MAX_LINKS:
            raise forms.ValidationError(f"الحد الأقصى {self.MAX_LINKS} رابطاً في الطلب الواحد.")
        existing = find_existing_links(urls)
        if existing:
            raise forms.ValidationError([
                f"الرابط مسجّل مسبقاً في الطلب رقم {link.request_id} ({link.request.get_status_display()}): {url}"
                for url, link in existing
            ])
        return urls


class AuthorizedPersonsForm(forms.ModelForm):
    """خامساً: تعديل أكواد المخولين قبل الاعتماد."""

    monitor = UserCodeField(label="1. مسؤول الرصد - الكود")
    uploader = UserCodeField(label="2. المسؤول عن التحميل في القناة - الكود")

    class Meta:
        model = ActionRequest
        fields = ["monitor", "uploader"]


class DecisionForm(forms.Form):
    decision = forms.ChoiceField(choices=[("approve", "اعتماد"), ("reject", "رفض")])
    note = forms.CharField(label="ملاحظات", required=False, widget=forms.Textarea(attrs={"rows": 2}))


class PlatformCookiesForm(forms.Form):
    """Upload or paste one platform's cookie export (Netscape .txt or JSON)."""

    MAX_BYTES = 2 * 1024 * 1024

    platform = forms.ChoiceField(choices=[])
    file = forms.FileField(label="ملف cookies (.txt أو .json)", required=False)
    text = forms.CharField(label="أو الصق محتوى الملف هنا", required=False,
                           widget=forms.Textarea(attrs={"rows": 4, "dir": "ltr", "autocomplete": "off",
                                                        "spellcheck": "false"}))

    def __init__(self, *args, **kwargs):
        from .models import PlatformCookies

        super().__init__(*args, **kwargs)
        self.fields["platform"].choices = [(p.value, p.label) for p in PlatformCookies.DOMAINS]

    def clean(self):
        from .models import PlatformCookies
        from .services.browser import has_session_cookie, session_cookie_names
        from .services.cookies import CookieFile, _domain_matches

        data = super().clean()
        upload, text = data.get("file"), (data.get("text") or "").strip()
        if not upload and not text:
            raise forms.ValidationError("اختر ملف cookies أو الصق محتواه.")
        if upload:
            if upload.size > self.MAX_BYTES:
                raise forms.ValidationError("الملف كبير جداً (الحد 2MB).")
            text = upload.read().decode("utf-8-sig", errors="ignore")
        report = CookieFile.parse_text(text)
        if not report.cookies:
            raise forms.ValidationError(report.problem or "لم يُقرأ أي cookie من الملف.")
        platform = data.get("platform")
        domains = PlatformCookies.DOMAINS.get(platform, ())
        mine = [c for c in report.cookies if any(_domain_matches(c["domain"], d) for d in domains)]
        if not mine:
            raise forms.ValidationError(
                f"الملف لا يحتوي أي cookie لـ {' / '.join(domains)}. "
                "صدِّر الملف وأنت على موقع هذه المنصة نفسها.")
        if not any(has_session_cookie(mine, d) for d in domains):
            names = sorted(set().union(*(session_cookie_names(d) for d in domains)))[:3]
            raise forms.ValidationError(
                f"الملف لا يحتوي جلسة دخول (الكوكي {' أو '.join(names)} مفقود). "
                "سجّل الدخول في المتصفح ثم صدِّر الملف من جديد.")
        data["cookies"] = mine
        data["ignored"] = len(report.cookies) - len(mine)
        return data


class LinkAttachmentForm(forms.Form):
    """Manual content for one link: a file (image / video / PDF), a note, or both."""

    file = forms.FileField(label="ملف (صورة / فيديو / PDF)", required=False)
    note = forms.CharField(label="الوصف / المحتوى", required=False, max_length=5000,
                           widget=forms.Textarea(attrs={"rows": 3}))

    def clean_file(self):
        from pathlib import Path

        from django.conf import settings

        from .models import LinkAttachment

        f = self.cleaned_data.get("file")
        if not f:
            return f
        if Path(f.name).suffix.lower() not in LinkAttachment.ALLOWED_EXT:
            raise forms.ValidationError("نوع الملف غير مسموح. المسموح: صور (png, jpg, webp, gif)، "
                                        "فيديو (mp4, webm, mov) أو PDF.")
        max_mb = settings.EVIDENCE["MAX_VIDEO_MB"]
        if f.size > max_mb * 1024 * 1024:
            raise forms.ValidationError(f"الملف أكبر من الحد المسموح ({max_mb}MB).")
        return f

    def clean(self):
        data = super().clean()
        if not data.get("file") and not (data.get("note") or "").strip() and not self.errors:
            raise forms.ValidationError("أضف ملفاً أو اكتب وصفاً.")
        return data
