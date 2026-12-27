"""A visible chapter and line label must agree with its unique source."""

import pytest

from novel_reader import citations

FIRST = "c0001-001"
SECOND = "c0002-001"
SOURCES = {
    FIRST: dict(chapter_index=1, line_start=86, line_end=96),
    SECOND: dict(chapter_index=2, line_start=97, line_end=101),
    "n0004": dict(chapter_index=4),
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

    case = dict(question="谁到过县城？", targets=[1], relation="人物与去向", skill="事实",
                alternatives="接受简称", trap="不能弄错人物",
                evidence=[dict(chapter=1, fact="林舟去过县城", quotes=["林舟去过县城。"])])
    packet = dict(question=case["question"], reading_limit={"chapter": 1, "chunk": 1},
                  evidence=[dict(SOURCES[FIRST], chunk_id=FIRST, snippet="林舟去过县城。")])
    for chapter, lines, valid in ((1, "86–96", True), (1, "1–2", False), (999, "86–96", False)):
        packet["answer"] = f"林舟到过县城。[{FIRST}]（第{chapter}章，行{lines}）"
        verdict = metric.adjudicate(case, packet, [[True] * 5] * 2)
        assert verdict["eligible"] == verdict["stable"] == valid
        assert verdict["invalid"] == ([] if valid else [FIRST])
        _, review = metric.review_input(case, packet)
        assert bool(review["引据"]) == valid
