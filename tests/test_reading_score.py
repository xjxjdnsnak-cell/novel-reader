"""Score retrieval independently of fluent prose or stochastic judges."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "score_reading", Path(__file__).resolve().parents[1] / "tools/score_reading.py"
)
metric = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metric)

CASE = dict(
    question="两份约定的信物和期限有何变化？",
    targets=[1, 30],
    word1="木牌",
    word2="15日",
    quote1="先前把木牌送给她。",
    quote2="改为15日内交付。",
)


def test_audit_detects_leaks_even_with_spaces_and_full_width_digits():
    assert not metric.checks(CASE, {1: CASE["quote1"], 30: CASE["quote2"]})
    assert metric.checks(dict(CASE, question="木 牌约定为１５日吗？"))
    assert metric.checks(CASE, {1: CASE["quote1"] + "文章末尾写明15日。", 30: CASE["quote2"]})
    assert metric.checks(dict(CASE, targets=[3, 3]))
    assert not metric.contains("期限115日。", "15日")


@pytest.mark.parametrize("notes", [True, False])
def test_facts_require_the_correct_chapter_and_matching_cited_material(notes):
    ids = ("n0001", "n0030") if notes else ("c0001-001", "c0030-001")
    rows = [
        dict(chapter_index=ch, snippet=CASE[f"quote{i + 1}"], **{"note_id" if notes else "chunk_id": ids[i]})
        for i, ch in enumerate(CASE["targets"])
    ]
    packet = dict(
        question=CASE["question"],
        notes_only=notes,
        answer=f"木牌[{ids[0]}]改为15日[{ids[1]}]",
        **{"note_sources" if notes else "evidence": rows},
    )
    assert metric.score(CASE, packet)["both_grounded"]
    assert not metric.score(CASE, dict(packet, answer=packet["answer"] + "[n5555]"))["both_grounded"]
    assert not metric.score(CASE, dict(packet, answer=packet["answer"].replace("木牌", "船票")))["both_grounded"]
    rows[-1]["snippet"] = "期限不详"
    result = metric.score(CASE, packet)
    assert result["both_cited"] and not result["both_grounded"] and not result["both_available"]
    rows[-1]["chapter_index"] = 45
    with pytest.raises(ValueError):
        metric.score(CASE, packet)


def test_numeral_suffix_is_not_the_amount():
    assert not metric.contains("商号拨了两千四百万银币", "四百万银币")
    assert not metric.contains("小苏先付了十五万元", "五万元")
    assert metric.contains("金额为四百万银币", "四百万银币")
    assert metric.checks(dict(CASE, word1="四百万银币", quote1="他们拿了两千四百万银币。"))
    assert not metric.contains("2,140 元", "140元")


@pytest.mark.parametrize(("start", "partial"), [
    ("两千", "四百万银币用于经营。"), ("壹拾", "伍萬元用于经营。"),
    ("-", "1500元用于经营。"), ("２，", "１４０元用于经营。"), ("3.", "26元用于经营。"),
])
def test_partial_number_in_an_exact_quote_cannot_be_evidence(start, partial):
    text = start + partial
    q = dict(question="款项何用？", targets=[1], relation="金额和去向", skill="事实",
             alternatives="同义转述", trap="错额", evidence=[dict(chapter=1, fact="经营", quotes=[partial])])
    pk = dict(question=q["question"], answer="用于经营。[c0001-001]",
              evidence=[dict(chapter_index=1, chunk_id="c0001-001", snippet=text)],
              investigation=dict(parts=[dict(proof=[dict(id="c0001-001", chapter=1, quote=partial)])]))
    assert metric.audit(q, {1: text})
    with pytest.raises(ValueError):
        metric._sources(pk)
    # The amount may occur twice, first as the end of an unrelated number.
    real = text + "另有" + partial
    pk["evidence"][0]["snippet"] = real
    assert not metric.audit(q, {1: real})
    assert metric._sources(pk)


LONG = dict(
    id="X01",
    question="林舟为何没能兑现承诺，后来如何补救？",
    targets=[4, 17, 59],
    evidence=[
        dict(chapter=4, fact="向蓝秋承诺送书", quotes=["要给蓝秋送一册竹简"]),
        dict(chapter=17, fact="封路耽搁", quotes=["汛期桥面封路，林舟滞留"]),
        dict(chapter=59, fact="转托他人", quotes=["林舟托表兄把竹简送去"]),
    ],
    relation="受阻后转托而非亲自交付",
    alternatives="接受对封路的等价描述",
    trap="计划不能当完成",
    skill="三处推理",
)


def test_chain_audit_checks_every_required_scene_and_its_quotes():
    chapter_map = {r["chapter"]: r["quotes"][0] for r in LONG["evidence"]}
    assert not metric.audit(LONG, chapter_map)
    assert metric.audit(LONG, chapter_map | {17: "别处封路，林舟照常前进。"})
    assert metric.audit(LONG, {4: chapter_map[4], 59: chapter_map[59]})
    assert metric.audit(dict(LONG, targets=[17, 4, 59]), chapter_map)
    assert metric.audit(dict(LONG, evidence=LONG["evidence"][:2]), chapter_map)
    assert metric.audit(dict(LONG, question=chapter_map[17]), chapter_map)


def multi_packet():
    return dict(
        question=LONG["question"],
        notes_only=True,
        evidence=[],
        note_sources=[dict(note_id=f"n{c:04d}", chapter_index=c, snippet="相关笔记") for c in LONG["targets"]],
        answer="先答应送书 [n0004]，中途受阻后转交 [n0017、n0059]。",
    )


def test_all_required_chapters_need_citations_and_both_judgements():
    pk = multi_packet()
    marks = [[True] * 5, [True] * 5]
    assert metric.adjudicate(LONG, pk, marks)["stable"]
    partial = metric.adjudicate(LONG, dict(pk, answer="送书受阻，后来托付。[n0004][n0059]"), marks)
    assert partial["missing_citations"] == [17] and not partial["stable"]
    uncertain = metric.adjudicate(LONG, pk, [marks[0], [True, True, False, True, True]])
    assert uncertain["disagreed"] and not uncertain["stable"]
    assert not metric.adjudicate(LONG, dict(pk, answer=pk["answer"] + "[n9999]"), marks)["stable"]
    for bad in (marks[:1], [[1] * 5, marks[0]], [[True] * 4, marks[1]]):
        with pytest.raises(ValueError):
            metric.adjudicate(LONG, pk, bad)


def test_limited_packets_must_exclude_later_chapters_and_raw_text():
    pk = multi_packet()
    marks = [[True] * 5, [True] * 5]
    with pytest.raises(ValueError):
        metric.adjudicate(LONG, pk, marks, limit=17)
    with pytest.raises(ValueError):
        metric.adjudicate(LONG, dict(pk, evidence=[{}]), marks)
    pk.update(note_sources=pk["note_sources"][:2], answer="林舟许诺送书[n0004]，遇上封路[n0017]。无法确定后续。")
    result = metric.adjudicate(LONG, pk, marks, limit=17)
    assert result["withheld"] == [59] and result["stable"] and result["limited"]
    with pytest.raises(ValueError):
        metric.adjudicate(LONG, dict(pk, investigation={"parts": [{"proof": [{"chapter": 59}]}]}), marks, limit=17)


def test_unattributed_documents_do_not_support_reasoning():
    pk = multi_packet()
    marks = [[True] * 5, [True] * 5]
    pk["note_sources"][0]["snippet"] = ""
    with pytest.raises(ValueError):
        metric.adjudicate(LONG, pk, marks)
    pk = multi_packet()
    pk["note_sources"][2]["chapter_index"] = 17
    with pytest.raises(ValueError):
        metric.adjudicate(LONG, pk, marks)


@pytest.mark.parametrize("bracket", ["[]", "【】", "［］", "（）", "()"])
def test_paired_citations_have_the_same_proofs_in_answers_and_review(bracket):
    pk = multi_packet()
    pk["answer"] = f"先送书，受阻后托人。{bracket[0]}n0004、n0017，n0059{bracket[1]}"
    marks = [[True] * 5] * 2
    assert metric.adjudicate(LONG, pk, marks)["stable"]
    for reverse in (True, False):
        policy, mat = metric.review_input(LONG, pk, reverse=reverse)
        assert {r["章"] for r in mat["引据"]} == set(LONG["targets"])
        assert all(r["编号"] in mat["作答"] for r in mat["引据"])
        assert "n0004" not in str(mat) and "n0059" not in str(mat)
        assert policy and list(mat["评分要求"]) == list(metric.ISOLATED_AXES)[::-1 if reverse else 1]


@pytest.mark.parametrize("extra", ["【n9999】", "[n0059】", "【n0004]", "[n0059,z]", " n0059", "【n123】",
                                   "[n0004,n9999]", "[c0004-001]", "【n0004、n0017、n12345】"])
def test_real_citation_does_not_hide_a_fake_or_unpaired_one(extra):
    pk = multi_packet()
    pk["answer"] += extra
    result = metric.adjudicate(LONG, pk, [[True] * 5] * 2)
    assert not result["stable"] and result["invalid"]


def test_raw_location_must_match_source_and_reading_position():
    packet = dict(
        reading_limit={"chapter": 4, "chunk": 2},
        evidence=[dict(chunk_id="c0004-002", chapter_index=4, line_start=86, line_end=96, snippet="林舟去过县城。")],
    )
    locator = "【chunk_id c0004-002，第4章，行86–96】"
    source = metric._sources(packet)
    parse = metric.citation_format.parse
    assert parse(locator, source) == ("[c0004-002]（第4章，行86–96）", {"c0004-002"}, [])
    for invalid in ("行86–97", "行92–90", "行76–92"):
        assert parse(locator.replace("行86–96", invalid), source)[2]
    assert parse(locator.replace("第4章", "第3章"), source)[2]
    packet["reading_limit"]["chunk"] = 1
    with pytest.raises(ValueError):
        metric._sources(packet, 99)
    with pytest.raises(ValueError):
        metric._sources(dict(multi_packet(), reading_limit=dict(chapter=59, summary_end=58)))


def test_review_never_truncates_a_cited_source_or_uses_an_unrelated_one():
    long_span = "旧事。" * 900 + "林舟向柜台承诺要给蓝秋送一册竹简。"
    pk = dict(question=LONG["question"], answer="承诺送书【c0004-001】。",
              evidence=[dict(chunk_id="c0004-001", chapter_index=4, snippet=long_span),
                        dict(chunk_id="c0017-001", chapter_index=17, snippet="另一人走失了。")],
              investigation=dict(parts=[dict(proof=[dict(chapter=4, id="c0004-001", quote="要给蓝秋送一册竹简")])]))
    _, mat = metric.review_input(LONG, pk, limit=17)
    assert len(mat["引据"]) == 1 and mat["引据"][0]["材料"] == long_span
    assert "另一人" not in str(mat) and "表兄" not in str(mat) and "59" not in str(mat)
    pk["investigation"]["parts"][0]["proof"][0]["quote"] = "他把东西送给店员。"
    with pytest.raises(ValueError):
        metric.review_input(LONG, pk)
