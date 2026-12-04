"""Classify ChimeraX commands as safe to auto-run or needing confirmation.

The gate is deliberately simple and conservative: anything that closes or
deletes data, writes files, runs arbitrary code, changes the install, or
loops forever asks first. Everything else (display, color, select, measure,
open from databases, view changes) runs immediately in "auto" mode.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List

AUTONOMY_ASK = "ask"          # confirm every batch
AUTONOMY_AUTO = "auto"        # confirm only risky commands (default)
AUTONOMY_ALL = "all"          # never confirm (this session only)
AUTONOMY_MODES = (AUTONOMY_ASK, AUTONOMY_AUTO, AUTONOMY_ALL)

# first word (after stripping a leading "~") -> reason
_CONFIRM_FIRST_WORD = {
    "close": "closes models or the whole session",
    "delete": "deletes atoms, bonds or residues",
    "save": "writes a file to disk",
    "exit": "quits ChimeraX",
    "quit": "quits ChimeraX",
    "runscript": "runs a script file",
    "pip": "changes installed Python packages",
    "toolshed": "installs or removes ChimeraX bundles",
    "devel": "builds or installs bundles",
    "remotecontrol": "opens a network control port",
    "mcp": "opens a network control port",
    "perframe": "starts a per-frame loop",
    "alias": "redefines commands",
    "cd": "changes the working directory",
    "rename": "renames models or chains",
    "changechains": "changes chain identifiers",
    "renumber": "renumbers residues",
    "combine": "creates a combined copy of models",
    "split": "splits models",
    "build": "modifies atoms",
    "swapaa": "mutates residues",
    "swapna": "mutates nucleotides",
    "addh": "adds hydrogens (modifies the model)",
    "addcharge": "modifies the model",
    "dockprep": "modifies the model",
    "movie": "records or writes movie files",
    "snapshot": "writes an image file",
    "meeting": "opens a network connection to other computers",
    "system": "runs a system command",
    "copy": "writes an image or file",
    "write": "writes a structure file",
    "export": "writes a scene file",
}
_CONFIRM_SUBCOMMANDS = {("log", "save"): "writes a file to disk",
                        # a prediction request must not silently download ~10 GB of software and weights
                        ("openfold", "install"): "installs OpenFold (downloads about 10 GB)",
                        ("boltz", "install"): "installs Boltz (downloads about 15 GB)"}
_ALWAYS_ASK = {_CONFIRM_SUBCOMMANDS[("openfold", "install")], _CONFIRM_SUBCOMMANDS[("boltz", "install")]}
_MIN_SUB = {"savelog": 2}
_MIN_FIRST = {"log": 3}     # `l`, `lo` are linux, lookingglass
_OTHER_COMMANDS = {"openfold": ("open",)}   # whole words that are another command: `open i` opens a file "i"   # shortest subcommand prefix ChimeraX resolves to the risky one, where not 1
_SAFE_URL_SUFFIXES = (".pdb", ".cif", ".mmcif", ".ent", ".mol2", ".sdf", ".mol", ".xyz", ".mrc", ".map", ".ccp4",
                      ".mtz", ".fasta", ".fa", ".aln", ".msf", ".pir", ".sto", ".gz", ".png", ".jpg", ".html", ".htm", ".pae")

# "open" of a database identifier is safe; opening local files is not.
_DB_PREFIXES = ("pdb:", "alphafold:", "esmfold:", "emdb:", "uniprot:", "modelcif:",
                "cellpack:", "pubchem:", "ccd:", "eds:", "edsdiff:", "emdbfit:", "alphafolddb:")
_URL_RE = re.compile(r"^https?://", re.I)
_PDB_ID_RE = re.compile(r"^[0-9][A-Za-z0-9]{3}$")
_EMDB_RE = re.compile(r"^emd[-_]?\d+$", re.I)


@dataclass
class Classification:
    command: str
    confirm: bool
    reason: str = ""


def first_word(cmd: str) -> str:
    """The command word, lower-cased; '' for a line that starts with a spec or a number. A leading digit is
    part of the word only when a letter follows it (`2dlabels`), so `#1` and `123` stay ''."""
    cmd = cmd.strip()
    if cmd.startswith("~"):
        cmd = cmd[1:]
    m = re.match(r"(?:[A-Za-z]|[0-9](?=[A-Za-z]))[A-Za-z0-9_]*", cmd)
    return m.group(0).lower() if m else ""


# Commands that change nothing in the session: they report, measure or print. A request made only of these
# needs no restore point for undo. `measure` creates models or sets attributes except for these subcommands:
# by default `rotation` and `contactarea` make a model, `symmetry` sets the map's symmetries, `sasa` and
# `mapvalues` set an atom attribute.
_READS_ONLY_WORDS = {"info", "log", "help", "usage", "echo", "version", "wait", "toolshed", "getcrd"}
_READS_ONLY_MEASURE = {"buriedarea", "length", "volume", "area", "correlation", "mapstats", "weight"}


def reads_only(cmd: str) -> bool:
    """True when the command only reports or measures, so running it changes nothing to undo."""
    word = first_word(cmd)
    if word in _READS_ONLY_WORDS:
        return True
    toks = cmd.strip().split()
    return word == "measure" and len(toks) > 1 and toks[1].lower() in _READS_ONLY_MEASURE


def _open_targets(cmd: str) -> List[str]:
    rest = cmd.strip().split(None, 1)
    if len(rest) < 2:
        return []
    args = rest[1]
    # stop at first keyword-like token (e.g. "format", "fromDatabase")
    toks = []
    for tok in args.split():
        if re.match(r"^[a-z][A-Za-z]+$", tok) and tok.lower() in (
                "format", "fromdatabase", "ignorecache", "name", "maxmodels", "coordsets",
                "autostyle", "structurefactors", "combine", "atomic"):
            break
        toks.append(tok.strip(",;"))
    return toks


def _is_database_open(target: str) -> bool:
    t = target.strip().strip('"').strip("'")
    if _URL_RE.match(t):
        # ChimeraX runs remote .py/.cxc files (also compressed); only plain data files are safe
        path = t.split("?")[0].split("#")[0].lower()
        for comp in (".gz", ".bz2", ".xz", ".zip"):
            if path.endswith(comp):
                path = path[:-len(comp)]
        return path.endswith(_SAFE_URL_SUFFIXES)
    low = t.lower()
    if any(low.startswith(p) for p in _DB_PREFIXES):
        return True
    if _PDB_ID_RE.match(t) or _EMDB_RE.match(t):
        return True
    return False


def _expand_abbreviation(word: str) -> str:
    """ChimeraX accepts unique prefixes (clo -> close); map risky prefixes to the full word."""
    if word in _CONFIRM_FIRST_WORD or len(word) < 2:
        return word
    matches = [w for w in _CONFIRM_FIRST_WORD if w.startswith(word)]
    return matches[0] if matches else word


_WRITE_OPTION_RE = re.compile(r"\b(saveFile|savefile|logFile|outFile|file)\s+\S", re.I)


def _unquote_head(cmd: str) -> str:
    """ChimeraX strips quotes from command words: `log "save" x`, `"openfold" install` are `log save x` and
    `openfold install`. Unquote the first two words so they are matched like any others."""
    import shlex
    stripped = cmd.strip()
    lead = "~" if stripped.startswith("~") else ""
    parts = stripped[len(lead):].split(None, 2)
    if not parts or not any(q in " ".join(parts[:2]) for q in "\"'"):
        return cmd
    try:
        head = [(shlex.split(w) or [""])[0] for w in parts[:2]]
    except ValueError:
        return cmd
    return lead + " ".join(head + parts[2:])


def classify(cmd: str) -> Classification:
    original = cmd
    head = _unquote_head(cmd)      # for matching the command words only; arguments are read as written
    word = _expand_abbreviation(first_word(head))
    if not word:
        return Classification(original, False)
    if word in ("hbonds", "clashes", "contacts", "distance", "interfaces", "measure", "crosslinks") and _WRITE_OPTION_RE.search(cmd):
        return Classification(original, True, "writes a results file")
    if word in _CONFIRM_FIRST_WORD:
        return Classification(original, True, _CONFIRM_FIRST_WORD[word])
    toks = head.strip().lstrip("~").split()
    if len(toks) >= 2:
        # ChimeraX takes unique prefixes of both words (`log sav`, `openf i`, `bol ins`); match any prefix, so a
        # form ChimeraX would reject at worst asks once more
        first, sub = toks[0].lower(), toks[1].lower()
        for (w1, w2), why in _CONFIRM_SUBCOMMANDS.items():
            # `log s` is `log show` in ChimeraX; `openf i` is `openfold install` (checked in 1.12)
            if (word == w1 or w1.startswith(first)) and w2.startswith(sub) and len(sub) >= _MIN_SUB.get(w2 + w1, 1) \
                    and len(first) >= _MIN_FIRST.get(w1, 1) and first not in _OTHER_COMMANDS.get(w1, ()):
                return Classification(original, True, why)
    if word == "open":
        for target in _open_targets(cmd):
            low = target.lower()
            for comp in (".gz", ".bz2", ".xz"):
                if low.endswith(comp):
                    low = low[:-len(comp)]
            if low.endswith((".py", ".pyc", ".cxc", ".cxs")):
                return Classification(original, True, "runs a script or replaces the session: %s" % target)
            if not _is_database_open(target):
                return Classification(original, True, "opens a local file: %s" % target)
        return Classification(original, False)
    return Classification(original, False)


def needs_confirmation(commands: List[str], mode: str) -> List[Classification]:
    """Return the classifications that require the user's OK under ``mode``."""
    cls = [classify(c) for c in commands]
    if mode == AUTONOMY_ALL:
        # "never ask" still asks before a multi-gigabyte download
        return [c for c in cls if c.confirm and c.reason in _ALWAYS_ASK]
    if mode == AUTONOMY_ASK:
        return cls
    return [c for c in cls if c.confirm]


def split_on_semicolons(cmd: str) -> List[str]:
    """Split one line at the ';' that separate commands, as ChimeraX does: a quote opens a string only at the
    start of a word (`text "A; B"` stays whole, `text it's; color red` splits), and `alias` / `perframe`
    own the rest of their line."""
    if first_word(cmd) in ("alias", "perframe"):
        return [cmd.strip()] if cmd.strip() else []
    parts, buf, quote, prev = [], [], "", " "
    for ch in cmd:
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'" and (prev.isspace() or prev in "=;"):
            quote = ch
        elif ch == ";":
            parts.append("".join(buf))
            buf, prev = [], " "
            continue
        buf.append(ch)
        prev = ch
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def split_commands(text: str) -> List[str]:
    """Split a ';'-joined command string into individual commands (quotes respected; comments dropped)."""
    return [p for p in split_on_semicolons(text or "") if not p.startswith("#")]
