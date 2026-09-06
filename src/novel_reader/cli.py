from __future__ import annotations

import argparse
import bisect
import contextlib
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import textwrap
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Iterable, Iterator

from .intent_router import IntentResult, classify_request
from .predictor import build_prediction_packet, render_prediction_packet, write_prediction_packet
from .reading_session import (
    build_read_next,
    calculate_status,
    create_session,
    finalize_session,
    full_scope_guard,
    submit_note,
)
from .storage import load_manifest, open_db
from .exceptions import NovelReaderError, NovelReaderJsonError  # noqa: F401  (re-export)
from .stylestats import (  # noqa: F401  (re-export)
    STYLE_SCENES,
    STYLE_SCENE_KEYWORDS,
    STYLE_NGRAM_TOP_K,
    percentile,
    split_sentences,
    split_paragraphs,
    dialogue_char_count,
    cjk_ngrams,
    StyleStatsAccumulator,
    text_stats,
    chunk_scene_score,
    pick_style_evidence,
    build_scene_profiles,
    style_tendency,
    render_scene_profile,
    render_style_profile,
    render_scene_styles,
    render_style_guide,
)
from .renderers import (  # noqa: F401  (re-export)
    first_lines,
    render_outline,
    render_map,
    render_analysis,
)


DEFAULT_CHUNK_CHARS = 6000
DEFAULT_OVERLAP_CHARS = 400
SCHEMA_VERSION = 1
CONTINUATION_LENGTHS = {
    "short": "约 800-1200 中文字",
    "medium": "约 1500-2500 中文字",
    "long": "约 3000-5000 中文字",
}

CHAPTER_PATTERNS = [
    re.compile(r"^\s{0,3}#{1,6}\s+(.{1,120}?)\s*$"),
    re.compile(r"^\s*(第[0-9０-９一二三四五六七八九十百千万萬零〇两兩]+[章节回卷部集篇].{0,80})\s*$"),
    re.compile(r"^\s*((序章|楔子|尾声|終章|终章|后记|後記|番外).{0,80})\s*$"),
    re.compile(r"^\s*((chapter|section|part)\s+[0-9ivxlcdm]+.{0,80})\s*$", re.I),
]


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def scope_value(args: argparse.Namespace) -> str:
    return getattr(args, "scope", "partial") or "partial"


def require_full_scope(root: Path, book_id: str, report_type: str, args: argparse.Namespace, anchor_chapter: int | None = None) -> None:
    if scope_value(args) != "full":
        return
    ok, payload = full_scope_guard(
        root,
        book_id,
        report_type,
        anchor_chapter,
        getattr(args, "allow_unfinalized", False),
        getattr(args, "session_id", None),
    )
    if ok:
        return
    if getattr(args, "json", False):
        raise NovelReaderJsonError(payload)
    raise NovelReaderError(payload.get("error", {}).get("message") or payload.get("reason") or "Full-scope output is not allowed.")


def read_text_file(path: Path) -> tuple[str, str]:
    raw = path.read_bytes()
    text: str | None = None
    encoding = "utf-8-replace"
    for candidate in ("utf-8-sig", "utf-8", "gb18030", "big5", "utf-16"):
        try:
            text = raw.decode(candidate)
            encoding = candidate
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    # Release the byte payload immediately: only the decoded string is needed
    # from here on (audit P-6).
    del raw
    return text, encoding


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_value).strip("-").lower()
    return slug or "novel"


def storage_root(args: argparse.Namespace) -> Path:
    """Thin wrapper over :func:`novel_reader.storage.storage_root`.

    Kept so that existing ``command_*`` call sites that pass ``args`` do not
    need to change. Resolution priority: ``args.store`` > ``NOVEL_READER_HOME``
    > ``./.novel-reader``.
    """
    from .storage import storage_root as _storage_root

    return _storage_root(getattr(args, "store", None))


# Re-export shared storage helpers so existing call sites inside cli.py and
# external callers (web_app, tests) keep working without changes.
from .storage import (  # noqa: E402
    StorageError,
    book_dir,
    chapters_path,
    db_path,
    fetch_all_chunks,
    fetch_chapters,
    fetch_chunks,
    load_manifest,
    manifest_path,
    open_db,
    save_manifest,
)

# Re-export search+embedding helpers so existing call sites inside cli.py and
# external callers (web_app, tests) keep working without changes.
from .search import (  # noqa: E402
    cosine,
    discover_local_qwen_embedding,
    embed_texts,
    fts_query,
    fts_search,
    like_search,
    local_config_path,
    local_qwen_embedding_available,
    local_qwen_embedding_health,
    read_local_launcher_config,
    resolve_embedding_config,
    search_book,
    semantic_search,
    snippet,
    split_terms,
)


def init_db(con: sqlite3.Connection) -> bool:
    con.executescript(
        """
        DROP TABLE IF EXISTS chunks;
        DROP TABLE IF EXISTS summaries;
        DROP TABLE IF EXISTS embeddings;
        DROP TABLE IF EXISTS chunk_fts;

        CREATE TABLE chunks (
          chunk_id TEXT PRIMARY KEY,
          chapter_index INTEGER NOT NULL,
          chapter_title TEXT NOT NULL,
          chunk_index INTEGER NOT NULL,
          char_start INTEGER NOT NULL,
          char_end INTEGER NOT NULL,
          line_start INTEGER NOT NULL,
          line_end INTEGER NOT NULL,
          text TEXT NOT NULL
        );

        CREATE TABLE summaries (
          chapter_index INTEGER PRIMARY KEY,
          summary_path TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );

        CREATE TABLE embeddings (
          chunk_id TEXT PRIMARY KEY,
          provider TEXT NOT NULL,
          model TEXT NOT NULL,
          vector_json TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        """
    )
    try:
        con.execute(
            "CREATE VIRTUAL TABLE chunk_fts USING fts5("
            "chunk_id UNINDEXED, chapter_title, text, tokenize='unicode61')"
        )
        return True
    except sqlite3.OperationalError:
        return False


def detect_chapter_title(line: str) -> str | None:
    stripped = line.strip()
    if not stripped or len(stripped) > 140:
        return None
    for pattern in CHAPTER_PATTERNS:
        match = pattern.match(line)
        if match:
            title = match.group(1).strip()
            return re.sub(r"\s+", " ", title)
    return None


def line_starts(text: str) -> list[int]:
    # str.find scan instead of re.finditer: identical offsets, no per-match
    # object allocations (audit P-6). Keeps the historical "\n only" semantics
    # that line_start/line_end metadata has always used.
    starts = [0]
    pos = 0
    find = text.find
    while True:
        pos = find("\n", pos)
        if pos == -1:
            return starts
        pos += 1
        starts.append(pos)


# str.splitlines() separator set, so that iterating lines one at a time (see
# iter_lines_with_endings) reproduces splitlines(keepends=True) exactly —
# including \r\n, lone \r, \v, \f, \x1c-\x1e, NEL, and unicode line/paragraph
# separators — without materializing the full list of line strings.
_SPLITLINES_RE = re.compile(r"\r\n|[\n\v\f\r\x1c\x1d\x1e\x85\u2028\u2029]")


def iter_lines_with_endings(text: str) -> Iterator[str]:
    """Yield the same line strings as ``text.splitlines(keepends=True)``, one
    at a time (audit P-6): the full list would hold roughly one extra copy of
    the whole book in memory."""
    prev = 0
    for match in _SPLITLINES_RE.finditer(text):
        yield text[prev : match.end()]
        prev = match.end()
    if prev < len(text):
        yield text[prev:]


def offset_to_line(starts: list[int], offset: int) -> int:
    return bisect.bisect_right(starts, offset)


def detect_chapters(text: str, starts: list[int] | None = None) -> list[dict[str, Any]]:
    if starts is None:
        starts = line_starts(text)
    headings: list[tuple[int, int, str]] = []
    cursor = 0
    for line_no, line in enumerate(iter_lines_with_endings(text), start=1):
        title = detect_chapter_title(line)
        if title:
            headings.append((cursor, line_no, title))
        cursor += len(line)

    if not headings:
        return [
            {
                "chapter_index": 1,
                "title": "正文",
                "char_start": 0,
                "char_end": len(text),
                "line_start": 1,
                "line_end": offset_to_line(starts, len(text)),
                "text": text,
            }
        ]

    chapters: list[dict[str, Any]] = []
    if headings[0][0] > 0 and text[: headings[0][0]].strip():
        chapters.append(
            {
                "chapter_index": len(chapters) + 1,
                "title": "正文前言",
                "char_start": 0,
                "char_end": headings[0][0],
                "line_start": 1,
                "line_end": headings[0][1] - 1,
                "text": text[: headings[0][0]],
            }
        )

    for i, (start, line_no, title) in enumerate(headings):
        end = headings[i + 1][0] if i + 1 < len(headings) else len(text)
        chapters.append(
            {
                "chapter_index": len(chapters) + 1,
                "title": title,
                "char_start": start,
                "char_end": end,
                "line_start": line_no,
                "line_end": offset_to_line(starts, end),
                "text": text[start:end],
            }
        )
    return chapters


def _cjk_char_ratio(text: str) -> float:
    if not text:
        return 0.0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return cjk / len(text)


_CJK_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "兩": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_CJK_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000, "萬": 10000}


