"""Full-scope report renderers extracted from cli.py (audit A-arch).

Pure markdown builders for outline / map / analysis; cli.py re-exports
the names for backwards compatibility.
"""

from __future__ import annotations

import re
from typing import Any

from .stylestats import first_lines, style_tendency

def render_outline(manifest: dict[str, Any], chapters: list[dict[str, Any]], summaries: list[tuple[int, str]]) -> str:
    summary_by_chapter = dict(summaries)
    lines = [
        f"# {manifest['title']} 情节梳理",
        "",
        f"- book_id: `{manifest['book_id']}`",
        f"- chapters: {manifest['chapter_count']}",
        f"- chunks: {manifest['chunk_count']}",
        f"- summary coverage: {len(summaries)}/{manifest['chapter_count']}",
        "",
        "## 分章梳理",
    ]
    for chapter in chapters:
        index = int(chapter["chapter_index"])
        title = chapter["title"]
        summary = summary_by_chapter.get(index)
        lines.append(f"### 第 {index} 章：{title}")
        if summary:
            lines.append(first_lines(summary, 900))
        else:
            lines.append("未记录摘要。请先读取本章并用 `novel-reader note` 写入结构化摘要。")
        lines.append("")

    lines.extend(
        [
            "## 主线与支线待整理",
            "- 主线：基于已读章节摘要归纳核心目标、阻力、转折和结果。",
            "- 支线：列出人物支线、感情线、势力线、成长线及其与主线的连接点。",
            "- 关键转折：标记导致目标、关系、局势发生不可逆变化的章节。",
            "- 高潮与结局：全书读完后再补全，未读完时不要强行下结论。",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def render_map(manifest: dict[str, Any], summaries: list[tuple[int, str]]) -> str:
    lines = [
        f"# {manifest['title']} 全书地图",
        "",
        "这份地图由已记录的章节摘要汇总而来。人物、伏笔和设定结论需要在回答时继续回查原文证据。",
        "",
        "## 覆盖率",
        f"- 已摘要章节：{len(summaries)}/{manifest['chapter_count']}",
        f"- 总块数：{manifest['chunk_count']}",
        "",
        "## 章节证据索引",
    ]
    for chapter, summary in summaries:
        lines.append(f"- 第 {chapter} 章：{first_lines(summary, 260)}")
    lines.extend(
        [
            "",
            "## 人物表",
            "- 待模型根据章节摘要与原文证据补全：姓名、首次出现、目标、动机、关系、人物弧光。",
            "",
            "## 事件表",
            "- 待模型补全：事件、章节、原因、结果、影响范围、证据 chunk。",
            "",
            "## 时间线",
            "- 待模型补全：时间点、事件、涉及人物、顺序矛盾。",
            "",
            "## 伏笔表",
            "- 待模型补全：埋设章节、线索、回收章节、是否悬而未决。",
            "",
            "## 设定表",
            "- 待模型补全：世界观规则、能力体系、组织/势力、地点、限制与例外。",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def render_analysis(manifest: dict[str, Any], summaries: list[tuple[int, str]]) -> str:
    coverage = round(len(summaries) * 100 / max(int(manifest["chapter_count"]), 1), 2)
    lines = [
        f"# {manifest['title']} 写作分析报告",
        "",
        f"- 摘要覆盖：{coverage}%",
        "- 结论等级：未读完时只输出阶段性诊断；读完后再输出全书定稿诊断。",
        "",
        "## 情节结构",
        "- 主线目标是否清楚：待基于全书地图判断。",
        "- 转折是否足够：待标记关键转折章节。",
        "- 高潮与结局是否兑现承诺：全书读完后判断。",
        "",
        "## 人物弧光",
        "- 核心人物的欲望、恐惧、选择和代价需要绑定证据 chunk。",
        "",
        "## 节奏与冲突",
        "- 检查每组章节的冲突密度、信息揭示、爽点/痛点、低效重复。",
        "",
        "## 伏笔与设定一致性",
        "- 对照伏笔表与设定表，列出已回收、未回收、冲突和模糊项。",
        "",
        "## 修改建议",
        "- 按优先级输出：结构级、人物级、章节级、句段级。",
        "",
        "## 已读摘要样本",
    ]
    for chapter, summary in summaries[:20]:
        lines.append(f"- 第 {chapter} 章：{first_lines(summary, 260)}")
    if len(summaries) > 20:
        lines.append(f"- 其余 {len(summaries) - 20} 章摘要已省略，可查 summaries/。")
    return "\n".join(lines).rstrip() + "\n"
