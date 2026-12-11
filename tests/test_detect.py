"""Tests for opt-in content detection (تشخیص فراداده از متن فایل)."""
import zlib

from darspack.core.detect import confidence_band, detect, sample_text


def _pdf(tmp_path, *lines: str):
    """A minimal PDF-shaped file: one Flate stream with (text) Tj lines.

    The scanner reads operators, not the page tree, so this is enough
    to exercise the real path without shipping a binary fixture.
    """
    body = b"BT " + b" ".join(
        b"(" + line.encode("utf-8") + b") Tj" for line in lines) + b" ET"
    data = (b"%PDF-1.4\nstream\n" + zlib.compress(body)
            + b"\nendstream\n%%EOF")
    path = tmp_path / "sample.pdf"
    path.write_bytes(data)
    return path


# --- sampling --------------------------------------------------------------

def test_sample_text_reads_plain_text(tmp_path):
    p = tmp_path / "note.txt"
    p.write_text("جزوه ریاضی فصل ۳", encoding="utf-8")
    assert "ریاضی" in sample_text(p)


def test_sample_text_reads_pdf_stream(tmp_path):
    assert "ریاضی" in sample_text(_pdf(tmp_path, "جزوه ریاضی نهم"))


def test_sample_text_ignores_unsupported_and_missing_files(tmp_path):
    png = tmp_path / "scan.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 100)
    assert sample_text(png) == ""
    assert sample_text(tmp_path / "gone.pdf") == ""


# --- scoring ---------------------------------------------------------------

def test_detects_subject_chapter_and_kind_from_text():
    out = detect("جزوه ریاضی نهم فصل ۳ تمرین‌های پایان فصل", "IMG_0042")
    assert out["subject"] == "ریاضی"
    assert out["chapter"] == 3
    assert out["kind"] == "جزوه"
    assert out["source"] == "content"
    assert out["confidence"] >= 0.75


def test_title_zone_raises_confidence():
    """A subject on the first line is stronger than one buried later."""
    title = detect("ریاضی نهم — فصل ۳", "x")
    buried = detect("ا" * 320 + " ریاضی", "x")
    assert (title["field_confidence"]["subject"]
            > buried["field_confidence"]["subject"])
    assert confidence_band(title["confidence"]) == "high"
    assert confidence_band(buried["confidence"]) == "medium"


def test_filename_alone_never_invents_a_subject():
    """0.35 is below the floor: the dialog keeps its own suggestion."""
    out = detect("", "جزوه ریاضی فصل ۲")
    assert out["subject"] is None
    assert out["chapter"] == 2
    assert out["kind"] == "جزوه"
    assert out["source"] == "filename"


def test_two_equally_strong_subjects_are_reported_ambiguous():
    out = detect("ریاضی فیزیک آزمایشگاه علوم", "x",
                 subjects=["ریاضی", "فیزیک"])
    assert out["subject"] is None
    assert out["ambiguous"] == ["subject"]


def test_custom_subject_list_is_the_whole_vocabulary():
    out = detect("ریاضی فصل یک", "x", subjects=["فیزیک"])
    assert out["subject"] is None


def test_short_form_alias_maps_to_the_canonical_subject():
    out = detect("آزمون علوم تجربی پایه نهم", "x")
    assert out["subject"] == "علوم تجربی"


def test_subject_never_matches_inside_a_longer_word():
    out = detect("هنرمند خوب نقاشی می‌کشد", "x")
    assert out["subject"] is None


def test_word_number_lesson_and_filename_chapter():
    out = detect("درس دو ریاضی", "جزوه فصل ۵")
    assert out["lesson"] == 2
    assert out["chapter"] == 5


def test_text_wins_over_a_conflicting_filename():
    out = detect("جزوه ریاضی فصل ۳", "جزوه ریاضی فصل ۵")
    assert out["chapter"] == 3


def test_unreadable_sample_falls_back_to_the_filename():
    out = detect("۱۲۳۴۵", "کاربرگ ریاضی فصل ۴")
    assert out["subject"] is None          # no text evidence, name is weak
    assert out["chapter"] == 4
    assert out["kind"] == "کاربرگ"
    assert out["source"] == "filename"


def test_empty_everything_reports_none():
    out = detect("", "IMG_20260101_1234")
    assert out["source"] == "none"
    assert out["confidence"] == 0.0
    assert out["ambiguous"] == []