def _parse_cjk_number(text: str) -> int | None:
    """Parse the Chinese numeral inside a 第N回-style heading (up to 万)."""
    total = 0
    section = 0
    for ch in text:
        if ch in _CJK_DIGITS:
            section = section * 10 + _CJK_DIGITS[ch]
        elif ch in _CJK_UNITS:
            unit = _CJK_UNITS[ch]
            if unit >= 10000:
                total = (total + section) * unit if (total + section) else unit
            else:
                total += (section if section else 1) * unit
            section = 0
        elif ch.isdigit():
            section = section * 10 + int(ch)
        else:
            return None
    number = total + section
    return number or None


def _chapter_number(title: str) -> int | None:
    match = re.search(r"第([0-9０-９一二三四五六七八九十百千万萬零〇两兩]+)[章节回卷部集篇]", title)
    if not match:
        return None
    raw = match.group(1)
    if raw.isdigit():
        return int(raw)
    return _parse_cjk_number(raw)


def _filter_non_cjk_chapters(chapters: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int, str]:
    """Drop overwhelmingly-ASCII chapters from a CJK-dominant book and warn
    on numbering gaps (E2E defect 5: Project Gutenberg license headings like
    "Section 1. General Terms of Use" used to become chapters 110-115, and
    books with missing heading lines silently merged dozens of chapters).
    """
    if not chapters:
        return chapters, 0, ""
    # The book counts as CJK-dominant only when MOST of its chapters are
    # CJK-heavy; a genuinely mixed-language book is left untouched.
    cjk_heavy = sum(1 for ch in chapters if _cjk_char_ratio(ch["text"]) >= 0.6)
    if cjk_heavy < max(1, len(chapters) // 2 + len(chapters) % 2):
        return chapters, 0, ""

    kept: list[dict[str, Any]] = []
    dropped = 0
    for chapter in chapters:
        if _cjk_char_ratio(chapter["text"]) < 0.2:
            dropped += 1
            continue
        kept.append(chapter)
    for index, chapter in enumerate(kept, start=1):
        chapter["chapter_index"] = index

    gap_warning = ""
    previous: int | None = None
    for chapter in kept:
        number = _chapter_number(chapter["title"])
        if number is None:
            continue
        if previous is not None and number > previous + 1:
            gap_warning = (
                f"检测到章节编号断档（第{previous}回之后直接是第{number}回），"
                f"部分章节可能缺少标题行而被合并进前一章。"
            )
            break
        previous = number
    return kept, dropped, gap_warning


def chunk_chapter(chapter: dict[str, Any], chunk_chars: int, overlap_chars: int, starts: list[int]) -> list[dict[str, Any]]:
    text = chapter["text"]
    if chunk_chars <= overlap_chars:
        raise NovelReaderError("--chunk-chars 必须大于 --overlap-chars。")

    chunks = []
    pos = 0
    chunk_index = 1
    while pos < len(text):
        end = min(pos + chunk_chars, len(text))
        if end < len(text):
            boundary = max(text.rfind("\n", pos, end), text.rfind("。", pos, end), text.rfind("！", pos, end), text.rfind("？", pos, end))
            if boundary > pos + chunk_chars // 2:
                end = boundary + 1

        abs_start = chapter["char_start"] + pos
        abs_end = chapter["char_start"] + end
        chunks.append(
            {
                "chunk_id": f"c{chapter['chapter_index']:04d}-{chunk_index:03d}",
                "chapter_index": chapter["chapter_index"],
                "chapter_title": chapter["title"],
                "chunk_index": chunk_index,
                "char_start": abs_start,
                "char_end": abs_end,
                "line_start": offset_to_line(starts, abs_start),
                "line_end": offset_to_line(starts, abs_end),
                "text": text[pos:end],
            }
        )
        if end >= len(text):
            break
        pos = max(end - overlap_chars, pos + 1)
        chunk_index += 1
    return chunks


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def is_managed_index_dir(root: Path, target: Path) -> bool:
    """True only if ``target`` is inside the storage root AND is a novel-reader
    index directory (contains ``manifest.json``).

    Used as a safety gate before ``shutil.rmtree`` in ``ingest --force``
    (audit S-1): a directory that is not this tool's own index must never be
    recursively deleted.
    """
    try:
        target.resolve().relative_to(Path(root).resolve())
    except (ValueError, OSError):
        return False
    return (target / "manifest.json").is_file()


def command_ingest(args: argparse.Namespace) -> int:
    source = Path(args.file).expanduser().resolve()
    if not source.exists():
        raise NovelReaderError(f"文件不存在：{source}")
    if source.suffix.lower() not in {".txt", ".md", ".markdown"}:
        raise NovelReaderError("第一版只支持 TXT/Markdown：.txt、.md、.markdown。")

    root = storage_root(args)
    root.mkdir(parents=True, exist_ok=True)
    text, encoding = read_text_file(source)
    digest = sha256_file(source)
    title = args.title or source.stem
    book_id = args.book_id or f"{slugify(title)}-{digest[:10]}"
    target = book_dir(root, book_id)
    if target.exists() and not args.force:
        raise NovelReaderError(f"索引已存在：{book_id}。如需重建，加 --force。")
    if target.exists() and args.force:
        if not is_managed_index_dir(root, target):
            print(
                f"警告：{target} 不在存储根内或缺少 manifest.json，不是 novel-reader 索引目录，跳过删除。",
                file=sys.stderr,
            )
        else:
            shutil.rmtree(target)

    for subdir in ("summaries", "maps", "reports", "styles", "continuations"):
        (target / subdir).mkdir(parents=True, exist_ok=True)

    starts = line_starts(text)
    total_chars = len(text)
    chapters = detect_chapters(text, starts)
    chapters, dropped_non_cjk, gap_warning = _filter_non_cjk_chapters(chapters)
    if dropped_non_cjk:
        print(
            f"警告：已忽略 {dropped_non_cjk} 个非正文章节（英文许可证/版权页等），不计入索引。",
            file=sys.stderr,
        )
    if gap_warning:
        print(f"警告：{gap_warning}", file=sys.stderr)
    chunks: list[dict[str, Any]] = []
    for chapter in chapters:
        chunks.extend(chunk_chapter(chapter, args.chunk_chars, args.overlap_chars, starts))
        # The chapter's text slice is only needed for chunk extraction; drop
        # the reference so chapter slices do not stay resident alongside the
        # chunk copies (audit P-6).
        chapter["text"] = ""
    # The full decoded text is no longer needed: chunks carry their own
    # slices and only total_chars feeds the manifest below (audit P-6).
    del text

    con = sqlite3.connect(target / "index.sqlite")
    fts_enabled = init_db(con)
    con.executemany(
        """
        INSERT INTO chunks (
          chunk_id, chapter_index, chapter_title, chunk_index,
          char_start, char_end, line_start, line_end, text
        ) VALUES (
          :chunk_id, :chapter_index, :chapter_title, :chunk_index,
          :char_start, :char_end, :line_start, :line_end, :text
        )
        """,
        chunks,
    )
    if fts_enabled:
        con.executemany(
            "INSERT INTO chunk_fts (chunk_id, chapter_title, text) VALUES (:chunk_id, :chapter_title, :text)",
            chunks,
        )
    con.commit()
    con.close()

    write_jsonl(target / "chunks.jsonl", chunks)
    write_jsonl(
        target / "chapters.jsonl",
        (
            {
                "chapter_index": c["chapter_index"],
                "title": c["title"],
                "char_start": c["char_start"],
                "char_end": c["char_end"],
                "line_start": c["line_start"],
                "line_end": c["line_end"],
            }
            for c in chapters
        ),
    )
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "book_id": book_id,
        "title": title,
        "source_path": str(source),
        "source_sha256": digest,
        "source_size_bytes": source.stat().st_size,
        "source_encoding": encoding,
        "imported_at": now_iso(),
        "total_chars": total_chars,
        "chapter_count": len(chapters),
        "chunk_count": len(chunks),
        "chunk_chars": args.chunk_chars,
        "overlap_chars": args.overlap_chars,
        "fts_enabled": fts_enabled,
        "embedding": {
            "enabled": False,
            "provider": None,
            "model": None,
            "chunk_count": 0,
            "updated_at": None,
        },
    }
    save_manifest(root, manifest)

    return {
        "ok": True,
        "book_id": book_id,
        "title": title,
        "chapters": len(chapters),
        "chunks": len(chunks),
        "chars": total_chars,
        "store": str(target),
        "fts_enabled": fts_enabled,
    }


def fetch_summary_rows(root: Path, book_id: str) -> dict[int, sqlite3.Row]:
    con = open_db(root, book_id)
    try:
        return {int(row["chapter_index"]): row for row in con.execute("SELECT * FROM summaries")}
    finally:
        con.close()


def command_status(args: argparse.Namespace) -> int:
    root = storage_root(args)
    manifest = load_manifest(root, args.book)
    summaries = fetch_summary_rows(root, args.book)
    summary_count = len(summaries)
    chapter_count = int(manifest["chapter_count"])
    unread = [i for i in range(1, chapter_count + 1) if i not in summaries]
    result = {
        "book_id": manifest["book_id"],
        "title": manifest["title"],
        "chapters": chapter_count,
        "chunks": manifest["chunk_count"],
        "chars": manifest["total_chars"],
        "summary_coverage": {
            "summarized_chapters": summary_count,
            "percent": round(summary_count * 100 / max(chapter_count, 1), 2),
            "next_unread_chapters": unread[:20],
        },
        "index": {
            "fts_enabled": manifest.get("fts_enabled", False),
            "embedding": manifest.get("embedding", {}),
            "vector_backend": "sqlite_cosine",
        },
        "store": str(book_dir(root, args.book)),
    }
    if args.json:
        return result
    print_status(result)
    return 0


