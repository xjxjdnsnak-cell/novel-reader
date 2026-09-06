"""Style/statistics pure functions extracted from cli.py (audit A-arch).

Everything here is side-effect-free text analysis or report rendering for
the style domain; cli.py re-exports the names for backwards compatibility.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Iterable

STYLE_SCENES = ("战斗", "悬疑", "感情", "日常", "说明")

STYLE_SCENE_KEYWORDS = {
    "战斗": ("打", "杀", "剑", "刀", "枪", "拳", "血", "冲", "斩", "攻", "退", "闪", "吼", "痛", "伤", "爆", "轰", "敌", "战"),
    "悬疑": ("疑", "谜", "秘密", "线索", "尸", "血迹", "失踪", "黑暗", "门后", "发现", "真相", "证据", "不对", "奇怪", "阴影"),
    "感情": ("心", "泪", "笑", "爱", "喜欢", "恨", "抱", "吻", "沉默", "温柔", "想念", "疼", "舍不得", "眼眶", "颤"),
    "日常": ("吃", "饭", "茶", "街", "屋", "房", "早晨", "晚上", "买", "走", "坐", "睡", "闲聊", "厨房", "衣"),
    "说明": ("因为", "所以", "规则", "设定", "能力", "系统", "世界", "历史", "组织", "等级", "解释", "意味着", "按照", "必须", "可以"),
}



def first_lines(text: str, max_chars: int = 600) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 1] + "…"


def percentile(values: list[int], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(int((len(ordered) - 1) * ratio), len(ordered) - 1)
    return float(ordered[index])


STYLE_PUNCTUATION_CHARS = "，。！？；：、“”‘’（）《》—…,.!?;:\"'()"
SENTENCE_SPLIT_PATTERN = re.compile(r"(?<=[。！？!?；;…])")
DIALOGUE_QUOTE_PATTERNS = [
    re.compile(r"“([^”]{1,240})”"),
    re.compile(r"「([^」]{1,240})」"),
    re.compile(r"『([^』]{1,240})』"),
    re.compile(r'"([^"\n]{1,240})"'),
]
DIALOGUE_LINE_PATTERN = re.compile(r"(：|:)\s*[“\"「『]?")

# Number of distinct n-grams kept by the streaming style stats accumulator;
# the Counter is pruned back to this many entries after every chunk (audit P-3).
STYLE_NGRAM_TOP_K = 5000


def split_sentences(text: str) -> list[str]:
    parts = SENTENCE_SPLIT_PATTERN.split(text)
    return [part.strip() for part in parts if part.strip()]


def split_paragraphs(text: str) -> list[str]:
    paragraphs = re.split(r"\n\s*\n+", text)
    return [re.sub(r"\s+", " ", part).strip() for part in paragraphs if part.strip()]


def _dialogue_char_total(text: str) -> int:
    """Unclamped dialogue character count (see :func:`dialogue_char_count`).

    Quote-enclosed characters and dialogue-line characters are counted
    disjointly (E2E defect 8): a line like 操大怒曰：「…」 used to contribute
    its quote characters twice, inflating dialogue_ratio above 1.
    """
    quote_spans: list[tuple[int, int]] = []
    total = 0
    for pattern in DIALOGUE_QUOTE_PATTERNS:
        for match in pattern.finditer(text):
            quote_spans.append((match.start(1), match.end(1)))
            total += len(match.group(1))

    for line_match in re.finditer(r"[^\n]+", text):
        line = line_match.group(0)
        if not DIALOGUE_LINE_PATTERN.search(line):
            continue
        line_start = line_match.start()
        outside_quotes = sum(
            1
            for offset in range(len(line))
            if not any(start <= line_start + offset < end for start, end in quote_spans)
        )
        total += min(outside_quotes, 160)
    return total


def dialogue_char_count(text: str) -> int:
    total = _dialogue_char_total(text)
    return min(total, len(text))


def clean_excerpt(text: str, max_chars: int = 96) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 1] + "…"


def excerpt_near_keywords(text: str, keywords: Iterable[str], max_chars: int = 96) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    lower = compact.lower()
    pos = -1
    for keyword in keywords:
        found = lower.find(keyword.lower())
        if found >= 0:
            pos = found
            break
    if pos < 0:
        return clean_excerpt(compact, max_chars)
    start = max(pos - max_chars // 2, 0)
    end = min(start + max_chars, len(compact))
    start = max(end - max_chars, 0)
    return clean_excerpt(compact[start:end], max_chars)


def cjk_ngrams(text: str, min_len: int = 2, max_len: int = 4) -> Iterable[str]:
    compact = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", text)
    stop = {
        "他们", "她们", "我们", "你们", "自己", "这个", "那个", "什么", "一个", "没有", "不是", "还是",
        "只是", "已经", "因为", "所以", "然后", "这样", "那样", "起来", "下去", "过去", "出来",
    }
    for segment in compact.split():
        if re.fullmatch(r"[\u4e00-\u9fff]+", segment):
            limit = min(max_len, len(segment))
            for size in range(min_len, limit + 1):
                for i in range(0, len(segment) - size + 1):
                    token = segment[i : i + size]
                    if token not in stop:
                        yield token
        elif len(segment) >= 3:
            token = segment.lower()
            if token not in stop and not token.isdigit():
                yield token


def _finalize_text_stats(
    chars: int,
    sentence_lengths: list[int],
    paragraph_lengths: list[int],
    punctuation: Counter,
    dialogue_chars: int,
    ngrams: Counter,
) -> dict[str, Any]:
    """Build the ``text_stats`` payload from accumulated raw statistics.

    Shared by :func:`text_stats` (whole-text input) and the streaming
    accumulator used by :func:`build_style_packet` so both produce the exact
    same payload shape (audit P-3).
    """
    total_chars = max(chars, 1)
    return {
        "chars": chars,
        "sentences": len(sentence_lengths),
        "paragraphs": len(paragraph_lengths),
        "sentence_length": {
            "avg": round(sum(sentence_lengths) / max(len(sentence_lengths), 1), 2),
            "median": round(percentile(sentence_lengths, 0.5), 2),
            "p90": round(percentile(sentence_lengths, 0.9), 2),
            "short_ratio": round(sum(1 for item in sentence_lengths if item <= 18) / max(len(sentence_lengths), 1), 3),
            "long_ratio": round(sum(1 for item in sentence_lengths if item >= 60) / max(len(sentence_lengths), 1), 3),
        },
        "paragraph_length": {
            "avg": round(sum(paragraph_lengths) / max(len(paragraph_lengths), 1), 2),
            "median": round(percentile(paragraph_lengths, 0.5), 2),
            "p90": round(percentile(paragraph_lengths, 0.9), 2),
        },
        "dialogue_ratio": round(min(dialogue_chars, chars) / total_chars, 3),
        "punctuation_per_1k": {key: round(value * 1000 / total_chars, 2) for key, value in punctuation.most_common(12)},
        "top_terms": [{"term": term, "count": count} for term, count in ngrams.most_common(20)],
    }


class StyleStatsAccumulator:
    """Stream chunk texts through the style statistics one chunk at a time.

    Replaces the previous ``text_stats("\\n\\n".join(...))`` over the whole
    book, which materialized the full corpus plus every sentence/paragraph
    list and a multi-million-entry n-gram Counter at once (audit P-3). Each
    chunk is processed independently and only aggregated statistics are kept:

    - sentence lengths: only the trailing fragment after the last sentence
      terminal punctuation is carried to the next chunk, so the resulting
      sentence statistics match the joined-text computation exactly;
    - paragraph lengths, punctuation counts and n-gram Counters merge
      additively (the ``"\\n\\n"`` separators contribute no punctuation and
      never join CJK n-gram segments across chunks);
    - the distinct n-gram Counter is pruned to the top ``STYLE_NGRAM_TOP_K``
      entries after every chunk to bound memory on very large books.
    """

    def __init__(self) -> None:
        self._chars = 0
        self._chunk_count = 0
        self._pending_tail = ""
        self._sentence_lengths: list[int] = []
        self._paragraph_lengths: list[int] = []
        self._punctuation: Counter[str] = Counter()
        self._dialogue_chars = 0
        self._ngrams: Counter[str] = Counter()

    def add(self, text: str) -> None:
        if self._chunk_count:
            # Account for the "\n\n" separator the old joined-text version
            # implicitly counted towards ``chars``.
            self._chars += 2
        self._chunk_count += 1
        self._chars += len(text)

        combined = self._pending_tail + "\n\n" + text if self._pending_tail else text
        raw_parts = SENTENCE_SPLIT_PATTERN.split(combined)
        for part in raw_parts[:-1]:
            stripped = part.strip()
            if stripped:
                self._sentence_lengths.append(len(stripped))
        self._pending_tail = raw_parts[-1]

        self._paragraph_lengths.extend(len(paragraph) for paragraph in split_paragraphs(text))
        self._punctuation.update(ch for ch in text if ch in STYLE_PUNCTUATION_CHARS)
        self._dialogue_chars += _dialogue_char_total(text)
        self._ngrams.update(cjk_ngrams(text))
        if len(self._ngrams) > STYLE_NGRAM_TOP_K:
            self._ngrams = Counter(dict(self._ngrams.most_common(STYLE_NGRAM_TOP_K)))

    def stats(self) -> dict[str, Any]:
        sentence_lengths = list(self._sentence_lengths)
        tail = self._pending_tail.strip()
        if tail:
            sentence_lengths.append(len(tail))
        return _finalize_text_stats(
            chars=self._chars,
            sentence_lengths=sentence_lengths,
            paragraph_lengths=self._paragraph_lengths,
            punctuation=self._punctuation,
            dialogue_chars=self._dialogue_chars,
            ngrams=self._ngrams,
        )


def text_stats(text: str) -> dict[str, Any]:
    return _finalize_text_stats(
        chars=len(text),
        sentence_lengths=[len(sentence) for sentence in split_sentences(text)],
        paragraph_lengths=[len(paragraph) for paragraph in split_paragraphs(text)],
        punctuation=Counter(ch for ch in text if ch in STYLE_PUNCTUATION_CHARS),
        dialogue_chars=dialogue_char_count(text),
        ngrams=Counter(cjk_ngrams(text)),
    )


def chunk_scene_score(text: str, scene: str) -> int:
    keywords = STYLE_SCENE_KEYWORDS[scene]
    return sum(text.count(keyword) for keyword in keywords)


def pick_style_evidence(chunks: list[dict[str, Any]], scene: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
    if scene:
        keywords = STYLE_SCENE_KEYWORDS[scene]
        scored = [
            (chunk_scene_score(chunk["text"], scene), index, chunk)
            for index, chunk in enumerate(chunks)
        ]
        scored = [item for item in scored if item[0] > 0]
        scored.sort(key=lambda item: (-item[0], item[1]))
        picked = [chunk for _, _, chunk in scored[:limit]]
    else:
        if not chunks:
            picked = []
        elif len(chunks) <= limit:
            picked = chunks
        else:
            indexes = sorted({round(i * (len(chunks) - 1) / (limit - 1)) for i in range(limit)})
            picked = [chunks[index] for index in indexes]
        keywords = []

    evidence = []
    for chunk in picked:
        evidence.append(
            {
                "chunk_id": chunk["chunk_id"],
                "chapter_index": chunk["chapter_index"],
                "chapter_title": chunk["chapter_title"],
                "line_start": chunk["line_start"],
                "line_end": chunk["line_end"],
                "excerpt": excerpt_near_keywords(chunk["text"], keywords),
            }
        )
    return evidence


def build_scene_profiles(chunks: list[dict[str, Any]], target_scene: str | None = None) -> list[dict[str, Any]]:
    scenes = [target_scene] if target_scene else list(STYLE_SCENES)
    profiles = []
    for scene in scenes:
        scored = [
            (chunk_scene_score(chunk["text"], scene), chunk)
            for chunk in chunks
        ]
        selected = [chunk for score, chunk in sorted(scored, key=lambda item: item[0], reverse=True) if score > 0][:12]
        text = "\n\n".join(chunk["text"] for chunk in selected)
        profiles.append(
            {
                "scene": scene,
                "matched_chunks": len(selected),
                "keywords": list(STYLE_SCENE_KEYWORDS[scene]),
                "stats": text_stats(text) if text else text_stats(""),
                "evidence": pick_style_evidence(selected, scene=scene, limit=5),
            }
        )
    return profiles


def style_tendency(stats: dict[str, Any]) -> list[str]:
    sentence = stats["sentence_length"]
    paragraph = stats["paragraph_length"]
    dialogue = stats["dialogue_ratio"]
    tendencies = []
    if sentence["avg"] <= 24:
        tendencies.append("句子整体偏短，适合快节奏推进。")
    elif sentence["avg"] >= 45:
        tendencies.append("句子整体偏长，信息密度和铺陈感较强。")
    else:
        tendencies.append("句长处于中等区间，叙述与描写较均衡。")
    if paragraph["avg"] <= 90:
        tendencies.append("段落较短，阅读停顿频繁。")
    elif paragraph["avg"] >= 220:
        tendencies.append("段落较长，适合连续叙述或氛围铺展。")
    else:
        tendencies.append("段落长度适中。")
    if dialogue >= 0.22:
        tendencies.append("对白占比较高，人物互动承担较多信息传递。")
    elif dialogue <= 0.08:
        tendencies.append("对白占比较低，叙述和描写承担主要推进。")
    else:
        tendencies.append("对白与叙述比例较平衡。")
    return tendencies


def render_scene_profile(scene: dict[str, Any]) -> list[str]:
    stats = scene["stats"]
    lines = [
        f"### {scene['scene']}",
        f"- 匹配块数：{scene['matched_chunks']}",
        f"- 平均句长：{stats['sentence_length']['avg']}；段落均长：{stats['paragraph_length']['avg']}；对白比例：{stats['dialogue_ratio']}",
        "- 高频词场：" + ", ".join(item["term"] for item in stats["top_terms"][:10]),
        "- 初步倾向：" + " ".join(style_tendency(stats)),
        "- 证据：",
    ]
    if not scene["evidence"]:
        lines.append("  - 未找到足够场景证据。")
    for item in scene["evidence"]:
        lines.append(
            f"  - {item['chunk_id']} | 第 {item['chapter_index']} 章：{item['chapter_title']} "
            f"| 行 {item['line_start']}-{item['line_end']} | 「{item['excerpt']}」"
        )
    return lines


def render_style_profile(packet: dict[str, Any]) -> str:
    stats = packet["corpus_stats"]
    lines = [
        f"# {packet['title']} 语言风格蒸馏",
        "",
        f"- book_id: `{packet['book_id']}`",
        f"- 用途：{packet['style_purpose']}",
        f"- 摘要覆盖：{packet['summary_coverage_percent']}%",
        "",
        "## 全书统计画像",
        f"- 字符数：{stats['chars']}；句子数：{stats['sentences']}；段落数：{stats['paragraphs']}",
        f"- 句长：平均 {stats['sentence_length']['avg']}，中位 {stats['sentence_length']['median']}，P90 {stats['sentence_length']['p90']}",
        f"- 段长：平均 {stats['paragraph_length']['avg']}，中位 {stats['paragraph_length']['median']}，P90 {stats['paragraph_length']['p90']}",
        f"- 对白比例：{stats['dialogue_ratio']}",
        "- 高频词场：" + ", ".join(item["term"] for item in stats["top_terms"][:20]),
        "- 标点密度：" + ", ".join(f"{key}:{value}/千字" for key, value in stats["punctuation_per_1k"].items()),
        "",
        "## 初步风格倾向",
    ]
    lines.extend(f"- {item}" for item in style_tendency(stats))
    lines.extend(
        [
            "",
            "## 全书代表性短引文",
        ]
    )
    for item in packet["whole_book_evidence"]:
        lines.append(
            f"- {item['chunk_id']} | 第 {item['chapter_index']} 章：{item['chapter_title']} "
            f"| 行 {item['line_start']}-{item['line_end']} | 「{item['excerpt']}」"
        )
    lines.extend(["", "## 场景类型风格"])
    for scene in packet["scene_profiles"]:
        lines.extend(render_scene_profile(scene))
        lines.append("")
    lines.extend(
        [
            "## 原创转写指南",
            "- 只迁移节奏、视角、信息释放、意象组织、对白功能等抽象技法。",
            "- 不复制原文句子、专名、独特比喻、连续措辞或可识别段落结构。",
            "- 写新文本时先确定场景类型，再选择对应的句长、段落、对白和意象策略。",
            "- 生成文本后用本报告反查：是否过度贴近原文表达，是否保留了原创设定和新人物声线。",
            "",
            "## 禁用清单",
            "- 禁止输出“写得像某作者”的直接仿写提示词。",
            "- 禁止复用报告中的短引文作为新文本正文。",
            "- 禁止把统计倾向当作固定公式；需要服务新故事的题材、人物和节奏。",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def render_scene_styles(packet: dict[str, Any]) -> str:
    lines = [
        f"# {packet['title']} 场景类型风格指南",
        "",
        "以下内容用于原创写作迁移，只保留抽象技法与证据位置。",
        "",
    ]
    for scene in packet["scene_profiles"]:
        lines.extend(render_scene_profile(scene))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_style_guide(packet: dict[str, Any]) -> str:
    lines = [
        f"# {packet['title']} 原创转写指南",
        "",
        "## 使用方式",
        "- 选择目标场景类型。",
        "- 参考该场景的句长、段落、对白比例和意象词场。",
        "- 使用新的角色、设定、冲突和措辞完成原创文本。",
        "",
        "## 可迁移项",
        "- 叙述距离：镜头贴近人物还是偏全知说明。",
        "- 节奏控制：短句推进、长句铺陈、标点停顿。",
        "- 信息释放：先动作后解释、先氛围后真相、对话中埋线索。",
        "- 意象组织：反复出现的感官、天气、空间、身体动作类别。",
        "- 对白功能：推进冲突、隐藏动机、解释设定或制造反差。",
        "",
        "## 不可迁移项",
        "- 原文连续表达、特殊比喻、标志性句子和可识别桥段。",
        "- 原作品专有名词、人物关系、世界观设定和情节转折。",
        "- 直接声明要模仿某个在世作者或特定作品。",
    ]
    return "\n".join(lines).rstrip() + "\n"
