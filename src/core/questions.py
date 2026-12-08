"""The question route: a question whose answer is a number computed from the open structure is recognised here,
the call that computes it is written here (the atom spec included), and the sentence that states the result is
rendered here from the fields the tool returned. The model words the reply; it no longer decides whether to compute,
which call to make, how to write the spec, or which field holds the answer.

Pure Python. `route(request, state)` returns None whenever anything is unclear (no structure, two structures and none
named, a chain that is not there, a form not in the table), and then nothing changes for the turn."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .toolargs import _AMINO

_CODES = set(_AMINO.values())
# three-letter codes that are also English words: only read as a residue when written in capitals
_WORDY = {"HIS", "MET", "ASP", "SER", "PRO", "VAL", "ALA", "ARG", "ILE", "LEU", "THR", "TYR", "GLU", "GLN", "ASN", "CYS", "PHE", "TRP", "LYS", "GLY"}
_ASK_RE = re.compile(r"(?:\b(?:how many|how much|how close|how near|how far|how big|how large|how compact|what|what's|whats|which|"
                     r"where|number of|count|percent\w*|fraction|proportion|give me|tell me|report|average|avg|mean|is there|"
                     r"are there|does|highest|lowest|largest|smallest|shortest|closest|minimum|maximum|radius of gyration|rg)\b"
                     r"|#\s?of\b|\bno\. of\b)", re.I)
_COUNT = r"(?:\bhow many|\bnumber of|\bcount(?: of| the)?|#\s?of|\bno\. of|\btotal(?: number of)?)\s+(?:[\w-]+\s+){0,3}?"
# a request to do something is not a question, whatever it measures on the way ("label the residue with the highest B-factor")
_DO_RE = re.compile(r"^\s*(?:please\s+|pls\s+|can you\s+|could you\s+|now\s+|then\s+)*(label|colou?r|show|hide|select|display|open|save|"
                    r"align|superpose|superimpose|make|draw|highlight|zoom|focus|turn|set|add|remove|delete|close|mutate|"
                    r"render|rotate|move|put|mark|tag|undo|fetch|load)\b", re.I)


# a question about structures in general, not about the one that is open ("how many waters does a typical 2 A
# structure have?", "what does a high B-factor mean?"): the model's knowledge answers it, not a measurement
_GENERAL_RE = re.compile(r"\b(typical\w*|normal\w*|usual\w*|in general|generally|ballpark|rule of thumb|on average|"
                         r"mean\w* physically|what does\b.*\bmean|difference between|should i|counts? as|per turn|one turn|"
                         r"cut-?off|threshold|acceptable|reasonable|expect(?:ed)?|how do i|how to|how can i|which command|"
                         r"what command|what(?:'s| is) an?\b|defin\w+|why|these days|nowadays|a well[- ]refined|"
                         r"an? (?:alpha[- ])?(?:helix|helical protein|beta barrel|antibody|nucleosome|typical))\b", re.I)


# a question about a subset no rule here can write: "waters within 3.5 A of the ligand", "lysines on the surface",
# "glycines in the first 50 residues", "how many helices". Routing it would answer a different, wider question, so
# the route steps aside and the model works it out with the tools.
_RESTRICTED_RE = re.compile(
    r"\b(?:within|near(?:by|est)?|around|adjacent|next to|close to|in contact|contact\w*|touch\w*|interact\w*|bind(?:s|ing)?(?:\s+to)?|"
    r"bound to (?!chain)|coordinat\w+|surface|buried|exposed|accessible|interface|pocket|binding site|active site|"
    r"first|last|excluding|except|other than|apart from|not counting|without|outside|inside|"
    r"disordered|ordered|flexible|rigid|conserved|hydrophobic|polar|charged|aromatic|acidic|basic|modified|phosphorylat\w+|glycosylat\w+|mutat\w+|"
    r"(?:above|below|over|under|greater than|less than|more than|fewer than|at least|at most|exceed\w*)\s+\d|"
    r"how many (?:alpha[- ])?(?:helices|helixes|strands|sheets|beta[- ]sheets|loops|turns|domains|segments)|number of (?:helices|strands|sheets|loops|domains)|"
    r"residues?\s+\d+\s*(?:-|to|through)\s*\d+|between residues?)\b", re.I)


# ... unless the range or the closeness is what is asked: "the sequence of residues 10 to 20", "how close does X get
# to Y", "the closest contact between chain A and chain B". A count or a share of something restricted never is.
_RESTRICTION_IS_THE_QUESTION_RE = re.compile(
    r"^(?!.*\b(?:how many|count|number of|fraction|percent\w*|share|proportion|average|mean|b-?factors?)\b)"
    r".*\b(?:sequence|one-letter|how close|closest (?:approach|contact|distance)|shortest distance|minimum distance|smallest distance|nearest approach)\b", re.I | re.S)


@dataclass
class Answer:
    text: str
    must: List[List[str]] = field(default_factory=list)     # each group: one of these must be in the reply


@dataclass
class Route:
    kind: str
    tool: str
    args: Dict[str, Any]
    render: Optional[Callable[[Dict[str, Any]], Optional[Answer]]] = None


def _num(v: Any, digits: int = 2) -> List[str]:
    """The ways a reply may write a computed number: as returned, and rounded."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return [str(v)]
    if f == int(f) and not isinstance(v, float):
        return [str(int(f))]
    out = []
    for d in (3, 2, 1):
        s = ("%." + str(d) + "f") % f
        if s not in out:
            out.append(s)
        if "." in s and s.rstrip("0").rstrip(".") not in out and d > 1:
            out.append(s.rstrip("0").rstrip("."))
    return [x for x in out if "." in x] or out


