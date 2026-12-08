"""Exact sequence arithmetic for sequences the user types (positions, slices, motifs, lengths, faithful copies).

Language models read text in chunks, not letters, so they miscount positions in a sequence and drift when they copy a
long one. Everything here is computed, counting from 1, so the model can quote it instead of counting. Pure functions: no ChimeraX.
"""
import re
from bisect import bisect_right
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

_NUC = set("ACGTUN")
_IUPAC = set("ACGTUNRYKMSWBDHV")              # nucleotide codes, ambiguity codes included
_AA = set("ACDEFGHIKLMNPQRSTVWYX")            # the 20 amino acids and X; not B/J/O/U/Z, which are mostly in words
# letters (any script, so a modified base such as Ψ stays inside its sequence) or everything else
_TOKEN_RE = re.compile(r"[^\W\d_]+|[\W\d_]+")
# what may sit between the pieces of one pasted sequence: spaces and line breaks, and position numbers set off by them
_GAP_RE = re.compile(r"^(?=.*\s)[\s\d]+$", re.S)

_PROTEIN_WORDS_RE = re.compile(r"\b(peptides?|proteins?|polypeptides?|amino[- ]acids?)\b", re.I)
_NUCLEIC_WORDS_RE = re.compile(r"\b(rna|dna|mrna|trna|nucleic|nucleotides?|oligo\w*|bases?|ribozyme|aptamer|primer|codons?)\b", re.I)
_ENCODED_RE = re.compile(r"\b(encod\w*|translat\w*|amino[- ]acids?|codes? for)\b", re.I)


def _letters(seq: str) -> List[str]:
    return [c for c in seq.upper() if "A" <= c <= "Z"]


def kind_of(seq: str) -> str:
    """'RNA', 'DNA', 'nucleic' (both T and U, or neither), or 'protein'. Nucleotide ambiguity codes (N, R, Y...) are
    nucleotides when most letters are A/C/G/T/U; a letter outside the alphabets (a modified base) is ignored."""
    letters = _letters(seq)
    s = set(letters)
    # ambiguity codes other than N are rare in a real nucleotide sequence; S, K, M... are common in peptides (GGGGS)
    if letters and s <= _IUPAC and sum(c in _NUC for c in letters) >= 0.85 * len(letters):
        if "U" in s and "T" not in s:
            return "RNA"
        if "T" in s and "U" not in s:
            return "DNA"
        return "nucleic"
    return "protein"


def kind_in(seq: str, text: str = "") -> str:
    """kind_of, but a sequence of only A/C/G letters (no T, no U: GAGAGAGA, AAAAAAAAAA) in a request about a peptide or
    protein is a protein. "Residue" is not a protein word: ChimeraX calls nucleotides residues."""
    k = kind_of(seq)
    if k != "protein" and not ({"T", "U"} & set(seq.upper())) and _PROTEIN_WORDS_RE.search(text or "") \
            and not _NUCLEIC_WORDS_RE.search(text or ""):
        return "protein"
    return k


_AA_EXT = set("UBZO")                         # selenocysteine, Asx, Glx, pyrrolysine


