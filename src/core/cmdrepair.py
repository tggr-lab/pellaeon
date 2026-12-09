"""Repair a command ChimeraX's parser refused, from the parser itself: every candidate is a small edit that keeps
the model's words, and one is used only when exactly one distinct candidate parses. Pure Python; the caller passes
`parses(text) -> bool` (ChimeraX's dry parse) and `enum_owners(word) -> [keyword]` (the command's registration).

Edits, each from commands models wrote that ChimeraX refused:
- enum value without its keyword: `volume #2 level 1.0 mesh` -> `volume #2 level 1.0 style mesh`
- a spec in the wrong place: `color byhetero :BTN` -> `color :BTN byhetero`, `volume hide #1` -> `volume #1 hide`,
  `cartoon suppressBackbone false #1` -> `cartoon #1 suppressBackbone false`
- a spec followed by a class word: `coulombic #1 protein` -> `coulombic #1 & protein`, `hide #1 ~protein` -> `hide #1 & ~protein`
- a residue list with a colon on later items: `#1-2:RET,:296,:113` -> `#1-2:RET,296,113`, `#3/A:296,113,:RET`
  -> `#3/A:296,113,RET`
- a model list with a # on every id: `morph #1,#2` -> `morph #1,2`
- an empty chain before a residue: `#3/:RET,296,113` -> `#3:RET,296,113` (`/:` never parses)
- a residue list in parentheses with a colon on every item: `#2 & (:BMA,:NAG,:PLM)` -> `#2 & :BMA,NAG,PLM`
A candidate that puts two specs side by side is never offered: ChimeraX reads `~/A #1` as a union (all of #1)."""
from __future__ import annotations

import re
import time
from typing import Callable, List, Optional, Set, Tuple

# built-in selectors a model writes as a plain word inside a spec
_SELECTORS = {"sel", "ligand", "protein", "nucleic", "solvent", "ions", "ion", "backbone", "sidechain", "helix",
              "strand", "coil", "main", "all"}
_CLASSES = _SELECTORS - {"sel", "all", "main"}
_MAX_WORDS = 9
_BUDGET_S = 1.0          # a dry parse takes about 3 ms; at most ~70 candidates


def is_spec(tok: str) -> bool:
    return tok[:1] in "#/:@~" or tok.lower() in _SELECTORS


def _adjacent_specs(toks: List[str]) -> bool:
    return any(is_spec(a) and is_spec(b) for a, b in zip(toks, toks[1:]))


def _has_zone(toks: List[str]) -> bool:
    return any(re.search(r"[:@]<", t) for t in toks)


