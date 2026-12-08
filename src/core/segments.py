"""Residue groups computed exactly, for the residue_groups tool: secondary-structure segments (helix, strand,
coil) with length and ordinal filters, and the first or last residues of a chain. Residue lists in, segments and
ChimeraX specs out. ChimeraX-free; the bridge (analysis.residue_groups) reads the residues and checks every spec.

Conventions, stated in every result:
- helix and strand are ChimeraX's own flags (Residue.is_helix / is_strand: the file's HELIX/SHEET records, or
  dssp when the file has none); coil is every polymer residue with coordinates that is neither.
- a segment is a run of residues of one kind, in chain order, that breaks at a chain break (unmodelled residues or
  no bond to the previous residue) and, for helix and strand, where ChimeraX starts a new element (a new ss_id):
  a kinked helix ChimeraX splits in two counts as two helices.
- secondary-structure groups are computed for protein chains only.
- the ordinal of a segment is its place among all segments of that kind in its chain, counted from the N terminus;
  the `ordinal` argument picks among the segments left after the length filters (per chain).
"""
from __future__ import annotations

import re
from collections import Counter
from bisect import bisect_left, bisect_right
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

HELIX, STRAND, COIL = "helix", "strand", "coil"
FIRST, LAST, ENDS = "first", "last", "ends"
SS_GROUPS = (HELIX, STRAND, COIL)
END_GROUPS = (FIRST, LAST, ENDS)
GROUPS = SS_GROUPS + END_GROUPS

CONVENTION = {
    HELIX: "helix = residues ChimeraX flags as helix (file records, or dssp); a new ChimeraX helix id starts a new helix",
    STRAND: "strand = residues ChimeraX flags as strand (file records, or dssp); a new ChimeraX strand id starts a new strand",
    COIL: "coil (loops) = protein residues with coordinates that ChimeraX flags as neither helix nor strand",
    FIRST: "first = the first residue(s) with coordinates of each polymer chain, in chain order",
    LAST: "last = the last residue(s) with coordinates of each polymer chain, in chain order",
    ENDS: "ends = the first and the last residue(s) with coordinates of each polymer chain, in chain order",
}
SEGMENT_NOTE = ("Segments break at chain breaks (unmodelled residues) and where the secondary structure changes. "
                "ordinal = place among all %s segments of its chain from the N terminus.")

_SYNONYMS = {
    "helix": HELIX, "helices": HELIX, "helixes": HELIX, "alpha": HELIX, "alpha helix": HELIX, "alpha helices": HELIX, "h": HELIX,
    "strand": STRAND, "strands": STRAND, "beta": STRAND, "beta strand": STRAND, "beta strands": STRAND, "sheet": STRAND,
    "sheets": STRAND, "beta sheet": STRAND, "e": STRAND,
    "coil": COIL, "coils": COIL, "loop": COIL, "loops": COIL, "turn": COIL, "turns": COIL, "c": COIL,
    "first": FIRST, "n-terminal": FIRST, "n-terminus": FIRST, "nterm": FIRST, "n terminus": FIRST, "n-term": FIRST, "start": FIRST,
    "last": LAST, "c-terminal": LAST, "c-terminus": LAST, "cterm": LAST, "c terminus": LAST, "c-term": LAST, "end": LAST,
    "ends": ENDS, "termini": ENDS, "both": ENDS, "first and last": ENDS, "first last": ENDS, "first,last": ENDS,
}
_ORDINAL_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8,
                  "ninth": 9, "tenth": 10, "last": -1, "penultimate": -2, "second last": -2, "second to last": -2}

MAX_LISTED = 40     # segments listed one by one; the spec and the counts always cover all of them


class Res(NamedTuple):
    """One polymer residue with coordinates, in chain order."""
    number: int
    icode: str = ""
    ss: str = COIL          # helix | strand | coil
    ss_id: int = 0
    brk: bool = False       # a chain break before this residue (unmodelled residues, or not bonded to the previous)

    @property
    def key(self) -> Tuple[int, str]:
        return (int(self.number), (self.icode or "").strip())


class Chain(NamedTuple):
    model: str                      # '#1', '#1.2'
    chain: str                      # 'A'
    residues: List[Res]             # polymer residues with coordinates, in chain order
    protein: bool = True
    others: List[Tuple[int, str]] = []   # (number, icode) of the model's other residues with this chain id
    #                                       (ligands, waters, ions): a range in a spec must not catch them


