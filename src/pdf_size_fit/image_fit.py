from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from io import BytesIO
from enum import Enum
from math import ceil
import os
from pathlib import Path
import shutil
import tempfile
from typing import Any, Callable

from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject, StreamObject

from .diagnose import Route, diagnose_pdf
from .source_version import frozen_source
from .progress import (
    ProgressCallback,
    ProgressEvent,
    ProgressPhase,
    report_progress,
)


class ImageFitStatus(str, Enum):
    FITTED = "fitted"
    ALREADY_BELOW_TARGET = "already-below-target"
    ROUTE_MISMATCH = "route-mismatch"
    UNSUPPORTED_IMAGE = "unsupported-image"
    TARGET_NOT_MET = "target-not-met"
    SIGNED_PDF_UNSUPPORTED = "signed-pdf-unsupported"
    PDF_A_UNSUPPORTED = "pdf-a-unsupported"


@dataclass(frozen=True)
class ImageFitAttempt:
    quality: int
    size_bytes: int
    scale: float = 1.0


@dataclass(frozen=True)
class ImageFitResult:
    status: ImageFitStatus
    input_path: str
    output_path: str | None
    input_size_bytes: int
    output_size_bytes: int | None
    target_bytes: int
    selected_quality: int | None
    images_replaced: int
    attempts: tuple[ImageFitAttempt, ...]
    reasons: tuple[str, ...]
    selected_scale: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data


class UnsupportedImageError(RuntimeError):
    pass


_REPLACED_IMAGE_KEYS = {
    "/Type", "/Subtype", "/Width", "/Height", "/ColorSpace",
    "/BitsPerComponent", "/Filter", "/DecodeParms", "/Length",
}
_PRESERVED_IMAGE_KEYS = {
    "/SMask", "/Interpolate", "/Intent", "/Name", "/StructParent",
    "/ID", "/OPI", "/Metadata", "/OC",
}
_REJECTED_IMAGE_KEYS = {"/Decode", "/Mask", "/ImageMask", "/SMaskInData"}
_ALLOWED_ICC_STREAM_KEYS = {
    "/N", "/Alternate", "/Range", "/Length", "/Filter", "/DecodeParms",
}
_ALLOWED_OPAQUE_SMASK_KEYS = {
    "/Type", "/Subtype", "/Width", "/Height", "/ColorSpace",
    "/BitsPerComponent", "/Filter", "/DecodeParms", "/Length",
    "/Decode", "/Interpolate", "/Intent", "/Alternates", "/Name",
    "/StructParent", "/ID", "/OPI",
}


def _resolve_pdf_obj(obj: Any) -> Any:
    return obj.get_object() if isinstance(obj, IndirectObject) else obj


def _contains_signature_field(field: Any, inherited_ft: Any = None) -> bool:
    field = _resolve_pdf_obj(field)
    if not isinstance(field, DictionaryObject):
        return False
    field_type = field.get("/FT", inherited_ft)
    if field_type == "/Sig":
        return True
    kids = _resolve_pdf_obj(field.get("/Kids"))
    if isinstance(kids, (ArrayObject, list)):
        return any(_contains_signature_field(kid, field_type) for kid in kids)
    return False


def _has_signature_structure(reader: PdfReader) -> bool:
    root = _resolve_pdf_obj(reader.trailer.get("/Root"))
    if not isinstance(root, DictionaryObject):
        return False
    if "/Perms" in root:
        return True
    acroform = _resolve_pdf_obj(root.get("/AcroForm"))
    if not isinstance(acroform, DictionaryObject):
        return False
    fields = _resolve_pdf_obj(acroform.get("/Fields"))
    if not isinstance(fields, (ArrayObject, list)):
        return False
    return any(_contains_signature_field(field) for field in fields)


def _has_pdfa_marker(reader: PdfReader) -> bool:
    root = _resolve_pdf_obj(reader.trailer.get("/Root"))
    if not isinstance(root, DictionaryObject):
        return False
    metadata = _resolve_pdf_obj(root.get("/Metadata"))
    if not isinstance(metadata, StreamObject):
        return False
    try:
        data = metadata.get_data().lower()
    except Exception:
        return False
    return b"http://www.aiim.org/pdfa/ns/id/" in data or b"pdfaid:part" in data


def _ref_key(ref: IndirectObject) -> tuple[int, int]:
    return ref.idnum, ref.generation