def candidates(text: str, enum_owners: Callable[[str], List[str]], command_words: int = 1,
               keywords: Optional[Set[str]] = None) -> List[Tuple[str, str]]:
    """(kind, new text) for every edit; not yet checked against the parser. A moved spec never lands inside the
    command name or right after a keyword (`volume #1 voxelSize` -> `volume voxelSize #1` would make it the value)."""
    kws = {k.lower() for k in (keywords or ())}
    t = (text or "").strip()
    if not t or any(ch in t for ch in "\"';\n") or re.search(r"\bbrowse\b", t, re.I):
        return []
    toks = t.split()
    if len(toks) < 2 or len(toks) > _MAX_WORDS:
        return []
    out: List[Tuple[str, str]] = []
    start = max(1, command_words)
    # 1. an allowed value of exactly one keyword, written without the keyword
    for i in range(start, len(toks)):
        w = toks[i]
        if is_spec(w) or re.match(r"^[-\d.]", w):
            continue
        owners = enum_owners(w)
        if len(owners) != 1 or toks[i - 1].lower() == owners[0].lower():
            continue
        out.append(("enum", " ".join(toks[:i] + [owners[0], w] + toks[i + 1:])))
    # 2. one spec moved to another place; every word kept
    if not _adjacent_specs(toks):
        for i in range(start, len(toks)):
            if not is_spec(toks[i]):
                continue
            for j in range(start, len(toks)):
                if j == i:
                    continue
                moved = toks[:i] + toks[i + 1:]
                moved.insert(j, toks[i])
                if j - 1 >= command_words and moved[j - 1].lower() in kws:   # `color` is also a keyword of color
                    continue
                if moved != toks and not _adjacent_specs(moved):
                    out.append(("move", " ".join(moved)))
    # 3. a spec and a class word side by side mean both
    if not _has_zone(toks):
        for i in range(1, len(toks) - 1):
            a, b = toks[i], toks[i + 1]
            if a[:1] in "#/:@" and (b.lower() in _CLASSES or (b[:1] == "~" and b[1:].lower() in _CLASSES)):
                out.append(("join", " ".join(toks[:i] + [a, "&", b] + toks[i + 2:])))   # `#1 ~protein` too
    # 4. a model list with a # on every id: `morph #1,#2` -> `morph #1,2` (the same models, ChimeraX's spelling)
    for i in range(start, len(toks)):
        if re.fullmatch(r"#\d+(?:\.\d+)*(?:,#\d+(?:\.\d+)*)+", toks[i]):
            new = (toks[:i] + [toks[i][0] + toks[i][1:].replace(",#", ",")] + toks[i + 1:])
            if not _adjacent_specs(new):     # `#1,2 :RET` is a union of both: all of #1 and #2
                out.append(("list", " ".join(new)))
    # 5. a residue list with a colon on later items: `#1-2:RET,:296,:113`, `#3/A:296,113,:RET` -> one colon
    for i in range(start, len(toks)):
        if re.search(r":[A-Za-z0-9]+(?:-\d+)?(?:,:?[A-Za-z0-9]+(?:-\d+)?)+$", toks[i]) and ",:" in toks[i]:
            head, _, tail = toks[i].partition(":")
            new = (toks[:i] + [head + ":" + tail.replace(",:", ",")] + toks[i + 1:])
            if new != toks and not _adjacent_specs(new):     # `#1,2 :RET` is a union of both: all of #1 and #2
                out.append(("list", " ".join(new)))
    # 6. an empty chain before a residue: `#3/:RET,296,113` -> `#3:RET,296,113` (no chain means every chain)
    for i in range(start, len(toks)):
        if re.match(r"^#[\d.,-]+/:", toks[i]):
            new = toks[:i] + [toks[i].replace("/:", ":", 1)] + toks[i + 1:]
            if not _adjacent_specs(new):
                out.append(("chain", " ".join(new)))
    # 7. a residue list in parentheses, a colon on every item: `hide #2 & (:BMA,:NAG,:PLM)` -> `hide #2 & :BMA,NAG,PLM`
    for i in range(start, len(toks)):
        m = re.fullmatch(r"\((:[A-Za-z0-9]+(?:-\d+)?(?:,:?[A-Za-z0-9]+(?:-\d+)?)*)\)", toks[i])
        if m:
            new = toks[:i] + [":" + m.group(1)[1:].replace(",:", ",")] + toks[i + 1:]
            if not _adjacent_specs(new):
                out.append(("list", " ".join(new)))
    return out


def repair(text: str, parses: Callable[[str], bool], enum_owners: Callable[[str], List[str]],
           command_words: int = 1, keywords: Optional[Set[str]] = None) -> Optional[Tuple[str, str]]:
    """(new text, kind) when exactly one distinct edit parses, else None."""
    ok = {}
    t0 = time.monotonic()
    for kind, new in candidates(text, enum_owners, command_words, keywords):
        if time.monotonic() - t0 > _BUDGET_S:
            return None                    # no time to see every reading: uniqueness unknown, so no repair
        if new in ok:
            continue
        try:
            if parses(new):
                ok[new] = kind
        except Exception:  # noqa: BLE001  (a parser fault is no repair)
            continue
    if len(ok) != 1:
        return None
    new, kind = next(iter(ok.items()))
    return new, kind
