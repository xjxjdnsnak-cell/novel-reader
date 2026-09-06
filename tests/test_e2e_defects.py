"""Regression tests for the real-world E2E audit defects (novel-reader).

Evidence comes from running the full workflow against a 1.86MB Project
Gutenberg classic (三國志演義); see the E2E defect list for details.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from test_reading_session import import_book, load_json, run_cli, valid_l1_note

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

CLI = ROOT / "src" / "novel_reader" / "cli.py"


def _write_book(path: Path, chapters: list[tuple[str, str]]) -> None:
    """chapters: (heading line, body text) — CJK content by default."""
    parts = []
    for heading, body in chapters:
        parts.append(f"{heading}\n\n{body}\n")
    path.write_text("\n".join(parts), encoding="utf-8")


def _ingest_history_book(store: Path, tmp_path: Path) -> str:
    """Book where a key term appears only inside long CJK sentences."""
    source = tmp_path / "history.md"
    _write_book(
        source,
        [
            ("# 第一章 起兵", "话说天下大势分久必合。话说曹操起兵于陈留，招募义军，声势浩大，天下响应者众。"),
            ("# 第二章 南征", "话说曹操引兵八十三万，号称百万，南下荆州，赤壁之戰即将爆发，江东震动。"),
            ("# 第三章 结盟", "话说孙权与刘备结盟，共抗北军，周瑜为大都督，执掌帅印，运筹帷幄。"),
        ],
    )
    run_cli(store, "ingest", str(source), "--book-id", "history", "--title", "History", "--chunk-chars", "900")
    return "history"


# ---------------------------------------------------------------------------
# Defect 1: search ranking was inverted and CJK recall holes skipped chunks.
# ---------------------------------------------------------------------------

def test_search_ranks_hit_rich_chapter_first(tmp_path):
    store = tmp_path / "store"
    book = _ingest_history_book(store, tmp_path)
    results = load_json(run_cli(store, "search", book, "赤壁", "--top", "3", "--json"))
    assert results, "expected search hits"
    assert results[0]["chapter_index"] == 2
    assert all(item["score"] > 0 for item in results), "scores must be positive relevance"


def test_cjk_term_inside_long_sentence_is_found(tmp_path):
    store = tmp_path / "store"
    book = _ingest_history_book(store, tmp_path)
    results = load_json(run_cli(store, "search", book, "曹操", "--top", "5", "--json"))
    chapters = {item["chapter_index"] for item in results}
    assert 1 in chapters and 2 in chapters


# ---------------------------------------------------------------------------
# Defect 2: natural-language questions returned zero evidence.
# ---------------------------------------------------------------------------

def test_natural_language_question_returns_fuzzy_evidence(tmp_path):
    store = tmp_path / "store"
    book = _ingest_history_book(store, tmp_path)
    packet = load_json(run_cli(store, "ask", book, "赤壁之戰是誰指揮的", "--json"))
    assert packet["evidence"], "fuzzy shingle fallback should find evidence"
    assert any(item["source"].endswith("fuzzy") for item in packet["evidence"])


# ---------------------------------------------------------------------------
# Defects 3/4: finalize state preservation + continuation guard.
# ---------------------------------------------------------------------------

def _finalized_session(store: Path, book: str, chapter_count: int = 4) -> str:
    """Walk a survey-mode session to finalize using the proven loop pattern."""
    session = load_json(run_cli(store, "read-session", book, "--mode", "survey", "--json"))
    session_id = session["session_id"]
    for chapter in range(1, chapter_count + 1):
        packet = load_json(run_cli(store, "read-next", session_id, "--chapter", str(chapter), "--json"))
        chunks = [item["chunk_id"] for item in packet["chapters"][0]["chunks"]]
        run_cli(store, "submit-note", session_id, "--chapter", str(chapter),
                "--text", valid_l1_note(chunks[0]), "--json")
    finalized = load_json(run_cli(store, "finalize-reading", session_id, "--json"))
    assert finalized["finalized"] is True
    return session_id


def test_submit_note_after_finalize_keeps_gate_open(tmp_path):
    store, book = import_book(tmp_path)
    session_id = _finalized_session(store, book)

    # One more note after finalize must not silently un-finalize (defect 4).
    run_cli(store, "submit-note", session_id, "--chapter", "1", "--text", valid_l1_note("c0001-001"), "--json")
    status = load_json(run_cli(store, "reading-status", session_id, "--json"))
    assert status["finalized"] is True
    assert status["full_scope_allowed"] is True


def test_continue_full_allowed_with_notes_on_anchor_near_chapters(tmp_path):
    store, book = import_book(tmp_path)
    _finalized_session(store, book)

    # All chapters were read via manual L1 notes; the anchor-near guard must
    # accept submitted notes instead of demanding an unreachable L2 (defect 3).
    packet = load_json(
        run_cli(store, "continue", book, "--after-chapter", "2", "--scope", "full", "--json", check=False)
    )
    assert "blocked" not in packet, packet


# ---------------------------------------------------------------------------
# Defect 5: Gutenberg license chapters + numbering gap warning.
# ---------------------------------------------------------------------------

def test_license_chapters_dropped_and_gap_warned(tmp_path):
    store = tmp_path / "store"
    source = tmp_path / "classic.md"
    _write_book(
        source,
        [
            ("# 第一回 桃园结义", "话说天下大势，分久必合，合久必分。涿郡张飞与刘备相遇，共论天下大事。"),
            ("# Section 1. General Terms Of Use", "This license applies to the works of Project Gutenberg. Donations are tax-deductible."),
            ("# 第三回 温酒斩华雄", "话说关羽温酒斩华雄，威震虎牢关，天下皆惊，曹操暗暗称奇。"),
        ],
    )
    result = run_cli(store, "ingest", str(source), "--book-id", "classic", check=False)
    assert result.returncode == 0, result.stderr
    from novel_reader.storage import load_manifest

    manifest = load_manifest(store, "classic")
    assert manifest["chapter_count"] == 2, "the English license section must not become a chapter"
    assert "已忽略 1 个非正文章节" in result.stderr
    assert "章节编号断档" in result.stderr


def test_parse_cjk_number():
    from novel_reader.cli import _parse_cjk_number

    assert _parse_cjk_number("九十九") == 99
    assert _parse_cjk_number("一百二十") == 120
    assert _parse_cjk_number("一百零三") == 103
    assert _parse_cjk_number("一万八千") == 18000
    assert _parse_cjk_number("十二") == 12


# ---------------------------------------------------------------------------
# Defect 7: traditional-Chinese routing.
# ---------------------------------------------------------------------------

def test_traditional_questions_route_like_simplified():
    from novel_reader.intent_router import classify_request

    assert classify_request("赤壁之戰是誰指揮的").intent == "ask"
    assert classify_request("這本書現在讀到哪了").intent == "status"
    assert classify_request("幫我梳理一下主線").intent == "outline"
    assert classify_request("找一下主角第一次失敗的情节").intent == "search"


# ---------------------------------------------------------------------------
# Defect 8: dialogue character counting double-counted quoted spans.
# ---------------------------------------------------------------------------

def test_dialogue_count_is_disjoint():
    from novel_reader.stylestats import _dialogue_char_total

    text = "他曰：「甲乙丙丁」，然后说道：天命所归，不可逆转。"
    total = _dialogue_char_total(text)
    assert total <= len(text), f"dialogue count {total} exceeds text length {len(text)}"
    assert total >= 4  # the quoted span is always counted


# ---------------------------------------------------------------------------
# Defect 9: the map was written but never printed.
# ---------------------------------------------------------------------------

def test_map_prints_content(tmp_path):
    store, book = import_book(tmp_path)
    result = run_cli(store, "map", book)
    assert "全书地图" in result.stdout


# ---------------------------------------------------------------------------
# Defect 11: UnicodeEncodeError surfaces as guidance, not a traceback.
# ---------------------------------------------------------------------------

def test_main_handles_unicode_encode_error(monkeypatch, capsys):
    from novel_reader import cli

    def boom(_args):
        raise UnicodeEncodeError("charmap", "字", 0, 1, "character maps to <undefined>")

    monkeypatch.setattr(cli, "dispatch_command", boom)
    rc = cli.main(["--store", ".", "list"])
    assert rc == 1
    assert "控制台编码" in capsys.readouterr().err
