"""A visible chapter and line label must agree with its unique source."""

import pytest

from novel_reader import citations

FIRST = "c0001-001"
SECOND = "c0002-001"
SOURCES = {
    FIRST: {"chapter_index": 1, "line_start": 86, "line_end": 96},
    SECOND: {"chapter_index": 2, "line_start": 97, "line_end": 101},
    "n0004": {"chapter_index": 4},
}


@pytest.mark.parametrize("answer", [
    "[c0001-001]（第999章，行1–2）",
    "[c0001-001]（ 第999章，行1–2 ）",
    "第2章（行97-99） [c0001-001]",
    "[c0001-001]（第1章，第99行）",
    "[c0001-001] 第2章。",
    "[c0001-001] （行99-100）",
    "[c0001-001] （第1章，行88～99）",
    "【c0001-001】(第2章, 行86-96)",
    "第1章，行86–97 [c0001-001]",
    "（第1章，行85–95，[c0001-001]）",
    "[c0001-001] 第 1 章 行 90—89",
    "[c0001-001]，第1章，第85至95行。",
    "（第3章，行86-96）[c0001-001]",
    "第3章 [c0001-001]",
    "[c0001-001]（第3章）",
    "【n0004】（第5章）",
    "引用正确 [c0001-001]。另一处标错 [c0001-001]（第1章，行1–2）。",
])
def test_wrong_external_location_is_rejected(answer):
    assert citations.parse(answer, SOURCES)[2]


@pytest.mark.parametrize("answer", [
    "[c0001-001]（第1章，行86–96）",
    "[c0001-001] 第2章还提到其他线索。",
    "[c0001-001]（第1章，第91行）",
    "第1章（行86-95） [c0001-001]",
    "[c0001-001]（第1章，行86–96、97–101）",
    "（c0001-001）、（c0002-001）（第1章，行86–96）",
    "[c0001-001]。第2章 [c0002-001]",
    "[c0001-001] 第1章，行86–96， [c0002-001] 第2章，行97–100",
    "【c0001-001】(第1章, 行87-91)",
    "（第1章，行86–95，[c0001-001]）",
    "第1章 [c0001-001] 第2章 [c0002-001]",
    "第4章、第5章均有提及。第1章，行88–90 [c0001-001]",
    "对第9章和第10章的回忆见第1章 [c0001-001]。",
    "女主提到第9章 [c0001-001]。",
    "这两处信息分别见第1章、第2章 [c0001-001][c0002-001]。",
    "第1章，行86–96、行97–101 [c0001-001]、[c0002-001]",
    "[c0001-001][c0002-001]（第1章，行86–96）",
    "【c0001-001、c0002-001】（第2章，行97–101）",
    "[c0001-001]（第1章，行86–96） [c0002-001]（第2章，行97–100）",
    "第1章，行86–96，[c0001-001]。第2章，行97–101，[c0002-001]。",
    "第1章，行86–96、行97–100 [c0002-001]。",
    "第1章，行86–96。另见 [c0002-001]。",
    "【n0004】（第4章）",
])
def test_valid_or_ambiguous_locations_are_not_misattributed(answer):
    canonical, refs, invalid = citations.parse(answer, SOURCES)
    assert refs and refs <= SOURCES.keys() and not invalid
    assert citations.parse(canonical, SOURCES) == (canonical, refs, invalid)


def test_correct_id_does_not_rescue_a_wrong_line_label():
    from test_reading_score import metric

    case = {
        "question": "谁到过县城？",
        "targets": [1],
        "relation": "人物与去向",
        "skill": "事实",
        "alternatives": "接受简称",
        "trap": "不能弄错人物",
        "evidence": [{"chapter": 1, "fact": "林舟去过县城", "quotes": ["林舟去过县城。"]}],
    }
    packet = {
        "question": case["question"],
        "reading_limit": {"chapter": 1, "chunk": 1},
        "evidence": [dict(SOURCES[FIRST], chunk_id=FIRST, snippet="林舟去过县城。")],
    }
    for chapter, lines, valid in ((1, "86–96", True), (1, "1–2", False), (999, "86–96", False)):
        packet["answer"] = f"林舟到过县城。[{FIRST}]（第{chapter}章，行{lines}）"
        verdict = metric.adjudicate(case, packet, [[True] * 5] * 2)
        assert verdict["eligible"] == verdict["stable"] == valid
        assert verdict["invalid"] == ([] if valid else [FIRST])
        _, review = metric.review_input(case, packet)
        assert bool(review["引据"]) == valid


def test_hybrid_packet_distinguishes_full_notes_and_partial_source():
    from test_reading_score import metric

    case = {
        "question": "两人分别做了什么？",
        "targets": [1, 2],
        "relation": "两件事的先后",
        "skill": "比较",
        "alternatives": "允许同义词",
        "trap": "不能对调",
        "evidence": [
            {"chapter": 1, "fact": "阿平收信", "quotes": ["阿平收到了信。"]},
            {"chapter": 2, "fact": "小王回信", "quotes": ["小王写了回信。"]},
        ],
    }
    packet = {
        "memory_first": True,
        "question": case["question"],
        "reading_limit": {"chapter": 2, "chunk": 1, "summary_end": 1},
        "note_sources": [{"chapter_index": 1, "note_id": "n0001", "snippet": "阿平收信。"}],
        "evidence": [{"chapter_index": 2, "chunk_id": SECOND, "snippet": "小王写了回信。"}],
        "answer": "阿平收信后小王回了信。【n0001、c0002-001】",
    }
    assert metric.adjudicate(case, packet, [[True] * 5] * 2)["eligible"]
    _, review = metric.review_input(case, packet)
    assert [r["材料"] for r in review["引据"]] == ["阿平收信。", "小王写了回信。"]
    with pytest.raises(ValueError):
        citations.source_map(dict(packet, notes_only=True))
    with pytest.raises(ValueError):
        citations.source_map(packet, limit=1)
    with pytest.raises(ValueError):
        citations.source_map(
            dict(packet, note_sources=[{"note_id": "n0002", "chapter_index": 2, "snippet": "后文"}])
        )
    with pytest.raises(ValueError):
        citations.source_map(
            dict(packet, evidence=[{"chunk_id": "c0002-002", "chapter_index": 2, "snippet": "后文"}])
        )


def test_ranges_must_fall_inside_a_visible_excerpt():
    ranges = [{"line_start": 86, "line_end": 87}, {"line_start": 93, "line_end": 96}]
    sources = {FIRST: dict(SOURCES[FIRST], spans=ranges)}
    for lo, hi, valid in [(86, 87, True), (93, 95, True), (90, 91, False), (87, 93, False)]:
        for answer in (f"【{FIRST}，第1章，行{lo}–{hi}】", f"[{FIRST}]（行{lo}–{hi}）"):
            _, ids, bad = citations.parse(answer, sources)
            assert bool(ids) == valid and bool(bad) != valid
