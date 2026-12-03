"""What the model sees of the repository, within a token budget.

Free-tier rate limits allow about 8K tokens per request, so context is chosen, not dumped: a repository map
(every file with its classes and functions) for planning, then the full text of the few files the plan names.
"""

from __future__ import annotations

import ast
from pathlib import Path

from .workspace import Workspace

SKIP_SUFFIXES = (".lock", ".png", ".jpg", ".gif", ".ico", ".pdf", ".gz", ".zip", ".whl")
TEXT_SUFFIXES = (".py", ".yaml", ".yml", ".toml", ".md", ".txt", ".cfg", ".ini", ".json")


def tokens(text: str) -> int:
    """Rough token count (about 3.5 characters per token for code); good enough for budgeting."""
    return int(len(text) / 3.5) + 1


def outline(source: str) -> list[str]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ["(does not parse)"]
    items = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = [n.name for n in node.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
            items.append(f"class {node.name}" + (f" [{', '.join(methods)}]" if methods else ""))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = ", ".join(a.arg for a in node.args.args)
            items.append(f"def {node.name}({args})")
    return items


def repo_map(ws: Workspace, max_tokens: int = 1800) -> str:
    lines = []
    for rel in ws.files():
        if (rel.endswith(SKIP_SUFFIXES) or rel.startswith(".")) and rel != ".agent.yml":
            continue
        path = ws.path / rel
        if not rel.endswith(TEXT_SUFFIXES) and rel != ".agent.yml":
            lines.append(rel)
            continue
        try:
            text = path.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        n = text.count("\n") + 1
        if rel.endswith(".py"):
            defs = outline(text)
            lines.append(f"{rel} ({n} lines): " + "; ".join(defs) if defs else f"{rel} ({n} lines)")
        else:
            lines.append(f"{rel} ({n} lines)")
    out = "\n".join(lines)
    while tokens(out) > max_tokens and lines:  # drop the detail of the longest lines first
        longest = max(range(len(lines)), key=lambda i: len(lines[i]))
        lines[longest] = lines[longest].split(":")[0]
        out = "\n".join(lines)
        if all(":" not in ln for ln in lines):
            break
    return out


def pack_files(ws: Workspace, files: list[str], budget: int) -> tuple[str, list[str]]:
    """The requested files, in priority order, within a token budget. A file that does not fit in full is shown as
    its first and last lines (imports, helpers and the place to append), so edits can still quote exact text.
    Returns the text and the files that were cut."""
    parts, cut, used = [], [], 0
    for rel in dict.fromkeys(files):
        path = ws.path / rel
        if not path.is_file():
            parts.append(f"{rel}\n(does not exist yet)\n")
            continue
        text = path.read_text()
        cost = tokens(text) + 10
        if used + cost <= budget:
            parts.append(f"{rel}\n```\n{text}```\n")
            used += cost
            continue
        lines = text.splitlines(keepends=True)
        room = max(0, budget - used)
        keep = max(10, min(len(lines) // 2, int(room * 3.5 / 2 / 60)))  # ~60 characters a line
        if room < 150 or keep * 2 >= len(lines):
            parts.append(f"{rel} (not shown: over the context budget)\n" + "\n".join(outline(text)) + "\n")
        else:
            head, tail = "".join(lines[:keep]), "".join(lines[-keep:])
            parts.append(f"{rel} (lines 1-{keep} and {len(lines) - keep + 1}-{len(lines)} of {len(lines)}; the middle "
                         f"is omitted, so quote SEARCH text only from the lines shown)\n```\n{head}"
                         f"... [{len(lines) - 2 * keep} lines omitted] ...\n{tail}```\n")  # fmt: skip
            used += tokens(head + tail) + 30
        cut.append(rel)
    return "\n".join(parts), cut


def existing(ws: Workspace, files: list[str]) -> list[str]:
    known = set(ws.files())
    return [f for f in files if f in known or (ws.path / f).is_file()]


def norm_paths(paths: list[object]) -> list[str]:
    out = []
    for p in paths:
        s = str(p).strip().strip("`").removeprefix("./")
        if s and not Path(s).is_absolute() and ".." not in Path(s).parts:
            out.append(s)
    return list(dict.fromkeys(out))
