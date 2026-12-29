"""The editable subset of MKVToolNix chapter XML. Never flatten an unknown tree."""

import re
from xml.etree import ElementTree as ET

from mediacraft.chapters.model import Chapter, new_uid, parse_time, timestamp


def _root(data: bytes, name: str) -> ET.Element:
    text = data.decode("utf-8-sig")
    # mkvextract emits a commented-out DOCTYPE. Reject actual declarations
    # before parsing, including internal subsets and external entities.
    if "\0" in text or "<!" in re.sub(r"<!--.*?-->", "", text, flags=re.S):
        raise ValueError("非対応のXML宣言があります。")
    root = ET.fromstring(text)
    if root.tag != name:
        raise ValueError("XMLの種類が一致しません。")
    return root


def check_tags(data: bytes):
    if not data:
        return
    for node in _root(data, "Tags").iter():
        if "chapter" in node.tag.lower() or "edition" in node.tag.lower():
            raise ValueError("チャプターまたはEditionを参照するタグがあります。")


def _check(node, leaves: set[str], group: str = ""):
    if node.attrib or (node.text or "").strip():
        raise ValueError("非対応のチャプター情報があります。")
    seen = set()
    for child in node:
        if (child.tail or "").strip():
            raise ValueError("不明なXMLデータがあります。")
        if child.tag == group:
            continue
        if child.tag not in leaves or child.tag in seen or len(child) or child.attrib:
            raise ValueError(f"非対応の構造または複数の項目があります（{child.tag}）。")
        seen.add(child.tag)


def _uid(node, tag):
    value = int(node.findtext(tag, "0"))
    if not 0 < value < 2**64:
        raise ValueError(f"{tag}がないか不正です。")
    return value


def _edition(data: bytes):
    root = _root(data, "Chapters")
    _check(root, set(), "EditionEntry")
    if len(root) != 1:
        raise ValueError("単一のEditionだけを編集できます。")
    edition = root[0]
    _check(edition, {"EditionUID", "EditionFlagHidden", "EditionFlagDefault",
                     "EditionFlagOrdered"}, "ChapterAtom")
    _uid(edition, "EditionUID")
    if (edition.findtext("EditionFlagOrdered", "0") != "0"
            or edition.findtext("EditionFlagHidden", "0") != "0"
            or edition.findtext("EditionFlagDefault", "0") not in {"0", "1"}):
        raise ValueError("特殊なEdition設定があります。")
    return root, edition


def parse(data: bytes) -> tuple[Chapter, ...]:
    if not data:
        return ()
    _, edition = _edition(data)
    items = []
    for atom in edition.findall("ChapterAtom"):
        _check(atom, {"ChapterUID", "ChapterTimeStart", "ChapterFlagHidden",
                      "ChapterFlagEnabled"}, "ChapterDisplay")
        if (atom.findtext("ChapterFlagHidden", "0") != "0"
                or atom.findtext("ChapterFlagEnabled", "1") != "1"):
            raise ValueError("非表示または無効なチャプターがあります。")
        displays = atom.findall("ChapterDisplay")
        if len(displays) > 1:
            raise ValueError("複数のチャプター名があります。")
        title = ""
        if displays:
            _check(displays[0], {"ChapterString", "ChapterLanguage", "ChapLanguageIETF"})
            title = displays[0].findtext("ChapterString", "")
        items.append(Chapter(_uid(atom, "ChapterUID"),
                             parse_time(atom.findtext("ChapterTimeStart", ""), xml=True), title))
    if not items:
        raise ValueError("空のEditionは編集できません。")
    return tuple(items)


def serialize(original: bytes, items: tuple[Chapter, ...]) -> bytes:
    if not items:
        return b""
    atoms = {}
    previous = {}
    if original:
        previous = {c.uid: c for c in parse(original)}
        root, edition = _edition(original)
        for atom in edition.findall("ChapterAtom"):
            atoms[_uid(atom, "ChapterUID")] = atom
            edition.remove(atom)
    else:
        root = ET.Element("Chapters")
        edition = ET.SubElement(root, "EditionEntry")
        ET.SubElement(edition, "EditionUID").text = str(new_uid({i.uid for i in items}))
    for item in items:
        atom = atoms.get(item.uid)
        if atom is not None and previous[item.uid] == item:
            edition.append(atom)
            continue
        if atom is None:
            atom = ET.Element("ChapterAtom")
            ET.SubElement(atom, "ChapterUID").text = str(item.uid)
            ET.SubElement(atom, "ChapterTimeStart")
        atom.find("ChapterTimeStart").text = timestamp(item.start_ns, 9)
        display = atom.find("ChapterDisplay")
        if display is None and item.title:
            display = ET.SubElement(atom, "ChapterDisplay")
            ET.SubElement(display, "ChapterString")
            ET.SubElement(display, "ChapterLanguage").text = "jpn"
            ET.SubElement(display, "ChapLanguageIETF").text = "ja"
        if display is not None:
            title = display.find("ChapterString")
            if title is None:
                title = ET.SubElement(display, "ChapterString")
            title.text = item.title
        edition.append(atom)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def verify(expected: bytes, actual: bytes):
    if parse(expected) != parse(actual):
        raise ValueError("保存後のチャプターが一致しません。")
    if not expected:
        return
    _, before = _edition(expected)
    _, after = _edition(actual)
    for key, default in (("EditionUID", ""), ("EditionFlagDefault", "0")):
        if before.findtext(key, default) != after.findtext(key, default):
            raise ValueError("Edition情報が一致しません。")
    for a, b in zip(before.findall("ChapterAtom"), after.findall("ChapterAtom"), strict=True):
        for key in ("ChapterLanguage", "ChapLanguageIETF"):
            language = a.findtext("ChapterDisplay/" + key)
            if language and language != b.findtext("ChapterDisplay/" + key):
                raise ValueError("チャプターの言語が一致しません。")
