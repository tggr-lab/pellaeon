"""Schema linking for chains: the request's words against the open structures' own chain names (the mmCIF entity
description and the UniProt entry name of each chain). Pellaeon states the mapping; the model still decides what to
do. A word that matches every chain of a model says nothing about chains and is left out; so is a common word of
requests ("binding", "site", "surface") that also occurs in descriptions. Pure Python; the state supplies the
chains (bridge state: chain `description_full`, `entry_names`)."""
from __future__ import annotations

import re
from typing import Any, Dict, List

_ENTRY_RE = re.compile(r"\b[A-Z0-9]{1,6}_[A-Z0-9]{2,5}\b", re.I)
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'-]{3,}")
# words of requests that also turn up in descriptions without naming the chain the user means
_COMMON = {
    "protein", "proteins", "chain", "chains", "structure", "structures", "complex", "domain", "domains", "fragment",
    "subunit", "subunits", "binding", "bound", "site", "sites", "pocket", "ligand", "ligands", "surface", "residue",
    "residues", "atom", "atoms", "helix", "helices", "strand", "strands", "sheet", "loop", "loops", "color", "colour",
    "show", "hide", "open", "make", "with", "from", "that", "this", "them", "these", "those", "into", "onto", "only",
    "each", "every", "other", "rest", "whole", "part", "parts", "region", "model", "models", "copy", "copies", "form",
    "type", "factor", "like", "just", "please", "want", "would", "could", "should", "about", "around", "near", "between",
    "cartoon", "cartoons", "ribbon", "stick", "sticks", "sphere", "spheres", "label", "labels", "transparent", "image",
    "figure", "picture", "save", "view", "zoom", "light", "dark", "black", "white", "blue", "green", "yellow", "gold",
    "orange", "purple", "pink", "gray", "grey", "cyan", "magenta", "salmon", "tan", "brown", "small", "large", "long",
    "short", "high", "half", "same", "different", "compare", "align", "both",
}


_NOT_A_NAME_RE = re.compile(r"\b(?:alpha|beta|gamma|pi|3[- ]?10)[- ]?(?:helix|helices|helical|sheets?|strands?|carbons?|"
                            r"turns?|barrels?|hairpins?|bulges?)\b", re.I)
# a word before one of these describes atoms or a property, not a chain: "heavy atoms", "zinc ions", "peptide bonds",
# "hydrophobic core" (each would map to a chain of that name)
_THING_AFTER_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9'-]{3,})[- ](?:atoms?|ions?|bonds?|core|cores|surface|residues?|"
                             r"side[- ]?chains?|groups?|contacts?|interactions?|charges?|density|layer|bilayer|"
                             r"pocket|site|sites|patch|patches|potential|coloring|colouring)\b", re.I)


def _stem(w: str) -> str:
    w = re.sub(r"'s$", "", w.lower()).strip("'-")
    for suf in ("ies", "s"):              # "membranes" -> "membrane", "boxes" stays near enough
        if w.endswith(suf) and len(w) - len(suf) >= 4 and not w.endswith(("us", "ss", "is")):
            return w[: -len(suf)] + ("y" if suf == "ies" else "")
    return w


def _desc_stems(desc: str) -> set:
    return {_stem(w) for w in re.findall(r"[A-Za-z][A-Za-z0-9]+", desc or "")}


def named_chains(request: str, models: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """[{"word", "model", "chains", "description"}] for each request word or entry name that names some, not all,
    of a model's chains."""
    # "alpha helices", "beta sheet", "alpha carbons": secondary structure and atoms, not the alpha or beta chains
    text = _NOT_A_NAME_RE.sub(" ", request or "")
    text = _THING_AFTER_RE.sub(" ", text)
    out: List[Dict[str, Any]] = []
    entries = {e.upper() for e in _ENTRY_RE.findall(text)}
    words = []
    for w in _WORD_RE.findall(text):
        s = _stem(w)
        if w.lower() in _COMMON or s in _COMMON or w.upper() in entries:
            continue
        if s not in words:
            words.append(s)
    # a word found in the chain names of two or more open models names the models ("four kinase structures"),
    # not chains of one of them: left out (EVE1: "kinase" -> #1/A..D sent two models to chain A only)
    models_with = {}
    for m in models or []:
        for c in (m.get("all_chains") or m.get("chains") or []):
            for st in _desc_stems(c.get("description_full") or c.get("description") or "") & set(words):
                models_with.setdefault(st, set()).add(str(m.get("id")))
    words = [w for w in words if len(models_with.get(w, ())) < 2]
    for m in models or []:
        chains = [c for c in (m.get("all_chains") or m.get("chains") or []) if c.get("id")]
        if len(chains) < 2:
            continue
        mid = str(m.get("id") or "")
        by_key: Dict[str, List[Dict[str, Any]]] = {}
        for c in chains:
            names = {str(n).upper() for n in (c.get("entry_names") or [])}
            for e in entries & names:
                by_key.setdefault(e, []).append(c)
            stems = _desc_stems(c.get("description_full") or c.get("description") or "")
            for s in words:
                if s in stems:
                    by_key.setdefault(s, []).append(c)
        for key, hit in by_key.items():
            kinds = {c.get("polymer") for c in hit}
            same_kind = [c for c in chains if c.get("polymer") in kinds]
            if len(hit) >= len(same_kind):
                continue                       # every chain of that kind (all protein chains): says nothing about which
            descs = sorted({(c.get("description_full") or c.get("description") or "").strip() for c in hit})
            out.append({"word": key, "model": mid, "chains": [str(c["id"]) for c in hit],
                        "description": "; ".join(d for d in descs if d)[:120]})
    return out


def render(found: List[Dict[str, Any]]) -> str:
    """One line for the model, or "" when nothing matched."""
    if not found:
        return ""
    parts = ['"%s" = %s/%s%s' % (f["word"], f["model"], ",".join(f["chains"]),
                                   " (%s)" % f["description"] if f.get("description") else "") for f in found[:6]]
    return ("Chains whose names in the file contain words of the request: " + "; ".join(parts)
            + ". If those words mean these proteins, these are their chains.")