def print_status(result: dict[str, Any]) -> None:
    coverage = result["summary_coverage"]
    embedding = result["index"]["embedding"]
    lines = [
        f"书籍：{result['title']} ({result['book_id']})",
        f"规模：{result['chapters']} 章 / {result['chunks']} 块 / {result['chars']} 字符",
        f"摘要覆盖：{coverage['summarized_chapters']} 章，{coverage['percent']}%",
        f"FTS 索引：{'可用' if result['index']['fts_enabled'] else '不可用，使用 LIKE fallback'}",
        f"Embedding：{'已启用' if embedding.get('enabled') else '未启用'}",
        f"存储：{result['store']}",
    ]
    if coverage["next_unread_chapters"]:
        lines.append("下批未读章节：" + ", ".join(map(str, coverage["next_unread_chapters"])))
    print("\n".join(lines))


def get_chunks(
    root: Path,
    book_id: str,
    chapter: int | None = None,
    chunk_id: str | None = None,
    limit_chars: int | None = None,
) -> list[sqlite3.Row]:
    con = open_db(root, book_id)
    try:
        if chunk_id:
            rows = list(con.execute("SELECT * FROM chunks WHERE chunk_id = ? ORDER BY chunk_index", (chunk_id,)))
        elif chapter:
            rows = list(con.execute("SELECT * FROM chunks WHERE chapter_index = ? ORDER BY chunk_index", (chapter,)))
        else:
            rows = list(con.execute("SELECT * FROM chunks ORDER BY chapter_index, chunk_index"))
        if limit_chars:
            picked = []
            total = 0
            for row in rows:
                if total >= limit_chars:
                    break
                picked.append(row)
                total += len(row["text"])
            return picked
        return rows
    finally:
        con.close()


def command_read(args: argparse.Namespace) -> int:
    root = storage_root(args)
    load_manifest(root, args.book)
    rows = get_chunks(root, args.book, chapter=args.chapter, chunk_id=args.chunk, limit_chars=args.limit_chars)
    if not rows:
        raise NovelReaderError("没有找到匹配章节或块。")
    if args.json:
        return [dict(row) for row in rows]

    for row in rows:
        print(f"\n--- {row['chunk_id']} | 第 {row['chapter_index']} 章：{row['chapter_title']} | 行 {row['line_start']}-{row['line_end']} ---\n")
        print(row["text"].strip())
    return 0


def command_search(args: argparse.Namespace) -> int:
    root = storage_root(args)
    results = search_book(root, args.book, args.query, args.top, args.context_chars, args.semantic)
    if args.json:
        return results
    if not results:
        print("没有找到匹配片段。可以换关键词，或在启用 embedding 后使用 --semantic。")
        return 0
    for item in results:
        print(
            f"\n[{item['source']}] {item['chunk_id']} | 第 {item['chapter_index']} 章："
            f"{item['chapter_title']} | 行 {item['line_start']}-{item['line_end']} | score={item['score']}"
        )
        print(item["snippet"])
    return 0


def command_ask(args: argparse.Namespace) -> int:
    root = storage_root(args)
    manifest = load_manifest(root, args.book)
    summaries = fetch_summary_rows(root, args.book)
    coverage = round(len(summaries) * 100 / max(int(manifest["chapter_count"]), 1), 2)
    results = search_book(root, args.book, args.question, args.top, args.context_chars, args.semantic)
    packet = {
        "question": args.question,
        "book_id": args.book,
        "title": manifest["title"],
        "summary_coverage_percent": coverage,
        "answering_policy": [
            "先根据证据片段回答，不要只凭泛化记忆。",
            "如果证据不足，明确说证据不足，并列出还需要读取的章节或关键词。",
            "回答必须引用 chunk_id、章节号和行号。",
        ],
        "evidence": results,
    }
    if args.json:
        return packet
    print_qa_packet(packet)
    return 0


def print_qa_packet(packet: dict[str, Any]) -> None:
    print(f"问题：{packet['question']}")
    print(f"书籍：{packet['title']} ({packet['book_id']})")
    print(f"摘要覆盖：{packet['summary_coverage_percent']}%")
    print("\n回答要求：")
    for rule in packet["answering_policy"]:
        print(f"- {rule}")
    print("\n证据片段：")
    if not packet["evidence"]:
        print("- 未检索到证据。")
    for item in packet["evidence"]:
        print(
            f"\n- {item['chunk_id']} | 第 {item['chapter_index']} 章：{item['chapter_title']} "
            f"| 行 {item['line_start']}-{item['line_end']}"
        )
        print(f"  {item['snippet']}")


def summary_path_for(book: Path, chapter: int) -> Path:
    return book / "summaries" / f"chapter-{chapter:04d}.md"


def command_note(args: argparse.Namespace) -> int:
    root = storage_root(args)
    manifest = load_manifest(root, args.book)
    target = book_dir(root, args.book)
    if args.text:
        text = args.text
    elif args.file:
        text = Path(args.file).expanduser().read_text(encoding="utf-8")
    else:
        text = sys.stdin.read()
    if not text.strip():
        raise NovelReaderError("摘要内容为空。请用 --text、--file 或 stdin 提供内容。")
    if args.chapter < 1 or args.chapter > int(manifest["chapter_count"]):
        raise NovelReaderError("章节号超出范围。")

    path = summary_path_for(target, args.chapter)
    path.write_text(text.rstrip() + "\n", encoding="utf-8")
    con = open_db(root, args.book)
    try:
        con.execute(
            """
            INSERT INTO summaries (chapter_index, summary_path, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(chapter_index) DO UPDATE SET
              summary_path = excluded.summary_path,
              updated_at = excluded.updated_at
            """,
            (args.chapter, str(path), now_iso()),
        )
        con.commit()
    finally:
        con.close()
    return {"ok": True, "chapter": args.chapter, "summary_path": str(path)}


def command_read_session(args: argparse.Namespace) -> int:
    root = storage_root(args)
    result = create_session(
        root,
        args.book,
        args.goal,
        args.mode,
        args.deep_ratio,
        query=args.query,
        focus_chapter=args.focus_chapter,
        after_chapter=args.after_chapter,
    )
    return result


def command_read_next(args: argparse.Namespace) -> int:
    root = storage_root(args)
    result = build_read_next(root, args.session_id, args.batch_chapters, args.chapter)
    return result


def command_submit_note(args: argparse.Namespace) -> int:
    root = storage_root(args)
    if args.text is not None:
        text = args.text
    elif args.file:
        text = Path(args.file).expanduser().read_text(encoding="utf-8")
    else:
        text = sys.stdin.read()
    result = submit_note(root, args.session_id, args.chapter, text)
    if result.get("ok"):
        return result
    print_json(result)
    return 1


def command_reading_status(args: argparse.Namespace) -> int:
    root = storage_root(args)
    return calculate_status(root, args.session_id)


def command_finalize_reading(args: argparse.Namespace) -> int:
    root = storage_root(args)
    result = finalize_session(root, args.session_id)
    if result.get("ok", result.get("full_scope_allowed")):
        return result
    print_json(result)
    return 1


def load_summaries(book_path: Path) -> list[tuple[int, str]]:
    rows = []
    for path in sorted((book_path / "summaries").glob("chapter-*.md")):
        match = re.search(r"chapter-(\d+)\.md$", path.name)
        if match:
            rows.append((int(match.group(1)), path.read_text(encoding="utf-8").strip()))
    return rows


def command_outline(args: argparse.Namespace) -> int:
    root = storage_root(args)
    require_full_scope(root, args.book, "outline", args)
    manifest = load_manifest(root, args.book)
    target = book_dir(root, args.book)
    chapters = fetch_chapters(root, args.book)
    summaries = load_summaries(target)
    outline = render_outline(manifest, chapters, summaries)
    if args.write:
        out = target / "maps" / "outline.md"
        out.write_text(outline, encoding="utf-8")
        return {"ok": True, "path": str(out)}
    elif getattr(args, "json", False):
        return {"ok": True, "text": outline}
    else:
        print(outline)
    return 0


def command_map(args: argparse.Namespace) -> int:
    root = storage_root(args)
    require_full_scope(root, args.book, "map", args)
    manifest = load_manifest(root, args.book)
    target = book_dir(root, args.book)
    content = render_map(manifest, load_summaries(target))
    out = target / "maps" / "book-map.md"
    out.write_text(content, encoding="utf-8")
    # E2E defect 9: the map was written to disk but never shown, unlike
    # outline which prints to the terminal. Print it in human-readable mode;
    # with --json the stdout JSON contract must stay intact.
    if not getattr(args, "json", False):
        print(content)
    return {"ok": True, "path": str(out)}



