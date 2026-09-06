"""One-shot mechanical split of cli.py (kept for review, deleted after)."""

import io

path = "src/novel_reader/cli.py"
lines = io.open(path, encoding="utf-8").read().split("\n")


def sl(a, b):  # inclusive 1-indexed slice
    return "\n".join(lines[a - 1 : b])


exc_block = sl(61, 70)
scene_consts = sl(39, 39)
scene_keywords = sl(45, 52)
renderers_a = sl(858, 899)
renderers_b = sl(919, 954)
renderers_c = sl(971, 1002)
stylestats_a = sl(1016, 1301)
stylestats_b = sl(1330, 1464)

assert exc_block.startswith("class NovelReaderError"), exc_block[:60]
assert renderers_a.lstrip().startswith("def first_lines"), renderers_a[:50]
assert renderers_b.lstrip().startswith("def render_map"), renderers_b[:50]
assert renderers_c.lstrip().startswith("def render_analysis"), renderers_c[:50]
assert stylestats_a.lstrip().startswith("def percentile"), stylestats_a[:50]
assert stylestats_a.rstrip().endswith("return profiles")
assert stylestats_b.lstrip().startswith("def style_tendency"), stylestats_b[:50]
assert stylestats_b.rstrip().endswith('+ "\\n"'), repr(stylestats_b[-40:])
assert scene_consts.startswith("STYLE_SCENES")
assert scene_keywords.startswith("STYLE_SCENE_KEYWORDS")

io.open(
    "src/novel_reader/exceptions.py", "w", encoding="utf-8", newline="\n"
).write(
    '"""Shared exception types for the novel-reader package.\n\n'
    "Extracted from cli.py (audit A-arch): search.py used to lazy-import them\n"
    "from cli, creating a search<->cli cycle. Import these directly.\n"
    '"""\n\n'
    "from __future__ import annotations\n\n\n"
    + exc_block.rstrip()
    + "\n"
)

stylestats = (
    '"""Style/statistics pure functions extracted from cli.py (audit A-arch).\n\n'
    "Everything here is side-effect-free text analysis or report rendering for\n"
    "the style domain; cli.py re-exports the names for backwards compatibility.\n"
    '"""\n\n'
    "from __future__ import annotations\n\n"
    "import re\n"
    "from collections import Counter\n"
    "from typing import Any, Iterable\n\n"
    + scene_consts
    + "\n\n"
    + scene_keywords
    + "\n\n\n"
    + stylestats_a.rstrip()
    + "\n\n\n"
    + stylestats_b.rstrip()
    + "\n"
)
io.open("src/novel_reader/stylestats.py", "w", encoding="utf-8", newline="\n").write(stylestats)

renderers = (
    '"""Full-scope report renderers extracted from cli.py (audit A-arch).\n\n'
    "Pure markdown builders for outline / map / analysis; cli.py re-exports\n"
    "the names for backwards compatibility.\n"
    '"""\n\n'
    "from __future__ import annotations\n\n"
    "import re\n"
    "from typing import Any\n\n"
    "from .stylestats import first_lines, style_tendency  # noqa: F401  (re-export)\n\n"
    + renderers_a.rstrip()
    + "\n\n\n"
    + renderers_b.rstrip()
    + "\n\n\n"
    + renderers_c.rstrip()
    + "\n"
)
io.open("src/novel_reader/renderers.py", "w", encoding="utf-8", newline="\n").write(renderers)

delete_ranges = [
    (61, 71),
    (39, 39),
    (45, 53),
    (858, 900),
    (919, 955),
    (971, 1003),
    (1016, 1303),
    (1330, 1465),
]
skip = set()
for a, b in delete_ranges:
    for n in range(a, b + 1):
        skip.add(n)
new_lines = [line for idx, line in enumerate(lines, start=1) if idx not in skip]
cli_new = "\n".join(new_lines)

anchor = "from .reading_session import ("
assert anchor in cli_new
reexport = (
    "from .storage import load_manifest, open_db\n"
    "from .exceptions import NovelReaderError, NovelReaderJsonError  # noqa: F401  (re-export)\n"
    "from .stylestats import (  # noqa: F401  (re-export)\n"
    "    STYLE_SCENES,\n"
    "    STYLE_SCENE_KEYWORDS,\n"
    "    STYLE_NGRAM_TOP_K,\n"
    "    percentile,\n"
    "    split_sentences,\n"
    "    split_paragraphs,\n"
    "    dialogue_char_count,\n"
    "    cjk_ngrams,\n"
    "    StyleStatsAccumulator,\n"
    "    text_stats,\n"
    "    chunk_scene_score,\n"
    "    pick_style_evidence,\n"
    "    build_scene_profiles,\n"
    "    style_tendency,\n"
    ")\n"
    "from .renderers import (  # noqa: F401  (re-export)\n"
    "    first_lines,\n"
    "    render_outline,\n"
    "    render_map,\n"
    "    render_analysis,\n"
    "    render_scene_profile,\n"
    "    render_style_profile,\n"
    "    render_scene_styles,\n"
    "    render_style_guide,\n"
    ")"
)
import re as _re

m = _re.search(r"from \.reading_session import \([^)]*\)\n", cli_new)
assert m, "reading_session import block not found"
cli_new = cli_new[: m.end()] + reexport + "\n" + cli_new[m.end() :]

io.open(path, "w", encoding="utf-8", newline="\n").write(cli_new)
print("split done")
