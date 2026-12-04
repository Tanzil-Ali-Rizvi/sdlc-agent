"""Edits as SEARCH/REPLACE blocks, applied exactly.

The model never rewrites whole files: it quotes the lines it wants to change and gives their replacement. A block
whose SEARCH text is not found exactly once is rejected with a precise error, which goes back to the model, rather
than being applied approximately. An empty SEARCH creates a new file; a line `DELETE path/to/file` removes one.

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

MARKER = re.compile(r"^<<<<<<< SEARCH\n(?P<search>.*?)^=======\n(?P<replace>.*?)^>>>>>>> REPLACE[ \t]*$", re.M | re.S)
DELETE = re.compile(r"^`*DELETE:?\s+`?(?P<path>[\w./-]+)`?\s*$", re.M)
STRAY = re.compile(r"^(?:<<<<<<<|=======|>>>>>>>)(?: |$)", re.M)  # a marker line left inside a section
PATHLIKE = re.compile(r"^[\w./-]+\.[A-Za-z0-9]+$|^[\w./-]*/[\w.-]+$")


@dataclass(frozen=True)
class Edit:
    path: str
    search: str
    replace: str
    delete: bool = False


class EditError(ValueError):
    pass


def _path_before(text: str, start: int) -> str:
    """The file a block belongs to: the nearest line above it that looks like a path (models often put a sentence
    of explanation, a code fence or a blank line between the path and the block)."""
    for line in reversed(text[:start].splitlines()[-4:]):
        cand = line.strip().strip("`*:").strip()
        cand = cand.removeprefix("File:").strip().removeprefix("./")
        if PATHLIKE.match(cand) and not cand.startswith(("<<<", ">>>", "===")):
            return cand
    return ""


def parse(text: str, root: Path | None = None, candidates: list[str] | None = None) -> list[Edit]:
    """`root` and `candidates`: for a block with no path at all, use the one candidate file containing its SEARCH
    text (models often drop the path in a repair, when only one file is in play)."""
    edits: list[Edit] = []
    last = ""
    for m in MARKER.finditer(text or ""):
        path = _path_before(text, m.start()) or last  # consecutive blocks for one file may omit the path
        if not path and root is not None and candidates:
            path = _owner(root, candidates, _trim(m["search"]))
        if not path:
            continue
        edits.append(Edit(path=path, search=_trim(m["search"]), replace=_trim(m["replace"])))
        last = path
    outside = MARKER.sub("", text or "")  # a DELETE line inside a block is file content, not a directive
    for m in DELETE.finditer(outside):
        edits.append(Edit(path=m["path"].removeprefix("./"), search="", replace="", delete=True))
    return edits


def _owner(root: Path, candidates: list[str], search: str) -> str:
    want = search.strip()
    if not want:
        return ""
    hits = [c for c in candidates if (root / c).is_file() and want in (root / c).read_text()]
    return hits[0] if len(hits) == 1 else ""


def _trim(section: str) -> str:
    """Drop marker lines models repeat at the edges of a section (a second ======= before >>>>>>> REPLACE)."""
    lines = section.splitlines(keepends=True)
    while lines and STRAY.match(lines[-1]):
        lines.pop()
    while lines and STRAY.match(lines[0]):
        lines.pop(0)
    return "".join(lines)


def safe_path(root: Path, rel: str) -> Path:
    target = (root / rel).resolve()
    if root.resolve() not in target.parents:
        raise EditError(f"{rel}: path is outside the repository")
    if ".git" in Path(rel).parts:
        raise EditError(f"{rel}: may not edit .git")
    return target


def apply(root: Path, edits: list[Edit]) -> list[str]:
    """Apply all edits or none. Returns the changed paths."""
    staged: dict[Path, str | None] = {}  # None: delete the file
    errors: list[str] = []
    for e in edits:
        target = safe_path(root, e.path)
        if STRAY.search(e.replace):
            errors.append(f"{e.path}: a REPLACE section contains a <<<<<<< / ======= / >>>>>>> line; write exactly "
                          "one ======= between SEARCH and REPLACE")  # fmt: skip
            continue
        if e.delete:
            target = target if target.exists() else (_resolve_existing(root, e.path) or target)
            if not target.is_file():
                errors.append(f"{e.path}: cannot delete, the file does not exist")
            else:
                staged[target] = None
            continue
        if not target.exists() and e.search.strip() and target not in staged:
            target = _resolve_existing(root, e.path) or target  # an edit to a misremembered path, not a new file
        if target in staged and staged[target] is None:
            errors.append(f"{e.path}: the file is deleted in this change; do not also edit it")
            continue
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
        if count == 1:
            staged[target] = current.replace(e.search, e.replace, 1)
            continue
        if count == 0:
            loose = _loose_replace(current, e.search, e.replace)
            if loose is not None:
                staged[target] = loose
                continue
            errors.append(f"{e.path}: SEARCH text not found. The most similar lines in the file are below; copy "
                          f"them exactly:\n{_closest(current, e.search)}")  # fmt: skip
        else:
            errors.append(f"{e.path}: SEARCH text found {count} times; include more surrounding lines")
    if errors:
        raise EditError("\n".join(errors))
    for target, text in staged.items():
        if text is None:
            target.unlink()
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return sorted({str(t.relative_to(root.resolve())) for t in staged})


def _resolve_existing(root: Path, rel: str) -> Path | None:
    """The one tracked file whose path ends with the longest tail of `rel` (models sometimes write
    src/pkg/tests/test_x.py for tests/test_x.py). None when no file or more than one matches."""
    parts = Path(rel).parts
    files = [f for f in root.rglob(parts[-1]) if ".git" not in f.parts and f.is_file()]
    for k in range(len(parts) - 1, 0, -1):
        tail = parts[-k:]
        hits = [f for f in files if f.relative_to(root).parts[-k:] == tail]
        if len(hits) == 1:
            return hits[0].resolve()
    return None


def _indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _loose_replace(text: str, search: str, replace: str) -> str | None:
    """Fallback when SEARCH differs from the file only in indentation or trailing spaces: match line by line on
    stripped text; if exactly one place matches, replace those real lines, shifting the replacement's indentation by
    the same amount the model's quote was off."""
    lines = text.splitlines(keepends=True)
    want = [ln.strip() for ln in search.splitlines()]
    while want and not want[-1]:
        want.pop()
    while want and not want[0]:
        want.pop(0)
    if not want:
        return None
    n = len(want)
    hits = [i for i in range(len(lines) - n + 1) if [ln.strip() for ln in lines[i : i + n]] == want]
    if len(hits) != 1:
        return None
    i = hits[0]
    first_search = next(ln for ln in search.splitlines() if ln.strip())
    have, had = _indent(lines[i]), _indent(first_search)
    out = []
    for ln in replace.splitlines(keepends=True):
        if ln.strip() and ln.startswith(had):
            ln = have + ln[len(had) :]
        elif ln.strip() and not had:
            ln = have + ln
        out.append(ln)
    new = "".join(out)
    if new and not new.endswith("\n") and i + n < len(lines):
        new += "\n"
    return "".join(lines[:i]) + new + "".join(lines[i + n :])


def _closest(text: str, search: str, context: int = 2) -> str:
    """The window of real lines most similar to the SEARCH text, with a little context, for the error message."""
    import difflib

    lines = text.splitlines()
    want = [ln for ln in search.splitlines() if ln.strip()] or [search]
    n = max(1, len(want))
    best, best_i = 0.0, 0
    target = "\n".join(ln.strip() for ln in want)
    for i in range(max(1, len(lines) - n + 1)):
        cand = "\n".join(ln.strip() for ln in lines[i : i + n])
        score = difflib.SequenceMatcher(None, target, cand).ratio()
        if score > best:
            best, best_i = score, i
    lo, hi = max(0, best_i - context), min(len(lines), best_i + n + context)
    return "\n".join(lines[lo:hi])
