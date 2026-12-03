"""Edits as SEARCH/REPLACE blocks, applied exactly.

The model never rewrites whole files: it quotes the lines it wants to change and gives their replacement. A block
whose SEARCH text is not found exactly once is rejected with a precise error, which goes back to the model, rather
than being applied approximately. An empty SEARCH creates a new file.

    path/to/file.py
    <<<<<<< SEARCH
    old lines
    =======
    new lines
    >>>>>>> REPLACE
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

BLOCK = re.compile(
    r"^(?P<path>[^\n`]+?)\s*\n(?:```[^\n]*\n)?<<<<<<< SEARCH\n"
    r"(?P<search>.*?)^=======\n(?P<replace>.*?)^>>>>>>> REPLACE",
    re.M | re.S,
)


@dataclass(frozen=True)
class Edit:
    path: str
    search: str
    replace: str


class EditError(ValueError):
    pass


def parse(text: str) -> list[Edit]:
    edits = []
    for m in BLOCK.finditer(text or ""):
        path = m["path"].strip().strip("`*").strip()
        path = path.removeprefix("./")
        edits.append(Edit(path=path, search=m["search"], replace=m["replace"]))
    return edits


def safe_path(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    if root.resolve() not in target.parents:
        raise EditError(f"{rel}: path is outside the repository")
    if ".git" in Path(rel).parts:
        raise EditError(f"{rel}: may not edit .git")
    return target


def apply(root: Path, edits: list[Edit]) -> list[str]:
    """Apply all edits or none. Returns the changed paths."""
    staged: dict[Path, str] = {}
    errors: list[str] = []
    for e in edits:
        target = safe_path(root, e.path)
        current = staged.get(target)
        if current is None:
            current = target.read_text() if target.exists() else None
        if e.search.strip() == "":
            if current not in (None, ""):
                errors.append(f"{e.path}: empty SEARCH would overwrite an existing file; quote the lines to change")
                continue
            staged[target] = e.replace
            continue
        if current is None:
            errors.append(f"{e.path}: file does not exist")
            continue
        count = current.count(e.search)
        if count != 1:
            hint = _closest(current, e.search)
            what = "not found" if count == 0 else f"found {count} times; include more surrounding lines"
            errors.append(f"{e.path}: SEARCH text {what}." + (f" Closest existing line: {hint!r}" if hint else ""))
            continue
        staged[target] = current.replace(e.search, e.replace, 1)
    if errors:
        raise EditError("\n".join(errors))
    for target, text in staged.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return sorted({str(t.relative_to(root.resolve())) for t in staged})


def _closest(text: str, search: str) -> str:
    first = next((ln.strip() for ln in search.splitlines() if ln.strip()), "")
    if not first:
        return ""
    for line in text.splitlines():
        if first[:30] and first[:30] in line:
            return line.strip()
    return ""
