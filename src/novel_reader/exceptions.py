"""Shared exception types for the novel-reader package.

Extracted from cli.py (audit A-arch): search.py used to lazy-import them
from cli, creating a search<->cli cycle. Import these directly.
"""

from __future__ import annotations

import json


class NovelReaderError(RuntimeError):
    pass


class NovelReaderJsonError(RuntimeError):
    def __init__(self, payload: dict[str, Any], return_code: int = 1):
        super().__init__(json.dumps(payload, ensure_ascii=False))
        self.payload = payload
        self.return_code = return_code