def command_analyze(args: argparse.Namespace) -> int:
    root = storage_root(args)
    require_full_scope(root, args.book, "analyze", args)
    manifest = load_manifest(root, args.book)
    target = book_dir(root, args.book)
    content = render_analysis(manifest, load_summaries(target))
    out = target / "reports" / "writing-analysis.md"
    out.write_text(content, encoding="utf-8")
    return {"ok": True, "path": str(out)}


def build_style_packet(root: Path, book_id: str, scene: str | None = None) -> dict[str, Any]:
    manifest = load_manifest(root, book_id)
    summaries = fetch_summary_rows(root, book_id)
    chunks = fetch_all_chunks(root, book_id)
    # Audit P-3: stream the corpus through the statistics chunk by chunk
    # instead of joining the whole book into one string.
    corpus_stats = StyleStatsAccumulator()
    for chunk in chunks:
        corpus_stats.add(chunk["text"])
    coverage = round(len(summaries) * 100 / max(int(manifest["chapter_count"]), 1), 2)
    return {
        "book_id": book_id,
        "title": manifest["title"],
        "style_purpose": "原创转写指南；分析可迁移技法，不生成直接仿冒特定作者的提示词。",
        "summary_coverage_percent": coverage,
        "scene": scene,
        "corpus_stats": corpus_stats.stats(),
        "whole_book_evidence": pick_style_evidence(chunks, limit=8),
        "scene_profiles": build_scene_profiles(chunks, scene),
        "model_tasks": [
            "基于统计和短引文证据提炼语言风格画像。",
            "区分可迁移技法与不可照搬的具体表达。",
            "输出原创写作指南、场景写法建议和禁用清单。",
            "重要判断引用 chunk_id、章节和行号。",
        ],
    }


def command_style(args: argparse.Namespace) -> int:
    if args.scene and args.scene not in STYLE_SCENES:
        raise NovelReaderError("--scene 只支持：战斗、悬疑、感情、日常、说明。")
    root = storage_root(args)
    require_full_scope(root, args.book, "style", args)
    packet = build_style_packet(root, args.book, args.scene)
    if args.json:
        return packet

    profile = render_style_profile(packet)
    if args.write:
        target = book_dir(root, args.book)
        style_dir = target / "styles"
        style_dir.mkdir(parents=True, exist_ok=True)
        if args.scene:
            out = style_dir / f"scene-{args.scene}.md"
            out.write_text(profile, encoding="utf-8")
            return {"ok": True, "paths": [str(out)]}
        files = {
            "style-profile.md": profile,
            "scene-styles.md": render_scene_styles(packet),
            "style-guide.md": render_style_guide(packet),
        }
        paths = []
        for name, content in files.items():
            out = style_dir / name
            out.write_text(content, encoding="utf-8")
            paths.append(str(out))
        return {"ok": True, "paths": paths}

    print(profile)
    return 0


def read_outline_arg(args: argparse.Namespace) -> str | None:
    if args.outline:
        return args.outline.strip()
    if args.outline_file:
        path = Path(args.outline_file).expanduser()
        if not path.exists():
            raise NovelReaderError(f"大纲文件不存在：{path}")
        text = path.read_text(encoding="utf-8").strip()
        if not text:
            raise NovelReaderError(f"大纲文件为空：{path}")
        return text
    return None


def chunk_excerpt(chunk: dict[str, Any], max_chars: int = 400) -> str:
    text = re.sub(r"\s+", " ", chunk["text"]).strip()
    if len(text) <= max_chars:
        return text
    return text[-max_chars + 1 :] + "…"


def find_anchor_index(
    chunks: list[dict[str, Any]],
    chapter_count: int,
    summaries: dict[int, sqlite3.Row],
    after_chapter: int | None,
    after_chunk: str | None,
    outline: str | None,
) -> tuple[int, dict[str, Any], str]:
    if after_chapter is not None:
        if after_chapter < 1 or after_chapter > chapter_count:
            raise NovelReaderError(f"--after-chapter 超出范围：{after_chapter}。本书共有 {chapter_count} 章。")
        matching = [(index, chunk) for index, chunk in enumerate(chunks) if int(chunk["chapter_index"]) == after_chapter]
        if not matching:
            raise NovelReaderError(f"第 {after_chapter} 章没有可用文本块。")
        index, chunk = matching[-1]
        return index, chunk, "after_chapter"

    if after_chunk is not None:
        for index, chunk in enumerate(chunks):
            if chunk["chunk_id"] == after_chunk:
                return index, chunk, "after_chunk"
        raise NovelReaderError(f"找不到 chunk：{after_chunk}")

    if outline:
        if summaries:
            chapter = max(summaries)
            matching = [(index, chunk) for index, chunk in enumerate(chunks) if int(chunk["chapter_index"]) == chapter]
            if matching:
                index, chunk = matching[-1]
                return index, chunk, "last_summarized_chapter"
        raise NovelReaderError("只有 --outline 时，需要已有章节摘要进度；否则请指定 --after-chapter 或 --after-chunk。")

    raise NovelReaderError("请指定 --after-chapter、--after-chunk、--outline 或 --outline-file。")


def build_recent_context(chunks: list[dict[str, Any]], anchor_index: int, context_chunks: int) -> list[dict[str, Any]]:
    start = max(0, anchor_index - context_chunks + 1)
    recent = []
    total = anchor_index - start + 1
    for offset, chunk in enumerate(chunks[start : anchor_index + 1], start=1):
        recent.append(
            {
                "chunk_id": chunk["chunk_id"],
                "chapter": chunk["chapter_index"],
                "chapter_title": chunk["chapter_title"],
                "position": f"continuation-anchor-{offset - total}",
                "line_start": chunk["line_start"],
                "line_end": chunk["line_end"],
                "excerpt": chunk_excerpt(chunk, 400),
                "summary": "续写点前文片段，用于保持事件、人物状态和叙述承接。",
            }
        )
    return recent


def continuation_query(outline: str | None, recent_context: list[dict[str, Any]]) -> str:
    if outline:
        return outline
    text = " ".join(item["excerpt"] for item in recent_context[-3:])
    terms = Counter(cjk_ngrams(text)).most_common(12)
    return " ".join(term for term, _ in terms) or text[:120]


def summarize_style_for_continue(packet: dict[str, Any], scene: str | None) -> dict[str, Any]:
    stats = packet["corpus_stats"]
    profile = {
        "purpose": "原创风格迁移；只迁移节奏、叙述距离、人物声线和设定一致性，不复制原文表达。",
        "scene": scene,
        "summary_coverage_percent": packet["summary_coverage_percent"],
        "sentence_length": stats["sentence_length"],
        "paragraph_length": stats["paragraph_length"],
        "dialogue_ratio": stats["dialogue_ratio"],
        "top_terms": stats["top_terms"][:12],
        "whole_book_evidence": packet["whole_book_evidence"][:5],
        "scene_profiles": [],
    }
    for scene_profile in packet["scene_profiles"][:2]:
        profile["scene_profiles"].append(
            {
                "scene": scene_profile["scene"],
                "matched_chunks": scene_profile["matched_chunks"],
                "stats": scene_profile["stats"],
                "evidence": scene_profile["evidence"][:3],
            }
        )
    return profile


def build_constraints(packet: dict[str, Any], recent_context: list[dict[str, Any]], plot_evidence: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]] | list[str]]:
    last = recent_context[-1] if recent_context else None
    hard = [
        {
            "type": "continuity",
            "content": "续写必须承接 recent_context 的最后事件状态，不得改写已经发生的事实。",
            "evidence": [last["chunk_id"]] if last else [],
        },
        {
            "type": "setting",
            "content": "涉及人物、地点、组织、能力、时间线时，优先遵守 plot_evidence 中能定位到的原文证据。",
            "evidence": [item["chunk_id"] for item in plot_evidence[:5]],
        },
    ]
    inferred = [
        {
            "type": "character",
            "content": "人物动机、关系和隐藏信息只按证据渐进推进；证据不足处保持留白，不突然全知。",
            "evidence": [item["chunk_id"] for item in plot_evidence[:3]],
        },
        {
            "type": "style",
            "content": "迁移叙述节奏、对白功能和场景推进方式，但使用新的措辞和新的具体表达。",
            "evidence": [item["chunk_id"] for item in packet["style_evidence"].get("whole_book_evidence", [])[:3]],
        },
    ]
    uncertain = []
    if packet["warnings"]:
        uncertain.extend({"type": "warning", "content": warning, "evidence": []} for warning in packet["warnings"])
    return {
        "hard": hard,
        "inferred": inferred,
        "uncertain": uncertain,
        "copyright_boundary": [
            "不得复制原文连续表达、标志性句式、独特比喻或可识别段落结构。",
            "不得复用原作品专有设定、桥段或人物关系作为新创作的替代品。",
            "只迁移抽象技法：节奏、叙述距离、信息释放、人物声线和场景功能。",
            "不要输出“写得像某作者”的直接仿写提示词。",
        ],
    }


