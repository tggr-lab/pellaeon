"""Find PDB entries from a description ("an archaeal tRNA", "a tRNA synthetase-tRNA complex"): the RCSB search API for
the entry ids, then the RCSB data API for what each entry holds. Free, no key. Stdlib only; cached on disk.

    https://search.rcsb.org/rcsbsearch/v2/query      https://data.rcsb.org/graphql

find_structures (3D-Beacons) lists the entries of one protein by UniProt accession; this one takes free text, so it
also covers nucleic acids and complexes, which have no accession.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from typing import Any, Dict, List, Optional

from .http import request_json

SEARCH_URL = "https://search.rcsb.org/rcsbsearch/v2/query"
DATA_URL = "https://data.rcsb.org/graphql"
_ORGANISMS = {"human": "Homo sapiens", "humans": "Homo sapiens", "h. sapiens": "Homo sapiens", "mouse": "Mus musculus",
              "mice": "Mus musculus", "rat": "Rattus norvegicus", "yeast": "Saccharomyces cerevisiae",
              "baker's yeast": "Saccharomyces cerevisiae", "e. coli": "Escherichia coli", "e.coli": "Escherichia coli",
              "ecoli": "Escherichia coli", "archaea": "Archaea", "archaeal": "Archaea", "archaeon": "Archaea",
              "bacteria": "Bacteria", "bacterial": "Bacteria", "bacterium": "Bacteria", "virus": "Viruses",
              "viral": "Viruses", "viruses": "Viruses", "eukaryote": "Eukaryota", "eukaryotic": "Eukaryota",
              "eukaryotes": "Eukaryota", "plant": "Viridiplantae", "plants": "Viridiplantae", "fungi": "Fungi",
              "fungal": "Fungi", "mammal": "Mammalia", "mammalian": "Mammalia", "bovine": "Bos taurus", "cow": "Bos taurus",
              "pig": "Sus scrofa", "porcine": "Sus scrofa", "chicken": "Gallus gallus", "zebrafish": "Danio rerio",
              "fly": "Drosophila melanogaster", "fruit fly": "Drosophila melanogaster", "worm": "Caenorhabditis elegans"}
_MOLECULES = {"protein": "Protein", "proteins": "Protein", "peptide": "Protein", "rna": "RNA", "trna": "RNA", "mrna": "RNA",
              "rrna": "RNA", "dna": "DNA", "hybrid": "NA-hybrid", "na-hybrid": "NA-hybrid"}
_METHODS = {"xray": "X-RAY DIFFRACTION", "x-ray": "X-RAY DIFFRACTION", "crystal": "X-RAY DIFFRACTION",
            "em": "ELECTRON MICROSCOPY", "cryo-em": "ELECTRON MICROSCOPY", "cryoem": "ELECTRON MICROSCOPY",
            "nmr": "SOLUTION NMR"}
_DETAILS = """{ entries(entry_ids: %s) { rcsb_id struct { title }
 rcsb_entry_info { resolution_combined experimental_method deposited_polymer_monomer_count polymer_entity_count }
 rcsb_accession_info { initial_release_date }
 polymer_entities { rcsb_polymer_entity { pdbx_description } entity_poly { rcsb_entity_polymer_type rcsb_sample_sequence_length }
  rcsb_entity_source_organism { ncbi_scientific_name } rcsb_polymer_entity_container_identifiers { auth_asym_ids } } } }"""


def _term(attribute: str, value: Any, operator: str = "exact_match") -> Dict[str, Any]:
    return {"type": "terminal", "service": "text", "parameters": {"attribute": attribute, "operator": operator, "value": value}}


def build_query(query: str, organism: str = "", molecule: str = "", method: str = "", alone: bool = False,
                rows: int = 40) -> Dict[str, Any]:
    """The search request. Organism and molecule type are matched on the same polymer entity, so 'RNA from Homo
    sapiens' does not return a human protein bound to a bacterial RNA."""
    nodes: List[Dict[str, Any]] = []
    if (query or "").strip():
        nodes.append({"type": "terminal", "service": "full_text", "parameters": {"value": query.strip()}})
    if organism:
        nodes.append(_term("rcsb_entity_source_organism.taxonomy_lineage.name", organism))
    if molecule:
        nodes.append(_term("entity_poly.rcsb_entity_polymer_type", molecule))
    if method:
        nodes.append(_term("exptl.method", method))
    if alone:
        nodes.append(_term("rcsb_entry_info.polymer_entity_count", 1, "equals"))
    return {"query": {"type": "group", "logical_operator": "and", "nodes": nodes}, "return_type": "polymer_entity",
            "request_options": {"paginate": {"start": 0, "rows": rows}, "sort": [{"sort_by": "score", "direction": "desc"}]}}