def _is_piece(tok: str, explicit: bool = False) -> bool:
    """A word that can be part of a sequence: upper case amino acids or nucleotide codes, or lower case nucleotides.
    At most one letter in ten may be outside them (a modified base: GGCAGΨCGC). Where the text is a sequence for
    certain (a sequence field, the lines of a FASTA record: `explicit`), also lower case amino acids, and U, B, Z or O
    among amino acids, at most one letter in ten ("UBIQUITIN" is a name)."""
    asc = "".join(c for c in tok if c.isascii())
    if not asc or len(tok) - len(asc) > max(1, len(tok) // 10):
        return False
    u = asc.upper()
    extended = explicit and set(u) <= _AA | _AA_EXT and sum(c in _AA_EXT for c in u) <= max(1, len(u) // 10)
    if asc.isupper():
        return set(asc) <= _AA or set(asc) <= _IUPAC or extended
    return asc.islower() and (set(u) <= _NUC or extended)


# words that may sit next to a sequence and happen to be in its alphabet ("Fold <seq> RNA", "<seq> at position 3")
_WORDS = {"RNA", "DNA", "MRNA", "TRNA", "CDNA", "SSDNA", "DSDNA", "PDB", "ID", "I", "A", "AN", "AT", "AS", "IS", "IT", "IN",
          "AND", "THE", "ACT", "CAT", "CAN", "TAG", "GAG", "CUT", "GUT", "TUG", "NAG", "TAN", "ANT"}


def _is_word(piece: str, core: List[str], prose_after: bool = False) -> bool:
    """`piece`, at either end of a run, is a word typed beside the sequence `core`, not part of it. Always: a change of
    case ("<SEQ> a ribozyme"), a letter outside a nucleic core's alphabet ("<RNA seq> I want"), a word that is not
    itself nucleotides (RNA, DNA, THE), or one of 1-2 letters (a, at). A longer word made of nucleotides (tag, can) only
    in lower case with more prose after it ("... ccgcc can you?"); otherwise it is the last group of a wrapped paste."""
    w = piece.upper()
    ref = max(core, key=len)
    if len(piece) > len(ref):
        return False                                   # the sequence is the longest piece, never the word
    if piece.isupper() != ref.isupper():
        return True
    if kind_of("".join(core)) != "protein" and not set(w) <= _NUC:
        return True
    if w in _WORDS:
        # prose is not typed in capitals; tag is a stop codon, the usual last group of an ORF
        return len(w) <= 2 or not set(w) <= _NUC or (prose_after and piece.islower() and w != "TAG")
    return False


def _codons(pieces: List[str]) -> bool:
    """Codons: 4 or more groups of 3 nucleotides between whatever sits at the ends ("MET GLN ILE" is not codons)."""
    inner = pieces[1:-1] if len(pieces) > 2 else pieces
    return (sum(len(p) == 3 and set(p.upper()) <= _NUC for p in pieces) >= 4
            and all(len(p) == 3 and set(p.upper()) <= _NUC for p in inner))


def _grouped(pieces: List[str]) -> bool:
    """The pieces are one pasted sequence: one piece; codons; whole lines of sequence (any widths: a sequence wrapped
    by hand); or groups of one width on a line (3 or more for nucleotides, 5 or more for a protein) with a last group no
    wider ("GGCAGGGCAG CGCAG...", 42 letters then 3)."""
    if len(pieces) == 1:
        return True
    if any(isinstance(p, _Line) for p in pieces[1:]):
        lines, cur = [], [pieces[0]]
        for p in pieces[1:]:
            if isinstance(p, _Line):
                lines.append(cur)
                cur = []
            cur.append(p)
        lines.append(cur)
        return all(_grouped([str(x) for x in ln]) for ln in lines)
    nuc = kind_of("".join(pieces)) != "protein"
    if nuc and len(pieces) >= 4 and all(len(p) == 3 for p in pieces):
        return True
    w = {len(p) for p in pieces[:-1]}
    return len(w) == 1 and min(w) >= (3 if nuc else 5) and len(pieces[-1]) <= min(w)


class _Line(str):
    """A piece that starts a new line."""


def _core(pieces: List[str]) -> List[str]:
    """The longest run of pieces that is one pasted sequence and holds the longest piece ("HUMAN <ubiquitin>" is the
    ubiquitin)."""
    if _grouped(pieces):
        return pieces
    k = max(range(len(pieces)), key=lambda i: len(pieces[i]))
    best = [pieces[k]]
    for i in range(0, k + 1):
        for j in range(len(pieces), k, -1):
            if j - i > len(best) and _grouped(pieces[i:j]):
                best = pieces[i:j]
    return best


def extract_sequences(text: str, min_len: int = 6, explicit: bool = False) -> List[str]:
    """Sequences typed in the text, upper case, in order, without duplicates. A sequence pasted in groups
    ("GGCAGGGCAG CGCAGUCGGA ...", FASTA lines, numbered lines) is joined; FASTA records are kept apart. Words typed
    beside a sequence are not joined to it. Remembered per text: every message of a chat is read again on each turn
    and each sequence check, and a paste of some hundred uneven groups takes seconds to read once. `explicit`: the
    text is a field that holds a sequence (see _is_piece)."""
    return list(_extract_cached(text or "", min_len, explicit))


@lru_cache(maxsize=256)
def _extract_cached(text: str, min_len: int, explicit: bool = False) -> Tuple[str, ...]:
    return tuple(_extract_sequences(text, min_len, explicit))


def _extract_sequences(text: str, min_len: int = 6, explicit: bool = False) -> List[str]:
    # a FASTA header ends one record: it becomes a separator, so records are not joined into one sequence. The lines
    # of a record (one word of letters each, up to a line that is not) are a sequence for certain: read as explicit
    fasta = any(l.lstrip().startswith(">") for l in (text or "").splitlines())
    lines, in_record, starts, pos = [], [], [], 0
    record = False
    for l in (text or "").splitlines():
        header = l.lstrip().startswith(">")
        record = header or (record and bool(re.fullmatch(r"\s*[A-Za-z]+\*?\s*", l)))
        lines.append("." if header else l)
        in_record.append(record and not header)
        starts.append(pos)
        pos += len(lines[-1]) + 1
    text = "\n".join(lines)
    out: List[str] = []
    run: List[str] = []

    def close(closer: str = ""):
        pieces = list(run)
        run.clear()
        if not pieces:
            return
        if closer[:1].isdigit() and len(pieces) > 1 and len(pieces[-1]) <= 2:
            pieces.pop()                               # "<seq> C17A": the C of a mutation, not of the sequence
        codons, prose = _codons(pieces), closer[:1].isalpha()

        def word(p, core, end):
            if fasta and end and isinstance(p, _Line) and p.isupper() == max(core, key=len).isupper():
                return False                           # the last line of a FASTA record may be one base
            if codons and len(p) == 3 and p.upper() not in ("RNA", "DNA", "AND", "THE"):
                return False                           # a first or last codon may be GAG or TAG
            return _is_word(p, core, prose and end)
        while len(pieces) > 1 and word(pieces[0], pieces[1:], False):
            pieces.pop(0)
        while len(pieces) > 1 and word(pieces[-1], pieces[:-1], True):
            pieces.pop()
        pieces = _core(pieces)
        seq = "".join(str(p) for p in pieces).upper()
        if len(seq) < 20 and any(str(p).islower() and not {c for c in str(p).upper() if c.isascii()} <= _NUC for p in pieces):
            return                                     # lower case amino acids: a word ("sequence") unless long
        if len(seq) >= min_len and seq not in out:
            out.append(seq)

    found = [(m.group(0), explicit or in_record[max(0, bisect_right(starts, m.start()) - 1)] if starts else explicit)
             for m in _TOKEN_RE.finditer(text)]
    toks = [t for t, _ in found]
    newline = False
    for i, tok in enumerate(toks):
        if tok[0].isalpha():
            if _is_piece(tok, found[i][1]):
                run.append(_Line(tok) if newline and run else tok)
            else:
                close(tok)
            newline = False
        elif not _GAP_RE.match(tok):
            close(tok)
            newline = False
        else:
            newline = newline or "\n" in tok
        if tok[0].isalpha() or not _GAP_RE.match(tok):
            continue
        if run and "\n" not in tok and i + 1 < len(toks) and toks[i + 1][0].isalpha() and not _is_piece(toks[i + 1], found[i + 1][1]):
            close(toks[i + 1])                         # prose follows on the same line: "<seq> can you?"
    close()
    return out


_UNIT = r"(?:positions?|pos\.?|residues?|nucleotides?|bases?|nts?|aas?|amino[- ]acids?|letters?|characters?)"
_NUMW = r"(\d{1,3}(?:,\d{3})+(?![\d,])|\d+)"         # 1,234 is one number; 34, 35 is a list
_DASH = r"\s*(?:-|–|—|to|through|thru|\.\.)\s*"
_ZERO_RE = re.compile(r"\b(?:count(?:ing|ed)?|number(?:ing|ed)?|index(?:ing|ed)?|start(?:ing)?)\s+(?:from|at)\s+(?:0|zero)\b"
                      r"|\(\s*(?:0|zero)[- ]?(?:based|indexed)\s*\)"
                      r"|\b(?:0|zero)[- ]?(?:based|indexed)\s+(?:positions?|numbering|indices|index(?:es|ing)?|coordinates?)\b", re.I)
_ONE_RE = re.compile(r"\b(?:count(?:ing|ed)?|number(?:ing|ed)?|start(?:ing)?)\s+(?:from|at)\s+(?:1|one)\b|\b(?:1|one)[- ]based\b", re.I)
_CODON_POS_RE = re.compile(r"\b(\d+)(?:st|nd|rd|th)\s+(?:position|base|nucleotide|letter)\s+(?:of|in)\s+(?:the\s+)?"
                           r"(\d+)(?:st|nd|rd|th)\s+codon\b", re.I)
_CODON_RE = re.compile(r"\b(\d+)(?:st|nd|rd|th)\s+codon\b|\bcodon\s+(?:number\s+)?(\d+)\b", re.I)
_ORD_RANGE_RE = re.compile(r"\b(\d+)(?:st|nd|rd|th)" + _DASH + r"(\d+)(?:st|nd|rd|th)?\s+" + _UNIT, re.I)
_LIST_RE = re.compile(r"\b(" + _UNIT + r")\s+(\d+(?:\s*,\s*\d+)*\s*,?\s*(?:and|&)\s*\d+|\d+(?:\s*,\s*\d+)+)\b", re.I)
_RANGE_RE = re.compile(r"\b" + _UNIT + r"\s*" + _NUMW + _DASH + _NUMW + r"\b", re.I)
_SINGLE_RE = re.compile(r"\b" + _UNIT + r"\s*(?:number\s*)?" + _NUMW + r"(?!\s*(?:-|–|—|to|through|thru|\.\.)\s*\d)", re.I)
_ORDINAL_RE = re.compile(r"\b(\d+)(?:st|nd|rd|th)\s+(?:position|residue|nucleotide|base|amino[- ]acid|letter)", re.I)
_ENDS_RE = re.compile(r"\b(first|last)\s+(\d+)\s+(?:positions?|residues?|nucleotides?|bases?|nts?|amino[- ]acids?|letters?)", re.I)


# positions counted from the other end ("the 5th base from the 3' end", "residue 3 from the C-terminus")
_FROM_END_RE = re.compile(r"\b(?:from|before)\s+(?:the\s+|its\s+)?(?:3\s*['\u2032\u2019]|three[- ]prime|c[- ]?term|end\b|back\b|tail\b)"
                          r"|\bcount(?:ing|ed)?\s+back", re.I)


def zero_based(text: str) -> bool:
    """The user numbers positions from 0 ("counting from 0", "0-based")."""
    return bool(_ZERO_RE.search(text or "")) and not _ONE_RE.search(text or "")


def _num(s: str) -> int:
    return int(s.replace(",", ""))


def position_requests(text: str) -> List[Tuple[Optional[int], Optional[int], str]]:
    """(start, end, label) for each position request, 1-based and inclusive, in the order asked. 'first 10' is
    (1, 10); 'last 5' is (-5, None), resolved against a sequence by slice_at. Positions the user numbers from 0 are
    converted; "34, 35 and 36" is one range; "the 3rd position of the 12th codon" is position 36."""
    t = text or ""
    if _FROM_END_RE.search(t):
        return []      # "the 5th base from the 3' end" is not position 5: nothing is computed from the wrong end
    shift = 1 if zero_based(t) else 0
    found: List[Tuple[int, Tuple[Optional[int], Optional[int], str]]] = []

    def take(rx, fn):
        nonlocal t
        for m in list(rx.finditer(t)):
            for r in fn(m):
                found.append((m.start(), r))
            t = t[:m.start()] + " " * (m.end() - m.start()) + t[m.end():]     # a span is read once

    take(_CODON_POS_RE, lambda m: [(3 * (int(m.group(2)) - 1) + int(m.group(1)),) * 2 + (m.group(0),)]
         if 1 <= int(m.group(1)) <= 3 else [])
    take(_CODON_RE, lambda m: [(3 * int(m.group(1) or m.group(2)) - 2, 3 * int(m.group(1) or m.group(2)), m.group(0))])

    def listed(m):
        unit, body = m.group(1), m.group(2)
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+", body) and not (unit.lower().endswith("s") and body.count(",") == 1):
            return [(_num(body) + shift,) * 2 + (m.group(0),)]      # position 1,234 (and 1,234,567) is one number
        ns = [int(x) + shift for x in re.findall(r"\d+", body)]
        if ns == list(range(ns[0], ns[0] + len(ns))):
            return [(ns[0], ns[-1], m.group(0))]
        return [(n, n, m.group(0)) for n in ns]
    take(_RANGE_RE, lambda m: [(min(_num(m.group(1)), _num(m.group(2))) + shift, max(_num(m.group(1)), _num(m.group(2))) + shift,
                                m.group(0))])
    take(_LIST_RE, listed)
    take(_ORD_RANGE_RE, lambda m: [(min(int(m.group(1)), int(m.group(2))) + shift, max(int(m.group(1)), int(m.group(2))) + shift,
                                    m.group(0))])
    take(_SINGLE_RE, lambda m: [(_num(m.group(1)) + shift,) * 2 + (m.group(0),)])
    take(_ORDINAL_RE, lambda m: [(int(m.group(1)) + shift,) * 2 + (m.group(0),)])
    take(_ENDS_RE, lambda m: [(1, int(m.group(2)), m.group(0)) if m.group(1).lower() == "first"
                              else (-int(m.group(2)), None, m.group(0))])
    seen, uniq = set(), []
    for _, r in sorted(found, key=lambda x: x[0]):
        if r[:2] not in seen:
            seen.add(r[:2])
            uniq.append(r)
    return uniq


def requests_for(seq: str, text: str) -> List[Tuple[Optional[int], Optional[int], str]]:
    """position_requests for one sequence. In a protein "codon 12" is residue 12, and a position inside a codon means
    nothing."""
    if kind_in(seq, text) != "protein":
        return position_requests(text)
    out = []
    for a, b, lab in position_requests(text):
        if re.search(r"codon", lab, re.I):
            m = _CODON_RE.search(lab)
            if m:
                n = int(m.group(1) or m.group(2))
                out.append((n, n, lab))
            continue
        out.append((a, b, lab))
    return out


def _end_name(kind: str) -> str:
    return "N-terminus" if kind == "protein" else "5' end"


def slice_at(seq: str, start: Optional[int], end: Optional[int], flank: int = 3) -> Dict[str, object]:
    """The letters at start..end (1-based, inclusive) with `flank` letters on each side shown in brackets."""
    n = len(seq)
    if start is not None and start < 0:            # 'last N'
        start, end = n + start + 1, n
    if start is None or end is None or start < 1 or end < start:
        return {"error": "positions must be 1 or more, start before end"}
    if start > n:
        return {"error": "position %d is past the end: the sequence is %d long" % (start, n), "length": n}
    clipped = end > n
    end = min(end, n)
    lo, hi = max(1, start - flank), min(n, end + flank)
    out = {"start": start, "end": end, "letters": seq[start - 1:end],
           "context": "%d-%d: %s[%s]%s" % (lo, hi, seq[lo - 1:start - 1], seq[start - 1:end], seq[end:hi])}
    if clipped:
        out["note"] = "the sequence ends at %d" % n
    return out


def find_motif(seq: str, motif: str) -> List[int]:
    """Every 1-based start of motif in seq (overlaps included). T and U match each other in a nucleic sequence."""
    s, m = seq.upper(), re.sub(r"[^A-Za-z]", "", motif or "").upper()
    if not m:
        return []
    if kind_of(s) != "protein":
        s, m = s.replace("U", "T"), m.replace("U", "T")
    return [i + 1 for i in range(len(s) - len(m) + 1) if s.startswith(m, i)]


def composition(seq: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for c in seq:
        out[c] = out.get(c, 0) + 1
    return dict(sorted(out.items()))


def letter_counts(letters: str) -> Dict[str, object]:
    """Counts of each letter, most frequent first, with the percentage of the whole: nothing left to count or divide."""
    n = len(letters)
    counts = sorted(composition(letters).items(), key=lambda kv: (-kv[1], kv[0]))
    return {"total": n, "counts": {k: v for k, v in counts},
            # halves up, as the calculate tool rounds them: 5 of 16 is 31.3 (round(31.25, 1) gives 31.2)
            "percent": {k: ((2000 * v + n) // (2 * n)) / 10 for k, v in counts} if n else {},
            "most_common": [k for k, v in counts if v == counts[0][1]] if counts else []}


def describe(seq: str, start: Optional[int] = None, end: Optional[int] = None, motif: str = "") -> Dict[str, object]:
    """Everything the sequence_positions tool returns for one sequence."""
    k = kind_of(seq)
    out: Dict[str, object] = {"length": len(seq), "type": k,
                              "numbering": "counting from 1 at the %s" % _end_name(k), "composition": composition(seq)}
    out["letter_counts"] = letter_counts(seq)
    if start is not None:
        out["positions"] = slice_at(seq, start, end if end is not None else start)
        if len(str(out["positions"].get("letters") or "")) >= 8:
            out["positions"]["letter_counts"] = letter_counts(str(out["positions"]["letters"]))
    if motif:
        out["motif"] = {"motif": motif.upper(), "starts": find_motif(seq, motif)}
    return out


def chain_answer(cs: Dict[str, object], start: Optional[int] = None, end: Optional[int] = None,
                 motif: str = "") -> Dict[str, object]:
    """What sequence_positions returns for an open chain. `cs` is the chain's full sequence with the residue number at
    every position (None where the residue is not in the model). A number in a question about a chain can mean the
    residue number or the position counted from the start of the chain: both are answered when they differ."""
    seq, nums = str(cs.get("sequence") or ""), list(cs.get("numbers") or [])
    present = [n for n in nums if n is not None]
    out: Dict[str, object] = {"chain": cs.get("chain"), "type": cs.get("kind"), "length": len(seq),
                              "residues_in_model": cs.get("modelled"), "residues_not_in_model": cs.get("missing"),
                              "residue_numbers": ("%d-%d" % (present[0], present[-1])) if present else "none"}
    if cs.get("insertion_codes"):
        out["note"] = "This chain has insertion codes; residue numbers alone do not name every residue."
    if cs.get("modified"):
        out["modified_residues"] = cs["modified"]
        out["note_on_modified"] = ("The letters show each modified residue as its parent (a methylated G as G). Say whether "
                                   "a count or percentage includes the modified ones.")

    codes = list(cs.get("insertion_codes") or [])

    def number_at(i: int):
        if not (0 <= i < len(nums)) or nums[i] is None:
            return "not in the model"
        # 184A, not 184, when both are in the chain
        return "%d%s" % (nums[i], codes[i]) if i < len(codes) and codes[i] else nums[i]

    def by_position(a: int, b: int) -> Dict[str, object]:
        sl = slice_at(seq, a, b)
        if "letters" in sl:
            a2, b2 = int(sl["start"]), int(sl["end"])
            sl["residue_numbers"] = [number_at(i) for i in range(a2 - 1, b2)] if b2 - a2 < 12 else \
                "%s to %s" % (number_at(a2 - 1), number_at(b2 - 1))
        return sl

    # a plain number names the residue without an insertion code: 184 is not 184A
    plain = [None if k < len(codes) and codes[k] else n for k, n in enumerate(nums)]

    def by_number(a: int, b: int) -> Dict[str, object]:
        if a not in plain or b not in plain:
            miss = [n for n in (a, b) if n not in plain]
            coded = ["%d%s" % (n, codes[k]) for k, n in enumerate(nums) if n in miss and plain[k] is None]
            return {"error": "residue %s is not in the model (the chain's residues are numbered %s)%s"
                             % (" and ".join(str(n) for n in dict.fromkeys(miss)), out["residue_numbers"],
                                "; with an insertion code it has %s" % ", ".join(coded) if coded else "")}
        i, j = plain.index(a), plain.index(b)
        if j < i:
            return {"error": "residue %d comes after residue %d in this chain" % (a, b)}
        r: Dict[str, object] = {"residue_numbers": "%d-%d" % (a, b) if b != a else str(a), "letters": seq[i:j + 1],
                                "position_in_chain": "%d-%d" % (i + 1, j + 1) if j != i else i + 1}
        gaps = sum(1 for n in nums[i:j + 1] if n is None)
        if gaps:
            r["note"] = "%d of these residues are not in the model" % gaps
        return r

    if start is not None:
        e = end if end is not None else start
        if start < 0 and start not in plain:
            out["positions"] = by_position(start, e)      # the last N
            if start in nums:
                # numbered like that only with an insertion code (-2A): say so beside "the last two"
                out["as_residue_numbers"] = by_number(start, e)
        elif start < 0:
            # this chain has a residue numbered like that: "-2" may be that residue or "the last two"
            out["as_residue_numbers"] = by_number(start, e)
            out["as_the_last_%d" % -start] = by_position(start, e)
            out["note_on_numbering"] = ("This chain has a residue numbered %d. Answer with the reading the user's "
                                        "words mean and say which it is." % start)
        else:
            num, pos = by_number(start, e), by_position(start, e)
            same = "letters" in num and "letters" in pos and num["letters"] == pos["letters"] and \
                num.get("position_in_chain") in (start, "%d-%d" % (start, e))
            if same:
                out["positions"] = num
            else:
                out["as_residue_numbers"] = num
                out["as_positions_counted_from_the_chain_start"] = pos
                out["note_on_numbering"] = ("Residue numbers and positions counted from the start differ in this chain. "
                                            "Answer with the one the user's words mean and say which it is.")
    if motif:
        starts = find_motif(seq, motif)
        out["motif"] = {"motif": re.sub(r"[^A-Za-z]", "", motif).upper(), "found": len(starts),
                        "starts_at_residue_number": [number_at(i - 1) for i in starts],
                        # the whole stretch, so the reply can say "302 to 306" without counting
                        "residue_numbers": ["%s-%s" % (number_at(i - 1), number_at(i - 2 + len(re.sub(r"[^A-Za-z]", "", motif))))
                                            for i in starts],
                        "starts_at_position_in_chain": starts}
    for k in list(out):
        if isinstance(out[k], dict) and len(str(out[k].get("letters") or "")) >= 8:
            out[k]["letter_counts"] = letter_counts(str(out[k]["letters"]))
    out["letter_counts_whole_chain"] = letter_counts(seq)
    if cs.get("kind") != "protein":
        out["note_on_pairs"] = ("These are the letters of this one strand. Base pairs are not letter counts: for how many "
                                "GC or AT pairs call count_atoms with the nucleic spec (like '#1 & nucleic') and read `base_pairs`.")
    if start is None and not motif:
        out["sequence"] = seq if len(seq) <= 1500 else seq[:1500] + "... (%d more)" % (len(seq) - 1500)
    return out


_REFERS_RE = re.compile(r"\b(sequences?|rna|dna|triplets?|codons?|nucleotides?|bases?|ribozyme|oligo\w*|strand|"
                        r"(reverse[- ])?complement\w*|antisense)\b", re.I)
# a request to act on a structure ("color nucleotides 1-10 of the RNA red") is not about a typed sequence
_ACTION_RE = re.compile(r"^\s*(?:please\s+)?(colou?r|show|hide|label|select|delete|style|display|surface|cartoon|"
                        r"transparency|zoom|view|turn|move|open|close|save|set|measure|align|match)\b", re.I)


def _long_enough(seq: str, text: str) -> bool:
    """10 letters for nucleotides; 20 for a protein unless the text says peptide or protein (all-caps prose such as
    "CHAIN A RED" is in the amino-acid alphabet too)."""
    return len(seq) >= (10 if kind_of(seq) != "protein" or _PROTEIN_WORDS_RE.search(text or "") else 20)


_KIND_NOUN_RE = re.compile(r"\b(proteins?|peptides?|polypeptides?|[mt]?rna|dna|aptamers?|ribozymes?|primers?|oligo\w*)\b", re.I)


# "residues 30 to 36 of chain A", "#1/B", "model 2": a question about what is open, not about a sequence typed earlier
_OPEN_CHAIN_RE = re.compile(r"\bchain\s+[A-Za-z0-9]{1,2}\b|#\d+|\bmodel\s+#?\d+\b|\b(open|loaded)\s+(structure|model|chain)", re.I)


def _seqs_for(text: str, earlier: List[str] = ()) -> List[str]:
    """The sequences a message is about: those typed in it, else (when it speaks of a sequence: "positions 34-36 of
    the RNA") the most recent one typed earlier of the kind it names (protein, RNA, DNA)."""
    seqs = [s for s in extract_sequences(text) if _long_enough(s, text)]
    if (not seqs and earlier and _REFERS_RE.search(text or "") and not _ACTION_RE.search(text or "")
            and not _OPEN_CHAIN_RE.search(text or "")):
        t = text or ""
        # the molecule named after the position ("position 5 of the aptamer that binds the protein": the aptamer)
        d = re.search(r"\d", t)
        nouns = [m.group(1).lower() for m in _KIND_NOUN_RE.finditer(t, d.start() if d else 0)] or \
                [m.group(1).lower() for m in _KIND_NOUN_RE.finditer(t)]
        n = nouns[0] if nouns else ""
        want = ("protein" if re.match(r"(poly)?peptide|protein", n) else "DNA" if n == "dna" else
                "RNA" if re.match(r"[mt]?rna|ribozyme", n) else "nucleic" if n else None)
        pool = [s for s in earlier if want is None or kind_of(s) == want or (want != "protein" and kind_of(s) != "protein"
                and (want == "nucleic" or kind_of(s) == "nucleic"))]
        if pool:
            seqs = [pool[-1]]
    return seqs


_NAMES = {"A": ("ALA", "ALANINE"), "R": ("ARG", "ARGININE"), "N": ("ASN", "ASPARAGINE"), "D": ("ASP", "ASPARTATE", "ASPARTIC"),
          "C": ("CYS", "CYSTEINE"), "Q": ("GLN", "GLUTAMINE"), "E": ("GLU", "GLUTAMATE", "GLUTAMIC"), "G": ("GLY", "GLYCINE"),
          "H": ("HIS", "HISTIDINE"), "I": ("ILE", "ISOLEUCINE"), "L": ("LEU", "LEUCINE"), "K": ("LYS", "LYSINE"),
          "M": ("MET", "METHIONINE"), "F": ("PHE", "PHENYLALANINE"), "P": ("PRO", "PROLINE"), "S": ("SER", "SERINE"),
          "T": ("THR", "THREONINE"), "W": ("TRP", "TRYPTOPHAN"), "Y": ("TYR", "TYROSINE"), "V": ("VAL", "VALINE")}
_NUC_NAMES = {"A": ("ADENINE", "ADENOSINE"), "C": ("CYTOSINE", "CYTIDINE"), "G": ("GUANINE", "GUANOSINE"),
              "U": ("URACIL", "URIDINE"), "T": ("THYMINE", "THYMIDINE")}


_OTHER_QUESTION_RE = re.compile(r"\b(how many|how much|count(?!ing\b)\w*|number of|content|percent\w*|fraction|ratio|encod\w*|"
                                r"translat\w*|stop|why|compar\w*|same|differ\w*|match\w*|pair\w*|bind\w*|motif)\b|%", re.I)


def position_answers(text: str, earlier: List[str] = ()) -> List[Tuple[str, str, str]]:
    """(where, letters, kind) for each position the request asks of a typed sequence: what positions_note states.
    Empty when the note is not given, when the request asks something else about those positions (a count, what a
    codon means), or when an asked range is out of the sequence or was cut short."""
    if not positions_note(text, earlier) or _OTHER_QUESTION_RE.search(text or ""):
        return []      # "how many G in 10-20", "is 34-36 a stop codon": the answer is not the letters themselves
    zero = zero_based(text)
    out = []
    for s in _seqs_for(text, earlier):
        k = kind_in(s, text)
        for a, b, _lab in requests_for(s, text):
            r = slice_at(s, a, b)
            if "error" in r or r.get("note"):      # out of range or cut short: the reply has more to explain
                return []
            if zero:
                where = ("position %d counting from 0 (%d counting from 1)" % (r["start"] - 1, r["start"]) if r["start"] == r["end"]
                         else "positions %d-%d counting from 0 (%d-%d counting from 1)" % (r["start"] - 1, r["end"] - 1, r["start"], r["end"]))
            else:
                where = "position %d" % r["start"] if r["start"] == r["end"] else "positions %d-%d" % (r["start"], r["end"])
            out.append((where, str(r["letters"]), k))
    return out


def position_spans(text: str, earlier: List[str] = ()) -> List[Tuple[str, int, int]]:
    """(sequence, start, end), counted from 1, for each answer position_answers gives: what the panel shows as
    Pellaeon's own computation when the model answered from the note without calling the tool."""
    if not position_answers(text, earlier):
        return []
    out = []
    for s in _seqs_for(text, earlier):
        for a, b, _lab in requests_for(s, text):
            r = slice_at(s, a, b)
            if "error" not in r:
                out.append((s, int(r["start"]), int(r["end"])))
    return out


def letters_missing(reply: str, answers: List[Tuple[str, str, str]]) -> List[Tuple[str, str, str]]:
    """The computed answers a reply gets wrong: it does not state them and states other letters of the same length
    instead. Letters count when they stand as their own token ("AUC", "A-U-C",
    "**AUC**") or as the bracketed part of the context Pellaeon showed ("GGA[AUC]GAG"); one letter also by its name
    ("Ser", "serine", "guanine"). Lenient on purpose where a reply could be right: a lone "A" always passes."""
    r = re.sub(r"(?<![A-Za-z])([A-Z])(?:[-\u2013 ]([A-Z]))(?![A-Za-z])", r"\1\2", reply or "")
    for _ in range(40):      # "A-U-C" and "A U C" read as AUC
        r2 = re.sub(r"(?<![A-Za-z])([A-Z]{2,})[-\u2013 ]([A-Z])(?![A-Za-z])", r"\1\2", r)
        if r2 == r:
            break
        r = r2
    tokens = set(re.findall(r"[A-Za-z]+", r))
    upper = {t.upper() for t in tokens}      # names of one letter ("Serine", "guanine")
    bracketed = {m.upper() for m in re.findall(r"\[([A-Za-z]+)\]", r)}
    missing = []
    for where, letters, kind in answers:
        L = letters.upper()
        if L in bracketed:
            continue
        if len(L) == 1:
            names = (_NAMES if kind == "protein" else _NUC_NAMES).get(L, ())
            if L == "A" or L in tokens or any(n in upper for n in names):
                continue
        elif any(t.upper() == L and (t.isupper() or t.islower()) for t in tokens):
            continue
        # not stated. That is a wrong answer only when other letters stand in their place: a reply to "how many G in
        # positions 10-20" or "is 34-36 a stop codon" need not quote the slice at all
        if len(L) == 1:
            table = _NAMES if kind == "protein" else _NUC_NAMES
            rival = any(n in upper for k, ns in table.items() if k != L for n in ns) or any(
                len(t) == 1 and t.isupper() and t != L and t != "A" and t in table for t in tokens)
        else:
            alphabet = set(_AA) if kind == "protein" else set("ACGUTN")
            rival = any(len(t) == len(L) and t.isupper() and t != L and set(t) <= alphabet for t in tokens | bracketed)
        if rival:
            missing.append((where, letters, kind))
    return missing


def positions_note(text: str, earlier: List[str] = ()) -> str:
    """For a request with a typed sequence and positions: the exact letters, to put in front of the model."""
    seqs = _seqs_for(text, earlier)
    if not seqs or not position_requests(text):
        return ""
    if not readings(text)[0] and all(kind_in(s, text) != "protein" for s in seqs):
        return ""      # "positions 34-36 of the reverse complement": transform_note gives those letters
    if _ENCODED_RE.search(text or "") and any(kind_of(s) != "protein" and {"T", "U"} & set(s) for s in seqs):
        return ""      # "residue 5 of the protein encoded by ATG...": not a position in the typed letters
    zero = zero_based(text)
    lines = []
    typed_here = extract_sequences(text)
    for i, s in enumerate(seqs):
        k = kind_in(s, text)
        label = ("The %s sequence typed %s" % (k, "above" if s in typed_here else "earlier in this conversation")) \
            if len(seqs) == 1 else ("Sequence %d typed above (%s)" % (i + 1, k))
        parts = []
        for a, b, lab in requests_for(s, text):
            r = slice_at(s, a, b)
            asked = ('"%s": ' % lab.strip()) if re.search(r"codon", lab, re.I) else ""
            if "error" in r:
                parts.append(str(r["error"]))
                continue
            if zero:
                where = ("position %d counting from 0 (%d counting from 1) is" % (r["start"] - 1, r["start"])
                         if r["start"] == r["end"] else "positions %d-%d counting from 0 (%d-%d counting from 1) are"
                         % (r["start"] - 1, r["end"] - 1, r["start"], r["end"]))
            else:
                where = ("position %d is" % r["start"] if r["start"] == r["end"]
                         else "positions %d-%d are" % (r["start"], r["end"]))
            parts.append("%s%s %s (%s)%s" % (asked, where, r["letters"], r["context"], "; " + r["note"] if r.get("note") else ""))
        lines.append("%s is %d long. From the %s: %s." % (label, len(s), _end_name(k), "; ".join(parts)))
    rule = ("The user counts from 0: answer in their numbering and give the 1-based numbers too."
            if zero else "Say these count from 1.")
    return ("Computed by Pellaeon, not by you: " + " ".join(lines) + " Use these exact letters. " + rule +
            " Do not count positions yourself. For other positions, motifs or counts, call sequence_positions.")


_TRANSFORM_RE = re.compile(r"\b(reverse[- ]complement(ary)?|complement(ary)?( strand)?|antisense|reversed|"
                           r"reverse(?!\s+(?:primers?|transcri\w*|strands?|directions?|orientations?|engineer\w*|genetics)))\b",
                           re.I)


def _transform(w: str, s: str, parent: str = "", dna: bool = False) -> Tuple[str, str]:
    """(name, letters) of the transform named by `w` applied to `s`."""
    if ("reverse" in w and "complement" in w) or "antisense" in w:
        return "reverse complement (5'->3')", reverse_complement(s, parent, dna)
    if "complement" in w:
        return "complement (3'->5' as written)", complement(s, parent, dna)
    return "reverse (3'->5' read 5'->3')", s.upper()[::-1]


_CLAUSE_SPLIT_RE = re.compile(r"\band\b|\bplus\b|\bas well as\b|\bthen\b|[,;]|\.(?=\s|$)", re.I)
_OWN_OBJECT_RE = re.compile(r"\b(sequence|rna|dna|strand|oligo\w*|whole|full|entire|complete)\b|\b[A-Z][A-Za-z]{0,6}\d+\b")


def transform_scope(text: str) -> str:
    """What a transform named in the request applies to. "whole": the words attach it to the sequence itself and name
    positions only elsewhere ("the reverse complement QT45 RNA and residues 1-33 of QT45 and a triplet of residues
    34-36"), so the positions are used as typed. "all": anything else, where a named range may be what is transformed
    ("the reverse complement of positions 1-33", "take 34-36 and reverse complement it")."""
    text = text or ""
    m = _TRANSFORM_RE.search(text)
    if not m or not position_requests(text):
        return "all"
    start = max([x.end() for x in _CLAUSE_SPLIT_RE.finditer(text, 0, m.start())] or [0])
    nxt = _CLAUSE_SPLIT_RE.search(text, m.end())
    after = text[m.end():nxt.start() if nxt else len(text)]
    if re.search(r"(?<![A-Za-z\d])\d", after) or not (_OWN_OBJECT_RE.search(after) or re.search(r"[A-Za-z]{10,}", re.sub(r"\s", "", after))
                                                      and extract_sequences(after)):
        return "all"
    return "whole"


_TR_WORDS = r"(?:reverse[- ]complement\w*|complement\w*(?:\s+strand)?|antisense(?:\s+strand)?|reversed?)"
_POS_REF = (r"(?:" + _UNIT + r"\s*\d+(?:" + _DASH + r"\d+)?|\b\d+(?:st|nd|rd|th)\s+" + _UNIT + r"|\b(?:first|last)\s+\d+\s+"
            + _UNIT + r")")
# "positions 34-36 of the reverse complement": counted in the transformed sequence
_POS_OF_TR_RE = re.compile(_POS_REF + r"\s+(?:of|in|on|within)\s+(?:the\s+|its\s+|this\s+|that\s+|their\s+)?" + _TR_WORDS + r"\b", re.I)
# "the reverse complement of positions 1-33": a slice of the typed sequence, transformed
_TR_OF_POS_RE = re.compile(r"\b" + _TR_WORDS + r"\s+of\s+(?:the\s+)?(?:" + _UNIT + r"\b|first\b|last\b|\d)", re.I)


def transform_reading(text: str) -> str:
    """Which sequence the positions of a request with a transform are counted in: "transformed" ("positions 34-36 of
    the reverse complement"), "source" ("the reverse complement of positions 1-33") or "both" when the words do not
    say. Positions 34-36 of the reverse complement are other letters than the reverse complement of positions 34-36."""
    if _POS_OF_TR_RE.search(text or ""):
        return "transformed"
    if _TR_OF_POS_RE.search(text or ""):
        return "source"
    p, t = re.search(_POS_REF, text or "", re.I), _TRANSFORM_RE.search(text or "")
    if p and t and p.start() < t.start():
        return "source"      # "take residues 34-36 ... and give me the reverse complement", "... their reverse complement"
    return "both"


def readings(text: str) -> Tuple[bool, bool]:
    """(typed, transformed): whether the positions a request names are read in the typed sequence, in the transform
    it names, or both; what transform_note, positions_note, build_note and the copy check all go by."""
    if not _TRANSFORM_RE.search(text or "") or not position_requests(text):
        return True, False
    r = transform_reading(text)
    if r == "transformed":
        return False, True
    return True, r == "both" and transform_scope(text) != "whole"


def asked_slices(text: str, seqs: List[str]) -> Tuple[List[str], List[str]]:
    """(primary, accepted): the letters at the positions a request names, read as readings() says, first the ones to
    name in a refusal; then every copy that is faithful to them (a slice of the typed sequence may also be
    transformed, unless the request attaches its transform to the whole sequence only)."""
    typed_r, transformed_r = readings(text)
    typed = [str(r["letters"]) for t in seqs for a, b, _ in requests_for(t, text)
             for r in [slice_at(t, a, b)] if "letters" in r] if typed_r else []
    tr = [x for _, x in transformed_slices(text, [t for t in seqs if kind_of(t) != "protein"])] if transformed_r else []
    accepted = slice_variants(typed, transforms=transform_scope(text) != "whole") if typed else []
    return typed + [x for x in tr if x not in typed], accepted + [x for x in tr if x not in accepted]


def transformed_slices(text: str, seqs: List[str]) -> List[Tuple[str, str]]:
    """(label, letters) for the positions asked, counted in the transform the request names of each nucleic sequence."""
    m = _TRANSFORM_RE.search(text or "")
    if not m:
        return []
    out = []
    for s in seqs:
        name, t = _transform(m.group(0).lower(), s, s, says_dna(text))
        for a, b, _ in requests_for(s, text):
            r = slice_at(t, a, b)
            if "letters" in r:
                out.append(("positions %d-%d of the %s as given here (counting from 1)" % (r["start"], r["end"], name.split(" (")[0]),
                            str(r["letters"])))
    return out


def transform_note(text: str, earlier: List[str] = ()) -> str:
    """For a request that names the reverse complement (or complement, or reverse) of a typed nucleic sequence: the
    computed result. Models must not derive one in their heads."""
    m = _TRANSFORM_RE.search(text or "")
    if not m:
        return ""
    nuc = [s for s in _seqs_for(text, earlier) if kind_in(s, text) != "protein"]
    if not nuc:
        return ""
    w = m.group(0).lower()
    parts = [(s, " of the whole sequence", s) for s in nuc]
    typed_r, transformed_r = readings(text)
    whole_only = transform_scope(text) == "whole" and typed_r
    if not whole_only and typed_r:
        parts += [(str(r["letters"]), " of positions %d-%d (counting from 1)" % (r["start"], r["end"]), s) for s in nuc
                  for a, b, _ in requests_for(s, text) for r in [slice_at(s, a, b)] if "letters" in r]
    lines = []
    for s, of, whole in parts:
        name, letters = _transform(w, s, whole, says_dna(text))
        if "complement" in w and "reverse" not in w and "antisense" not in w:
            lines.append("reverse complement%s (5'->3'): %s; plain complement%s (3'->5' as written): %s"
                         % (of, reverse_complement(s, whole, says_dna(text)), of, letters))
        else:
            lines.append("%s%s: %s" % (name.split(" (")[0], of, letters) + " (" + name.split(" (")[1])
    if transformed_r:
        lines += ["%s: %s" % x for x in transformed_slices(text, nuc)]
    both = (" The request does not say whether its positions are counted in the typed sequence or in the transformed "
            "one: both are given. Answer with the one the user's words mean and say which it is."
            if typed_r and transformed_r else "")
    return ("Computed by Pellaeon from the typed %s (%d long): %s. Where the request needs one of these, copy its letters "
            "exactly; never derive them yourself.%s%s" % (kind_of(nuc[0]), len(nuc[0]), "; ".join(lines),
            " The request asks for this of the sequence itself: the positions it names are used as typed, not transformed."
            if whole_only else "", both))


_BUILD_RE = re.compile(r"\b(build|model|make|create|generate|construct|structure|3d|helix|duplex)\b", re.I)
_PREDICT_RE = re.compile(r"\b(predict\w*|fold(ed|ing)?|boltz|openfold|alphafold|af3|esmfold|rosetta\w*|cofold\w*)\b", re.I)


def build_note(text: str) -> str:
    """For a request to build a typed nucleic-acid sequence: the command, with the letters computed for each thing the
    request might mean (the whole sequence, the positions named, a transform named), for the model to pick from.
    Models reached for `rna model`, which needs a path or base pairs, and gave up."""
    if not _BUILD_RE.search(text or "") or _PREDICT_RE.search(text or ""):
        return ""     # a prediction is not an ideal helix: Boltz requests got `build start nucleic` from this note
    nuc = [s for s in extract_sequences(text, 10) if kind_in(s, text) != "protein"]
    nuc = [s for s in nuc if kind_of(s) in ("RNA", "DNA") or _NUCLEIC_WORDS_RE.search(text)]   # AAAAAAAAAA: say nothing
    if not nuc:
        return ""
    s = nuc[0]
    k = kind_of(s)
    odd = sorted({c for c in s if not c.isascii()})
    if odd and set(odd) - set("ΨΨ"):
        return ""          # a modified base build start cannot make: say nothing rather than a wrong command
    mod = ""
    if odd:                # pseudouridine: build start takes A/C/G/U/T; built as U, and the reply says so
        pos = [i + 1 for i, c in enumerate(s) if c in "Ψψ"]
        s = s.replace("Ψ", "U").replace("ψ", "U")
        mod = " Ψ at %s is built as U (build start takes plain bases only); say so in the reply." % ", ".join(map(str, pos))
    # the letters decide the type; only A/C/G/N letters fall back to the words
    t = ("rna" if k == "RNA" else "dna" if k == "DNA" else
         "rna" if re.search(r"\brna\b", text, re.I) and not re.search(r"\bdna\b", text, re.I) else "dna")
    opts = [("the whole typed sequence (%d)" % len(s), s)]
    reqs = requests_for(s, text)
    typed_r, transformed_r = readings(text)
    for a, b, _ in (reqs if typed_r else []):
        r = slice_at(s, a, b)
        if "letters" in r and r["letters"] != s:
            opts.append(("positions %d-%d alone (counting from 1)" % (r["start"], r["end"]), str(r["letters"])))
    n_typed = len(opts)
    if transformed_r:
        opts += transformed_slices(text, [s])
    if reqs and len(opts) == 1:
        return ""        # the positions asked for are not in the sequence: nothing to offer but the wrong thing
    m = _TRANSFORM_RE.search(text)
    if m:
        for label, x in (list(opts)[:1] if transform_scope(text) == "whole" or not typed_r else list(opts)[:n_typed]):
            name, letters = _transform(m.group(0).lower(), x, s, t == "dna")
            opts.append(("the %s of %s" % (name.split(" (")[0], label.replace("the ", "", 1)), letters))
    cmds = ["%s: `build start nucleic %s%d %s type %s`" % (label, t, len(x), x, t) for label, x in opts]
    head = ("To build this %s run exactly: %s." % (t.upper(), cmds[0].split(": ", 1)[1]) if len(cmds) == 1 else
            "To build a typed %s, the command is `build start nucleic <name> <letters> type %s` (the name comes before the "
            "letters). Computed letters: %s. Use the one the user asked for." % (t.upper(), t, "; ".join(cmds)))
    return (head + mod + " It makes an idealised double helix, not a predicted fold; `delete #<model>/B` leaves the single "
            "strand. Say so in the reply. `rna model` needs a path or base pairing. Copy the letters exactly as given.")


def _norm(seq: str) -> str:
    """For comparing copies: T and U are one letter, and a pseudouridine typed as Ψ may be written U."""
    return seq.upper().replace("U", "T").replace("Ψ", "T")


_COMP = str.maketrans("ACGTUNRYKMSWBDHV", "UGCAANYRMKSWVHDB")


def says_dna(text: str) -> bool:
    """The request calls its sequence DNA (and not RNA): letters that do not decide (ACG only) are then DNA."""
    return bool(re.search(r"\bdna\b", text or "", re.I)) and not re.search(r"\brna\b", text or "", re.I)


def _is_dna(seq: str, parent: str = "", dna: bool = False) -> bool:
    k = kind_of(parent or seq)
    return k == "DNA" or (dna and k == "nucleic")


def reverse_complement(seq: str, parent: str = "", dna: bool = False) -> str:
    """5'->3' reverse complement, in the sequence's own alphabet (T for DNA, U otherwise). `parent` is the sequence a
    slice was cut from: a slice of a DNA with no T in it (ACG) is still DNA. `dna`: the request says DNA, which decides
    for letters that do not (no T and no U)."""
    rc = seq.upper()[::-1].translate(_COMP)
    return rc.replace("U", "T") if _is_dna(seq, parent, dna) else rc


def complement(seq: str, parent: str = "", dna: bool = False) -> str:
    c = seq.upper().translate(_COMP)
    return c.replace("U", "T") if _is_dna(seq, parent, dna) else c


def _refs(typed: List[str]) -> List[Tuple[str, str]]:
    """What a faithful sequence can be built from: each typed sequence, and for a nucleic one its reverse complement,
    complement and reverse (asked for as such; each judged like a typed one)."""
    out: List[Tuple[str, str]] = []
    for t in typed:
        out.append(("the sequence the user typed", t))
        if kind_of(t) != "protein":
            out += [("the reverse complement of the typed sequence", reverse_complement(t)),
                    ("the complement of the typed sequence", complement(t)),
                    ("the reverse of the typed sequence", t.upper()[::-1])]
    return out


def copy_problem(seq: str, typed: List[str], slices: List[str] = (), partial_ok: bool = False) -> Optional[str]:
    found = check_copy(seq, typed, slices, partial_ok)
    return found[0] if found else None


def check_copy(seq: str, typed: List[str], slices: List[str] = (), partial_ok: bool = False) -> Optional[Tuple[str, str]]:
    """Why `seq` (in a command) is not a faithful copy of a sequence the user typed, or None.

    Faithful: identical to a typed sequence or its reverse complement, complement or reverse (T and U are
    interchangeable), one of the requested slices, or, when partial_ok (the user asked for positions or a fragment),
    an exact contiguous part of one. Only a sequence that resembles one of those (8 letters in a row in common, or
    mostly the same letters) is judged, so an unrelated sequence passes; a short one (under 12) is judged only against
    the slices the user asked for."""
    s = _norm(seq)
    if not typed or not s:
        return None
    refs = [(label, r, _norm(r)) for label, r in _refs(typed)]
    if any(s == n for _, _, n in refs) or (slices and s in _norm_list(slices)):
        return None
    inside = [(label, r, n) for label, r, n in refs if s in n]
    if inside:
        if slices and (len(s) < 12 or not partial_ok):
            return ("%s is not the requested positions: they are %s (counting from 1)." % (seq, " / ".join(slices)), slices[0])
        if len(s) >= 12 and not partial_ok:
            label, r, n = inside[0]
            a = n.find(s) + 1
            return ("This sequence is only positions %d-%d of %s (%d long); use the whole sequence exactly."
                    % (a, a + len(s) - 1, label, len(r)), r)
        return None
    if len(s) < 12:
        if slices:
            return ("%s does not occur at the requested positions; they are %s (counting from 1)." % (seq, " / ".join(slices)), slices[0])
        return None
    # resembles: 8 letters in a row in common, or mostly the same letters (a copy with scattered errors)
    like = [(label, r, n) for label, r, n in refs
            if any(s[i:i + 8] in n for i in range(0, len(s) - 7)) or SequenceMatcher(None, s, n, autojunk=False).ratio() >= 0.7]
    if not like:
        return None
    if len(like) > 1:
        # several typed sequences are related (a newer version of an older one): judge against the closest, the
        # later typed on a tie; the first that resembled could be the older one, with many more differences
        # (closeness: the share of 8-letter stretches in common, linear in length where SequenceMatcher is not)
        mine = {s[i:i + 8] for i in range(len(s) - 7)}

        def shared(n: str) -> float:
            theirs = {n[i:i + 8] for i in range(len(n) - 7)}
            return len(mine & theirs) / max(len(mine), len(theirs), 1)
        # on a tie the sequence as typed before its transforms (a self-complementary DNA is its own reverse complement)
        like = [max(reversed(like), key=lambda x: (shared(x[2]), x[0] == "the sequence the user typed"))]
    label, r, n = like[0]
    if len(s) == len(n):
        diffs = [i + 1 for i in range(len(s)) if s[i] != n[i]]
        shown = ", ".join("%d (%s, should be %s)" % (p, seq[p - 1], r[p - 1]) for p in diffs[:8])
        return ("This sequence differs from %s at %d position%s: %s%s." %
                (label, len(diffs), "" if len(diffs) == 1 else "s", shown, " ..." if len(diffs) > 8 else ""), r)
    first = next((i + 1 for i in range(min(len(s), len(n))) if s[i] != n[i]), min(len(s), len(n)) + 1)
    return ("This sequence is %d long but %s is %d long; they first differ at position %d."
            % (len(seq), label, len(r), first), r)


def slice_variants(slices: List[str], transforms: bool = True) -> List[str]:
    """Each requested slice and, for nucleic letters, its reverse complement, complement and reverse (not when the
    request attaches its transform to the whole sequence only: see transform_scope)."""
    out: List[str] = []
    for x in slices:
        out.append(x)
        if transforms and kind_of(x) != "protein":
            out += [reverse_complement(x), complement(x), x.upper()[::-1]]
            out += [v.replace("U", "T") for v in (reverse_complement(x), complement(x))]   # a slice of a DNA with no T in it
    return list(dict.fromkeys(out))


def _norm_list(xs) -> List[str]:
    return [_norm(x) for x in xs]