def build_continuation_packet(root: Path, args: argparse.Namespace) -> dict[str, Any]:
    manifest = load_manifest(root, args.book)
    chunks = fetch_all_chunks(root, args.book)
    if not chunks:
        raise NovelReaderError("本书没有可用文本块。请重新 ingest。")

    summaries = fetch_summary_rows(root, args.book)
    outline = read_outline_arg(args)
    anchor_index, anchor_chunk, mode = find_anchor_index(
        chunks,
        int(manifest["chapter_count"]),
        summaries,
        args.after_chapter,
        args.after_chunk,
        outline,
    )
    recent_context = build_recent_context(chunks, anchor_index, args.context_chunks)
    query = continuation_query(outline, recent_context)
    plot_evidence = search_book(root, args.book, query, args.evidence_top, 360, args.semantic) if query else []
    style_packet = build_style_packet(root, args.book, args.scene)
    style_evidence = summarize_style_for_continue(style_packet, args.scene)

    coverage = round(len(summaries) * 100 / max(int(manifest["chapter_count"]), 1), 2)
    warnings = []
    if coverage < 100:
        warnings.append(f"摘要覆盖率为 {coverage}%，全书级人物/伏笔/设定约束可能不完整。")
    if args.semantic and not manifest.get("embedding", {}).get("enabled"):
        warnings.append("请求了 --semantic，但本书未启用 embedding；已回退到本地 FTS/关键词检索。")
    if not plot_evidence:
        warnings.append("没有检索到额外剧情证据；续写时应更多依赖 recent_context，并降低确定性。")

    packet = {
        "ok": True,
        "schema_version": "1.0",
        "book": {
            "id": manifest["book_id"],
            "title": manifest["title"],
            "chapter_count": manifest["chapter_count"],
            "chunk_count": manifest["chunk_count"],
        },
        "continuation_goal": {
            "mode": mode if not outline else f"{mode}+outline",
            "after_chapter": args.after_chapter,
            "after_chunk": args.after_chunk,
            "anchor_chunk": anchor_chunk["chunk_id"],
            "anchor_chapter": anchor_chunk["chapter_index"],
            "anchor_chapter_title": anchor_chunk["chapter_title"],
            "outline": outline,
            "target_length": args.length,
            "target_length_hint": CONTINUATION_LENGTHS[args.length],
            "scene": args.scene,
            "query": query,
        },
        "recent_context": recent_context,
        "plot_evidence": [
            {
                "chunk_id": item["chunk_id"],
                "chapter": item["chapter_index"],
                "chapter_title": item["chapter_title"],
                "line_start": item["line_start"],
                "line_end": item["line_end"],
                "reason": "与续写位置、大纲关键词或近邻剧情相关。",
                "excerpt": item["snippet"],
                "source": item["source"],
            }
            for item in plot_evidence
        ],
        "style_evidence": style_evidence,
        "warnings": warnings,
        "draft_instructions": [
            "先阅读 recent_context，确定续写点的最后事件、人物状态和叙述视角。",
            "再阅读 plot_evidence，只把有证据的位置当作事实约束。",
            "按 continuation_goal 写新的原创正文，满足 target_length_hint。",
            "保持人物动机、时间线、设定规则和伏笔状态一致；证据不足处保持悬念或模糊处理。",
            "参考 style_evidence 的节奏和场景功能，但不要复用原文句子、独特比喻或可识别表达。",
            "正文后输出 self_checklist，逐项说明是否通过。",
        ],
        "self_checklist": [
            "剧情是否自然承接 anchor_chunk 和 recent_context？",
            "人物行为、知识范围和动机是否符合前文？",
            "设定、时间线、地点和组织关系是否与 plot_evidence 冲突？",
            "是否满足用户 outline 和目标 scene？",
            "语言节奏是否只做原创迁移，没有复制原文连续表达？",
            "是否保留未被证据确认的悬念，而不是强行解释？",
        ],
    }
    packet["constraints"] = build_constraints(packet, recent_context, packet["plot_evidence"])
    return packet


def render_continuation_pack(packet: dict[str, Any]) -> str:
    goal = packet["continuation_goal"]
    lines = [
        f"# {packet['book']['title']} 续写任务包",
        "",
        f"- book_id: `{packet['book']['id']}`",
        f"- mode: {goal['mode']}",
        f"- anchor: {goal['anchor_chunk']} / 第 {goal['anchor_chapter']} 章：{goal['anchor_chapter_title']}",
        f"- target_length: {goal['target_length']}（{goal['target_length_hint']}）",
        f"- scene: {goal['scene'] or '未指定'}",
    ]
    if goal["outline"]:
        lines.extend(["", "## 用户大纲", goal["outline"]])
    if packet["warnings"]:
        lines.extend(["", "## Warnings"])
        lines.extend(f"- {warning}" for warning in packet["warnings"])

    lines.extend(["", "## Recent Context"])
    for item in packet["recent_context"]:
        lines.append(
            f"- {item['chunk_id']} | 第 {item['chapter']} 章：{item['chapter_title']} "
            f"| 行 {item['line_start']}-{item['line_end']} | {item['excerpt']}"
        )

    lines.extend(["", "## Plot Evidence"])
    if not packet["plot_evidence"]:
        lines.append("- 未检索到额外剧情证据。")
    for item in packet["plot_evidence"]:
        lines.append(
            f"- {item['chunk_id']} | 第 {item['chapter']} 章：{item['chapter_title']} "
            f"| 行 {item['line_start']}-{item['line_end']} | {item['excerpt']}"
        )

    style = packet["style_evidence"]
    lines.extend(
        [
            "",
            "## Style Evidence",
            f"- 用途：{style['purpose']}",
            f"- 句长：平均 {style['sentence_length']['avg']}，P90 {style['sentence_length']['p90']}",
            f"- 段长：平均 {style['paragraph_length']['avg']}，P90 {style['paragraph_length']['p90']}",
            f"- 对白比例：{style['dialogue_ratio']}",
            "- 高频词场：" + ", ".join(item["term"] for item in style["top_terms"][:10]),
        ]
    )
    for scene in style["scene_profiles"]:
        lines.append(f"- 场景 {scene['scene']}：匹配块 {scene['matched_chunks']}，对白比例 {scene['stats']['dialogue_ratio']}")

    lines.extend(["", "## Constraints"])
    for level in ("hard", "inferred", "uncertain"):
        lines.append(f"### {level}")
        items = packet["constraints"][level]
        if not items:
            lines.append("- 无。")
        for item in items:
            evidence = ", ".join(item.get("evidence", []))
            suffix = f" 证据：{evidence}" if evidence else ""
            lines.append(f"- [{item['type']}] {item['content']}{suffix}")
    lines.append("### copyright_boundary")
    lines.extend(f"- {item}" for item in packet["constraints"]["copyright_boundary"])

    lines.extend(["", "## Draft Instructions"])
    lines.extend(f"- {item}" for item in packet["draft_instructions"])
    lines.extend(["", "## Self Checklist"])
    lines.extend(f"- {item}" for item in packet["self_checklist"])
    return "\n".join(lines).rstrip() + "\n"


def continuation_label(goal: dict[str, Any]) -> str:
    if goal["after_chapter"]:
        return f"after-chapter-{goal['after_chapter']}"
    if goal["after_chunk"]:
        return f"after-{goal['after_chunk']}"
    return "outline"


def write_continuation_pack(root: Path, book_id: str, packet: dict[str, Any]) -> list[str]:
    target = book_dir(root, book_id) / "continuations"
    target.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    label = continuation_label(packet["continuation_goal"])
    markdown = render_continuation_pack(packet)
    json_text = json.dumps(packet, ensure_ascii=False, indent=2) + "\n"
    paths = []
    for path, content in (
        (target / f"{stamp}-{label}.json", json_text),
        (target / f"{stamp}-{label}.md", markdown),
        (target / "continuation-pack-latest.json", json_text),
        (target / "continuation-pack-latest.md", markdown),
    ):
        path.write_text(content, encoding="utf-8")
        paths.append(str(path))
    return paths


def command_continue(args: argparse.Namespace) -> int:
    if args.scene and args.scene not in STYLE_SCENES:
        raise NovelReaderError("--scene 只支持：战斗、悬疑、感情、日常、说明。")
    if args.context_chunks < 1:
        raise NovelReaderError("--context-chunks 必须大于 0。")
    if args.evidence_top < 1:
        raise NovelReaderError("--evidence-top 必须大于 0。")
    root = storage_root(args)
    require_full_scope(root, args.book, "continue", args, args.after_chapter)
    packet = build_continuation_packet(root, args)
    if args.write:
        packet["output_paths"] = write_continuation_pack(root, args.book, packet)
        if args.json:
            return packet
        return {"ok": True, "paths": packet["output_paths"]}
    if args.json:
        return packet
    print(render_continuation_pack(packet))
    return 0


def command_predict(args: argparse.Namespace) -> int:
    if args.top < 1:
        raise NovelReaderError("--top 必须大于 0。")
    if args.context_chunks < 1:
        raise NovelReaderError("--context-chunks 必须大于 0。")
    root = storage_root(args)
    if args.scope_mode == "full":
        ok, payload = full_scope_guard(
            root,
            args.book,
            "predict",
            args.anchor_chapter,
            getattr(args, "allow_unfinalized", False),
            getattr(args, "session_id", None),
        )
        if not ok:
            if args.json:
                raise NovelReaderJsonError(payload)
            raise NovelReaderError(payload.get("error", {}).get("message") or payload.get("reason") or "Full-scope prediction is not allowed.")
    use_llm = bool(getattr(args, "llm", False))
    packet = build_prediction_packet(root, args.book, args, use_llm=use_llm)
    if args.write:
        packet["output_paths"] = write_prediction_packet(root, args.book, packet)
    if args.json:
        return packet
    print(render_prediction_packet(packet))
    return 0


