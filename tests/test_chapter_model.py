from dataclasses import replace

import pytest

from mediacraft.chapters import xml_format
from mediacraft.chapters.model import Chapter, ChapterModel, SECOND, parse_time, timestamp


def test_model_sort_rename_duplicate_and_precise_time():
    old = Chapter(9, 2_123_456_789, "Chapter 02")
    model = ChapterModel((old,))
    assert model.put(0, 3 * SECOND) == 0
    assert model.items[0].title == "Chapter 03"
    assert model.put(2_123_000_000, 3 * SECOND) == 1
    assert len(model.items) == 2
    model.put(old.start_ns, 3 * SECOND, row=1, title=" 日本語 & <A> ")
    assert model.items[1].uid == 9 and model.items[1].start_ns == old.start_ns
    assert model.dirty and model.saved == (old,)
    with pytest.raises(ValueError):
        model.put(0, 3 * SECOND, row=1)
    for ns in (-1, SECOND * 3):
        with pytest.raises(ValueError):
            model.put(ns, 3 * SECOND)
    assert timestamp(parse_time("124:23:45.678")) == "124:23:45.678"


@pytest.mark.parametrize("invalid", ["12:00:00", "12:60:00.000", "01:59:60.000", "-1:00:00.000"])
def test_invalid_time(invalid):
    with pytest.raises(ValueError):
        parse_time(invalid)


ITEM = Chapter(20, 2_123_456_789, "序 & <起>")
XML = xml_format.serialize(b"", (ITEM,))


def test_xml_precision_escaping_and_tag_safety():
    renamed = replace(ITEM, title=" 新しい名前 & <次> ")
    edited = xml_format.serialize(XML, (renamed,))
    assert xml_format.parse(edited) == (renamed,)
    assert b"<ChapterLanguage>jpn" in edited
    assert XML.split(b"<ChapterAtom>")[0] == edited.split(b"<ChapterAtom>")[0]
    with pytest.raises(ValueError):
        xml_format.verify(XML, edited)
    for tag in ("ChapterUID", "EditionUID"):
        with pytest.raises(ValueError):
            xml_format.check_tags(f"<Tags><Tag><Targets><{tag}/></Targets></Tag></Tags>".encode())
    with pytest.raises(ValueError):
        xml_format.check_tags(b'<!DOCTYPE Tags [<!ENTITY x SYSTEM "file:///none">]><Tags>&x;</Tags>')


@pytest.mark.parametrize("bad", [
    b"<ChapterAtom/>", b"<ChapterTimeEnd/>", b"<ChapterTrack/>", b"<Unknown/>",
    b"<ChapterSegmentUID/>", b"<ChapterDisplay/>", b"<ChapterFlagHidden>1</ChapterFlagHidden>",
    b"<ChapterFlagEnabled>0</ChapterFlagEnabled>",
])
def test_reject_complex_chapters(bad):
    with pytest.raises(ValueError):
        xml_format.parse(XML.replace(b"</ChapterAtom>", bad + b"</ChapterAtom>"))


def test_reject_editions():
    with pytest.raises(ValueError):
        xml_format.parse(XML.replace(b"</Chapters>", b"<EditionEntry/></Chapters>"))
    with pytest.raises(ValueError):
        xml_format.parse(XML.replace(b"<ChapterAtom>", b"<EditionFlagOrdered>1</EditionFlagOrdered><ChapterAtom>"))
