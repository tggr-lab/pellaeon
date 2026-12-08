"""UniProt lookups: gene/protein name -> accession, and sequence features.

Stdlib only; results are cached on disk (JSON) so repeated requests are free
and work offline afterwards.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import time
import urllib.parse
from typing import Any, Dict, List, Optional

from .http import request_json, request_json_headers

_BASE = "https://rest.uniprot.org/uniprotkb"
_TAXON = {
    "human": 9606, "homo sapiens": 9606, "mouse": 10090, "mus musculus": 10090,
    "rat": 10116, "zebrafish": 7955, "fly": 7227, "drosophila": 7227, "yeast": 559292,
    "e. coli": 83333, "ecoli": 83333, "escherichia coli": 83333, "arabidopsis": 3702,
    "c. elegans": 6239, "worm": 6239, "chicken": 9031, "cow": 9913, "pig": 9823, "dog": 9615,
}
_RELEASED_TAXON_KEYS = frozenset(_TAXON)
_TAXON.update({
    # words the query parser produces ("murine TNF", "bovine serum albumin") and common spellings
    "murine": 10090, "bovine": 9913, "bos taurus": 9913, "rattus norvegicus": 10116, "danio rerio": 7955,
    "drosophila melanogaster": 7227, "saccharomyces cerevisiae": 559292, "s. cerevisiae": 559292,
    "budding yeast": 559292, "gallus gallus": 9031, "hen": 9031, "caenorhabditis elegans": 6239,
    "arabidopsis thaliana": 3702, "sus scrofa": 9823, "canis familiaris": 9615, "canis lupus familiaris": 9615,
})
# "a virus", "bacteria": not one organism; a protein name in such a scope is a guess between many
_GENERIC_ORGANISMS = {"virus", "viruses", "viral", "bacteria", "bacterium", "bacterial", "plant", "plants",
                      "fungus", "fungi", "phage", "bacteriophage", "archaea", "microbe", "pathogen", "parasite"}


def _norm_org(organism: Optional[str]) -> str:
    """'E. coli', 'E coli', 'e.coli', 'E-coli' -> 'e coli'."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (organism or "").lower()).split())


_TAXON_NORM = {_norm_org(k): v for k, v in _TAXON.items()}

FEATURE_KINDS_DEFAULT = ["Domain", "Transmembrane", "Topological domain", "Binding site",
                         "Active site", "Site", "Disulfide bond", "Glycosylation", "Signal",
                         "Region", "Motif", "Helix", "Beta strand", "Turn", "Natural variant"]


