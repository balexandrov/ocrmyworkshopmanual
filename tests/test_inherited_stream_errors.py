"""ocrmypdf calls its output invalid over an image it never touched: that is not our damage.

Measured on a 413-page 1993 service highlights scan: its two covers are JPEG 2000 that Pillow's
OpenJPEG rejects ("broken data stream when reading image file") while MuPDF and Ghostscript draw
them whole. They pass through --force-ocr byte for byte, ocrmypdf's output check exits 4, and the
file was FAILED, original kept, unsearchable. Only a stream byte-identical to a source stream that
fails the same check is excused; anything we changed still fails.
"""
import shutil

import pikepdf

import _util as U

owm = U.owm


def _with_bad_jpx(path, payload=b'\x00\x00\x00\x0cjP  \r\n\x87\n' + b'\x5a' * 4000):
    """A scan whose page also carries an image XObject labelled JPXDecode that no decoder reads."""
    U.make_scan_pdf(path, npages=1, dpi=100)
    with pikepdf.open(str(path), allow_overwriting_input=True) as pdf:
        img = pikepdf.Stream(pdf, payload)
        img.Type, img.Subtype = pikepdf.Name.XObject, pikepdf.Name.Image
        img.Width, img.Height, img.BitsPerComponent = 64, 64, 8
        img.ColorSpace, img.Filter = pikepdf.Name.DeviceRGB, pikepdf.Name.JPXDecode
        res = pdf.pages[0].obj.Resources
        res.XObject.Cover = pdf.make_indirect(img)
        pdf.save()
    return path


def test_a_passed_through_stream_is_inherited(tmp_path):
    src = _with_bad_jpx(tmp_path / 'src.pdf')
    out = tmp_path / 'out.pdf'
    shutil.copyfile(src, out)                       # what --force-ocr does to that image: nothing
    got = owm._inherited_stream_errors(src, out)
    assert got and len(got) == 1, got


def test_a_stream_we_changed_is_not_excused(tmp_path):
    src = _with_bad_jpx(tmp_path / 'src.pdf')
    out = _with_bad_jpx(tmp_path / 'out.pdf', payload=b'\x00\x00\x00\x0cjP  \r\n\x87\n' + b'\x33' * 4000)
    assert owm._inherited_stream_errors(src, out) is None


def test_an_output_without_problems_has_nothing_inherited(tmp_path):
    src = _with_bad_jpx(tmp_path / 'src.pdf')
    out = U.make_scan_pdf(tmp_path / 'out.pdf', npages=1, dpi=100)
    assert owm._inherited_stream_errors(src, out) is None


def test_a_final_exit_code_is_not_retried():
    calls = []

    class R:
        returncode = 4

    def fn():
        calls.append(1)
        return R()
    r, tries = owm._run_retry(fn, final=(4,), backoff=0)
    assert (r.returncode, tries, len(calls)) == (4, 1, 1)
    calls.clear()
    owm._run_retry(fn, backoff=0)
    assert len(calls) == 3, 'other non-zero codes are still retried as crashes'