def command_embed(args: argparse.Namespace) -> int:
    root = storage_root(args)
    manifest = load_manifest(root, args.book)
    provider = args.provider
    api_key, base_url, model = resolve_embedding_config(args.model)
    if not api_key:
        print_json(
            {
                "ok": False,
                "configured": False,
                "message": "未发现可用 embedding 服务。请先启动本地 Qwen，或配置 NOVEL_READER_EMBED_*。核心本地检索仍可使用。",
            }
        )
        return 2
    os.environ["NOVEL_READER_EMBED_API_KEY"] = api_key
    os.environ["NOVEL_READER_EMBED_BASE_URL"] = base_url
    os.environ["NOVEL_READER_EMBED_MODEL"] = model

    con = open_db(root, args.book)
    try:
        rows = list(con.execute("SELECT chunk_id, text FROM chunks ORDER BY chapter_index, chunk_index"))
        # Resume marker (audit P-7): chunks that already have an embedding row
        # for the current (provider, model) pair are skipped, so re-running
        # embed after an interruption continues where it stopped. Rows for
        # other provider/model pairs are re-embedded via the ON CONFLICT
        # upsert below.
        already_embedded = {
            row["chunk_id"]
            for row in con.execute("SELECT chunk_id FROM embeddings WHERE provider = ? AND model = ?", (provider, model))
        }
        rows = [row for row in rows if row["chunk_id"] not in already_embedded]
        if args.limit:
            rows = rows[: args.limit]
        done = 0
        for i in range(0, len(rows), args.batch_size):
            batch = rows[i : i + args.batch_size]
            vectors = embed_texts([row["text"][: args.max_chars] for row in batch], provider, model)
            con.executemany(
                """
                INSERT INTO embeddings (chunk_id, provider, model, vector_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chunk_id) DO UPDATE SET
                  provider = excluded.provider,
                  model = excluded.model,
                  vector_json = excluded.vector_json,
                  updated_at = excluded.updated_at
                """,
                [
                    (row["chunk_id"], provider, model, json.dumps(vector), now_iso())
                    for row, vector in zip(batch, vectors)
                ],
            )
            con.commit()
            done += len(batch)
            if not args.quiet:
                print(f"embedded {done}/{len(rows)}", file=sys.stderr)
    finally:
        con.close()

    manifest["embedding"] = {
        "enabled": True,
        "provider": provider,
        "model": model,
        # Total coverage for this provider/model pair: rows that were already
        # present before this run plus the ones embedded now.
        "chunk_count": done + len(already_embedded),
        "updated_at": now_iso(),
    }
    save_manifest(root, manifest)
    return {"ok": True, "provider": provider, "model": model, "chunks": done}


def command_output(func: Any, args: argparse.Namespace) -> tuple[int, Any]:
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            result = func(args)
    except NovelReaderJsonError as exc:
        return exc.return_code, exc.payload
    if isinstance(result, (dict, list)):
        return 0, result
    if result is None:
        return 0, {}
    code = int(result)
    text = buffer.getvalue().strip()
    if not text:
        return code, {}
    try:
        return code, json.loads(text)
    except json.JSONDecodeError:
        return code, {"text": text}


def do_unknown_response(route: IntentResult, as_json: bool) -> int:
    advice = {
        "ok": False,
        "route": route.to_dict(),
        "message": "无法判断需求。请尝试描述为：查看状态、读取第 N 章、搜索某剧情、问某问题、梳理剧情、生成地图、写作分析、风格分析、续写、建立语义索引。",
        "examples": [
            'novel-reader do <book> "这本书现在读到哪了"',
            'novel-reader do <book> "找一下小舞献祭"',
            'novel-reader do <book> "接第12章后面续写，短一点，偏悬疑"',
        ],
    }
    if as_json:
        print_json(advice)
    else:
        print(advice["message"])
        for example in advice["examples"]:
            print(f"- {example}")
    return 0


def route_namespace(args: argparse.Namespace, route: IntentResult) -> tuple[Any | None, argparse.Namespace | None]:
    suggested = dict(route.suggested_args)
    top = args.top or 8
    scene = args.scene or suggested.get("scene")
    length = args.length or suggested.get("length") or "medium"
    after_chapter = args.after_chapter if args.after_chapter is not None else suggested.get("after_chapter")
    after_chunk = args.after_chunk or suggested.get("chunk")
    chapter = suggested.get("chapter")
    chunk = suggested.get("chunk")
    query = suggested.get("query") or suggested.get("question") or suggested.get("outline") or clean_do_request(args.request)

    common = {"store": args.store, "book": args.book}
    scope = args.scope or suggested.get("scope") or "partial"
    if route.intent == "status":
        return command_status, argparse.Namespace(**common, json=args.json)
    if route.intent == "read":
        if not chapter and not chunk:
            return None, None
        return command_read, argparse.Namespace(**common, chapter=chapter, chunk=chunk, limit_chars=None, json=args.json)
    if route.intent == "search":
        return command_search, argparse.Namespace(
            **common,
            query=query,
            top=top,
            context_chars=360,
            semantic=args.semantic,
            json=args.json,
        )
    if route.intent == "ask":
        return command_ask, argparse.Namespace(
            **common,
            question=suggested.get("question") or query,
            top=top,
            context_chars=500,
            semantic=args.semantic,
            json=args.json,
        )
    if route.intent == "outline":
        return command_outline, argparse.Namespace(**common, write=args.write, json=args.json, scope=scope, allow_unfinalized=False)
    if route.intent == "map":
        return command_map, argparse.Namespace(**common, scope=scope, allow_unfinalized=False)
    if route.intent == "analyze":
        return command_analyze, argparse.Namespace(**common, scope=scope, allow_unfinalized=False, json=args.json)
    if route.intent == "style":
        return command_style, argparse.Namespace(**common, scene=scene, write=args.write, json=args.json, scope=scope, allow_unfinalized=False)
    if route.intent == "continue":
        return command_continue, argparse.Namespace(
            **common,
            after_chapter=after_chapter,
            after_chunk=after_chunk,
            outline=suggested.get("outline"),
            outline_file=None,
            semantic=args.semantic,
            scene=scene,
            length=length,
            context_chunks=5,
            evidence_top=top,
            write=args.write,
            json=args.json,
            scope=scope,
            allow_unfinalized=False,
        )
    if route.intent == "predict":
        return command_predict, argparse.Namespace(
            **common,
            question=suggested.get("question") or query,
            scope=suggested.get("prediction_scope") or "general",
            horizon="next-arc",
            anchor_chapter=after_chapter,
            anchor_chunk=after_chunk,
            top=top,
            context_chunks=5,
            semantic=args.semantic,
            write=args.write,
            json=args.json,
            scope_mode=scope,
            session_id=None,
            allow_unfinalized=False,
        )
    if route.intent == "embed":
        return command_embed, argparse.Namespace(
            **common,
            provider="openai-compatible",
            model=None,
            batch_size=16,
            max_chars=2500,
            limit=None,
            quiet=False,
        )
    return None, None


def clean_do_request(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def command_do(args: argparse.Namespace) -> int:
    route = classify_request(args.request)
    if route.intent == "unknown":
        return do_unknown_response(route, args.json)

    func, routed_args = route_namespace(args, route)
    if func is None or routed_args is None:
        fallback = IntentResult(
            intent="unknown",
            confidence=route.confidence,
            reason=f"{route.reason}; missing required routing argument",
            suggested_args=route.suggested_args,
        )
        return do_unknown_response(fallback, args.json)

    if args.json:
        code, payload = command_output(func, routed_args)
        if code != 0 and isinstance(payload, dict) and "error" in payload:
            print_json({"ok": False, "route": route.to_dict(), "error": payload["error"]})
            return code
        if code != 0:
            print_json({"ok": False, "route": route.to_dict(), "payload": payload})
            return code
        return {"ok": True, "route": route.to_dict(), "payload": payload}
    result = func(routed_args)
    if isinstance(result, (dict, list)):
        print_json(result)
        return 0
    if result is None:
        return 0
    return int(result)


def build_prose_generation_prompt(packet: dict[str, Any]) -> str:
    goal = packet["continuation_goal"]
    if goal.get("after_chunk"):
        anchor = goal["after_chunk"]
    elif goal.get("after_chapter"):
        anchor = f"第 {goal['after_chapter']} 章之后"
    else:
        anchor = "当前续写点"
    return "\n".join(
        [
            "你将根据 novel-reader continuation package 写原创续写正文。",
            f"续写位置：{anchor}",
            f"目标长度：{goal.get('target_length')}（{goal.get('target_length_hint')}）",
            f"场景倾向：{goal.get('scene') or '未指定'}",
            f"用户大纲：{goal.get('outline') or '未指定'}",
            "",
            "写作要求：",
            "1. 先阅读 recent_context、plot_evidence、style_evidence、constraints。",
            "2. 只把有证据的位置当作事实约束；证据不足处保持悬念或模糊处理。",
            "3. 保持人物动机、时间线、地点、设定和伏笔状态一致。",
            "4. 只能迁移抽象风格特征，不得复制原文连续表达、独特比喻或可识别段落。",
            "5. 输出原创正文后，附 self_checklist 并逐项说明是否通过。",
        ]
    )


def command_write_next(args: argparse.Namespace) -> int:
    if args.scene and args.scene not in STYLE_SCENES:
        raise NovelReaderError("--scene 只支持：战斗、悬疑、感情、日常、说明。")
    root = storage_root(args)
    require_full_scope(root, args.book, "continue", args, args.after_chapter)
    continuation_args = argparse.Namespace(
        store=args.store,
        book=args.book,
        after_chapter=args.after_chapter,
        after_chunk=args.after_chunk,
        outline=args.outline,
        outline_file=args.outline_file,
        semantic=False,
        scene=args.scene,
        length=args.length,
        context_chunks=5,
        evidence_top=8,
    )
    packet = build_continuation_packet(root, continuation_args)
    packet["prose_generation_prompt"] = build_prose_generation_prompt(packet)
    if args.json:
        return {"ok": True, "package": packet, "prose_generation_prompt": packet["prose_generation_prompt"]}
    print(render_continuation_pack(packet))
    print("\n## Prose Generation Prompt")
    print(packet["prose_generation_prompt"])
    return 0


def command_list(args: argparse.Namespace) -> int:
    root = storage_root(args)
    books = []
    if root.exists():
        for path in sorted(root.iterdir()):
            manifest_file = path / "manifest.json"
            if manifest_file.exists():
                books.append(json.loads(manifest_file.read_text(encoding="utf-8")))
    if args.json:
        return books
    for book in books:
        print(f"{book['book_id']}\t{book['title']}\t{book['chapter_count']} chapters")
    return 0


def selection_path(root: Path) -> Path:
    return root / "selection.json"


def command_select(args: argparse.Namespace) -> int:
    root = storage_root(args)
    if args.book:
        manifest = load_manifest(root, args.book)
        path = selection_path(root)
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "book_id": manifest["book_id"],
            "title": manifest["title"],
            "selected_at": now_iso(),
        }
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"ok": True, "selected": data, "path": str(path)}

    path = selection_path(root)
    if not path.exists():
        return {"ok": True, "selected": None}
    print(path.read_text(encoding="utf-8").strip())
    return 0


