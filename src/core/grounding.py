"""Values in a reply that no source supports. Pure functions, no ChimeraX.

unsourced(reply, user_text, sources) -> list of {"value", "kind"}: numbers, amino-acid names and sequence strings the reply
states that are in neither the user's words nor the sources (the context the model was given and this turn's tool
results). A number counts as sourced when a source number rounds to it at the reply's precision. Not checked: numbers
inside atom specs and ranges the user or a tool also gave, list markers, and anything in the user's own text."""
import re

_NUM = r'(?<![\w.#:/@-])-?\d+(?:\.\d+)?(?![\w]|\.\d)'
_AA = {'ALA': 'alanine', 'ARG': 'arginine', 'ASN': 'asparagine', 'ASP': 'aspart(?:ate|ic)', 'CYS': 'cysteine', 'GLN': 'glutamine',
       'GLU': 'glutam(?:ate|ic)', 'GLY': 'glycine', 'HIS': 'histidine', 'ILE': 'isoleucine', 'LEU': 'leucine', 'LYS': 'lysine',
       'MET': 'methionine', 'PHE': 'phenylalanine', 'PRO': 'proline', 'SER': 'serine', 'THR': 'threonine',
       'TRP': 'tryptophan', 'TYR': 'tyrosine', 'VAL': 'valine'}
_ONE = dict(zip('ARNDCQEGHILKMFPSTWYV', _AA))
_SPEC = re.compile(r'[#/:@][\w#/:@,.\-]*')                       # atom specs: their digits are identifiers
_MARK = re.compile(r'(?m)^\s*\d+[.)]\s')                           # list markers
_ORD = re.compile(r'\b\d+(?:st|nd|rd|th)\b')


def _clean(t):
    t = re.sub(r'(?<=\d),(?=\d{3}\b)', '', t or '')
    return t.replace('−', '-')


def _numbers(t):
    return [(m.group(0), float(m.group(0))) for m in re.finditer(_NUM, t)]


def _all_numbers(t):
    """every number in a source, including those inside specs and words (lenient on the source side)"""
    return {float(x) for x in re.findall(r'\d+(?:\.\d+)?', _clean(t))}


def _aa_in(t):
    got = set()
    for k, full in _AA.items():
        if re.search(r'\b%s\b' % k, t, re.I) or re.search(r'\b%s' % full, t, re.I):
            got.add(k)
    return got


def unsourced(reply, user_text, sources):
    src = _clean('\n'.join(s for s in sources if s))
    user = _clean(user_text)
    have = _all_numbers(src) | _all_numbers(user)
    body = _ORD.sub(' ', _MARK.sub(' ', _SPEC.sub(' ', _clean(reply))))
    out, seen = [], set()
    for text, v in _numbers(body):
        if text in seen:
            continue
        seen.add(text)
        dec = len(text.split('.')[1]) if '.' in text else 0
        if any(abs(round(h, dec) - v) < 1e-9 for h in have):
            continue
        out.append({'value': text, 'kind': 'number'})
    known = _aa_in(src) | _aa_in(user)
    # one-letter codes a tool returned ("letters": "AGKQ") name their amino acids too
    for run in re.findall(r'"(?:letters|sequence)":\s*"([A-Za-z]+)"', src):
        known |= {_ONE[ch] for ch in run.upper() if ch in _ONE}
    letters = set(re.findall(r'\b[A-Z]{3}\b', src))
    for k in sorted(_aa_in(reply or '') - known):
        out.append({'value': k, 'kind': 'residue'})
    for s in dict.fromkeys(re.findall(r'\b[ACDEFGHIKLMNPQRSTVWYU]{4,}\b', reply or '')):
        if s in ('RMSD', 'SASA', 'NOTE', 'HEME', 'CHAIN') or s in letters:
            continue
        if s in re.sub(r'[\s\d]', '', src):
            continue
        # the user's own word repeated back (a motif they named) is sourced; a piece of a longer typed sequence is
        # not: "positions 34-36 are GAA" quotes letters that are in the sequence, at another place
        if re.search(r'(?<![A-Za-z])%s(?![A-Za-z])' % s, user, re.I):
            continue
        out.append({'value': s, 'kind': 'sequence'})
    return out


# ---- an extreme over a set, answered from a few picked pairs -------------------------------------------------------
_EXTREME_RE = re.compile(r"\b(largest|biggest|greatest|longest|maxim\w*|farthest|furthest|most distant|smallest|"
                         r"shortest|minim\w*|closest|nearest)\b", re.I)
_OVER_SET_RE = re.compile(r"\b(any two|any pair|any 2|all pairs|every pair|each pair|all possible pairs|pairwise|"
                          r"between any|among all|across all|over all)\b", re.I)
_PAIR_ONLY_RE = re.compile(r"^\s*~?dist(a(n(c(e)?)?)?)?\b", re.I)       # `distance a b`: one pair the model picked
_ADMITS_RE = re.compile(r"(\bnot\b|n[\u2019']t\b|\bcannot\b|\bunable\b|\bonly\b|\bno tool\b).{0,160}"
                        r"(comput|determin|calculat|measur|check|compar|confirm|guarantee|all pairs|every pair|any two)",
                        re.I | re.S)