def _simple_colorspace(obj: StreamObject) -> str | None:
    colorspace = obj.get("/ColorSpace")
    if isinstance(colorspace, IndirectObject):
        colorspace = colorspace.get_object()
    if colorspace in ("/DeviceRGB", "/DeviceGray"):
        return str(colorspace)
    return None


def _validated_iccbased_rgb_colorspace(obj: StreamObject, image: Image.Image) -> Any | None:
    """Return the writer-local ICCBased color space only for a proven 8-bit RGB image.

    JPEG replacement creates a /DeviceRGB image dictionary. Reusing the same
    untransformed RGB samples requires restoring the *original* ICCBased array:
    otherwise the color profile silently disappears during replacement.
    """
    raw = obj.raw_get("/ColorSpace")
    space = _resolve_pdf_obj(raw)
    if not isinstance(space, ArrayObject) or len(space) != 2 or space[0] != "/ICCBased":
        return None

    profile_ref = space[1]
    if not isinstance(profile_ref, IndirectObject):
        raise UnsupportedImageError("ICCBased profile must be an indirect stream")
    profile = profile_ref.get_object()
    if not isinstance(profile, StreamObject):
        raise UnsupportedImageError("ICCBased profile is not a stream")
    unknown = {str(k) for k in profile.keys()} - _ALLOWED_ICC_STREAM_KEYS
    if unknown:
        raise UnsupportedImageError(
            "unsupported ICC profile dictionary keys: " + ", ".join(sorted(unknown))
        )
    if profile.get("/N") != 3 or profile.get("/Alternate", "/DeviceRGB") != "/DeviceRGB":
        raise UnsupportedImageError("only ICCBased /N 3 with DeviceRGB alternate is supported")

    value_range = _resolve_pdf_obj(profile.get("/Range"))
    if value_range is not None:
        if not isinstance(value_range, (ArrayObject, list)) or len(value_range) != 6:
            raise UnsupportedImageError("unsupported ICCBased /Range")
        try:
            normalized = [float(v) for v in value_range]
        except (TypeError, ValueError, OverflowError) as exc:
            raise UnsupportedImageError("unsupported ICCBased /Range") from exc
        if normalized != [0.0, 1.0] * 3:
            raise UnsupportedImageError("non-default ICCBased /Range is unsupported")

    # An RGB Pillow mode alone does not prove the encoded sample meaning.
    _reject_dct_color_transform_zero(obj, "ICCBased")

    if image.mode not in ("RGB", "RGBA") or (
        image.mode == "RGBA" and "/SMask" not in obj
    ):
        raise UnsupportedImageError("ICCBased image did not decode as RGB samples")
    try:
        from PIL import ImageCms  # Loaded only for ICC inputs, not ordinary RGB PDFs.

        icc_data = profile.get_data()
        cms_profile = ImageCms.ImageCmsProfile(BytesIO(icc_data))
        if cms_profile.profile.xcolor_space != "RGB ":
            raise UnsupportedImageError("ICCBased profile color channels are not RGB")
    except UnsupportedImageError:
        raise
    except Exception as exc:
        raise UnsupportedImageError(
            f"invalid or unreadable ICCBased RGB profile: {type(exc).__name__}"
        ) from exc
    return raw


def _decode_is_identity_gray(decode: Any) -> bool:
    if decode is None:
        return True
    decode = _resolve_pdf_obj(decode)
    if not isinstance(decode, (ArrayObject, list, tuple)) or len(decode) != 2:
        return False
    try:
        return float(decode[0]) == 0.0 and float(decode[1]) == 1.0
    except (TypeError, ValueError):
        return False


def _is_redundant_opaque_smask(smask: Any, *, width: int, height: int) -> bool:
    smask_obj = _resolve_pdf_obj(smask)
    if not isinstance(smask_obj, StreamObject) or smask_obj.get("/Subtype") != "/Image":
        return False
    if {str(key) for key in smask_obj.keys()} - _ALLOWED_OPAQUE_SMASK_KEYS:
        return False
    if "/Type" in smask_obj and smask_obj.get("/Type") != "/XObject":
        return False
    if _simple_colorspace(smask_obj) != "/DeviceGray":
        return False
    if smask_obj.get("/BitsPerComponent") != 8:
        return False
    if smask_obj.get("/Width") != width or smask_obj.get("/Height") != height:
        return False
    if "/Matte" in smask_obj:
        return False
    if any(key in smask_obj for key in ("/Mask", "/SMask", "/ImageMask", "/SMaskInData")):
        return False
    if not _decode_is_identity_gray(smask_obj.get("/Decode")):
        return False

    expected_bytes = width * height
    try:
        data = smask_obj.get_data()
    except Exception:
        return False
    if len(data) != expected_bytes:
        return False
    return data.strip(b"\xff") == b""


