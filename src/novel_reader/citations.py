"""Citation grammar shared by generation, validation and offline assessment."""

from __future__ import annotations

import re

TAG = r"(?:c[0-9]{4,}-[0-9]{3,}|n[0-9]{4,})"
_LOCATOR = (r"(?:chunk_id\s+)?(c[0-9]{4,}-[0-9]{3,})\s*[,，]\s*第\s*([0-9]+)\s*章"
            r"\s*[,，]\s*行\s*([0-9]+)\s*[-–—至]\s*([0-9]+)")
_BODY = rf"\s*(?:{TAG}(?:[、,，;；\s]+{TAG})*|{_LOCATOR})\s*"
GROUP = re.compile(rf"\[{_BODY}\]|【{_BODY}】|［{_BODY}］|（{_BODY}）|\({_BODY}\)")
_LOOSE = re.compile(r"(?<![a-z0-9_])[cn]\d{3,}(?:[-－]\d*)?|(?<=[\[【［（(])[cn]\d+", re.IGNORECASE)

_PLACE = (r"(?P<open>[(（【\[]?)(?=第[0-9]|行[0-9])(?:第(?P<chapter>[0-9]+)章)?"
          r"(?:[,，:：|]?[(（]?(?P<lead>行|第)?(?P<lo>[0-9]+)(?:[-–—至～~](?P<hi>[0-9]+))?(?P<trail>行)?)?"
          r"(?P<close>[)）】\]]?)")
_PREFIX = re.compile(_PLACE + r"[,，:：|]?\Z")
_SUFFIX = re.compile(r"\A[,，:：|]?" + _PLACE)
_ID_END = re.compile(r"[cn][0-9]+(?:-[0-9]+)?[\]】］)）]\Z")
_ID_START = re.compile(r"[\[【［(（][cn][0-9]")
_CN_NUMBER = "零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟萬億"


def whole_number(text, start, end):
    """An exact substring still cannot start or end halfway through an amount."""
    for edge in (start, end):
        if not 0 < edge < len(text):
            continue
        left, right = text[edge - 1], text[edge]
        if right.isdecimal() or right in _CN_NUMBER:
            if left.isdecimal() or left in _CN_NUMBER or left in "+＋-−－":
                return False
            if left in ",.，．" and edge > 1 and text[edge - 2].isdecimal() and right.isdecimal():
                return False
        if left.isdecimal() and right in ",.，．" and text[edge + 1:edge + 2].isdecimal():
            return False
    return True


def contains_quote(text, quote):
    if not isinstance(quote, str) or not quote.strip():
        return False
    start = text.find(quote)
    while start != -1:
        if whole_number(text, start, start + len(quote)):
            return True
        start = text.find(quote, start + 1)
    return False


def _adjacent(group):
    """Pair only a local locator with a single ID. Prose chapter mentions are not locators."""
    before = re.sub(r"[ \t]", "", group.string[max(0, group.start() - 100):group.start()])
    after = re.sub(r"[ \t]", "", group.string[group.end():group.end() + 100])
    for prefix, place in ((True, _PREFIX.search(before)), (False, _SUFFIX.match(after))):
        if not place:
            continue
        left = (before[:place.start()] if prefix else before).rstrip(",，、")
        right = (after if prefix else after[place.end():]).lstrip(",，、")
        # Adjacent source lists or multiple ranges have no unique pairing.
        if _ID_END.search(left) or _ID_START.match(right) or re.match(r"(?:行|第)?[0-9]+[-–—至～~]", right):
            continue
        if place["lo"]:
            if place["lead"] != "行" and not place["trail"]:
                continue
        elif not place["chapter"]:
            continue
        elif not (place["open"] and place["close"]):
            # Bare chapter labels must be isolated from surrounding prose.
            if prefix and left and left[-1] not in "\n。？！；:：":
                continue
            if not prefix and right and right[0] not in "\n。？！；":
                continue
        yield place["chapter"], place["lo"], place["hi"] or place["lo"]


def _valid_location(cid, ch, lo, hi, sources):
    if ch is not None and int(ch) != int(cid[1:].split("-")[0]):
        return False
    if lo is None:
        return True
    lo, hi = int(lo), int(hi)
    if sources is None:
        return 0 < lo <= hi
    row = sources.get(cid, {})
    if not 0 < row.get("line_start", 0) <= lo <= hi <= row.get("line_end", 0):
        return False
    # A reread can show two distant excerpts from a single chunk. The lines
    # elided in between are not evidence, even inside the chunk's outer range.
    return "spans" not in row or any(s["line_start"] <= lo <= hi <= s["line_end"] for s in row["spans"])


def parse(text, sources=None):
    """Canonicalise only complete groups. Reject broken or bare IDs even beside a good one."""
    refs = set()
    errors = set()

    def replace(match):
        location = re.fullmatch(_LOCATOR, match[0][1:-1].strip())
        if location:
            cid, ch, lo, hi = location.groups()
            if not _valid_location(cid, ch, lo, hi, sources):
                errors.add(cid)
                return match[0]
            refs.add(cid)
            return f"[{cid}]（第{ch}章，行{lo}–{hi}）"
        ids = re.findall(TAG, match[0])
        if len(ids) == 1 and any(not _valid_location(ids[0], *place, sources) for place in _adjacent(match)):
            errors.add(ids[0])
            return match[0]
        refs.update(ids)
        return " ".join(f"[{cid}]" for cid in ids)

    canonical = GROUP.sub(replace, text)
    malformed = sorted(errors | set(_LOOSE.findall(GROUP.sub(" ", text))))
    return canonical, refs, malformed


def source_map(packet, limit=None):
    """Check both the test boundary and the packet's own (possibly narrower) reading position."""
    notes = bool(packet.get("notes_only"))
    trace = packet.get("investigation") or {}
    if notes and (packet.get("evidence") or trace or packet.get("semantic_used")):
        raise ValueError("仅凭笔记的答卷混入了原文或检索")
    end = packet.get("reading_limit") or {}
    caps = [v for v in (limit, end.get("chapter"), end.get("summary_end") if notes else None) if v is not None]
    if any(type(v) is not int or v < 0 for v in caps):
        raise ValueError("阅读范围不合法")
    source = {}
    if packet.get("memory_first") and not notes:
        # A partially read chapter may supply chunks but never its end-of-chapter note.
        source.update(
            source_map(
                {"notes_only": True, "reading_limit": end, "note_sources": packet["note_sources"]}, limit
            )
        )
    for row in packet["note_sources" if notes else "evidence"]:
        cid = row["note_id" if notes else "chunk_id"]
        chapter = row["chapter_index"]
        match = re.fullmatch(r"n([0-9]{4,})" if notes else r"c([0-9]{4,})-([0-9]{3,})", cid)
        if not match or type(chapter) is not int or chapter < 1 or int(match[1]) != chapter or cid in source:
            raise ValueError("来源编号重复或与章节不符")
        if not row.get("snippet", "").strip() or (caps and chapter > min(caps)):
            raise ValueError("来源为空或在截止范围以外")
        if not notes:
            index = int(match[2])
            if index < 1 or index != row.get("chunk_index", index):
                raise ValueError("原文块编号与位置不符")
            if chapter == end.get("chapter") and end.get("chunk") is not None and index > end["chunk"]:
                raise ValueError("原文块超出阅读位置")
        source[cid] = row
    for part in trace.get("parts", []):
        for proof in part["proof"]:
            row = source.get(proof["id"])
            quote = proof.get("quote")
            if not row or proof["chapter"] != row["chapter_index"] or not contains_quote(row["snippet"], quote):
                raise ValueError("核对引文与来源不符")
    return source