def asks_extreme_over_set(text: str) -> bool:
    """'the largest distance between any two CA atoms', 'the closest pair among all lysines': the answer is a maximum
    or minimum over every pair of a set, which only a tool that compares them all (or a script) can give."""
    t = text or ""
    return bool(_EXTREME_RE.search(t) and _OVER_SET_RE.search(t))


_MAX_FIELDS = (("largest_distance_A", "distance_A"), ("largest_distance_with_waters_and_ligands_A", "distance_A"),
               ("attribute", "max"), ("attribute_protein_or_nucleic_only", "max"))
_MIN_FIELDS = (("smallest_distance_between_residues_A", "distance_A"), ("closest_approach", "distance_A"),
               ("attribute", "min"), ("attribute_protein_or_nucleic_only", "min"))
_MEAN_FIELDS = (("attribute", "mean"), ("attribute_protein_or_nucleic_only", "mean"))
_MAX_WORDS = re.compile(r"\b(largest|biggest|greatest|longest|maxim\w*|farthest|furthest|most distant)\b", re.I)
_MIN_WORDS = re.compile(r"\b(smallest|shortest|minim\w*|closest|nearest)\b", re.I)


def count_extremes(result, fields=_MAX_FIELDS + _MIN_FIELDS + _MEAN_FIELDS) -> list:
    """The measured values of a count_atoms result that are a value over the whole set: the numbers themselves, not
    the atom counts, residue numbers or messages that sit beside them (a 'too many atoms (24560)' is not a distance)."""
    out = []
    for block, key in fields:
        b = result.get(block) if isinstance(result, dict) else None
        v = b.get(key) if isinstance(b, dict) else None
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out.append(float(v))
    return out


def _kind_values(tool_results, user_text: str) -> set:
    """The computed values of the kind the question asks for (its maxima for 'largest', its minima for 'closest')."""
    big, small = bool(_MAX_WORDS.search(user_text or "")), bool(_MIN_WORDS.search(user_text or ""))
    fields = _MAX_FIELDS if big and not small else _MIN_FIELDS if small and not big else _MAX_FIELDS + _MIN_FIELDS
    import json
    out = set()
    for name, content, is_error in tool_results:
        if name == "count_atoms" and not is_error:
            try:
                out |= set(count_extremes(json.loads(content), fields))
            except Exception:  # noqa: BLE001
                pass
    return out


def aggregate_sources(tool_results, whole: bool = False) -> list:
    """Of this turn's tool results [(name, content, is_error)], the text that can support a value over a whole set:
    every tool but run_commands, and of run_commands the output of every command except `distance` between atoms the
    model named (one pair is not a maximum). Of count_atoms only its fields that are a value over the set (a radius of
    gyration or a count is not a largest distance)."""
    import json
    out = []
    for name, content, is_error in tool_results:
        if is_error:
            continue
        if name == "count_atoms" and not whole:
            try:
                d = json.loads(content)
                out.append(json.dumps(count_extremes(d)))
            except Exception:  # noqa: BLE001
                pass
            continue
        if name != "run_commands":
            out.append(str(content))
            continue
        try:
            for r in json.loads(content).get("results", []):
                if r.get("ok") and not _PAIR_ONLY_RE.match(str(r.get("command") or "")):
                    out.append(json.dumps([r.get("info"), r.get("warnings")], ensure_ascii=False))
        except Exception:  # noqa: BLE001
            pass
    return out


def unsupported_extremes(reply: str, user_text: str, tool_results, other_sources=()) -> list:
    """The decimal values a reply to an extreme-over-a-set question states that no aggregate source holds: values
    from pairs the model picked, or from nowhere. [] when the question is not of that kind, when the reply states no
    such value (it says it cannot tell), or when every value it states is in an aggregate source."""
    if not asks_extreme_over_set(user_text):
        return []
    have = set()
    for s in aggregate_sources(tool_results):
        have |= _all_numbers(s)
    have |= _all_numbers(_clean(user_text))
    for s in other_sources:          # the context Pellaeon gave, what the user said before
        have |= _all_numbers(_clean(str(s)))
    body = _ORD.sub(' ', _MARK.sub(' ', _SPEC.sub(' ', _clean(reply))))

    def held(text, v, pool):
        dec = len(text.split('.')[1])
        return any(abs(round(h, dec) - abs(v)) < 1e-9 or abs(round(h, dec) - v) < 1e-9 for h in pool)

    stated = []
    for text, v in _numbers(body):
        if '.' in text and text not in [t for t, _v in stated]:
            stated.append((text, v))          # whole numbers are residue numbers and counts here
    out = [t for t, v in stated if not held(t, v, have)]
    if out and len(out) < len(stated):
        # the reply does give a value computed over the set: a radius of gyration or a percentage quoted beside it
        # from the same result is not a second claim about the extreme
        extra = set()
        for s in aggregate_sources(tool_results, whole=True):
            extra |= _all_numbers(s)
        # only when the reply quotes a computed value of the kind asked for: a closest pair beside a radius of
        # gyration does not make the radius "the largest distance"
        if any(held(t, v, _kind_values(tool_results, user_text)) for t, v in stated):
            out = [t for t in out if not held(t, dict(stated)[t], extra)]
    return out


def admits_limit(reply: str) -> bool:
    return bool(_ADMITS_RE.search(reply or ""))