def _safe_page_images(page: Any):
    """Enumerate lazily; malformed image dictionaries may fail inside pypdf."""
    try:
        yield from page.images
    except Exception as exc:
        raise UnsupportedImageError(
            f"pypdf could not enumerate/decode an image XObject: {type(exc).__name__}"
        ) from exc


def _find_redundant_opaque_smask_images(input_path: Path) -> frozenset[tuple[int, int]]:
    reader = PdfReader(str(input_path))
    seen: set[tuple[int, int]] = set()
    removable: set[tuple[int, int]] = set()

    for page in reader.pages:
        for img in _safe_page_images(page):
            ref = img.indirect_reference
            if ref is None:
                continue
            key = _ref_key(ref)
            if key in seen:
                continue
            seen.add(key)

            obj = ref.get_object()
            smask = obj.get("/SMask")
            if smask is None:
                continue

            width = obj.get("/Width")
            height = obj.get("/Height")
            if not isinstance(width, int) or not isinstance(height, int):
                raise UnsupportedImageError("/SMask base image dimensions are not integer values")
            if not _is_redundant_opaque_smask(smask, width=width, height=height):
                raise UnsupportedImageError(
                    "downsampling an image with a non-redundant or unproven /SMask is not supported"
                )
            removable.add(key)

    return frozenset(removable)


def _reject_dct_color_transform_zero(obj: StreamObject, colorspace_name: str) -> None:
    """Refuse DCT samples Pillow may interpret differently from the PDF."""
    filters = _resolve_pdf_obj(obj.get("/Filter"))
    filter_items = list(filters) if isinstance(filters, ArrayObject) else [filters]
    parms = _resolve_pdf_obj(obj.get("/DecodeParms"))
    parm_items = list(parms) if isinstance(parms, ArrayObject) else [parms]
    for index, item in enumerate(filter_items):
        if _resolve_pdf_obj(item) != "/DCTDecode" or index >= len(parm_items):
            continue
        dct_parms = _resolve_pdf_obj(parm_items[index])
        if isinstance(dct_parms, DictionaryObject) and _resolve_pdf_obj(
            dct_parms.get("/ColorTransform")
        ) == 0:
            raise UnsupportedImageError(
                f"{colorspace_name} DCT /ColorTransform 0 is unsupported: "
                "decoded RGB samples may differ from PDF rendering"
            )


def _validate_image_for_replacement(img: Any) -> tuple[IndirectObject, dict[Any, Any]]:
    ref = img.indirect_reference
    if ref is None:
        raise UnsupportedImageError("inline images cannot be replaced with pypdf ImageFile.replace()")

    obj = ref.get_object()
    if not isinstance(obj, StreamObject) or obj.get("/Subtype") != "/Image":
        raise UnsupportedImageError("encountered an image entry that is not an image XObject stream")

    keys = {str(key) for key in obj.keys()}
    rejected = keys & _REJECTED_IMAGE_KEYS
    if rejected:
        raise UnsupportedImageError(
            "unsupported image dictionary keys that may change rendering semantics: "
            + ", ".join(sorted(rejected))
        )
    unknown = keys - _REPLACED_IMAGE_KEYS - _PRESERVED_IMAGE_KEYS - _REJECTED_IMAGE_KEYS
    if unknown:
        raise UnsupportedImageError(
            "unknown image dictionary keys are not safe to discard during replacement: "
            + ", ".join(sorted(unknown))
        )

    colorspace = _simple_colorspace(obj)
    if colorspace == "/DeviceRGB":
        _reject_dct_color_transform_zero(obj, "DeviceRGB")

    if obj.get("/BitsPerComponent") != 8:
        raise UnsupportedImageError(
            f"unsupported bits per component: {obj.get('/BitsPerComponent')!r}; current PoC accepts 8-bit images"
        )

    icc_colorspace = None
    if colorspace is None:
        if img.image is None:
            raise UnsupportedImageError("pypdf could not decode an image XObject through Pillow")
        icc_colorspace = _validated_iccbased_rgb_colorspace(obj, img.image)
        if icc_colorspace is None:
            raise UnsupportedImageError(f"unsupported image color space: {obj.get('/ColorSpace')!r}")

    smask = obj.get("/SMask")
    if smask is not None:
        smask_obj = smask.get_object() if isinstance(smask, IndirectObject) else smask
        if not isinstance(smask_obj, StreamObject):
            raise UnsupportedImageError("/SMask is not a stream")
        if smask_obj.get("/Width") != obj.get("/Width") or smask_obj.get("/Height") != obj.get("/Height"):
            raise UnsupportedImageError("/SMask dimensions do not match the base image")

    if img.image is None:
        raise UnsupportedImageError("pypdf could not decode an image XObject through Pillow")

    preserved = {key: value for key, value in obj.items() if str(key) in _PRESERVED_IMAGE_KEYS}
    if icc_colorspace is not None:
        preserved[NameObject("/ColorSpace")] = icc_colorspace
    return ref, preserved


