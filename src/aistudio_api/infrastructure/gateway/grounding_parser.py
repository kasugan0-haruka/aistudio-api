"""Decode grounding references without changing candidate text or segment offsets."""

from __future__ import annotations


def _array(value: object) -> list[object]:
    return value if isinstance(value, list) else []


def _slot(value: object, index: int) -> object:
    items = _array(value)
    return items[index] if index < len(items) else None


class GroundingMetadata:
    """Preserve sparse Wire positions separately from deduplicated public sources."""

    def __init__(self) -> None:
        self.entry: dict[str, object] = {}
        self.queries: list[str] = []
        self.sources: list[dict[str, object]] = []
        self._source_ids: dict[tuple[str, str | None], int] = {}
        self._slots: list[int | None] = []
        self._supports: list[tuple[object, list[tuple[int, object]]]] = []

    def add(self, wire: object) -> None:
        entry = _slot(wire, 0)
        for i, key in enumerate(("renderedContent", "sdkBlob")):
            value = _slot(entry, i)
            if isinstance(value, str):
                self.entry[key] = value
        for query in _array(_slot(wire, 4)):
            if isinstance(query, str) and query not in self.queries:
                self.queries.append(query)

        offset = len(self._slots)
        for chunk in _array(_slot(wire, 1)):
            web = _slot(chunk, 0)
            uri, title = _slot(web, 0), _slot(web, 1)
            if not isinstance(uri, str) or not uri:
                self._slots.append(None)
                continue
            title = title if isinstance(title, str) else None
            idx = self._source_ids.setdefault((uri, title), len(self.sources))
            if idx == len(self.sources):
                source = {"uri": uri}
                if title is not None:
                    source["title"] = title
                self.sources.append({"web": source})
            self._slots.append(idx)

        # Self-contained frames use local indices. Detached (including forward)
        # references are absolute Wire slots and resolve only after the last frame.
        count = len(self._slots) - offset
        for support in _array(_slot(wire, 2)):
            scores = _slot(support, 2)
            refs = [
                (idx, _slot(scores, i))
                for i, idx in enumerate(_array(_slot(support, 1)))
                if isinstance(idx, int) and not isinstance(idx, bool) and idx >= 0
            ]
            if refs and all(idx < count for idx, _ in refs):
                refs = [(offset + idx, score) for idx, score in refs]
            if refs:
                self._supports.append((_slot(support, 0), refs))

    def render(self) -> dict[str, object] | None:
        result: dict[str, object] = {}
        if self.entry:
            result["searchEntryPoint"] = self.entry.copy()
        if self.sources:
            result["groundingChunks"] = self.sources.copy()
        if self.queries:
            result["webSearchQueries"] = self.queries.copy()
        supports: list[dict[str, object]] = []
        for segment, refs in self._supports:
            valid = [
                (self._slots[i], score)
                for i, score in refs
                if i < len(self._slots) and self._slots[i] is not None
            ]
            if not valid:
                continue
            item: dict[str, object] = {
                "groundingChunkIndices": [idx for idx, _ in valid]
            }
            if all(
                isinstance(score, (int, float)) and not isinstance(score, bool)
                for _, score in valid
            ):
                item["confidenceScores"] = [score for _, score in valid]
            if isinstance(segment, list):
                coords: dict[str, object] = {}
                for i, key in enumerate(("partIndex", "startIndex", "endIndex")):
                    value = _slot(segment, i)
                    if isinstance(value, int) and not isinstance(value, bool):
                        coords[key] = value
                text = _slot(segment, 3)
                if isinstance(text, str):
                    coords["text"] = text
                item["segment"] = coords
            if item not in supports:
                supports.append(item)
        if supports:
            result["groundingSupports"] = supports
        return result or None