def covers(reply: str, must: List[List[str]]) -> bool:
    """True when the reply holds one value of every group, as a whole token (10 does not cover 100 or 1.10), and
    in plain words: a value quoted inside an atom spec (`#1/A:76@CA`) is not an answer a user can read."""
    text = reply or ""
    for group in must:
        if not any(re.search(r"(?<![\w.#:/])%s(?![\w]|\.\d)" % re.escape(x), text) for x in group if x):
            return False
    return True


def _structures(state: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [m for m in ((state or {}).get("models") or [])
            if isinstance(m, dict) and (m.get("type") in (None, "AtomicStructure") and not m.get("note", "").startswith("not a structure"))
            and (m.get("type") == "AtomicStructure" or m.get("chains") or m.get("num_residues"))]


def _model(text: str, state: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    models = _structures(state)
    m = re.search(r"(?<![\w/])#(\d+)\b", text)
    if m:
        return next((x for x in models if str(x.get("id")) == "#" + m.group(1)), None)
    if len(models) == 1:
        return models[0]
    named = [x for x in models if x.get("name") and re.search(r"\b%s\b" % re.escape(str(x["name"])), text, re.I)]
    return named[0] if len(named) == 1 else None


def _chain_ids(model: Dict[str, Any]) -> List[str]:
    return [str(c.get("id")) for c in (model.get("chains") or []) if isinstance(c, dict) and c.get("id")]


def _chain(text: str, model: Dict[str, Any]) -> Tuple[Optional[str], bool]:
    """(chain id or None, ok). ok is False when the request names a chain the structure does not have."""
    m = re.search(r"\bchains?\s+([A-Za-z0-9]{1,2})\b(?!\s*(?:has|have|is|are|and|or)\b)", text) or \
        re.search(r"\bchains?\s+([A-Za-z0-9]{1,2})\b", text)
    if not m or m.group(1).lower() in ("is", "in", "of", "to", "do", "by", "on", "id", "or", "as", "at", "it"):
        return None, True
    ids = _chain_ids(model)
    c = m.group(1)
    if not ids:
        return c.upper() if len(c) == 1 else c, True
    if c in ids:
        return c, True
    if c.upper() in ids:
        return c.upper(), True
    return None, False


def _restype(text: str) -> Optional[str]:
    low = text.lower()
    for name, code in _AMINO.items():
        if re.search(r"\b%s(?:s|es)?\b" % name, low) or re.search(r"\b%s\b" % name[:-1] + r"(?:ic acid|ate)s?\b", low):
            return code
    if re.search(r"\b(aspartic acids?|asp(?:artate)?s)\b", low):
        return "ASP"
    if re.search(r"\b(glutamic acids?)\b", low):
        return "GLU"
    for tok in re.findall(r"\b([A-Za-z]{3})(?:s|'s)?\b", text):
        up = tok.upper()
        if up in _CODES and (tok.isupper() or (tok.istitle() and up not in ("HIS", "MET")) or
                             re.search(r"\b%s\s+residues?\b" % tok, text)):
            return up
    return None


def _atom(text: str, hets: List[str]) -> Optional[str]:
    if re.search(r"\b(C-?alphas?|alpha[- ]carbons?|Cα|CA\s+atoms?|CAs)\b", text) or re.search(r"\bCA\b", text):
        return "CA"
    m = re.search(r"\b([A-Z][A-Z0-9]{1,3})\s+(?:atoms?|nitrogens?|oxygens?)\b", text)
    if m and m.group(1) not in hets and m.group(1) not in _CODES:
        return m.group(1)
    return None


def _hets(model: Dict[str, Any]) -> List[str]:
    h = model.get("hets") or {}
    return [str(x) for x in (h.get("ligand") or [])] if isinstance(h, dict) else []


def _ligand(text: str, model: Dict[str, Any]) -> Optional[str]:
    """`:CODE` for a ligand named by its code or its common name, 'ligand' for "the ligand", else None."""
    hets = _hets(model)
    for code in hets:
        if re.search(r"(?<![\w#/:@])%s(?![\w])" % re.escape(code), text):
            return ":" + code
    names = model.get("het_names") or {}
    if isinstance(names, dict):
        for code, name in names.items():
            first = str(name).split(",")[0].split("(")[0].strip().lower()
            if len(first) >= 4 and first in text.lower():
                return ":" + str(code)
    if re.search(r"\b(ligands?|drug|inhibitor|substrate|cofactor|compound|small molecule)\b", text, re.I):
        return ":" + hets[0] if len(hets) == 1 else "ligand"
    return None


def _base(model: Dict[str, Any], chain: Optional[str]) -> str:
    return "%s%s" % (model.get("id") or "#1", "/" + chain if chain else "")


def _count(v: Any, key: str = "total") -> int:
    return int(v.get(key, 0)) if isinstance(v, dict) else int(v or 0)


def _short(spec: str) -> str:
    return re.sub(r"^#\d+(?=/)", "", spec)


# ---- renderers: one sentence from the fields the tool returned ---------------------------------------------------

def _r_chain_most(code: str, least: bool):
    def render(p):
        by = p.get("by_chain") or {}
        counts = {k: _count(v, "residues") for k, v in by.items()}
        if not counts:
            return None
        top = (min if least else max)(counts.values())
        who = [k.split("/")[-1] for k, v in sorted(counts.items()) if v == top]
        rest = ", ".join("%s %d" % (k.split("/")[-1], v) for k, v in sorted(counts.items()) if v != top)
        text = "%s %s %s the %s %s: %d%s%s." % (
            "Chains" if len(who) > 1 else "Chain", " and ".join([", ".join(who[:-1]), who[-1]] if len(who) > 1 else who),
            "have" if len(who) > 1 else "has", "fewest" if least else "most", code, top, " each" if len(who) > 1 else "",
            " (%s)" % rest if rest else "")
        return Answer(text, [[str(top)]] + [[w] for w in who])
    return render


def _r_ss(which: str):
    def render(p):
        ss = p.get("secondary_structure") or {}
        if not ss.get("of_protein_residues"):
            return None
        pct = (ss.get("percent") or {}).get(which)
        text = ("%d of the %d protein residues are %s: %s%% (from the assignments the model has now; nothing was "
                "recomputed)." % (ss.get(which, 0), ss["of_protein_residues"], which, pct))
        return Answer(text, [_num(pct, 1) + [str(int(round(float(pct))))] + _num(float(pct) / 100.0)])
    return render


def _r_share(code: str, chain_key: Optional[str]):
    def render(p):
        s = (p.get("share_of_each_chain") or {}).get(chain_key) if chain_key else None
        if s:
            n, of, pct = s["matched"], s["of"], s["percent"]
        else:
            s = p.get("share_of_model") or {}
            if not s:
                return None
            n, of, pct = s["protein_or_nucleic_residues_matched"], s["protein_or_nucleic_residues_in_model"], s["percent"]
        return Answer("%d of %d residues are %s: %s%%." % (n, of, code, pct), [_num(pct, 1) + _num(float(pct) / 100.0, 3)])
    return render


def _where(at: str) -> Tuple[str, str]:
    """'#1/A:76@CA (GLY)' -> ('GLY 76 of chain A', '76')."""
    m = re.match(r"#[\d.]+/([^:]+):(-?\d+[A-Za-z]?)@(\S+)\s*\((\w+)\)", at or "")
    if not m:
        return at or "", ""
    return "%s %s of chain %s (atom %s)" % (m.group(4), m.group(2), m.group(1), m.group(3)), m.group(2)


def _r_bfactor(want: str):
    def render(p):
        a = p.get("attribute") or {}
        if "mean" not in a:
            return None
        if want == "mean":
            return Answer("Mean %s over the %d atoms of %s: %s." % (a.get("name", "bfactor"), a.get("atoms", 0), _short(p.get("spec", "")), _num(a["mean"])[1 if len(_num(a["mean"])) > 1 else 0]),
                          [_num(a["mean"])])
        k = "max" if want == "max" else "min"
        where, number = _where(a.get(k + "_at", ""))
        return Answer("%s %s among the %d atoms of %s: %s, at %s." % ("Highest" if k == "max" else "Lowest", a.get("name", "bfactor"),
                                                                   a.get("atoms", 0), _short(p.get("spec", "")), a[k], where),
                      [[number]] if number else [_num(a[k])])
    return render


def _r_extreme(key: str, label: str):
    def render(p):
        d = p.get(key) or {}
        if "distance_A" not in d:
            return None
        pair = " and ".join(_where(x)[0] for x in d.get("between", []))
        return Answer("%s distance over every pair of the %d matched atoms: %s Å, between %s." % (label, d.get("atoms", 0), d["distance_A"], pair),
                      [_num(d["distance_A"])])
    return render


def _r_closest(p):
    d = p.get("closest_approach") or {}
    if "distance_A" not in d:
        return None
    pair = " and ".join(_where(x)[0] for x in d.get("between", []))
    return Answer("Closest approach: %s Å, between %s (the smallest of the %s atom pairs compared)." % (d["distance_A"], pair, d.get("pairs_compared", "")),
                  [_num(d["distance_A"])])


def _r_rg(p):
    d = p.get("radius_of_gyration_A") or {}
    if "mass_weighted" not in d:
        return None
    return Answer("Radius of gyration: %s Å mass-weighted (%s Å with every atom counted equally), %s." % (
        d["mass_weighted"], d.get("unweighted"), d.get("what", "").split(", about")[0] or "over the matched atoms"),
        [_num(d["mass_weighted"]) + _num(d.get("unweighted"))])


def _r_rg_all(p):
    d = p.get("radius_of_gyration_with_waters_and_ligands_A") or p.get("radius_of_gyration_A") or {}
    if "mass_weighted" not in d:
        return None
    return Answer("Radius of gyration with waters and ligands included: %s Å mass-weighted (%s Å with every atom counted "
                  "equally), over %s atoms." % (d["mass_weighted"], d.get("unweighted"), d.get("atoms", "the matched")),
                  [_num(d["mass_weighted"]) + _num(d.get("unweighted"))])


def _r_basepairs(split: bool):
    def render(p):
        b = p.get("base_pairs") or {}
        if "total" not in b:
            return None
        parts = ", ".join("%d %s" % (v, k) for k, v in b.items() if k not in ("total", "method") and isinstance(v, int))
        must = [[str(b[k])] for k in ("GC", "AT") if k in b] if split else [[str(b["total"])]]
        return Answer("%d base pairs found in the 3D structure%s." % (b["total"], ": " + parts if parts else ""), must)
    return render


def _r_inscodes(p):
    d = p.get("residues_with_insertion_codes")
    n = int(d.get("count", 0)) if isinstance(d, dict) else 0
    which = ", ".join((d or {}).get("which", [])[:12]) if isinstance(d, dict) else ""
    return Answer("%d residues of %s are numbered with a letter%s." % (n, _short(p.get("spec", "")), " (%s)" % which if which else ""), [[str(n)]])


def _r_count(what: str, noun: str):
    def render(p):
        if what == "chains":
            n = int(p.get("chains", 0))
        elif what == "atoms":
            n = int(p.get("atoms", 0))
            res = _count(p.get("residues"))
            if res > 1 and noun != "atoms":
                return Answer("%d atoms in the %d %s residues matched by %s." % (n, res, noun, _short(p.get("spec", ""))), [[str(n)]])
        elif what == "polymer":
            n = _count(p.get("residues"), "protein_or_nucleic")
        else:
            n = _count(p.get("residues"))
        return Answer("%d %s (%s)." % (n, noun, _short(p.get("spec", "")) or p.get("spec", "")), [[str(n)]])
    return render


# ---- the table -------------------------------------------------------------------------------------------------

def _entities(text: str, model: Dict[str, Any]) -> List[Tuple[int, str]]:
    """Things a closest-approach question can name, in the order written: a ligand, a numbered residue, a chain."""
    found: List[Tuple[int, str]] = []
    base = str(model.get("id") or "#1")
    ch_of = lambda m_end: re.match(r"\s*(?:of|in|on|from)\s+chain\s+([A-Za-z0-9]{1,2})\b", text[m_end:])   # noqa: E731
    taken: List[Tuple[int, int]] = []
    for m in re.finditer(r"\b(?:([A-Za-z]{3})[- ]?|residue\s+|res\s+|position\s+)(\d{1,4})\b", text):
        if m.group(1) and m.group(1).upper() not in _CODES:
            continue
        c = ch_of(m.end())
        found.append((m.start(), "%s%s:%s" % (base, "/" + c.group(1).upper() if c else "", m.group(2))))
        taken.append((m.start(), m.end() + (c.end() if c else 0)))
    for code in _hets(model):
        for m in re.finditer(r"(?<![\w#/:@])%s(?![\w])" % re.escape(code), text):
            found.append((m.start(), "%s:%s" % (base, code)))
    if not any(":" in s and not s.split(":")[-1].isdigit() for _p, s in found):
        m = re.search(r"\b(ligands?|drug|inhibitor|substrate|cofactor)\b", text, re.I)
        if m:
            hets = _hets(model)
            found.append((m.start(), "%s:%s" % (base, hets[0]) if len(hets) == 1 else "ligand"))
    m = re.search(r"\b(?:any|a|the nearest|nearest|closest)\s+([a-z]+?)(?:s|es)?\b", text.lower())
    if m and m.group(1) in _AMINO:
        found.append((m.start(), "%s:%s" % (base, _AMINO[m.group(1)])))
    m = re.search(r"\bha?em(?:e|es)?\b", text, re.I)
    heme = [h for h in _hets(model) if h in ("HEM", "HEC", "HEA", "HEB")]
    if m and len(heme) == 1 and not any(s.endswith(":" + heme[0]) for _p, s in found):
        found = [f for f in found if f[1] != "ligand"] + [(m.start(), "%s:%s" % (base, heme[0]))]
    ids = _chain_ids(model)
    if len(ids) == 2 and re.search(r"\b(the )?(two|2|both) chains\b", text, re.I) and not found:
        return [(0, "%s/%s" % (base, ids[0])), (1, "%s/%s" % (base, ids[1]))]
    for m in re.finditer(r"\bchains?\s+([A-Za-z0-9])\b(?:\s+(?:and|&|to|with)\s+(?:chain\s+)?([A-Za-z0-9])\b)?", text):
        if any(a <= m.start() < b for a, b in taken):
            continue
        for g in (1, 2):
            if m.group(g) and (not _chain_ids(model) or m.group(g).upper() in _chain_ids(model)):
                found.append((m.start(g), "%s/%s" % (base, m.group(g).upper())))
    return sorted(set(found))


# Every word of a routed question must be one the route understands. A word it does not know ("after", "bonded",
# "not", "helix 3", a stray number) may narrow the question, and then the routed number would answer a wider one.
# A list of narrowing words can never be complete; a list of understood words can.
_UNDERSTOOD = set("""
a an the this that these those it its is are was were be been do does did has have had having there here s
how many much what which whats who where number count counts counted total totals overall all whole entire full complete
of in on for to from by with and or at as per into across over-all me my i we you your can could would please tell give show
say find know see want need like get got just also then so now if any each every both either two pair pairs
structure structures model models molecule molecules protein proteins entry pdb file complex thing system polypeptide
chain chains residue residues amino acid acids aa atom atoms heavy
water waters solvent h2o hoh ligand ligands het hetero bound nucleic dna rna nucleotide nucleotides base bases basepair basepairs bp gc at au
percent percentage fraction share proportion content composition made up make makes consist consists
helix helices helical alpha strand strands sheet sheets beta coil coils loop loops secondary
b bfactor bfactors b-factor b-factors factor factors temperature thermal plddt confidence occupancy
average mean avg typical highest lowest largest smallest biggest maximum minimum max min greatest least top most more fewer less
high low big small long short far apart farthest furthest closest close nearest approach contact distance distances separation span extent
size dimension dimensions diameter length across between among radius gyration rg compact compactness
ca cb calpha c-alpha carbon carbons nitrogen nitrogens oxygen oxygens phosphorus sulfur sulphur n o c p nz og sg ne
insertion code codes letter letters number numbers numbered numbering
angstrom angstroms units value values respectively long-range
type types kind richer rich contain contains containing present found exist exists comprise
vs versus compared than shortest longest calculate compute computed measure measured pls thanks quick question
heme haem g-c a-u a-t duplex watson crick spread wide widest
assigned modelled modeled separate polymer together
""".split())
_UNDERSTOOD |= set(_AMINO) | {a + "s" for a in _AMINO} | {c.lower() for c in _AMINO.values()} | {c.lower() + "s" for c in _AMINO.values()}
_UNDERSTOOD |= {"lys", "arg", "his", "asp", "glu", "ser", "thr", "asn", "gln", "cys", "gly", "pro", "ala", "val", "ile", "leu", "met", "phe", "tyr", "trp"}
# kinds where a residue number or a letter sequence is part of the question itself
_NUMBERS_BELONG = {"closest_approach", "insertion_codes"}
# look-ups in the sequence: Pellaeon only fetches for them and never words or replaces the answer, so a word it does
# not know cannot make it state a wrong number
_FETCH_ONLY = {"residue_type", "nth_residue", "motif", "chain_slice", "missing"}


def unread_words(text: str, kind: str, model: Dict[str, Any]) -> List[str]:
    """The words of a question that the route did not understand; empty means it read all of it."""
    own = {str(model.get("name", "")).lower(), str(model.get("id", "")).lower().lstrip("#")}
    own |= {str(c.get("id", "")).lower() for c in (model.get("chains") or []) if isinstance(c, dict)}
    for names in (model.get("hets") or {}).values():
        own |= {str(n).lower() for n in (names or [])}
    out = []
    if kind in _FETCH_ONLY:
        return out
    for tok in re.findall(r"\d*[A-Za-z][A-Za-z0-9'-]*|\d+(?:\.\d+)?", text.replace("Å", " ").replace("%", " percent ")):
        low = tok.lower().strip("'-")
        low = low[:-2] if low.endswith("'s") else low
        if not low or low in _UNDERSTOOD or low in own or (low.endswith("s") and low[:-1] in own):
            continue
        if low[0].isdigit():
            if kind in _NUMBERS_BELONG or low in own:
                continue
        elif kind == "insertion_codes" and (re.match(r"^\d+[a-z]$", low) or low in ("after", "like", "e.g", "eg", "such", "inserted", "insert")):
            continue        # "a letter after the number, like 184A"
        out.append(low)
    return out


_MULTI_CHAIN_RE = re.compile(r"\bchains?\s+[A-Za-z0-9]\b(?:\s*(?:,|and|&|or)\s*(?:chain\s+)?[A-Za-z0-9]\b)+")


def route(request: str, state: Optional[Dict[str, Any]]) -> Optional[Route]:
    """One call for a measured question, or None. None also when any word of the question was not understood."""
    r = _route(request, state)
    if r is None:
        return None
    if r.kind not in ("closest_approach", "chain_with_most") and _MULTI_CHAIN_RE.search(request or ""):
        return None        # two chains named: the rules measure one
    model = _model(re.sub(r"\s+", " ", request or "").strip(), state)
    if model is None or unread_words(request or "", r.kind, model):
        return None
    return r


def _route(request: str, state: Optional[Dict[str, Any]]) -> Optional[Route]:
    text = re.sub(r"\s+", " ", request or "").strip()
    if not text or len(text) > 400 or not _ASK_RE.search(text) or _DO_RE.search(text) or _GENERAL_RE.search(text) \
            or (_RESTRICTED_RE.search(text) and not _RESTRICTION_IS_THE_QUESTION_RE.search(text)):
        return None
    model = _model(text, state)
    if model is None:
        return None
    chain, ok = _chain(text, model)
    if not ok:
        return None
    # a chain written as a spec ("#1/A", "/B") is not read by _chain: the route would measure the whole model
    if re.search(r"(?:#\d+(?:\.\d+)*)?/[A-Za-z0-9]", text):
        return None
    low = text.lower()
    hets = _hets(model)
    code = _restype(text)
    atom = _atom(text, hets)
    base = _base(model, chain)
    how_many = bool(re.search(_COUNT, low))

    def counted(noun: str) -> bool:
        return bool(re.search(_COUNT + r"(?:%s)\b" % noun, low))
    pct = bool(re.search(r"\b(percent\w*|fraction|proportion|share|%|what part|how much of)\b", low))

    def target(default_protein: bool = False) -> str:
        s = base
        if code:
            s += ":" + code
        if atom:
            s += "@" + atom
        if default_protein and not code and not atom:
            s += " & protein"
        return s

    # which chain has the most
    m = re.search(r"\b(most|fewest|least|highest number|largest number|greatest number)\b", low)
    if m and re.search(r"\bchains?\b", low) and code and re.search(r"\b(which|what)\b", low):
        return Route("chain_with_most", "count_atoms", {"spec": "%s:%s" % (model.get("id") or "#1", code)},
                     _r_chain_most(code, m.group(1) in ("fewest", "least")))

    # secondary structure share
    ss = ("helix" if re.search(r"\b(helix|helices|helical|alpha[- ]helic\w+)\b", low) else
          "strand" if re.search(r"\b(strands?|sheets?|beta)\b", low) else
          "coil" if re.search(r"\b(coils?|loops?|unstructured|disordered)\b", low) else "")
    if ss and (pct or how_many) and not code:
        return Route("secondary_structure_percent", "count_atoms", {"spec": base + " & protein"}, _r_ss(ss))

    # B-factor statistics
    if re.search(r"\b(b[- ]?factors?|temperature factors?|plddt|b[- ]?values?)\b", low):
        want = ("max" if re.search(r"\b(highest|maximum|max|largest|greatest|most mobile|most flexible)\b", low) else
                "min" if re.search(r"\b(lowest|minimum|min|smallest|least)\b", low) else
                "mean" if re.search(r"\b(average|mean|avg)\b", low) else "")
        if want:
            lig = _ligand(text, model) if not (code or atom) else None
            # "the ligand" with several ligands present: all ligands, never the protein
            spec = (base + lig if lig and lig.startswith(":") else base + " & ligand" if lig == "ligand" else target(default_protein=True))
            return Route("bfactor_stats", "count_atoms", {"spec": spec, "attribute": "bfactor"}, _r_bfactor(want))

    # the largest or smallest distance over every pair of one set
    far = re.search(r"\b(largest|longest|greatest|maximum|max|farthest|furthest|biggest)\b", low)
    near = re.search(r"\b(smallest|shortest|minimum|min|closest|nearest)\b", low)
    if (far or near) and re.search(r"\b(any|every|all)\s+(two|2|pairs?)\b|\bbetween (any )?two\b|\bpairs? of\b|\bfarthest apart\b|\bfurthest apart\b", low) \
            and re.search(r"\b(distance|apart|separation|far)\b", low) and (atom or code or chain):
        if far:
            return Route("largest_distance", "count_atoms", {"spec": target()}, _r_extreme("largest_distance_A", "Largest"))
        return Route("smallest_distance", "count_atoms", {"spec": target()}, _r_extreme("smallest_distance_between_residues_A", "Smallest"))

    # closest approach of two things
    if re.search(r"\b(how close|how near|closest (approach|distance|contact|point)|nearest (approach|distance)|minimum distance|"
                 r"shortest distance|smallest distance|closest)\b", low):
        ents = _entities(text, model)
        specs = []
        for _pos, s in ents:
            if s not in specs:
                specs.append(s)
        if len(specs) == 2:
            return Route("closest_approach", "count_atoms", {"spec": specs[0], "to": specs[1]}, _r_closest)

    # radius of gyration
    if re.search(r"\bradius of gyration\b|\bgyration radius\b|\bRg\b", text):
        if re.search(r"\b(includ\w+|with|plus|and)\s+(the\s+)?(ligands?|waters?|solvent|everything|hets?)\b|\beverything\b", low):
            return Route("radius_of_gyration", "count_atoms", {"spec": base}, _r_rg_all)
        return Route("radius_of_gyration", "count_atoms", {"spec": base + ("@" + atom if atom else "" if chain else " & protein")}, _r_rg)

    # base pairs
    pair_kind = re.search(r"\b(gc|g-c|g:c|a-t|a:t|au|a-u)\b", low) or re.search(r"\bAT\b", text)
    if (re.search(r"\bbase[- ]?pairs?\b|\bbp\b|\bwatson[- ]crick\b", low) or (pair_kind and re.search(r"\bpairs?\b", low))) \
            and (how_many or re.search(r"\b(how|what|count)\b", low)):
        split = bool(pair_kind)
        return Route("base_pairs", "count_atoms", {"spec": base + " & nucleic"}, _r_basepairs(split))

    # insertion codes
    if (how_many or re.search(r"\b(are there|any)\b", low)) and re.search(r"insertion codes?|letter (after|following|behind|suffix)|lettered|\b\d{1,4}[A-Z]\b", text):
        if re.search(r"insertion|letter", low):
            return Route("insertion_codes", "count_atoms", {"spec": base}, _r_inscodes)

    # share of a residue type
    if pct and code and not ss:
        key = "%s/%s" % (model.get("id") or "#1", chain) if chain else None
        return Route("percent_residue_type", "count_atoms", {"spec": "%s:%s" % (base, code)}, _r_share(code, key))

    # sequence look-ups: computed first, worded by the model
    seq_chain = chain or (_chain_ids(model)[0] if len(_chain_ids(model)) == 1 else None)
    if seq_chain:
        cspec = "%s/%s" % (model.get("id") or "#1", seq_chain)
        m = re.search(r"\b(\d+)(?:st|nd|rd|th)\s+(?:residue|amino acid|position|aa)\b", low)
        if m:
            return Route("nth_residue", "sequence_positions", {"chain": cspec, "start": int(m.group(1))})
        m = re.search(r"\bmotifs?\s+([A-Z]{3,12})\b|\b([A-Z]{3,12})\s+motifs?\b|\b(?:sequence|stretch|peptide)\s+([A-Z]{4,12})\b", text)
        letters = next((g for g in (m.groups() if m else ()) if g), "")
        if letters and letters not in _CODES and letters not in hets:
            return Route("motif", "sequence_positions", {"chain": cspec, "motif": letters})
        m = re.search(r"\bresidues?\s+(\d+)\s*(?:to|-|–|through|thru|until|and)\s*(\d+)\b", low)
        if m and re.search(r"\b(sequence|one-letter|residues are|amino acids)\b", low):
            return Route("chain_slice", "sequence_positions", {"chain": cspec, "start": int(m.group(1)), "end": int(m.group(2))})
        m = re.search(r"\b(?:residue|position|number|res|aa)\s+#?(\d+)\b", low)
        if m and re.search(r"\b(what|which)\b.*\b(amino acid|residue|aa)\b|\bwhat is (at|residue)\b|\bwhat's (at|residue)\b|\bidentity\b", low) and not atom:
            # "residue 296" / "position 296" of an open chain is the structure's numbering (Lys296), not the 296th
            # letter: 1u19 starts with an acetyl cap numbered 0, and a free model read the letter
            counted = re.search(r"\b(?:counting|counted|from the (?:start|beginning|n-?\s?terminus)|in the sequence|of the sequence)\b", low)
            args = {"chain": cspec, "start": int(m.group(1))}
            if not counted:
                args["reading"] = "residue_number"
            return Route("residue_type", "sequence_positions", args)
        if how_many and re.search(r"\b(missing|unresolved|not resolved|unmodel+ed|not model+ed|disordered|absent|gaps?)\b", low):
            return Route("missing", "sequence_positions", {"chain": cspec})

    # plain counts
    if how_many:
        lig = _ligand(text, model)
        if lig and (counted(r"(?:heavy |non-hydrogen )?atoms?") or re.search(r"\batoms\b", low)):
            spec = (base + lig) if lig.startswith(":") else (base + " & ligand")
            if re.search(r"\b(heavy|non-?hydrogen)\b", low):
                spec += " & ~H"        # heavy atoms: modelled hydrogens left out
            return Route("ligand_atoms", "count_atoms", {"spec": spec}, _r_count("atoms", lig.lstrip(":") if lig.startswith(":") else "ligand"))
        if counted(r"waters?|water molecules?|solvent molecules?|hoh"):
            return Route("waters", "count_atoms", {"spec": base + " & solvent"}, _r_count("residues", "water molecules"))
        if code:
            return Route("count_residue_type", "count_atoms", {"spec": "%s:%s" % (base, code)}, _r_count("residues", code + " residues"))
        if counted(r"chains?|subunits?|polymer chains?") and not chain:
            return Route("chains", "count_atoms", {"spec": str(model.get("id") or "#1")}, _r_count("chains", "chains"))
        if chain and re.search(r"\b(residues?|amino acids?)\b", low) and not re.search(r"\b(missing|within|contact|near|interact)\w*\b", low):
            return Route("residues", "count_atoms", {"spec": base}, _r_count("polymer", "protein or nucleic residues"))
    return None


# a sentence that only says how the answer should be given ("Give its residue number.", "Just the number please.")
_FORMAT_ONLY_RE = re.compile(r"^(?:please\s+)?(?:just\s+)?(?:give|tell|report|state|say|name|answer|include|round)\b[^?]{0,60}"
                             r"\b(?:numbers?|names?|values?|answer|digits?|decimals?|places?|units?|angstroms?|percent(?:age)?|letters?|ids?|it)\b[^?]{0,25}$"
                             r"|^(?:just|only)\s+(?:the|a)\s+\w+(?:\s+\w+)?(?:,?\s*please)?[.!]?$", re.I)


# "Give the number for chain A only.": that sentence narrows the question, it does not only format the answer
_QUALIFIES_RE = re.compile(r"\bchains?\b|\bresidues?\s+\d|\bfor\b|\bonly\b|\bin\b|\bof\b|#\d|\bexclud\w+|\bwithout\b|\bper\b|\beach\b", re.I)


def question_part(request: str, is_question) -> Optional[str]:
    """The one question in a request whose other sentences only say how to answer it; None otherwise."""
    parts = [p.strip() for p in re.split(r"(?<=[?.!])\s+|\n+", request or "") if p.strip()]
    asked = [p for p in parts if not (_FORMAT_ONLY_RE.match(p.rstrip(".!")) and not _QUALIFIES_RE.search(p))]
    if len(parts) > 1 and len(asked) == 1 and is_question(asked[0]):
        return asked[0]
    return None