def _base_image_for_jpeg(image: Image.Image, *, has_smask: bool) -> Image.Image:
    if image.mode == "RGB":
        return image
    if image.mode == "L":
        return image
    if has_smask:
        if image.mode == "LA":
            return image.getchannel("L")
        return image.convert("RGB")
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        raise UnsupportedImageError("transparent image has no reusable /SMask")
    return image.convert("RGB")


def _build_candidate(
    input_path: Path,
    output_path: Path,
    *,
    quality: int,
    scale: float = 1.0,
    removable_opaque_smask_refs: frozenset[tuple[int, int]] = frozenset(),
) -> int:
    if not 0.0 < scale <= 1.0:
        raise ValueError("scale must be greater than 0 and at most 1")

    writer = PdfWriter(clone_from=str(input_path))
    seen: set[tuple[int, int]] = set()
    replaced = 0

    for page in writer.pages:
        for img in _safe_page_images(page):
            if img.indirect_reference is None:
                continue

            key = _ref_key(img.indirect_reference)
            if key in seen:
                continue
            seen.add(key)

            ref, preserved = _validate_image_for_replacement(img)
            has_smask = NameObject("/SMask") in preserved
            replacement = _base_image_for_jpeg(img.image, has_smask=has_smask)

            if scale < 1.0:
                if has_smask:
                    writer_obj = ref.get_object()
                    width = writer_obj.get("/Width")
                    height = writer_obj.get("/Height")
                    smask = writer_obj.get("/SMask")
                    if (
                        not removable_opaque_smask_refs
                        or not isinstance(width, int)
                        or not isinstance(height, int)
                        or smask is None
                        or not _is_redundant_opaque_smask(smask, width=width, height=height)
                    ):
                        raise UnsupportedImageError(
                            "downsampling an image with a non-redundant or unproven /SMask is not supported"
                        )
                    preserved.pop(NameObject("/SMask"), None)
                new_width = max(1, ceil(replacement.width * scale))
                new_height = max(1, ceil(replacement.height * scale))
                replacement = replacement.resize((new_width, new_height), Image.Resampling.LANCZOS)

            try:
                img.replace(replacement, quality=quality, subsampling=0)
            except Exception as exc:
                raise UnsupportedImageError(
                    f"image replacement failed for {img.name}: {type(exc).__name__}: {exc}"
                ) from exc

            new_obj = ref.get_object()
            for preserved_key, value in preserved.items():
                new_obj[preserved_key] = value

            replaced += 1

    if replaced == 0:
        raise UnsupportedImageError("no replaceable image XObjects were found")

    with output_path.open("wb") as f:
        writer.write(f)
    return replaced


def _page_signature(reader: PdfReader) -> tuple[tuple[float, float, float, float, int], ...]:
    sig = []
    for page in reader.pages:
        box = page.mediabox
        sig.append(
            (
                float(box.left),
                float(box.bottom),
                float(box.right),
                float(box.top),
                int(page.get("/Rotate", 0) or 0),
            )
        )
    return tuple(sig)


def _verify_candidate(input_path: Path, candidate_path: Path) -> None:
    source = PdfReader(str(input_path))
    candidate = PdfReader(str(candidate_path))
    if len(source.pages) != len(candidate.pages):
        raise RuntimeError("candidate page count differs from input")
    if _page_signature(source) != _page_signature(candidate):
        raise RuntimeError("candidate page dimensions or rotation differ from input")


