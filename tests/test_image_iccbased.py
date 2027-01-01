"""Synthetic ICCBased RGB regression and fail-closed tests for Stage 2 (#42)."""

from __future__ import annotations

import errno
import hashlib
from io import BytesIO
import os
from pathlib import Path

import pytest
import pypdfium2 as pdfium
from PIL import Image, ImageCms, ImageChops, ImageStat
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    BooleanObject,
    DictionaryObject,
    DecodedStreamObject,
    FloatObject,
    IndirectObject,
    NameObject,
    NullObject,
    NumberObject,
    TextStringObject,
)
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from pdf_size_fit.image_fit import (
    ImageFitStatus,
    UnsupportedImageError,
    _build_candidate,
    _rename_without_replacing,
    fit_image_heavy_pdf,
)
from pdf_size_fit.image_first_fit import fit_image_heavy_pdf_first_fit
from pdf_size_fit.source_version import FrozenSource, SourceChangedError
from tools.generate_fixtures import generate_image_heavy


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _srgb_profile() -> bytes:
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


def _gradient_shared_pdf(path: Path) -> None:
    # Smooth, nontrivial color variation provides a meaningful JPEG fidelity
    # assertion. Pure random noise is inappropriate for a strict pixel metric.
    image = Image.new("RGB", (300, 300))
    pixels = image.load()
    for y in range(300):
        for x in range(300):
            pixels[x, y] = (
                round(x * 255 / 299),
                round(y * 255 / 299),
                round((x + y) * 255 / 598),
            )
    c = canvas.Canvas(str(path), pagesize=A4)
    reader = ImageReader(image)
    for _ in range(2):
        c.drawImage(reader, 0, 0, width=A4[0], height=A4[1])
        c.showPage()
    c.save()


def _make_icc_pdf(
    source: Path,
    target: Path,
    *,
    n: int = 3,
    alternate: str = "/DeviceRGB",
    profile_data: bytes | None = None,
    range_values: list[int] | None = None,
    icc_extra_key: bool = False,
    base_decode: bool = False,
    bits_per_component: int | None = None,
) -> bytes:
    profile_bytes = _srgb_profile() if profile_data is None else profile_data
    writer = PdfWriter(clone_from=str(source))
    first = writer.pages[0].images[0]
    ref = first.indirect_reference
    assert ref is not None
    image_obj = ref.get_object()
    profile = DecodedStreamObject()
    profile.set_data(profile_bytes)
    profile[NameObject("/N")] = NumberObject(n)
    profile[NameObject("/Alternate")] = NameObject(alternate)
    if range_values is not None:
        profile[NameObject("/Range")] = ArrayObject(
            [NumberObject(value) for value in range_values]
        )
    if icc_extra_key:
        profile[NameObject("/Unexpected")] = NumberObject(1)
    profile_ref = writer._add_object(profile)
    image_obj[NameObject("/ColorSpace")] = ArrayObject(
        [NameObject("/ICCBased"), profile_ref]
    )
    if base_decode:
        image_obj[NameObject("/Decode")] = ArrayObject(
            [NumberObject(0), NumberObject(1)] * 3
        )
    if bits_per_component is not None:
        image_obj[NameObject("/BitsPerComponent")] = NumberObject(bits_per_component)
    with target.open("wb") as f:
        writer.write(f)
    return profile_bytes


def _icc_obj(reader: PdfReader):
    image = reader.pages[0].images[0]
    ref = image.indirect_reference
    assert ref is not None
    obj = ref.get_object()
    space = obj["/ColorSpace"]
    assert space[0] == "/ICCBased"
    return image, obj, space[1].get_object()