def summarize_entry(e: Dict[str, Any]) -> Dict[str, Any]:
    info = e.get("rcsb_entry_info") or {}
    res = info.get("resolution_combined") or []
    date = ((e.get("rcsb_accession_info") or {}).get("initial_release_date") or "")[:4]
    ents = []
    for pe in (e.get("polymer_entities") or [])[:8]:
        poly = pe.get("entity_poly") or {}
        orgs = sorted({o.get("ncbi_scientific_name") for o in (pe.get("rcsb_entity_source_organism") or []) if o.get("ncbi_scientific_name")})
        ents.append({"molecule": ((pe.get("rcsb_polymer_entity") or {}).get("pdbx_description") or "")[:70],
                     "type": poly.get("rcsb_entity_polymer_type"), "length": poly.get("rcsb_sample_sequence_length"),
                     "organism": ", ".join(orgs)[:60] or None,
                     "chains": ",".join(((pe.get("rcsb_polymer_entity_container_identifiers") or {}).get("auth_asym_ids") or [])[:8])})
    more = len(e.get("polymer_entities") or []) - len(ents)
    out = {"pdb_id": (e.get("rcsb_id") or "").upper(), "title": ((e.get("struct") or {}).get("title") or "")[:140],
           "method": info.get("experimental_method"), "resolution": round(float(res[0]), 2) if res else None,
           "year": int(date) if date.isdigit() else None, "polymer_residues": info.get("deposited_polymer_monomer_count"),
           "molecules": ents, "open_with": "open %s" % (e.get("rcsb_id") or "").lower()}
    if more > 0:
        out["more_molecules"] = more
    return out


class PdbSearchClient:
    def __init__(self, cache_dir: Optional[str] = None, timeout: float = 25, max_age_days: int = 7):
        self.cache_dir = cache_dir
        self.timeout = timeout
        self.max_age = max_age_days * 86400
        if cache_dir:
            os.makedirs(cache_dir, exist_ok=True)

    def _cached(self, key: str, fetch):
        p = os.path.join(self.cache_dir, hashlib.sha1(key.encode("utf-8")).hexdigest()[:24] + ".json") if self.cache_dir else None
        if p and os.path.exists(p) and time.time() - os.path.getmtime(p) < self.max_age:
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:  # noqa: BLE001
                pass
        data = fetch()
        if p:
            try:
                with open(p, "w", encoding="utf-8") as f:
                    json.dump(data, f)
            except Exception:  # noqa: BLE001
                pass
        return data

    def search(self, query: str, organism: str = "", molecule: str = "", method: str = "", alone: bool = False,
               limit: int = 8) -> Dict[str, Any]:
        query = re.sub(r"\s+", " ", query or "").strip()[:200]
        org = (organism or "").strip()
        org = _ORGANISMS.get(org.lower(), org)
        mol_in = (molecule or "").strip().lower()
        mol = _MOLECULES.get(mol_in, "")
        if mol_in and not mol:
            return {"error": "molecule must be 'protein', 'rna' or 'dna', not %r" % molecule}
        meth_in = (method or "").strip().lower()
        meth = _METHODS.get(meth_in, "")
        if meth_in and not meth:
            return {"error": "method must be 'xray', 'em' or 'nmr', not %r" % method}
        if not (query or org or mol):
            return {"error": "Give a description to search for, e.g. query 'tRNA', organism 'archaea', molecule 'rna'."}
        limit = max(1, min(int(limit or 8), 15))
        body = build_query(query, org, mol, meth, bool(alone), rows=limit * 5)
        try:
            found = self._cached("s|" + json.dumps(body, sort_keys=True),
                                 lambda: request_json("POST", SEARCH_URL, headers={"Content-Type": "application/json"},
                                                      body=body, timeout=self.timeout))
        except Exception as e:  # noqa: BLE001
            return {"error": "PDB search failed: %s" % str(e)[:200]}
        asked = {k: v for k, v in (("query", query), ("organism", org), ("molecule", mol), ("method", meth),
                                   ("alone", bool(alone))) if v}
        ids: List[str] = []
        for r in (found or {}).get("result_set") or []:
            pid = str(r.get("identifier") or "").split("_")[0].upper()
            if pid and pid not in ids:
                ids.append(pid)
        if not ids:
            return {"searched": asked, "matches": 0, "entries": [],
                    "note": "No PDB entry matches. Try fewer or different words, or drop a filter. Do not guess an id."}
        ids = ids[:limit]
        try:
            data = self._cached("d|" + ",".join(ids),
                                lambda: request_json("POST", DATA_URL, headers={"Content-Type": "application/json"},
                                                     body={"query": _DETAILS % json.dumps(ids)}, timeout=self.timeout))
            by_id = {(e.get("rcsb_id") or "").upper(): e for e in ((data or {}).get("data") or {}).get("entries") or []}
            entries = [summarize_entry(by_id[i]) if i in by_id else {"pdb_id": i, "open_with": "open %s" % i.lower()} for i in ids]
        except Exception as e:  # noqa: BLE001
            entries = [{"pdb_id": i, "open_with": "open %s" % i.lower()} for i in ids]
        out = {"searched": asked, "entries_listed": len(entries),
               "matching_molecules_in_pdb": int((found or {}).get("total_count") or len(ids)), "entries": entries,
               "note": "Real PDB entries, best text match first. The choice of entry is the user's: when more than one "
                       "fits and the user did not say which, or 'any', or 'you choose', call ask_user with up to four "
                       "entries as options (id, title, organism, resolution) and open nothing yet. With one clear fit, "
                       "or when told to choose, open it and say which entry and why. Never open an id that is not in a "
                       "search result or the user's words."}
        if alone:
            # the filter is polymer_entity_count == 1: hemoglobin hits with 8 chains and their hemes passed it
            out["alone_means"] = ("Each entry has one polymer entity (one kind of protein or nucleic chain). A bound "
                                  "ligand, ion or cofactor and several copies of that chain may still be present: do not "
                                  "call these entries unbound or monomer structures; the chains field lists the copies.")
            out["note"] += (" 'alone' kept entries with one polymer entity only; ligands and several copies of the "
                            "chain may still be present.")
        return out
