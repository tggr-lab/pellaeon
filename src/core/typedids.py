"""Typed identifiers must reach the action: a chain letter, residue number or residue name the user typed, that
exists in the open scene, should appear in at least one command or tool argument of the turn. When a batch has run
and one has not, Pellaeon says so in the batch result (information only; nothing is rewritten). Pure Python; the
caller supplies the scene test."""
from __future__ import annotations

import re
from typing import Callable, Dict, Iterable, List, Tuple

_CHAIN_HEAD_RE = re.compile(r"\bchains?\s+(?=[A-Z0-9]\b)")
_CONNECT = {",", "and", "or", "&", "/"}


def _chain_list(text: str, pos: int) -> List[str]:
    """Letters after "chain(s)": "A", "A, B and D", "A/B". A later item "I" followed by a lowercase word is the
    pronoun ("chain C, I don't need it")."""
    toks = re.findall(r"[A-Za-z0-9']+|[,&/]", text[pos:pos + 80])
    out: List[str] = []
    k = 0
    while k < len(toks):
        t = toks[k]
        if not re.fullmatch(r"[A-Z0-9]", t):
            break
        nxt = toks[k + 1] if k + 1 < len(toks) else ""
        if out and t == "I" and re.fullmatch(r"[a-z']{2,}", nxt or "") and nxt not in _CONNECT:
            break
        out.append(t)
        if nxt in _CONNECT:
            k += 2
            if k < len(toks) and toks[k] in ("and", "or"):
                k += 1
            continue
        break
    return out
_RES_RE = re.compile(r"\b(?:residues?|res\.?|positions?)\s+((?:\d+(?:\s*(?:-|to|through|,|and|or)\s*)?)+)", re.I)
_CODE_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,2}|[0-9][A-Z][A-Z0-9])\b")
# typed capitals that are not residue names of a ligand the user means
_NOT_CODES = {"PDB", "DNA", "RNA", "CA", "CB", "OK", "AF", "EM", "NMR", "PAE", "MD", "UV", "ID", "IDS", "RMS", "GPU",
              "PNG", "TIF", "CIF", "XYZ", "SASA", "ATP", "ADP", "GTP", "GDP", "NAD", "HEM", "MSE", "HOH", "WAT", "PYMOL"}
_NEG_RE = re.compile(r"\b(?:except|besides|other than|apart from|not|without|exclude|excluding|but)\b[^.;]{0,25}$", re.I)


def _negated(text: str, start: int) -> bool:
    return bool(_NEG_RE.search(text[max(0, start - 40):start]))


def typed(request: str) -> List[Tuple[str, str]]:
    """[(kind, token)] with kind chain | residue | code, in order of appearance, without duplicates."""
    out: List[Tuple[str, str]] = []
    text = request or ""
    for m in _CHAIN_HEAD_RE.finditer(text):
        if _negated(text, m.start()):
            continue
        out.extend(("chain", t) for t in _chain_list(text, m.end()))
    for m in _RES_RE.finditer(text):
        if _negated(text, m.start()):
            continue
        nums = re.findall(r"\d+", m.group(1))   # a range "10-20" gives its two ends; `:10-20` covers both
        out.extend(("residue", n) for n in nums)
    for m in _CODE_RE.finditer(text):
        t = m.group(1)
        if t in _NOT_CODES or _negated(text, m.start()) or re.match(r"^[A-Z0-9]$", t):
            continue
        if re.search(r"\bchains?\s+$", text[max(0, m.start() - 8):m.start()]):
            continue
        out.append(("code", t))
    seen, uniq = set(), []
    for k in out:
        if k not in seen:
            seen.add(k)
            uniq.append(k)
    return uniq


def _chains_in(text: str) -> set:
    found = set()
    for seg in re.findall(r"/([A-Za-z0-9,\-]+)", text):
        for part in seg.split(","):
            if "-" in part and len(part) == 3:
                a, b = part[0], part[2]
                found |= {chr(c) for c in range(ord(a), ord(b) + 1)}
            elif part:
                found.add(part)
    for m in re.finditer(r"[\"']?chains?[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9](?:\s*,\s*[A-Za-z0-9])*)", text):
        found |= set(re.findall(r"[A-Za-z0-9]", m.group(1)))
    return found


def _numbers_in(text: str) -> set:
    found = set()
    for seg in re.findall(r":([0-9][0-9,\-]*)", text):
        for part in seg.split(","):
            if "-" in part:
                a, _, b = part.partition("-")
                if a.isdigit() and b.isdigit() and int(b) - int(a) < 5000:
                    found |= {str(i) for i in range(int(a), int(b) + 1)}
            elif part.isdigit():
                found.add(part)
    found |= set(re.findall(r"(?<![A-Za-z#.:@/])\b(\d+)\b", re.sub(r"#[\d.]+", " ", text)))
    return found


def missing(ids: Iterable[Tuple[str, str]], used_texts: Iterable[str], in_scene: Callable[[str, str], bool]) -> List[Tuple[str, str]]:
    """The typed ids that exist in the scene and appear in none of the texts (commands and tool arguments)."""
    blob = "\n".join(used_texts)
    chains, nums, low = _chains_in(blob), _numbers_in(blob), blob.lower()
    out = []
    for kind, tok in ids:
        if kind == "chain" and tok in chains:
            continue
        if kind == "residue" and tok in nums:
            continue
        if kind == "code" and re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(tok.lower()), low):
            continue
        try:
            if not in_scene(kind, tok):
                continue
        except Exception:  # noqa: BLE001
            continue
        out.append((kind, tok))
    return out


def render(miss: List[Tuple[str, str]]) -> str:
    if not miss:
        return ""
    names = {"chain": "chain %s", "residue": "residue %s", "code": "%s"}
    said = ", ".join(names[k] % t for k, t in miss[:6])
    return ("The request names %s, and it is in the open structure, but no command or tool call of this request "
            "has used it yet. If the request is about it, include it." % said)