def label(key: Tuple[int, str]) -> str:
    return "%d%s" % (key[0], key[1])


# ---------------------------------------------------------------------------------------------------- arguments

def norm_group(text: Any) -> Optional[str]:
    t = re.sub(r"[\s_]+", " ", str(text or "").strip().lower()).strip()
    t = re.sub(r"\s*(segments?|elements?|residues?)$", "", t).strip() or t
    return _SYNONYMS.get(t) or (_SYNONYMS.get(t[:-1]) if t.endswith("s") else None)


def norm_ordinal(value: Any) -> Tuple[Optional[int], Optional[str]]:
    """(ordinal, error). None = every segment. 1 first, 2 second, -1 last, -2 second to last."""
    if value is None or isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        if value != int(value):
            return None, "ordinal must be a whole number, not %r" % value
        v = int(value)
        return (None, None) if v == 0 else (v, None)
    t = re.sub(r"\s+", " ", str(value).strip().lower())
    if t in ("", "every", "all", "each", "any", "none", "0"):
        return None, None
    if t in _ORDINAL_WORDS:
        return _ORDINAL_WORDS[t], None
    m = re.fullmatch(r"(-?\d+)(?:st|nd|rd|th)?", t)
    if m:
        v = int(m.group(1))
        return (None, None) if v == 0 else (v, None)
    m = re.fullmatch(r"(\d+)(?:st|nd|rd|th)? (?:to |from (?:the )?)?last", t)
    if m:
        return -int(m.group(1)), None
    return None, "ordinal must be a number like 1, 2 or -1 (last), not %r" % value


def norm_count(value: Any, name: str) -> Tuple[Optional[int], Optional[str]]:
    """(positive int or None, error)."""
    if value is None or value == "" or isinstance(value, bool):
        return None, None
    try:
        f = float(str(value).strip())
    except ValueError:
        return None, "%s must be a whole number, not %r" % (name, value)
    if f != int(f) or f < 0:
        return None, "%s must be a whole number of residues, not %r" % (name, value)
    return int(f), None


# ---------------------------------------------------------------------------------------------------- segments

def split_segments(residues: Sequence[Res], kind: str) -> List[Tuple[int, int]]:
    """Index runs [i, j] (inclusive) of residues of `kind`: a run ends at a chain break, at a change of kind and,
    for helix and strand, at a change of ss_id."""
    out: List[Tuple[int, int]] = []
    start = None
    for i, r in enumerate(residues):
        if r.ss != kind:
            if start is not None:
                out.append((start, i - 1))
                start = None
            continue
        if start is not None:
            prev = residues[i - 1]
            if r.brk or (kind != COIL and r.ss_id != prev.ss_id):
                out.append((start, i - 1))
                start = None
        if start is None:
            start = i
    if start is not None:
        out.append((start, len(residues) - 1))
    return out


# ---------------------------------------------------------------------------------------------------- specs

def in_range(key: Tuple[int, str], start: Tuple[int, str], end: Tuple[int, str]) -> bool:
    """Whether ChimeraX's ':start-end' matches residue `key`, written after the matcher in
    chimerax/core/commands/atomspec.py (res_id_matcher): a blank insertion code sorts before any letter, and when
    start and end share a number only the start is tested (so ':100-100B' matches every 100x)."""
    seq, ic = key
    s_seq, s_ic = start
    e_seq, e_ic = end
    if seq < s_seq or seq > e_seq:
        return False
    if s_seq < seq < e_seq:
        return True
    if seq == s_seq:
        if not ic and not s_ic:
            return True
        if ic and not s_ic:
            return True
        if not ic and s_ic:
            return False
        return s_ic <= ic
    if not ic and not e_ic:
        return True
    if ic and not e_ic:
        return False
    if not ic and e_ic:
        return True
    return ic <= e_ic


def _sortkey(k: Tuple[int, str]) -> Tuple[int, str]:
    return (k[0], k[1])     # '' sorts before any letter, as in the matcher