def test_iccbased_full_resolution_preserves_profile_shared_ref_and_pixels(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base.pdf"
    source = tmp_path / "icc.pdf"
    output = tmp_path / "replaced.pdf"
    _gradient_shared_pdf(base)
    profile_bytes = _make_icc_pdf(base, source)
    source_hash = _sha256(source)

    original = PdfReader(str(source))
    assert len(original.pages) == 2
    original_image, original_obj, _ = _icc_obj(original)
    assert original_image.image.mode == "RGB"
    assert original.pages[0].images[0].indirect_reference.idnum == (
        original.pages[1].images[0].indirect_reference.idnum
    )

    count = _build_candidate(source, output, quality=95, scale=1.0)
    assert count == 1
    assert _sha256(source) == source_hash
    result = PdfReader(str(output))
    out_image, out_obj, out_profile = _icc_obj(result)
    assert len(result.pages) == 2
    assert result.pages[0].images[0].indirect_reference.idnum == (
        result.pages[1].images[0].indirect_reference.idnum
    )
    assert out_profile.get_data() == profile_bytes
    assert out_profile["/N"] == 3
    assert out_obj["/BitsPerComponent"] == 8
    assert out_image.image.mode == "RGB"
    assert original_obj["/Width"] == out_obj["/Width"]
    assert original_obj["/Height"] == out_obj["/Height"]
    # JPEG is lossy; quantify a synthetic pixel-difference bound, not equality.
    diff = ImageChops.difference(original_image.image, out_image.image)
    assert max(ImageStat.Stat(diff).mean) < 15


@pytest.mark.parametrize(
    "kwargs,reason",
    [
        ({"n": 4}, "only ICCBased /N 3"),
        ({"alternate": "/DeviceCMYK"}, "pypdf could not enumerate/decode an image XObject"),
        ({"range_values": [1, 0, 0, 1, 0, 1]}, "non-default ICCBased /Range"),
        ({"range_values": [0, 1, 0, 1]}, "unsupported ICCBased /Range"),
        ({"profile_data": b"not an ICC profile"}, "invalid or unreadable ICCBased"),
        ({"icc_extra_key": True}, "unsupported ICC profile dictionary keys"),
        ({"base_decode": True}, "unsupported image dictionary keys"),
        ({"bits_per_component": 16}, "unsupported bits per component"),
    ],
)
def test_iccbased_bad_semantics_fail_closed_without_writing(
    tmp_path: Path, kwargs: dict, reason: str
) -> None:
    base = tmp_path / "base.pdf"
    source = tmp_path / "unsupported.pdf"
    output = tmp_path / "must-not-exist.pdf"
    generate_image_heavy(base, pages=1, image_size=160)
    _make_icc_pdf(base, source, **kwargs)
    source_hash = _sha256(source)

    with pytest.raises(UnsupportedImageError, match=reason):
        _build_candidate(source, output, quality=70, scale=1.0)
    assert not output.exists()
    assert source_hash == _sha256(source)


@pytest.mark.parametrize("first_fit", [True, False])
def test_iccbased_integrates_with_both_image_fit_searches(
    tmp_path: Path, first_fit: bool
) -> None:
    base = tmp_path / "base.pdf"
    source = tmp_path / "icc.pdf"
    output = tmp_path / "fitted.pdf"
    generate_image_heavy(base, pages=1, image_size=300)
    profile_bytes = _make_icc_pdf(base, source)
    source_hash = _sha256(source)

    fn = fit_image_heavy_pdf_first_fit if first_fit else fit_image_heavy_pdf
    result = fn(source, output, target_bytes=120_000, min_quality=70)
    assert result.status is ImageFitStatus.FITTED
    assert result.output_size_bytes is not None
    assert result.output_size_bytes <= 120_000
    assert result.images_replaced == 1
    assert _sha256(source) == source_hash
    _, _, profile = _icc_obj(PdfReader(str(output)))
    assert profile.get_data() == profile_bytes


def _transparent_source(path: Path) -> None:
    image = Image.new("RGBA", (180, 180))
    pixels = image.load()
    for y in range(180):
        for x in range(180):
            pixels[x, y] = (x % 255, y % 255, (x + y) % 255, 60 + (x % 190))
    c = canvas.Canvas(str(path), pagesize=A4)
    c.drawImage(ImageReader(image), 0, 0, width=A4[0], height=A4[1], mask="auto")
    c.save()


def test_iccbased_full_resolution_preserves_nonopaque_soft_mask(tmp_path: Path) -> None:
    base = tmp_path / "base.pdf"
    source = tmp_path / "icc-smask.pdf"
    output = tmp_path / "fit.pdf"
    _transparent_source(base)
    profile_bytes = _make_icc_pdf(base, source)
    source_reader = PdfReader(str(source))
    obj = source_reader.pages[0].images[0].indirect_reference.get_object()
    old_mask = obj["/SMask"].get_object().get_data()

    assert _build_candidate(source, output, quality=85, scale=1.0) == 1
    _, fitted_obj, profile = _icc_obj(PdfReader(str(output)))
    assert fitted_obj["/SMask"].get_object().get_data() == old_mask
    assert profile.get_data() == profile_bytes

    with pytest.raises(UnsupportedImageError, match="non-redundant or unproven /SMask"):
        _build_candidate(source, tmp_path / "no-scaled.pdf", quality=85, scale=0.80)
    assert not (tmp_path / "no-scaled.pdf").exists()


def test_iccbased_soft_mask_preserves_alpha_compositing(tmp_path: Path) -> None:
    """Check both the raw indirect mask and the composited PDFium output."""
    base = tmp_path / "base.pdf"
    source = tmp_path / "icc.pdf"
    output = tmp_path / "fitted.pdf"
    no_mask = tmp_path / "negative-control.pdf"
    image = Image.new("RGBA", (256, 128), (232, 45, 32, 255))
    for i, alpha in enumerate((0, 64, 160, 255)):
        image.paste((232, 45, 32, alpha), (64 * i, 0, 64 * (i + 1), 128))
    c = canvas.Canvas(str(base), pagesize=(256, 128))
    c.setFillColorRGB(24 / 255, 105 / 255, 201 / 255)
    c.rect(0, 0, 256, 128, stroke=0, fill=1)
    c.drawImage(ImageReader(image), 0, 0, 256, 128, mask="auto")
    c.save()
    _make_icc_pdf(base, source)

    assert _build_candidate(source, output, quality=85, scale=1.0) == 1
    _, source_obj, _ = _icc_obj(PdfReader(str(source)))
    _, fitted_obj, _ = _icc_obj(PdfReader(str(output)))
    source_mask = source_obj.raw_get("/SMask")
    fitted_mask = fitted_obj.raw_get("/SMask")
    assert isinstance(source_mask, IndirectObject)
    assert isinstance(fitted_mask, IndirectObject)
    assert fitted_mask.get_object().get_data() == source_mask.get_object().get_data()

    def sample(path: Path) -> list[tuple[int, int, int]]:
        pdf = pdfium.PdfDocument(str(path))
        try:
            page = pdf[0]
            try:
                bitmap = page.render(scale=1)
                try:
                    pixels = bitmap.to_pil().convert("RGB")
                    return [pixels.getpixel((x, 64)) for x in (32, 96, 160, 224)]
                finally:
                    bitmap.close()
            finally:
                page.close()
        finally:
            pdf.close()

    def color_delta(a, b) -> int:
        return max(abs(x - y) for x, y in zip(a, b, strict=True))

    expected = sample(source)
    assert color_delta(expected[0], (24, 105, 201)) <= 3
    assert all(expected[i][0] < expected[i + 1][0] for i in range(3))
    assert all(color_delta(a, b) <= 5 for a, b in zip(expected, sample(output), strict=True))

    # A JPEG may still decode correctly with a missing mask; the render check
    # must catch the lost transparency rather than just inspect image bytes.
    writer = PdfWriter(clone_from=str(output))
    ref = writer.pages[0].images[0].indirect_reference
    assert ref is not None
    del ref.get_object()[NameObject("/SMask")]
    with no_mask.open("wb") as fp:
        writer.write(fp)
    broken = sample(no_mask)
    assert color_delta(expected[0], broken[0]) >= 40
    assert color_delta(expected[-1], broken[-1]) <= 5


def test_iccbased_target_not_met_keeps_output_absent(tmp_path: Path) -> None:
    base = tmp_path / "base.pdf"
    source = tmp_path / "icc.pdf"
    output = tmp_path / "no-output.pdf"
    generate_image_heavy(base, pages=1, image_size=160)
    _make_icc_pdf(base, source)
    result = fit_image_heavy_pdf_first_fit(
        source, output, target_bytes=500, min_quality=70, min_scale=1.0
    )
    assert result.status is ImageFitStatus.TARGET_NOT_MET
    assert not output.exists()


@pytest.mark.parametrize("value_kind", ["direct", "indirect"])
@pytest.mark.parametrize("first_fit", [True, False])
def test_icc_dct_explicit_color_transform_zero_refuses_wrong_colors(
    tmp_path: Path, first_fit: bool, value_kind: str
) -> None:
    """Pillow RGB is not proof of PDF DCT ColorTransform 0 sample meaning."""
    base = tmp_path / "base.pdf"
    icc = tmp_path / "icc.pdf"
    source = tmp_path / "transform-zero.pdf"
    output = tmp_path / "must-not-exist.pdf"
    generate_image_heavy(base, pages=1, image_size=180)
    _make_icc_pdf(base, icc)
    writer = PdfWriter(clone_from=str(icc))
    img = writer.pages[0].images[0]
    ref = img.indirect_reference
    assert ref is not None
    jpeg = BytesIO()
    img.image.save(jpeg, "JPEG", quality=98, subsampling=0)
    assert b"Adobe" not in jpeg.getvalue()
    obj = ref.get_object()
    obj[NameObject("/Filter")] = NameObject("/DCTDecode")
    transform = (
        NumberObject(0)
        if value_kind == "direct"
        else writer._add_object(NumberObject(0))
    )
    if value_kind == "indirect":
        assert isinstance(transform, IndirectObject)
    obj[NameObject("/DecodeParms")] = DictionaryObject(
        {NameObject("/ColorTransform"): transform}
    )
    obj._data = jpeg.getvalue()
    with source.open("wb") as stream:
        writer.write(stream)
    before = _sha256(source)
    fn = fit_image_heavy_pdf_first_fit if first_fit else fit_image_heavy_pdf
    result = fn(source, output, target_bytes=1000, min_quality=70)
    assert result.status is ImageFitStatus.UNSUPPORTED_IMAGE
    assert any("ColorTransform 0" in reason for reason in result.reasons)
    assert not output.exists()
    assert _sha256(source) == before


@pytest.mark.parametrize("colorspace", ["ICCBased", "DeviceRGB"])
@pytest.mark.parametrize("indirect", [False, True])
@pytest.mark.parametrize(
    "value",
    [
        NullObject(),
        FloatObject("0.5"),
        NumberObject(2),
        NumberObject(-1),
        BooleanObject(True),
        NameObject("/Foo"),
        TextStringObject("1"),
    ],
    ids=["null", "half", "two", "negative", "true", "name", "string"],
)
@pytest.mark.parametrize("first_fit", [True, False])
def test_dct_color_transform_other_than_one_is_refused(
    tmp_path: Path, first_fit: bool, value, indirect: bool, colorspace: str
) -> None:
    base = tmp_path / "base.pdf"
    rgb = tmp_path / "rgb.pdf"
    source = tmp_path / "source.pdf"
    output = tmp_path / "must-not-exist.pdf"
    _gradient_shared_pdf(base)
    if colorspace == "ICCBased":
        _make_icc_pdf(base, rgb)
    else:
        rgb = base
    writer = PdfWriter(clone_from=str(rgb))
    img = writer.pages[0].images[0]
    assert img.indirect_reference is not None
    obj = img.indirect_reference.get_object()
    jpeg = BytesIO()
    img.image.save(jpeg, "JPEG", quality=100, subsampling=0)
    obj[NameObject("/Filter")] = NameObject("/DCTDecode")
    obj[NameObject("/DecodeParms")] = DictionaryObject(
        {NameObject("/ColorTransform"): writer._add_object(value) if indirect else value}
    )
    obj._data = jpeg.getvalue()
    with source.open("wb") as stream:
        writer.write(stream)
    before = _sha256(source)
    fn = fit_image_heavy_pdf_first_fit if first_fit else fit_image_heavy_pdf
    result = fn(
        source, output, target_bytes=source.stat().st_size * 3 // 4, min_quality=70
    )
    assert result.status is ImageFitStatus.UNSUPPORTED_IMAGE, result.reasons
    assert any(
        f"{colorspace} DCT /ColorTransform" in reason for reason in result.reasons
    )
    assert not output.exists()
    assert _sha256(source) == before


def _render_mean_error(left: Path, right: Path) -> float:
    """Mean absolute RGB difference of the first page as rendered by PDFium."""
    rendered = []
    for path in (left, right):
        pdf = pdfium.PdfDocument(str(path))
        try:
            page = pdf[0]
            bitmap = page.render(scale=1)
            rendered.append(bitmap.to_pil().convert("RGB").copy())
            bitmap.close()
            page.close()
        finally:
            pdf.close()
    diff = ImageStat.Stat(ImageChops.difference(*rendered))
    return sum(diff.mean) / 3


@pytest.mark.parametrize("parms", ["absent", "transform-one"])
@pytest.mark.parametrize("first_fit", [True, False])
def test_icc_dct_without_color_transform_zero_still_fits(
    tmp_path: Path, first_fit: bool, parms: str
) -> None:
    """Positive control: the ColorTransform 0 guard must not refuse normal DCT."""
    base = tmp_path / "base.pdf"
    icc = tmp_path / "icc.pdf"
    source = tmp_path / "dct.pdf"
    output = tmp_path / "fitted.pdf"
    _gradient_shared_pdf(base)
    _make_icc_pdf(base, icc)
    writer = PdfWriter(clone_from=str(icc))
    img = writer.pages[0].images[0]
    ref = img.indirect_reference
    assert ref is not None
    jpeg = BytesIO()
    img.image.save(jpeg, "JPEG", quality=100, subsampling=0)
    obj = ref.get_object()
    obj[NameObject("/Filter")] = NameObject("/DCTDecode")
    if parms == "transform-one":
        obj[NameObject("/DecodeParms")] = DictionaryObject(
            {NameObject("/ColorTransform"): NumberObject(1)}
        )
    obj._data = jpeg.getvalue()
    with source.open("wb") as stream:
        writer.write(stream)
    before = _sha256(source)
    target = source.stat().st_size * 3 // 4
    fn = fit_image_heavy_pdf_first_fit if first_fit else fit_image_heavy_pdf
    result = fn(source, output, target_bytes=target, min_quality=70)
    assert result.status is ImageFitStatus.FITTED, result.reasons
    assert output.exists()
    assert _sha256(source) == before
    # Smooth-gradient JPEG loss stays near 1/255; a wrong DCT color transform
    # shifts the whole page by tens of levels.
    assert _render_mean_error(source, output) < 5


@pytest.mark.parametrize("first_fit", [True, False])
def test_image_fits_never_replace_existing_destination_created_mid_search(
    tmp_path: Path, first_fit: bool
) -> None:
    base = tmp_path / "base.pdf"
    source = tmp_path / "icc.pdf"
    output = tmp_path / "other-writers-file.pdf"
    generate_image_heavy(base, pages=1, image_size=200)
    _make_icc_pdf(base, source)
    before = _sha256(source)
    # This test must reach the actual publication step: Q100 exceeds target
    # while a lower-quality candidate fits. Otherwise no file is published.
    q100 = tmp_path / "probe-q100.pdf"
    q70 = tmp_path / "probe-q70.pdf"
    _build_candidate(source, q100, quality=100)
    _build_candidate(source, q70, quality=70)
    target = (q100.stat().st_size + q70.stat().st_size) // 2
    assert q70.stat().st_size < target < q100.stat().st_size
    assert source.stat().st_size > target
    sentinel = b"must remain untouched"
    fn = fit_image_heavy_pdf_first_fit if first_fit else fit_image_heavy_pdf

    def during_search(event) -> None:
        if not output.exists():
            output.write_bytes(sentinel)

    with pytest.raises(FileExistsError):
        fn(source, output, target_bytes=target, progress_callback=during_search)
    assert output.read_bytes() == sentinel
    assert _sha256(source) == before


@pytest.mark.parametrize("first_fit", [True, False])
def test_image_fits_refuse_modified_original_during_search(
    tmp_path: Path, first_fit: bool
) -> None:
    base = tmp_path / "base.pdf"
    source = tmp_path / "icc-unchanged-at-start.pdf"
    output = tmp_path / "not-published.pdf"
    generate_image_heavy(base, pages=1, image_size=200)
    # Synthetic metadata marker, not a signature or an actual private PDF.
    writer = PdfWriter(clone_from=str(base))
    writer.root_object[NameObject("/Dummy")] = DictionaryObject()
    with source.open("wb") as stream:
        writer.write(stream)
    assert b"/Dummy" in source.read_bytes()
    fn = fit_image_heavy_pdf_first_fit if first_fit else fit_image_heavy_pdf

    def during_search(event) -> None:
        contents = source.read_bytes()
        if b"/Dummy" in contents:
            source.write_bytes(contents.replace(b"/Dummy", b"/Perms", 1))

    with pytest.raises(SourceChangedError):
        fn(source, output, target_bytes=1000, progress_callback=during_search)
    assert not output.exists()


_RENAME = "pdf_size_fit.image_fit._rename_without_replacing"


def _publication_case(tmp_path: Path, first_fit: bool):
    """Return (folder holding only the source, source, output, bound fit call)."""
    base = tmp_path / "base.pdf"
    folder = tmp_path / "work"
    folder.mkdir()
    source = folder / "icc.pdf"
    output = folder / "output.pdf"
    generate_image_heavy(base, pages=1, image_size=300)
    _make_icc_pdf(base, source)
    fn = fit_image_heavy_pdf_first_fit if first_fit else fit_image_heavy_pdf
    return folder, source, output, lambda: fn(
        source, output, target_bytes=120_000, min_quality=70
    )


@pytest.mark.parametrize("first_fit", [True, False])
def test_image_fits_never_replace_file_created_just_before_naming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_fit: bool
) -> None:
    folder, source, output, fit = _publication_case(tmp_path, first_fit)
    sentinel = b"must remain untouched"

    def race(temporary: Path, destination: Path) -> None:
        # Everything is verified and complete before the output gets its name.
        assert len(PdfReader(str(temporary)).pages) == 1
        assert temporary.parent == destination.parent
        assert not destination.exists()
        destination.write_bytes(sentinel)
        _rename_without_replacing(temporary, destination)

    monkeypatch.setattr(_RENAME, race)
    with pytest.raises(FileExistsError):
        fit()
    assert output.read_bytes() == sentinel
    assert set(folder.iterdir()) == {source, output}


