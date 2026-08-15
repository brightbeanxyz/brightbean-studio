"""Tests for HEIF/HEIC uploads.

HEIF is a still image inside the same ISO Base Media container as MP4, which is
why it needs its own tests: the sniffer's ftyp branch used to hand every such
file to the video allowlist, so an iPhone photo was accepted — as a video.
"""

import io

import pytest
from django.core.files.base import ContentFile
from PIL import Image

from apps.media_library.models import MediaAsset
from apps.media_library.tasks import process_media_asset
from apps.media_library.validators import ALL_ALLOWED_MIMES, sniff_mime, storage_filename, validate_file


class _Upload(io.BytesIO):
    """A BytesIO with the ``size`` attribute ``validate_file`` needs."""

    def __init__(self, payload):
        super().__init__(payload)
        self.size = len(payload)


def _iso_bmff(major_brand):
    """The first 32 bytes of an ISO Base Media file with ``major_brand``."""
    return b"\x00\x00\x00\x20ftyp" + major_brand + b"\x00\x00\x00\x00" + b"mif1heic" + b"\x00" * 8


def _heic(size=(400, 200)):
    """A real HEIC file, encoded through the same pillow-heif that reads them."""
    buffer = io.BytesIO()
    Image.new("RGB", size, (30, 90, 200)).save(buffer, format="HEIF")
    buffer.seek(0)
    return buffer


@pytest.fixture(autouse=True)
def media_sandbox(settings, tmp_path):
    settings.MEDIA_ROOT = str(tmp_path)


@pytest.mark.parametrize(
    ("brand", "expected"),
    [
        (b"heic", "image/heic"),
        (b"heix", "image/heic"),
        (b"mif1", "image/heif"),
        (b"msf1", "image/heif"),
    ],
)
def test_sniff_mime_reads_the_heif_brands(brand, expected):
    assert sniff_mime(io.BytesIO(_iso_bmff(brand))) == expected


def test_sniff_mime_still_reads_the_video_brands():
    # The brand check must not swallow the container's original tenants.
    assert sniff_mime(io.BytesIO(_iso_bmff(b"mp42"))) == "video/mp4"
    assert sniff_mime(io.BytesIO(_iso_bmff(b"qt  "))) == "video/quicktime"


def test_a_real_heic_is_recognised_as_an_image():
    payload = _heic().getvalue()
    assert sniff_mime(io.BytesIO(payload)) == "image/heic"
    assert validate_file(_Upload(payload)) == ("image", [])
    assert "image/heic" in ALL_ALLOWED_MIMES


def test_a_heic_is_stored_under_its_own_extension():
    assert storage_filename("IMG_2932.HEIC", "image/heic") == "IMG_2932.heic"
    assert storage_filename("photo.jpg", "image/heif") == "photo.heif"


@pytest.mark.django_db
def test_a_heic_asset_gets_dimensions_and_a_thumbnail():
    """Processing opens the file with Pillow, which reads HEIF only through pillow-heif."""
    payload = _heic().getvalue()
    asset = MediaAsset.objects.create(
        filename="IMG_2932.HEIC",
        media_type=MediaAsset.MediaType.IMAGE,
        mime_type="image/heic",
        file=ContentFile(payload, name="IMG_2932.heic"),
        file_size=len(payload),
    )

    process_media_asset.now(str(asset.id))

    asset.refresh_from_db()
    assert asset.processing_status == MediaAsset.ProcessingStatus.COMPLETED
    assert (asset.width, asset.height) == (400, 200)
    assert asset.thumbnail