# ── doctor: health check ─────────────────────────────────
def _doctor_check(name: str, ok: bool, message: str, severity: str) -> dict[str, Any]:
    return {"name": name, "ok": bool(ok), "message": message, "severity": severity}


def _check_python_version() -> dict[str, Any]:
    info = sys.version_info
    version_str = f"{info.major}.{info.minor}.{info.micro}"
    ok = info >= (3, 9)
    severity = "info" if ok else "error"
    msg = f"Python {version_str}" + ("" if ok else " (要求 >=3.9)")
    return _doctor_check("python_version", ok, msg, severity)


def _check_store_writable(root: Path) -> dict[str, Any]:
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".doctor-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return _doctor_check("store_writable", True, str(root), "info")
    except OSError as exc:
        return _doctor_check("store_writable", False, f"{root}: {exc}", "error")


def _check_sqlite_fts5() -> dict[str, Any]:
    try:
        con = sqlite3.connect(":memory:")
        try:
            con.execute("CREATE VIRTUAL TABLE t USING fts5(text)")
            con.execute("INSERT INTO t(text) VALUES ('hello')")
            row = con.execute("SELECT text FROM t WHERE t MATCH 'hello'").fetchone()
            ok = row is not None and row[0] == "hello"
        finally:
            con.close()
        return _doctor_check(
            "sqlite_fts5",
            ok,
            "SQLite FTS5 available" if ok else "SQLite FTS5 not available",
            "info" if ok else "error",
        )
    except sqlite3.Error as exc:
        return _doctor_check("sqlite_fts5", False, f"sqlite error: {exc}", "error")


def _check_flask_installed() -> dict[str, Any]:
    try:
        from importlib.metadata import PackageNotFoundError, version

        try:
            flask_version = version("flask")
        except PackageNotFoundError:
            flask_version = "unknown"
        # E2E defect 10: flask.__version__ emits a DeprecationWarning on
        # every doctor run; importlib.metadata is the supported interface.
        return _doctor_check("flask_installed", True, f"flask {flask_version}", "info")
    except ImportError as exc:
        return _doctor_check("flask_installed", False, f"flask not installed: {exc}", "warn")


def _check_claude_cli() -> dict[str, Any]:
    found = shutil.which("claude")
    if found:
        return _doctor_check("claude_cli", True, found, "info")
    return _doctor_check(
        "claude_cli",
        False,
        "claude CLI not found in PATH (predict --llm will fall back to template)",
        "warn",
    )


def _check_embedding_env() -> dict[str, Any]:
    base_url = os.environ.get("NOVEL_READER_EMBED_BASE_URL", "").strip()
    if base_url:
        return _doctor_check(
            "embedding_env",
            True,
            f"NOVEL_READER_EMBED_BASE_URL={base_url}",
            "info",
        )
    return _doctor_check(
        "embedding_env",
        False,
        "NOVEL_READER_EMBED_BASE_URL not set (semantic search will auto-discover local Qwen or fall back)",
        "warn",
    )


def _check_embedding_health() -> dict[str, Any]:
    try:
        health = discover_local_qwen_embedding()
        if health:
            return _doctor_check(
                "embedding_health",
                True,
                f"local embedding at 127.0.0.1:{health.get('port', '?')} model={health.get('model', '?')}",
                "info",
            )
        return _doctor_check(
            "embedding_health",
            False,
            "no local Qwen embedding detected on 8081-8085",
            "warn",
        )
    except Exception as exc:  # noqa: BLE001 - doctor must never crash
        return _doctor_check("embedding_health", False, f"probe failed: {exc}", "warn")


def _check_vector_backend() -> dict[str, Any]:
    return _doctor_check(
        "vector_backend",
        True,
        "sqlite_cosine (local Python cosine over SQLite-stored vectors)",
        "info",
    )


def _check_embedding_dependencies() -> dict[str, Any]:
    """Check whether the optional embedding extras are importable."""
    missing: list[str] = []
    for mod in ("fastapi", "uvicorn", "sentence_transformers", "torch"):
        try:
            __import__(mod)
        except ImportError:
            missing.append(mod)
    if not missing:
        return _doctor_check(
            "embedding_dependencies",
            True,
            "all embedding extras (fastapi/uvicorn/sentence-transformers/torch) importable",
            "info",
        )
    return _doctor_check(
        "embedding_dependencies",
        False,
        f"missing: {', '.join(missing)}. Install with: pip install -e .[embedding]",
        "warn",
    )


def run_doctor(root: Path) -> dict[str, Any]:
    """Run all doctor checks. Never raises."""
    checks: list[dict[str, Any]] = [
        _check_python_version(),
        _check_store_writable(root),
        _check_sqlite_fts5(),
        _check_flask_installed(),
        _check_claude_cli(),
        _check_embedding_env(),
        _check_embedding_health(),
        _check_vector_backend(),
        _check_embedding_dependencies(),
    ]
    overall_ok = not any(c["severity"] == "error" and not c["ok"] for c in checks)
    return {"ok": overall_ok, "checks": checks}