class UniProtClient:
    def __init__(self, cache_dir: Optional[str] = None, timeout: float = 20, max_age_days: int = 30):
        self.cache_dir = cache_dir
        self.timeout = timeout
        self.max_age = max_age_days * 86400
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    # ---- cache ----
    def _cache_path(self, key: str) -> Optional[str]:
        if not self.cache_dir:
            return None
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", key)[:120]
        return os.path.join(self.cache_dir, safe + ".json")

    def _cached(self, key: str) -> Optional[Any]:
        p = self._cache_path(key)
        if p and os.path.exists(p) and time.time() - os.path.getmtime(p) < self.max_age:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return None
        return None

    def _store(self, key: str, value: Any) -> None:
        p = self._cache_path(key)
        if p:
            try:
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(value, f)
            except Exception:
                pass

    # ---- lookups ----
    @staticmethod
    def taxon_id(organism: Optional[str]) -> Optional[int]:
        if not organism:
            return 9606
        o = organism.strip().lower()
        if o.isdigit():
            return int(o)
        return _TAXON.get(o) or _TAXON_NORM.get(_norm_org(o))

    _ORGANISM_WORDS = re.compile(r"^\s*(human|mouse|murine|rat|bovine|cow|yeast|chicken|zebrafish|fly|e\.? ?coli)\s+|"
                                 r"\s+(human|mouse|murine|rat|bovine|cow|yeast|chicken|zebrafish|fly)\s*$", re.I)
    _NOISE_WORDS = {"the", "a", "an", "protein", "of", "model", "structure", "alphafold", "af"}

    @staticmethod
    def _name_score(query: str, cand: Dict[str, Any]) -> Tuple[float, int]:
        """How well a candidate matches a name: its gene symbol or the whole recommended name (3); the name with
        one short qualifier ("Lysozyme C", "Ubiquitin D") or the poly-form ("Polyubiquitin-B") (2.5); the query
        as a word or phrase of a longer name (2); part of a compound word (1); nothing (0). Then shorter names
        first, so "Lysozyme C" outranks "Lysozyme-like protein 6" and both outrank an enzyme acting on it."""
        q = query.strip().lower()
        gene = (cand.get("gene") or "").lower()
        syns = [x.lower() for x in (cand.get("synonyms") or [])]
        name = (cand.get("protein_name") or "").lower()
        if q and (q == gene or q in syns):
            return (3, 0)
        if q and q == name:
            return (3, len(name))
        toks = [t for t in re.split(r"[^a-z0-9]+", name) if t]
        qtoks = [t for t in re.split(r"[^a-z0-9]+", q) if t]
        if qtoks and any("poly" + qtoks[0] == t for t in toks) and len(toks) <= len(qtoks) + 1:
            return (2.5, len(name))
        if (q in toks or q in name) and len(toks) <= len(qtoks) + 1:
            return (2.5, len(name))
        if q in toks or (len(qtoks) > 1 and q in name):
            return (2, len(name))
        if qtoks and any(qtoks[0] in t and len(t) <= len(qtoks[0]) + 4 for t in toks):
            return (1, len(name))
        return (0, len(name))

    def resolve(self, query: str, organism: str = "human") -> Dict[str, Any]:
        query = query.strip()
        if not query:
            return {"error": "empty query"}
        if re.sub(r"^(a|an|the|some|any) ", "", _norm_org(organism)) in _GENERIC_ORGANISMS:
            return {"query": query, "organism": organism, "unresolved": True, "candidates": [],
                    "note": ("'%s' is not one organism. Ask the user which one (e.g. which virus), then call "
                             "resolve_protein with that organism and the protein name." % organism)}
        if _norm_org(organism) not in ("", "human", "homo sapiens", "9606"):
            # models repeat the organism in the query ("SARS-CoV-2 spike glycoprotein", organism "SARS-CoV-2"):
            # the organism's words are the filter, not part of the protein's name
            # Cut it from the text as written ("mouse IL-6" -> "IL-6", not "il 6"), and only at the start or end:
            # in the middle of a name ("marker mouse receptor") it is part of the name.
            o = _norm_org(organism).split()
            if o and not self._ORGANISM_WORDS.search(query):   # the released parser handles "mouse ...", "fly ..."
                org_re = r"[^A-Za-z0-9]*".join(re.escape(w) for w in o)
                for pat in (r"^\W*%s(?![A-Za-z0-9])[\W_]*" % org_re, r"[\W_]*(?<![A-Za-z0-9])%s\W*$" % org_re):
                    cut = re.sub(pat, "", query, count=1, flags=re.I).strip()
                    if cut and cut != query:
                        query = cut
                        break
        # "human ubiquitin": the organism is a filter, not part of the name
        m = self._ORGANISM_WORDS.search(query)
        if m and len(query.split()) > 1:
            word = (m.group(1) or m.group(2) or "").lower()
            if not organism or organism.lower() in ("human", word):
                organism = word
            query = (query[:m.start()] + " " + query[m.end():]).strip()
        words = [w for w in query.split() if w.lower() not in self._NOISE_WORDS]
        query = " ".join(words) if words else query
        # default-organism answers are unchanged, so they keep the released cache key (cached lookups work offline)
        # an organism the released table knew gives the released answer (keep its cache); new spellings and
        # organisms outside the table answer differently now
        default = _norm_org(organism) in ("", "human", "homo sapiens", "9606") or \
            (organism or "").strip().lower() in _RELEASED_TAXON_KEYS
        entry_name = bool(re.match(r"^[A-Z0-9]{1,6}_[A-Z0-9]{2,5}$", query.upper()) and "_" in query
                          and re.search(r"[A-Za-z]", query.split("_")[1]))
        # entry names (HBB_HUMAN) are looked up exactly since 0.3.1: their old free-text answers are not reused
        key = "%s_%s_%s" % ("resolve5" if entry_name else "resolve3" if default else "resolve4", query.lower(), (organism or "").lower())
        hit = self._cached(key)
        if hit is not None:
            return hit
        taxon = self.taxon_id(organism)
        org_clause = " AND (organism_id:%d)" % taxon if taxon else ""
        if not taxon and organism and organism.strip():
            # an organism outside the table ("satellite tobacco mosaic virus"): filter by its name at UniProt.
            # Dropping the filter searched every organism: "coat" became a bacterial spore coat protein and
            # "spike protein" of SARS-CoV-2 a rice protein.
            org_clause = ' AND (organism_name:"%s")' % organism.strip().replace('"', "")
        if re.match(r"^[OPQ][0-9][A-Z0-9]{3}[0-9]$|^[A-NR-Z][0-9]([A-Z][A-Z0-9]{2}[0-9]){1,2}$", query.upper()):
            queries = ["(accession:%s)" % query.upper()]
        elif re.match(r"^[A-Z0-9]{1,6}_[A-Z0-9]{2,5}$", query.upper()) and re.search(r"[A-Za-z]", query.split("_")[1]):
            # an entry name (HBB_HUMAN) names one entry: looked up exactly. As free text it returned unrelated genes.
            # The fallbacks keep today's behaviour for a name that is not an entry.
            q = query.replace('"', "")
            queries = ["(id:%s)" % query.upper(),
                       "(gene_exact:%s)%s AND (reviewed:true)" % (q, org_clause), "%s%s" % (q, org_clause)]
        else:
            q = query.replace('"', "")
            queries = [
                "(gene_exact:%s)%s AND (reviewed:true)" % (q, org_clause),
                "(gene:%s)%s AND (reviewed:true)" % (q, org_clause),
                "(protein_name:\"%s\")%s AND (reviewed:true)" % (q, org_clause),
                "%s%s AND (reviewed:true)" % (q, org_clause),
                "%s%s" % (q, org_clause),
            ]
        fields = "accession,gene_primary,gene_names,protein_name,organism_name,length,reviewed"
        last_err = None

        def fetch(uq: str) -> Optional[List[Dict[str, Any]]]:
            url = "%s/search?%s" % (_BASE, urllib.parse.urlencode({"query": uq, "fields": fields, "format": "json", "size": 100}))
            try:
                return (request_json("GET", url, timeout=self.timeout) or {}).get("results") or []
            except Exception as e:  # noqa: BLE001  network error: report and stop
                nonlocal_err[0] = str(e)
                return None

        nonlocal_err = [None]
        merged: List[Dict[str, Any]] = []
        seen: set = set()

        def add(results: List[Dict[str, Any]]) -> None:
            for r in results:
                acc = r.get("primaryAccession")
                if acc and acc not in seen:
                    seen.add(acc)
                    merged.append(r)

        exact = None
        by_entry = queries[0].startswith("(id:")
        for n, uq in enumerate(queries):
            results = fetch(uq)
            if results is None:
                break
            if n == 0 and results and not queries[0].startswith(("(accession:", "(id:")):
                exact = results   # an exact gene symbol: no ranking needed
                add(results)
                break
            add(results)
            if by_entry and n == 0:
                # an inactive entry (merged or deleted, no organism) can share the name: only the live one counts
                merged[:] = [r for r in merged if (r.get("organism") or {}).get("scientificName")]
                by_entry = bool(merged)
            if queries[0].startswith(("(accession:", "(id:")) and merged:
                break
            if n >= 2 and merged:   # gene + protein-name searches gathered: enough to rank
                break
        last_err = nonlocal_err[0]
        if merged:
            results = merged
            if True:
                out = {"query": query, "organism": organism, "candidates": []}
                for r in results:
                    genes = r.get("genes") or []
                    primary = ""
                    synonyms = []
                    if genes:
                        primary = (genes[0].get("geneName") or {}).get("value", "")
                        synonyms = [x.get("value", "") for x in genes[0].get("synonyms", [])]
                    pname = ((r.get("proteinDescription") or {}).get("recommendedName") or {}).get("fullName", {}).get("value", "")
                    if not pname:
                        subs = (r.get("proteinDescription") or {}).get("submissionNames") or []
                        if subs:
                            pname = subs[0].get("fullName", {}).get("value", "")
                    out["candidates"].append({
                        "accession": r.get("primaryAccession"),
                        "gene": primary,
                        "synonyms": synonyms[:6],
                        "protein_name": pname,
                        "organism": (r.get("organism") or {}).get("scientificName", ""),
                        "length": (r.get("sequence") or {}).get("length"),
                        "reviewed": r.get("entryType", "").startswith("UniProtKB reviewed"),
                    })
                if not taxon and organism and organism.strip():
                    # organism_name is a phrase match: "tobacco mosaic virus" also finds the satellite virus. Keep
                    # the named organism and its strains/subspecies when there are any.
                    o = _norm_org(organism)

                    def _onames(r: Dict[str, Any]) -> List[str]:
                        org = r.get("organism") or {}
                        sci = str(org.get("scientificName") or "")
                        names = [sci, re.sub(r"\s*\(.*$", "", sci), str(org.get("commonName") or "")]
                        return [_norm_org(x) for x in names + [str(x) for x in (org.get("synonyms") or [])] if x]
                    keep = [c for r, c in zip(results, out["candidates"])
                            if any(n == o or n.startswith(o + " ") for n in _onames(r))]
                    # none from the named organism: the phrase only occurs inside another one's name (TMV inside
                    # "satellite tobacco mosaic virus"); its proteins are not what was asked for
                    if keep:
                        out["candidates"] = keep
                    else:
                        # the phrase only occurs inside other organisms' names: "jellyfish" in "Water jellyfish", but
                        # also TMV in "satellite tobacco mosaic virus". Show them with their organisms; resolve none.
                        cands = out["candidates"][:5]
                        return {"query": query, "organism": organism, "unresolved": True, "candidates": cands,
                                "note": ("No organism is named exactly '%s'. These matches come from organisms whose names "
                                         "contain it: %s. If one is what the user meant, use its accession; if unsure, "
                                         "ask the user." % (organism, "; ".join("%s %s (%s)" % (
                                             c.get("accession"), c.get("protein_name"), c.get("organism")) for c in cands)))}
                # UniProt's own order is relevance over all fields; what the user means by a bare name is the
                # protein called that, not an enzyme acting on it. Rank by name match, then keep five.
                if exact is None:
                    out["candidates"].sort(key=lambda c: (-self._name_score(query, c)[0], not c.get("reviewed"), self._name_score(query, c)[1]))
                out["candidates"] = out["candidates"][:5]
                best = out["candidates"][0]
                out.update({"accession": best["accession"], "gene": best["gene"],
                            "protein_name": best["protein_name"], "length": best["length"],
                            "open_command": "open alphafold:%s" % best["accession"]})
                # "the adrenergic receptor" matches ADRA1A, ADRA2A, ADRB1 and ADRB2 equally well, and picking the
                # first one silently opens a different protein from the one the user meant. Say so.
                toks = {w for w in re.split(r"[^a-z0-9]+", query.strip().lower()) if w}
                named = any((c.get("gene") or "").lower() in toks or (c.get("accession") or "").lower() in toks
                            or any(x.lower() in toks for x in (c.get("synonyms") or []))
                            for c in out["candidates"])
                best_q = self._name_score(query, best)[0]
                if exact is None and best_q == 0 and not named and not by_entry:
                    # nothing is called that in this organism (GFP is a jellyfish protein, "spike" a viral one):
                    # a list of unrelated proteins must not become a silent resolution
                    out["note"] = ("No %s protein is named '%s'. It may be a protein of another organism (then say which, "
                                   "e.g. organism 'jellyfish' or a virus) or a PDB entry; the candidates are only text matches."
                                   % (organism or "human", query))
                    for k in ("accession", "gene", "protein_name", "length", "open_command"):
                        out.pop(k, None)
                    out["unresolved"] = True
                    self._store(key, out)
                    return out
                rival = [c for c in out["candidates"]
                         if c.get("reviewed") and (c.get("gene") or "").upper() != (best.get("gene") or "").upper()
                         and self._name_score(query, c)[0] >= max(1, best_q)]
                if not named and rival:
                    out["ambiguous"] = [{"accession": c["accession"], "gene": c["gene"],
                                         "protein_name": c["protein_name"]}
                                        for c in ([best] + rival)[:5]]
                    out["note"] = ("'%s' matches several %s proteins equally well. None is resolved: ask the user which one "
                                   "with ask_user before opening or naming any of them." % (query, organism or "human"))
                    for k in ("accession", "gene", "protein_name", "length", "open_command"):
                        out.pop(k, None)
                self._store(key, out)
                return out
        if last_err:
            return {"error": "UniProt request failed: %s" % last_err}
        return {"error": "No UniProt entry found for '%s' (%s). If the request names another organism (a virus, a "
                         "plant, a bacterium), call resolve_protein again with that organism and the protein name alone, "
                         "e.g. query 'coat protein', organism 'satellite tobacco mosaic virus'." % (query, organism)}

    def _entry(self, acc: str) -> Dict[str, Any]:
        """The UniProt entry (cached), or {'error': ...}."""
        key = "features_%s" % acc
        entry = self._cached(key)
        if entry is None:
            url = "%s/%s.json" % (_BASE, acc)
            try:
                entry, headers = request_json_headers("GET", url, timeout=self.timeout)
            except Exception as e:
                return {"error": "UniProt request failed: %s" % e}
            if isinstance(entry, dict):
                # the release the entry came from and the day it was fetched: a figure report states both
                entry["_pellaeon"] = {"release": headers.get("x-uniprot-release", ""),
                                      "release_date": headers.get("x-uniprot-release-date", ""),
                                      "fetched": datetime.date.today().isoformat()}
            self._store(key, entry)
        return entry

    def provenance(self, accession: str) -> Dict[str, str]:
        """{'release', 'release_date', 'fetched'} of a cached entry; empty strings when an older cache has none."""
        entry = self._entry(accession.strip().upper())
        meta = entry.get("_pellaeon") if isinstance(entry, dict) else None
        return {k: str((meta or {}).get(k) or "") for k in ("release", "release_date", "fetched")}

    def sequence(self, accession: str) -> str:
        """The canonical sequence of an entry ('' when it cannot be fetched)."""
        entry = self._entry(accession.strip().upper())
        return str(((entry.get("sequence") or {}) if isinstance(entry, dict) else {}).get("value") or "")

    def features(self, accession: str, kinds: Optional[List[str]] = None) -> Dict[str, Any]:
        acc = accession.strip().upper()
        entry = self._entry(acc)
        if "error" in entry and "features" not in entry:
            return entry
        wanted = set(k.lower() for k in (kinds or FEATURE_KINDS_DEFAULT))
        feats = []
        for f in entry.get("features", []):
            ftype = f.get("type", "")
            if ftype.lower() not in wanted:
                continue
            loc = f.get("location", {})
            start = (loc.get("start") or {}).get("value")
            end = (loc.get("end") or {}).get("value")
            if start is None or end is None:
                continue
            if ftype == "Disulfide bond" and start != end:
                spec = ":%d,%d" % (start, end)          # the two cysteines, not the residues between them
            else:
                spec = ":%d-%d" % (start, end) if start != end else ":%d" % start
            feats.append({
                "type": ftype,
                "start": start,
                "end": end,
                "description": f.get("description", ""),
                "spec": spec,
            })
        seq = entry.get("sequence", {})
        meta = entry.get("_pellaeon") or {}
        return {
            "accession": acc,
            "gene": ((entry.get("genes") or [{}])[0].get("geneName") or {}).get("value", ""),
            "length": seq.get("length"),
            "features": feats,
            "count": len(feats),
            "release": str(meta.get("release") or ""),
            "fetched": str(meta.get("fetched") or ""),
        }
