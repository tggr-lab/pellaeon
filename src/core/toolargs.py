"""The front door for tool arguments: how a model lays out a call is Pellaeon's job to read, not the model's to
get right. Every rule here comes from a call a small model actually got wrong (the right tool, the wrong arguments). Pure Python, no ChimeraX: a repaired spec is only a candidate, and
the caller keeps it only when ChimeraX reads it and the original was refused or matched nothing."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

# words a model writes where ChimeraX wants one of its built-in classes
_CLASS_WORDS = {
    "protein": "protein", "proteins": "protein", "peptide": "protein",
    "nucleic": "nucleic", "nucleotide": "nucleic", "nucleotides": "nucleic", "dna": "nucleic", "rna": "nucleic",
    "ligand": "ligand", "ligands": "ligand",
    "solvent": "solvent", "water": "solvent", "waters": "solvent",
    "ion": "ions", "ions": "ions",
    "helix": "helix", "helices": "helix", "helical": "helix",
    "strand": "strand", "strands": "strand", "sheet": "strand", "sheets": "strand", "beta": "strand",
    "coil": "coil", "coils": "coil", "loop": "coil", "loops": "coil",
    "backbone": "backbone", "sidechain": "sidechain", "sidechains": "sidechain",
    "calpha": "@CA",          # not "ca": that is also calcium
}
_AMINO = {
    "alanine": "ALA", "arginine": "ARG", "asparagine": "ASN", "aspartate": "ASP", "cysteine": "CYS", "glutamine": "GLN",
    "glutamate": "GLU", "glycine": "GLY", "histidine": "HIS", "isoleucine": "ILE", "leucine": "LEU", "lysine": "LYS",
    "methionine": "MET", "phenylalanine": "PHE", "proline": "PRO", "serine": "SER", "threonine": "THR",
    "tryptophan": "TRP", "tyrosine": "TYR", "valine": "VAL",
}
_NULLS = {"", "null", "none", "nil", "undefined", "n/a"}
_ATTRIBUTES = {"bfactor": "bfactor", "bfactors": "bfactor", "b-factor": "bfactor", "b-factors": "bfactor",
               "b_factor": "bfactor", "b factor": "bfactor", "temperature": "bfactor", "tempfactor": "bfactor",
               "plddt": "bfactor", "confidence": "bfactor",
               "occupancy": "occupancy", "occupancies": "occupancy"}
_METHODS = {"xray": "xray", "x-ray": "xray", "x ray": "xray", "crystal": "xray", "crystallography": "xray",
            "x-ray diffraction": "xray", "em": "em", "cryoem": "em", "cryo-em": "em", "cryo em": "em",
            "electron microscopy": "em", "nmr": "nmr", "solution nmr": "nmr"}
_MOLECULES = {"protein": "protein", "proteins": "protein", "rna": "rna", "dna": "dna"}
_SPEC_START = ("#", "/", ":", "@")


def _word(tok: str) -> Optional[str]:
    """A plain word as a ChimeraX spec term, or None when it is not one we know."""
    low = tok.lower()
    if low in _CLASS_WORDS:
        return _CLASS_WORDS[low]
    stem = low[:-1] if low.endswith("s") else low
    if stem in _AMINO:
        return ":" + _AMINO[stem]
    return None


def spec_candidate(text: str) -> Optional[str]:
    """One canonical rewrite of a mis-written atom spec, or None when there is nothing safe to offer.
    `#1,protein,helix` -> `#1 & protein & helix`; `spec:solvent` -> `solvent`; `#1/A:protein @CA` ->
    `#1/A & protein & @CA`; `#1 histidine` -> `#1 & :HIS`; `#1/A:.*@CA` -> `#1/A@CA`; `:beta` -> `strand`.
    The parts are intersected, because that is what every stored case meant; two model or chain specs side by side
    could be a union, so those are left alone."""
    t = (text or "").strip().strip("\"'").strip()
    t = re.sub(r"^(?:spec|selection|atoms?|target)\s*[:=]\s*", "", t, flags=re.I)
    if not t:
        return None
    t = re.sub(r"\s*(?:&|\band\b)\s*", " ", t, flags=re.I)
    terms: List[str] = []
    for chunk in t.split():
        pieces = [p for p in chunk.split(",") if p]
        merged: List[str] = []
        for p in pieces:
            # a comma inside a spec (`/A,B`, `@OE1,OE2`, `:GLY,ALA`) stays; before a new term it separates
            if merged and merged[-1].startswith(_SPEC_START) and not p.startswith(_SPEC_START) and _word(p) is None:
                merged[-1] += "," + p
            else:
                merged.append(p)
        terms.extend(merged)
    out: List[str] = []
    for term in terms:
        if term.startswith("@@"):
            continue                                    # an attribute test is not part of what to count
        if term.startswith(_SPEC_START):
            term = re.sub(r":\.?\*(?=@|$)", "", term)   # `:.*@CA`, `:*`: "any residue" written as a pattern
            m = re.match(r"^([#/][^:@]*)?:([A-Za-z]+)(@.*)?$", term)
            cls = _word(m.group(2)) if m else None
            if m and cls and len(m.group(2)) > 3:        # `#1/A:protein`, `:beta`: a class written as a residue name
                out.extend(x for x in (m.group(1), cls, m.group(3)) if x)
            elif term:
                out.append(term)
        else:
            w = _word(term)
            if w is None:
                return None
            out.append(w)
    if not out or sum(1 for x in out if x.startswith(("#", "/"))) > 1:
        return None
    seen: List[str] = []
    for x in out:
        if x not in seen:
            seen.append(x)
    return " & ".join(seen)


def _is_null(v: Any) -> bool:
    return v is None or (isinstance(v, str) and v.strip().lower() in _NULLS)


def clean(args: Dict[str, Any], props: Dict[str, Any], required: List[str]) -> Tuple[Dict[str, Any], List[str]]:
    """Rules that hold for every tool: an optional argument sent as null or empty was not sent; an enum value is
    matched without case and by a unique prefix, and a value outside the enum is dropped when the argument is optional
    (the tool then uses its default) instead of failing the call."""
    out: Dict[str, Any] = {}
    notes: List[str] = []
    for k, v in (args or {}).items():
        if k not in required and _is_null(v):
            continue
        enum = (props.get(k) or {}).get("enum") if isinstance(props.get(k), dict) else None
        if enum and isinstance(v, str) and v not in enum:
            low = v.strip().lower()
            hits = [e for e in enum if str(e).lower() == low] or [e for e in enum if low and str(e).lower().startswith(low)]
            if len(hits) == 1:
                v = hits[0]
            elif k not in required:
                notes.append("%s=%r is not one of %s; left out" % (k, v, ", ".join(map(str, enum))))
                continue
        out[k] = v
    return out, notes


def count_atoms_args(args: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    out = dict(args or {})
    notes: List[str] = []
    spec = str(out.get("spec") or "")
    if re.search(r"@@\s*b-?factor", spec, re.I) and _is_null(out.get("attribute")):
        out["attribute"] = "bfactor"                     # `#1/A@CA,@@bfactor>max`: asked as a spec test
    attr = out.get("attribute")
    if isinstance(attr, str) and attr.strip():
        low = attr.strip().lower()
        if low in _ATTRIBUTES:
            out["attribute"] = _ATTRIBUTES[low]
        else:
            # 'helix', 'count', 'missing', 'radius_of_gyration': the result carries these without being asked
            out.pop("attribute")
            notes.append("attribute=%r is not an atom attribute (only bfactor and occupancy are); the result already "
                         "lists counts, per-chain numbers, secondary structure and distances" % attr)
    return out, notes


def search_pdb_args(args: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    out = dict(args or {})
    notes: List[str] = []
    for key, table in (("method", _METHODS), ("molecule", _MOLECULES)):
        v = out.get(key)
        if not isinstance(v, str) or not v.strip():
            continue
        low = v.strip().lower()
        if low in table:
            out[key] = table[low]
            continue
        out.pop(key)                                     # `method='tRNA'`: a search word in the wrong slot
        if key == "method" and low in _MOLECULES and _is_null(out.get("molecule")):
            out["molecule"] = _MOLECULES[low]
        elif low not in str(out.get("query") or "").lower():
            out["query"] = (str(out.get("query") or "") + " " + v.strip()).strip()
        notes.append("%s=%r is not a %s; used as a search word" % (key, v, key))
    return out, notes


_PER_TOOL = {"count_atoms": count_atoms_args, "search_pdb": search_pdb_args}


def normalise(name: str, args: Dict[str, Any], parameters: Optional[Dict[str, Any]]) -> Tuple[Dict[str, Any], List[str]]:
    """(args, notes) for a call about to be dispatched. Well-formed calls come back unchanged with no notes."""
    if not isinstance(args, dict):
        return args, []
    params = parameters or {}
    out, notes = clean(args, params.get("properties") or {}, list(params.get("required") or []))
    fn = _PER_TOOL.get(name)
    if fn:
        out, more = fn(out)
        notes += more
    return out, notes


_SEQ_RUN_RE = re.compile(r"(\bsequence\s*[=:]\s*)([A-Z*-]+(?:\s+[A-Z*-]+)+)(?=\s+[a-z_]+\s*[=:]|\s*$)")


def join_spaced_sequence(rest: str) -> str:
    """`sequence=GGCAG GGCAG CGCAG start=34`: a sequence pasted in blocks is one value, not four arguments."""
    return _SEQ_RUN_RE.sub(lambda m: m.group(1) + re.sub(r"\s+", "", m.group(2)), rest or "")