def compact_ranges(selected: Sequence[Tuple[int, str]], universe: Sequence[Tuple[int, str]]) -> List[str]:
    """The residue part of a spec ('12-20', '45', '100A-100C') for `selected` (keys in chain order), such that
    within `universe` (every residue key of the chain id in the model, selected ones included) each range matches
    exactly the selected residues it stands for. A range never spans a residue that is not selected, a residue
    numbered out of order (a fusion numbered 1002-1161 inside 30-341) or a same-chain ligand or water."""
    if not selected:
        return []
    uni = sorted(universe, key=_sortkey)
    out: List[str] = []
    i = 0
    n = len(selected)
    while i < n:
        a = selected[i]
        j = i
        while j + 1 < n:
            b = selected[j + 1]
            if not _range_exact(a, b, selected[i:j + 2], uni):
                break
            j += 1
        b = selected[j]
        out.append(label(a) if j == i else "%s-%s" % (label(a), label(b)))
        i = j + 1
    return out


def _range_exact(a, b, members, uni) -> bool:
    if _sortkey(b) <= _sortkey(a):
        return False
    if a[0] == b[0]:
        hits = [k for k in uni if k[0] == a[0] and in_range(k, a, b)]
    else:
        lo = bisect_left(uni, _sortkey(a))
        hi = bisect_right(uni, _sortkey(b))
        hits = uni[lo:hi]
    if len(hits) != len(members):
        return False
    return sorted(hits) == sorted(members)


def model_spec(model: str, chain_parts: Sequence[Tuple[str, List[str]]]) -> str:
    """'#1/A:12-20,45/B:3-9' (the form ChimeraX writes itself); a chain with no residue part is left out."""
    parts = ["/%s:%s" % (c, ",".join(r)) for c, r in chain_parts if r]
    return (model + "".join(parts)) if parts else ""


# ---------------------------------------------------------------------------------------------------- the tool