def test_confidence_bands():
    assert confidence_band(0.80) == "high"
    assert confidence_band(0.60) == "medium"
    assert confidence_band(0.45) == "low"
    assert confidence_band(0.10) == "none"


def test_content_numbers_share_the_filename_parser():
    # «فصل دوازده» was read as 2 in content; one shared parser now
    from darspack.core.detect import _field_number, _CHAPTER_RE
    from darspack.core.normalize import match_key
    assert _field_number(match_key('مرور فصل دوازده'), 'فصل', _CHAPTER_RE) == 12
    assert _field_number(match_key('فصل 123'), 'فصل', _CHAPTER_RE) is None
    assert _field_number(match_key('فصلنامه 3'), 'فصل', _CHAPTER_RE) is None



def test_chapter_majority_beats_table_of_contents():
    from darspack.core.detect import detect
    toc = 'فهرست فصل 1 فصل 2 فصل 3 فصل 4 ریاضی '
    body = 'در فصل 3 ریاضی و تمرین فصل 3 و جمع بندی فصل 3'
    assert detect(toc + body, 'x')['chapter'] == 3
    # tie -> the filename's number wins when it is among the tied ones
    assert detect('ریاضی فصل 4 و فصل 5 مرور', 'ریاضی فصل 5')['chapter'] == 5
    # each named once, no hint -> earliest, as before
    assert detect('ریاضی فصل 4 و فصل 5 مرور', 'x')['chapter'] == 4


def _make_docx(path, title, body):
    import zipfile
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('docProps/core.xml', '<cp:coreProperties><dc:title>' + title + '</dc:title></cp:coreProperties>')
        zf.writestr('word/document.xml', '<w:document><w:body><w:p><w:r><w:t>' + body + '</w:t></w:r></w:p></w:body></w:document>')


def test_sample_text_reads_docx_title_and_body(tmp_path):
    from darspack.core.detect import detect, sample_text
    p = tmp_path / 'IMG_0001.docx'
    _make_docx(p, 'جزوه ریاضی', 'مرور فصل 3 و تمرین فصل 3')
    text = sample_text(p)
    assert text.startswith('جزوه ریاضی') and 'فصل 3' in text
    out = detect(text, 'IMG_0001')
    assert out['subject'] == 'ریاضی' and out['chapter'] == 3


def test_sample_text_broken_office_file_is_empty(tmp_path):
    from darspack.core.detect import sample_text
    p = tmp_path / 'bad.docx'
    p.write_bytes(b'PK\x03\x04 not really a zip')
    assert sample_text(p) == ''
    q = tmp_path / 'empty.pptx'
    import zipfile
    with zipfile.ZipFile(q, 'w') as zf:
        zf.writestr('other.xml', '<x/>')
    assert sample_text(q) == ''


def test_pdf_title_literal_and_utf16_hex():
    from darspack.core.pdftext import pdf_title
    assert pdf_title(b'<< /Title (Math Notes \\(ch 3\\)) >>') == 'Math Notes (ch 3)'
    hexed = ('FEFF' + 'جزوه ریاضی'.encode('utf-16-be').hex()).encode()
    assert pdf_title(b'<< /Title <' + hexed + b'> >>') == 'جزوه ریاضی'
    assert pdf_title(b'%PDF-1.4 no info') == ''


def test_sample_text_puts_pdf_title_first(tmp_path):
    from darspack.core.detect import sample_text
    hexed = ('FEFF' + 'جزوه ریاضی فصل 3'.encode('utf-16-be').hex()).encode()
    p = tmp_path / 'IMG_1.pdf'
    p.write_bytes(b'%PDF-1.4\n1 0 obj << /Title <' + hexed + b'> >> endobj\n')
    assert sample_text(p).startswith('جزوه ریاضی فصل 3')


def test_new_science_subjects_and_aliases_detected_from_content():
    assert detect('این جزوه شیمی فصل اول است و درباره اتم توضیح میدهد', 'x')['subject'] == 'شیمی'
    assert detect('این جزوه زیست فصل دو است و درباره سلول توضیح میدهد', 'x')['subject'] == 'زیست‌شناسی'
    assert detect('این جزوه درباره سبک زندگی سالم و رفتار خوب است', 'x')['subject'] == 'تفکر و سبک زندگی'
    assert detect('این جزوه کارگاه است و درباره ابزار توضیح میدهد', 'x')['subject'] is None

