"""
Admin file uploads to the default storage (Cloudflare R2 in production):
hero-section media and admin profile photos. Replaces the admin panel's
direct Supabase Storage uploads.
"""
import os
import uuid

from django.conf import settings
from django.core.files.storage import default_storage
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import permissions, serializers, status, views
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response

from besmart_backend.utils.logger import get_logger

logger = get_logger(__name__)

# folder -> (allowed content-type prefixes, max bytes per prefix)
MEDIA_FOLDERS = {
    "hero-section": {"image/": 10 * 1024 * 1024, "video/": 50 * 1024 * 1024},
    "admin-profiles": {"image/": 5 * 1024 * 1024},
}


def _prefix(folder):
    """Bucket folder for a logical media folder; honours the BUCKET_* settings
    used by the named storages (hero_section, admin_profiles)."""
    return {
        "hero-section": getattr(settings, "BUCKET_HERO_SECTION", "hero-section"),
        "admin-profiles": getattr(settings, "BUCKET_ADMIN_PROFILES", "admin-profiles"),
    }[folder]


def _check_file(upload, folder):
    rules = MEDIA_FOLDERS[folder]
    ctype = (getattr(upload, "content_type", "") or "").lower()
    for prefix, max_bytes in rules.items():
        if ctype.startswith(prefix):
            if upload.size > max_bytes:
                return f"File must be smaller than {max_bytes // (1024 * 1024)}MB."
            return None
    kinds = " or ".join(p.rstrip("/") for p in rules)
    return f"Only {kinds} files are allowed."


def save_media(upload, folder, stem=None):
    """Store `upload` under folder/ and return its public URL."""
    _, ext = os.path.splitext(upload.name or "")
    name = f"{_prefix(folder)}/{stem or 'file'}-{uuid.uuid4().hex[:12]}{(ext or '').lower()[:10]}"
    saved = default_storage.save(name, upload)
    return default_storage.url(saved)


def delete_media(url):
    """
    Delete a file we stored, given its public URL. Only files under our media
    folders are touched; anything else (e.g. an old Supabase URL or a pasted
    external link) is left alone. Returns True if a file was deleted.
    """
    if not url:
        return False
    base = default_storage.url("")
    if not url.startswith(base):
        return False
    name = url[len(base):].split("?")[0].lstrip("/")
    if not any(name.startswith(f"{_prefix(folder)}/") for folder in MEDIA_FOLDERS):
        return False
    try:
        if default_storage.exists(name):
            default_storage.delete(name)
            return True
    except Exception as exc:  # storage outage shouldn't break the admin action
        logger.warning("media_delete_failed", name=name, error=str(exc))
    return False


class AdminMediaView(views.APIView):
    """POST: upload a file (multipart `file`, `folder`). DELETE: remove one by `url`."""
    permission_classes = [IsAdminUser]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @extend_schema(
        summary="Upload admin media (Admin)",
        request=inline_serializer("AdminMediaUploadReq", {
            "file": serializers.FileField(),
            "folder": serializers.ChoiceField(choices=sorted(MEDIA_FOLDERS)),
            "replace_url": serializers.CharField(required=False, help_text="Previously uploaded file to delete."),
        }),
        responses={201: inline_serializer("AdminMediaUploadResp", {"url": serializers.CharField(), "content_type": serializers.CharField()}),
                   400: OpenApiResponse(description="Missing/invalid file or folder.")},
    )
    def post(self, request):
        upload = request.FILES.get("file")
        folder = request.data.get("folder")
        if folder not in MEDIA_FOLDERS:
            return Response({"error": "Unknown folder."}, status=status.HTTP_400_BAD_REQUEST)
        if not upload:
            return Response({"error": "No file provided."}, status=status.HTTP_400_BAD_REQUEST)
        problem = _check_file(upload, folder)
        if problem:
            return Response({"error": problem}, status=status.HTTP_400_BAD_REQUEST)
        url = save_media(upload, folder)
        delete_media(request.data.get("replace_url"))
        logger.info("admin_media_uploaded", folder=folder, admin_id=str(request.user.id))
        return Response({"url": url, "content_type": upload.content_type}, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Delete admin media (Admin)",
        request=inline_serializer("AdminMediaDeleteReq", {"url": serializers.CharField()}),
        responses={200: inline_serializer("AdminMediaDeleteResp", {"deleted": serializers.BooleanField()})},
    )
    def delete(self, request):
        return Response({"deleted": delete_media(request.data.get("url"))})