def residue_groups(chains: Sequence[Chain], group: str, min_length: Any = None, max_length: Any = None,
                   ordinal: Any = None, count: Any = None, compact: bool = True, keep_keys: bool = False) -> Dict[str, Any]:
    """The residue_groups result for these chains (already restricted to what the user's spec names).
    compact=False writes every residue on its own (the fallback when a range spec selected other residues);
    keep_keys=True leaves each segment's residue keys in '_keys' and all of them in '_picked' for the caller's check."""
    ranges = compact_ranges if compact else (lambda sel, uni: [label(x) for x in sel])
    g = norm_group(group)
    if g is None:
        return {"error": "group must be one of: helix, strand, coil (loops), first, last, ends (first and last); not %r" % group}
    lo, e1 = norm_count(min_length, "min_length")
    hi, e2 = norm_count(max_length, "max_length")
    ordv, e3 = norm_ordinal(ordinal)
    k, e4 = norm_count(count, "count")
    errs = [e for e in (e1, e2, e3, e4) if e]
    if errs:
        return {"error": "; ".join(errs)}
    if lo is not None and hi is not None and lo > hi:
        return {"error": "min_length %d is more than max_length %d" % (lo, hi)}
    if not chains:
        return {"error": "No polymer chain matches."}

    segs: List[Dict[str, Any]] = []
    picked: Dict[Tuple[str, str], List[Tuple[int, str]]] = {}
    notes: List[str] = []
    skipped_nucleic: List[str] = []
    no_ss: List[str] = []
    for ch in chains:
        rs = list(ch.residues)
        if not rs:
            continue
        name = "%s/%s" % (ch.model, ch.chain)
        if g in SS_GROUPS:
            if not ch.protein:
                skipped_nucleic.append(name)
                continue
            if len(rs) >= 20 and not any(r.ss in (HELIX, STRAND) for r in rs):
                no_ss.append(name)
            runs = split_segments(rs, g)
            numbered = [(n + 1, i, j) for n, (i, j) in enumerate(runs)]
            kept = [(n, i, j) for n, i, j in numbered
                    if (lo is None or j - i + 1 >= lo) and (hi is None or j - i + 1 <= hi)]
            if ordv is not None:
                idx = ordv - 1 if ordv > 0 else len(kept) + ordv
                kept = [kept[idx]] if 0 <= idx < len(kept) else []
            for n, i, j in kept:
                keys = [r.key for r in rs[i:j + 1]]
                picked.setdefault((ch.model, ch.chain), []).extend(keys)
                segs.append({"chain": name, "start": label(keys[0]), "end": label(keys[-1]), "length": len(keys),
                             "ordinal": n, "_keys": keys})
        else:
            kk = k or 1
            ends = []
            if g in (FIRST, ENDS):
                ends.append(("first", rs[:kk]))
            if g in (LAST, ENDS):
                ends.append(("last", rs[-kk:]))
            seen = set()
            for which, part in ends:
                keys = [r.key for r in part if r.key not in seen]
                seen.update(keys)
                if not keys:
                    continue
                picked.setdefault((ch.model, ch.chain), []).extend(keys)
                segs.append({"chain": name, "start": label(keys[0]), "end": label(keys[-1]), "length": len(keys),
                             "which": which, "_keys": keys})
            if g == ENDS and len(rs) <= 2 * kk:
                notes.append("%s has only %d residues: its ends overlap" % (name, len(rs)))

    # one spec per model, chains in the order given
    universes: Dict[Tuple[str, str], List[Tuple[int, str]]] = {}
    for ch in chains:
        universes[(ch.model, ch.chain)] = [r.key for r in ch.residues] + list(ch.others)
    per_model: Dict[str, List[Tuple[str, List[str]]]] = {}
    for ch in chains:
        keys = picked.get((ch.model, ch.chain))
        if not keys:
            continue
        order = {kk: n for n, kk in enumerate(r.key for r in ch.residues)}
        keys = sorted(set(keys), key=lambda kk: order[kk])
        per_model.setdefault(ch.model, []).append((ch.chain, ranges(keys, universes[(ch.model, ch.chain)])))
    spec = " ".join(s for s in (model_spec(m, parts) for m, parts in per_model.items()) if s)
    for s in segs:
        s["spec"] = "%s:%s" % (s["chain"], ",".join(ranges(s["_keys"], universes[_ck(s["chain"])])))
        if g in SS_GROUPS:
            mid = s["_keys"][(len(s["_keys"]) - 1) // 2]
            s["middle"] = "%s:%s" % (s["chain"], label(mid))
        if not keep_keys:
            s.pop("_keys", None)
    dupes = []
    for (m, c), keys in picked.items():
        tally = Counter(universes[(m, c)])
        for kk in set(keys):
            if tally[kk] > 1:
                dupes.append("%s/%s:%s" % (m, c, label(kk)))
    total = sum(len(set(v)) for v in picked.values())

    out: Dict[str, Any] = {"group": g, "convention": CONVENTION[g]}
    filt = []
    if lo is not None:
        filt.append("at least %d residues" % lo)
    if hi is not None:
        filt.append("at most %d residues" % hi)
    if filt:
        out["length_filter"] = " and ".join(filt)
    if ordv is not None and g in SS_GROUPS:
        out["ordinal_filter"] = ("segment %d of each chain" % ordv if ordv > 0 else
                                 "segment %d from the end of each chain" % -ordv) + (" after the length filter" if filt else "")
    if g in END_GROUPS and (k or 1) > 1:
        out["count"] = k
    out["spec"] = spec
    out["residues"] = total
    out["segments_found"] = len(segs)
    if g in SS_GROUPS:
        out["note"] = SEGMENT_NOTE % g
    out["segments"] = segs[:MAX_LISTED]
    if len(segs) > MAX_LISTED:
        notes.append("%d segments; the first %d are listed, the spec covers all" % (len(segs), MAX_LISTED))
    if not segs:
        notes.append("No %s%s matches%s." % (g, " segment" if g in SS_GROUPS else " residue",
                                             " these filters" if (filt or ordv is not None) else ""))
    if skipped_nucleic:
        notes.append("Not protein, no secondary structure computed: %s" % ", ".join(skipped_nucleic[:8]))
    if no_ss:
        notes.append("No helix or strand is assigned in %s; the assignment may be missing (the dssp command computes one)"
                     % ", ".join(no_ss[:8]))
    if dupes:
        notes.append("These residue numbers occur twice in their chain, so the spec also matches the other residue: %s"
                     % ", ".join(sorted(dupes)[:8]))
    if notes:
        out["notes"] = notes
    if keep_keys:
        out["_picked"] = {"%s/%s" % mc: sorted(set(v)) for mc, v in picked.items()}
        out["_segment_keys"] = [s["_keys"] for s in segs]
        for s in segs:
            s.pop("_keys", None)
    return out


def _ck(name: str) -> Tuple[str, str]:
    m, c = name.split("/", 1)
    return (m, c)
