"""DeviceRGB DCT replacement must not ignore the PDF color transform."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, NumberObject

from pdf_size_fit.image_first_fit import fit_image_heavy_pdf_first_fit
from pdf_size_fit.image_fit import ImageFitStatus, fit_image_heavy_pdf
from tools.generate_fixtures import generate_image_heavy


@pytest.mark.parametrize("transform", ["direct-zero", "indirect-zero", "absent", "one"])
@pytest.mark.parametrize("first_fit", [True, False])
def test_device_rgb_dct_transform(tmp_path: Path, transform: str, first_fit: bool) -> None:
    base, source, output = (tmp_path / name for name in ("base.pdf", "source.pdf", "output.pdf"))
    generate_image_heavy(base, pages=2, image_size=200)
    writer = PdfWriter(clone_from=str(base))
    image = writer.pages[0].images[0]
    ref = image.indirect_reference
    assert ref is not None
    assert writer.pages[1].images[0].indirect_reference == ref
    obj = ref.get_object()
    assert obj["/ColorSpace"] == "/DeviceRGB"
    jpeg = BytesIO()
    image.image.save(jpeg, "JPEG", quality=100, subsampling=0)
    assert b"Adobe" not in jpeg.getvalue()
    obj[NameObject("/Filter")] = NameObject("/DCTDecode")
    if transform != "absent":
        value = NumberObject(1 if transform == "one" else 0)
        if transform == "indirect-zero":
            value = writer._add_object(value)
        obj[NameObject("/DecodeParms")] = DictionaryObject(
            {NameObject("/ColorTransform"): value}
        )
    obj._data = jpeg.getvalue()
    with source.open("wb") as stream:
        writer.write(stream)

    original = sha256(source.read_bytes()).hexdigest()
    fit = fit_image_heavy_pdf_first_fit if first_fit else fit_image_heavy_pdf
    result = fit(source, output, target_bytes=source.stat().st_size * 3 // 4, min_quality=70)
    if transform.endswith("zero"):
        assert result.status is ImageFitStatus.UNSUPPORTED_IMAGE, result.reasons
        assert any("ColorTransform 0" in reason for reason in result.reasons)
        assert not output.exists()
    else:
        assert result.status is ImageFitStatus.FITTED, result.reasons
        assert output.is_file()
    assert sha256(source.read_bytes()).hexdigest() == original