def _quality_probes(min_quality: int) -> tuple[int, ...]:
    coarse = [100, 95, 90, 85, 80, 75, 70, 65, 60, 55, 50]
    values = [q for q in coarse if q >= min_quality]
    if min_quality not in values:
        values.append(min_quality)
    return tuple(values)


def _max_unique_candidate_builds(min_quality: int, min_scale: float) -> int:
    coarse = _quality_probes(min_quality)
    n = len(coarse)
    max_search_quality_success = 1
    for k in range(1, n):
        builds = (k + 1) + (coarse[k - 1] - coarse[k] - 1)
        if builds > max_search_quality_success:
            max_search_quality_success = builds

    max_full_res = max(n, max_search_quality_success)

    min_percent = max(1, ceil(min_scale * 100))
    if min_percent >= 100:
        return max_full_res

    num_scales = 100 - min_percent

    if n == 1:
        max_downsampled_refine = 0
    else:
        max_downsampled_refine = 1
        for k in range(1, n - 1):
            builds = (k + 1) + (coarse[k - 1] - coarse[k] - 1)
            if builds > max_downsampled_refine:
                max_downsampled_refine = builds
        builds = (n - 1) + (coarse[n - 2] - coarse[n - 1] - 1)
        if builds > max_downsampled_refine:
            max_downsampled_refine = builds

    downsampled_total = n + num_scales + max_downsampled_refine
    return max(max_full_res, downsampled_total)