def command_doctor(args: argparse.Namespace) -> int:
    root = storage_root(args)
    report = run_doctor(root)
    if args.json:
        return report
    print(f"novel-reader doctor — {report['checks'].__len__()} checks")
    for c in report["checks"]:
        mark = "OK " if c["ok"] else "FAIL"
        sev = c["severity"].upper()
        print(f"  [{mark}][{sev}] {c['name']}: {c['message']}")
    print(f"\noverall: {'OK' if report['ok'] else 'ISSUES'}")
    return 0 if report["ok"] else 0  # doctor never exits non-zero; warnings are not failures


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="novel-reader",
        description="Read, index, outline, ask about, and analyze long TXT/Markdown novels.",
    )
    parser.add_argument("--store", help="索引目录，默认当前目录下 .novel-reader，也可用 NOVEL_READER_HOME。")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ingest", help="导入 TXT/Markdown 小说并建立索引。")
    p.add_argument("file")
    p.add_argument("--title")
    p.add_argument("--book-id")
    p.add_argument("--chunk-chars", type=int, default=DEFAULT_CHUNK_CHARS)
    p.add_argument("--overlap-chars", type=int, default=DEFAULT_OVERLAP_CHARS)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=command_ingest)

    p = sub.add_parser("list", help="列出已导入书籍。")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_list)

    p = sub.add_parser("select", help="选择或查看当前默认书籍。")
    p.add_argument("book", nargs="?", help="要设为当前默认书籍的 book_id；省略则查看当前选择。")
    p.set_defaults(func=command_select)

    p = sub.add_parser("status", help="查看阅读进度、摘要覆盖率和索引状态。")
    p.add_argument("book")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_status)

    p = sub.add_parser("read", help="按章节或块读取原文。")
    p.add_argument("book")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--chapter", type=int)
    group.add_argument("--chunk")
    p.add_argument("--limit-chars", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_read)

    p = sub.add_parser("search", help="检索原文片段。")
    p.add_argument("book")
    p.add_argument("query")
    p.add_argument("--top", type=int, default=8)
    p.add_argument("--context-chars", type=int, default=360)
    p.add_argument("--semantic", action="store_true", help="使用已建立的 embedding 索引。")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_search)

    p = sub.add_parser("ask", help="生成带证据的情节问答包。")
    p.add_argument("book")
    p.add_argument("question")
    p.add_argument("--top", type=int, default=8)
    p.add_argument("--context-chars", type=int, default=500)
    p.add_argument("--semantic", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_ask)

    p = sub.add_parser("note", help="记录模型生成的章节摘要，用于覆盖率与全书地图。")
    p.add_argument("book")
    p.add_argument("--chapter", type=int, required=True)
    source = p.add_mutually_exclusive_group()
    source.add_argument("--text")
    source.add_argument("--file")
    p.set_defaults(func=command_note)

    p = sub.add_parser("read-session", help="Create a governed full-book reading session.")
    p.add_argument("book")
    p.add_argument("--goal", choices=("full",), default="full")
    p.add_argument("--mode", choices=("survey", "balanced", "deep"), default="balanced")
    p.add_argument("--deep-ratio", type=float, default=0.25)
    p.add_argument("--query")
    p.add_argument("--focus-chapter", type=int)
    p.add_argument("--after-chapter", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_read_session)

    p = sub.add_parser("read-next", help="Return the next required chapter batch for a reading session.")
    p.add_argument("session_id")
    p.add_argument("--batch-chapters", type=int, default=1)
    p.add_argument("--chapter", type=int)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_read_next)

    p = sub.add_parser("submit-note", help="Submit and validate a governed chapter note.")
    p.add_argument("session_id")
    p.add_argument("--chapter", type=int, required=True)
    source = p.add_mutually_exclusive_group()
    source.add_argument("--text")
    source.add_argument("--file")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_submit_note)

    p = sub.add_parser("reading-status", help="Show governed reading-session coverage.")
    p.add_argument("session_id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_reading_status)

    p = sub.add_parser("finalize-reading", help="Finalize a reading session once required levels are complete.")
    p.add_argument("session_id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_finalize_reading)

    p = sub.add_parser("outline", help="汇总章节摘要，生成情节梳理草案。")
    p.add_argument("book")
    p.add_argument("--write", action="store_true", help="写入 maps/outline.md，否则输出到终端。")
    p.add_argument("--scope", choices=("partial", "full"), default="partial")
    p.add_argument("--allow-unfinalized", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_outline)

    p = sub.add_parser("map", help="生成全书地图草案。")
    p.add_argument("book")
    p.add_argument("--scope", choices=("partial", "full"), default="partial")
    p.add_argument("--allow-unfinalized", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_map)

    p = sub.add_parser("analyze", help="生成写作分析报告草案。")
    p.add_argument("book")
    p.add_argument("--scope", choices=("partial", "full"), default="partial")
    p.add_argument("--allow-unfinalized", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=command_analyze)

    p = sub.add_parser("style", help="Distill language style evidence and original-writing guidance.")
    p.add_argument("book")
    p.add_argument("--scene", choices=STYLE_SCENES, help="Focus on one scene type: 战斗、悬疑、感情、日常、说明.")
    p.add_argument("--write", action="store_true", help="Write style artifacts under styles/.")
    p.add_argument("--json", action="store_true", help="Return a structured evidence packet.")
    p.add_argument("--scope", choices=("partial", "full"), default="partial")
    p.add_argument("--allow-unfinalized", action="store_true")
    p.set_defaults(func=command_style)

    p = sub.add_parser("predict", help="Build an evidence-grounded future-plot prediction packet without generating prose.")
    p.add_argument("book")
    p.add_argument("question", nargs="?", default=None)
    p.add_argument("--scope", choices=("general", "next-arc", "character", "foreshadowing", "ending"), default="general")
    p.add_argument("--horizon", choices=("next-3-chapters", "next-arc", "ending"), default="next-arc")
    p.add_argument("--anchor-chapter", type=int)
    p.add_argument("--anchor-chunk")
    p.add_argument("--top", type=int, default=8)
    p.add_argument("--context-chunks", type=int, default=5)
    p.add_argument("--semantic", action="store_true")
    p.add_argument("--llm", action="store_true", help="使用 LLM (claude CLI) 生成深度预测，而非模板填充。")
    p.add_argument("--write", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--scope-mode", choices=("partial", "full"), default="partial")
    p.add_argument("--session-id")
    p.add_argument("--allow-unfinalized", action="store_true")
    p.set_defaults(func=command_predict)

    p = sub.add_parser("continue", help="Build a continuation writing package without generating prose.")
    p.add_argument("book")
    anchor = p.add_mutually_exclusive_group()
    anchor.add_argument("--after-chapter", type=int, help="Continue after the end of this chapter.")
    anchor.add_argument("--after-chunk", help="Continue after this chunk id, such as c0001-001.")
    outline = p.add_mutually_exclusive_group()
    outline.add_argument("--outline", help="User-provided continuation outline.")
    outline.add_argument("--outline-file", help="Read continuation outline from a UTF-8 text/Markdown file.")
    p.add_argument("--semantic", action="store_true", help="Use embedding search when the book has an embedding index.")
    p.add_argument("--scene", choices=STYLE_SCENES, help="Focus style evidence on one scene type.")
    p.add_argument("--length", choices=tuple(CONTINUATION_LENGTHS), default="medium")
    p.add_argument("--context-chunks", type=int, default=5)
    p.add_argument("--evidence-top", type=int, default=8)
    p.add_argument("--write", action="store_true", help="Write JSON/Markdown continuation packs under continuations/.")
    p.add_argument("--json", action="store_true", help="Return a structured continuation package.")
    p.add_argument("--scope", choices=("partial", "full"), default="partial")
    p.add_argument("--allow-unfinalized", action="store_true")
    p.set_defaults(func=command_continue)

    p = sub.add_parser("do", help="Natural-language unified entrypoint for common novel-reader tasks.")
    p.add_argument("book")
    p.add_argument("request")
    p.add_argument("--json", action="store_true")
    p.add_argument("--semantic", action="store_true")
    p.add_argument("--write", action="store_true")
    p.add_argument("--after-chapter", type=int)
    p.add_argument("--after-chunk")
    p.add_argument("--scene", choices=STYLE_SCENES)
    p.add_argument("--length", choices=tuple(CONTINUATION_LENGTHS), default=None)
    p.add_argument("--top", type=int)
    p.add_argument("--scope", choices=("partial", "full"), default=None)
    p.set_defaults(func=command_do)

    p = sub.add_parser("write-next", help="Build a continuation package plus an agent prose-generation prompt.")
    p.add_argument("book")
    anchor = p.add_mutually_exclusive_group()
    anchor.add_argument("--after-chapter", type=int, help="Continue after the end of this chapter.")
    anchor.add_argument("--after-chunk", help="Continue after this chunk id, such as c0001-001.")
    outline = p.add_mutually_exclusive_group()
    outline.add_argument("--outline", help="User-provided continuation outline.")
    outline.add_argument("--outline-file", help="Read continuation outline from a UTF-8 text/Markdown file.")
    p.add_argument("--scene", choices=STYLE_SCENES)
    p.add_argument("--length", choices=tuple(CONTINUATION_LENGTHS), default="medium")
    p.add_argument("--json", action="store_true")
    p.add_argument("--scope", choices=("partial", "full"), default="partial")
    p.add_argument("--allow-unfinalized", action="store_true")
    p.set_defaults(func=command_write_next)

    p = sub.add_parser("embed", help="可选：用 openai-compatible embedding 增强语义检索。")
    p.add_argument("book")
    p.add_argument("--provider", default="openai-compatible")
    p.add_argument("--model")
    p.add_argument("--batch-size", type=int, default=16)
    p.add_argument("--max-chars", type=int, default=2500)
    p.add_argument("--limit", type=int, help="调试用：只处理前 N 个块。")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=command_embed)

    p = sub.add_parser("doctor", help="健康检查：Python / SQLite FTS5 / Flask / claude CLI / embedding 依赖。")
    p.add_argument("--json", action="store_true", help="输出 JSON 格式。")
    p.set_defaults(func=command_doctor)

    return parser


def dispatch_command(args: argparse.Namespace) -> int:
    """Execute the argparse-bound command and translate its return value.

    Supported return types from ``command_*`` functions:
    - ``dict``: structured result. ``print_json`` it and return 0.
    - ``int``: exit code with no JSON output (e.g. text-mode commands).
    - ``None``: treat as success with no output, return 0.

    This helper lets ``command_*`` functions return structured data instead of
    printing to stdout themselves, so web_app and tests can call them directly
    without ``redirect_stdout`` capture.
    """
    result = args.func(args)
    if isinstance(result, (dict, list)):
        print_json(result)
        return 0
    if result is None:
        return 0
    return int(result)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return dispatch_command(args)
    except NovelReaderJsonError as exc:
        print_json(exc.payload)
        return exc.return_code
    except UnicodeEncodeError as exc:
        # E2E defect 11 (risk): stock cp936 Windows consoles cannot encode
        # every character in a novel; fail with guidance instead of a
        # traceback. NOTE: must precede the ValueError clause —
        # UnicodeEncodeError is one of its subclasses.
        print(
            f"novel-reader: 当前控制台编码无法输出部分字符（{exc.reason}）。"
            "请在 UTF-8 终端运行（chcp 65001），或加 --json 将结果重定向到文件。",
            file=sys.stderr,
        )
        return 1
    except (NovelReaderError, ValueError) as exc:
        print(f"novel-reader: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