@pytest.mark.parametrize("failure", ["interrupt-check", "interrupt-naming", "source-change"])
@pytest.mark.parametrize("first_fit", [True, False])
def test_image_fits_leave_nothing_when_stopped_before_naming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_fit: bool, failure: str
) -> None:
    folder, source, output, fit = _publication_case(tmp_path, first_fit)
    real_check = FrozenSource.require_current
    triggered = False

    def check(self: FrozenSource) -> None:
        nonlocal triggered
        if failure != "interrupt-naming" and len(list(folder.iterdir())) > 1:
            triggered = True
            assert not output.exists()
            if failure == "interrupt-check":
                raise KeyboardInterrupt
            source.write_bytes(source.read_bytes() + b"\n% changed")
        real_check(self)

    def interrupt(temporary: Path, destination: Path) -> None:
        nonlocal triggered
        triggered = True
        raise KeyboardInterrupt

    monkeypatch.setattr(FrozenSource, "require_current", check)
    if failure == "interrupt-naming":
        monkeypatch.setattr(_RENAME, interrupt)
    expected = SourceChangedError if failure == "source-change" else KeyboardInterrupt
    with pytest.raises(expected):
        fit()
    assert triggered
    assert set(folder.iterdir()) == {source}


@pytest.mark.parametrize("replaced", [False, True])
@pytest.mark.parametrize("first_fit", [True, False])
def test_image_fits_never_delete_output_path_after_naming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_fit: bool, replaced: bool
) -> None:
    folder, source, output, fit = _publication_case(tmp_path, first_fit)
    sentinel = b"another writer's file"

    def name_then_interrupt(temporary: Path, destination: Path) -> None:
        _rename_without_replacing(temporary, destination)
        if replaced:
            other = tmp_path / "other.pdf"
            other.write_bytes(sentinel)
            other.replace(destination)
        raise KeyboardInterrupt

    monkeypatch.setattr(_RENAME, name_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        fit()
    if replaced:
        assert output.read_bytes() == sentinel
    else:
        assert output.stat().st_size <= 120_000
        assert len(PdfReader(str(output)).pages) == 1
    assert set(folder.iterdir()) == {source, output}


@pytest.mark.parametrize("first_fit", [True, False])
def test_image_fits_refuse_destination_without_safe_naming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_fit: bool
) -> None:
    folder, source, _, fit = _publication_case(tmp_path, first_fit)

    def unsupported(*args, **kwargs) -> None:
        raise OSError(errno.ENOTSUP, "not supported by this file system")

    monkeypatch.setattr(os, "rename" if os.name == "nt" else "link", unsupported)
    with pytest.raises(OSError, match="without risking an overwrite"):
        fit()
    assert set(folder.iterdir()) == {source}


def test_iccbased_mask_reference_remains_indirect(tmp_path: Path) -> None:
    base = tmp_path / "base.pdf"
    source = tmp_path / "icc.pdf"
    output = tmp_path / "fitted.pdf"
    _transparent_source(base)
    _make_icc_pdf(base, source)
    source_obj = PdfReader(str(source)).pages[0].images[0].indirect_reference.get_object()
    assert isinstance(source_obj.raw_get("/SMask"), IndirectObject)
    _build_candidate(source, output, quality=85, scale=1.0)
    output_obj = PdfReader(str(output)).pages[0].images[0].indirect_reference.get_object()
    assert isinstance(output_obj.raw_get("/SMask"), IndirectObject)