class _ExclusiveOutput:
    """Publish one new file and, on failure, remove only that same file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._file_id: tuple[int, int] | None = None
        # Size and mtime also reject a new file that reuses a freed file ID.
        self._content_id: tuple[int, int] | None = None

    def publish(self, candidate: Path) -> None:
        """Never replace a file created by another process during the search."""
        try:
            with candidate.open("rb") as source:
                # "xb" atomically refuses an existing pathname.
                with self.path.open("xb") as destination:
                    created = os.fstat(destination.fileno())
                    self._file_id = (created.st_dev, created.st_ino)
                    shutil.copyfileobj(source, destination)
            # Windows finalizes the modification time when the handle closes.
            current = self.path.stat()
            if (current.st_dev, current.st_ino) != self._file_id:
                raise RuntimeError("output was replaced by another process")
            self._content_id = (current.st_size, current.st_mtime_ns)
        except BaseException:
            self.discard()
            raise

    def discard(self) -> None:
        """Remove the published file unless another process has replaced it."""
        if self._file_id is None:
            return
        try:
            current = self.path.stat()
        except FileNotFoundError:
            return
        if (current.st_dev, current.st_ino) != self._file_id:
            return
        if self._content_id not in (None, (current.st_size, current.st_mtime_ns)):
            return
        self.path.unlink(missing_ok=True)


def fit_image_heavy_pdf(
    input_path: str | Path,
    output_path: str | Path,
    *,
    target_bytes: int = 10_000_000,
    min_quality: int = 70,
    min_scale: float = 1.0,
    progress_callback: ProgressCallback | None = None,
) -> ImageFitResult:
    """Search a frozen source version and reject an externally modified original."""
    original = Path(input_path)
    destination = Path(output_path)
    if original.resolve() == destination.resolve():
        raise ValueError("output_path must differ from input_path")
    if destination.exists():
        raise FileExistsError(f"output path already exists: {destination}")
    output = _ExclusiveOutput(destination)
    with frozen_source(original) as source:
        result = _fit_image_heavy_pdf_from_snapshot(
            source.path, destination,
            target_bytes=target_bytes,
            min_quality=min_quality,
            min_scale=min_scale,
            progress_callback=progress_callback,
            _check_original=source.require_current,
            _output=output,
        )
        try:
            source.require_current()
        except BaseException:
            output.discard()
            raise
        return replace(result, input_path=str(original))


def _fit_image_heavy_pdf_from_snapshot(
    input_path: str | Path,
    output_path: str | Path,
    *,
    target_bytes: int = 10_000_000,
    min_quality: int = 70,
    min_scale: float = 1.0,
    progress_callback: ProgressCallback | None = None,
    _check_original: Callable[[], None],
    _output: _ExclusiveOutput,
) -> ImageFitResult:
    if target_bytes <= 0:
        raise ValueError("target_bytes must be greater than zero")
    if not 1 <= min_quality <= 100:
        raise ValueError("min_quality must be between 1 and 100")
    if not 0.0 < min_scale <= 1.0:
        raise ValueError("min_scale must be greater than 0 and at most 1")

    input_path = Path(input_path)
    output_path = Path(output_path)
    if input_path.resolve() == output_path.resolve():
        raise ValueError("output_path must differ from input_path")
    if output_path.exists():
        raise FileExistsError(f"output path already exists: {output_path}")

    input_size = input_path.stat().st_size
    diagnosis = diagnose_pdf(input_path, target_bytes=target_bytes)
    if diagnosis.route is Route.SKIP:
        return ImageFitResult(
            status=ImageFitStatus.ALREADY_BELOW_TARGET,
            input_path=str(input_path), output_path=None,
            input_size_bytes=input_size, output_size_bytes=None,
            target_bytes=target_bytes, selected_quality=None,
            images_replaced=0, attempts=(),
            reasons=("input is already at or below the target size; no output was written",),
        )
    if diagnosis.route is not Route.IMAGE_HEAVY:
        return ImageFitResult(
            status=ImageFitStatus.ROUTE_MISMATCH,
            input_path=str(input_path), output_path=None,
            input_size_bytes=input_size, output_size_bytes=None,
            target_bytes=target_bytes, selected_quality=None,
            images_replaced=0, attempts=(),
            reasons=(f"diagnosis proposed route {diagnosis.route.value!r}, not 'image-heavy'",),
        )

    if _has_signature_structure(PdfReader(str(input_path))):
        return ImageFitResult(
            status=ImageFitStatus.SIGNED_PDF_UNSUPPORTED,
            input_path=str(input_path), output_path=None,
            input_size_bytes=input_size, output_size_bytes=None,
            target_bytes=target_bytes, selected_quality=None,
            images_replaced=0, attempts=(),
            reasons=(
                "PDF contains a signature field or certification permissions structure",
                "rewriting a signed PDF can invalidate signatures, so the current PoC writes no output",
            ),
        )

    if _has_pdfa_marker(PdfReader(str(input_path))):
        return ImageFitResult(
            status=ImageFitStatus.PDF_A_UNSUPPORTED,
            input_path=str(input_path), output_path=None,
            input_size_bytes=input_size, output_size_bytes=None,
            target_bytes=target_bytes, selected_quality=None,
            images_replaced=0, attempts=(),
            reasons=(
                "PDF contains PDF/A identification metadata",
                "the current PoC does not verify PDF/A conformance after rewriting, so no output is written",
            ),
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    attempts: list[ImageFitAttempt] = []
    best_candidate: Path | None = None
    best_quality: int | None = None
    best_size: int | None = None
    best_replaced = 0
    best_scale: float | None = None
    removable_opaque_smask_refs: frozenset[tuple[int, int]] = frozenset()

    total_budget = _max_unique_candidate_builds(min_quality, min_scale)

    try:
        with tempfile.TemporaryDirectory(prefix="pdf-size-fit-") as temp_dir_name:
            temp_dir = Path(temp_dir_name)
            cache: dict[tuple[int, int], tuple[Path, int, int]] = {}

            def measure(scale_percent: int, quality: int) -> tuple[Path, int, int]:
                cache_key = (scale_percent, quality)
                cached = cache.get(cache_key)
                if cached is not None:
                    return cached

                scale = scale_percent / 100.0
                candidate = temp_dir / f"candidate-s{scale_percent:03d}-q{quality}.pdf"
                replaced = _build_candidate(
                    input_path,
                    candidate,
                    quality=quality,
                    scale=scale,
                    removable_opaque_smask_refs=removable_opaque_smask_refs,
                )
                _verify_candidate(input_path, candidate)
                size = candidate.stat().st_size
                attempts.append(ImageFitAttempt(quality=quality, size_bytes=size, scale=scale))
                result = (candidate, size, replaced)
                cache[cache_key] = result
                report_progress(
                    progress_callback,
                    ProgressEvent(
                        phase=ProgressPhase.HIGH_QUALITY_SEARCH,
                        completed=len(attempts),
                        total=total_budget,
                    ),
                )
                return result

            def search_quality(scale_percent: int) -> tuple[Path, int, int, int] | None:
                previous_over_quality: int | None = None
                for quality in _quality_probes(min_quality):
                    candidate, size, replaced = measure(scale_percent, quality)
                    if size <= target_bytes:
                        best = (candidate, quality, size, replaced)
                        if quality == 100 or previous_over_quality is None:
                            return best

                        for refine_quality in range(previous_over_quality - 1, quality, -1):
                            refined, refined_size, refined_replaced = measure(scale_percent, refine_quality)
                            if refined_size <= target_bytes:
                                return refined, refine_quality, refined_size, refined_replaced
                        return best
                    previous_over_quality = quality
                return None

            try:
                full_resolution = search_quality(100)
            except UnsupportedImageError as exc:
                return ImageFitResult(
                    status=ImageFitStatus.UNSUPPORTED_IMAGE,
                    input_path=str(input_path), output_path=None,
                    input_size_bytes=input_size, output_size_bytes=None,
                    target_bytes=target_bytes, selected_quality=None,
                    images_replaced=0, attempts=tuple(attempts),
                    reasons=(str(exc), "input was left unchanged and no output was written"),
                )

            if full_resolution is not None:
                best_candidate, best_quality, best_size, best_replaced = full_resolution
                best_scale = 1.0
            elif min_scale < 1.0:
                min_percent = max(1, ceil(min_scale * 100))
                if min_percent <= 99:
                    try:
                        removable_opaque_smask_refs = _find_redundant_opaque_smask_images(input_path)
                        selected_percent: int | None = None
                        for scale_percent in range(99, min_percent - 1, -1):
                            _, scale_size, _ = measure(scale_percent, min_quality)
                            if scale_size <= target_bytes:
                                selected_percent = scale_percent
                                break
                    except UnsupportedImageError as exc:
                        return ImageFitResult(
                            status=ImageFitStatus.UNSUPPORTED_IMAGE,
                            input_path=str(input_path), output_path=None,
                            input_size_bytes=input_size, output_size_bytes=None,
                            target_bytes=target_bytes, selected_quality=None,
                            images_replaced=0, attempts=tuple(attempts),
                            reasons=(
                                str(exc),
                                "full-resolution JPEG quality search did not meet the target and the downsampling fallback is unsafe for this image structure",
                                "input was left unchanged and no output was written",
                            ),
                        )

                    if selected_percent is not None:
                        downsampled = search_quality(selected_percent)
                        if downsampled is None:
                            raise RuntimeError("minimum-quality scale probe fit but quality search found no fitting candidate")
                        best_candidate, best_quality, best_size, best_replaced = downsampled
                        best_scale = selected_percent / 100.0

            if best_candidate is None or best_quality is None or best_size is None or best_scale is None:
                return ImageFitResult(
                    status=ImageFitStatus.TARGET_NOT_MET,
                    input_path=str(input_path), output_path=None,
                    input_size_bytes=input_size, output_size_bytes=None,
                    target_bytes=target_bytes, selected_quality=None,
                    images_replaced=0, attempts=tuple(attempts),
                    reasons=(
                        f"target was not met at or above JPEG quality {min_quality} and image scale {min_scale:.0%}",
                        "no output was written; another compression route or user-visible fallback is required",
                    ),
                )

            _check_original()
            _output.publish(best_candidate)
    except BaseException:
        _output.discard()
        raise

    try:
        _verify_candidate(input_path, output_path)
        final_size = output_path.stat().st_size
        _check_original()
        if final_size > target_bytes:
            raise RuntimeError("selected output unexpectedly exceeds target after final copy")
    except BaseException:
        _output.discard()
        raise

    if best_scale < 1.0:
        fit_reason = (
            f"image-heavy route met target at {best_scale:.0%} image scale and JPEG quality {best_quality}"
        )
    else:
        fit_reason = f"image-heavy route met target at full image resolution and JPEG quality {best_quality}"

    result_reasons = [
        fit_reason,
        "each candidate was rebuilt from the original PDF; lossy recompression was not cumulative",
        "page count, media boxes, and rotation were verified before accepting the output",
    ]
    if best_scale < 1.0 and removable_opaque_smask_refs:
        result_reasons.append(
            f"removed {len(removable_opaque_smask_refs)} redundant fully opaque /SMask reference(s) before downsampling"
        )

    return ImageFitResult(
        status=ImageFitStatus.FITTED,
        input_path=str(input_path), output_path=str(output_path),
        input_size_bytes=input_size, output_size_bytes=final_size,
        target_bytes=target_bytes, selected_quality=best_quality,
        images_replaced=best_replaced, attempts=tuple(attempts),
        reasons=tuple(result_reasons),
        selected_scale=best_scale,
    )
