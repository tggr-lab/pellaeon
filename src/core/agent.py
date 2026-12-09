"""The agent loop: user text -> model -> tool calls -> executor -> ... -> reply.

Runs in a worker thread. Everything that must happen on ChimeraX's main
thread is behind the ``Executor`` and the UI callbacks; the agent itself
never imports ChimeraX.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Tuple, Any, Callable, Dict, List, Optional

from . import prompt as prompt_mod
from .fixups import suggest, rewrite as rewrite_command
from .safety import AUTONOMY_AUTO, AUTONOMY_ALL, Classification, first_word, needs_confirmation, reads_only, split_commands
from .schema import (ImagePart, Message, TextPart, ToolCall, ToolResult, Usage, estimate_tokens, new_id)
from .recovery import split_joined, _looks_like_prose
from .tools import shortlist, tool_specs
from .beacons import mentions_structures
from . import effects
from . import toolargs
from . import seqtools
from .annotate import CLINVAR_KINDS
from .resid import ALIGN_IDENTITY_CHOSEN, ResId
from .http import Cancelled
from .providers.base import Provider, ProviderError

MAX_TOOL_ROUNDS = 12
MAX_CONSECUTIVE_ERRORS = 3
# commands a model may run for one request: ordinary requests use far fewer, and a model caught in a loop can
# run hundreds. At the cap the turn stops and says so.
MAX_COMMANDS_PER_TURN = 100
MAX_OFFERS = 8   # commands offered with Apply from one answer: a how-to block of four steps was cut to three
CAP_REPLY = ("I stopped after running %d commands for this request, which is more than any request should need. "
             "Tell me how you'd like to continue." % MAX_COMMANDS_PER_TURN)
COMPACT_AFTER_MESSAGES = 80
COMPACT_AFTER_TOKENS = 60000


class TurnCancelled(Exception):
    pass


def _quoted(path: str) -> str:
    """A file path as a command argument: quoted when it has a space."""
    return ('"%s"' % path) if " " in path else path


def _opened_model(run: Dict[str, Any]) -> str:
    """The top-level model an `open` batch made ('#3'), from its results; '' when none was."""
    for r in run.get("results") or []:
        for nm in r.get("new_models") or []:
            mid = str(nm).split()[0] if str(nm).strip() else ""
            if mid.startswith("#") and "." not in mid:
                return mid
    return ""


_UNSET = object()      # "use the default callback" (None is a meaningful value: stream silently)


@dataclass
class AgentConfig:
    autonomy: str = AUTONOMY_AUTO
    allow_python: bool = False
    vision: bool = False
    docs_per_turn: int = 6
    max_tool_rounds: int = MAX_TOOL_ROUNDS
    compact_after_messages: int = COMPACT_AFTER_MESSAGES
    compact_after_tokens: int = COMPACT_AFTER_TOKENS
    nudge_on_no_action: bool = True   # re-prompt when an action request got words but no tool call
    edition: str = "chimerax"          # "chimerax" or "chimera" (classic)
    readable_labels: bool = True       # add fixed size / white background / on-top to plain label commands
    compact_prompt: bool = False       # short prompt for providers that meter input tokens per minute
    initiative: str = "minimal"        # "minimal": exactly what was asked; "initiative": small extras allowed
    guards: bool = True                # deterministic guards (PELLAEON_GUARDS=off turns them off)
    shortlist_tools: bool = False      # offer specialised tools only when the request calls for them (tools.shortlist)
    learn_fixes: bool = True           # remember refused -> accepted command pairs across sessions (core.learned)
    learned_by_family: bool = False    # offer learned fixes for every command family in the docs, not only on a matching refusal
    # the static prompt variant (prompt.prompt_variant): "a" the long prompt of 0.2.13, "b" the merged identity, "c" b without the
    # command directory, "d" c with the short tool descriptions, "e" and "e2" (default) the gotchas in the docs index; the default reads PELLAEON_PROMPT
    prompt_variant: str = field(default_factory=prompt_mod.prompt_variant)


NUDGE = ("(system) You did not call any tool, so NOTHING changed in ChimeraX. If the user asked you to change "
         "something, do it now with run_commands and only then describe the result. Do not claim it was already done. "
         "If it was just a question or a remark, answer it briefly.")

NUDGE_AFTER_ERROR = ("(system) The last command failed and you stopped without running a corrected one, so the user's "
                     "request is NOT done. Run the corrected commands now with run_commands (use the suggestion/usage in "
                     "the error result). Do not describe commands in text without running them. Only if ChimeraX truly "
                     "cannot do it, say so in one sentence.")

NUDGE_AFTER_ERROR_QUESTION = ("(system) Your last tool call failed and you stopped, so the user's question is NOT answered. "
                              "The error result says what was wrong (and may list the real atom names or a suggestion): "
                              "call the tool again now with the corrected arguments, then answer from its result. Do not ask "
                              "the user to confirm a correction you can make yourself. Only if it truly cannot be computed, "
                              "say so in one sentence.")

NUDGE_ONLY = ("(system) The user said ONLY, but nothing was hidden. Hide everything else first, then show the part: "
              "e.g. run_commands([\"hide #1 target acs\", \"cartoon #1/B\", \"show #1/B atoms\"]) for 'only chain B', "
              "or [\"cartoon #1\", \"hide #1 atoms\"] for 'only the cartoon'. Do it now.")
NUDGE_ONLY_CHIMERA = ("(system) The user said ONLY, but nothing was hidden. In classic Chimera hide everything first, then show "
                      "the part: run_commands([\"~display #0\", \"~ribbon #0\", \"ribbon :.B\", \"display :.B\"]) for 'only chain B' "
                      "(chain goes after the residue with a dot), or [\"~display #0\", \"ribbon #0\"] for 'only the ribbon'. Do it now.")
_ONLY_RE = re.compile(r"\bonly\b|\bjust (the |chain )", re.I)
_HIDE_RE_CHIMERA = re.compile(r"^\s*(~|show\b|close|delete)", re.I)   # classic Chimera's `show` = display ONLY these
_HIDE_RE = re.compile(r"^\s*(hide|~|cartoon hide|surface hide|close|delete|undisplay)", re.I)

NUDGE_AA = ("(system) The user asked to color by amino-acid/residue TYPE. ChimeraX has no built-in scheme for that "
            "(byelement/bychain are wrong). Run: color #1:ala,val,ile,leu,met,phe,trp,pro,gly white ; "
            "color #1:ser,thr,asn,gln,cys,tyr green ; color #1:lys,arg,his blue ; color #1:asp,glu red")
# "hydrophobic" alone used to count: "color its surface by hydrophobicity" then got the residue-class
# recolor on top of a correct `mlp`, which wiped the lipophilicity gradient. Only a class contrast counts now.
_AA_TYPE_RE = re.compile(r"\b(by|per)\s+(the\s+)?(type\s+of\s+)?(aa|amino\s*acids?|residues?)(\s+type)?\b|\bresidue[- ]type\b|"
                         r"\bhydrophobic\s+(residues?\s+)?(and|,|vs\.?|versus|or|from)\s+(the\s+)?(polar|hydrophilic|charged)", re.I)
_MLP_RAN_RE = re.compile(r"^\s*(mlp|color\s+byattr\w*\s+(r:)?mlp|coulombic)\b", re.I)
_AA_CLASS_RE = re.compile(r":(ala|asp|lys|ser|glu|arg|leu|val)\b|byattr", re.I)
_ANNOUNCE_RE = re.compile(r"\b(i'?ll|i will|let me|i am going to|i'm going to|going to)\b", re.I)

NUDGE_SAVE_CLAIM = ("(system) Your reply says the file was saved, but no save command ran, so NOTHING was saved. If the user "
                    "asked for a file, run the save now (e.g. save ~/Desktop/image.png supersample 3; the interface asks them "
                    "to confirm). Otherwise correct your reply.")
_SAVE_DENIED_RE = re.compile(r"\b(not|nothing|never|no file|wasn't|isn't|hasn't|cannot|can't|couldn't)\b(\s+\w+){0,2}\s+(saved|exported)", re.I)
_SAVE_CLAIM_RE = re.compile(r"\b(saved|exported|written to|wrote (it|the))\b", re.I)
NUDGE_SEQID = ("(system) The user asked about sequence identity/similarity. Do NOT type `sequence identity` or `sequence "
               "align` as commands: CALL THE TOOL named sequence_identity (models: e.g. '#1-4'). It returns the table.")
NUDGE_CLOSEWIN = ("(system) The user wants the sequence/alignment windows closed. ChimeraX has no command for it: CALL THE "
                  "TOOL named close_windows (which='opened' for the windows your commands opened; 'sequence' for all of them).")
_CLOSE_WIN_RE = re.compile(r"\b(close|get rid of|remove|dismiss)\b.*\b(sequence|alignment|seq)\w*\s*(windows?|viewers?|panels?|tabs?)\b", re.I)
_PAE_ASK_RE = re.compile(r"\bpae\b|predicted (aligned error|domains?)|rigid(-| )?(body )?domains?", re.I)
NUDGE_UNDO = ("(system) The user wants the WHOLE last request undone (not just one command). CALL THE TOOL named "
             "undo_last_request (no arguments); do not try to reconstruct the earlier state by hand with commands.")
# Deliberately narrow: plain "undo that"/"undo it" after a single reversible change (e.g. a color) is still the
# ChimeraX `undo` command, which handles it. This tool and nudge are for undoing the REQUEST as a whole: several
# commands, an open, a close, or anything plain `undo` cannot reach.
_UNDO_RE = re.compile(r"\bundo (the |my )?(last|previous|whole|entire) request\b|\bundo (all|everything)\b|"
                      r"\brevert (the |my )?(last|previous|whole|entire) request\b|"
                      r"\b(go|put (it|that|everything|things|this)) back to (how it was |the way it was )?before\b|"
                      r"\bput (it|that|everything|things) back\b(?!\s+(to|in|on|into)\b)|"
                      r"\bundo everything (you|i) (just )?(did|asked|changed)\b|"
                      r"\bwhole (thing|request) was wrong\b", re.I)
NUDGE_ANNOTATE = ("(system) The user asked for variants/annotations. Do NOT type 'annotate' as a command: CALL THE TOOL named "
                  "annotate with arguments model (e.g. \"#1\"), accession (the UniProt accession, or a gene symbol for kind "
                  "\"clinvar\") and kind (\"clinvar\" for ClinVar disease variants, \"disease\"/\"variant\" for UniProt variants, "
                  "\"domain\", \"transmembrane\", \"binding\"...). Call it now.")
_NAMED_GROUP_RE = re.compile(r"\b(haems?|hemes?|heme\s+groups?|atp|adp|amp|gtp|gdp|nadh?|nadph?|fadh?|fmn|nag|man|bma|retinal|chlorophyll|cofactors?|"
                             r"ligands?|glycans?|sugars?|waters?|ions?|zinc|magnesium|calcium|sodium)\b", re.I)
_NAMED_SPEC_RE = re.compile(r":[A-Za-z][A-Za-z0-9]{1,3}\b|\b(ligand|solvent|ions|water)\b|&", re.I)
_NUMERIC_SPEC_RE = re.compile(r":\d+")
NUDGE_NAMED = ("(system) The user referred to a named ligand/cofactor/group (heme, ATP, NAG, water, ions ...), but you used "
               "residue NUMBERS, which are guesses and matched nothing. Use the residue NAME spec (heme = :HEM, ATP = :ATP, "
               "water = :HOH) or a built-in selector (`ligand`, `solvent`, `ions`), e.g. `show :HEM atoms; style :HEM sphere; "
               "color :HEM red`. Run the corrected commands now.")
_COLORS = r"colou?r(ed)?|red|blue|green|yellow|orange|white|gray|grey|magenta|cyan|pink|purple"
_WHY_RE = re.compile(r"\bwhy\b.*\b(%s|label(ed|s)?|this look|that look|look like)\b"
                     r"|\b(where|what|which)\s+(did|does|made|gave|command)\b.*\b(%s|label|look)|\b(what|which)\s+colou?red\b|\blabel\b.*\bcome[s]? from\b" % (_COLORS, _COLORS), re.I)
_ANIMATES_RE = re.compile(r"^\s*(roll|rock|wobble|movie|perframe|morph|coordset|turn\b.*\s\d+\s*$|move\b.*\s\d+\s*$)", re.I)
_AA3_WORDS = "ala|arg|asn|asp|cys|gln|glu|gly|his|ile|leu|lys|met|phe|pro|ser|thr|trp|tyr|val"
_SUBST_1_RE = re.compile(r"(?<![A-Za-z0-9])(?:p\.)?[ACDEFGHIKLMNPQRSTVWY]\d{1,4}[ACDEFGHIKLMNPQRSTVWY](?![A-Za-z0-9])")
_SUBST_3_RE = re.compile(r"(?<![A-Za-z0-9])(?:p\.)?(%s)\d{1,4}(%s)(?![A-Za-z0-9])" % (_AA3_WORDS, _AA3_WORDS), re.I)
_MUTATE_WORD_RE = re.compile(r"\bmutat\w*|\bmutant\w*|\bsubstitut\w*|\bswapaa\b|"
                             r"\b(replace|change|swap|make|turn)\b.{0,40}\b(to|with|for|into)\s+(an?\s+)?(%s|[a-z]+ine|glutamate|aspartate|(?-i:[ACDEFGHIKLMNPQRSTVWY]))\b|"
                             r"(?<![A-Za-z0-9])((?-i:[ACDEFGHIKLMNPQRSTVWY])|%s)\s?\d{1,4}\s+(to|->|→)\s+(%s|[a-z]+ine|(?-i:[ACDEFGHIKLMNPQRSTVWY]))\b"
                             % ("ala|arg|asn|asp|cys|gln|glu|gly|his|ile|leu|lys|met|phe|pro|ser|thr|trp|tyr|val",
                                "ala|arg|asn|asp|cys|gln|glu|gly|his|ile|leu|lys|met|phe|pro|ser|thr|trp|tyr|val",
                                "ala|arg|asn|asp|cys|gln|glu|gly|his|ile|leu|lys|met|phe|pro|ser|thr|trp|tyr|val"), re.I)


# names that look like substitutions: T4 lysozyme, adenosine A2A, S1P and P2Y receptors, K2P channels, M2R/D2R/H1R...
_NOT_SUBST = {"T4L", "A2A", "A1A", "A2B", "S1P", "K2P", "P2Y", "P2X", "M1R", "M2R", "M3R", "D1R", "D2R", "D3R", "D4R", "H1R", "H2R",
              "H3R", "H4R", "C5A", "C3A", "E2F", "G1S", "G2M", "S1R", "S2R"}


_SNOW_RE = re.compile(r"\bsnow(ing|s|fall|flakes?|y)?\b", re.I)      # "make it snow": the only time the snow tool is offered


def mentions_mutation(text: str) -> bool:
    """A request about a substitution: the only time mutation_effect is offered to the model."""
    t = text or ""
    if any(m.group(0).lstrip("p.").upper() not in _NOT_SUBST for m in _SUBST_1_RE.finditer(t)):
        return True
    return bool(_SUBST_3_RE.search(t) or _MUTATE_WORD_RE.search(t))


# a question about one residue's surroundings: answered from explain_residue's measurements (residue_env.py)
_RES_Q_RE = re.compile(r"\b(buried|burial|exposed|surface|accessib\w*|solvent|interact\w*|contacts?|touch\w*|neighbou?r\w*|"
                       r"near(by)?|close to|salt[- ]?bridges?|h-?bonds?|hydrogen[- ]?bond\w*|secondary structure|helix|helical|"
                       r"strand|sheet|loop|pack\w*|surround\w*|environment|binding (site|pocket)|around (it|this|that))\b", re.I)
_AA3 = "ala|arg|asn|asp|cys|gln|glu|gly|his|ile|leu|lys|met|phe|pro|ser|thr|trp|tyr|val"
_RES_NAMED_RE = re.compile(r"\b(%s)[\s-]?(\d+)\b" % _AA3, re.I)
_RES_NAMED1_RE = re.compile(r"(?<![A-Za-z0-9#:/])([ACDEFGHIKLMNPQRSTVWY])(\d{1,4})(?![A-Za-z0-9])")   # "D20", "K48" (capitals only)
_AA1_TO_3 = {"A": "ALA", "R": "ARG", "N": "ASN", "D": "ASP", "C": "CYS", "Q": "GLN", "E": "GLU", "G": "GLY", "H": "HIS", "I": "ILE",
             "L": "LEU", "K": "LYS", "M": "MET", "F": "PHE", "P": "PRO", "S": "SER", "T": "THR", "W": "TRP", "Y": "TYR", "V": "VAL"}
_RES_NUM_RE = re.compile(r"\bres(?:idue)?s?\s*#?\s*(\d+)\b", re.I)
_CHAIN_NAMED_RE = re.compile(r"\bchain\s+([A-Za-z0-9])\b|(?<![#\w])/([A-Za-z0-9])\b", re.I)
_RES_SPEC_RE = re.compile(r"#\d+(?:\.\d+)*/[A-Za-z0-9]+:-?\d+[A-Za-z]?")
NUDGE_WHY = ("(system) The user asks WHY a residue looks like it does. Do not guess: CALL THE TOOL named explain_residue with the "
             "residue spec (the selection in the state, or the residue named in the request) and answer from its history.")
_CHECKED_WORDS = ("color", "colour", "select", "style", "show", "hide", "cartoon", "transparency", "surface", "label", "size", "rainbow")
_WHICH_MODEL_RE = re.compile(r"\b(which|what|specify( the)?|need to know which)\s+(model|structure|selection|one)\b|\bspecific model\b", re.I)
NUDGE_ONE_MODEL = ("(system) Exactly ONE model is open (see the state: it is #1). It is the target. Do not ask which model; "
                   "run the commands on #1 now with run_commands.")
EMPTY_TWICE = "The model returned an empty answer twice. Please try again or rephrase."
COMMANDS_ONLY = ("(system) You did not call the tool. Reply with ONLY the ChimeraX command lines that do what the user asked, "
                 "one command per line, no prose, no numbering, no backticks. Example:\ncolor #1 bychain\nshow ligand atoms")
_LOOK_RE = re.compile(r"\b(look at|take a look|have a look|check|review|inspect|how does it look|does it look|what do you see|see the view|the screen|screenshot)\b", re.I)
NUDGE_LOOK = ("(system) The user wants you to LOOK at the view. Call the tool look_at_view first (it returns a screenshot), "
              "describe what you see, then fix problems with commands and look again.")
NO_VISION_NOTE = "This model cannot see images; the picture was not sent."
# "email this to my boss", "print it out": ChimeraX cannot, and every model tested so far
# tries to save a file as a first step anyway. Saving is still fine if the user also asked for it.
_PLACEHOLDER_PATH_RE = re.compile(r"(path/to/|/path/|\byour[_-]?(own[_-]?)?(file|structure|map|data|model|channels?|results?)\b|"
                                  r"<[^>]*(file|path)[^>]*>|\b(example|filename|myfile)\.(pdb|cif|json|map|mrc|cxs|cxc)\b)", re.I)
_IMPOSSIBLE_RE = re.compile(r"\b(e-?mail|fax|whatsapp|text (me|it|this|them|him|her|us)|message me|call me|"
                            r"(?<!3d )(?<!3-d )print (it|this|them)( out)?|(?<!3d )(?<!3-d )printer|send (it|this|them|me|the \w+)\s+(to|over|the)|"
                            r"upload (it|this)|post (it|this) (to|on)|share (it|this) (with|on)|tweet|"
                            r"order (a|an|the|some|more|new)?\s*\w*\s*(reagent|kit|plasmid|antibod\w*|primer\w*|from)|order (me|us)\b|"
                            r"from an? (vendor|supplier|company)|"
                            r"buy|purchase|ship (it|this|them))\b", re.I)
# does the request also ask for something ChimeraX can do? "color it red and email it" keeps its color
_ACTION_RE = re.compile(r"\b(colou?r|show|hide|display|open|load|fetch|select|label|rotate|spin|turn|roll|rock|zoom|"
                        r"view|focus|center|centre|measure|distance|style|stick|sphere|ball|cartoon|ribbon|surface|"
                        r"transparen\w*|save|export|render|picture|image|figure|movie|close|delete|remove|compare|"
                        r"superpose|align|annotate|highlight|paint|rainbow|background|light\w*|silhouette\w*|"
                        r"undo|reset|bookmark|clip|slab|contact\w*|h-?bond\w*|clash\w*|mutat\w*|swap)\b", re.I)

_SAVE_WANTED_RE = re.compile(r"\b(save|export|write|download|png|jpe?g|tiff|figure file|to my (desktop|folder|computer))\b", re.I)

_REMOTE_SCRIPT_RE = re.compile(r"\bhttps?://\S+\.(?:cxc|py|pyc|cxs)(?:\.(?:gz|bz2|xz|zip))?(?:\s|$|[?#])", re.I)

# RBVI's own recipes repository defines commands ChimeraX lacks (convexhull, color smooth, ...);
# 21 entries of our recipe library need it, and the safety gate still asks before it runs.
_RBVI_RECIPE_RE = re.compile(r"https?://raw\.githubusercontent\.com/rbvi/chimerax-recipes/", re.I)
_RBVI_URL_RE = re.compile(r"^https://raw\.githubusercontent\.com/rbvi/chimerax-recipes/[^?#\s]+$", re.I)


def _only_rbvi_recipes(cmd: str) -> bool:
    """Every URL in the command is a file of RBVI's recipes repository. A URL that only mentions the repository
    (https://elsewhere/x.py?u=https://raw.githubusercontent.com/rbvi/chimerax-recipes/) is not one."""
    urls = [u.strip("\"'") for u in re.findall(r"https?://\S+", cmd)]
    # no dot segments, plain or percent-encoded: .../rbvi/chimerax-recipes/../../other/repo/x.py is another repository
    return bool(urls) and all(_RBVI_URL_RE.match(u) and ".." not in u and "%" not in u for u in urls)

_DISTANCE_RE = re.compile(r"^distance\s+(?!style\b|delete\b|save\b|format\b)\S", re.I)

# Commands that open a tool window. Asked for the sequence identity of four structures, a model opened one
# alignment viewer per pair until ChimeraX was taller than the screen, and had no command to close them.
_WINDOW_CMD_RE = re.compile(r"^\s*(sequence\s+(align|chain|viewer)|seq\s+(align|chain)|ui\s+tool\s+show|tool\s+show|"
                            r"toolshed\s+show|blastprotein|alphafold\s+pae|interfaces\b)", re.I)
_SEQ_WINDOW_RE = re.compile(r"^\s*(sequence|seq)\s+(align|chain|viewer|identity)\b", re.I)
_IDENTITY_ASK_RE = re.compile(r"\bidentit|\b(sequence|seq)s?\s+(similarity|similar)|\bhow similar\b.*\bsequences?\b", re.I)
_NEGATION_RE = re.compile(r"\b(not|no|don'?t|do not|never|rather than|instead of|without|neither|nor)\b[^.;]{0,30}$", re.I)
_NEGATION_AFTER_RE = re.compile(r"^[^.;]{0,25}\b(is|are|was|were|'s)?\s*(not|isn'?t|aren'?t|wasn'?t)\b", re.I)


def asks_identity(text: str) -> bool:
    """The request asks for sequence identity, and not "do not answer with sequence identity" or
    "sequence identity is not the analysis I am requesting"."""
    for m in _IDENTITY_ASK_RE.finditer(text or ""):
        before = (text or "")[max(0, m.start() - 40):m.start()]
        after = (text or "")[m.end():m.end() + 40]
        if not _NEGATION_RE.search(before) and not _NEGATION_AFTER_RE.search(after):
            return True
    return False
WINDOW_CAP = 3
_WANTS_VIEWER_RE = re.compile(r"\balign(ment|ed)?\b|\bviewer\b|\b(see|show|display|open)\b.{0,20}\bsequences?\b", re.I)
_HARMLESS_TOOLS = {"Distances", "Log", "Help Viewer", "Command Line Interface", "Pellaeon"}

# A request to predict a structure (not "the AlphaFold predicted structure"): see the resolve_protein hint
_PREDICT_ASK_RE = re.compile(r"\b(predict|openfold|boltz|esmfold|colabfold)\b", re.I)
_PREDICTORS = ("openfold", "boltz", "esmfold", "alphafold")
_ACCESSION_SOURCES = {"resolve_protein", "find_structures", "fetch_annotation", "protein_features", "annotate",
                      "map_numbering", "get_state", "explain_residue", "mutation_effect"}
_ACC_RE = re.compile(r"^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})$")
# keywords of the four predict commands that take a value (ChimeraX 1.12 docs), lower-cased
_PREDICT_OPTIONS = {"ligands", "excludeligands", "ligandccd", "ligandsmiles", "foreachsmilesligand", "affinity", "name",
                    "resultsdirectory", "device", "kernels", "precision", "float16", "steering", "samples", "recycles",
                    "seed", "seeds", "usemsacache", "msaonly", "open", "installlocation", "wait", "useserver",
                    "serverhost", "serverport", "subsequence", "residuerange", "chunk", "overlap", "minimize",
                    "templates", "directory", "uselinuxbinary", "trim", "pae", "dna", "rna"}


# Opening what is already open. Asked to "open 4xt3 and color its surface by hydrophobicity" with 4xt3
# loaded, or to split "this AlphaFold model" into PAE domains, models opened a second copy and then
# worked on the wrong one.
_OPEN_TARGET_RE = re.compile(r"^\s*(?:open\s+(?:pdb:)?([0-9][a-z0-9]{3})\s*$|open\s+alphafold:([a-z0-9_-]+)\b|"
                             r"alphafold\s+fetch\s+([a-z0-9_-]+)\b)", re.I)
_OPEN_AGAIN_RE = re.compile(r"\b(again|another|second|copy|copies|twice|re-?open|re-?load|duplicate|fresh)\b", re.I)

# Presets restyle everything at once. "make the background white for the figure" became the publication
# preset and "switch everything to sticks" became `preset sticks` (real-world set, ministral-8b).
_PRESET_ASK_RE = re.compile(r"\bpresets?\b|publication|paper[- ]?ready|journal|pretty|fancy|beautiful|professional|"
                            r"look (nice|good|better|great|clean)|make (it|this|them) look|nice (figure|image|picture)|"
                            r"figure[- ]ready|cartoon look|initial look", re.I)

# A narrow command followed by a whole-model one with the same verb is undone by it: "imatinib as
# spheres and everything else as sticks" ran `style ligand sphere` then `style #1 stick` (7 real requests).
_ORDER_VERBS = ("style", "color", "colour", "show", "transparency", "size")
_NARROW_SPEC_RE = re.compile(r"[:/@~]|\b(ligands?|protein|nucleic|solvent|ions|sel|helix|strand|coil|backbone|sidechain|"
                             r"main|water|het\w*|by(het\w*|element))\b|\bzone\b|&", re.I)
# ChimeraX has no :end/:first/:last; `select #1/A:end` succeeds and selects nothing, so no error hint fires.
_TERMINUS_RE = re.compile(r"(?<=[:,])(end|last|first|c-?term\w*|n-?term\w*)\b(?!\s*-)", re.I)   # bare :end or :1,end; :70-end is valid
_CHAIN_SPEC_RE = re.compile(r"(?:^|[\s#\d.,])/[A-Za-z0-9]{1,4}(?=[:@\s,&]|$)")   # a chain spec, not a file path
_NO_CHAIN_CHECK = ("save", "open", "movie", "2dlabels", "cd", "log", "close")
_USER_CHAINS_RE = re.compile(r"\bchains?\b|/[A-Za-z]", re.I)
_PRONOUN_RE = re.compile(r"\b(it|this|that|this one|that one|the (model|structure|protein|molecule))\b", re.I)
# what a displacement coloring answers: a request that only superimposes ("open 3pxo and superimpose it") got the
# reference hidden and the other recolored, and the next request's colors went on a hidden model
_DISPLACEMENT_ASK_RE = re.compile(r"colou?r|\bmov(e|ed|es|ing|ement)\b|shift|displac|differ|chang|compar|what happen|\bvs\.?\b|versus", re.I)
_SUPERPOSE_ASK_RE = re.compile(r"\b(superpos\w*|superimpos\w*|align(?!ment windows?)\w*|rmsd|structural\w*|compare the structures|moved|displace\w*)\b", re.I)
_NAMED_RESIDUE_RE = re.compile(r"\b(Ala|Arg|Asn|Asp|Cys|Gln|Glu|Gly|His|Ile|Leu|Lys|Met|Phe|Pro|Ser|Thr|Trp|Tyr|Val)\s?(-?)(\d{1,4})([A-Za-z]?)\b", re.I)
_CHAIN_MENTION_RE = re.compile(r"\bchains?\s+([A-Za-z0-9])\b(?:\s*(?:,|and|&)\s*([A-Za-z0-9])\b)?", re.I)
_WHICH_NAMED_RE = re.compile(r"#\d|\bmodels?\s*#?\d|\b(all|both|them|those|these|every\w*|each|first|second|third|"
                             r"last|other|older|newer|reference|apo|holo|bound|unbound)\b", re.I)
_ACTION_VERBS = ("color", "colour", "style", "show", "hide", "cartoon", "surface", "transparency", "label", "rainbow", "select")

# After annotate / fetch_annotation / table_overlay the coloring, key and title are already drawn. Asked to
# "color ADRB2 by AlphaMissense", ministral then recolored by hand with another palette, deleted the key,
# ran `key pellaeon_alphamissense_...` (read by ChimeraX as a palette name: a web lookup that fails) and
# told the user the key could not be added. 4 of 4 runs.
_REDO_OVERLAY_RE = re.compile(r"^\s*(colou?r\s+byattr\w*|cartoon\s+byattr\w*|key\s+(?!delete\b)|2dlabels\s+(create|change)|"
                              r"mutationscores\b|open\b.*\b(alpha_?missense|amiss)\b)", re.I)   # incl. ChimeraX's own AlphaMissense route

# Per-residue data sources a request can name. A small model asked for ClinVar reached for AlphaMissense
# as well (or instead) in 3 of 8 phrasings, and once described the AlphaMissense coloring as ClinVar.
_SOURCE_NAMED_RE = {
    "clinvar": re.compile(r"\bclin\s?var\b|\b(known|reported|clinical|disease)\s+(missense\s+)?(variants?|mutations?)\b", re.I),
    "alphamissense": re.compile(r"alpha\s?missense|\bpredicted\s+(to be\s+)?pathogenic\w*|\bpathogenicity\s+(score|prediction)|\bcolou?r\w*\s+(it\s+|this\s+)?by\s+pathogenicity", re.I),
    "conservation": re.compile(r"\bconserv|\bconsurf\b", re.I),
    "uniprot variants": re.compile(r"\buniprot\b.*\bvariant|\bnatural variants?\b", re.I),
}
_SOURCE_HOW = {"clinvar": "annotate with kind 'clinvar'", "alphamissense": "fetch_annotation with source 'alphamissense'",
               "conservation": "fetch_annotation with source 'conservation'", "uniprot variants": "annotate with kind 'variant'"}
_SOURCE_LABEL = {"clinvar": "ClinVar variants", "alphamissense": "AlphaMissense pathogenicity",
                 "conservation": "ConSurf conservation", "uniprot variants": "UniProt variants"}


_TIDY_RE = re.compile(r"\blabels?\b.*\b(overlap|unreadable|readable|too (small|many|big)|tidy|clean|declutter|mess)|\b(tidy|clean up|declutter)\b.*\blabels?\b", re.I)
NUDGE_TIDY = ("(system) The user is complaining about the LABELS (overlap, readability, clutter). Do not re-run label commands "
              "with guesses: CALL THE TOOL named tidy_labels (optionally with keep=<spec>). It measures the overlaps on screen and fixes them.")
_ANNOT_RE = re.compile(r"\b(clinvar|variants?|mutations?|domains?|transmembrane|binding sites?|active sites?|glycosylation|disulfides?)\b", re.I)

_TOOL_NAMES = {"snow", "mutation_effect", "annotate", "compare_structures", "table_overlay", "tidy_labels", "explain_residue", "save_figure", "resolve_protein", "protein_features", "search_docs", "get_state",
               "command_usage", "run_python", "look_at_view", "ask_user", "run_commands", "map_numbering", "apply_figure_style", "compare_contacts", "fetch_annotation", "find_structures",
               "sequence_identity", "close_windows", "membrane_view", "gpcr_states", "view_axis", "undo_last_request",
               "sequence_positions", "count_atoms", "sequence_position", "count_atom", "search_pdb", "calculate", "residue_groups"}
# near misses of a tool name, as small models write them
# commands that change the open structure's data; a model reaching for one to answer a question changes what the
# user is looking at (`dssp` run before counting strand residues, 43.4% became 27.6%)
_MODIFIES_FOR_AN_ANSWER = {
    "dssp": (re.compile(r"dssp|re-?(assign|comput|calculat)|(assign|comput|calculat)\w* (the )?secondary|secondary structure (assign|calculat|comput)", re.I),
             "replaces the helix and strand assignments of the open model",
             " (count_atoms with `strand` or `helix` counts the assignments it has)"),
    # asked to add them ("add H", "add Hs", "add protons", "protonate"), and the tasks that need hydrogens (docking,
    # minimization); not "H-bonds", and not a question about hydrogens ("how many hydrogen atoms are in the model?")
    "addh": (re.compile(r"\baddh\b|\bprotonat(?:e|es|ed|ing)\b|\b(?:add|adding|added|put|place|placing|include|including)\s+"
                        r"(?:\w+\s+){0,2}?(?:hydrogens?|H|Hs|protons?)\b(?![- ]?bonds?)|dock|minimi[sz]", re.I),
             "adds hydrogen atoms to the open model", ""),
    "addcharge": (re.compile(r"charge|electrostatic|coulomb", re.I), "adds hydrogens and charges to the open model", ""),
}

_TOOL_ALIASES = {"sequence_position": "sequence_positions", "count_atom": "count_atoms"}

_COMPLAINT_RE = re.compile(
    r"\b(did ?n[o']?t|does ?n[o']?t|not work(ing)?|nothing (happened|changed)|no(t)? (you|it) (did|does)|you did not|"
    r"that'?s (wrong|not it)|wrong|not what i|still the same|no change|nope|it'?s not|isn'?t|aren'?t|are they though|"
    r"are they thou|try (again|something else|a different)|didn'?t work)\b")


# Information questions (which residues form a strand, whether a prediction can be trusted, whether an edit is acceptable): the answer
# is words, and small models answered them by recoloring, restyling or hiding dust. Reading and measuring commands
# stay allowed; "how do I ...", "can I ...", "is there a way ..." are requests to do it and are not covered.
_INFO_Q_RE = re.compile(r"^(what|what's|whats|which|where|wheres|why|who|whose|when|is|are|was|were|does|did|am|"
                        r"how\s+(many|much|big|large|far|close|long|good|well|confident|reliable|accurate|similar|"
                        r"different|old|deep|wide|thick|flexible|stable|buried|exposed)|tell me|explain|describe)\b", re.I)
_REQUEST_Q_RE = re.compile(r"^(how (do|can|could|would|should|to) (i|we|you)|how to|can|could|would|will|please|"
                           r"is there|are there|is it possible|do you|what (command|commands)|what'?s the command)\b", re.I)
_ASKS_ACTION_RE = re.compile(r"\b(can|could|would|will) you\b|\bshow me\b|\bplease\b|\b(and|then|also)\s+"
                             r"(colou?r|show|hide|label|make|display|zoom|highlight|select|open|mark)\b", re.I)
_SCENE_CMD_RE = re.compile(r"^\s*~?(color|colour|rainbow|surface|hide|show|display|style|cartoon|ribbon|delete|close|save|"
                           r"set|lighting|light|preset|label|2dlab\w*|transparency|swapaa|addh|coulombic|mlp|matchmaker|mm|"
                           r"align|morph|turn|move|roll|rock|volume|key|combine|sym|graphics|camera|clip|size|build|material|"
                           r"nucleotides|bumps|movie|split|rename|changechains|renumber)\b", re.I)


def question_only(text: str) -> bool:
    """True when every sentence of the request asks for information and none asks for a change."""
    t = (text or "").strip()
    if not t or _ASKS_ACTION_RE.search(t):
        return False
    parts = [p.strip() for p in re.split(r"[?.!;\n]+", t) if p and p.strip()]
    return bool(parts) and all(_INFO_Q_RE.match(p) and not _REQUEST_Q_RE.match(p) for p in parts)


# The user wants the command in words and says not to execute it: a small model ran the nearest thing anyway.
_DONT_RUN_RE = re.compile(r"\b(don'?t|do not|dont|without)\s+(actually\s+)?(run|running|execute|executing|apply|applying)\b|"
                          r"\bjust (tell|give|show) me the (command|syntax)\b|\btell me the command\b", re.I)

# Commands that open a tool window. The window cap above stops a pile of them; these are refused outright
# unless the user asked to see a window: `coordset slider` after a morph, `sequence chain` to read a
# sequence the model could have looked up, each counted against a user who asked for neither.
_UNASKED_WINDOW_RE = re.compile(r"^\s*(coordset\s+slider|mseries\s+slider|sequence\s+(chain|align|viewer)|seq\s+(chain|align)|"
                                r"ui\s+tool\s+show|tool\s+show)\b", re.I)
_ASKS_WINDOW_RE = re.compile(r"\balign(ment|ed)?\b|\bviewer\b|\bwindow\b|\bpanel\b|\bslider\b|\bplot\b|\bdialog\b|"
                             r"\b(see|show|display|open|read)\b.{0,20}\bsequences?\b", re.I)

# After `open 9zzz` fails, one model opened an unrelated entry (6n2y) and described it as the result.
_OPEN_ID_RE = re.compile(r"^\s*open\s+(?:pdb:|alphafold:|emdb:)?([0-9][a-z0-9]{3}|[a-z][0-9][a-z0-9]{3,8}|emd[-_]?\d+|\d{4,5})\b", re.I)
_OPEN_FAILED_RE = re.compile(r"404|not found|no such|failed|could not|couldn't|does not exist|unknown|invalid", re.I)

# Community recipes are retrieved by word overlap; a model ran the z-mirroring `flip` recipe when a rotation was meant
# and the same recipe for a GROMACS topology request. A recipe must share a content word with the request.
_RECIPE_DIR_RE = re.compile(r"chimerax-recipes/(?:master|main)/([^/\s]+)/", re.I)
_RECIPE_STOP = set("""this that with from have what when your into them they their there where which while about
show make color colour chimerax model models structure structures protein proteins residue residues chain chains open
using used user want would could should like just please into onto also then than more most some each every other
command commands script recipe file files view image""".split())

# A model writes our tool names as ChimeraX commands: `membrane_view #1`, `gpcr_states protein=P25116`.
# These are dispatched as the tool they name (a `#1` goes to the tool's model argument).
_MODEL_ARGS = ("model", "models", "reference", "other", "residue", "keep")
# argument names a model gives the bare value of a command (`open(file="3pxo")` is `open 3pxo`)
_POSITIONAL_KEYS = {"file", "files", "filename", "path", "pdb_id", "pdb", "id", "name", "model", "models", "spec",
                    "structure", "structures", "atoms", "target"}
_NOT_DISPATCHED = {"run_commands", "ask_user", "run_python"}
# words that join two model specs in a tool line; never a value. After the first spec, a word of
# _TOWARD_WORDS names the second spec as the one the first is placed on (the reference).
_SPEC_JOINERS = {"to", "onto", "into", "on", "against", "vs", "versus", "and", "with", "from", "than"}
_TOWARD_WORDS = {"to", "onto", "into", "on", "against"}


# "just" alone is a softener ("just show me residue 45"), so only "only" triggers, plus "just the X" opening a request
_ONLY_SHOW_RE = re.compile(r"\bonly\s+(?:show|display|keep|want)\b|\b(?:show|display|see|keep|want|leave)\b(?:\s+me)?\s+only\b"
                           r"|^\s*(?:only|just)\s+(?:the\s|chains?\s)|\bi\s+only\s+want\b", re.I)
_ONLY_NOT_ATOMS_RE = re.compile(r"\b(?:only|just)\b[^.;?!]{0,60}?\b(?:density|maps?|surfaces?|patch|h-?bonds?|hydrogen\s+bonds?|contacts?|clashes|"
                                r"labels?|distances?|mesh|volume|interactions?)\b", re.I)
# "only their atoms while the rest stays in cartoon": the rest is to be kept, so hiding it is wrong
_REST_KEPT_RE = re.compile(r"\b(?:the\s+rest|everything\s+else|remainder|other\s+(?:residues|chains|parts))\b[^.;?!]{0,40}?"
                           r"\b(?:stays?|staying|remains?|remaining|kept|still|as\s+(?:is|it\s+was))\b"
                           r"|\b(?:keep|leave)\s+(?:the\s+rest|everything\s+else)\b", re.I)
_RESTRICTING_RE = re.compile(r"^\s*(?:surface\s+zone|volume\s+zone|volume\b.*\bzone\b|hbonds|contacts|clashes|sym)\b", re.I)
_SHOW_PART_RE = re.compile(r"^\s*(?:show|display|cartoon|ribbon)\s+(?!hide\b|style\b|tether\b|suppress\w*\b)\S", re.I)


def only_means_hide_the_rest(request: str, ran: List[str]) -> bool:
    """'only chain B', 'just the cartoon', 'only show me the conserved residues': show that part and hide the rest of
    the structure. Not 'this entry is only one chain', not 'only the density within 2 A' or 'only the hydrogen bonds'
    (those are about a map, a surface or bonds, and hiding the atoms is no part of them), and not when a zone or a
    bond search already did the restricting."""
    text = request or ""
    return bool(_ONLY_SHOW_RE.search(text)) and not _ONLY_NOT_ATOMS_RE.search(text) and not _REST_KEPT_RE.search(text) and not any(_RESTRICTING_RE.match(c) for c in ran or [])


_ONLY_ATOMS_RE = re.compile(r"\bonly\b[^.;?!]{0,30}\b(?:atoms?|sticks?|side\s*chains?)\b", re.I)


def only_atoms_rest_kept(request: str) -> bool:
    """'only their atoms while the rest of the protein stays in cartoon': hide the other atoms, not the cartoon."""
    text = request or ""
    return bool(_REST_KEPT_RE.search(text) and _ONLY_ATOMS_RE.search(text) and _ONLY_SHOW_RE.search(text))


_ASSEMBLY_VERB_RE = re.compile(r"\b(?:build|make|generate|create|show|get|assemble|give|want|see|display)\b", re.I)
_ASSEMBLY_NOUN_RE = re.compile(r"\b(?:assembl\w+|biological unit|bio(?:logical)?\s*unit|oligomer|(?:di|tri|tetra|penta|hexa|hepta|octa|deca|dodeca)mer|capsid)\b", re.I)


def asks_for_the_assembly(text: str) -> bool:
    """A request to build or show the biological assembly, in either word order ("the real unit is a trimer, can you
    build that"). Not a question about which assemblies exist, and not 'the asymmetric unit, not the assembly'."""
    t = text or ""
    return bool(_ASSEMBLY_VERB_RE.search(t) and _ASSEMBLY_NOUN_RE.search(t)) and not _NOT_ASSEMBLY_RE.search(t)


_NOT_ASSEMBLY_RE = re.compile(r"\basymmetric unit\b|\b(?:not|without|no|instead of)\s+(?:the\s+|an?\s+)?(?:\w+\s+)?assembl"
                              r"|\b(?:which|what|how many|list|available|exist|defined)\b[^.?]{0,30}\bassembl\w*|\bassembl\w*\b[^.?]{0,20}\b(?:available|exist|are there|defined)\b", re.I)


def switched_off(name: str) -> bool:
    """A mechanism turned off for a paired test run (PELLAEON_OFF=args,route,...). Not a user setting."""
    return name in {x.strip() for x in os.environ.get("PELLAEON_OFF", "").split(",") if x.strip()}


def switched_on(name: str) -> bool:
    """A mechanism that is off by default, turned on for a paired test run (PELLAEON_ON=segments,...). Not a user setting."""
    return name in {x.strip() for x in os.environ.get("PELLAEON_ON", "").split(",") if x.strip()}


def _tool_parameters(name: str) -> Dict[str, Any]:
    from . import tools as tools_mod
    from .schema import ToolSpec
    spec = next((t for t in vars(tools_mod).values() if isinstance(t, ToolSpec) and t.name == name), None)
    return (spec.parameters or {}) if spec is not None else {}


_VIEW_WORD_RE = re.compile(r"^view\s+(?:(#[\d.,-]+(?:/[\w,-]+)?)\s*&?\s*)?(?:from\s+(?:the\s+)?)?(side|upright|vertical|top|above)\b\s*(?:view)?\s*$", re.I)


def view_word_as_tool(command: str, request: str = "") -> Optional[Tuple[str, Dict[str, Any]]]:
    """`view side`, `view #4 top`: ChimeraX has no such option and the model meant the view_axis tool. Which axis is
    read from the word and, for a side view, from the request (standing up or lying along the window)."""
    m = _VIEW_WORD_RE.match((command or "").strip())
    if not m:
        return None
    word = m.group(2).lower()
    if word in ("top", "above"):
        axis = "short"
    elif word in ("upright", "vertical") or re.search(r"\b(upright|vertical\w*|standing|stand up|membrane|helices)\b", request or "", re.I):
        axis = "upright"
    else:
        axis = "side"
    return "view_axis", dict({"axis": axis}, **({"model": m.group(1)} if m.group(1) else {}))


def _coerce(value: str, schema: Dict[str, Any]):
    v = value.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    typ = (schema or {}).get("type")
    if v.startswith("[") and v.endswith("]"):
        items = [x.strip().strip("\"'") for x in v[1:-1].split(",") if x.strip().strip("\"'")]
        return items if typ in ("array", None) else (items[0] if items else "")
    if typ == "boolean":
        return v.lower() in ("true", "t", "1", "yes", "on")
    if typ == "integer":
        try:
            return int(float(v))
        except ValueError:
            return v
    if typ == "number":
        try:
            return float(v)
        except ValueError:
            return v
    if typ == "array":
        return [x.strip() for x in v.split(",") if x.strip()]
    return v


def parse_tool_line(line: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    """`gpcr_states protein=P25116 open_states=[inactive,active]` -> ('gpcr_states', {...}). None when the line does
    not start with one of our tools, or the arguments the tool requires cannot be read from it."""
    from . import tools as tools_mod
    from .schema import ToolSpec
    m = re.match(r"^\s*([a-z_]+)\b(.*)$", line or "", re.S)
    if not m:
        return None
    name, rest = m.group(1).lower(), m.group(2)
    name = _TOOL_ALIASES.get(name, name)
    front = not switched_off("args")
    if front:
        rest = toolargs.join_spaced_sequence(rest)
    if front and name == "count_atoms" and "=" in rest:
        # `count_atoms spec=#1/A:296@NZ to=#1/A:113@OE1,OE2`: each value runs to the next argument name, so a spec
        # keeps its commas and its spaces
        parts = re.split(r"(?:^|\s)(spec|to|attribute)\s*=\s*", rest)
        got = {k: v.strip().rstrip(",").strip().strip("\"'").strip() for k, v in zip(parts[1::2], parts[2::2])}
        got = {k: v for k, v in got.items() if v}
        if got.get("spec") and not parts[0].strip():
            return name, got
    if name in ("sequence_positions", "count_atoms") and "=" not in rest:
        # `sequence_positions #1/A:57`, `count_atoms #1/A:GLY bfactor`: the spec says it all
        text = rest.strip()
        if name == "count_atoms":
            am = re.search(r"\s+(bfactors?|b-factors?|occupanc\w+|plddt)\s*$", text, re.I)
            spec_text = text[:am.start()].strip() if am else text
            return (name, dict({"spec": spec_text}, **({"attribute": am.group(1)} if am else {}))) if spec_text else None
        cm = re.match(r"^((?:#[\d.]+)?/[A-Za-z0-9]{1,4})(?:[:,\s]\s*(-?\d+)(?:\s*(?:-|,|\s)\s*(-?\d+))?)?$", text)
        if not cm:
            return None
        out_args: Dict[str, Any] = {"chain": cm.group(1)}
        if cm.group(2):
            out_args["start"] = int(cm.group(2))
            if cm.group(3):
                out_args["end"] = int(cm.group(3))
        return name, out_args
    # every ToolSpec the tools module defines, listed in ALL_TOOLS or not (a new tool must not need two edits)
    spec = next((t for t in vars(tools_mod).values() if isinstance(t, ToolSpec) and t.name == name), None)
    if spec is None or name in _NOT_DISPATCHED:
        return None
    props = (spec.parameters or {}).get("properties") or {}
    required = list((spec.parameters or {}).get("required") or [])
    args: Dict[str, Any] = {}
    # key=value anywhere; key: value only for a real argument name not inside a spec (#1/A:87 is a residue)
    # an unquoted value keeps a comma that is followed by more of the value (`@OE1,OE2`, `inactive,active`), and
    # ends at one that is followed by a space or by the next argument name
    unquoted = r"(?:[^\s,]|,(?![A-Za-z_]+\s*=)(?=\S))+" if front else r"[^\s,]+"
    kv = re.compile(r"(?<![\w/#:@.])([A-Za-z_]+)\s*(=|:)\s*(\[[^\]]*\]|\"[^\"]*\"|'[^']*'|" + unquoted + ")")

    def take(mo):
        k, sep, v = mo.group(1), mo.group(2), mo.group(3)
        if k in props:
            args[k] = _coerce(v, props[k])
            return " "
        return " " if sep == "=" else mo.group(0)
    loose = kv.sub(take, rest)
    tokens = re.findall(r"\"[^\"]*\"|'[^']*'|\[[^\]]*\]|\S+", loose)
    specs: List[str] = []
    words: List[str] = []
    joiner = ""          # the word between the first spec and the second (`#2 to #1`)
    leading = ""         # a word before the first spec (`from #1 to #2`)
    i = 0
    while i < len(tokens):
        t = tokens[i].strip(",")
        low = t.lower()
        nxt = tokens[i + 1].strip(",") if i + 1 < len(tokens) else ""
        if t.startswith(("#", "/", ":")):
            specs.extend(x for x in re.split(r",(?=[#/])", t) if x)
        elif low in _MODEL_ARGS and low in props and nxt.startswith(("#", "/", ":")):
            args.setdefault(low, nxt)               # `reference #1 other #2`: the name binds the spec after it
            i += 2
            continue
        elif low in _SPEC_JOINERS:
            if len(specs) == 1 and not joiner:
                joiner = low
            elif not specs and not leading:
                leading = low
        elif t:
            words.append(t)
        i += 1
    if ("reference" in props and "other" in props and "reference" not in args and "other" not in args
            and len(specs) >= 2 and joiner in _TOWARD_WORDS and leading != "from"):
        # `compare_structures #2 to #1`: #2 is laid onto #1, so #1 is the reference
        specs[0], specs[1] = specs[1], specs[0]
    model_slots = [p for p in _MODEL_ARGS if p in props and p not in args]
    if "models" in model_slots and specs:
        args["models"] = " ".join(specs)
        specs = []
    for p in model_slots:
        if not specs:
            break
        if p != "models":
            args[p] = specs.pop(0)
    free = [p for p in required + list(props) if p not in args and p not in _MODEL_ARGS
            and (props.get(p) or {}).get("type") in ("string", "array", None)]
    seen = set()
    free = [p for p in free if not (p in seen or seen.add(p))]
    i = 0
    while i < len(words):
        w = words[i].strip(",")
        if w.lower() in props and i + 1 < len(words):     # `kind clinvar`: an argument name followed by its value
            if w.lower() not in args:
                args[w.lower()] = _coerce(words[i + 1].strip(","), props[w.lower()])
                if w.lower() in free:
                    free.remove(w.lower())
                i += 2
            else:                                           # `#1 model P68871`: the name repeats a value already read
                i += 1
            continue
        if free:
            p = free.pop(0)
            args[p] = _coerce(w, props.get(p) or {})
        i += 1
    if any(r not in args for r in required):
        return None
    return name, args


_RMSD_RE = re.compile(r"RMSD between (\d+) pruned atom pairs is ([\d.]+)(?: angstroms)?(?:; \(across all (\d+) pairs: ([\d.]+)\))?", re.I)


def parse_rmsd_line(line: str) -> Dict[str, Any]:
    """MatchMaker's log line -> {'fit_pairs', 'fit_rmsd', 'all_pairs', 'all_rmsd'} (whatever is present)."""
    m = _RMSD_RE.search(line or "")
    if not m:
        return {}
    out: Dict[str, Any] = {"fit_pairs": int(m.group(1)), "fit_rmsd": float(m.group(2))}
    if m.group(3):
        out["all_pairs"] = int(m.group(3)); out["all_rmsd"] = float(m.group(4))
    return out


def _model_of(spec: str) -> str:
    """The model a spec addresses (#1 for `#1/A:10-20`, `#1.2`), 'all' when it names none."""
    m = re.match(r"^\s*(#\d+)", spec or "")
    return m.group(1) if m else "all"


def _first_model_spec(text: str) -> str:
    m = re.search(r"(#\d+(?:\.\d+)*(?:/\S*)?)", text or "")
    return m.group(1) if m else ""


def looks_like_complaint(text: str) -> bool:
    return bool(_COMPLAINT_RE.search((text or "").strip().lower()))


_Q_SENTENCE_RE = re.compile(r"[^.!?\n]*\?(?=[\s\"')\]]|$)")
_Q_TO_USER_RE = re.compile(r"\b(which|what|do you|did you|would you|could you|should i|shall i|you mean|you want|you like|"
                           r"you prefer|you refer|are you|is it|or)\b", re.I)
_OPTION_LINE_RE = re.compile(r"^\s*(?:[-*•]|\d+[.)]|[a-z][.)])\s+\S")
_CHOICE_LEAD_RE = re.compile(r"\b(choose|pick|which|option|prefer|mean|specify|tell me|let me know)\b", re.I)


def question_to_user(reply: str) -> str:
    """The clarifying question a reply puts to the user, or "" when it asks none.

    It counts as an ask when the model typed its question instead of calling ask_user. Conservative on purpose: a sentence ending in "?" counts only when it
    addresses the user or offers alternatives (which/what, do you, would you, should I, you mean, X or Y),
    or when a line ending in "?" (or in ":" and asking for a choice) is followed by two or more option lines
    (- a / 1. b / a) c)."""
    text = (reply or "").strip()
    if not text or ("?" not in text and ":" not in text):
        return ""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        lead = line.rstrip()
        if (lead.endswith("?") or (lead.endswith(":") and _CHOICE_LEAD_RE.search(lead))) \
                and sum(1 for ln in lines[i + 1:i + 6] if _OPTION_LINE_RE.match(ln)) >= 2:
            return line.strip()
    for m in _Q_SENTENCE_RE.finditer(text):
        s = m.group(0).strip()
        if len(s) >= 8 and _Q_TO_USER_RE.search(s):
            return s
    return ""


_QUESTION_STARTS = ("what", "why", "how", "which", "where", "when", "who", "is", "are", "do", "does", "did", "can",
                    "could", "should", "would", "explain", "tell", "describe", "list", "summarize", "summarise")
_SMALL_TALK = {"thanks", "thank", "thx", "ok", "okay", "cool", "nice", "great", "hi", "hello", "hey", "bye", "good", "perfect"}


def movie_wait(commands: List[str]) -> Tuple[List[str], str]:
    """`movie record` then `movie encode` in one batch with no `wait` between: no frame is drawn in between, so the
    encode always fails with "No frames have been recorded". Insert a
    wait as long as what plays: the frames of a `coordset` or a `turn`/`roll`/`rock` count, else 60."""
    words = [first_word(c) for c in commands]
    rec = next((i for i, c in enumerate(commands) if re.match(r"^\s*movie\s+record\b", c, re.I)), None)
    enc = next((i for i, c in enumerate(commands) if re.match(r"^\s*movie\s+encode\b", c, re.I)), None)
    if rec is None or enc is None or enc < rec or "wait" in words[rec + 1:enc]:
        return commands, ""
    frames = 0
    for c in commands[:enc]:
        m = re.match(r"^\s*coordset\s+\S+\s+(-?\d+)\s*,\s*(-?\d+)", c)
        if m:
            frames = max(frames, abs(int(m.group(2)) - int(m.group(1))) + 1)
        m = re.match(r"^\s*(turn|roll|rock|wobble)\b.*?\s(\d+)\s*$", c)
        if m and int(m.group(2)) < 2000:
            frames = max(frames, int(m.group(2)))
    frames = frames or 60
    out = commands[:enc] + ["wait %d" % frames] + commands[enc:]
    return out, ("`wait %d` added before `movie encode`: without it no frame is recorded" % frames)


def looks_like_action_request(text: str) -> bool:
    t = (text or "").strip().lower()
    if not t or t.startswith("(system)"):
        return False
    words = re.findall(r"[a-z']+", t)
    if not words:
        return False
    if len(words) <= 2 and all(w in _SMALL_TALK for w in words):
        return False
    if t.endswith("?") or words[0] in _QUESTION_STARTS:
        return False
    return True


# a how-to question: asks how something is done, not for it to be done. "can you color chain A blue?" and "please
# hide the waters?" are requests, not how-to questions (Apply offers only for these)
_HOWTO_RE = re.compile(r"^\s*(?:(?:so|ok|okay|hi|hey)[,!]?\s+)?(?:how\b(?!\s+(?:much|many|similar|far|close|near|big|long|large|small|often|old|well|compact)\b)|is there (?:a|any)\b|are there\b|what(?:'s| is| are)? (?:the )?(?:command|way|syntax|option|keyword)s?\b|"
                       r"which command\b|can i\b|could i\b|should i\b|do i\b|is it possible\b|does chimerax\b|can chimerax\b|"
                       r"i (?:tried|was trying|am trying|'m trying)\b|i want to know how\b|why\b)", re.I)


def looks_like_howto_question(text: str) -> bool:
    t = (text or "").strip()
    return bool(_HOWTO_RE.match(t)) or bool(re.search(r"\bhow (?:do|can|would|should) (?:i|you|one|we)\b", t, re.I))


@dataclass
class Callbacks:
    """UI hooks. All are optional; all are called from the worker thread."""
    on_text_delta: Optional[Callable[[str], None]] = None
    on_tool_start: Optional[Callable[[ToolCall], None]] = None
    on_tool_result: Optional[Callable[[ToolCall, ToolResult, Any], None]] = None
    # on_computed(name, args, payload): a value Pellaeon computed itself and gave the model before it answered (the
    # letters at positions of a typed sequence), for a reply that used it without calling the tool
    on_computed: Optional[Callable[[str, Dict[str, Any], Dict[str, Any]], None]] = None
    # confirm(commands, reasons) -> approved commands list, or None if user skipped
    # confirm(commands, reasons, python=False) -> approved list, or None if the user skipped
    on_confirm: Optional[Callable[..., Optional[List[str]]]] = None
    on_ask_user: Optional[Callable[[str, List[str]], None]] = None
    on_status: Optional[Callable[[str], None]] = None
    # on_recovery({"covers": "models", "reason": ..., "request": ...}): said before a request changes anything
    # when no copy of the session could be saved, so undo will only close the models it opens
    on_recovery: Optional[Callable[[Dict[str, Any]], None]] = None
    # on_offer(commands): commands from an explanation, checked to parse, offered with an Apply button (not run)
    on_offer: Optional[Callable[[List[str]], None]] = None


@dataclass
class TurnResult:
    reply: str
    messages_added: int
    usage: Usage = field(default_factory=Usage)
    asked_user: bool = False
    error: Optional[str] = None
    offered: List[str] = field(default_factory=list)   # commands offered with Apply (see Agent._offer_commands)


class Agent:
    def __init__(self, provider: Provider, executor, knowledge=None,
                 config: Optional[AgentConfig] = None, callbacks: Optional[Callbacks] = None,
                 system_prompt: Optional[str] = None,
                 directory=None, gotchas: Optional[str] = None, recipes=None, learned=None):
        self.provider = provider
        self.executor = executor
        self.knowledge = knowledge
        self.learned = learned          # core.learned.LearnedFixes, or None
        self.config = config or AgentConfig()
        self.cb = callbacks or Callbacks()
        self.conversation: List[Message] = []
        self.journal: List[Dict[str, Any]] = []   # every command that actually ran, from any path
        self._verified_accessions: set = set()     # accessions returned by resolve_protein in this conversation
        self._user_text_upper: str = ""
        self._turn_text: str = ""            # this turn's request: some tool effects need it to have been asked for
        self._failed_this_turn: set = set()
        self._failed_errors: Dict[str, str] = {}   # failed command -> its error, for the learned store
        self._ran_this_turn: List[str] = []
        self._cmds_this_turn = 0   # commands the model sent this turn (MAX_COMMANDS_PER_TURN)
        self._offers: List[str] = []   # commands offered with Apply this turn
        self._absent_this_turn: List[str] = []
        self._nothing_to_run = False
        self._impossible_ask: bool = False
        self._impossible_only: bool = False
        self.archived: List[Message] = []   # messages folded into `summary` (kept for the transcript on disk)
        self.summary: str = ""
        self.total_usage = Usage()
        self.tables: Dict[str, Dict[str, Any]] = {}     # user-loaded tables (name -> dataset), shared with the panel
        self.layers: List[Dict[str, Any]] = []          # applied table overlays
        self.figure_notes: List[str] = []               # legend fragments from annotate / compare / table overlays
        self.annotations: List[Dict[str, Any]] = []     # provenance of every annotation placed: source, version, retrieval date, mapping basis per chain
        self.version: str = ""                          # Pellaeon's version, set by the host; the figure report cites it
        self.script_runs: List[Dict[str, Any]] = []     # approved run_python calls of this chat (panel source tag)
        self.recovered_calls: int = 0                   # tool calls that arrived as text and were run anyway
        self.commands_only_turns: int = 0               # turns rescued by the commands-only fallback
        self.unsourced_log: List[Dict[str, Any]] = []   # values in replies that no tool result or context supports (log only)
        self.figures_dir: str = ""                      # where model-initiated figure bundles go (set by the host)
        self._fixed_system = system_prompt          # set by the caller: never rebuilt
        self._prompt_parts = {"directory": directory, "gotchas": gotchas, "recipes": recipes}
        self.compact = bool(self.config.compact_prompt)
        self._system = system_prompt or self._build_system()

    def _build_system(self) -> str:
        return prompt_mod.build_system_prompt(
            directory=self._prompt_parts["directory"], gotchas=self._prompt_parts["gotchas"],
            recipes=self._prompt_parts["recipes"],
            allow_python=self.config.allow_python,
            vision=self.config.vision and getattr(self.provider, "supports_vision", False),
            edition=self.config.edition, compact=self.compact, initiative=self.config.initiative,
            variant=self.config.prompt_variant)

    def go_compact(self) -> bool:
        """Switch to the short prompt and shrink what was already built. False if already compact."""
        if self.compact:
            return False
        self.compact = True
        if not self._fixed_system:
            self._system = self._build_system()
        for m in reversed(self.conversation):    # adapters send the context of the last user message only
            if m.role == "user":
                ctx = m.meta.get("context") if m.meta else None
                if ctx:
                    m.meta["context"] = prompt_mod.trim_context(ctx)
                break
        return True

    @staticmethod
    def _request_too_large(error_text: str) -> bool:
        t = (error_text or "").lower()
        return (bool(re.search(r"\b(?:http\s*)?413\b", t)) or "too large" in t or "too long" in t
                or "reduce your message size" in t or "context length" in t or "maximum context" in t)

    _IMAGE_REFUSED_RE = re.compile(r"image|vision|multimodal|input type|content type|must be a string", re.I)

    def _drop_images(self) -> bool:
        """Clear the attached pictures from the whole conversation (the thumbnails stay); True if any were there."""
        parts = [p for m in self.conversation for p in m.parts if isinstance(p, ImagePart) and p.b64]
        for p in parts:
            p.b64 = ""
        return bool(parts)

    def _stream(self, tools, cancel, on_delta=_UNSET):
        """Every model call goes through here, so one 'request too large' can retry compactly."""
        delta = self.cb.on_text_delta if on_delta is _UNSET else on_delta
        try:
            return self.provider.stream(self.system_prompt, self.conversation, tools, on_delta=delta, cancel=cancel)
        except ProviderError as e:
            if self._request_too_large(str(e)) and self.go_compact():
                self._status("The prompt was too large for this model; retrying with a shorter one…")
                if tools:
                    tools = self._tools()
                return self.provider.stream(self.system_prompt, self.conversation, tools, on_delta=delta, cancel=cancel)
            if (self._IMAGE_REFUSED_RE.search(str(e)) and not getattr(e, "streamed", False) and self._drop_images()):
                # an OpenAI-compatible server with a text-only model (Mistral's Ministral, Groq's gpt-oss) rejects
                # the picture: the adapter cannot know the model, so the request goes again without it
                self._images_refused = True
                self._status("This model does not take pictures; sending the request without it…")
                return self.provider.stream(self.system_prompt, self.conversation, tools, on_delta=delta, cancel=cancel)
            raise

    def _asked(self, user_text: str, result: "TurnResult") -> "TurnResult":
        """The turn ended with a question to the user: their answer is looked up together with this request."""
        self._awaiting_answer = ((getattr(self, "_answering", "") or "") + "\n" + (user_text or "")).strip()[-600:]
        return result

    def _tools(self):
        text = getattr(self, "_turn_text", "") or ""
        specs = tool_specs(self.config.allow_python,
                           self.config.vision and getattr(self.provider, "supports_vision", False),
                           tables=bool(self.tables), compact=self.compact, edition=self.config.edition,
                           mutation=(mentions_mutation(" ".join(list(getattr(self, "_prior_texts", []))[-3:] + [text]))
                                     or "mutation_effect" in self._tools_used())
                           and os.environ.get("PELLAEON_MUTATION", "on") != "off",
                           structures=(mentions_structures(text) or "find_structures" in self._tools_used())
                           and os.environ.get("PELLAEON_STRUCTURES", "on") != "off",
                           snow=bool(_SNOW_RE.search(" ".join(list(getattr(self, "_prior_texts", []))[-2:] + [text])))
                           or bool(getattr(self.executor, "snowing", lambda: False)()),   # "turn that off", later
                           variant=self.config.prompt_variant)
        env = os.environ.get("PELLAEON_SHORTLIST", "")
        if (self.config.shortlist_tools and env != "off") or env == "on":
            # the two previous requests count too (_prior_texts already ends with this one): "now for chain B"
            recent = " ".join(list(getattr(self, "_prior_texts", []))[-3:] + [text])
            specs = shortlist(specs, recent, self._tools_used())
        if switched_on("segments") and self.config.edition == "chimerax" and hasattr(self.executor, "residue_groups"):
            from .tools import RESIDUE_GROUPS
            specs = specs + [RESIDUE_GROUPS]
        return specs

    def _tools_used(self) -> set:
        used = set()
        for m in self.conversation[-40:]:
            for c in (m.tool_calls() if hasattr(m, "tool_calls") else []):
                used.add(c.name)
        return used

    # ------------------------------------------------------------ public
    @property
    def system_prompt(self) -> str:
        if self.summary:
            return self._system + "\n\nEarlier in this conversation (summary):\n" + self.summary
        return self._system

    def start_at_user_turn(self) -> None:
        """Archive messages before the first user message: a chat saved by 0.2.15 or earlier can open with a tool
        call, which Gemini refuses on every request (HTTP 400)."""
        i = next((k for k, m in enumerate(self.conversation) if m.role == "user"), len(self.conversation))
        if i:
            self.archived.extend(self.conversation[:i])
            self.conversation = self.conversation[i:]

    def reset(self) -> None:
        self.conversation = []
        self.archived = []
        self.summary = ""
        self._verified_accessions = set()
        self._user_text_upper = ""
        # what the last chat asked and ran is not this chat's: an old "mutate ..." excused a garbled sequence copy
        self._prior_texts = []
        self._awaiting_answer = ""
        self._turn_text = ""
        self._seq_refused = set()
        self.script_runs = []
        self.unsourced_log = []

    def run_turn(self, user_text: str, cancel: Optional[threading.Event] = None,
                 images: Optional[List[ImagePart]] = None) -> TurnResult:
        cancel = cancel or threading.Event()
        images = [p for p in (images or []) if p.b64]
        images_note = ""        # said in the reply when the pictures could not be sent
        self._images_refused = False
        self._cancel = cancel      # seen by the batches and lookups of this turn (a re-run from the panel has none)
        start_len = len(self.conversation)
        usage = Usage()
        self._disp_colored = None          # a model Pellaeon colored by displacement in this turn
        try:
            self._status("Thinking…")
            self._failed_this_turn = set()
            self._chain_names_said = set()   # chain-name lines already given this turn (core.chainnames)
            self._seq_refused = set()     # sequences refused once this turn (sequence copy check)
            self._failed_errors = {}
            self._absent_this_turn = []
            self._nothing_to_run = False
            self._ran_this_turn = []
            self._cmds_this_turn = 0
            if self.learned is not None:
                self.learned.start_turn()
                if looks_like_complaint(user_text):
                    self.learned.revoke_recent()   # what the previous turn "learned" led to this complaint
            self._contacts_runs = {}
            self._turn_text = user_text
            self._offers = []
            self._typed_said = set()
            self._turn_start_len = len(self.conversation)
            self._coloring_sources = []
            self._windows_this_turn = []
            self._overlay_done = ""
            # "it" is only ambiguous when nothing was opened or named in the last two requests
            prior = list(getattr(self, "_prior_texts", []))[-2:]
            since = (getattr(self, "_turn_starts", []) or [0.0])[-2:][0]
            opened_recently = any(first_word(str(j.get("command", ""))) == "open" and j.get("ok") and float(j.get("ts", 0)) >= since
                                  for j in self.journal[-60:])
            self._no_recent_focus = not opened_recently and not any(_WHICH_NAMED_RE.search(t) or "#" in t for t in prior)
            self._prior_texts = (list(getattr(self, "_prior_texts", [])) + [user_text])[-4:]
            self._turn_starts = (list(getattr(self, "_turn_starts", [])) + [time.time()])[-4:]
            self._impossible_ask = bool(_IMPOSSIBLE_RE.search(user_text)) and not _SAVE_WANTED_RE.search(user_text)
            # the whole request is the impossible thing: then nothing the model runs can be right
            self._impossible_only = self._impossible_ask and not _ACTION_RE.search(user_text)
            self._question_only = question_only(user_text)
            self._dont_run = bool(_DONT_RUN_RE.search(user_text))
            self._failed_opens = set()
            self._ambiguous_fired = False
            self._dispatched_this_turn = set()
            self._turn_start_index = start_len
            self._user_text_upper += " " + user_text.upper()
            self._turn_text = user_text
            self._offers = []
            self._typed_said = set()
            self._turn_start_len = len(self.conversation)
            self._checkpointed = False      # the restore point for undo is recorded before the first change (_ensure_checkpoint)
            self._manual = {}
            if hasattr(self.executor, "begin_turn"):
                try:   # what the user did by hand since the last request (awareness.py)
                    self._manual = self.executor.begin_turn() or {}
                    self._in_turn = True
                except Exception:  # noqa: BLE001
                    self._manual = {}
                now = time.time()
                if self.learned is not None and any(first_word(str(t.get("command", ""))) == "undo" and t.get("ok", True)
                                                    for t in self._manual.get("typed") or []):
                    self.learned.revoke_recent()   # the user undid by hand what the last turn did
                for t in self._manual.get("typed") or []:
                    self.journal.append({"ts": float(t.get("ts", now)), "origin": "typed", "command": t.get("command", ""),
                                         "ok": bool(t.get("ok", True)), "noop": False, "error": ""})
                # what the user coloured by hand is part of what the colours mean (the legend and the colour note)
                self._note_colorings([str(t.get("command", "")) for t in self._manual.get("typed") or [] if t.get("ok", True)])
                prev_start = (list(getattr(self, "_turn_starts", [])) or [0.0])[-2:][0]
                if any(j.get("origin") != "typed" and _ANIMATES_RE.match(str(j.get("command", "")))
                       and float(j.get("ts", 0)) >= prev_start for j in self.journal[-60:]):
                    self._manual.pop("view", None)       # a roll/rock/movie Pellaeon started keeps moving the camera
                sel_now = ((self._manual.get("selection") or {}).get("now") or "none") != "none"
                if sel_now or any(self._manual.get(k) for k in ("opened", "shown", "hidden", "typed", "moved_models")):
                    self._no_recent_focus = False    # what the user just did by hand is the focus
            context = self._build_context(user_text)
            if images:
                # one line after the context blocks, before the request; nothing else in the prompt changes
                what = "%d image%s" % (len(images), "" if len(images) == 1 else "s")
                if getattr(self.provider, "supports_vision", False):
                    context += "\n\nThe user attached %s." % what
                else:
                    context += "\n\nThe user attached %s, but this model cannot see images; %s not sent." % (
                        what, "it was" if len(images) == 1 else "they were")
                    images_note = NO_VISION_NOTE if len(images) == 1 else NO_VISION_NOTE.replace("the picture was", "the pictures were")
                    for p in images:
                        p.b64 = ""      # the thumbnail stays for the transcript; no adapter sends an empty image
            self.conversation.append(Message.user(user_text, context, images))
            if self.config.edition == "chimerax" and _WHY_RE.search(user_text) and hasattr(self.executor, "residue_provenance"):
                # "why is this red?": measured from the journal and the session, answered directly when the residue is unambiguous
                target = self._why_target(user_text)
                if target:
                    call = ToolCall(new_id(), "explain_residue", {"residue": target})
                    self.conversation.append(Message("assistant", [call]))
                    res, payload = self._dispatch(call)
                    self.conversation.append(Message.tool_results([res]))
                    if isinstance(payload, dict) and not payload.get("error"):
                        text = self._explain_text(payload)
                        self.conversation.append(Message.assistant(text))
                        return TurnResult(text, len(self.conversation) - start_len, Usage(0, 0))
            self._route = None
            if self.config.guards and not switched_off("route") and hasattr(self.executor, "spec_numbers"):
                # a question with a computed answer: Pellaeon makes the call and hands the model the result and the
                # sentence that states it, before the model's first word. "Give its residue number." after the
                # question only says how to answer.
                from . import questions as _q
                asked = user_text if self._question_only else _q.question_part(user_text, question_only)
                if asked:
                    self._prefetch_route(asked)
            if self.config.guards and not switched_off("dispcolor") and self._route is None:
                self._prefetch_displacement_color(user_text)
            if (self.config.edition == "chimerax" and self._question_only and hasattr(self.executor, "residue_provenance")
                    and self._route is None
                    and _RES_Q_RE.search(user_text) and not _WHY_RE.search(user_text)
                    and os.environ.get("PELLAEON_RESIDUE_ENV", "on") != "off"):
                # "is residue 30 buried?", "what does His87 touch?": measured first, then the model answers from it
                self._prefetch_name = ""
                target = self._residue_question_target(user_text)
                if target:
                    call = ToolCall(new_id(), "explain_residue", {"residue": target})
                    self.conversation.append(Message("assistant", [call]))
                    res, _payload = self._dispatch(call)
                    self.conversation.append(Message.tool_results([res]))
                    got = str((_payload or {}).get("residue", "")).split(" ")[0].upper() if isinstance(_payload, dict) else ""
                    if (isinstance(_payload, dict) and _payload.get("error")) or (self._prefetch_name and got != self._prefetch_name):
                        # "Arg175" but residue 175 here is something else (UniProt vs structure numbering): leave it to the model
                        del self.conversation[-2:]
            if self.config.edition == "chimerax" and _TIDY_RE.search(user_text) and hasattr(self.executor, "label_layout"):
                # a complaint about labels is measured and fixed directly; the model then reports what happened
                call = ToolCall(new_id(), "tidy_labels", {})
                self.conversation.append(Message("assistant", [call]))
                res, payload = self._dispatch(call)
                self.conversation.append(Message.tool_results([res]))
                only_labels = not re.search(r"\b(and|then|also|color|show|hide|open|select)\b", user_text, re.I)
                if only_labels and isinstance(payload, dict):
                    if payload.get("error"):
                        text = "I could not tidy the labels: %s" % payload["error"]
                    else:
                        text = "Tidied %d labels: %d moved to a free spot, %d removed because they could not fit%s." % (
                            payload.get("labels", 0), payload.get("moved", 0), payload.get("removed", 0),
                            (" (" + ", ".join(payload.get("removed_labels", [])[:12]) + ")") if payload.get("removed") else "")
                        if payload.get("removed"):
                            text += " Ask for specific residues to label them again."
                    self.conversation.append(Message.assistant(text))
                    self._save_hook() if hasattr(self, "_save_hook") else None
                    return TurnResult(text, len(self.conversation) - start_len, Usage(0, 0))
            tools = self._tools()
            outcome = self._loop(tools, cancel, usage)
            if outcome.get("asked"):
                self.total_usage.add(usage)
                return self._asked(user_text, TurnResult(self._last_assistant_text(), len(self.conversation) - start_len, usage, asked_user=True))
            asked_in_text = self._text_since(start_len)
            if getattr(self, "_ambiguous_fired", False) and asked_in_text.rstrip().endswith("?") and not self._commands_ran_since(start_len):
                # the ambiguity guard told the model to ask; it asked in plain text instead of calling ask_user.
                # Deliver it as the question it is, so the panel shows it as one and waits for the answer.
                if self.cb.on_ask_user:
                    self.cb.on_ask_user(asked_in_text, [])
                self.total_usage.add(usage)
                return self._asked(user_text, TurnResult(asked_in_text, len(self.conversation) - start_len, usage, asked_user=True))
            for attempt in range(2):
                nudge = None
                last_ctx = context
                # not for a request ChimeraX cannot fulfil: pushing the model to "do it now" there
                # makes it invent an unrelated action (a view reset, a publication preset)
                if (self.config.nudge_on_no_action and not self._impossible_ask and not looks_like_action_request(user_text)
                        and outcome.get("called_tool") and outcome.get("ended_after_error")):
                    # a question whose tool call failed: the model explained the error and stopped ("the atoms are
                    # named OE1 and OE2 ... let me know"). Retrying is what was asked; an action is not invented,
                    # because it already chose a tool
                    nudge = NUDGE_AFTER_ERROR_QUESTION
                elif self.config.nudge_on_no_action and looks_like_action_request(user_text) and not self._impossible_ask:
                    ran = self._commands_since(start_len)
                    if not outcome.get("called_tool") and _WHICH_MODEL_RE.search(self._last_assistant_text()) and self._one_model_open():
                        nudge = NUDGE_ONE_MODEL   # asked which model although only one is open
                    elif not outcome.get("called_tool") and not self._tool_called_since(start_len, "tidy_labels"):
                        nudge = NUDGE          # words but no action
                    elif outcome.get("ended_after_error"):
                        nudge = NUDGE_AFTER_ERROR   # gave up after a failed command
                    elif (_SAVE_CLAIM_RE.search(self._last_assistant_text() or "")
                          and not _SAVE_DENIED_RE.search(self._last_assistant_text() or "")
                          and not any(first_word(c) in ("save", "movie") for c in ran)
                          and not self._tool_called_since(start_len, "save_figure")):
                        # "opne 2gbp, hid the ions, and safe a pic": it replied "saved the picture to your desktop"
                        nudge = NUDGE_SAVE_CLAIM
                    elif (_ONLY_RE.search(user_text) if switched_off("only") or self.config.edition == "chimera" else only_means_hide_the_rest(user_text, ran)) \
                            and not any((_HIDE_RE_CHIMERA if self.config.edition == "chimera" else _HIDE_RE).match(c) for c in ran):
                        if self.config.edition == "chimera":
                            nudge = NUDGE_ONLY_CHIMERA
                        elif switched_off("only") or not self._show_only_what_was_shown():
                            nudge = NUDGE_ONLY
                    elif not switched_off("only") and self.config.edition != "chimera" and only_atoms_rest_kept(user_text) \
                            and not any(_HIDE_RE.match(c) for c in ran):
                        self._show_only_what_was_shown(target="a")   # hide the other atoms; the cartoon stays
                    elif _AA_TYPE_RE.search(user_text) and ran and not any(_AA_CLASS_RE.search(c) for c in ran) \
                            and not any(_MLP_RAN_RE.match(c) for c in ran) and not self._mentions_table(user_text):
                        nudge = NUDGE_AA       # residue-type coloring done with a wrong built-in scheme
                    elif _TIDY_RE.search(user_text) and not self._tool_called_since(start_len, "tidy_labels") and self.config.edition == "chimerax":
                        nudge = NUDGE_TIDY
                    elif _LOOK_RE.search(user_text) and self.config.vision and getattr(self.provider, "supports_vision", False) \
                            and not self._tool_called_since(start_len, "look_at_view"):
                        nudge = NUDGE_LOOK
                    elif _WHY_RE.search(user_text) and not self._tool_called_since(start_len, "explain_residue") and self.config.edition == "chimerax":
                        nudge = NUDGE_WHY
                    elif (self.config.edition == "chimerax" and asks_identity(user_text)
                          and not self._tool_called_since(start_len, "sequence_identity")):
                        nudge = NUDGE_SEQID
                    elif (self.config.edition == "chimerax" and _CLOSE_WIN_RE.search(user_text)
                          and not self._tool_called_since(start_len, "close_windows")):
                        nudge = NUDGE_CLOSEWIN
                    elif (self.config.edition == "chimerax" and _UNDO_RE.search(user_text)
                          and not self._tool_called_since(start_len, "undo_last_request")):
                        nudge = NUDGE_UNDO
                    elif _ANNOT_RE.search(user_text) and not _PAE_ASK_RE.search(user_text) \
                            and not self._tool_called_since(start_len, "annotate") \
                            and not (self._tool_called_since(start_len, "protein_features") and ran):
                        # variants/domains asked for and neither route taken. Fetching the features and
                        # coloring them by hand is the other correct route: asked to color the transmembrane
                        # helices, a model that had done exactly that was nudged here and went on to annotate
                        # "disease" and "variant" nobody asked for, scattering nine labels over the figure.
                        nudge = NUDGE_ANNOTATE
                    elif _NAMED_GROUP_RE.search(user_text) and ran and any(_NUMERIC_SPEC_RE.search(c) for c in ran) \
                            and not any(_NAMED_SPEC_RE.search(c) for c in ran) and not re.search(r"\b\d{2,}\b", user_text):
                        nudge = NUDGE_NAMED     # heme/ATP/water addressed by invented residue numbers
                if not nudge:
                    break
                if attempt == 1 and not _ANNOUNCE_RE.search(self._last_assistant_text()) and not outcome.get("ended_after_error"):
                    break  # second try only when the model keeps announcing instead of acting, or failed again
                self.nudges_sent = list(getattr(self, "nudges_sent", [])) + [next((k for k, v in globals().items() if k.startswith("NUDGE") and v is nudge), "other")]
                self.conversation.append(Message.user(nudge, self._refreshed_context(last_ctx)))
                outcome = self._loop(tools, cancel, usage)
                if outcome.get("asked"):
                    self.total_usage.add(usage)
                    return self._asked(user_text, TurnResult(self._last_assistant_text(), len(self.conversation) - start_len, usage, asked_user=True))
                if outcome.get("asked"):
                    self.total_usage.add(usage)
                    return self._asked(user_text, TurnResult(self._last_assistant_text(), len(self.conversation) - start_len, usage, asked_user=True))
            if self.config.nudge_on_no_action and looks_like_action_request(user_text) and not outcome.get("asked") \
                    and not self._commands_since(start_len) and not any(c.name != "run_commands" for c in self._tool_calls_since(start_len)) \
                    and not self._impossible_ask and not getattr(self, "_dont_run", False) \
                    and self._fallback_wanted(self._text_since(start_len)):
                # only for a model that meant to act and could not make a tool call. It used to fire on any
                # words-only turn and replaced correct answers ("ChimeraX cannot send email") with "Nothing ran."
                self._commands_only_fallback(user_text, context, cancel, usage)
            self._canned_fallbacks(user_text, start_len)
            self._require_facts(start_len, user_text)
            self._require_position_letters(start_len, cancel, usage)
            self._require_extreme_support(start_len, user_text, cancel, usage)
            self._state_the_facts(start_len, cancel, usage)
            self._log_unsourced(start_len, user_text)
            self.total_usage.add(usage)
            self._maybe_compact()
            final = self._last_assistant_text()
            if not switched_off("apply") and looks_like_howto_question(user_text) \
                    and not self._ran_commands_since(start_len):
                from .recovery import commands_in_explanation
                self._offer_commands(commands_in_explanation(final, self._known_commands()))
            if self._images_refused and not images_note:
                images_note = NO_VISION_NOTE if len(images) <= 1 else NO_VISION_NOTE.replace("the picture was", "the pictures were")
            if images_note:
                final = images_note + "\n\n" + final if final else images_note
            return TurnResult(final, len(self.conversation) - start_len, usage, offered=list(self._offers))
        except (TurnCancelled, Cancelled):
            self._close_dangling_tool_calls("Cancelled by the user before this tool ran.")
            self.conversation.append(Message.assistant("(stopped)"))
            return TurnResult("(stopped)", len(self.conversation) - start_len, usage, error="cancelled")
        except ProviderError as e:
            self.conversation.append(Message.assistant("Error: %s" % e))
            return TurnResult(str(e), len(self.conversation) - start_len, usage, error=str(e))
        except Exception as e:  # never let the worker die silently
            tb = traceback.format_exc()
            self._close_dangling_tool_calls("Tool did not run: %s" % e)
            self.conversation.append(Message.assistant("Unexpected error: %s" % e))
            return TurnResult("Unexpected error: %s" % e, len(self.conversation) - start_len, usage, error=tb)
        finally:
            self._status("")
            self._cancel = None
            self._disp_colored = None   # a re-run of a color command after the turn is not dropped
            self._end_request()
            if getattr(self, "_in_turn", False):
                self._in_turn = False
                try:
                    self.executor.end_turn()
                except Exception:  # noqa: BLE001
                    pass

    def run_direct(self, label: str, fn, turn_text: str = ""):
        """Run `fn` as a request of its own, outside a model turn: a tool chosen on a result card, a batch run again
        from the transcript. It gets run_turn's checkpoint bookkeeping, so a restore point named `label` is recorded
        before its first change and what it changed is kept for undo when it ends. `turn_text` is '' by default: the
        user chose the call, nothing was asked for in words."""
        self._turn_text = turn_text
        self._checkpoint_label = label
        self._checkpointed = False
        try:
            return fn()
        finally:
            self._end_request()

    def _end_request(self) -> None:
        """A request has ended: nothing records a restore point until the next one, and what this one changed is
        kept for undo_last_request. Bookkeeping must never break a turn."""
        self._checkpointed = True
        self._checkpoint_label = ""
        if self.config.edition == "chimerax" and hasattr(self.executor, "finish_request"):
            try:
                self.executor.finish_request()
            except Exception:  # noqa: BLE001
                pass

    def _loop(self, tools, cancel: threading.Event, usage: Usage) -> Dict[str, bool]:
        """Model -> tools -> model ... until a reply without tool calls. Returns flags."""
        consecutive_errors = 0
        called_tool = False
        last_round_failed = False
        for _round in range(self.config.max_tool_rounds + 1):
            if cancel.is_set():
                raise TurnCancelled()
            reply, u = self._stream(tools, cancel)
            usage.add(u)
            if not reply.text().strip() and not reply.tool_calls():
                # empty answer (small local models do this occasionally): ask once more,
                # with thinking switched on for Ollama models, which reliably fixes it
                self._status("Empty answer, retrying…")
                opts = getattr(self.provider, "options", None)
                restore = None
                can_think = True
                try:
                    caps = self.provider.capabilities() if hasattr(self.provider, "capabilities") else None
                    if switched_off("empty2"):
                        can_think = caps is None or "thinking" in caps     # the old decision, unchanged
                    else:
                        can_think = not caps or "thinking" in caps   # unknown capabilities ([] after a failed /api/show): assume it can
                except Exception:  # noqa: BLE001
                    pass
                if getattr(self.provider, "name", "") == "ollama" and isinstance(opts, dict) and can_think:
                    restore = opts.get("think", None)
                    opts["think"] = True
                # a model with no thinking mode gets the same form again and is empty again;
                # without the tool definitions it answers in words, and command lines written in
                # them still run through the text recovery below
                plain = getattr(self.provider, "name", "") == "ollama" and not can_think and not switched_off("empty2")
                if plain:
                    self.empty_fallbacks = getattr(self, "empty_fallbacks", 0) + 1
                try:
                    reply, u = self._stream([] if plain else tools, cancel)
                finally:
                    if isinstance(opts, dict) and getattr(self.provider, "name", "") == "ollama":
                        if restore is None:
                            opts.pop("think", None)
                        else:
                            opts["think"] = restore
                usage.add(u)
                if not reply.text().strip() and not reply.tool_calls():
                    reply = Message.assistant(EMPTY_TWICE)
            calls = reply.tool_calls()
            if not calls and not reply.meta.get("truncated"):
                # a tool call written as text (small models do this): run what was clearly meant, through the same gate
                # (never from a reply cut off at the token cap: its batch may be incomplete)
                from .recovery import parse_textual_tool_call
                cmds = parse_textual_tool_call(reply.text(), self._known_commands())
                if cmds and not switched_off("apply") and looks_like_howto_question(getattr(self, "_turn_text", "")):
                    # a how-to question: the commands are offered with an Apply button, not run
                    self._offer_commands(cmds)
                    cmds = []
                if cmds:
                    call = ToolCall(new_id(), "run_commands", {"commands": cmds})
                    reply = Message("assistant", [TextPart(reply.text()), call])
                    calls = [call]
                    self.recovered_calls += 1
            self.conversation.append(reply)
            if not calls:
                return {"called_tool": called_tool, "asked": False, "ended_after_error": last_round_failed}
            results: List[ToolResult] = []
            asked = False
            cap_hit = False
            any_error = cmd_error = False
            try:
                for call in calls:
                    if asked:
                        results.append(ToolResult(call.id, call.name, "Not run: waiting for the user's answer first.", is_error=True))
                        continue
                    if cancel.is_set():
                        raise TurnCancelled()
                    if call.name == "ask_user":
                        q = str(call.args.get("question", "")).strip()
                        opts = [str(o) for o in (call.args.get("options") or [])]
                        if self.cb.on_ask_user:
                            self.cb.on_ask_user(q, opts)
                        results.append(ToolResult(call.id, call.name, "Question shown to the user; wait for their answer."))
                        asked = True
                        continue
                    called_tool = True
                    if call.name == "run_commands" and not switched_off("cmdcap"):
                        from .recovery import split_joined
                        raw = call.args.get("commands")
                        raw = [raw] if isinstance(raw, str) else (list(raw) if isinstance(raw, (list, tuple)) else [])
                        try:
                            batch = split_joined([str(c) for c in raw])
                        except Exception:  # noqa: BLE001  (malformed arguments: the dispatch reports them)
                            batch = [str(c) for c in raw]
                        room = MAX_COMMANDS_PER_TURN - self._cmds_this_turn
                        if room <= 0:
                            cap_hit = True
                            results.append(ToolResult(call.id, call.name, "Not run: the limit of %d commands for one "
                                                      "request is reached." % MAX_COMMANDS_PER_TURN, is_error=True))
                            continue
                        if len(batch) > room:
                            call.args["commands"] = batch[:room]
                            cap_hit = True
                        self._cmds_this_turn += min(len(batch), room)
                    res, payload = self._dispatch(call)
                    any_error = any_error or res.is_error
                    cmd_error = cmd_error or (res.is_error and call.name == "run_commands")
                    results.append(res)
            except (TurnCancelled, Cancelled):
                done = {r.call_id for r in results}
                results += [ToolResult(c.id, c.name, "Cancelled by the user before this tool ran.", is_error=True)
                            for c in calls if c.id not in done]
                self.conversation.append(Message.tool_results(results))
                raise
            self.conversation.append(Message.tool_results(results))
            if cap_hit:
                self.command_caps = getattr(self, "command_caps", 0) + 1
                self.conversation.append(Message.assistant(CAP_REPLY))
                return {"called_tool": True, "asked": False}
            # "run the corrected command now" fits a failed ChimeraX command. After an analysis tool reported that
            # something is unavailable (no OPM entry), it made the model invent a fix: `turn y 180`, called done.
            last_round_failed = cmd_error
            if asked:
                return {"called_tool": called_tool, "asked": True}
            if any_error:
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    self.conversation.append(Message.user(
                        "(system) Several attempts failed. Stop trying; explain briefly what failed and ask the user how to proceed."))
                    reply, u = self._stream([], cancel)
                    usage.add(u)
                    self.conversation.append(reply)
                    if not reply.text().strip():
                        last = self.executor.get_state().get("last_error", "") if hasattr(self.executor, "get_state") else ""
                        self.conversation.append(Message.assistant(
                            "I could not complete this request after several attempts. Last error: %s" % (last or "unknown")))
                    return {"called_tool": True, "asked": False}
            else:
                consecutive_errors = 0
        self.conversation.append(Message.assistant("I stopped after too many steps. Tell me how you'd like to continue."))
        return {"called_tool": called_tool, "asked": False}

    def answer_question(self, answer: str, cancel: Optional[threading.Event] = None) -> TurnResult:
        """Continue after an ask_user: the answer is just the next user turn."""
        return self.run_turn(answer, cancel)

    # ------------------------------------------------------------ internals
    def _status(self, msg: str) -> None:
        if self.cb.on_status:
            self.cb.on_status(msg)

    def _check_cancel(self) -> None:
        """Stop here when the user pressed Stop: called by a tool between its lookups and its first change."""
        cancel = getattr(self, "_cancel", None)
        if cancel is not None and cancel.is_set():
            raise TurnCancelled()

    def _ensure_checkpoint(self) -> None:
        """A restore point for undo_last_request, recorded once per request, right before its first command or tool
        that changes something; a question answered with `info` records none. When no copy of the session could be
        saved, the panel is told before the change that undo will only close the models the request opens."""
        if getattr(self, "_checkpointed", True) or self.config.edition != "chimerax" or not hasattr(self.executor, "checkpoint_request"):
            return
        self._checkpointed = True
        try:   # bookkeeping must never break a turn
            cp = self.executor.checkpoint_request(getattr(self, "_turn_text", "") or getattr(self, "_checkpoint_label", "") or "")
        except Exception:  # noqa: BLE001
            return
        if not isinstance(cp, dict) or cp.get("quiet") or not self.cb.on_recovery:
            return
        reason = ("the session could not be saved (%s)" % cp["save_error"]) if cp.get("save_error") else \
            (cp.get("cap_reason") if cp.get("capped") else "")
        if reason:
            self.cb.on_recovery({"covers": "models", "reason": reason, "request": cp.get("request", "")})

    def _run_executor_commands(self, commands: List[str], ignore_stop: bool = False) -> List[Dict[str, Any]]:
        """executor.run_commands with this turn's cancel event, so a batch stops after the command that is
        running when Stop is pressed. Executors without a `cancel` parameter run the batch whole. `ignore_stop`:
        the batch runs whole even after Stop (closing a helper model Pellaeon opened)."""
        cancel = None if ignore_stop else getattr(self, "_cancel", None)
        takes = getattr(self, "_executor_takes_cancel", None)
        if takes is None:
            import inspect
            try:
                takes = "cancel" in inspect.signature(self.executor.run_commands).parameters
            except (TypeError, ValueError):
                takes = False
            self._executor_takes_cancel = takes
        if cancel is not None and takes:
            return self.executor.run_commands(commands, cancel=cancel)
        return self.executor.run_commands(commands)

    _ABSENCE_WORDS_RE = re.compile(r"\b(absent|missing|not (present|found|exist|in)|does ?n[o']t exist|no such|no residue|is not part)\b", re.I)
    _CLAIMS_CHANGE_RE = re.compile(r"\b(I have|I've|I) (hidden|shown|displayed|isolated|colou?red|updated the (view|display)|changed the (view|display))\b", re.I)

    def _fact_notes(self) -> List[str]:
        """What the executor established this turn and the reply does not carry: a residue the request asked for is
        absent (the selection was left alone), and a batch Pellaeon declined to run did not change anything."""
        absent = list(dict.fromkeys(getattr(self, "_absent_this_turn", []) or []))
        reply = self._last_assistant_text()
        notes = []
        if absent and not self._ABSENCE_WORDS_RE.search(reply):
            specs = ", ".join(c.split(None, 1)[1].split()[0] if len(c.split()) > 1 else c for c in absent)
            notes.append("%s is not in this structure; the selection was left as it was." % specs)
        if getattr(self, "_nothing_to_run", False) and self._CLAIMS_CHANGE_RE.search(reply) \
                and not any(first_word(c) in ("hide", "show", "color", "colour", "cartoon", "surface", "style") for c in self._ran_this_turn):
            notes.append("Nothing was changed on screen: those commands were outside the request and did not run.")
        elif str(getattr(self, "_last_visible", "") or "").startswith("No visible change") and self._CLAIMS_CHANGE_RE.search(reply) \
                and getattr(self, "_last_visible_turn", None) == getattr(self, "_turn_text", None):
            notes.append("Nothing visible changed on screen: " + str(self._last_visible)[len("No visible change"):].strip(": ."))
        return notes

    def _require_position_letters(self, start_len: int, cancel=None, usage=None) -> None:
        """A question about positions in a typed sequence, whose letters Pellaeon computed and gave the model: a reply
        that does not state those letters is sent back once, without showing the retry; if the letters are still not
        there, the reply becomes the computed statement. A model can state other letters with the
        right ones in front of it. Turns that ran commands are left alone."""
        answers = getattr(self, "_position_answers", None) or []
        spans = getattr(self, "_position_spans", None) or []
        self._position_answers, self._position_spans = [], []
        if not answers or any(c.name == "run_commands" for c in self._tool_calls_since(start_len)):
            return
        target = next((m for m in reversed(self.conversation[start_len:]) if m.role == "assistant" and m.text().strip()), None)
        if target is None:
            return
        missing = seqtools.letters_missing(target.text(), answers)
        if not missing:
            if self._states_letters(target.text(), answers):
                self._show_computed(start_len, target, spans)
            return
        stated = "; ".join("%s %s %s" % (w, "is" if len(l) == 1 or w.startswith("position ") else "are", l) for w, l, _k in answers)
        self.position_corrections = getattr(self, "position_corrections", 0) + 1
        fixed = ""
        if cancel is not None and usage is not None:
            self.conversation.append(Message.user(
                "(system) Your reply does not give the letters Pellaeon computed from the typed sequence: %s. "
                "Rewrite your reply as a sentence with exactly these letters, say which numbering it uses%s, and add "
                "nothing you counted yourself." % (stated, "" if "counting from" in stated else " (counting from 1)")))
            try:
                reply, u = self._stream([], cancel, on_delta=None)
            except (TurnCancelled, Cancelled):
                self.conversation.pop()
                raise
            except Exception:  # noqa: BLE001
                reply, u = None, None
            self.conversation.pop()
            if reply is not None and reply.text().strip():
                usage.add(u)
                if not seqtools.letters_missing(reply.text(), answers):
                    fixed = reply.text().strip()
        if not fixed:
            fixed = "In the sequence you typed, %s%s. Pellaeon computed this from the letters you typed." % (
                stated, "" if "counting from" in stated else " (counting from 1)")
        done = False       # the wrong reply is replaced, not kept beside the right one
        for p in target.parts:
            if isinstance(p, TextPart):
                p.text = "" if done else fixed
                done = True
        self._show_computed(start_len, target, spans)

    @staticmethod
    def _states_letters(reply: str, answers) -> bool:
        """The reply quotes at least one computed answer outright (a reply with no letters at all gets no card)."""
        flat = re.sub(r"[^A-Za-z]", "", re.sub(r"(?<=[A-Z])[-\u2013 ](?=[A-Z](?![a-z]))", "", reply or ""))
        return any(len(l) > 1 and l in flat for _w, l, _k in answers) or any(
            len(l) == 1 and re.search(r"(?<![A-Za-z])%s(?![A-Za-z])" % re.escape(l), reply or "") for _w, l, _k in answers)

    def _show_computed(self, start_len: int, target, spans) -> None:
        """The reply gives letters Pellaeon computed from the typed sequence and handed over in a note, with no tool
        call to show for it: record the computation on the reply (so a reloaded chat shows it too) and tell the panel."""
        if not spans or any(c.name == "sequence_positions" for c in self._tool_calls_since(start_len)):
            return
        for seq, start, end in spans[:4]:
            try:
                payload = self._sequence_positions({"sequence": seq, "start": start, "end": end})
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(payload, dict) or "error" in payload or "sequences" in payload:
                continue
            payload["source"] = "the sequence you typed"
            args = {"sequence": seq, "start": start, "end": end}
            target.meta.setdefault("computed", []).append({"name": "sequence_positions", "args": args, "content": payload})
            if self.cb.on_computed:
                try:
                    self.cb.on_computed("sequence_positions", args, payload)
                except Exception:  # noqa: BLE001
                    pass

    def _show_only_what_was_shown(self, target: str = "acs") -> bool:
        """The request says 'only' and the model showed the part without hiding the rest. Nothing needs deciding:
        Pellaeon hides the structure and shows that part again. False when the turn showed no part (then the model
        is told, as before)."""
        ran = list(getattr(self, "_ran_this_turn", []))
        shown = [c for c in ran if _SHOW_PART_RE.match(c)]
        models = {m for c in shown for m in re.findall(r"#\d+(?:\.\d+)*", c)}   # the full id: #1.2, not #1 (siblings)
        # every shown part must name its model, and one model only: the hiding is scoped to it. A bare `cartoon` or
        # `show` (the whole structure) cannot be replayed as a part, so then the model is told instead.
        if shown and not models and not any(re.match(r"^\s*(?:show|display|cartoon|ribbon)\s*$", c, re.I) for c in ran):
            # parts written without a model number (`show :GTP atoms`) act on the one structure when only one is
            # open: the hiding is scoped to it (a reminder alone led a model to hide everything it had
            # shown)
            try:
                ms = (self.executor.get_state() or {}).get("models") or []
            except Exception:  # noqa: BLE001
                ms = []
            if len(ms) == 1 and re.fullmatch(r"#\d+", str(ms[0].get("id") or "")):
                models = {str(ms[0]["id"])}
                if all(not re.search(r"#\d", c) for c in shown):
                    out = self.execute_commands(["hide %s target %s" % (str(ms[0]["id"]), target)] + shown, origin="pellaeon")
                    if out.get("ok"):
                        self.only_repairs = getattr(self, "only_repairs", 0) + 1
                        return True
                    return False
        if not shown or len(models) != 1 or any(not re.search(r"#\d", c) for c in shown) \
                or any(re.match(r"^\s*(?:show|display|cartoon|ribbon)\s*$", c, re.I) for c in ran):
            return False
        out = self.execute_commands(["hide %s target %s" % (models.pop(), target)] + shown, origin="pellaeon")
        if not out.get("ok"):
            return False
        self.only_repairs = getattr(self, "only_repairs", 0) + 1
        return True

    def _build_the_one_assembly(self, commands: List[str], results: List[Dict[str, Any]]) -> List[str]:
        """The request asks for the biological assembly and the model ran `sym #1`, which only lists the assemblies.
        When the entry defines exactly one there is nothing to choose: Pellaeon builds it."""
        text = getattr(self, "_turn_text", "") or ""
        if not asks_for_the_assembly(text) or len(results) != len(commands):
            return []
        if any(re.match(r"^\s*sym\b.*\b(assembly|copies|clear)\b", c, re.I) for c in commands + list(getattr(self, "_ran_this_turn", []))):
            return []
        named = set(re.findall(r"(?<![\w/])(#\d+)\b", text))
        for c, r in zip(commands, results):
            m = re.match(r"^\s*sym\s+(#\d+)\s*$", c)
            if not m or not r.get("ok"):
                continue
            if named and m.group(1) not in named:
                continue          # the request is about another model
            listed = set(re.findall(r"sym %s assembly (\w+)" % re.escape(m.group(1)), " ".join(map(str, r.get("info") or []))))
            if len(listed) == 1:
                self.assembly_builds = getattr(self, "assembly_builds", 0) + 1
                return ["sym %s assembly %s" % (m.group(1), listed.pop())]
        return []

    def _route_for(self, text: str):
        from . import questions
        try:
            return questions.route(text, self.executor.get_state())
        except Exception:  # noqa: BLE001  the route must never break a turn
            return None

    def _run_route(self, route) -> Tuple[Any, Any, Any]:
        """(tool result, payload, Answer or None) for a routed call; the rendered sentence travels in the result."""
        call = ToolCall(new_id(), route.tool, dict(route.args))
        res, payload = self._dispatch(call)
        answer = None
        if not res.is_error and isinstance(payload, dict) and "error" not in payload and route.render is not None:
            try:
                answer = route.render(payload)
            except Exception:  # noqa: BLE001
                answer = None
        if answer is not None:
            payload["answer"] = answer.text
            res = ToolResult(res.call_id, res.name, json.dumps(dict({"answer": answer.text}, **{k: v for k, v in payload.items() if k != "answer"}),
                                                              ensure_ascii=False), is_error=False)
        return call, res, payload, answer

    _DISP_COLOR_RE = re.compile(r"^\s*colou?r\s+(?P<tgt>#\d+|the morph)\s+by\s+how\s+(?:far|much)\s+each\s+residue\s+"
                                r"(?:moved|shifted|has moved)\s+(?:from|relative to|compared (?:to|with))\s+(?P<ref>#\d+)\s*[.!]?\s*$", re.I)

    def _prefetch_displacement_color(self, user_text: str) -> None:
        """"Color #6 by how far each residue moved from #1": the comparison is the tool's, with both models named.
        Models wrote `color bfactor #6` instead (a morph's B-factors are zero), so Pellaeon makes the call itself and
        the model reports the result. Only with explicit models (#N, or "the morph" when exactly one is open)."""
        m = self._DISP_COLOR_RE.match(user_text or "")
        if not m:
            return
        try:
            models = (self.executor.get_state() or {}).get("models") or []
        except Exception:  # noqa: BLE001
            return
        ids = {str(x.get("id")) for x in models}
        tgt = m.group("tgt")
        if tgt.lower() == "the morph":
            morphs = [str(x.get("id")) for x in models if str(x.get("name", "")).lower().startswith("morph")]
            if len(morphs) != 1:
                return
            tgt = morphs[0]
        ref = m.group("ref")
        if tgt not in ids or ref not in ids or tgt == ref:
            return
        call = ToolCall(new_id(), "compare_structures", {"reference": ref, "other": tgt})
        try:
            res, payload = self._dispatch(call)
        except (TurnCancelled, Cancelled):
            raise
        except Exception:  # noqa: BLE001
            return
        if res.is_error or not isinstance(payload, dict) or "error" in payload:
            return
        frames = next((int(x.get("frames") or 0) for x in models if str(x.get("id")) == tgt), 0)
        if frames > 1 and payload.get("max_displacement") == 0:
            # the morph stands on its first frame, the reference itself: "how far it moved" is read at its last frame
            try:
                self.executor.run_commands(["coordset %s %d" % (tgt, frames)])
                call = ToolCall(new_id(), "compare_structures", {"reference": ref, "other": tgt})
                res, payload = self._dispatch(call)
            except (TurnCancelled, Cancelled):
                raise
            except Exception:  # noqa: BLE001
                return
            if res.is_error or not isinstance(payload, dict) or "error" in payload:
                return
        self.conversation.append(Message("assistant", [call]))
        self.conversation.append(Message.tool_results([res]))
        self.displacement_prefetches = getattr(self, "displacement_prefetches", 0) + 1
        self._disp_colored = tgt        # set after the call: its own color commands must not be dropped

    def _keep_disp_color(self, commands: List[str], text: str):
        """The request asked only for the displacement coloring and Pellaeon did it (_prefetch_displacement_color).
        A color or key command the model adds afterwards (`color byattribute bfactor #6`) would replace it."""
        if not getattr(self, "_disp_colored", None):
            return commands, [], "keep_disp_color"
        out, notes = [], []
        for c in commands:
            if first_word(c) in ("color", "colour", "key"):
                notes.append("`%s` dropped (%s is already colored by how far each residue moved)" % (c, self._disp_colored))
                continue
            out.append(c)
        return out, notes, "keep_disp_color"

    def _prefetch_route(self, user_text: str) -> None:
        route = self._route_for(user_text)
        if route is None:
            return
        try:
            call, res, payload, answer = self._run_route(route)
        except (TurnCancelled, Cancelled):
            raise
        except Exception:  # noqa: BLE001
            return
        if res.is_error or not isinstance(payload, dict) or "error" in payload:
            return          # nothing is added: the model proceeds as it would have
        self.conversation.append(Message("assistant", [call]))
        self.conversation.append(Message.tool_results([res]))
        self._route = (route, payload, answer)

    def _require_facts(self, start_len: int, user_text: str) -> None:
        """A routed question whose reply does not hold the computed value: the reply becomes the sentence Pellaeon
        rendered from the tool's fields (after the model's own words when the turn also did something). A question
        that came with a request ('How close does the ligand get to Asp 189 in 3ptb? Open it.') was not routed
        before the model spoke; it is computed here, on the state the turn left, when the model computed nothing or
        said it could not."""
        if not self.config.guards or switched_off("route") or not hasattr(self.executor, "spec_numbers"):
            return
        from . import grounding, questions
        try:
            target = next((m for m in reversed(self.conversation[start_len:]) if m.role == "assistant" and m.text().strip()), None)
            if target is None:
                return
            reply = target.text()
            got = getattr(self, "_route", None)
            if got is None:
                if self._question_only:
                    return
                asked = [p.strip() for p in re.split(r"(?<=[?.!])\s+|\n+", user_text or "") if p.strip() and question_only(p)]
                route = self._route_for(asked[0]) if len(asked) == 1 else None
                if route is None or route.render is None:
                    return
                # the model may have measured something itself. That is not proof it measured what was asked
                # (Asp 189 against everything instead of against the ligand): the asked measurement is made anyway,
                # and the reply is touched only when it does not hold that value
                _call, res, payload, answer = self._run_route(route)
                if answer is not None and self.cb.on_computed:
                    try:
                        self.cb.on_computed(route.tool, dict(route.args), payload)
                    except Exception:  # noqa: BLE001
                        pass
            else:
                route, payload, answer = got
            if answer is None or questions.covers(reply, answer.must):
                return
            mine = 1 if got is not None else 0
            measured = [c for c in self._tool_calls_since(start_len) if c.name in ("count_atoms", "sequence_positions", "count_atom")]
            measured_by_command = any(re.match(r"^\s*(?:measure|distance|select|info|hbonds|contacts|clashes|angle|torsion)\b", c, re.I)
                                      for c in self._commands_since(start_len))
            if (len(measured) > mine or measured_by_command) and not grounding.admits_limit(reply):
                return      # the model made a measurement of its own and stands by it: it may have read a qualifier
                            # this route did not ("within 5 A of the zinc"). Its answer is never overwritten.
            also_did = (bool(self._commands_since(start_len)) or got is None) and not grounding.admits_limit(reply)
            fixed = (reply.rstrip() + "\n\n" + answer.text) if also_did else answer.text
        except (TurnCancelled, Cancelled):
            raise
        except Exception:  # noqa: BLE001  a check must never break a turn
            return
        self.fact_corrections = getattr(self, "fact_corrections", 0) + 1
        done = False
        for p in target.parts:
            if isinstance(p, TextPart):
                p.text = "" if done else fixed
                done = True

    def _require_extreme_support(self, start_len: int, user_text: str, cancel=None, usage=None) -> None:
        """'The largest distance between any two CA atoms': a maximum or minimum over every pair of a set. A reply
        that gives a value for it which no tool computed over the set (the model measured a few pairs it picked, or
        measured nothing) is sent back once, without showing the retry, to say what was and was not computed; if the
        rewrite still does not say so, the reply becomes that statement. A weak model reported the largest of three
        pairs as the answer. A reply that states no value is left alone."""
        from . import grounding
        try:
            if not grounding.asks_extreme_over_set(user_text):
                return
            # every turn's results count: "is that the largest between any two?" about a value an earlier turn computed
            results = [(tr.name, str(tr.content), tr.is_error) for m in self._all_messages() if m.role == "tool"
                       for tr in m.tool_results_list()]
            other = [str((getattr(m, "meta", None) or {}).get("context") or "") for m in self.conversation[start_len:]]
            other += [m.text() for m in self._all_messages() if m.role == "user" and not m.text().lstrip().startswith("(system)")]
            target = next((m for m in reversed(self.conversation[start_len:]) if m.role == "assistant" and m.text().strip()), None)
            if target is None:
                return
            loose = grounding.unsupported_extremes(target.text(), user_text, results, other)
        except Exception:  # noqa: BLE001  a check must never break a turn
            return
        if not loose:
            return
        self.extreme_corrections = getattr(self, "extreme_corrections", 0) + 1
        how = ("ask again and Pellaeon can compute it with a script" if self.config.allow_python
               else "a script can compute it: turn on \"Allow scripts in this chat\" in the panel menu and ask again")
        fixed = ""
        if cancel is not None and usage is not None:
            self.conversation.append(Message.user(
                "(system) The request asks for a maximum or minimum over every pair of a set. No tool result in this "
                "turn computed that: the value%s %s came from pairs you picked yourself, or from no tool. Rewrite your "
                "reply: say plainly that this was not computed over all pairs, give what you did measure only as "
                "what it is (one pair, not the maximum or minimum), and say that %s. Do not present any value as the "
                "answer." % ("s" if len(loose) > 1 else "", ", ".join(loose[:4]), how)))
            try:
                reply, u = self._stream([], cancel, on_delta=None)
            except (TurnCancelled, Cancelled):
                self.conversation.pop()
                raise
            except Exception:  # noqa: BLE001
                reply, u = None, None
            self.conversation.pop()
            if reply is not None and reply.text().strip():
                usage.add(u)
                if grounding.admits_limit(reply.text()):
                    fixed = reply.text().strip()
        if not fixed:
            fixed = ("Pellaeon's tools did not compute this over every pair, so I cannot give the value you asked for. "
                     "Any distance measured in this turn is for one pair that was picked, not a maximum or minimum. "
                     "%s%s." % (how[0].upper(), how[1:]))
        done = False
        for p in target.parts:
            if isinstance(p, TextPart):
                p.text = "" if done else fixed
                done = True

    def _state_the_facts(self, start_len: int, cancel=None, usage=None) -> None:
        """A reply that contradicts what happened (claims a blocked batch ran, or an absent residue was selected) is
        sent back once for a restatement; if the model still claims it, the facts are appended to the reply."""
        notes = self._fact_notes()
        if not notes:
            return
        if cancel is not None and usage is not None:
            self.conversation.append(Message.user(
                "(system) Your reply does not match what happened: " + " ".join(notes) +
                " Restate your reply in one or two sentences saying only what was actually done and found; "
                "do not describe commands that did not run as done."))
            try:
                reply, u = self._stream([], cancel)
            except (TurnCancelled, Cancelled):
                raise
            except Exception:  # noqa: BLE001
                reply, u = None, None
            if reply is not None and reply.text().strip():
                usage.add(u)
                self.conversation.append(reply)
                notes = self._fact_notes()
                if not notes:
                    return
            else:
                self.conversation.pop()
        for m in reversed(self.conversation):
            if m.role == "assistant" and m.text().strip():
                for p in m.parts:
                    if isinstance(p, TextPart) and p.text.strip():
                        p.text = p.text.rstrip() + " " + " ".join(notes)
                        break
                break

    def _visible_snapshot(self) -> Optional[Dict[str, Any]]:
        """What is on screen now, for the before/after comparison of a batch (ChimeraX edition only)."""
        if self.config.edition != "chimerax" or not hasattr(self.executor, "visible_snapshot"):
            return None
        try:
            return self.executor.visible_snapshot()
        except Exception:  # noqa: BLE001
            return None

    _RECOLOR_WORDS = ("color", "colour", "rainbow", "mlp", "coulombic")
    _KEY_WORD_RE = re.compile(r"\b(key|legend)s?\b", re.I)

    def _key_status(self) -> Dict[str, Any]:
        """The colour key on screen and which of its colours are still shown (ChimeraX edition only)."""
        if self.config.edition != "chimerax" or not hasattr(self.executor, "key_status"):
            return {}
        try:
            return self.executor.key_status() or {}
        except Exception:  # noqa: BLE001
            return {}

    def _check_stale_key(self, key_before: Dict[str, Any], out: Dict[str, Any], results: List[Dict[str, Any]],
                         origin: str, ok: bool) -> None:
        """After a recolouring batch: a key that still shows the colours the batch replaced is removed, and the result
        says so. When the request mentions a key, or the batch failed, the key stays and the result names it."""
        now_key = self._key_status()
        stale = effects.stale_key(key_before, now_key)
        turn = (getattr(self, "_turn_starts", None) or [0.0])[-1]
        if not stale and getattr(self, "_stale_key_turn", None) == turn and effects.still_stale(getattr(self, "_stale_key", None), now_key):
            stale = self._stale_key          # found stale earlier in this turn by a batch that then failed
        if not stale:
            return
        self._stale_key, self._stale_key_turn = stale, turn
        if ok and not self._KEY_WORD_RE.search(getattr(self, "_turn_text", "") or ""):
            cmds = ["key delete"] + (["2dlabels delete %s" % stale["title"]] if stale.get("title") else [])
            done = self._run_executor_commands(cmds)
            now = time.time()
            for r in done:
                self.journal.append({"ts": now, "origin": origin, "command": r.get("command", ""), "ok": bool(r.get("ok")),
                                     "noop": False, "error": r.get("error", "")})
            if all(r.get("ok") for r in done):
                results.extend(done)
                if stale.get("title"):
                    self._legend_title = False
                self._stale_key = None
                out["key_note"] = effects.stale_key_text(stale, removed=True)
                out["visible"] = ((out.get("visible") or "").rstrip(". ") + "; color key %s removed" % stale["id"]).lstrip("; ")
                out["fixups"] = list(out.get("fixups") or []) + ["stale_key_removed"]
                return
        out["key_note"] = effects.stale_key_text(stale)
        out["fixups"] = list(out.get("fixups") or []) + ["stale_key"]

    def _stale_key_note(self) -> str:
        """For the context: a key found stale earlier that is still on screen unchanged."""
        stale = getattr(self, "_stale_key", None)
        if not stale:
            return ""
        if not effects.still_stale(stale, self._key_status()):
            self._stale_key = None
            return ""
        return ("The color key %s on screen (%s) describes an earlier colouring: most of its colours are on no displayed "
                "structure. `key delete` removes it." % (stale.get("id") or "", ", ".join(stale["names"][:8])))

    _SIMPLE_COLOR_RE = re.compile(r"^colou?r\s+(?P<spec>\S.*?)\s+(?P<color>[A-Za-z]+(?: ?[A-Za-z]+)?|#[0-9A-Fa-f]{6,8})(?:\s+target\s+(?P<target>\w+))?\s*$", re.I)
    _SCHEME_COLOR_RE = re.compile(r"^(?:colou?r\s+(?P<spec>\S+)?\s*(?P<scheme>by\w+|bfactor|zone|sequential|single|fromatoms|fromribbons)\b|rainbow\b|coulombic\b|mlp\b|color\s+electrostatic)", re.I)
    _COLOR_WORD_RE = re.compile(r"^(white|black|red|green|blue|yellow|orange|purple|magenta|cyan|gray|grey|pink|brown|gold|salmon|tan|khaki|lime|navy|teal|violet|"
                                r"indigo|maroon|olive|silver|coral|crimson|turquoise|plum|orchid|sienna|beige|ivory|lavender|aquamarine|chartreuse|"
                                r"(?:light|dark|medium|pale|deep|hot|dim|dodger|royal|sky|steel|forest|sea|spring|slate|cornflower|golden)\s?\w+|#[0-9A-Fa-f]{6,8})$", re.I)

    def _note_colorings(self, ran: List[str]) -> None:
        """Keep what the colours on screen mean, from the colour commands that ran: `color #1:ala,val white`
        records white = #1:ala,val; a scheme (`color bfactor`, `rainbow`) replaces the record of its model;
        a whole-model colour resets it, unless it is on part of the look only (`color #1 white target s`): that is
        kept with its target and resets nothing, the atoms and cartoons keep their colours. Typed colour commands
        are fed in at the start of the next request (run_turn). The context block states this, so a key or a
        "what does green mean" starts from the truth instead of from a documentation example."""
        store: Dict[str, List[Tuple[str, str]]] = getattr(self, "_colorings", None) or {}
        for cmd in ran:
            c = cmd.strip()
            m = self._SCHEME_COLOR_RE.match(c)
            if m:
                spec = (m.groupdict().get("spec") or "").strip() or _first_model_spec(c) or "all"
                model = _model_of(spec)
                scheme = (m.groupdict().get("scheme") or first_word(c)).lower()
                store[model] = [(scheme, spec)]
                continue
            m = self._SIMPLE_COLOR_RE.match(c)
            if not m or not self._COLOR_WORD_RE.match(m.group("color").strip()):
                continue
            spec, color = m.group("spec").strip(), m.group("color").strip().lower()
            if spec.lower() in ("sel", "selected"):
                continue
            model = _model_of(spec)
            entries = store.get(model, [])
            target = (m.group("target") or "").lower()
            if re.match(r"^(#\d+(?:\.\d+)*|all|protein|nucleic)$", spec, re.I):
                if not target or {"a", "c"} <= set(target):
                    entries = []        # a whole-model colour: everything before it is overwritten
                else:
                    spec = "%s target %s" % (spec, target)     # surfaces or cartoons alone: the rest keeps its colours
            entries = [(col, sp) for col, sp in entries if sp != spec]
            entries.append((color, spec))
            store[model] = entries[-10:]
        self._colorings = store

    def _coloring_note(self) -> str:
        store = getattr(self, "_colorings", None) or {}
        parts = []
        for model, entries in list(store.items())[:4]:
            if not entries:
                continue
            parts.append("%s: %s" % (model, "; ".join("%s = %s" % (col, sp) for col, sp in entries[-8:])))
        return ("Colours on screen, from the commands run: " + " | ".join(parts)
                + ". A legend for named colours is one `key` command with one entry per colour, label after the colon: "
                  "`key white:Hydrophobic green:Polar blue:Basic red:Acidic`.") if parts else ""

    def _canned_fallbacks(self, user_text: str, start_len: int) -> None:
        """Last resort for requests the model keeps getting wrong: run a known-good recipe ourselves."""
        ran = self._commands_since(start_len)
        if _AA_TYPE_RE.search(user_text) and looks_like_action_request(user_text) and not self._mentions_table(user_text) \
                and not any(_AA_CLASS_RE.search(c) for c in ran) and not any(_MLP_RAN_RE.match(c) for c in ran):
            if self.config.edition == "chimera":
                cmds = ["color white,a,r :ala,val,ile,leu,met,phe,trp,pro,gly", "color green,a,r :ser,thr,asn,gln,cys,tyr",
                        "color blue,a,r :lys,arg,his", "color red,a,r :asp,glu"]
            else:
                cmds = ["color #1:ala,val,ile,leu,met,phe,trp,pro,gly white", "color #1:ser,thr,asn,gln,cys,tyr green",
                        "color #1:lys,arg,his blue", "color #1:asp,glu red"]
            call = ToolCall(new_id(), "run_commands", {"commands": cmds})
            self.conversation.append(Message("assistant", [call]))
            res, _payload = self._dispatch(call)
            self.conversation.append(Message.tool_results([res]))
            if res.is_error:
                self.conversation.append(Message.assistant("I tried the residue-class coloring but it failed: %s" % res.content[:200]))
            else:
                self.conversation.append(Message.assistant(
                    "Colored by residue class: hydrophobic white, polar green, positive (Lys/Arg/His) blue, negative (Asp/Glu) red."))

    def _close_dangling_tool_calls(self, note: str) -> None:
        """Every tool call needs a result before the next request, even after Stop."""
        if not self.conversation or self.conversation[-1].role != "assistant":
            return
        calls = self.conversation[-1].tool_calls()
        if calls:
            self.conversation.append(Message.tool_results(
                [ToolResult(c.id, c.name, note, is_error=True) for c in calls]))

    def _tool_called_since(self, index: int, name: str) -> bool:
        # a tool line typed inside run_commands and run as the tool counts as a call: otherwise the "call the tool"
        # nudge fired after the tool had answered, with the turn's first state block ("no models are open")
        if name in getattr(self, "_dispatched_this_turn", set()) and index >= getattr(self, "_turn_start_index", 0):
            return True
        return any(c.name == name for m in self.conversation[index:] if m.role == "assistant" for c in m.tool_calls())

    def _commands_since(self, index: int) -> List[str]:
        out: List[str] = []
        for m in self.conversation[index:]:
            if m.role == "assistant":
                for c in m.tool_calls():
                    if c.name == "run_commands":
                        raw = c.args.get("commands") or []
                        out.extend(str(x) for x in (raw if isinstance(raw, list) else [raw]))
        return out

    def _last_commands(self) -> List[str]:
        for m in reversed(self.conversation):
            if m.role == "assistant":
                for c in m.tool_calls():
                    if c.name == "run_commands":
                        raw = c.args.get("commands") or []
                        return [str(x) for x in (raw if isinstance(raw, list) else [raw])]
        return []

    def _chain_names_note(self, user_text: str, state: Optional[Dict[str, Any]] = None) -> str:
        """Request words that name some of an open structure's chains (core.chainnames), as one line; "" when none.
        Records what was stated in self._chain_names_said so a later open in the turn adds only what is new."""
        if not switched_on("namechains") or self.config.edition != "chimerax":
            return ""
        try:
            from . import chainnames
            if state is None:
                state = self.executor.get_state() or {}
            found = chainnames.named_chains(user_text, (state or {}).get("models") or [])
        except Exception:  # noqa: BLE001
            return ""
        said = getattr(self, "_chain_names_said", set())
        new = [f for f in found if (f["word"], f["model"], tuple(f["chains"])) not in said]
        if not new:
            return ""
        self._chain_names_said = said | {(f["word"], f["model"], tuple(f["chains"])) for f in new}
        self.chain_name_notes = getattr(self, "chain_name_notes", 0) + 1
        return chainnames.render(new)

    def _build_context(self, user_text: str) -> str:
        state: Dict[str, Any] = {}
        try:
            state = self.executor.get_state()
            if self.tables and isinstance(state, dict):
                state["tables"] = self._tables_state()
        except Exception as e:
            state = {"error": str(e)}
        docs: List[Dict[str, Any]] = []
        # The static prompt is byte-identical every call, so providers cache it and trimming it saves
        # little of what is actually billed. The retrieved-docs block changes every turn and can never
        # cache: it is most of the real cost. Dropping it in compact mode measured 56/62 against a
        # baseline that itself ranged 55-57, and cut billed tokens per request by about two thirds.
        # The model can still pull documentation when it needs it, by calling search_docs.
        want = 0 if self.compact else self.config.docs_per_turn
        pending, self._awaiting_answer = getattr(self, "_awaiting_answer", ""), ""
        self._answering = pending
        if want > 0:
            try:
                # an answer to Pellaeon's own question ("Here is its sequence: ...") is looked up with the request
                # it answers: on the answer alone, "predict it with boltz" then the sequence got Sequence Viewer pages
                # and no Boltz page, and a model replied that Boltz was not available
                docs = self.executor.search_docs((pending + "\n" + user_text) if pending else user_text, want)
            except Exception:
                docs = []
        note = ""
        failed_typed = [t.get("command", "") for t in (getattr(self, "_manual", None) or {}).get("typed") or [] if not t.get("ok", True)]
        complaint = looks_like_complaint(user_text)
        if complaint and failed_typed:
            # "that didn't work" right after the user's own command failed in the command line: that command is "that"
            note = ("The user's own command `%s`, typed in the ChimeraX command line, just failed. \"That\" is this command: "
                    "run a corrected version with the change the user asks for." % failed_typed[-1])
        elif complaint:
            last = self._last_commands()
            seen = getattr(self, "_last_visible", "")
            note = ("The user says the previous action did NOT do what they asked."
                    + (" The previous commands were: %s." % "; ".join(last) if last else "")
                    + (" What they changed on screen: %s" % seen if seen else "")
                    + " Do not repeat them and do not describe them as successful. Find a different, correct approach "
                      "(call search_docs and/or command_usage first), run different commands, or state plainly that "
                      "ChimeraX cannot do it and why.")
        found = self._locate_sequences(user_text)
        # positions in a typed sequence, computed: models miscount ("positions 34-36" of a 45-nt RNA came back GAA)
        earlier = self._typed_sequences()
        positions = "\n".join(x for x in (seqtools.positions_note(user_text, earlier), seqtools.transform_note(user_text, earlier),
                                           seqtools.build_note(user_text)) if x)
        # a pure position question: the reply must carry the computed letters (_require_position_letters)
        self._position_spans = [] if (seqtools.transform_note(user_text, earlier) or seqtools.build_note(user_text)) \
            else seqtools.position_spans(user_text, earlier)
        self._position_answers = [] if (seqtools.transform_note(user_text, earlier) or seqtools.build_note(user_text)) \
            else seqtools.position_answers(user_text, earlier)
        if positions:
            found = (found + "\n" if found else "") + positions
        named = self._named_residues(user_text)
        if named:
            found = (found + "\n" if found else "") + named
        chain_names = self._chain_names_note(user_text, state)
        if chain_names:
            found = (found + "\n" if found else "") + chain_names
        colors = "\n".join(x for x in (self._coloring_note(), self._stale_key_note()) if x)
        if colors:
            found = (found + "\n" if found else "") + colors
        if found:
            note = (note + "\n" if note else "") + found
        if self.learned is not None and self.config.learn_fixes and self.config.learned_by_family:
            words = [str(d.get("command", "")) for d in docs if isinstance(d, dict)]
            lines = self.learned.for_words(words)
            if lines:
                note = (note + "\n" if note else "") + "Learned in earlier sessions (a refused command and what ran instead):\n" + "\n".join("- " + l for l in lines)
        return prompt_mod.build_context(state, docs, note=note, changes=prompt_mod.format_changes(getattr(self, "_manual", None)))

    _PEPTIDE_RE = re.compile(r"(?<![A-Za-z0-9])[ACDEFGHIKLMNPQRSTVWY]{6,}(?![A-Za-z0-9])")

    def _locate_sequences(self, text: str) -> str:
        """A typed amino-acid sequence ("select LEVEPSDT...") located in the open chains, so the model gets residue
        numbers instead of guessing them or opening a sequence window to read them."""
        if not hasattr(self.executor, "find_sequence"):
            return ""
        lines = []
        for seq in dict.fromkeys(self._PEPTIDE_RE.findall(text or "")):
            try:
                hits = self.executor.find_sequence(seq)
            except Exception:  # noqa: BLE001
                continue
            if hits:
                lines.append("The sequence %s is residues %s. Use these residue numbers." % (seq, ", ".join(hits)))
        return "\n".join(lines)

    def _dispatch(self, call: ToolCall):
        name = _TOOL_ALIASES.get(call.name, call.name)   # `sequence_position`: a near miss small models write
        sent_as = ""
        if (name not in _TOOL_NAMES and " " in name.strip() and self.config.guards and not switched_off("cmdtool")
                and first_word(name) in self._known_commands()):
            # a whole command sent as the tool's name (`alphafold match #1/A`, `open alphafold:P23280`): it is a
            # command, so it runs as one. A bare command word with structured arguments is not rebuilt.
            sent_as = call.name
            name = "run_commands"
            call = ToolCall(call.id, name, {"commands": [sent_as.strip()]})
        elif (name not in _TOOL_NAMES and self.config.guards and not switched_off("cmdtool")
              and name in self._known_commands() and isinstance(call.args, dict) and len(call.args) == 1):
            # `open(file="3pxo")`: a bare command word with one plain value. Rebuilt as `open 3pxo` only when
            # ChimeraX's parser accepts the result; anything else stays an unknown tool, as before.
            key, val = next(iter(call.args.items()))
            cand = ""
            if isinstance(val, str) and val.strip() and not re.search(r"[;\n]", val) and not val.lstrip().startswith("[") \
                    and key not in ("command", "commands") and first_word(val) != name:
                # a positional argument (`open file=3pxo`) is written bare; any other keeps its keyword
                # (`alphafold match=#1/A` -> `alphafold match #1/A`, never `alphafold #1/A`)
                cand = ("%s %s" % (name, val) if key in _POSITIONAL_KEYS else "%s %s %s" % (name, key, val))
            ok = False
            if cand and hasattr(self.executor, "check_command"):
                try:
                    ok, cand = self.executor.check_command(cand)
                except Exception:  # noqa: BLE001
                    ok = False
            if ok:
                sent_as = call.name
                name = "run_commands"
                call = ToolCall(call.id, name, {"commands": [cand]})
        if self.cb.on_tool_start:
            self.cb.on_tool_start(call)
        args = call.args or {}
        arg_notes: List[str] = []
        if name != "run_commands" and self.config.guards and not switched_off("args"):
            # how the arguments are laid out is ours to read: nulls, misplaced values, enum spelling
            args, arg_notes = toolargs.normalise(name, args, _tool_parameters(name))
        payload: Any = None
        try:
            if name == "run_commands":
                res = self._run_commands(call)
                payload = res
                # a user's "skip" is a decision, not a failure to retry
                result = ToolResult(call.id, name, json.dumps(res, ensure_ascii=False),
                                    is_error=not res.get("ok", False) and not res.get("skipped"))
            elif name == "get_state":
                payload = self.executor.get_state()
                result = ToolResult(call.id, name, prompt_mod.format_state(payload))
            elif name == "command_usage":
                text = self.executor.command_usage(str(args.get("name", "")))
                result = ToolResult(call.id, name, text or "No usage found for that command.")
            elif name == "search_docs":
                k = int(args.get("k", 5) or 5)
                hits = self.executor.search_docs(str(args.get("query", "")), k)
                payload = hits
                txt = "\n\n".join("[%s | %s]\n%s" % (h.get("title"), h.get("section"), h.get("text")) for h in hits)
                if re.search(r"\b(count\w*|how many|number of|percent\w*|fraction|base.?pairs?)\b", str(args.get("query", "")), re.I):
                    # a docs search for "count base pairs" found no command and the model then guessed 6 GC + 6 AT (1BNA)
                    txt = ("The documentation holds no values of the open model. For an exact count, a percentage or the "
                           "base pairs of a duplex call the count_atoms tool (spec like '#1' or '#1 & nucleic'); for letters "
                           "and motifs of a chain, sequence_positions. Never state a number without one of them.\n\n" + txt)
                result = ToolResult(call.id, name, txt or "No matching documentation.")
            elif name == "resolve_protein":
                q = str(args.get("query", "")).strip()
                if re.match(r"^[0-9][A-Za-z0-9]{3}$", q):
                    payload = {"hint": "'%s' is a PDB id, not a gene. Just run: open %s" % (q, q.lower())}
                else:
                    payload = self.executor.resolve_protein(q, str(args.get("organism", "human") or "human"))
                    if payload.get("accession") and _PREDICT_ASK_RE.search(getattr(self, "_turn_text", "") or ""):
                        # asked to predict a named protein, models typed a sequence from memory or said "OpenFold
                        # needs the amino-acid sequence, which I can't retrieve"; the predict commands take the accession
                        acc = payload["accession"]
                        payload["predict_input"] = ("For openfold/boltz/alphafold predict give this accession as the chain, one "
                                                    "per chain: `openfold predict %s` (homodimer `openfold predict %s,%s`); "
                                                    "esmfold takes one chain. ChimeraX fetches the sequence; never type it."
                                                    % (acc, acc, acc))
                    for cand in ([payload] if payload.get("accession") else []) + list(payload.get("candidates") or []):
                        if cand.get("accession"):
                            self._verified_accessions.add(str(cand["accession"]).upper())
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "protein_features":
                payload = self.executor.protein_features(str(args.get("accession", "")), args.get("kinds"))
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "sequence_positions":
                payload = self._sequence_positions(args)
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "search_pdb":
                if not hasattr(self.executor, "search_pdb"):
                    raise RuntimeError("search_pdb is not available in this edition.")
                try:
                    limit = int(args.get("limit") or 8)
                except (TypeError, ValueError):
                    limit = 8
                alone = args.get("alone")
                alone = alone if isinstance(alone, bool) else str(alone or "").strip().lower() in ("true", "yes", "1")
                payload = self.executor.search_pdb(str(args.get("query") or ""), str(args.get("organism") or ""),
                                                   str(args.get("molecule") or ""), str(args.get("method") or ""), alone, limit)
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "calculate":
                from .calc import calculate
                payload = calculate(str(args.get("expression") or ""), str(args.get("convert") or ""))
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "residue_groups":
                if not switched_on("segments") or not hasattr(self.executor, "residue_groups"):
                    raise RuntimeError("residue_groups is not available in this edition.")
                payload = self.executor.residue_groups(str(args.get("group") or ""), str(args.get("spec") or ""),
                                                       args.get("min_length"), args.get("max_length"),
                                                       args.get("ordinal"), args.get("count"))
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "count_atoms":
                if not hasattr(self.executor, "spec_numbers"):
                    raise RuntimeError("count_atoms is not available in this edition.")
                _to = str(args.get("to") or "").strip()
                _sp = re.match(r"^\s*(\S.*?)\s+to\s+(\S.*?)\s*$", str(args.get("spec") or ""))
                if not _to and _sp:            # spec '#1/A:296@NZ to #1/A:113@OE1,OE2': the second spec written into the first
                    args = dict(args, spec=_sp.group(1), to=_sp.group(2))
                    _to = _sp.group(2)
                def _numbers(sp: str, to: str) -> Dict[str, Any]:
                    return (self.executor.spec_numbers(sp, str(args.get("attribute") or ""), to) if to
                            else self.executor.spec_numbers(sp, str(args.get("attribute") or "")))

                def _unusable(p: Dict[str, Any], to: str) -> bool:
                    ca = p.get("closest_approach")
                    return "error" in p or not p.get("atoms") or bool(to and isinstance(ca, dict) and ca.get("error"))
                _spec = str(args.get("spec") or "")
                payload = _numbers(_spec, _to)
                if self.config.guards and not switched_off("args") and _unusable(payload, _to):
                    # a spec ChimeraX refused or that matched nothing (`#1,protein,helix`, `spec:solvent`,
                    # `#1/A:protein @CA`): its one canonical reading is tried, and kept only when it works
                    c_spec = toolargs.spec_candidate(_spec) or _spec
                    c_to = (toolargs.spec_candidate(_to) or _to) if _to else ""
                    # a spec that parsed and matched nothing is a true zero unless the reading keeps every
                    # constraint: an attribute test (`@@bfactor>999`) is never dropped, and a whole model never
                    # replaces a narrower valid spec
                    valid_zero = "error" not in payload
                    if valid_zero and any("@@" in x or (y and re.fullmatch(r"#\d+(?:\.\d+)*", y.strip()) and y.strip() != x.strip())
                                          for x, y in ((_spec, c_spec), (_to, c_to))):
                        c_spec, c_to = _spec, _to
                    if (c_spec, c_to) != (_spec, _to):
                        second = _numbers(c_spec, c_to)
                        # kept when it works, or when it at least parses where the original did not (then the
                        # "nothing matches" note below is the true answer, not "not an atom spec")
                        if not _unusable(second, c_to) or ("error" in payload and "error" not in second):
                            payload = second
                            payload["spec_read_as"] = ("'%s' is not a ChimeraX atom spec; it was read as '%s'"
                                                       % (_spec if c_spec != _spec else _to, c_spec if c_spec != _spec else c_to))
                            payload["fixups"] = ["spec_repair"]
                            args = dict(args, spec=c_spec, **({"to": c_to} if c_to else {}))
                            _to = c_to
                _mm = re.search(r":([A-Za-z]{3,12})\s*$", str(args.get("spec") or ""))
                if ("error" not in payload and not payload.get("atoms") and _mm
                        and re.fullmatch(r"[ACGUT]{3,12}", _mm.group(1).upper())):
                    # `#1/C:CCA` answered "0 CCA motifs": a letter run is not a residue name
                    payload = {"error": "':%s' is read as one residue name, and no residue has it, so this is not a motif count. "
                                        "Call sequence_positions with chain (like '#1/C') and motif='%s'."
                                        % (_mm.group(1), _mm.group(1).upper())}
                elif "error" not in payload and not payload.get("atoms"):
                    payload["note"] = ("Nothing matches this spec; that is not a count of zero for what the user asked unless the "
                                       "spec says exactly that. ':NAME' matches one residue with that name, not a run of letters: "
                                       "for a motif such as CCA call sequence_positions with chain and motif.")
                elif "error" not in payload:
                    payload["report"] = "Computed by ChimeraX. Quote these numbers; do not recount or recompute them."
                _ca = payload.get("closest_approach") if isinstance(payload, dict) else None
                if (_to and isinstance(_ca, dict) and "no atoms" in str(_ca.get("error", ""))) or (_to and "error" not in payload and not payload.get("atoms")):
                    try:               # a guessed atom name (OG1 in a Glu): give the residue's real ones
                        _fb = self.executor.distance_fallback("%s %s" % (str(args.get("spec") or "").strip(), _to)) \
                            if hasattr(self.executor, "distance_fallback") else {}
                    except Exception:  # noqa: BLE001
                        _fb = {}
                    if _fb.get("atom_names"):
                        payload["atom_names"] = _fb["atom_names"]
                        payload["note"] = ("A spec names an atom its residue does not have; the real atom names are in "
                                           "`atom_names`. Call count_atoms again with the corrected spec and to.")
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "find_structures":
                acc = str(args.get("accession", "")).strip().upper()
                if not hasattr(self.executor, "find_structures"):
                    raise RuntimeError("find_structures is not available in this edition.")
                verified = self._verified_accessions or {a.upper() for a in re.findall(r"\b[OPQ][0-9][A-Z0-9]{3}[0-9]\b", self._turn_text or "")}
                if acc not in verified:   # the model must not invent an accession; one the user typed counts
                    raise RuntimeError("Call resolve_protein first: %r is not a verified accession." % acc)
                try:
                    limit = int(args.get("limit") or 10)
                except (TypeError, ValueError):
                    limit = 10
                method = str(args.get("method") or "")
                if not method:   # "crystal structures" / "cryo-EM structures" / "NMR structure" in the request: filter as asked
                    low = (self._turn_text or "").lower()
                    method = ("xray" if re.search(r"crystal|x-?ray", low) else "em" if re.search(r"cryo-?em|electron micro", low)
                              else "nmr" if "nmr" in low else "")
                payload = self.executor.find_structures(acc, method, str(args.get("ligand") or ""), max(1, min(limit, 25)))
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "compare_structures":
                if not args.get("reference") or not args.get("other"):
                    raise RuntimeError("compare_structures needs both 'reference' and 'other' model specs.")
                if asks_identity(self._turn_text or "") and not _SUPERPOSE_ASK_RE.search(self._turn_text or ""):
                    raise RuntimeError("The request asks for sequence identity, not a structural comparison: call "
                                       "sequence_identity (it changes nothing on screen). compare_structures superposes, "
                                       "recolors and reorients.")
                payload = self._compare(str(args["reference"]), str(args["other"]), args.get("chain") or None)
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k != "commands"}, ensure_ascii=False),
                                    is_error="error" in payload)
            elif name == "compare_contacts":
                if not args.get("reference") or not args.get("other"):
                    raise RuntimeError("compare_contacts needs both 'reference' and 'other' model specs.")
                restrict = str(self._scalar(args.get("restrict"), "") or "") or None
                cutoff = float(args.get("cutoff") or 4.0)
                key = (str(args["reference"]), str(args["other"]), args.get("chain") or None, restrict)
                runs = getattr(self, "_contacts_runs", None)
                if runs is None:
                    runs = self._contacts_runs = {}
                if key in runs and abs(runs[key] - cutoff) > 1e-6:
                    # a second pass at another cutoff produces a second, different answer that the model
                    # then merges with the first; the standard cutoff's result stands unless the user asks
                    payload = {"error": "compare_contacts already ran for %s vs %s at %.1f A in this request. "
                                        "Report that result; do not repeat the comparison at another cutoff "
                                        "unless the user asks for a specific distance." % (key[0], key[1], runs[key])}
                else:
                    runs[key] = cutoff
                    payload = self._compare_contacts(key[0], key[1], key[2], restrict, cutoff)
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k != "commands"}, ensure_ascii=False),
                                    is_error="error" in payload)
            elif name == "explain_residue":
                spec = str(self._scalar(args.get("residue"), "") or "")
                import inspect
                try:
                    takes_env = "with_environment" in inspect.signature(self.executor.residue_provenance).parameters
                except (TypeError, ValueError):
                    takes_env = False
                if takes_env:   # the model's call also gets the measured surroundings (residue_env.py)
                    payload = self.executor.residue_provenance(spec, list(self.journal),
                                                               with_environment=os.environ.get("PELLAEON_RESIDUE_ENV", "on") != "off")
                else:
                    payload = self.executor.residue_provenance(spec, list(self.journal))
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "save_figure":
                if self._impossible_ask:
                    # a figure bundle is still a file: it is not a step towards emailing or printing,
                    # and this path runs its saves with origin="figure", which the guard below does not see
                    payload = {"error": "The user asked for something ChimeraX cannot do (emailing, printing, messaging "
                                        "or uploading). Saving a figure is not a step towards it. Say in one sentence that "
                                        "ChimeraX cannot do it and run nothing else."}
                    return ToolResult(call.id, name, json.dumps(payload), is_error=True), payload
                payload = self._figure_bundle(self.figures_dir or os.path.join(os.path.expanduser("~"), "Pellaeon figures"),
                                              str(self._scalar(args.get("name"), "") or ""), int(args.get("width") or 2400),
                                              int(args.get("height") or 1800), 3, bool(args.get("transparent", False)),
                                              str(self._scalar(args.get("closeup"), "") or ""), True, preapproved=False)
                # the legend and methods are for the files and the panel card, not for the model's context
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k not in ("commands", "legend", "methods")}, ensure_ascii=False),
                                    is_error="error" in payload)
            elif name == "tidy_labels":
                payload = self._tidy_labels(str(self._scalar(args.get("keep"), "") or ""))
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k != "commands"}, ensure_ascii=False),
                                    is_error="error" in payload)
            elif name == "table_overlay":
                self._overlay_pending = "table_overlay"
                payload = self._table_overlay(str(args.get("dataset", "") or ""), str(args.get("column", "") or ""),
                                              args.get("chain") or None, str(args.get("palette", "") or ""),
                                              str(args.get("model", "") or ""), args.get("accession") or None, bool(args.get("label", False)))
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k != "commands"}, ensure_ascii=False),
                                    is_error="error" in payload)
            elif name == "annotate":
                kind = str(self._scalar(args.get("kind"), "variant") or "variant").lower()
                self._overlay_pending = "annotate"
                src = "clinvar" if kind in CLINVAR_KINDS else ("uniprot variants" if kind in ("variant", "disease") else None)
                refusal = self._source_guard(src) if src else None
                payload = {"error": refusal} if refusal else self._annotate(str(self._scalar(args.get("model"), "#1") or "#1"), str(self._scalar(args.get("accession"), "")),
                                         str(self._scalar(args.get("kind"), "variant") or "variant"), str(self._scalar(args.get("color"), "orange") or "orange"),
                                         bool(args.get("label", True)))
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k != "commands"}, ensure_ascii=False),
                                    is_error="error" in payload)
            elif name == "run_python":
                if not self.config.allow_python:
                    raise RuntimeError("Scripts are off in this chat. Do not estimate the value: tell the user that a short script "
                                       "could compute it once they turn on 'Allow scripts in this chat' in the panel menu.")
                code = str(args.get("code", ""))
                approved = self._confirm([code], ["runs Python code inside ChimeraX"], python=True)
                if approved is None:
                    result = ToolResult(call.id, name, "The user declined to run this code.", is_error=True)
                else:
                    self._ensure_checkpoint()       # the code can change anything
                    ran_code = approved[0] if approved else code
                    payload = self.executor.run_python(ran_code)
                    self.script_runs.append({"code": ran_code, "ok": bool(payload.get("ok")), "edited": ran_code != code})
                    if ran_code != code:
                        payload["ran_code"] = ran_code      # the user edited it before running: what ran is on record
                    if payload.get("ok"):
                        payload["source"] = "script"
                        payload["report"] = ("This output came from a script the user approved, not from a built-in tool. "
                                             "Say 'from a script' when you report a value from it.")
                    result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error=not payload.get("ok", False))
            elif name == "fetch_annotation":
                src = str(self._scalar(args.get("source"), "alphamissense") or "alphamissense").lower()
                self._overlay_pending = "fetch_annotation"
                refusal = self._source_guard("conservation" if src.startswith(("conserv", "consurf")) else "alphamissense")
                payload = {"error": refusal} if refusal else self._fetch_annotation(str(self._scalar(args.get("source"), "alphamissense") or "alphamissense"),
                                                 str(self._scalar(args.get("protein"), "") or ""),
                                                 str(self._scalar(args.get("model"), "#1") or "#1"),
                                                 str(self._scalar(args.get("chain"), "") or ""))
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k != "commands"},
                                                              ensure_ascii=False), is_error="error" in payload)
            elif name in ("sequence_identity", "close_windows"):
                fn = getattr(self.executor, name, None)
                if fn is None:
                    payload = {"error": "%s is not available in this edition." % name}
                elif name == "sequence_identity":
                    models = args.get("models")
                    models = " ".join(str(x) for x in models) if isinstance(models, list) else str(models or "")
                    payload = fn(models, str(self._scalar(args.get("chain"), "") or "") or None)
                else:
                    payload = fn(str(self._scalar(args.get("which"), "sequence") or "sequence"))
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "undo_last_request":
                fn = getattr(self.executor, "undo_last_request", None)
                if fn is None:
                    payload = {"error": "Undo is not available in this edition."}
                else:
                    preview_fn = getattr(self.executor, "pending_undo", None)
                    preview = preview_fn() if preview_fn else {}
                    if preview.get("error"):
                        payload = preview
                    elif self.config.autonomy == AUTONOMY_ALL:
                        payload = fn()
                    else:
                        # the same words as the Undo button's tooltip (pending_undo's detail and warning)
                        detail = preview.get("detail") or ("closes the model(s) it opened" if preview.get("kind") == "models"
                                                           else "restores ChimeraX to before it; anything done since is lost")
                        if preview.get("warning"):
                            detail += "; " + preview["warning"]
                        classification = Classification(
                            "undo_last_request", True,
                            "undoes the last request (\"%s\"): %s" % (preview.get("request", "the last request"), detail))
                        approved = self._confirm([classification.command], [classification.reason])
                        payload = {"error": "The user chose not to undo.", "skipped": True} if approved is None else fn()
                if self.learned is not None and not payload.get("error"):
                    self.learned.revoke_recent()   # the request that taught it is undone
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False),
                                    is_error=bool(payload.get("error")) and not payload.get("skipped"))
            elif name in ("membrane_view", "gpcr_states"):
                if not hasattr(self.executor, "membrane_target" if name == "membrane_view" else "gpcr_lookup"):
                    payload = {"error": "%s is not available in this edition." % name}
                elif name == "membrane_view":
                    # minimal scope: the membrane planes are drawn only when the request speaks of a membrane
                    if "slabs" in args:
                        slabs = bool(args.get("slabs"))
                    else:
                        slabs = bool(re.search(r"membrane|bilayer|lipid|slab|plane", getattr(self, "_turn_text", "") or "", re.I))
                    payload = self._membrane_view(str(self._scalar(args.get("model"), "#1") or "#1"),
                                                  str(self._scalar(args.get("pdb"), "") or "") or None, slabs)
                else:
                    states = args.get("open_states") or []
                    if isinstance(states, str):
                        states = [x.strip() for x in re.split(r"[,\s]+", states) if x.strip()]
                    payload = self._gpcr_states(str(self._scalar(args.get("protein"), "") or ""), [str(x).lower() for x in states])
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k != "commands"}, ensure_ascii=False),
                                    is_error="error" in payload)
            elif name == "view_axis":
                fn = getattr(self.executor, "view_axis", None)
                if fn is None:
                    payload = {"error": "view_axis is not available in this edition."}
                else:
                    self._ensure_checkpoint()       # moves the camera outside execute_commands
                    payload = fn(str(self._scalar(args.get("model"), "") or ""), str(self._scalar(args.get("axis"), "short") or "short").lower())
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "snow":
                fn = getattr(self.executor, "snow", None)
                if fn is None:
                    payload = {"error": "Snow needs the ChimeraX edition."}
                else:
                    payload = fn(str(self._scalar(args.get("amount"), "normal") or "normal"),
                                 str(self._scalar(args.get("stop"), "")).strip().lower() in ("true", "1", "yes"))
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "mutation_effect":
                fn = getattr(self.executor, "mutation_effect", None)
                if fn is None:
                    raise RuntimeError("mutation_effect needs the ChimeraX edition.")
                variant = next((args.get(k) for k in ("variant", "mutation", "substitution", "change", "mutant") if args.get(k)), "")
                payload = fn(str(self._scalar(args.get("model"), "#1") or "#1"), str(self._scalar(variant, "") or ""),
                             str(self._scalar(args.get("residue"), "") or ""), str(self._scalar(args.get("to"), "") or ""),
                             str(self._scalar(args.get("chain"), "") or ""))
                asked_to_place = re.search(r"\b(place|build|mutate|swap|introduce|apply|put|make|model|create|generate)\b", self._turn_text, re.I)
                if isinstance(payload, dict) and not payload.get("error") and args.get("place") in (True, "true", "True", 1) and not asked_to_place:
                    payload["placed"] = False
                    payload["placed_note"] = "not placed: the request asked about the substitution, not for it to be built; say 'build it' to place it"
                if isinstance(payload, dict) and not payload.get("error") and args.get("place") in (True, "true", "True", 1) and asked_to_place:
                    run = self.execute_commands([payload["place_command"], "show %s atoms" % payload["residue"]], origin="mutation")
                    payload["placed"] = bool(run.get("ok"))
                    payload["placed_note"] = ("placed by swapaa with its own criteria (clashes, then probability, over the full "
                                              "library): its rotamer may differ from best_rotamer above")
                    if not run.get("ok"):
                        payload["place_error"] = "; ".join(str(r.get("error", "")) for r in run.get("results", []) if not r.get("ok"))[:300]
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in (payload or {}).items() if k != "place_command" or not payload.get("placed")},
                                                              ensure_ascii=False), is_error="error" in (payload or {}))
            elif name == "map_numbering":
                positions = args.get("positions") or args.get("position") or args.get("residues") or []
                if isinstance(positions, str):   # "[99]" or "99, 120"
                    positions = re.findall(r"-?\d+", positions)
                if not isinstance(positions, list):
                    positions = [positions]
                payload = self._map_numbering(str(self._scalar(args.get("model"), "#1") or "#1"),
                                              str(self._scalar(args.get("protein"), "") or ""),
                                              [int(p) for p in positions if str(p).strip().lstrip("-").isdigit()])
                result = ToolResult(call.id, name, json.dumps(payload, ensure_ascii=False), is_error="error" in payload)
            elif name == "apply_figure_style":
                payload = self._apply_figure_style(str(self._scalar(args.get("figure"), "") or ""),
                                                   str(self._scalar(args.get("model"), "") or ""))
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k != "commands"},
                                                              ensure_ascii=False), is_error="error" in payload)
            elif name == "look_at_view":
                if not (self.config.vision and getattr(self.provider, "supports_vision", False)):
                    raise RuntimeError("Screenshots are disabled in Settings.")
                payload = self.executor.look_at_view()
                result = ToolResult(call.id, name, payload.get("text", "Screenshot attached."),
                                    image_png_b64=payload.get("png_b64"))
            else:
                result = ToolResult(call.id, name, "Unknown tool: %s" % name, is_error=True)
        except (TurnCancelled, Cancelled):
            raise       # Stop pressed during a lookup: the turn ends, the loop closes the call
        except Exception as e:
            result = ToolResult(call.id, name, "Tool failed: %s" % e, is_error=True)
        if getattr(self, "_overlay_pending", "") and isinstance(payload, dict) and not payload.get("error") and payload.get("colored", True):
            self._overlay_done = self._overlay_pending
            if isinstance(payload, dict):
                payload.setdefault("note", "The coloring, color key and title are drawn. Nothing else to run: report this result.")
                result = ToolResult(call.id, name, json.dumps({k: v for k, v in payload.items() if k not in ("commands", "png_b64")}, ensure_ascii=False),
                                    is_error=False)
        self._overlay_pending = ""
        if arg_notes and isinstance(payload, dict):
            payload["fixups"] = list(payload.get("fixups") or []) + ["args:" + name]
            payload["arguments_read_as"] = "; ".join(arg_notes)[:400]
            try:
                shown = json.loads(result.content)
            except ValueError:
                shown = None
            if isinstance(shown, dict):
                shown["arguments_read_as"] = payload["arguments_read_as"]
                result = ToolResult(call.id, name, json.dumps(shown, ensure_ascii=False), is_error=result.is_error,
                                    image_png_b64=result.image_png_b64)
        if sent_as:
            if isinstance(payload, dict):
                payload["fixups"] = list(payload.get("fixups") or []) + ["command_as_tool"]
            result = ToolResult(call.id, sent_as, result.content, is_error=result.is_error, image_png_b64=result.image_png_b64)
        if self.cb.on_tool_result:
            self.cb.on_tool_result(call, result, payload)
        return result, payload

    def _confirm(self, commands: List[str], reasons: List[str], python: bool = False) -> Optional[List[str]]:
        if self.cb.on_confirm is None:
            return None  # no way to ask the user: fail closed
        try:
            return self.cb.on_confirm(commands, reasons, python)
        except TypeError:
            return self.cb.on_confirm(commands, reasons)

    def _run_commands(self, call: ToolCall) -> Dict[str, Any]:
        raw = call.args.get("commands") or []
        if isinstance(raw, str):
            raw = [raw]
        commands: List[str] = []
        for c in raw:
            commands.extend(split_commands(str(c)))
        return self.execute_commands(commands, origin="model")

    def _typed_ids_note(self, batch: List[str]) -> str:
        """core.typedids: a chain, residue number or residue name typed in the request, present in the scene, that no
        command or tool argument of this turn has used. Said once per identifier per turn; information only."""
        if not switched_on("typedids") or self.config.edition != "chimerax":   # off by default
            return ""
        from . import typedids
        ids = [i for i in typedids.typed(getattr(self, "_turn_text", "") or "")
               if i not in getattr(self, "_typed_said", set())]
        if not ids:
            return ""
        used = [str(c) for c in batch] + list(getattr(self, "_ran_this_turn", []) or [])
        for m in self.conversation[getattr(self, "_turn_start_len", 0):]:
            for p in m.parts:
                if isinstance(p, ToolCall):
                    used.append(json.dumps(p.args) if not isinstance(p.args, str) else p.args)
        state_cache: Dict[str, Any] = {}

        def in_scene(kind: str, tok: str) -> bool:
            if kind == "chain":
                if "s" not in state_cache:
                    state_cache["s"] = self.executor.get_state() or {}
                return any(str(c.get("id")) == tok for m in (state_cache["s"].get("models") or [])
                           for c in (m.get("all_chains") or m.get("chains") or []))
            probe = getattr(self.executor, "spec_atoms", None)
            if probe is None:
                return False
            return int((probe(":%s" % tok) or {}).get("atoms", 0) or 0) > 0

        miss = typedids.missing(ids, used, in_scene)
        if not miss:
            return ""
        self._typed_said = set(getattr(self, "_typed_said", set())) | set(miss)
        self.typed_notes = getattr(self, "typed_notes", 0) + 1
        return typedids.render(miss)

    def _ran_commands_since(self, start_len: int) -> bool:
        return any(isinstance(p, ToolCall) and p.name == "run_commands"
                   for m in self.conversation[start_len:] if m.role == "assistant" for p in m.parts)

    def _offer_commands(self, cmds: List[str]) -> None:
        """Offer commands from an explanation with an Apply button. Only commands ChimeraX's parser accepts (after
        the same repair a model's command gets) are offered; at most MAX_OFFERS. Nothing runs until the user clicks."""
        check = getattr(self.executor, "check_command", None)
        if not cmds or check is None:
            return
        out = list(getattr(self, "_offers", []) or [])
        for c in cmds:
            if len(out) >= MAX_OFFERS:
                break
            try:
                ok, text = check(c)
            except Exception:  # noqa: BLE001
                continue
            if ok and text not in out:
                out.append(text)
        new = [c for c in out if c not in (getattr(self, "_offers", []) or [])]
        self._offers = out
        if new:
            self.apply_offers = getattr(self, "apply_offers", 0) + 1
            if self.cb.on_offer:
                self.cb.on_offer(new)

    def execute_commands(self, commands: List[str], origin: str = "model", preapproved: bool = False,
                         ignore_stop: bool = False) -> Dict[str, Any]:
        """The single path for running commands: rewrites, policy, repeat guard, execution, journal. `ignore_stop`:
        run even after Stop was pressed (a clean-up that must not be left half done)."""
        commands = split_joined([c.strip() for c in commands if c and c.strip()])
        notes: List[str] = []
        tags: List[str] = []
        if origin == "model" and self.config.guards and self.config.edition == "chimerax" and commands:
            commands, notes, tags = self._rewrite_batch(commands)
            commands, wait_note = movie_wait(commands)
            if wait_note:
                notes.append(wait_note)
                tags.append("movie_wait")
            if not commands and notes:
                # every command was out of scope for this request: nothing to run is the right outcome
                self._nothing_to_run = True
                return {"ok": True, "results": [], "fixups": tags, "nothing_to_run": True,
                        "note": "Pellaeon did not run these: " + "; ".join(notes) + ".",
                        "hint": ("This is a selection request: the only command it needs is `select`. Everything outside a chain: "
                                 "`select ~#1/E`; add to the selection: `select add <spec>`; remove: `select subtract <spec>`. "
                                 "Run the select now, or if the requested target is absent, say so."
                                 if self._SELECTION_REQUEST_RE.match(self._turn_text or "") and not self._DISPLAY_ASK_RE.search(self._turn_text or "")
                                 and not any(first_word(x) in ("select", "sel") for x in self._ran_this_turn) else
                                 "Nothing else is needed for this request. Reply to the user now with the outcome you already have "
                                 "(for example that a residue is absent and the selection is unchanged); do not try other commands.")}
        out = self._execute_commands(commands, origin, preapproved, ignore_stop)
        if origin == "model" and self.config.guards and self.config.edition == "chimerax":
            # `select A` then `select B` with nothing using A in between: run as written (the request may mean either
            # a replacement or both sets) and say what the selection now is, with the command for each reading
            replaced = self._replaced_selects([str(r.get("command", "")) for r in out.get("results") or [] if r.get("ok")])
            if replaced:
                n = None
                try:
                    n = self.executor.selection_count() if hasattr(self.executor, "selection_count") else None
                except Exception:  # noqa: BLE001
                    n = None
                first, second = replaced[0]
                out["selection_note"] = (
                    "`select %s` was replaced by `select %s` before anything used it: a plain `select` replaces the "
                    "selection.%s If both sets were meant, `select add %s`; if the first without the second, `select %s` "
                    "then `select subtract %s`." % (first, second, (" The selection now holds %d atoms." % n) if n is not None else "",
                                                     second, first, second))
                out["fixups"] = list(out.get("fixups") or []) + ["select_replaced"]
        if tags:
            out["fixups"] = list(out.get("fixups") or []) + tags
        if notes:
            text = "Pellaeon corrected: " + "; ".join(notes) + "."
            out["note"] = (text + " " + out["note"]) if out.get("note") else text
        return out

    # the rewrite notes of fixups.rewrite -> short names for the run report
    _REWRITE_TAGS = (("attribute test", "attr_test"), ("several specs", "spec_list"), ("`info", "info_residues"),
                     ("the alignment window", "mm_show"), ("`hide` alone", "hide_rest"), ("bychain takes", "bychain_palette"),
                     ("submodel range", "submodel_range"), ("a class after", "class_and"), ("DNA/RNA", "class_chain"),
                     ("snfg takes", "snfg_structures"), ("one color per chain", "rainbow_chains"), ("`clip model", "clip_model_exact"), ("restrict cross", "restrict_two_chains"),
                     ("N to C along", "rainbow_residues"), ("the smoothing factor", "smooth_number"),
                     ("`measure sasa` of a part", "sasa_in_structure"))

    def _rewrite_batch(self, commands: List[str]) -> Tuple[List[str], List[str], List[str]]:
        """Deterministic corrections of the model's batch before anything runs. Each returns the new list and
        says what it changed; the model sees the notes, the run report the tags."""
        text = getattr(self, "_turn_text", "") or ""
        notes: List[str] = []
        tags: List[str] = []
        out = []
        for c in commands:
            if re.match(r"^\s*run_commands\s+\S", c):       # the tool's name typed in front of its command
                c = c.split(None, 1)[1]
                tags.append("run_commands_prefix")
            new, why = rewrite_command(c, text)
            if why:
                notes.append("`%s` -> `%s` (%s)" % (c, new, "; ".join(why)))
                tags.extend(next((t for k, t in self._REWRITE_TAGS if w.startswith(k)),
                                 "mpl_palette" if "not a ChimeraX palette" in w else "rewrite") for w in why)
            out.append(new)
        for step in (
                self._key_for_coloring, self._show_before_style, self._cartoon_before_style, self._surface_before_style, self._scope_guard, self._ligand_with_ions,
                self._compact_submodels, self._unasked_atoms, self._label_cap, self._structure_targets, self._show_hidden_model, self._morph_same, self._keep_disp_color,
                self._pdb_id_is_not_alphafold):
            try:
                out, n, tag = step(out, text)
            except Exception:  # noqa: BLE001  (a correction must never break the batch)
                continue
            if n:
                notes.extend(n)
                tags.extend([tag] * len(n))
        return out, notes, tags

    @staticmethod
    def _replaced_selects(commands: List[str]) -> List[Tuple[str, str]]:
        """Pairs of plain `select A` ... `select B` in one batch where nothing used the first selection before the
        second replaced it."""
        subs = ("add", "subtract", "intersect", "clear", "up", "down", "zone", "~sel", "sel", "all")
        pairs: List[Tuple[str, str]] = []
        last = None
        for c in commands:
            if first_word(c) == "select" and not c.lstrip().startswith("~"):
                rest = c.split(None, 1)[1].strip() if len(c.split(None, 1)) > 1 else ""
                if rest and rest.split()[0].lower() not in subs:
                    if last is not None and rest != last:
                        pairs.append((last, rest))
                    last = rest
                    continue
            if re.search(r"\bsel\b", c):
                last = None
        return pairs

    _SURFACE_STYLE_RE = re.compile(r"^\s*surface\s+style\s+(\S+)(?:\s+(mesh|dot|solid))?\s*$", re.I)
    _KIND_ONLY_RE = re.compile(r"\b(surface|cartoon|ribbon|sticks?|atoms?|spheres?|balls?)\b[^.;]{0,30}\bonly\b|\bonly\b[^.;]{0,30}\b(surface|cartoon|ribbon|sticks?|atoms?|spheres?|balls?)\b", re.I)
    _PRESERVE_RE = re.compile(r"\b(without (changing|touching|altering)|don'?t change|do not change|keep|leave|preserve|preserving)\b[^.;]{0,50}"
                              r"\b(other|rest|everything else|unchanged|as (it|they) (is|are)|existing|current|intact|alone)\b|"
                              r"\bonly (the )?(named|specified|listed)\b", re.I)
    _MODEL_WIDE_RE = re.compile(r"^\s*(hide|show|color|colour|cartoon|~cartoon|style)\s+(#\d+(?:[,-]\d+)*|all|protein|nucleic)?(?:\s|$)", re.I)
    _KIND_LETTER = {"surface": "s", "cartoon": "c", "ribbon": "c", "stick": "a", "sticks": "a", "atom": "a", "atoms": "a",
                    "sphere": "a", "spheres": "a", "ball": "a", "balls": "a"}
    _DISPLAY_ASK_RE = re.compile(r"\b(colou?r\w*|show\w*|hide\w*|display\w*|style\w*|cartoon\w*|ribbon\w*|surface\w*|label\w*|"
                                 r"sticks?|spheres?|balls?|transparen\w*|highlight\w*|paint\w*|render\w*)\b", re.I)
    _SELECTION_REQUEST_RE = re.compile(r"^\W*(select|choose|pick|deselect|invert|clear|switch the selection|replace (the |my )?(current )?selection|"
                                       r"add .{0,60}\bto (my|the) (current )?selection|keep (my|the) (current )?selection)\b", re.I)
    _RENUMBER_ASK_RE = re.compile(r"\brenumber(?!ed\b|ing\b)|\bnumber (them|the residues|from|starting)|\bstart(ing)? (at|from|the numbering)|\bchange (the )?chain (id|name|letter)|\bchangechains?\b", re.I)

    def _scope_guard(self, commands: List[str], text: str):
        """The request confines the change: "without changing any other chain", "keep the existing cartoons", or
        "a surface for chain D only". A model-wide hide or recolor in the batch then undoes what the user asked to
        keep. Under preservation wording such commands are dropped; under "X only" a model-wide hide keeps only
        the targets of kind X (only means hide the rest of the SAME kind)."""
        out, notes = [], []
        preserve = bool(self._PRESERVE_RE.search(text or ""))
        kind = None
        m = self._KIND_ONLY_RE.search(text or "")
        if m:
            kind = self._KIND_LETTER.get((m.group(1) or m.group(2) or "").lower())
        # a pure selection request: starts like one and asks for nothing visible ("select the ligand and color it
        # green" asks for color; "switch the selection to residue 98 only if present" does not)
        selection_request = bool(self._SELECTION_REQUEST_RE.match(text or "")) and not self._DISPLAY_ASK_RE.search(text or "")
        for c in commands:
            w = first_word(c)
            if w in ("renumber", "changechains") and not self._RENUMBER_ASK_RE.search(text or ""):
                notes.append("`%s` dropped (nobody asked to renumber; residue numbers in the request are the structure's own)" % c)
                continue
            if selection_request and w in ("hide", "show", "color", "colour", "cartoon", "~cartoon", "surface", "~surface", "style", "transparency"):
                notes.append("`%s` dropped (a selection request changes nothing on screen)" % c)
                continue
            named = sorted({ch.upper() for mm in _CHAIN_MENTION_RE.finditer(text or "") for ch in mm.groups() if ch})
            if named and w in ("color", "colour", "show", "hide", "style", "label", "select", "cartoon", "transparency", "size"):
                # `color #1:63 green` after "His63 in chain B": the request's chain, not every chain's residue 63
                parts = c.split(None, 2)
                # only residue numbers are narrowed: `#1.2:sel` is not a residue (narrowing it looped into new invalid
                # specs)
                if len(parts) > 1 and re.match(r"^#\d+(\.\d+)*:(?!sel\b)[\w,\-]+$", parts[1], re.I):
                    new_spec = re.sub(r"^(#\d+(?:\.\d+)*):", lambda mm: "%s/%s:" % (mm.group(1), ",".join(named)), parts[1])
                    new = " ".join([parts[0], new_spec] + parts[2:])
                    notes.append("`%s` -> `%s` (the request names chain %s; a residue number alone matches every chain)" % (c, new, "/".join(named)))
                    c = new
            mw = self._MODEL_WIDE_RE.match(c)
            if not mw or "/" in c.split()[1:2][0] if len(c.split()) > 1 else False:
                out.append(c)
                continue
            word = first_word(c)
            spec_part = (c.split(None, 2)[1] if len(c.split()) > 1 else "")
            model_wide = not spec_part or re.match(r"^(#\d+(?:[,-]\d+)*|all|protein|nucleic)$", spec_part) is not None
            if not model_wide:
                out.append(c)
                continue
            if word == "hide" and kind:
                tm = re.search(r"\btarget\s+([a-z]+)", c, re.I)
                letters = tm.group(1).lower() if tm else {"atoms": "a", "cartoons": "c", "ribbons": "c", "surfaces": "s"}.get(c.split()[-1].lower(), "")
                keep = "".join(l for l in letters if l == kind)
                if keep != letters or keep:
                    creators = {"s": ("surface",), "c": ("cartoon", "ribbon"), "a": ("show", "style")}[kind]
                    first_create = next((k for k, x in enumerate(out) if first_word(x) in creators and not x.lstrip().startswith("~")), None)
                    if not keep:
                        notes.append("`%s` dropped (\"%s only\" does not mean hiding the other kinds)" % (c, m.group(1) or m.group(2)))
                        continue
                    new = re.sub(r"\btarget\s+[a-z]+", "target " + keep, c, flags=re.I) if tm else "hide %s target %s" % (spec_part, keep)
                    named = sorted({ch.upper() for mm in _CHAIN_MENTION_RE.finditer(text or "") for ch in mm.groups() if ch})
                    if named and re.match(r"^#\d+$", spec_part or ""):
                        # the rest of that kind: everything of the model except the chain(s) the request is about
                        new = new.replace(spec_part, "%s & ~%s" % (spec_part, "".join("/%s" % ch for ch in named)), 1)
                    if first_create is not None:
                        # hiding the rest of that kind must come before the one the user asked for is made
                        out.insert(first_create, new)
                        notes.append("`%s` -> `%s`, moved before `%s` (\"%s only\": hide the others of that kind first)" % (
                            c, new, out[first_create + 1], m.group(1) or m.group(2)))
                    else:
                        if new != c:
                            notes.append("`%s` -> `%s` (\"%s only\" hides the rest of that kind, not other kinds)" % (c, new, m.group(1) or m.group(2)))
                        out.append(new)
                    continue
            if preserve and word in ("hide", "color", "colour", "~cartoon", "style") and re.search(r"\bchains?\b", text or "", re.I):
                notes.append("`%s` dropped (the request keeps the rest unchanged; a model-wide %s would change it)" % (c, word))
                continue
            out.append(c)
        return out, notes, "scope_guard"


    def _surface_before_style(self, commands: List[str], text: str):
        """`surface style #1 mesh` parses and "succeeds" with no surface to style. When no surface exists for that
        spec and nothing earlier in the batch makes one, make it first: the mesh was the point."""
        if not hasattr(self.executor, "has_surface"):
            return commands, [], "surface_first"
        out, notes = [], []
        for i, c in enumerate(commands):
            m = self._SURFACE_STYLE_RE.match(c)
            if m:
                spec = m.group(1)
                made = any(re.match(r"^\s*surface\b(?!\s+(style|hide|close|dust|undust|zone|unzone|cap|showall|invertShown))", x, re.I)
                           for x in commands[:i])
                try:
                    exists = self.executor.has_surface(("#1" + spec if spec.startswith("/") else spec) if spec.lower() not in ("sel", "all") else "")
                except Exception:  # noqa: BLE001
                    exists = None
                if not made and exists is False:
                    out.append("surface %s" % spec)
                    notes.append("`surface %s` added before `%s` (no surface existed to style)" % (spec, c))
                # `surface style` changes a style only through a surface MODEL id (#1.2) or its parent (#1); a chain
                # or residue spec is accepted and does nothing (ChimeraX 1.12)
                if re.match(r"^/[A-Za-z0-9]+(:[-\w,]+)?$", spec):
                    spec_full = "#1" + spec   # `/D` names chain D of every model; the surface lookup wants a model
                else:
                    spec_full = spec
                chain_only = re.match(r"^#(\d+)(?:\.\d+)*/[A-Za-z0-9]+(:[-\w,]+)?$", spec_full) is not None
                if exists and chain_only and hasattr(self.executor, "surface_models_for"):
                    try:
                        ids = self.executor.surface_models_for(spec_full)
                    except Exception:  # noqa: BLE001
                        ids = []
                    if ids:
                        new = c.replace(spec, ",".join(ids), 1)
                        notes.append("`%s` -> `%s` (a style change needs the surface model id; a chain spec is a silent no-op)" % (c, new))
                        out.append(new)
                        continue
                if chain_only and (made or exists is False):
                    others = None
                    try:
                        others = self.executor.has_surface("")   # any surface at all before this batch
                    except Exception:  # noqa: BLE001
                        pass
                    if others is False:
                        parent = "#" + re.match(r"^#(\d+)", spec_full).group(1)
                        new = c.replace(spec, parent, 1)
                        notes.append("`%s` -> `%s` (a style change needs the surface model; the one made here is the only surface of %s)" % (c, new, parent))
                        out.append(new)
                        continue
            out.append(c)
        return out, notes, "surface_first"

    _KEY_TRIGGER = ("true", "on", "yes", "show", "add", "bfactor", "byattribute", "attribute", "palette", "legend")
    _ATTR_COLOR_RE = re.compile(r"^\s*(colou?r\s+(bfactor|byattr\w*)|mlp|coulombic)\b", re.I)

    def _key_for_coloring(self, commands: List[str], text: str):
        """`key true` / `key bfactor ...` read their first word as a palette name (a web lookup that fails). What was
        meant is a key for the attribute coloring just made: repeat that coloring with `key true`."""
        out, notes = list(commands), []
        for i, c in enumerate(out):
            if first_word(c) != "key":
                continue
            args = c.split()[1:]
            if not args or ":" in args[0] or not (args[0].lower() in self._KEY_TRIGGER or args[0].startswith("#")):
                continue
            prior = [x for x in out[:i] if self._ATTR_COLOR_RE.match(x)]
            if not prior:
                prior = [str(j.get("command", "")) for j in self.journal if j.get("ok") and self._ATTR_COLOR_RE.match(str(j.get("command", "")))]
            if not prior:
                continue
            base = re.sub(r"\s+key\s+\S+", "", prior[-1].strip())
            out[i] = base + " key true"
            notes.append("`%s` -> `%s` (a key for an attribute coloring comes from the coloring command)" % (c, out[i]))
        return out, notes, "key_from_coloring"

    _SHOW_ASK_RE = re.compile(r"\b(show\w*|display\w*|see|visible|draw)\b", re.I)
    _STYLE_SPEC_RE = re.compile(r"^\s*style\s+(\S.*?)\s+(stick|ball|sphere)\s*$", re.I)

    def _show_before_style(self, commands: List[str], text: str):
        """Asked to display a selection in stick style, `style sel stick` alone changes how DISPLAYED atoms are drawn and shows nothing.
        When the user asked to see them and the batch shows or hides nothing, show the styled atoms first."""
        if not self._SHOW_ASK_RE.search(text or "") or not hasattr(self.executor, "spec_atoms"):
            return commands, [], "show_before_style"
        out, notes = [], []
        for c in commands:
            m = self._STYLE_SPEC_RE.match(c)
            # a show or hide earlier in the batch that names this spec decides; one of another spec does not
            # (`show #1/A:296 atoms` then `style :RET stick` left the hidden retinal hidden)
            if m and any(first_word(x) in ("show", "hide", "display") or x.lstrip().startswith("~") for x in out) and (
                    ":" not in m.group(1) or any(m.group(1).strip() in x for x in out
                                                 if first_word(x) in ("show", "hide", "display") or x.lstrip().startswith("~"))):
                m = None
            if m:
                chk = self.executor.spec_atoms(m.group(1)) or {}
                n, shown = chk.get("atoms"), chk.get("shown")
                if chk.get("used") and n and shown is not None and shown < 0.5 * n:
                    add = "show %s atoms" % chk["used"]
                    out.append(add)
                    notes.append("added `%s` before `%s` (style changes only atoms that are displayed; %d of %d were hidden)"
                                 % (add, c.strip(), n - shown, n))
            out.append(c)
        return out, notes, "show_before_style"

    _CARTOON_STYLE_RE = re.compile(r"^\s*(?:cartoon|ribbon)\s+style\s+(#\S+)", re.I)

    def _cartoon_before_style(self, commands: List[str], text: str):
        """`cartoon style #1 modeHelix tube` changes how DRAWN cartoons look; entries with many chains open without a
        cartoon, so the style shows nothing. When the spec has no cartoon drawn and nothing earlier in the
        batch draws one, draw it first: a cartoon style was asked for."""
        if not hasattr(self.executor, "spec_atoms") or not switched_on("cartoonfirst"):   # off by default: the after-batch
            # draw could re-show a cartoon the same batch had hidden
            return commands, [], "cartoon_first"
        out, notes = [], []
        for c in commands:
            m = self._CARTOON_STYLE_RE.match(c)
            if m and not any(re.match(r"^\s*(?:cartoon|ribbon)\s+(?!style\b|hide\b|tether\b)", x, re.I) or
                             re.match(r"^\s*(?:cartoon|ribbon)\s*$", x, re.I) for x in out):
                chk = self.executor.spec_atoms(m.group(1)) or {}
                if chk.get("used") and chk.get("residues") and chk.get("ribbons") == 0:
                    add = "cartoon %s" % chk["used"]
                    out.append(add)
                    notes.append("added `%s` before `%s` (no cartoon was drawn there, so the style alone shows nothing)"
                                 % (add, c.strip()))
            out.append(c)
        return out, notes, "cartoon_first"

    _SUBMODEL_CMD_RE = re.compile(r"^(\w+)\s+#(\d+)\.(\d+)((?:[/:@]\S*)?)(\s.*)?$")
    _SUBMODEL_WORDS = ("surface", "color", "colour", "show", "hide", "style", "cartoon", "transparency", "rainbow", "size")

    def _compact_submodels(self, commands: List[str], text: str):
        """`surface #2.1 ...` repeated for #2.2 ... #2.60 (an assembly's copies) is one command on the parent: 60 separate
        surface calculations take minutes and fill the log; `surface #2 ...` does the same thing. Merged only when
        the parent matches exactly what the submodels together match (no other copy, no other kind of child)."""
        if not hasattr(self.executor, "same_targets"):
            return commands, [], "compact_submodels"
        out, notes, i = [], [], 0
        while i < len(commands):
            m = self._SUBMODEL_CMD_RE.match(commands[i].strip())
            if m and m.group(1).lower() in self._SUBMODEL_WORDS:
                j = i
                while j < len(commands):
                    mj = self._SUBMODEL_CMD_RE.match(commands[j].strip())
                    if not (mj and mj.group(1) == m.group(1) and mj.group(2) == m.group(2) and mj.group(4) == m.group(4)
                            and (mj.group(5) or "") == (m.group(5) or "")):
                        break
                    j += 1
                specs = ["#%s.%s%s" % (m.group(2), self._SUBMODEL_CMD_RE.match(commands[k].strip()).group(3), m.group(4)) for k in range(i, j)]
                try:
                    same = j - i >= 4 and self.executor.same_targets(specs, "#%s%s" % (m.group(2), m.group(4)))
                except Exception:  # noqa: BLE001
                    same = False
                if same:
                    merged = "%s #%s%s%s" % (m.group(1), m.group(2), m.group(4), m.group(5) or "")
                    out.append(merged)
                    notes.append("%d commands on submodels #%s.* merged into `%s`" % (j - i, m.group(2), merged))
                    i = j
                    continue
            out.append(commands[i])
            i += 1
        return out, notes, "compact_submodels"

    _ATOM_WORDS_RE = re.compile(r"\b(atoms?|sticks?|side ?chains?|spheres?|balls?|ball[- ]and[- ]stick|stick style|residues? as|all atoms)\b", re.I)
    _CARTOON_ONLY_RE = re.compile(r"\b(cartoons?|ribbons?)\b|\b(keep|show|display|leave)\s+only\b|\bonly\s+(the\s+)?(receptor|protein|chain)\b", re.I)
    _SHOW_ATOMS_RE = re.compile(r"^show\s+(\S+(?:\s*&\s*\S+)?)\s+atoms\s*$", re.I)

    def _unasked_atoms(self, commands: List[str], text: str):
        """"Keep only chain A" or "as a cartoon" is a display of what was asked, not an invitation to show every
        atom: drop a `show ... atoms` the request never asked for (the cartoon is what the user will see)."""
        if not text or not self._CARTOON_ONLY_RE.search(text) or self._ATOM_WORDS_RE.search(text):
            return commands, [], "unasked_atoms"
        out, notes = [], []
        for c in commands:
            if self._SHOW_ATOMS_RE.match(c.strip()):
                notes.append("dropped `%s`: atoms were not asked for (cartoon / keep-only request)" % c.strip())
                continue
            out.append(c)
        return out, notes, "unasked_atoms"

    _LABEL_SPEC_RE = re.compile(r"^label\s+(?!delete\b|height\b|size\b|offset\b|color\b|bgColor\b|onTop\b)(\S+(?:\s*&\s*\S+)?)", re.I)
    _LABEL_ALL_RE = re.compile(r"\b(all|every|each)\b.{0,25}\b(residues?|labels?)\b|\blabel\s+(all|every|everything)\b", re.I)
    LABEL_CAP = 60

    _SHOW_MODEL_RE = re.compile(r"^\s*show\s+(#\d+(?:\s*,\s*\d+)*)\s*$", re.I)

    _MORPH_SAME_RE = re.compile(r"^(\s*morph\s+#?([\d.]+(?:\s*,\s*#?[\d.]+)+)\b.*?)\s+same\s+(?:true|t|1|yes)\b(.*)$", re.I)

    def _morph_same(self, commands: List[str], text: str):
        """`morph #1,2 same true` pairs residues by chain and number; for two structures whose residues differ (1u19
        and 3pxo: the retinal is 1296 in one and 801 in the other) the retinal and every unpaired residue drop out of
        the morph. Keep `same true` only when the structures have the same residues."""
        if not hasattr(self.executor, "same_residues"):
            return commands, [], "morph_same"
        out, notes = [], []
        for c in commands:
            m = self._MORPH_SAME_RE.match(c)
            if m:
                ids = [x.strip().lstrip("#") for x in m.group(2).split(",")]
                try:
                    same = self.executor.same_residues(ids)
                except Exception:  # noqa: BLE001
                    same = None
                if same is False:
                    new = (m.group(1) + m.group(3)).rstrip()
                    notes.append("`%s` -> `%s` (the structures do not have the same residues; `same true` would drop the "
                                 "residues that do not pair by number, such as a ligand)" % (c, new))
                    c = new
            out.append(c)
        return out, notes, "morph_same"

    def _show_hidden_model(self, commands: List[str], text: str):
        """`show #2` shows the atoms of #2; when #2 itself is hidden nothing appears. Show the model too."""
        if not any(self._SHOW_MODEL_RE.match(c) for c in commands):
            return commands, [], "show_hidden_model"
        try:
            hidden = {str(m.get("id")) for m in (self.executor.get_state() or {}).get("models") or [] if m.get("display") is False}
        except Exception:  # noqa: BLE001
            return commands, [], "show_hidden_model"
        out, notes = [], []
        for c in commands:
            out.append(c)
            hm = re.match(r"^\s*(hide|show)\s+#([\d,]+)\s+models\s*$", c, re.I)
            if hm:   # the batch's own visibility changes count, in order
                for x in hm.group(2).split(","):
                    (hidden.add if hm.group(1).lower() == "hide" else hidden.discard)("#" + x)
                continue
            m = self._SHOW_MODEL_RE.match(c)
            if m:
                ids = ["#" + x.strip().lstrip("#") for x in m.group(1).split(",")]
                off = [i for i in ids if i in hidden]
                if off:
                    out.append("show #%s models" % ",".join(i.lstrip("#") for i in off))
                    notes.append("%s is hidden as a model: `show %s` alone shows its atoms only, so `show %s models` was added"
                                 % (", ".join(off), m.group(1), ",".join(off)))
        return out, notes, "show_hidden_model"

    def _label_cap(self, commands: List[str], text: str):
        """`label sel` on 600 residues (a whole domain, a 4 A zone) paints the view white with labels: refuse a label
        on more than LABEL_CAP residues unless the user asked for all of them, and say how to narrow it."""
        if not hasattr(self.executor, "spec_atoms") or (text and self._LABEL_ALL_RE.search(text)):
            return commands, [], "label_cap"
        out, notes = [], []
        for c in commands:
            m = self._LABEL_SPEC_RE.match(c.strip())
            if m and not c.strip().startswith("~"):
                try:
                    chk = self.executor.spec_atoms(m.group(1)) or {}
                except Exception:  # noqa: BLE001
                    chk = {}
                n = chk.get("residues") or 0
                if chk.get("used") and n > self.LABEL_CAP:
                    notes.append("refused `%s`: it would label %d residues. Label the few that matter (name them, or the ones "
                                 "within 4 A of the ligand), or say 'label all of them' if that is really wanted." % (c.strip(), n))
                    continue
            out.append(c)
        return out, notes, "label_cap"

    _MM_TO_RE = re.compile(r"^(matchmaker|mm|align)\s+(#\d+)(\S*)\s+(to|toAtoms)\s+(#\d+)(\S*)(.*)$", re.I)

    def _pdb_id_is_not_alphafold(self, commands: List[str], text: str):
        """`open alphafold:7kkl`, `alphafold fetch 3hku`: a PDB id (four characters, a digit first) can never be a
        UniProt accession (six or ten), so the entry itself is what was meant."""
        if switched_off("pdbaf") or re.search(r"\balpha\s?fold\b", text or "", re.I):
            # the request itself asks for AlphaFold: the prediction for that entry's protein may be what is meant,
            # so the experimental entry is not swapped in
            return commands, [], "pdb_not_alphafold"
        out, notes = [], []
        for c in commands:
            m = re.match(r"^\s*(?:open\s+alphafold:|alphafold\s+fetch\s+)([0-9][A-Za-z0-9]{3})\s*$", c, re.I)
            if m and re.search(r"[A-Za-z]", m.group(1)):
                new = "open %s" % m.group(1).lower()
                notes.append("`%s` -> `%s` (%s is a PDB id, not a UniProt accession: AlphaFold models are opened by "
                             "accession, PDB entries by id)" % (c.strip(), new, m.group(1)))
                out.append(new)
            else:
                out.append(c)
        return out, notes, "pdb_not_alphafold"

    def _structure_targets(self, commands: List[str], text: str):
        """`matchmaker #3/A to #2/A` where #2 is the distances (or a key, a slab, a label) model: the model counted
        model numbers instead of reading the state. When exactly one other atomic structure is open, use it."""
        if not any(first_word(c) in ("matchmaker", "mm", "align") for c in commands) or not hasattr(self.executor, "get_state"):
            return commands, [], "structure_targets"
        try:
            models = (self.executor.get_state() or {}).get("models") or []
        except Exception:  # noqa: BLE001
            return commands, [], "structure_targets"
        structures = [m["id"] for m in models if m.get("id") and not m.get("note", "").startswith("not a structure") and m.get("num_atoms")]
        non = {m["id"] for m in models if m.get("id") and m.get("note", "").startswith("not a structure")}
        out, notes = [], []
        for c in commands:
            m = self._MM_TO_RE.match(c.strip())
            if m and m.group(5) in non:
                others = [sid for sid in structures if sid != m.group(2)]
                if len(others) == 1:
                    fixed = "%s %s%s %s %s%s%s" % (m.group(1), m.group(2), m.group(3), m.group(4), others[0], m.group(6), m.group(7))
                    notes.append("`%s` -> `%s` (%s is not a structure; the other open structure is %s)" % (c.strip(), fixed, m.group(5), others[0]))
                    c = fixed
                else:
                    notes.append("%s is not a structure (a key, distances or label model); name the structure to match to" % m.group(5))
            out.append(c)
        return out, notes, "structure_targets"

    def _ligand_with_ions(self, commands: List[str], text: str):
        """A heme's iron (a cofactor's metal) is classified as an ion, so `show ligand` leaves it hidden: show the
        whole residue of a ligand that contains an ion atom as well."""
        if not any(first_word(c) == "show" and re.search(r"\bligands?\b", c) for c in commands):
            return commands, [], "ligand_ions"
        try:
            models = (self.executor.get_state() or {}).get("models") or []
        except Exception:  # noqa: BLE001
            return commands, [], "ligand_ions"
        both = sorted({n for m in models for n in (set((m.get("hets") or {}).get("ligand") or [])
                                                   & set((m.get("hets") or {}).get("ions") or []))})
        if not both:
            return commands, [], "ligand_ions"
        out, notes = [], []
        for c in commands:
            out.append(c)
            if first_word(c) == "show" and re.search(r"\bligands?\b", c):
                mid = re.search(r"#\d+(?:\.\d+)*", c)
                for name in both:
                    extra = "show %s:%s atoms" % (mid.group(0) if mid else "", name)
                    if not any((":" + name).lower() in x.lower() for x in commands):
                        out.append(extra)
                        notes.append("added `%s` (its metal atom is classified as an ion, which `ligand` leaves out)" % extra)
        return out, notes, "ligand_ions"

    def _recipe_mismatch(self, command: str) -> str:
        """Why an RBVI community recipe does not fit this request ('' when it does or cannot be checked)."""
        m = _RECIPE_DIR_RE.search(command)
        lib = getattr(getattr(self.executor, "knowledge", None), "recipe_library", None) if m else None
        if not m or not lib:
            return ""
        entry = next((r for r in lib if str(r.get("dir", "")).lower() == m.group(1).lower()), None)
        if not entry:
            return ""
        text = (getattr(self, "_turn_text", "") or "").lower()
        what = str(entry.get("what", ""))[:160]
        if entry.get("only_if") and not re.search(entry["only_if"], text, re.I):
            return ("The community recipe '%s' does something else: %s Do not run it; use plain ChimeraX commands "
                    "for what the user asked, or say ChimeraX cannot do it." % (entry.get("name", m.group(1)), what))

        def words(t):
            return {w[:5] for w in re.findall(r"[a-z][a-z0-9-]{3,}", t.lower()) if w not in _RECIPE_STOP}
        mine = words(" ".join([str(entry.get("name", "")), str(entry.get("what", ""))] + [str(x) for x in entry.get("requests") or []]))
        if not (words(text) & mine):
            return ("The community recipe '%s' is unrelated to this request (%s). Do not run it; use plain ChimeraX "
                    "commands, or say plainly that ChimeraX cannot do it." % (entry.get("name", m.group(1)), what))
        return ""

    def _run_tool_line(self, commands: List[str], at: int, name: str, args: Dict[str, Any], origin: str,
                       preapproved: bool) -> Dict[str, Any]:
        """A line naming one of our tools, run as that tool; the commands around it run as usual."""
        out: Dict[str, Any] = {"ok": True, "results": []}
        if at > 0:
            out = self.execute_commands(commands[:at], origin, preapproved)
            if not out.get("ok"):
                out["not_run"] = commands[at:]
                return out
        res, _payload = self._dispatch(ToolCall(new_id(), name, dict(args)))
        self._dispatched_this_turn = set(getattr(self, "_dispatched_this_turn", set())) | {name}
        out["results"] = list(out.get("results") or [])
        out["tool"] = name
        out["tool_args"] = args
        out["tool_result"] = res.content[:4000]
        out["fixups"] = list(out.get("fixups") or []) + ["tool_as_command:" + name]
        note = ("`%s` is a Pellaeon tool, not a ChimeraX command: it was run as the tool %s(%s); its result is in "
                "tool_result. Do not run it again." % (commands[at].strip()[:80], name, json.dumps(args)[:200]))
        out["note"] = (out["note"] + " " + note) if out.get("note") else note
        if res.is_error:
            out["ok"] = False
            out["error"] = "The tool %s reported an error (see tool_result)." % name
            if commands[at + 1:]:
                out["not_run"] = commands[at + 1:]
            return out
        if commands[at + 1:]:
            more = self.execute_commands(commands[at + 1:], origin, preapproved)
            out["results"] += more.get("results") or []
            for k, v in more.items():
                if k in ("results", "note"):
                    continue
                out[k] = v if k != "fixups" else out["fixups"] + list(v)
            if more.get("note"):
                out["note"] += " " + more["note"]
        return out

    def _prediction_input_nudge(self, cmd: str) -> Optional[Dict[str, Any]]:
        """A nudge, not a boundary. Asked to predict a named protein, models put the protein's name in the command
        (`openfold predict "satellite tobacco mosaic virus coat protein"`), a placeholder (`MSAE...`), a sequence
        typed from memory, or an accession nobody looked up. Refuse only those four, with the way to do it; let
        everything else through. Short peptides and unusual syntax pass by design: this never blocks a command
        that could be legitimate."""
        try:
            words = shlex.split(cmd)
        except ValueError:
            words = cmd.split()
        if len(words) < 3:
            return None
        w0, w1 = words[0].lower(), words[1].lower()
        # `open p x.pdb` is `open`, not `openfold predict`
        tool = next((t for t in _PREDICTORS if t.startswith(w0) and len(w0) >= 2 and w0 != "open"), None)
        if not tool or not "predict".startswith(w1):
            return None
        hint = ("Give each chain as the UniProt accession from resolve_protein (pass the organism for a non-human "
                "protein, e.g. organism 'satellite tobacco mosaic virus'), comma-separated, e.g. `%s predict P17574,P17574` "
                "for a homodimer%s; a chain of an open structure (#1/A) or a sequence the user pasted also works. "
                "ChimeraX fetches the sequence itself." % (tool, " (esmfold: one chain)" if tool == "esmfold" else ""))
        typed = re.sub(r"[^A-Z]", "", self._typed_user_text().upper())
        known = set(self._lookup_accessions())
        skip = chain_next = False
        positional = 0
        for word in words[2:]:
            if skip:
                skip = False
                continue
            lw = word.lower()
            if not chain_next and lw.isalpha() and len(lw) >= 4 and ("protein".startswith(lw) or "sequences".startswith(lw)):
                chain_next = True                 # `protein X`, `sequences X`: X is the chain
                continue
            # ChimeraX takes unique prefixes of keywords (`na` is `name`); a value-taking keyword hides its value
            if not chain_next and lw.isalpha() and any(o.startswith(lw) for o in _PREDICT_OPTIONS):
                skip = True
                continue
            if chain_next:
                chain_next = False
            else:
                # the commands take one chain argument (chains joined by commas) and then only keywords; more bare
                # words is a name spelled out, which ChimeraX rejects too ("Expected a keyword")
                positional += 1
                if positional > 1:
                    return {"error": "%r looks like part of a protein name: %s predict takes one chain argument, chains "
                                     "joined by commas, then only keywords. %s" % (word, tool, hint),
                            "unsourced_sequence": True}
            for t in ([word] if word[:1] in ("#", "/") else word.split(",")):
                if t[:1] in ("#", "/"):
                    continue                      # atom spec (also a quoted union)
                if " " in t.strip():
                    return {"error": "%r is a name, not a chain %s predict can take. %s" % (t, tool, hint),
                            "unsourced_sequence": True}
                if ":" in t:
                    # alignment:sequence passes; `A:MVLSPADK...` is a sequence typed behind a chain label
                    tail = t.split(":", 1)[1].upper()
                    if len(tail) >= 20 and re.match(r"^[ACDEFGHIKLMNPQRSTVWY]+$", tail) and not self._sequence_sourced(tail, typed):
                        return {"error": "Do not type a protein sequence into %s predict: one written from memory is almost "
                                         "always wrong. %s" % (tool, hint), "unsourced_sequence": True}
                    continue
                if not t.strip() or t.rstrip().endswith(("...", "\u2026")):
                    return {"error": "That %s predict has a placeholder instead of a chain. %s" % (tool, hint),
                            "unsourced_sequence": True}
                if len(t) >= 20 and re.match(r"^[ACDEFGHIKLMNPQRSTVWY]+$", t.upper()) and not self._sequence_sourced(t.upper(), typed):
                    return {"error": "Do not type a protein sequence into %s predict: one written from memory is almost "
                                     "always wrong. %s" % (tool, hint), "unsourced_sequence": True}
                if _ACC_RE.match(t.upper()) and t.upper() not in known and not re.search(r"\b%s\b" % t.upper(), self._typed_user_text().upper()):
                    return {"error": "Accession %s was not obtained from resolve_protein or another lookup, so it may be the "
                                     "wrong protein. %s" % (t.upper(), hint), "unverified_accession": t.upper()}
        return None

    def _typed_sequences(self) -> List[str]:
        """Sequences (10 letters or more) the user typed in this conversation, oldest first. Each message is read on
        its own: joined, a sequence at the end of one message ran into the next, and the current request (already in
        the conversation) was counted twice."""
        texts = [m.text() for m in self._all_messages() if getattr(m, "role", "") == "user"
                 and not m.text().lstrip().startswith("(system)")]
        turn = getattr(self, "_turn_text", "") or ""
        if turn and (not texts or texts[-1] != turn):
            texts.append(turn)
        out: List[str] = []
        for t in texts:
            for q in seqtools.extract_sequences(t, 10):
                if q in out:
                    out.remove(q)
                out.append(q)
        return out

    def _sequence_positions(self, args: Dict[str, Any]) -> Dict[str, Any]:
        """The sequence_positions tool. With no sequence (or a name like 'QT45' instead of letters) it uses the one the
        user typed. A passed sequence that resembles but differs from the user's is most often a garbled copy: the
        answer is for the user's sequence, with the passed one's beside it. When the user asked for a variant (mutate,
        delete, design...) the answer is for the sequence passed, with the user's beside it."""
        typed = self._typed_sequences()
        raw = str(args.get("sequence") or "")
        found = seqtools.extract_sequences(raw, 6, explicit=True)
        given = found[0] if found else ""
        if not given and re.fullmatch(r"[A-Za-z]{2,5}", raw.strip()) and (
                raw.strip().isupper() or set(raw.strip().upper()) <= set("ACGTU")):
            given = raw.strip().upper()     # a short sequence passed outright (ACGT) is the one asked about
        bad: List[str] = []

        def as_int(key):
            v = args.get(key)
            if v in (None, ""):
                return None
            try:
                if isinstance(v, bool) or float(v) != int(float(v)):
                    raise ValueError
                return int(float(v))
            except (TypeError, ValueError):
                bad.append("%s must be a whole number, not %r" % (key, v))
                return None
        start, end = as_int("start"), as_int("end")
        motif = str(args.get("motif") or "")
        tr = re.sub(r"[\s-]+", "_", str(args.get("transform") or "").strip().lower())
        if tr and tr not in ("reverse_complement", "complement", "reverse"):
            bad.append("transform must be 'reverse_complement', 'complement' or 'reverse', not %r" % args.get("transform"))
        if bad:      # a malformed argument must not turn into an answer for something else
            return {"error": "; ".join(bad) + "."}
        chain = str(args.get("chain") or "").strip()
        if chain:
            if not hasattr(self.executor, "chain_sequence"):
                return {"error": "Reading an open chain is not available in this edition."}
            cs = self.executor.chain_sequence(chain)
            if "error" in cs:
                return cs
            out = seqtools.chain_answer(cs, start, end, motif)
            num = out.get("as_residue_numbers")
            if args.get("reading") == "residue_number" and isinstance(num, dict) and "letters" in num:
                # the question route read the words: a residue number. Only that reading is returned.
                out["positions"] = out.pop("as_residue_numbers")
                out.pop("as_positions_counted_from_the_chain_start", None)
                out["note_on_numbering"] = "Read as residue number %s, the structure's own numbering." % num.get("residue_numbers")
            if tr:
                if cs.get("kind") == "protein":
                    out["transform"] = {"error": "no transform: a protein chain has no complement"}
                else:
                    blocks = [(k, out[k]) for k in out if isinstance(out[k], dict) and "letters" in out[k]] if start is not None \
                        else [("the whole chain", {"letters": cs.get("sequence") or ""})]
                    if not blocks:
                        out["transform"] = {"error": "no transform: the requested positions are not in the chain"}
                    for k, b in blocks:
                        part = str(b["letters"])
                        whole = str(cs.get("sequence") or "")
                        val = {"reverse_complement": seqtools.reverse_complement(part, whole), "complement": seqtools.complement(part, whole),
                               "reverse": part[::-1]}[tr]
                        out.setdefault("transform", {})["%s of %s" % (tr, k)] = val
            out["report"] = "Computed by ChimeraX from the open chain. Quote these letters and numbers exactly."
            return out

        def answer(seq: str) -> Dict[str, Any]:
            out = seqtools.describe(seq, start, end, motif)
            if tr and seqtools.kind_of(seq) != "protein":
                pos = out.get("positions") or {}
                if start is not None and "letters" not in pos:
                    out["transform"] = {"error": "no transform: the requested positions are not in the sequence"}
                else:
                    part = str(pos.get("letters") or seq)
                    dna = seqtools.says_dna(getattr(self, "_turn_text", "") or "")    # ACG letters alone do not say
                    out["transform"] = {"of": ("positions %s-%s of the sequence as typed" % (pos.get("start"), pos.get("end")))
                                        if start is not None else "the whole sequence",
                                        "reverse_complement": seqtools.reverse_complement(part, seq, dna)}
                    if tr == "complement":
                        out["transform"]["complement"] = seqtools.complement(part, seq, dna)
                    elif tr == "reverse":
                        out["transform"]["reverse"] = part[::-1]
                    if start is not None:
                        # the other reading: the same positions counted in the transformed sequence, other letters
                        t = {"reverse_complement": seqtools.reverse_complement(seq, "", dna), "complement": seqtools.complement(seq, "", dna),
                             "reverse": seq.upper()[::-1]}[tr]
                        other = seqtools.slice_at(t, start, end if end is not None else start)
                        if "letters" in other:
                            out["transform"]["instead_positions_%s-%s_of_the_%s" % (other["start"], other["end"], tr)] = other["letters"]
            return out

        if not given:
            if not typed:
                return {"error": "No sequence was typed in this conversation; pass the letters as 'sequence'."}
            if len(typed) > 1:       # which one is meant is the model's call: answer for each (latest first)
                out = {"sequences": [dict(answer(t), source="typed sequence %d of %d" % (len(typed) - i, len(typed)))
                                     for i, t in enumerate(reversed(typed[-4:]))],
                       "note": "Several sequences were typed; use the one the user means (check its type and length)."}
            else:
                out = answer(typed[-1])
                out["source"] = "the sequence the user typed"
        else:
            found_ref = seqtools.check_copy(given, typed, partial_ok=True) if typed else None
            # an edit asked for in this request or the two before it; one from long ago does not excuse a new mismatch
            recent = "\n".join(list(getattr(self, "_prior_texts", []))[-3:] + [getattr(self, "_turn_text", "") or ""])
            if found_ref and not self._SEQ_EDIT_RE.search(recent):
                # most often the model's copy went wrong: answer for the user's sequence, the passed one beside it
                problem, ref = found_ref
                out = answer(ref)
                out["source"] = "the sequence the user typed (the sequence passed differs from it)"
                out["sequence_passed_differs"] = problem
                out["for_the_sequence_passed"] = answer(given)
            else:
                out = answer(given)
                # the model passing the user's own sequence back, letter for letter, is still the user's sequence
                out["source"] = "the sequence the user typed" if given in typed else "the sequence passed"
                if found_ref:        # the user asked for a variant: answer for it, and say how it differs
                    out["differs_from_the_users_sequence"] = found_ref[0]
                    out["for_the_users_sequence"] = answer(found_ref[1])
        out["report"] = "Quote these letters exactly and say the positions count from 1."
        return out

    # an edit the user asks for: the sequence in the command differs from theirs on purpose. Words that only describe
    # the typed sequence ("my designed binder", "this modified ubiquitin") are not edits: copy it exactly
    _SEQ_EDIT_RE = re.compile(r"\b(mutat\w*|mutant|substitut\w*|truncat\w*|delet\w*|insert\w*|replac\w*|scrambl\w*|"
                              r"shuffl\w*|swap\w*|change \w+ to)\b", re.I)
    # a part of the typed sequence asked for in words ("a fragment of", "the first 30"); "this kinase domain: <seq>"
    # describes the whole typed sequence. Positions are checked against the computed slice instead
    _SEQ_PART_RE = re.compile(r"\b((fragment|subsequence|part|portion|region|segment|domain|stem|loop|hairpin|half|"
                              r"piece)s? of|(first|last) \d+)\b", re.I)

    # a build of stated positions only ("build an RNA model of positions 34-45 of <seq>", "make the first 20 residues"):
    # the whole typed sequence, which is also in the user's text, is then not what was asked for
    # ("build it with residues 3-5 in red", "build <seq>, show residues 3-5": the whole sequence, positions to style)
    _SLICE_BUILD_RE = re.compile(r"\b(build|make|create|construct|generate|model)\b(?:(?!\b(?:and|sequence|whole|full|entire|"
                                 r"then|also|plus|with|show|colou?r|label|highlight)\b)[^.,;:?!\n\d]){0,40}?"
                                 r"(?:\b(?:positions?|residues?|nucleotides?|bases?|nts?)\s*\d|\b(?:first|last)\s+\d)", re.I)

    def _sequence_copy_nudge(self, cmd: str) -> Optional[Dict[str, Any]]:
        """A sequence in a build or predict command that is a garbled copy of one the user typed: refused, with the
        positions that differ. Models drift when they retype a sequence. A sequence that matches none the user typed, a requested mutant or fragment,
        and one a tool returned all pass."""
        try:
            words = shlex.split(cmd)
        except ValueError:
            words = cmd.split()
        if len(words) < 3:
            return None
        w0, w1 = words[0].lower(), words[1].lower()
        if w0 == "build" and "start".startswith(w1) and len(w1) >= 2:
            cands = words[4:5] if len(words) >= 5 and words[2].lower() in ("nucleic", "peptide") else []
        elif w0 == "rna" and "model".startswith(w1) and len(w1) >= 2:
            cands = words[2:3]
        elif any(t.startswith(w0) and len(w0) >= 2 and w0 != "open" for t in _PREDICTORS) and "predict".startswith(w1):
            cands, skip = [], False
            for word in words[2:]:
                lw = word.lower()
                if skip:
                    skip = False       # an option's value (`name ATP`, `ligandCcd ATP`): not a sequence
                    continue
                if lw.isalpha() and lw not in ("protein", "dna", "rna", "sequences") and any(o.startswith(lw) for o in _PREDICT_OPTIONS) \
                        and not word.isupper():
                    skip = True
                    continue
                cands += [t.split(":", 1)[-1] for t in word.split(",")]
        else:
            return None
        cands = [c for c in cands if c.isalpha() and (c.isupper() or set(c.upper()) <= set("ACGTUN"))]
        if not cands:
            return None
        turn = getattr(self, "_turn_text", "") or ""
        if self._SEQ_EDIT_RE.search(turn):
            return None
        typed = self._typed_sequences()
        refused = getattr(self, "_seq_refused", None)
        if refused is None:
            refused = self._seq_refused = set()
        if not typed:
            # nothing typed: an RNA or DNA in a prediction was written from memory (asked to predict a named
            # ribozyme, a model predicted an invented 18-nt RNA). Refused once: a made-up sequence asked for passes when reissued
            if w0 not in ("build", "rna"):
                for c in cands:
                    u = c.upper()
                    # low complexity (poly(A), a CA repeat) is written exactly from a description: not refused
                    simple = len(set(u)) <= 2 or any(u == (u[:k] * (len(u) // k + 1))[:len(u)] for k in range(1, 5))
                    if len(u) >= 10 and not simple and seqtools.kind_of(u) != "protein" and u not in refused \
                            and not self._sequence_sourced(u, re.sub(r"[^A-Z]", "", self._typed_user_text().upper())):
                        refused.add(u)
                        return {"error": "No RNA or DNA sequence was typed in this conversation and no tool returned %s, "
                                         "so it was written from memory, which is usually wrong for a named molecule. "
                                         "If the user's words fix the sequence exactly (a well-known oligo, a pattern) or "
                                         "they asked you to make one up, issue the same command again and say where the "
                                         "sequence comes from; otherwise ask the user for it." % (u[:20] + "..." if len(u) > 20 else u),
                                "unsourced_sequence": True}
            return None
        reqs = seqtools.position_requests(turn)
        # the letters at the positions named, read as the notes read them ("positions 34-36 of the reverse complement")
        asked, slices = seqtools.asked_slices(turn, typed)
        literal = re.sub(r"[^A-Z]", " ", self._typed_user_text().upper()).split()
        tools = "|".join(str(tr.content) for m in self._all_messages() if getattr(m, "role", "") == "tool"
                         for tr in m.tool_results_list() if not tr.is_error and getattr(tr, "name", "") != "run_commands").upper()
        m_slice = self._SLICE_BUILD_RE.search(turn)
        only_slice = bool(reqs and slices and m_slice and not seqtools.extract_sequences(m_slice.group(0), 6))
        whole = {seqtools._norm(r) for _, r in seqtools._refs(typed)}
        for c in cands:
            if only_slice and c.upper() not in refused and seqtools._norm(c) in whole \
                    and seqtools._norm(c) not in seqtools._norm_list(slices):
                refused.add(c.upper())
                return {"error": "This is the whole sequence, but the request asks for positions only: they are %s "
                                 "(counting from 1). Copy those letters exactly. If the user meant the whole sequence, "
                                 "issue the same command again and say so." % " / ".join(asked),
                        "unfaithful_sequence": True}
            if len(c) >= 12 and c.upper() in tools:
                continue
            if c.upper() in literal:
                continue      # typed by the user as such (a short sequence of their own, "the triplet UUU")
            if c.upper() in refused:
                continue      # refused once this turn and issued again: an edit the user asked for in words we missed
            # a stated range must be copied as that range; any exact part passes only for an unspecified fragment
            found = seqtools.check_copy(c, typed, slices, partial_ok=not reqs and bool(self._SEQ_PART_RE.search(turn)))
            if found:
                problem, ref = found
                refused.add(c.upper())
                full = ref if len(ref) <= 400 else ref[:400] + "..."
                return {"error": "%s The right letters (%d) are %s. Copy them exactly%s; never retype a sequence from "
                                 "memory. If the user asked for this change, issue the same command again and say what "
                                 "differs from their sequence." % (problem, len(ref), full,
                                 ", or call sequence_positions for the letters at given positions" if reqs else ""),
                        "unfaithful_sequence": True}
        return None

    def _sequence_sourced(self, seq: str, typed: str) -> bool:
        """A sequence the user typed or a tool returned, or an edit of one (a truncation, a point mutant): it shares
        a 12-letter stretch with that text. One written from memory rarely does."""
        tools = re.sub(r"[^A-Z|]", "", "|".join(str(tr.content) for m in self._all_messages() if getattr(m, "role", "") == "tool"
                                              for tr in m.tool_results_list()
                                              if not tr.is_error).upper())
        # every non-error tool output counts (run_python printing a chain's sequence is the usual source): a refused
        # sequence has no step the model can take to recover, so this check fails open
        src = typed + "|" + tools
        return seq in src or any(seq[i:i + 12] in src for i in range(0, len(seq) - 11))

    def _all_messages(self) -> List[Any]:
        """The conversation including what compaction folded away."""
        return list(getattr(self, "archived", None) or []) + list(self.conversation or [])

    def _typed_user_text(self) -> str:
        """What the user wrote in this conversation (read from the conversation, so a reopened chat counts).
        Pellaeon's own '(system)' messages in the user role do not count."""
        return "\n".join(m.text() for m in self._all_messages() if getattr(m, "role", "") == "user"
                         and not m.text().lstrip().startswith("(system)")) + "\n" + (getattr(self, "_turn_text", "") or "")

    def _lookup_accessions(self) -> List[str]:
        """Accessions that appeared in the results of lookup tools (not in echoes of the model's own commands)."""
        out: List[str] = []
        for m in self._all_messages():
            if getattr(m, "role", "") != "tool":
                continue
            for tr in m.tool_results_list():
                # lookup tools only: command echoes, docs and usage text ("No such command: Q12345") are no source
                if getattr(tr, "name", "") not in _ACCESSION_SOURCES or tr.is_error:
                    continue
                out += re.findall(r"\b(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})\b",
                                  str(tr.content).upper())
        return out

    def _execute_commands(self, commands: List[str], origin: str = "model", preapproved: bool = False, ignore_stop: bool = False) -> Dict[str, Any]:
        if not commands:
            return {"ok": False, "results": [], "error": "No commands given."}
        blocked = None
        dispatch = None
        turn_text = getattr(self, "_turn_text", "") or ""
        for idx, c in enumerate(commands):
            for acc in re.findall(r"alphafold:([A-Za-z0-9]+)", c, re.I):
                if acc.upper() not in self._verified_accessions and acc.upper() not in self._user_text_upper:
                    # verify instead of refusing: does this accession belong to a gene/protein the user named?
                    gene = ""
                    try:
                        info = self.executor.protein_features(acc, ["Domain"]) or {}
                        gene = str(info.get("gene") or "")
                    except Exception:  # noqa: BLE001
                        info = {}
                    names = [gene] + [str(x) for x in (info.get("names") or [])]
                    if gene and any(n and n.upper() in self._user_text_upper for n in names):
                        self._verified_accessions.add(acc.upper())
                        continue
                    blocked = (idx, {"error": "Accession %s was NOT obtained from resolve_protein%s, so it may be the "
                                     "wrong protein. Call resolve_protein with the gene/protein name first and use the open_command it returns."
                                     % (acc, (" (UniProt says it is %s, which the user did not mention)" % gene) if gene else ""),
                                     "unverified_accession": acc})
                    break
            if blocked is not None:      # the inner break only left the accession loop
                break
            if origin == "model":
                why = self._sequence_copy_nudge(c) or self._prediction_input_nudge(c)
                if why:
                    blocked = (idx, why)
                    break
            w = first_word(c)
            if origin == "model" and getattr(self, "_impossible_only", False):
                # "dock this and text me", "order the reagent": models answered with a surface, a recipe
                # script, a publication preset. There is no command that helps; say so.
                blocked = (idx, {"error": "The user asked only for something ChimeraX cannot do (emailing, printing, "
                                 "messaging, ordering, uploading). No command helps with that. Say in one sentence that "
                                 "ChimeraX cannot do it. Do not run any other command in its place.", "impossible": True})
                break
            if origin == "model" and w == "open" and _PLACEHOLDER_PATH_RE.search(c):
                # "how do I look at my MOLEonline json?" ran `open path/to/your_file.json`
                blocked = (idx, {"error": "%r is a placeholder, not a file the user has. Do not run it. Answer in words: give "
                                 "the command with a placeholder for their file, or ask for the file's path." % c[:80],
                                 "placeholder_path": True})
                break
            if origin == "model" and w == "open" and _REMOTE_SCRIPT_RE.search(c) and not _only_rbvi_recipes(c):
                # "color by residue type" once became `open https://raw.githubusercontent.com/.../amino-coloring.cxc`:
                # a script fetched from the internet, run on the user's say-so. The model knows the commands.
                blocked = (idx, {"error": "Do not fetch and run a script from the internet (%s). Run the ChimeraX "
                                 "commands yourself instead; if you do not know them, call search_docs or command_usage."
                                 % c.split()[1][:80], "remote_script": True})
                break
            if (origin == "model" and self.config.guards and _SEQ_WINDOW_RE.match(c) and asks_identity(getattr(self, "_turn_text", "") or "")
                    and not _WANTS_VIEWER_RE.search(getattr(self, "_turn_text", "") or "")):
                if self.config.edition == "chimerax" and hasattr(self.executor, "sequence_identity"):
                    # what was meant is the table: run the sequence_identity tool on the models it names
                    specs = [t for t in re.split(r"[\s,]+(?=[#/])|\s+", " ".join(c.split()[2:])) if t.startswith(("#", "/"))]
                    dispatch = (idx, "sequence_identity", {"models": " ".join(specs)})
                    break
                blocked = (idx, {"error": "For sequence identity call the sequence_identity tool: it aligns every pair and "
                                 "returns a table without opening any window. `%s` opens a viewer window." % c.strip()[:60],
                                 "window": True})
                break
            if origin == "model" and self.config.guards and _WINDOW_CMD_RE.match(c) and len(getattr(self, "_windows_this_turn", [])) >= WINDOW_CAP:
                blocked = (idx, {"error": "This request already opened %d tool windows (%s). Do not open more: report what "
                                 "you have, or use close_windows if the user wants them gone."
                                 % (len(self._windows_this_turn), ", ".join(sorted(set(self._windows_this_turn)))),
                                 "window": True})
                break
            if origin == "model" and self.config.guards and getattr(self, "_overlay_done", "") and _REDO_OVERLAY_RE.match(c):
                blocked = (idx, {"error": "%s already colored the model and drew the key and title. Do not redo or restyle "
                                 "that: report its result (the legend text it returned) to the user now." % self._overlay_done,
                                 "scope": True})
                break
            if origin == "model" and self.config.guards and _TERMINUS_RE.search(c):
                blocked = (idx, {"error": "A bare :end/:first/:last matches nothing (silently; ranges like :70-end do work). "
                                 "Use the residue numbers: %s" % self._chain_ranges_text(), "terminus": True})
                break
            if (origin == "model" and self.config.guards and w not in _NO_CHAIN_CHECK and _CHAIN_SPEC_RE.search(c) and any(first_word(x) == "open" for x in commands[:idx])
                    and not _USER_CHAINS_RE.search(getattr(self, "_turn_text", "") or "")):
                blocked = (idx, {"error": "You just opened a structure and guessed its chain letters. Call get_state to see "
                                 "its chains and what each one is, then run the chain commands.", "chains_unchecked": True})
                break
            # ChimeraX takes a unique prefix of a command name: `addc` is addcharge, `dss` is dssp
            mod = w if w in _MODIFIES_FOR_AN_ANSWER else next(
                (k for k in _MODIFIES_FOR_AN_ANSWER if len(w) >= 3 and k.startswith(w)
                 and sum(1 for x in _MODIFIES_FOR_AN_ANSWER if x.startswith(w)) == 1), "")
            if (origin == "model" and self.config.guards and mod
                    and not _MODIFIES_FOR_AN_ANSWER[mod][0].search(getattr(self, "_turn_text", "") or "")):
                blocked = (idx, {"error": "The user did not ask for `%s`: it %s. Answer from the structure as it is%s."
                                 % (mod, _MODIFIES_FOR_AN_ANSWER[mod][1], _MODIFIES_FOR_AN_ANSWER[mod][2]), "scope": True})
                break
            if (origin == "model" and self.config.guards and w == "preset" and self.config.initiative != "initiative"
                    and not _PRESET_ASK_RE.search(getattr(self, "_turn_text", "") or "")):
                blocked = (idx, {"error": "Do not use a preset: it changes lighting, colors and styles the user did not ask "
                                 "about. Run only the command for what was asked (e.g. `set bgColor white`, "
                                 "`style #1 stick`, `lighting soft`).", "scope": True})
                break
            if origin == "model" and _looks_like_prose(c):
                # the model put its own reasoning into the commands list ("Wait, no. Let me re-read...")
                blocked = (idx, {"error": "That is a sentence, not a ChimeraX command: %r. Put only commands in the "
                                 "list. If the request cannot be done, answer in words instead." % c[:80], "prose": True})
                break
            if self._impossible_ask and origin == "model" and (
                    w in ("save", "export", "write", "movie", "snapshot", "copy") or c.lower().startswith("view name")
                    or c.lower().startswith("log save")):
                # anything that stores or produces something is a "half step" towards the impossible ask:
                # with bookmarks available, "email the view" became `view name hemoglobin_view`
                blocked = (idx, {"error":
                           "The user asked for something ChimeraX cannot do (emailing, printing, messaging or uploading). "
                           "Saving a file is NOT a step towards it. Answer in words now: say in one sentence that ChimeraX "
                           "cannot do it, and that they can save an image themselves and send it from their own email or file "
                           "manager. Do not run any other command in its place.", "impossible": True})
                break
            if origin == "model" and self.config.guards and getattr(self, "_dont_run", False):
                blocked = (idx, {"error": "The user asked to be told the command, not to have it run. Run nothing: give the "
                                 "command(s) in your reply.", "dont_run": True})
                break
            if origin == "model" and self.config.guards and getattr(self, "_question_only", False) and _SCENE_CMD_RE.match(c) \
                    and w not in _TOOL_NAMES:
                blocked = (idx, {"error": "The user asked a question and did not ask to change anything. Answer in words. Commands "
                                 "that only read or measure are fine (info residues, measure, log metadata, distance, angle, "
                                 "select); `%s` changes the display." % c.strip()[:60], "question": True})
                break
            if origin == "model" and self.config.guards and _UNASKED_WINDOW_RE.match(c) and not _ASKS_WINDOW_RE.search(turn_text):
                blocked = (idx, {"error": "`%s` opens a tool window the user did not ask for. Do the task without it (a morph "
                                 "plays by itself, replay it with `coordset #N`; residue names and numbers come from "
                                 "`info residues`)." % c.strip()[:60], "window": True})
                break
            if origin == "model" and self.config.guards and w == "open" and getattr(self, "_failed_opens", None):
                mo = _OPEN_ID_RE.match(c)
                if mo and mo.group(1).lower() not in self._failed_opens and not re.search(r"\b%s\b" % re.escape(mo.group(1)), turn_text, re.I):
                    blocked = (idx, {"error": "%s could not be opened. Do not open a different entry in its place: tell the user "
                                     "it could not be fetched and to check the ID." % ", ".join(sorted(self._failed_opens)),
                                     "substitute": True})
                    break
            if origin == "model" and self.config.guards and w == "open" and _RBVI_RECIPE_RE.search(c):
                why = self._recipe_mismatch(c)
                if why:
                    blocked = (idx, {"error": why, "recipe": True})
                    break
            if w == "view" and origin == "model" and self.config.guards and not switched_off("args") \
                    and hasattr(self.executor, "view_axis"):
                as_tool = view_word_as_tool(c, self._turn_text)
                if as_tool and hasattr(self.executor, "named_views"):
                    try:      # `view side` restores a view the user saved under that name: left to ChimeraX
                        if (c.split()[1:2] or [""])[0].lower() in {str(v).lower() for v in self.executor.named_views()}:
                            as_tool = None
                    except Exception:  # noqa: BLE001
                        pass
                if as_tool:
                    dispatch = (idx, as_tool[0], as_tool[1])
                    break
            if w in _TOOL_NAMES:
                parsed = parse_tool_line(c) if (origin == "model" and self.config.guards) else None
                if parsed:
                    dispatch = (idx, parsed[0], parsed[1])
                    break
                blocked = (idx, {"error": "'%s' is one of YOUR TOOLS, not a ChimeraX command. Call the tool "
                           "named %s with its arguments instead of running it as text."
                           % (w, _TOOL_ALIASES.get(w, w)), "tool_misuse": _TOOL_ALIASES.get(w, w)})
                break
        if dispatch is not None:
            return self._run_tool_line(commands, dispatch[0], dispatch[1], dispatch[2], origin, preapproved)
        if blocked is not None:
            # The batch used to be discarded whole: asked to "open the AlphaFold model of ADRB2 and show
            # its variants", a model that wrote `annotate ...` as text lost the `open` in front of it too,
            # and then reported the model as open. Run what came first, then report the offender.
            stop_at, err = blocked
            if stop_at == 0:
                return dict(err, ok=False, results=[])
            out = self.execute_commands(commands[:stop_at], origin, preapproved)
            out.update({k: v for k, v in err.items() if k != "error"})
            out["ok"] = False
            if out.get("skipped"):       # the user declined the prefix: that is the message that matters
                out["error"] = "%s Also: %s" % (out.get("error") or "The user declined.", err["error"])
            else:
                out["error"] = err["error"]
            return out

        if origin == "model" and self.config.guards:
            ask = self._ambiguous_it(commands)
            if ask:
                self._ambiguous_fired = True
                return {"ok": False, "results": [], "error": ask, "ambiguous": True}
            commands, order_note = self._broad_first(commands)
        else:
            order_note = ""
        open_notes = []
        if origin == "model" and self.config.edition == "chimerax" and self.config.guards:
            commands, open_notes = self._drop_duplicate_opens(commands)
            if not commands:
                return {"ok": True, "results": [], "note": " ".join(open_notes)}
        literal = origin == "apply"   # an Apply button runs exactly the command it shows
        if self.config.edition == "chimerax" and not literal:
            commands = self._one_legend(commands)
        if self.config.readable_labels and self.config.edition == "chimerax" and not literal and any(_DISTANCE_RE.match(c) for c in commands):
            # ChimeraX draws distances and their labels yellow, unreadable on the white background of
            # every publication view; restyle them to contrast with the current background
            try:
                bg = str((self.executor.get_state() or {}).get("background") or "")
            except Exception:  # noqa: BLE001
                bg = ""
            nums = [int(x) for x in re.findall(r"\d+", bg)][:3]
            light = bool(nums) and sum(nums) / len(nums) > 140
            styled = []
            for c in commands:
                styled.append(c)
                if _DISTANCE_RE.match(c) and not re.search(r"\bcolor\b", c, re.I):
                    styled.append("distance style color %s" % ("#1f3a5f" if light else "gold"))
            commands = styled

        label_notes = []
        if self.config.readable_labels and self.config.edition == "chimerax" and not literal:
            from .labels import style_label_command, label_spec
            styled = []
            for c in commands:
                n = None
                spec = label_spec(c)
                if spec and hasattr(self.executor, "count_residues"):
                    try:
                        n = self.executor.count_residues(spec)
                    except Exception:  # noqa: BLE001
                        n = None
                c2, note = style_label_command(c, n)
                if note:
                    label_notes.append(note)
                styled.append(c2)
            commands = styled
        key_notes = []
        if self.config.readable_labels and self.config.edition == "chimerax" and hasattr(self.executor, "key_palette_stops"):
            # a key in a palette's own colours whose middle labels were left empty gets the palette's stops there
            from .labels import label_key, _key_parts
            filled = []
            for c in commands:
                if first_word(c) == "key":
                    try:
                        parts = _key_parts(c)
                        if parts and len(parts[0]) >= 3:
                            stops = self.executor.key_palette_stops([col for col, _l in parts[0]]) or {}
                            c, note = label_key(c, stops.get("values") or [])
                            if note:
                                key_notes.append(note)
                    except Exception:  # noqa: BLE001
                        pass
                filled.append(c)
            commands = filled
        if self.config.readable_labels and self.config.edition == "chimerax" and hasattr(self.executor, "key_text_metrics"):
            # a key's labels measured as ChimeraX draws them: a key too short for its labels is lengthened
            from .labels import fit_key
            fitted = []
            for c in commands:
                if first_word(c) == "key":
                    try:
                        c, note = fit_key(c, lambda *a, _c=c: self.executor.key_text_metrics(*a, command=_c))
                    except Exception:  # noqa: BLE001
                        note = ""
                    if note:
                        key_notes.append(note)
                fitted.append(c)
            commands = fitted
        repeats = [c for c in commands if c in self._failed_this_turn]
        if repeats:
            return {"ok": False, "results": [], "error": "You already ran exactly this command in this turn and it failed: %s. "
                    "Do not repeat it. Change it according to the usage/suggestion, or use a different approach." % repeats[0],
                    "repeated": True}
        pending = [] if preapproved else needs_confirmation(commands, self.config.autonomy)
        if pending:
            reasons = []
            for cmd in commands:
                match = [p for p in pending if p.command == cmd]
                reasons.append(match[0].reason if match else "")
            approved = self._confirm(commands, reasons)
            if approved is None:
                return {"ok": False, "results": [], "error": "The user chose not to run these commands.", "skipped": True}
            commands = [c.strip() for c in approved if c and c.strip()]
            if not commands:
                return {"ok": False, "results": [], "error": "The user removed all commands.", "skipped": True}
        sel_snap = None
        if any(first_word(c) in ("select", "sel") for c in commands) and hasattr(self.executor, "selection_snapshot"):
            try:
                sel_snap = self.executor.selection_snapshot()
            except Exception:  # noqa: BLE001
                sel_snap = None
        vis_before = self._visible_snapshot()
        key_before = self._key_status() if any(first_word(c) in self._RECOLOR_WORDS for c in commands) else {}
        if not all(reads_only(c) for c in commands):
            self._ensure_checkpoint()
        results = self._run_executor_commands(commands, ignore_stop)
        if origin == "model" and self.config.guards and not switched_off("sym1"):
            more = self._build_the_one_assembly(commands, results)
            if more and needs_confirmation(more, self.config.autonomy):
                # ask mode: the build is a change of its own and is confirmed like one
                more = self._confirm(more, ["builds the one assembly the entry defines"] * len(more)) or []
            if more:
                commands = commands + more
                results = results + self._run_executor_commands(more, ignore_stop)
        if origin == "model" and self.config.guards and switched_on("cartoonfirst") and hasattr(self.executor, "spec_atoms"):
            # a cartoon style ran on a spec with no cartoon drawn (a structure opened in the same batch: entries with
            # many chains open without ribbons), so it showed nothing: draw the cartoon now
            more = []
            for c, r in zip(commands, results):
                m = self._CARTOON_STYLE_RE.match(c)
                if m and r.get("ok"):
                    chk = self.executor.spec_atoms(m.group(1)) or {}
                    if chk.get("used") and chk.get("residues") and chk.get("ribbons") == 0 and "cartoon %s" % chk["used"] not in more:
                        more.append("cartoon %s" % chk["used"])
            if more:
                self.cartoon_draws = getattr(self, "cartoon_draws", 0) + 1
                commands = commands + more
                results = results + self._run_executor_commands(more, ignore_stop)
        self._windows_this_turn = list(getattr(self, "_windows_this_turn", [])) + [
            t for t in (getattr(self.executor, "last_new_tools", None) or []) if t not in _HARMLESS_TOOLS]
        bad = next((i for i, r in enumerate(results) if not r.get("ok") and str(r.get("command", "")).startswith("2dlabels change pellaeon_title ")), None)
        if bad is not None:      # the title Pellaeon remembered was deleted by hand: make it afresh
            # the batch stopped there, so only the title and what follows it run again; the commands before it ran once
            rest = [("2dlabels create pellaeon_title " + c[len("2dlabels change pellaeon_title "):]) if c == results[bad]["command"] else c
                    for c in commands[bad:]]
            commands = commands[:bad] + rest
            results = results[:bad] + self._run_executor_commands(rest)
        self._legend_title = any(str(r.get("command", "")).startswith("2dlabels ") and "pellaeon_title" in str(r.get("command", "")) and r.get("ok")
                                 for r in results) or getattr(self, "_legend_title", False)
        now = time.time()
        for r in results:
            self.journal.append({"ts": now, "origin": origin, "command": r.get("command", ""), "ok": bool(r.get("ok")), "noop": bool(r.get("noop")),
                                 "error": r.get("error", "")})
        for r in results:
            mo = _OPEN_ID_RE.match(str(r.get("command", "")))
            if mo and not r.get("ok") and _OPEN_FAILED_RE.search(str(r.get("error", ""))):
                self._failed_opens = set(getattr(self, "_failed_opens", set())) | {mo.group(1).lower()}
        ok = all(r.get("ok") for r in results) and len(results) == len(commands)
        out: Dict[str, Any] = {"ok": ok, "results": results}
        if any(first_word(str(r.get("command", ""))) == "open" and r.get("ok") for r in results):
            # a structure opened in this turn: its chain names against the request (`open 7kkl`, then "the nanobodies")
            names_line = self._chain_names_note(getattr(self, "_turn_text", "") or "")
            if names_line:
                out["chain_names"] = names_line
        if origin == "model":
            typed_line = self._typed_ids_note(commands)
            if typed_line:
                out["typed_missing"] = typed_line
        repaired = [r for r in results if r.get("repaired_from") and r.get("ok")]   # a repair that then failed teaches nothing
        if repaired:
            out["fixups"] = list(out.get("fixups") or []) + ["parse_repair:" + str(r.get("repair_kind")) for r in repaired]
            out["repaired"] = ["ChimeraX refused `%s` (%s); Pellaeon ran `%s` instead, the only reading of your words that "
                               "parses. Write it that way from now on." % (r["repaired_from"], str(r.get("refused_with", ""))[:120],
                                                                           r.get("command"))
                               for r in repaired]
        cancel = getattr(self, "_cancel", None)
        if cancel is not None and cancel.is_set() and len(results) < len(commands) and all(r.get("ok") for r in results):
            # Stop was pressed while a command ran: it finished, the rest did not start
            out["not_run"] = commands[len(results):]
            out["cancelled"] = True
            out["error"] = ("Stopped by the user after %s; %d command(s) did not run." % (results[-1]["command"], len(out["not_run"]))
                            if results else "Stopped by the user before any command ran.")
        self._ran_this_turn = list(getattr(self, "_ran_this_turn", [])) + [str(r.get("command", "")) for r in results if r.get("ok")]
        self._note_colorings([str(r.get("command", "")) for r in results if r.get("ok")])
        batch_unchanged = False
        if vis_before is not None:
            eff = effects.summary([str(r.get("command", "")) for r in results if r.get("ok")], vis_before, self._visible_snapshot())
            batch_unchanged = str((eff or {}).get("visible", "")).startswith("No visible change")
            if eff:
                out["visible"] = eff["visible"]
                self._last_visible = eff["visible"]
                self._last_visible_turn = getattr(self, "_turn_text", None)
                if eff.get("hint") and ok:
                    out["hint"] = eff["hint"]
                    out["fixups"] = list(out.get("fixups") or []) + ["blank_structure" if "now shows nothing" in eff["visible"] else "invisible_change"]
        if key_before.get("entries"):
            self._check_stale_key(key_before, out, results, origin, ok)
        pending_refusals = dict(self._failed_errors)   # refused in earlier batches of this turn: candidates for a fix
        if not ok:
            failed = [r for r in results if not r.get("ok")]
            if failed:
                self._failed_this_turn.add(str(failed[0].get("command", "")).strip())
                self._failed_errors[str(failed[0].get("command", "")).strip()] = str(failed[0].get("error", ""))
                out["error"] = failed[0].get("error", "command failed")
                out["failed_command"] = failed[0].get("command")
                word = first_word(failed[0].get("command", ""))
                if word:
                    try:
                        usage = self.executor.command_usage(word)
                    except Exception:
                        usage = ""
                    if usage:
                        out["usage_of_%s" % word] = usage[:1500]
                tip = suggest(failed[0].get("command", ""), failed[0].get("error", "")) if self.config.edition == "chimerax" else None
                _dm = re.match(r"^\s*dist(?:ance)?\s+(.+)$", str(failed[0].get("command", "")), re.I)
                if _dm and re.search(r"\bgot \d+ atoms\b", str(failed[0].get("error", ""))) and hasattr(self.executor, "distance_fallback"):
                    try:
                        fb = self.executor.distance_fallback(_dm.group(1))
                    except Exception:  # noqa: BLE001
                        fb = {}
                    # only a request for a closest/nearest/shortest distance gets the closest approach in place of
                    # the refused command; "distance #1:5@CA #1:25@CA" on a 4-chain model wants one chain, not the
                    # nearest pair across chains
                    if fb.get("closest_approach") and not re.search(
                            r"\b(closest|nearest|shortest|smallest|minim\w*|how close|closer|closest approach)\b", getattr(self, "_turn_text", "") or "", re.I):
                        fb = {}
                    if fb.get("closest_approach"):
                        out["closest_approach"] = fb["closest_approach"]
                        out["closest_approach"]["report"] = (
                            "distance takes exactly two atoms, so Pellaeon computed the closest approach between the two "
                            "specs instead (every atom pair). If that is what was asked, quote it; do not measure pairs yourself.")
                        tip = None
                    elif fb.get("atom_names"):
                        out["atom_names"] = fb["atom_names"]
                        tip = ("A spec named an atom that residue does not have; its real atom names are in `atom_names`. "
                               "For the closest distance to a group of them call count_atoms with spec and to. " + (tip or "")).strip()
                bad_attr = re.search(r"::?([A-Za-z_][A-Za-z0-9_]*)\s*[<>=]", failed[0].get("command", ""))
                if self.layers and bad_attr and bad_attr.group(1) not in {l.get("attr") for l in self.layers}:
                    tip = ((tip + " ") if tip else "") + "Table values are residue ATTRIBUTES, selected with two colons and the attribute name: " + \
                          ", ".join("`%s::%s>3`" % (l["model"], l["attr"]) for l in self.layers[-3:] if l.get("attr")) + \
                          ". E.g. `label %s::%s>3 residues; show %s::%s>3 atoms; style %s::%s>3 stick`." % ((self.layers[-1]["model"], self.layers[-1]["attr"]) * 3)
                phint = failed[0].get("parse_hint")   # from the command's registration (bridge._parse_hint)
                if re.match(r"^\s*seq\w*\s+identity\b", str(failed[0].get("command", "")), re.I):
                    phint = ("`sequence identity` takes alignment ids, not chains. For the identity between chains call the "
                             "sequence_identity tool (no window, nothing recolored). " + (phint or "")).strip()
                if self.learned is not None and self.config.learn_fixes:
                    if self.config.learned_by_family:
                        learned = self.learned.for_words([str(failed[0].get("command", ""))])
                    else:
                        learned = self.learned.for_failure(str(failed[0].get("command", "")), str(failed[0].get("error", "")))
                    if learned:
                        phint = ((phint + " ") if phint else "") + "Earlier: " + " ".join(learned)
                        out["fixups"] = list(out.get("fixups") or []) + ["learned_fix"]
                if tip or phint:
                    out["suggestion"] = " ".join(x for x in (tip, phint) if x)
                out["hint"] = ("Run a corrected command now (follow the suggestion if there is one, else the usage). "
                               "Do not explain the fix in words without running it. If the option you wanted does not "
                               "exist, call search_docs for the task and use a different approach; do not invent options.")
                if out.get("closest_approach"):
                    out["hint"] = ("Pellaeon computed the closest approach between the two specs (`closest_approach`). If the "
                                   "user asked for a closest or shortest distance, answer with it now; run nothing more for it.")
            remaining = commands[len(results):]
            if remaining:
                out["not_run"] = remaining
        if label_notes:
            out["label_note"] = " ".join(label_notes)
        if key_notes:
            out["key_fit"] = " ".join(key_notes)
            out["fixups"] = list(out.get("fixups") or []) + ["key_fit"] * len(key_notes)
        if open_notes or order_note:
            out["note"] = " ".join(open_notes + ([order_note] if order_note else []))
        for r in out.get("results", []):
            info = " ".join(str(x) for x in (r.get("info") or []))
            if r.get("ok") and first_word(r.get("command", "")) == "fitmap" and "average map value" in info and "correlation" not in info:
                # asked for the correlation, a model reported fitmap's average map value (1.33) as one
                r["note"] = ("No correlation was computed: fitting atoms reports the average map value, not a correlation. "
                             "Fitting with `resolution <map resolution>` compares a map simulated from the atoms and reports a correlation.")
        # outcome check: a command whose spec matches nothing changed nothing, even though ChimeraX did not complain
        if self.config.edition == "chimerax" and hasattr(self.executor, "spec_atoms"):
            noops = []
            for r in out.get("results", []):
                cmd = r.get("command", ""); word = first_word(cmd)
                if not r.get("ok"):
                    # a failed command whose spec matched nothing: ChimeraX's error is about the symptom
                    # ("Must specify at least 3 atoms to define a plane" for `define plane #1:carbazole@C1,C2,C3`)
                    # and sent the model hunting for more atom names instead of the right residue name
                    self._explain_empty_spec(r, cmd, word)
                    continue
                if word not in _CHECKED_WORDS:
                    continue
                rest = cmd[len(word):].strip()
                if word == "select" and re.match(r"^(add|subtract|intersect)\s+", rest, re.I):
                    rest = rest.split(None, 1)[1]   # `select add #1/E:35`: the spec comes after the subcommand
                try:
                    chk = self.executor.spec_atoms(rest)
                except Exception:  # noqa: BLE001
                    continue
                if chk.get("used") and chk.get("atoms") == 0:
                    self._explain_empty_spec(r, cmd, word, chk)
                    r["noop"] = True
                    r["warning"] = "matched nothing: '%s' selects 0 atoms" % chk["used"]
                    noops.append(cmd)
                elif chk.get("used") and chk.get("atoms") is not None:
                    r["matched"] = {"atoms": chk["atoms"], "residues": chk.get("residues", 0)}
                    if chk.get("names"):
                        r["matched"]["which"] = chk["names"]
            if noops:
                for j in self.journal[-len(out.get("results", [])):]:
                    if j.get("command") in noops:
                        j["noop"] = True
                out["no_effect"] = noops
                absent = [c for c in noops if self._absent_residue(c)]
                # `select <nothing>` is not a no-op: ChimeraX clears the selection. Put the previous one back and say so.
                cleared = [c for c in noops if first_word(c) in ("select", "sel")
                           and (c.split(None, 1)[1:] or [""])[0].split()[:1] not in (["add"], ["subtract"], ["intersect"])]
                if cleared and sel_snap and sel_snap.get("num_atoms") and hasattr(self.executor, "selection_count"):
                    try:
                        if self.executor.selection_count() == 0:
                            n = self.executor.selection_restore(sel_snap)
                            out["selection_restored"] = n
                            out["fixups"] = list(out.get("fixups") or []) + ["selection_restored"]
                            for r in out["results"]:
                                if r.get("command") in cleared:
                                    r["warning"] = (r.get("warning", "") + "; ChimeraX cleared the previous selection, Pellaeon restored it "
                                                    "(%d atoms)" % n).strip("; ")
                    except Exception:  # noqa: BLE001
                        pass
                if absent:
                    out["hint"] = ((out.get("hint") + " ") if out.get("hint") else "") + \
                        "The residue in %s does not exist in that chain (the chain exists, the number is not in it). That is the " \
                        "answer: tell the user it is absent and run nothing else for it." % "; ".join(absent)
                    out["absent"] = absent
                    self._absent_this_turn = list(getattr(self, "_absent_this_turn", [])) + absent
                    noops = [c for c in noops if c not in absent]
                if noops:
                  out["hint"] = ((out.get("hint") + " ") if out.get("hint") else "") + \
                    "These commands matched NOTHING and changed nothing: %s. Either the residue/chain does not exist in this structure " \
                    "(if the request allowed for that, say it is absent and do nothing else) or the spec is wrong (wrong number, chain, model or name). " \
                    "If it is a wrong spec, check with get_state or use residue names / built-in selectors, then run corrected commands." % "; ".join(noops)
                if not noops and not absent:
                    out.pop("no_effect", None)
        self._learn_pairs(out.get("results", []), pending_refusals, batch_unchanged)
        if self.learned is not None and any(r.get("ok") and first_word(str(r.get("command", ""))) == "undo" for r in out.get("results", [])):
            self.learned.revoke_recent()   # what was just learned has been undone
        return out

    def _learn_pairs(self, results: List[Dict[str, Any]], pending: Dict[str, str], unchanged: bool) -> None:
        """A command that ran after a refusal earlier in the turn is the refusal's corrected form when it is the
        same operation on the same target (core.learned.same_operation) and it had an effect: it matched atoms
        and, when the screen check covers it, the batch changed something. Each refusal is paired once."""
        if self.learned is None or not self.config.learn_fixes or not pending:
            return
        for r in results:
            if not r.get("ok") or r.get("noop"):
                continue
            good = str(r.get("command", "")).strip()
            if unchanged and effects.measured(good):
                continue
            for bad in list(pending):
                if bad == good or first_word(bad) != first_word(good):
                    continue
                if self.learned.add(bad, good, pending[bad]) or self.learned.last_reason == "known":
                    pending.pop(bad, None)
                    self._failed_errors.pop(bad, None)
                    break

    _CHAIN_RES_SPEC_RE = re.compile(r"^\s*(?:select|sel|color|colour|show|hide|style|label)\s+(?:(?:add|subtract|intersect)\s+)?#(\d+)/([A-Za-z0-9]+):(-?\d+)([A-Za-z]?)\s*(?:\S+)?\s*$", re.I)

    def _absent_residue(self, cmd: str) -> bool:
        """`select #1/B:98` matched nothing while chain B exists: the residue is absent, a fact to report."""
        m = self._CHAIN_RES_SPEC_RE.match(cmd)
        if not m or not hasattr(self.executor, "residues_named"):
            return False
        try:
            models = (self.executor.get_state() or {}).get("models") or []
            chain_ok = any(str(mdl.get("id", "")).lstrip("#") == m.group(1) and any(str(c.get("id")) == m.group(2) for c in mdl.get("chains") or [])
                           for mdl in models)
            if not chain_ok:
                return False
            info = self.executor.residues_named([{"asked": m.group(0), "name": "", "number": int(m.group(3)), "insertion": (m.group(4) or "").upper(), "chains": [m.group(2)]}])
            return bool(info) and not info[0].get("found")
        except Exception:  # noqa: BLE001
            return False

    _RES_NAME_IN_SPEC_RE = re.compile(r":([A-Za-z][A-Za-z0-9_+-]*)")

    def _explain_empty_spec(self, r: Dict[str, Any], cmd: str, word: str, chk: Optional[Dict[str, Any]] = None) -> None:
        """When a spec matches nothing because a residue NAME does not exist (models write the ligand's common name,
        `:carbazole`, for the residue code CAU), say so and list the residue codes that do exist."""
        try:
            if chk is None:
                # the spec starts at the first #model, /chain or :residue token (`define plane #1:...`, `measure sasa :12`)
                m = re.search(r"(?:^|\s)([#/:][^\s]*)", cmd[len(word):])
                if not m:
                    return
                chk = self.executor.spec_atoms(cmd[len(word):][m.start(1):].strip())
            if not chk.get("used") or chk.get("atoms") != 0:
                return
            missing = []
            for name in self._RES_NAME_IN_SPEC_RE.findall(chk["used"]):
                if name.lower() in ("start", "end", "min", "max") or len(name) > 12:
                    continue
                if (self.executor.spec_atoms(":" + name) or {}).get("atoms") == 0:
                    missing.append(name)
            if not missing:
                return
            names = {}
            for m in (self.executor.get_state() or {}).get("models", []):
                names.update(m.get("het_names") or {})
            known = ", ".join("%s (%s)" % (k, v) for k, v in list(names.items())[:12])
            r["hint"] = ("No residue is named %s. Residue names are the short codes from the structure%s." %
                         (", ".join(":" + n for n in missing), (": " + known) if known else ""))
        except Exception:  # noqa: BLE001
            return

    # ------------------------------------------------------------ compare / annotate (orchestrated here so that
    # every scene change passes through execute_commands and network work stays off the UI thread)
    def _compare(self, reference: str, other: str, chain: Optional[str]) -> Dict[str, Any]:
        prep = self.executor.prepare_compare(reference, other, chain)
        if prep.get("error"):
            return prep
        cmd = "matchmaker %s %s" % (prep["other_spec"], prep["ref_spec"]) if self.config.edition == "chimera" \
            else "matchmaker %s to %s" % (prep["other_spec"], prep["ref_spec"])
        mm = self.execute_commands([cmd], origin="compare")
        if not mm.get("ok"):
            return {"error": "matchmaker did not run: %s" % mm.get("error", ""), "details": mm}
        info = mm["results"][0].get("info", []) if mm["results"] else []
        rmsd_line = next((i for i in info if "RMSD" in i), "")
        disp = self.executor.compute_displacement(prep)
        out: Dict[str, Any] = {"reference": prep["ref_spec"], "compared": prep["other_spec"], "chain": prep.get("chain") or "all",
                               "rmsd": rmsd_line or "see log", "commands": mm["results"]}
        out.update(parse_rmsd_line(rmsd_line))   # fit subset vs all aligned pairs, stated separately
        if disp.get("unsupported"):
            out["note"] = disp.get("note", "Per-residue displacement is not available in this edition.")
            return out
        if disp.get("error"):
            out["error"] = disp["error"]
            return out
        out.update({k: v for k, v in disp.items() if k != "color_commands"})
        n_over = disp.get("residues_over_2A", 0); n_pairs = disp.get("paired_residues", 0)
        out["summary"] = ("%s superposed on %s: %d of %d compared residues moved more than 2 \u00c5 (mean C\u03b1 shift %.2f \u00c5, max %.1f \u00c5). "
                          "The fit used %s retained C\u03b1 pairs (fit RMSD %s \u00c5); over all %d compared residues the RMS shift is %.2f \u00c5." % (
                              prep["other_spec"], prep["ref_spec"], n_over, n_pairs, disp.get("mean_displacement", 0), disp.get("max_displacement", 0),
                              out.get("fit_pairs", "the"), out.get("fit_rmsd", "?"), n_pairs, disp.get("rms_displacement", 0)))
        out["report_verbatim"] = ("Report the 'summary' sentence as it is; the fit RMSD is NOT 'the RMSD between the structures'. "
                                  "Then name the segments with the largest shifts.")
        if disp.get("coloring"):
            self.figure_notes.append("Comparison: %s" % disp["coloring"])
        if str(disp.get("pairing", "")).startswith("chain id"):
            out["pairing_fallback"] = True
            out["pairing_note"] = ("Residues were paired by chain ID and residue number because no alignment was available. "
                                   "This is only meaningful if both structures use the same numbering; treat the displacement figures as approximate.")
        if disp.get("color_commands") and _SUPERPOSE_ASK_RE.search(self._turn_text or "") \
                and not _DISPLACEMENT_ASK_RE.search(self._turn_text or ""):
            out["colored"] = False
            out["note"] = ("Superposed only: the request did not ask to color by displacement, so colors and shown "
                           "models are unchanged. The numbers above are still valid.")
        elif disp.get("color_commands"):
            col = self.execute_commands(disp["color_commands"], origin="compare")
            out["colored"] = bool(col.get("ok"))
            out["commands"] = out["commands"] + col.get("results", [])
            if col.get("skipped"):
                out["note"] = "The user declined the coloring commands."
        return out

    # ------------------------------------------------------------ GPCRdb models / membrane view (the lookups run here,
    # on the worker thread; the scene is read in short hops and every command goes through execute_commands)
    def _gpcr_states(self, protein: str, states: List[str]) -> Dict[str, Any]:
        """GPCRdb for a receptor: its experimental structures and, on request, its AlphaFold-Multistate models
        opened, named and superposed on each other."""
        out = self.executor.gpcr_lookup(protein, states)
        if out.get("error"):
            return out
        models = out.pop("models", None) or []
        self._check_cancel()       # Stop pressed while GPCRdb answered: nothing opens
        entry = str(out.get("entry", ""))
        opened = []
        for m in models:
            run = self.execute_commands(["open %s" % _quoted(m["path"])], origin="gpcrdb", preapproved=True)
            mid = _opened_model(run)
            if not run.get("ok") or not mid:
                out.setdefault("model_errors", []).append("Could not open the %s model: %s" % (m["state"], run.get("error") or "no model was made"))
                continue
            name = "GPCRdb %s %s (AlphaFold-Multistate%s)" % (entry, m["state"], (" " + m["version"]) if m.get("version") else "")
            self.execute_commands(['rename %s "%s"' % (mid, name)], origin="gpcrdb", preapproved=True)
            opened.append({"model": mid, "state": m["state"], "name": name, "path": m["path"]})
        if len(opened) >= 2:
            self.execute_commands(["matchmaker %s to %s" % (opened[1]["model"], opened[0]["model"])], origin="gpcrdb", preapproved=True)
            # no recording recipe here: given one, the model records a movie to the desktop unasked
            out["animation"] = ("For a state-change animation: morph %s,%s frames 30  (makes a new model; play it with "
                                "coordset #N 1,30). Record or save only if the user asks."
                                % (opened[0]["model"].lstrip("#"), opened[1]["model"].lstrip("#")))
        if not states:
            out["multistate_models"] = ("GPCRdb also has AlphaFold-Multistate models (inactive and active, full length) for this receptor; "
                                        "call gpcr_states again with open_states=['inactive','active'] to open them.")
        out["opened"] = opened
        out["note"] = ("Experimental structures are listed with their state and ligand; open one with `open <pdb>`. The multistate "
                       "models are full-length AlphaFold predictions from GPCRdb, one per state, superposed on each other.")
        return out

    def _membrane_view(self, model: str, pdb: Optional[str], slabs: bool) -> Dict[str, Any]:
        """Put a membrane protein in the membrane frame from OPM (Orientations of Proteins in Membranes): fetch
        OPM's oriented coordinates for a PDB entry, superpose the model onto them, look from the side with the
        extracellular face up, and optionally draw the two membrane boundaries."""
        target = self.executor.membrane_target(model, pdb)
        if target.get("error"):
            return target
        st, acc = target["model"], target.get("accession") or ""
        candidates, via = ([target["pdb"]] if target.get("pdb") else []), ""
        if not candidates and acc:
            # an AlphaFold/UniProt model: for a GPCR, GPCRdb knows its experimental structures; try those on OPM
            try:
                found = self.executor.opm_candidates(acc)
                candidates, via = list(found.get("pdb") or []), "GPCRdb (%s)" % found.get("entry", "")
            except Exception:  # noqa: BLE001
                candidates = []
        if not candidates:
            if acc and not pdb:
                return self._membrane_from_topology(st, acc, slabs, "no PDB entry to look up in OPM", target)
            return {"error": "No PDB id for %s (%s). Give the PDB entry of this protein or a close homologue (pdb='3vw7'); "
                             "OPM stores orientations per PDB entry." % (model, target.get("name"))}
        path, tried = None, []
        for ident in candidates:
            try:
                path = self.executor.opm_fetch(ident)
                break
            except Exception as e:  # noqa: BLE001
                tried.append("%s (%s)" % (ident.upper(), str(e)[:60]))
        if path is None:
            if acc and not pdb:
                return self._membrane_from_topology(st, acc, slabs, "OPM has none of %s" % ", ".join(t.split()[0] for t in tried), target)
            return {"error": "OPM has no entry for %s. Try the PDB entry of a close homologue." % "; ".join(tried)}
        # Stop pressed during the download: nothing changes. The download itself is not interrupted (the HTTP
        # client has no cancel); Stop takes effect when it returns, at worst after the request's timeout
        self._check_cancel()
        run = self.execute_commands(["open %s" % _quoted(path)], origin="membrane", preapproved=True)
        ref = _opened_model(run)
        if not run.get("ok") or not ref:
            return {"error": "Could not open OPM's %s: %s" % (ident.upper(), run.get("error") or "no model was made")}
        closed = False
        try:
            frame = self.executor.membrane_frame(ref)
            if frame.get("error"):
                return {"error": "OPM returned no structure for %s." % ident.upper()}
            half = float(frame["half"])
            mm = self.execute_commands(["matchmaker %s to %s" % (st, ref)], origin="membrane", preapproved=True)
            if not mm.get("ok"):
                return {"error": "Could not superpose %s on OPM's %s: %s" % (st, ident.upper(), mm.get("error", ""))}
            geo = self.executor.membrane_geometry(st)
            if geo.get("error"):
                return geo
            # OPM's frame: z is the membrane normal, +z the extracellular side (checked on 3vw7: ECL residues at z ~ +19);
            # look along the membrane plane with +z up on screen
            cmds = ["close %s" % " ".join([ref] + list(target.get("planes") or [])), "view orient", "turn x -90"]
            if slabs:
                w = int(geo["extent"] + 30)
                for z, name in ((half, "pellaeon_membrane_out"), (-half, "pellaeon_membrane_in")):
                    # a thin box, not a one-sided sheet: the sheet's back face is unlit and shows black from below
                    cmds.append("shape rectangle width %d height %d center %.1f,%.1f,%.1f slab 1.5 color #90a4ae80 name %s"
                                % (w, w, geo["cx"], geo["cy"], z, name))
            cmds.append("view %s" % st)
            done = self.execute_commands(cmds, origin="membrane", preapproved=True)
            closed = any(r.get("ok") and str(r.get("command", "")).startswith("close ") for r in done.get("results", []))
            self._check_cancel()       # Stop during the frame's commands: the view is not as described
            return {"model": st, "opm_entry": ident.upper(), "membrane_half_thickness": round(half, 1),
                    "extracellular": "up (+z of the OPM frame); cytoplasm down", "slabs": bool(slabs),
                    "reference_via": via or "the model's own PDB id", "commands": done.get("results", []),
                    "note": "The camera now looks along the membrane with the extracellular side up. Turning with `turn y N` keeps that; "
                            "`view` re-fits. Other structures superposed on %s share the frame." % st
                            + (" The N-terminal region has low pLDDT: its placement (across the membrane plane or elsewhere) is not modelled; "
                               "hide or fade it if asked, never move the model." if geo.get("low_plddt") else "")}
        finally:
            if not closed:     # an error, or Stop, between the open and the close: the reference does not stay in the session
                self.execute_commands(["close %s" % ref], origin="membrane", preapproved=True, ignore_stop=True)

    def _membrane_from_topology(self, st: str, acc: str, slabs: bool, why: str, target: Dict[str, Any]) -> Dict[str, Any]:
        """OPM has nothing for this model: orient it from the UniProt topology instead (fetched here, applied in a hop)."""
        feats = self.executor.protein_features(acc, ["Transmembrane", "Topological domain"]) or {}
        self._check_cancel()
        self._ensure_checkpoint()       # the hop moves the model
        out = self.executor.membrane_from_topology(st, acc, slabs, why, feats)
        if out.get("error"):
            return out
        cmds = (["close %s" % " ".join(target["planes"])] if target.get("planes") else []) + list(out.pop("commands", None) or [])
        out["commands"] = self.execute_commands(cmds, origin="membrane", preapproved=True).get("results", [])
        return out

    def _mentions_table(self, text: str) -> bool:
        """True when the request names a loaded table or one of its columns (then 'hydrophobic' etc. refer to the data, not residue types)."""
        low = (text or "").lower()
        for n, t in self.tables.items():
            for term in [n] + list(t.get("columns") or []):
                term = str(term).lower()
                if len(term) >= 4 and term in low:
                    return True
        return False

    @staticmethod
    def _scalar(v, default=""):
        """Small models sometimes pass ['clinvar'] or "['clinvar']" for a string argument: take the first scalar."""
        if isinstance(v, (list, tuple)):
            v = v[0] if v else default
        if isinstance(v, str):
            m = re.match(r"^\s*\[\s*['\"]?([^'\"\],]+)['\"]?\s*(?:,.*)?\]\s*$", v)
            if m:
                v = m.group(1).strip()
        return v if v is not None else default


    def _compare_contacts(self, reference: str, other: str, chain: Optional[str],
                          restrict: Optional[str], cutoff: float) -> Dict[str, Any]:
        """Superpose, collect contacts on both models, compare them THROUGH the alignment and draw
        the change. Everything that changes the scene goes through execute_commands.

        `restrict` (a ligand, a pocket, an interface residue) is written for the reference and is
        translated to the other model through the pairing, not by swapping the model id. It is
        independent of `chain`: `chain` limits the partner side of every contact, while the
        restricted atoms are kept whatever their chain, so `chain='A', restrict='/B:87'` asks
        what B87 touches in chain A.
        """
        from .contacts import (atom_part, compare_contacts, contact_commands, model_restriction,
                               translate_restriction)
        if not hasattr(self.executor, "residue_contacts"):
            return {"error": "Contact comparison needs the ChimeraX edition."}
        prep = self.executor.prepare_compare(reference, other, chain)
        if prep.get("error"):
            return prep
        cmd = "matchmaker %s %s" % (prep["other_spec"], prep["ref_spec"]) if self.config.edition == "chimera" \
            else "matchmaker %s to %s" % (prep["other_spec"], prep["ref_spec"])
        mm = self.execute_commands([cmd], origin="compare")
        if not mm.get("ok"):
            return {"error": "matchmaker did not run: %s" % mm.get("error", ""), "details": mm}
        pairing = self.executor.residue_pairing(prep)
        if pairing.get("error"):
            return pairing
        # A restrict spec is written for the reference. The other model's restriction is NOT the
        # same string with the model id swapped: it is built from the residues the reference
        # restriction actually selected, carried across by the alignment, because the same pocket
        # is routinely numbered differently and residue 87 of one entry is not residue 87 of the
        # other. A selector word ('ligand') becomes an intersection, never '#2/ligand'.
        ref_restrict = oth_restrict = None
        if restrict:
            ref_restrict = model_restriction(restrict, prep["ref_id"])
        ref = self.executor.residue_contacts(prep["ref_spec"], cutoff, ref_restrict)
        if ref_restrict and not ref.get("error"):
            # "restrict to #1/A" or "protein" selects the whole chain, which excluded every contact and
            # answered "nothing changed" with confidence; treat a restriction covering most of the chain
            # as no restriction at all
            selected = len(ref.get("restrict_residues") or [])
            if selected and selected >= 0.8 * max(1, int(pairing.get("paired_residues") or selected)):
                ref_restrict = oth_restrict = None
                restrict = None
                ref = self.executor.residue_contacts(prep["ref_spec"], cutoff, None)
        if ref.get("error"):
            return ref
        if ref.get("empty_selection"):
            return {"error": "%s Nothing to compare." % ref.get("reason", "The restriction matched nothing.")}
        unpaired_restrict = ""
        if restrict:
            oth_restrict = translate_restriction(ref.get("restrict_residues") or [], pairing["pairing"],
                                                 prep["other_id"], atom_part(restrict))
            if not oth_restrict:
                unpaired_restrict = ("None of the residues '%s' selects in %s has a counterpart in %s: "
                                     "they are outside the alignment (a ligand, a tag, an unmodelled region)."
                                     % (restrict, prep["ref_spec"], prep["other_spec"]))
        if unpaired_restrict:
            oth = {"contacts": [], "empty_selection": True, "reason": unpaired_restrict}
        else:
            oth = self.executor.residue_contacts(prep["other_spec"], cutoff, oth_restrict)
        if oth.get("error"):
            # never compare against an empty list because the other side failed: that would report
            # every reference contact as lost when in truth nothing was measured
            return {"error": "Contacts could not be collected in %s: %s" % (prep["other_spec"], oth["error"]),
                    "reference_contacts": ref.get("count", 0)}
        missing = oth.get("reason", "") if oth.get("empty_selection") else ""
        res = compare_contacts(ref["contacts"], oth.get("contacts") or [], pairing["pairing"])
        out: Dict[str, Any] = {"reference": prep["ref_spec"], "compared": prep["other_spec"],
                               "chain": prep.get("chain") or "all", "cutoff": cutoff,
                               "restrict": ref_restrict or "", "pairing": pairing.get("basis"),
                               "summary": res["summary"], "counts": res["counts"], "by_kind": res["by_kind"],
                               "lost": res["lost"][:25], "gained": res["gained"][:25],
                               "kind_changed": res["kind_changed"][:25],
                               "commands": mm["results"]}
        if oth_restrict:
            out["compared_restrict"] = oth_restrict
        if res.get("note"):
            out["note"] = res["note"]
        if missing:
            # the restriction names something the other form does not have (a ligand in the apo
            # form): say so, and answer the wider question as well, because "what is lost when it
            # opens" is about the whole chain, not only the ligand pocket
            ref_all = self.executor.residue_contacts(prep["ref_spec"], cutoff, None)
            oth_all = self.executor.residue_contacts(prep["other_spec"], cutoff, None)
            if not ref_all.get("error") and not oth_all.get("error"):
                overall = compare_contacts(ref_all["contacts"], oth_all.get("contacts") or [], pairing["pairing"])
                out["overall"] = {"summary": overall["summary"], "counts": overall["counts"],
                                  "lost": overall["lost"][:15], "gained": overall["gained"][:15]}
                out["report_verbatim"] = ("Report the restricted result first (the restriction matched nothing in %s), then the "
                                          "'overall' summary sentence for the whole chain, verbatim." % prep["other_spec"])
            out["compared_side"] = ("%s Contacts whose residues are both in the alignment are judged as usual; "
                                    "the rest could not be judged and are counted as unmapped, not as lost." % missing)
        if str(pairing.get("basis", "")).startswith("chain id"):
            out["pairing_fallback"] = True
            out["pairing_note"] = ("Residues were paired by chain ID and residue number because no alignment was "
                                   "available; the lost/gained lists are only meaningful if both structures use the same numbering.")
        out["report_verbatim"] = ("Report the 'summary' sentence as it is, then name the specific contacts that broke "
                                  "or formed. Contacts in 'lost'/'gained' are residue pairs, not distances the user measured; "
                                  "'kind_changed' pairs still touch but interact differently, and contacts counted as "
                                  "unmapped were not judged at all - never describe those as lost.")
        cmds = contact_commands(res, prep["ref_spec"], prep["other_spec"])
        out["legend"] = ("In the view: %s is light gray, %s dark gray (cartoons made transparent); red dashes and red side chains "
                         "are contacts present in %s but lost in %s, green ones are contacts gained in %s. Say this in one "
                         "sentence so the user can read the picture." % (prep["ref_spec"], prep["other_spec"], prep["ref_spec"],
                                                                       prep["other_spec"], prep["other_spec"]))
        if cmds:
            col = self.execute_commands(cmds, origin="compare")
            out["drawn"] = bool(col.get("ok"))
            out["commands"] = out["commands"] + col.get("results", [])
            if col.get("skipped"):
                out["note"] = "The user declined the display commands."
            else:
                self.figure_notes.append("Contact comparison: lost contacts red on %s, gained green on %s."
                                         % (prep["ref_spec"], prep["other_spec"]))
        return out


    # ------------------------------------------------------------ published annotations
    def _any_structure_open(self) -> bool:
        try:
            return any(m.get("chains") for m in ((self.executor.get_state() or {}).get("models") or []))
        except Exception:  # noqa: BLE001
            return False

    def _chain_ranges_text(self) -> str:
        try:
            models = (self.executor.get_state() or {}).get("models") or []
        except Exception:  # noqa: BLE001
            models = []
        parts = ["%s/%s %s" % (m.get("id"), c.get("id"), c.get("range")) for m in models for c in (m.get("chains") or []) if c.get("range")]
        return ("residue ranges: " + ", ".join(parts[:12]) + " (first = the lower number, last = the higher)") if parts \
            else "call get_state for the residue range of each chain (first = its lower number, last = its higher)."

    def _named_residues(self, text: str) -> str:
        """"Leu8, Ile44 and Val70", "Gly184A", "Thr-3": the exact specs those names resolve to in the open structures,
        within the chains the request names. A name that does not match what sits at that number gets no spec and
        a warning; the model must report it, not act on another residue."""
        found = list(_NAMED_RESIDUE_RE.finditer(text or ""))
        chains = sorted({c.upper() for m in _CHAIN_MENTION_RE.finditer(text or "") for c in m.groups() if c})
        cluster = self._insertion_clusters(text, chains)
        if not found or not hasattr(self.executor, "residues_named"):
            return cluster
        items, seen = [], set()
        for m in found:
            name, sign, num, ins = m.group(1), m.group(2), int(m.group(3)), (m.group(4) or "").upper()
            asked = m.group(0).replace(" ", "")
            # a hyphen may be a minus sign or a separator: try the signed reading first, the plain one too
            for n in ([-num, num] if sign else [num]):
                key = (name.lower(), n, ins)
                if key not in seen:
                    seen.add(key)
                    items.append({"asked": asked, "name": name, "number": n, "insertion": ins, "chains": chains})
        try:
            info = self.executor.residues_named(items[:16])
        except Exception:  # noqa: BLE001
            return ""
        by_asked: Dict[str, List[Dict[str, Any]]] = {}
        for it in info:
            by_asked.setdefault(it["asked"], []).append(it)
        lines = []
        for asked, variants in by_asked.items():
            match = [h for it in variants for h in it["found"] if h["name"].upper() == it["name"].upper()]
            if match:
                lines.append("%s = %s" % (asked, ", ".join(h["spec"] for h in match[:4])))
                continue
            seen_names = sorted({h["name"] for it in variants for h in it["found"]})
            where = ", ".join(h["spec"] for it in variants for h in it["found"][:3])
            if seen_names:
                lines.append("%s MISMATCH: that position is %s, not %s (%s). Do not act on it or on any other residue; "
                             "tell the user" % (asked, "/".join(seen_names), variants[0]["name"].upper(), where))
            elif re.search(r"\b(open|fetch|load)\b", text or "", re.I):
                # the request opens a structure first ("How close does the ligand get to Asp 189 in 3ptb? Open it."):
                # this check ran before the open, and "no such residue" was then repeated as a fact about 3ptb
                continue
            else:
                lines.append("%s: no such residue%s. Do not act on another residue; tell the user" % (
                    asked, (" in chain " + "/".join(chains)) if chains else " in the open structures"))
        if not lines:
            return cluster
        return "Named residues in the request: " + "; ".join(lines) + ". Use these specs exactly." + (("\n" + cluster) if cluster else "")

    _INSERTION_TOKEN_RE = re.compile(r"\b(\d{1,4})([A-Z])\b")

    def _insertion_clusters(self, text: str, chains: List[str]) -> str:
        """A request that names insertion-coded residues (82A, 184A): every residue with that number in the named
        chains, so the model sees that 82, 82A, 82B and 82C are four residues and writes `:82A` for one of them."""
        nums = sorted({int(m.group(1)) for m in self._INSERTION_TOKEN_RE.finditer(text or "")})
        if not nums or not hasattr(self.executor, "residues_named"):
            return ""
        try:
            info = self.executor.residues_named([{"asked": str(n), "name": "", "number": n, "insertion": "*", "chains": chains} for n in nums[:6]])
        except Exception:  # noqa: BLE001
            return ""
        lines = []
        for it in info:
            if it.get("found"):
                lines.append("residue %d%s: %s" % (it["number"], (" in chain " + "/".join(chains)) if chains else "",
                                                     ", ".join("%s (%s)" % (h["spec"], h["name"]) for h in it["found"][:8])))
        return ("Insertion codes: " + "; ".join(lines) + ". `:82` alone is the residue without a code; `:82B` is one coded residue. This lists only the numbers named in the request: for how many residues of a chain "
                "carry an insertion code in all, call count_atoms on the chain and read `residues_with_insertion_codes`.") if lines else ""

    def _broad_first(self, commands: List[str]) -> Tuple[List[str], str]:
        """Run a whole-model command before narrower ones with the same verb, so it does not undo them."""
        out = list(commands)
        moved = []
        for j in range(len(out)):
            c = out[j]
            v = first_word(c)
            if v not in _ORDER_VERBS or _NARROW_SPEC_RE.search(c.split(None, 1)[1] if " " in c.strip() else ""):
                continue
            i = next((k for k in range(j) if first_word(out[k]) == v and _NARROW_SPEC_RE.search(out[k])), None)
            if i is not None:
                out.insert(i, out.pop(j))
                moved.append(c.strip())
        if not moved:
            return commands, ""
        return out, "Ran %s before the narrower %s commands, so it does not undo them." % (
            ", ".join("`%s`" % m for m in moved), first_word(moved[0]))

    def _ambiguous_it(self, commands: List[str]) -> Optional[str]:
        """Several structures open, nothing opened or named in the last two requests, the user says "it": ask which."""
        text = getattr(self, "_turn_text", "") or ""
        if (not getattr(self, "_no_recent_focus", False) or not _PRONOUN_RE.search(text) or _WHICH_NAMED_RE.search(text)
                or len(re.findall(r"[A-Za-z']+", text)) > 10
                or not any(first_word(c) in _ACTION_VERBS for c in commands) or any(first_word(c) == "open" for c in commands)
                or self._tool_called_since(max(0, len(self.conversation) - 6), "ask_user")):
            return None
        try:
            st = self.executor.get_state() or {}
        except Exception:  # noqa: BLE001
            return None
        structs = [m for m in (st.get("models") or []) if m.get("type") in ("AtomicStructure", None) and m.get("chains")]
        if len(structs) < 2 or (st.get("selection") or {}).get("num_atoms"):
            return None
        names = [m.get("name", "") for m in structs]
        if any(n and n.lower() in text.lower() for n in names):
            return None
        opts = ", ".join("%s %s" % (m.get("id"), m.get("name", "")) for m in structs[:4])
        return ("%d structures are open (%s) and the user said \"it\" without saying which. Call ask_user now with "
                "those as options plus 'all of them'; do not guess." % (len(structs), opts))

    def _drop_duplicate_opens(self, commands: List[str]) -> Tuple[List[str], List[str]]:
        """Drop `open <id>` / `open alphafold:<acc>` / `alphafold fetch <acc>` for something already open
        (unless the user asked for another copy) and say which model to use instead."""
        if not any(_OPEN_TARGET_RE.match(c) for c in commands) or _OPEN_AGAIN_RE.search(getattr(self, "_turn_text", "") or ""):
            return commands, []
        try:
            models = (self.executor.get_state() or {}).get("models") or []
        except Exception:  # noqa: BLE001
            return commands, []
        names = [(str(m.get("id", "")), str(m.get("name", "")).lower()) for m in models]
        kept, notes, seen = [], [], set()
        for c in commands:
            m = _OPEN_TARGET_RE.match(c)
            if not m:
                kept.append(c)
                continue
            pdb, acc = (m.group(1) or "").lower(), (m.group(2) or m.group(3) or "").lower()
            key = pdb or acc
            hit = next((mid for mid, n in names if (pdb and (n == pdb or n.startswith(pdb + " ")))
                        or (acc and ("alphafold " + acc) in n)), None)
            if key in seen:
                notes.append("Skipped `%s`: it is already being opened in this batch." % c.strip())
                continue
            seen.add(key)
            if hit is None or re.search(r"\b%s\b" % re.escape(key), getattr(self, "_turn_text", "") or "", re.I):
                kept.append(c)      # not open, or the user asked for it by name: their call
                continue
            if m.group(3) and re.search(r"\bpae\b", c, re.I):
                notes.append("Skipped `%s`: %s is already open as %s. For its PAE use `alphafold pae %s` (add "
                             "colorDomains true for domains)." % (c.strip(), key.upper(), hit, hit))
            else:
                notes.append("Skipped `%s`: %s is already open as %s. Work on %s; do not open another copy."
                             % (c.strip(), key.upper(), hit, hit))
        return kept, notes

    def _source_guard(self, source: str) -> Optional[str]:
        """One per-residue data source per request unless the user named more: refuse a source the user did not
        ask for when they named another one, or a second coloring on top of the first. Returns an error or None."""
        text = getattr(self, "_turn_text", "") or ""
        if not text or not self.config.guards:   # `pellaeon tool ...` commands: the user picked the tool themselves
            return None
        named = [k for k, rx in _SOURCE_NAMED_RE.items() if rx.search(text)]
        if named and source not in named:
            return ("The user asked for %s, not %s. Use %s instead, and nothing else."
                    % (" and ".join(_SOURCE_LABEL[n] for n in named), _SOURCE_LABEL[source], _SOURCE_HOW[named[0]]))
        done = [d for d in getattr(self, "_coloring_sources", []) if d != source]
        if done and source not in named:
            return ("This request already used %s. The user did not ask for %s as well: report that result now. You may "
                    "mention in one sentence that %s is also available, without running it."
                    % (_SOURCE_LABEL[done[0]], _SOURCE_LABEL[source], _SOURCE_LABEL[source]))
        if source not in getattr(self, "_coloring_sources", []):
            self._coloring_sources = list(getattr(self, "_coloring_sources", [])) + [source]
        return None

    def _fetch_annotation(self, source: str, protein: str, model: str, chain: str) -> Dict[str, Any]:
        """AlphaMissense or ConSurf as a table overlay: the dataset lands in self.tables like a
        user-loaded CSV, so placement, the key, the layers list and the figure legend come for free."""
        from .annot_sources import alphamissense, conservation
        from .tables import guess_columns
        if not protein.strip():
            return {"error": "fetch_annotation needs the protein: a UniProt accession for AlphaMissense, a PDB ID for conservation."}
        if self._model_missing(model):
            return {"error": "No model matches '%s'. Open the structure first." % model}
        cache = None
        clinvar = getattr(self.executor, "clinvar", None)
        if clinvar is not None and getattr(clinvar, "cache_dir", None):
            cache = os.path.join(os.path.dirname(clinvar.cache_dir.rstrip(os.sep)), "annotations")
        src = source.strip().lower()
        if src.startswith("alpha"):
            acc, err = self._accession_for(protein)
            if err:
                return {"error": err}
            ds = alphamissense(acc, cache)
        else:
            ds = conservation(protein, chain, cache)
        if ds.get("error"):
            return {"error": ds["error"], "source": src}
        name = ds["name"]
        self.tables[name] = {"id": name, "name": name, "path": ds.get("source_url", ""), "columns": ds["columns"],
                             "rows": ds["rows"], "guess": guess_columns(ds["columns"], ds["rows"]),
                             "delimiter": ds.get("delimiter", ","), "accession": ds.get("accession", "")}
        column = "am_mean" if src.startswith("alpha") else "consurf_grade"
        # the target chain: one written into the model spec ('#1/A'), else the source chain
        target = None if re.match(r"^\s*#[\d.]+\s*/\s*[A-Za-z0-9]+\s*$", model or "") else (chain or None)
        payload = self._table_overlay(name, column, target, ds.get("palette") or "blue-white-red", model,
                                      ds.get("accession") or None, False)
        payload = dict(payload, source=ds["source"], dataset=name, n_positions=ds.get("n_positions"),
                       value_range=ds.get("value_range"))
        if ds.get("note"):
            payload["note"] = ds["note"]
        if "error" not in payload:
            self.figure_notes.append("%s: %s." % (ds["source"], payload.get("summary") or column))
            if self.annotations and self.annotations[-1].get("dataset") == name:
                # the overlay's record names the table; the figure report needs the database behind it
                self.annotations[-1].update({
                    "tool": "fetch_annotation", "database": "AlphaMissense" if src.startswith("alpha") else "ConSurf-DB",
                    "label": "AlphaMissense pathogenicity" if src.startswith("alpha") else "ConSurf conservation",
                    "source": ds["source"], "url": ds.get("source_url", ""), "fetched": str(ds.get("fetched") or ""),
                    "release": "", "representative": ds.get("representative", ""), "msa_depth": ds.get("msa_depth")})
        return payload



    def _background_is_dark(self) -> bool:
        try:
            bg = str((self.executor.get_state() or {}).get("background") or "")
        except Exception:  # noqa: BLE001
            return False
        nums = [int(x) for x in re.findall(r"\d+", bg)][:3]
        return bool(nums) and sum(nums) / len(nums) <= 140

    # ------------------------------------------------------------ one legend at a time
    def _one_legend(self, commands: List[str]) -> List[str]:
        """Keys and titles replace the previous ones instead of piling up.

        A second `key` already replaces the first, but every overlay also wrote a plain 2D label
        as its title, and those accumulated at the same spot: after a comparison followed by a
        contact comparison the two titles sat on top of each other. Pellaeon's title is a named
        label now, changed in place once it exists, and a stale key is deleted before a new one.
        """
        out: List[str] = []
        for c in commands:
            low = c.strip().lower()
            if low in ("close", "close #all", "close all", "close session") or low.startswith("close session"):
                self._legend_title = False
            if low.startswith("key ") and not low.startswith("key delete"):
                if not any(o.strip().lower().startswith("key delete") for o in out):
                    out.append("key delete")
            if low.startswith("2dlabels create pellaeon_title "):
                if self._background_is_dark():
                    c = re.sub(r"\bcolor black\b", "color white", c)
                if getattr(self, "_legend_title", False):
                    c = "2dlabels change pellaeon_title " + c.strip()[len("2dlabels create pellaeon_title "):]
                self._legend_title = True
            out.append(c)
        return out

    # ------------------------------------------------------------ numbering
    def _accession_for(self, protein: str) -> Tuple[str, str]:
        """(accession, error) for a UniProt accession or a gene/protein name."""
        from .annotate import is_accession
        p = (protein or "").strip()
        if not p:
            return "", ""
        if is_accession(p):
            return p.upper(), ""
        r = self.executor.resolve_protein(p, "human")
        if not r.get("accession"):
            return "", "Could not find a UniProt entry for '%s'." % protein
        return str(r["accession"]), ""

    def _map_positions(self, model: str, acc: str, positions: List[int], chain: Optional[str] = None) -> Dict[str, Any]:
        """executor.map_positions with the UniProt sequence (cached after the first request), so the file's
        offsets are checked against it and chains without a usable reference are aligned to it."""
        kw: Dict[str, Any] = {"chain": chain} if chain else {}
        seq = ""
        if hasattr(self.executor, "protein_sequence"):
            try:
                seq = self.executor.protein_sequence(acc) or ""
            except Exception:  # noqa: BLE001
                seq = ""
        if seq:
            kw["sequence"] = seq
        mapping = self.executor.map_positions(model, acc, positions, **kw)
        if mapping.get("needs_sequence"):
            mapping = dict(mapping, note=("The UniProt sequence of %s could not be fetched, so chains without a "
                                          "usable UniProt reference in the file were not aligned." % acc))
        return mapping

    def _map_numbering(self, model: str, protein: str, positions: List[int]) -> Dict[str, Any]:
        """UniProt positions -> this structure's residues, through the chain's own UniProt alignment.

        Structure numbering routinely differs from the sequence database: a missing initiator Met,
        a purification tag, a construct that starts at residue 20. Coloring "residue 87" from a paper
        without this step colors the wrong residue in silence, which is the kind of mistake nobody
        notices until a figure is in print.
        """
        if not positions:
            return {"error": "map_numbering needs at least one UniProt position."}
        if self._model_missing(model):
            return {"error": "No model matches '%s'. Open the structure first." % model}
        acc, err = self._accession_for(protein)
        if err:
            return {"error": err}
        if not acc:
            # no protein named: take the chain's own UniProt entry from the structure's metadata
            info = self.executor.chain_uniprot(model) if hasattr(self.executor, "chain_uniprot") else {}
            ids = info.get("accessions") or []
            if len(ids) == 1:
                acc = ids[0]
            elif len(ids) > 1:
                return {"error": "Model %s has chains from several UniProt entries (%s): say which protein." % (model, ", ".join(ids))}
            else:
                return {"error": "The structure file does not say which UniProt entry it is; give the accession or gene name."}
        mapping = self._map_positions(model, acc, sorted(set(positions)))
        if mapping.get("error") and mapping.get("unresolved"):
            return dict({"model": model, "accession": acc}, **self._unresolved_choices(
                "map_numbering", {"model": model, "protein": protein or acc, "positions": sorted(set(positions))},
                {"error": mapping["error"], "mapping": "unresolved", "reason": "uniprot_unmapped",
                 "candidates": mapping.get("candidates") or []}))
        if mapping.get("error"):
            return mapping
        from .resid import entry_targets, target_id
        got = mapping.get("map") or {}
        rows = []
        diffs = set()
        for p in sorted(set(positions)):
            ts = [t for t in entry_targets(got.get(p) or got.get(str(p)), mapping.get("model", model)) if t.get("status") != "unresolved"]
            if ts:
                specs = [target_id(t).spec() for t in ts]
                first = ts[0]
                row = {"uniprot": p, "chain": first["chain"], "residue": first["number"], "name": first.get("resname"),
                       "spec": " ".join(specs)}
                if first.get("icode"):
                    row["insertion_code"] = first["icode"]
                if first.get("status"):
                    row["status"] = first["status"]
                    row["basis"] = first.get("basis", "")
                if len(ts) > 1:
                    row["chains"] = [t["chain"] for t in ts]
                rows.append(row)
                diffs.update(t["number"] - p for t in ts if t.get("status") in (None, "", "exact", "offset"))
            else:
                rows.append({"uniprot": p, "missing": True})
        found = [r for r in rows if not r.get("missing")]
        offsets = sorted(diffs)
        out = {"model": mapping.get("model", model), "accession": mapping.get("accession", acc), "positions": rows,
               "found": len(found), "missing": [r["uniprot"] for r in rows if r.get("missing")],
               "note": mapping.get("note", "")}
        if any(r.get("status") == "alignment" for r in found):
            out["summary"] = ("Placed by aligning the chain to the UniProt sequence (%s): the file's numbering is not a "
                              "constant offset of UniProt here, so use the per-position specs." % next(
                                  r["basis"] for r in found if r.get("status") == "alignment"))
        elif len(offsets) == 1:
            out["offset"] = offsets[0]
            out["summary"] = ("Structure numbering = UniProt %s %d for these positions." %
                              ("+" if offsets[0] >= 0 else "-", abs(offsets[0])) if offsets[0] else
                              "Structure numbering matches UniProt numbering for these positions.")
        elif offsets:
            out["summary"] = "The offset varies along the chain (%s): use the per-position specs, not a single shift." % (
                ", ".join(str(o) for o in offsets[:6]))
        return out

    # ------------------------------------------------------------ figure style reuse
    _STYLE_WORDS = ("color", "colour", "style", "cartoon", "surface", "show", "hide", "lighting", "graphics", "set",
                    "material", "preset", "transparency", "size", "nucleotides", "rainbow", "label", "2dlabels", "key",
                    "camera", "clip", "windowsize", "cofr", "view")

    def _apply_figure_style(self, figure: str, model: str = "") -> Dict[str, Any]:
        """Replay a figure bundle's styling on the open models.

        A bundle's .cxc is the record of everything that produced the figure, including the opens,
        the saves and the closes. Only the styling is wanted back: anything that would fetch, write or
        remove something is left out, and what remains still goes through execute_commands, so the
        usual confirmation applies to anything risky.
        """
        if not figure.strip():
            return {"error": "Which figure? Give its name (the folder in the figures directory) or a path."}
        base = self.figures_dir or os.path.join(os.path.expanduser("~"), "Pellaeon figures")
        cand = [figure, os.path.join(base, figure), os.path.join(base, figure, figure + ".cxc")]
        path = ""
        for c in cand:
            c = os.path.expanduser(c)
            if os.path.isfile(c) and c.endswith(".cxc"):
                path = c
                break
            if os.path.isdir(c):
                scripts = [f for f in os.listdir(c) if f.endswith(".cxc")]
                if scripts:
                    path = os.path.join(c, sorted(scripts)[0])
                    break
        if not path:
            try:
                have = sorted(d for d in os.listdir(base) if os.path.isdir(os.path.join(base, d)))
            except OSError:
                have = []
            return {"error": "No figure bundle named '%s'.%s" % (figure, (" Saved figures: " + ", ".join(have[:12])) if have else "")}
        cmds = []
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                w = first_word(line)
                if w not in self._STYLE_WORDS or line.startswith("view name") or line.startswith("view initial"):
                    continue
                if w == "view" and len(line.split()) > 1 and not line.split()[1].startswith(("#", "sel", "matrix")):
                    continue   # restoring a saved view of another structure makes no sense here
                if model:
                    line = re.sub(r"#\d+(?:\.\d+)*", model, line)
                cmds.append(line)
        if not cmds:
            return {"error": "That bundle's script has no styling commands to reuse (%s)." % os.path.basename(path)}
        run = self.execute_commands(cmds, origin="style")
        n_ok = sum(1 for r in run.get("results") or [] if r.get("ok"))
        out = {"figure": os.path.basename(os.path.dirname(path)) or path, "script": path, "commands": cmds,
               "applied": n_ok, "of": len(cmds), "ok": run.get("ok", False),
               "summary": "Applied %d of %d styling commands from %s." % (n_ok, len(cmds), os.path.basename(path))}
        if run.get("error"):
            out["error"] = run["error"]
        return out


    def _figure_bundle(self, folder: str, name: str, width: int, height: int, supersample: int, transparent: bool,
                       closeup: str, include_session: bool, preapproved: bool) -> Dict[str, Any]:
        """Image(s) + session + script + colors + sources + draft legend, in one folder. Image/session saves go through
        execute_commands (so a model-initiated save still asks); the text files are written here."""
        import csv
        import datetime
        if not hasattr(self.executor, "figure_info"):
            return {"error": "Figure bundles need the ChimeraX edition."}
        info = self.executor.figure_info()
        if info.get("error"):
            return info
        if not info.get("models"):
            return {"error": "Nothing is open to save."}
        name = re.sub(r"[^A-Za-z0-9_.-]+", "_", name.strip()) or ("figure_" + "_".join(m["name"] for m in info["models"][:2]))
        outdir = os.path.join(folder, name)
        try:
            os.makedirs(outdir, exist_ok=True)
        except OSError as e:
            return {"error": "Cannot create %s: %s" % (outdir, e)}
        width, height = max(200, int(width)), max(200, int(height))
        q = lambda p: '"%s"' % p.replace('"', "")
        cmds = ['save %s width %d height %d supersample %d%s' % (q(os.path.join(outdir, name + ".png")), width, height, max(1, int(supersample)),
                                                                  " transparentBackground true" if transparent else "")]
        if closeup.strip():
            cmds += ["view %s" % closeup.strip(),
                     'save %s width %d height %d supersample %d%s' % (q(os.path.join(outdir, name + "_closeup.png")), width, height, max(1, int(supersample)),
                                                                    " transparentBackground true" if transparent else ""),
                     "view"]
        if include_session:
            cmds.append("save %s" % q(os.path.join(outdir, name + ".cxs")))
        run = self.execute_commands(cmds, origin="figure", preapproved=preapproved)
        if run.get("skipped"):
            return {"error": "The user did not approve saving the files.", "skipped": True}
        # only what was written is listed: a save that failed (or never ran after one failed) is no file
        saved = [os.path.basename(str(r.get("command", "")).split('"')[1]) for r in run.get("results", [])
                 if r.get("ok") and str(r.get("command", "")).startswith("save ") and '"' in str(r.get("command", ""))]
        files = list(saved)
        png_saved = (name + ".png") in saved
        # text files: script, colors, sources + metadata, draft legend
        from .agent import export_lines_for  # noqa: F401  (self-import guard for classic packaging)
        script = export_lines_for(self)
        script.insert(2, "# Figure bundle '%s', %s" % (name, datetime.date.today().isoformat()))
        for m in info["models"]:
            script.insert(3, "# %s %s: %s" % (m["id"], m["name"], m["source"]))
        with open(os.path.join(outdir, name + ".cxc"), "w", encoding="utf-8") as f:
            f.write("\n".join(script) + "\n")
        files.append(name + ".cxc")
        try:
            rows = self.executor.residue_colors() if hasattr(self.executor, "residue_colors") else []
        except Exception:  # noqa: BLE001
            rows = []
        if rows:
            with open(os.path.join(outdir, name + "_colors.csv"), "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f); w.writerow(["model", "chain", "number", "residue", "ribbon_color", "atom_color"]); w.writerows(rows)
            files.append(name + "_colors.csv")
        # the report: legend, methods, sources and commands from the recorded facts (core/report.py), as Markdown,
        # HTML and figure.json. Nothing in it comes from the model's prose.
        from .report import collect_facts, render_markdown, render_html, facts_json, legend_lines, methods_paragraph
        image = {"file": (name + ".png") if png_saved else "", "width": width if png_saved else None, "height": height if png_saved else None,
                 "supersample": max(1, int(supersample)), "transparent": transparent, "saved": png_saved,
                 "closeup": closeup.strip() or None, "closeup_file": (name + "_closeup.png") if (name + "_closeup.png") in saved else None}
        facts = collect_facts(self, info, image, name)
        facts["saved"] = datetime.datetime.now().isoformat(timespec="seconds")
        facts["camera"], facts["window"] = info.get("camera"), info.get("window")
        facts["session_file"] = (name + ".cxs") if (name + ".cxs") in saved else None
        facts["tables"] = [{"dataset": l["dataset"], "column": l["column"], "legend": l.get("legend")} for l in self.layers]
        report_files = [name + "_report.md", name + "_report.html", "figure.json"]
        facts["files"] = files + report_files
        with open(os.path.join(outdir, name + "_report.md"), "w", encoding="utf-8") as f:
            f.write(render_markdown(facts))
        with open(os.path.join(outdir, name + "_report.html"), "w", encoding="utf-8") as f:
            f.write(render_html(facts))
        with open(os.path.join(outdir, "figure.json"), "w", encoding="utf-8") as f:
            f.write(facts_json(facts))
        files += report_files
        out = {"folder": outdir, "files": files, "legend": " ".join(legend_lines(facts)), "methods": methods_paragraph(facts),
               "report": name + "_report.md", "commands": run.get("results", []), "ok": bool(run.get("ok")),
               "models": [m["source"] for m in info["models"]], "width": width, "height": height}
        if not run.get("ok"):
            out["note"] = "Some save commands failed; see the commands."
        return out

    def _refreshed_context(self, ctx: str) -> str:
        """The turn's context with its state block brought up to date. A nudge used to carry the state from before
        the turn ('No models are open' after the model had opened two) and the model believed it."""
        try:
            state = self.executor.get_state()
            if self.tables and isinstance(state, dict):
                state["tables"] = self._tables_state()
            fresh = "<chimerax_state>\n%s\n</chimerax_state>" % prompt_mod.format_state(state or {})
        except Exception:  # noqa: BLE001
            return ctx
        if ctx and "<chimerax_state>" in ctx:
            return re.sub(r"<chimerax_state>\n.*?\n</chimerax_state>", lambda _m: fresh, ctx, count=1, flags=re.S)
        return fresh

    def _log_unsourced(self, start_len: int, user_text: str) -> None:
        """Record (never change) values in this turn's reply that are in neither the user's words, the context the
        model was given, nor this turn's tool results. Not run for turns that end early (a question to the user, the
        explain_residue and tidy_labels shortcuts)."""
        try:
            from . import grounding
            sources: List[str] = []
            for m in self.conversation[start_len:]:
                ctx = (getattr(m, "meta", None) or {}).get("context")
                if ctx:
                    sources.append(str(ctx))
                if m.role == "tool":
                    sources.extend(str(tr.content) for tr in m.tool_results_list() if not tr.is_error)
            found = grounding.unsourced(self._text_since(start_len), user_text, sources)
            if found:
                self.unsourced_log.append({"turn": len(self._turn_starts) if hasattr(self, "_turn_starts") else 0,
                                           "values": found[:12]})
        except Exception:  # noqa: BLE001  telemetry must never break a turn
            pass

    def _text_since(self, start_len: int) -> str:
        """The last non-empty assistant text of this turn ('' if the model said nothing in words)."""
        for m in reversed(self.conversation[start_len:]):
            if m.role == "assistant":
                t = m.text().strip()
                if t:
                    return t
        return ""

    def _commands_ran_since(self, start_len: int) -> bool:
        since = (getattr(self, "_turn_starts", []) or [0.0])[-1]
        return any(j.get("ok") and not j.get("noop") and float(j.get("ts", 0)) >= since for j in self.journal[-40:])

    _CLAIM_RE = re.compile(r"\b(i'?ve|i have|has been|have been|is now|are now|now (shown|colou?red|displayed|hidden|visible))\b", re.I)
    _REFUSAL_RE = re.compile(r"\b(cannot|can'?t|can not|unable|not (possible|able|supported|available)|no (such|built-?in|way|command)|"
                             r"does ?n[o']?t (support|have|exist|offer|provide)|isn'?t (possible|supported|available))\b", re.I)

    def _fallback_wanted(self, text: str) -> bool:
        """The commands-only fallback is for a model that meant to act: it said nothing, announced or claimed an action,
        or wrote the commands as text. A reply that explains why it cannot be done is an answer, not a failed call."""
        t = (text or "").strip()
        if not t:
            return True
        if self._REFUSAL_RE.search(t):
            return False
        if _ANNOUNCE_RE.search(t) or self._CLAIM_RE.search(t):
            return True
        known = self._known_commands()
        return any(first_word(x) in known for x in re.findall(r"`([^`\n]+)`", t)) if known else False

    def _tool_calls_since(self, start_len: int) -> List[ToolCall]:
        out: List[ToolCall] = []
        for m in self.conversation[start_len:]:
            if m.role == "assistant":
                out.extend(m.tool_calls())
        return out

    def _known_commands(self):
        kn = getattr(self, "_known_cache", None)
        if kn is None:
            kn = set()
            try:
                kn = {c for c, _ in (self.executor.knowledge.command_directory() or [])}
            except Exception:  # noqa: BLE001
                pass
            self._known_cache = kn
        return kn

    def _one_model_open(self) -> bool:
        try:
            return len((self.executor.get_state() or {}).get("models") or []) == 1
        except Exception:  # noqa: BLE001
            return False

    def _commands_only_fallback(self, user_text: str, context: str, cancel, usage: Usage) -> bool:
        """Last resort for models that cannot produce a structured tool call: ask for bare command lines and run them."""
        from .recovery import parse_command_lines
        self.conversation.append(Message.user(COMMANDS_ONLY, context))
        reply, u = self._stream([], cancel, on_delta=None)
        usage.add(u)
        if reply.meta.get("truncated"):
            return False          # cut off at the token cap: a partial batch is never run
        cmds = parse_command_lines(reply.text(), self._known_commands())
        if not cmds:
            self.conversation.append(reply)
            return False
        call = ToolCall(new_id(), "run_commands", {"commands": cmds})
        self.conversation.append(Message("assistant", [TextPart(reply.text()), call]))
        res, payload = self._dispatch(call)
        self.conversation.append(Message.tool_results([res]))
        self.commands_only_turns += 1
        results = payload.get("results", []) if isinstance(payload, dict) else []
        ok = [r["command"] for r in results if r.get("ok") and not r.get("noop")]
        bad = [r for r in results if not r.get("ok")]
        text = "Ran: " + "; ".join("`%s`" % c for c in ok) + "." if ok else "Nothing ran."
        if bad:
            text += " Failed: " + "; ".join("`%s` (%s)" % (r["command"], (r.get("error") or "")[:80]) for r in bad)
        if isinstance(payload, dict) and payload.get("skipped"):
            text = "The commands were shown for your approval and skipped."
        self.conversation.append(Message.assistant(text))
        return True

    def _residue_question_target(self, user_text: str) -> str:
        """The one residue a question is about: a full spec, 'His87 (in chain A)', 'residue 30', or 'this' with one
        residue selected. Empty when there are several candidates or the model is ambiguous."""
        if re.search(r"#\d+\.\d", user_text) or re.search(r"(?<=\d)\s*-\s*\d|:\d+\s*,\s*\d", user_text):
            return ""       # a submodel or a range/list of residues: not one residue, leave it to the model
        m = _RES_SPEC_RE.findall(user_text)
        if len(m) == 1:
            return m[0]
        named = _RES_NAMED_RE.findall(user_text) or [(_AA1_TO_3[a], n) for a, n in _RES_NAMED1_RE.findall(user_text)]
        nums = [n for _, n in named] or _RES_NUM_RE.findall(user_text)
        bare = re.findall(r"(?<![#\w.])(\d+)(?![\w.])", user_text)   # "residues 10 and 20": a second number
        if len(set(nums) | set(bare)) > 1:
            return ""
        if not nums:
            if _PRONOUN_RE.search(user_text):
                try:
                    sel = (self.executor.get_state() or {}).get("selection") or {}
                except Exception:  # noqa: BLE001
                    sel = {}
                if sel.get("num_residues") == 1 and sel.get("spec"):
                    return str(sel["spec"]).split("@")[0]
            return ""
        try:
            models = [x for x in ((self.executor.get_state() or {}).get("models") or []) if x.get("chains")]
        except Exception:  # noqa: BLE001
            return ""
        ids = re.findall(r"#(\d+)", user_text)
        if ids:
            model = "#" + ids[0]
        elif len(models) == 1:
            model = str(models[0].get("id") or "#1")
        else:
            return ""
        ch = _CHAIN_NAMED_RE.search(user_text)
        chain = "/" + (ch.group(1) or ch.group(2)) if ch else ""
        if not chain:
            # several chains have this number (a dimer, a complex): which one is meant is not known
            m_state = next((x for x in models if str(x.get("id")) == model), None)
            covering = 0
            for c in (m_state or {}).get("chains") or []:
                lo_hi = re.match(r"(-?\d+)-(-?\d+)", str(c.get("range", "")))
                if lo_hi and int(lo_hi.group(1)) <= int(nums[0]) <= int(lo_hi.group(2)):
                    covering += 1
            if covering > 1:
                return ""
        self._prefetch_name = (named[0][0].upper() if len(named[0][0]) == 3 else _AA1_TO_3.get(named[0][0].upper(), "")) if named else ""
        return "%s%s:%s" % (model, chain, nums[0])

    def _why_target(self, user_text: str) -> str:
        """The residue a 'why is this ...' question is about: a spec in the text, else the single selected residue."""
        m = _RES_SPEC_RE.search(user_text)
        if m:
            return m.group(0)
        try:
            sel = (self.executor.get_state() or {}).get("selection") or {}
        except Exception:  # noqa: BLE001
            sel = {}
        spec = sel.get("spec") or ""
        if sel.get("num_residues") == 1 and spec:
            return spec
        m2 = re.search(r"\bresidue\s+(\d+)\b", user_text, re.I)
        if m2 and sel.get("num_residues") != 1:
            return ":" + m2.group(1)
        return ""

    @staticmethod
    def _explain_text(p: Dict[str, Any]) -> str:
        who = {"model": "from your request", "rerun": "re-run by you", "typed": "typed by you in ChimeraX", "annotate": "by the annotation", "table": "by the table overlay",
               "compare": "by the comparison", "tidy": "by tidy labels", "gpcrdb": "by the GPCRdb models", "membrane": "by the membrane view"}
        parts = ["**%s** (chain %s, %s)" % (p.get("residue"), p.get("chain"), p.get("model"))]
        look = []
        if p.get("ribbon_color"):
            look.append("ribbon %s" % p["ribbon_color"])
        if p.get("atoms_shown"):
            look.append("%d atoms shown, mostly %s" % (p["atoms_shown"], p["atom_colors"][0][0]))
        if p.get("labels"):
            look.append("label \"%s\"" % "\", \"".join(p["labels"]))
        if p.get("selected"):
            look.append("selected")
        parts.append("Now: " + (", ".join(look) if look else "not displayed") + ".")
        lc = p.get("last_color_command")
        if lc:
            parts.append("Color set by `%s` (%s, %d commands ago%s)." % (lc["command"], who.get(lc["origin"], lc["origin"]), lc["commands_ago"],
                                                                     "; that command applied to everything" if lc.get("everything") else ""))
        else:
            parts.append("No recorded Pellaeon command colored it: this is the color it had when opened (ChimeraX's default, e.g. by chain) or a change made outside Pellaeon.")
        attrs = p.get("attributes") or {}
        for k, v in attrs.items():
            if k == "pellaeon_disp":
                parts.append("Displacement from the last comparison: %.2f Å." % float(v))
            else:
                parts.append("Table value %s = %s." % (k.replace("pellaeon_", "", 1), v))
        others = [h for h in (p.get("history") or []) if h is not lc][:4]
        if others:
            parts.append("Other commands that touched it: " + "; ".join("`%s` (%s)" % (h["command"], who.get(h["origin"], h["origin"])) for h in others) + ".")
        return "\n\n".join(parts)

    def _tidy_labels(self, keep: str = "") -> Dict[str, Any]:
        """Declutter the 3D labels: project to screen, pack, then move/remove through execute_commands."""
        from .labels import pack_labels, SIZE
        if not hasattr(self.executor, "label_layout"):
            return {"error": "Tidying labels needs the ChimeraX edition."}
        lay = self.executor.label_layout()
        if lay.get("error"):
            return lay
        labels = lay.get("labels") or []
        if not labels:
            return {"error": "There are no labels to tidy. Label something first (e.g. `label sel`)."}
        keep_specs = set()
        if keep and hasattr(self.executor, "list_residues"):
            pass   # kept labels are simply packed first (see below)
        boxes = [(i, l["x"], l["y"], l["w"], l["h"]) for i, l in enumerate(labels)]
        if keep:
            k = keep.replace(" ", "")
            boxes.sort(key=lambda b: 0 if k and k in labels[b[0]]["spec"].replace(" ", "") else 1)
        packed = pack_labels(boxes)
        cmds: List[str] = []
        moved = []
        for i, (dx, dy) in packed["moved"].items():
            l = labels[i]
            ox, oy, oz = l["offset"]
            off = (ox + dx * l["per_px"], oy + dy * l["per_px"], oz)
            cmds.append("label %s %s offset %.2f,%.2f,%.2f" % (l["spec"], l["level"], off[0], off[1], off[2]))
            moved.append(l["text"])
        dropped = [labels[i] for i in packed["dropped"]]
        if dropped:
            by_level: Dict[str, List[str]] = {}
            for l in dropped:
                by_level.setdefault(l["level"], []).append(l["spec"])
            for level, specs in by_level.items():
                cmds.append("label delete %s %s" % (" ".join(specs), level))
        kept_specs = " ".join(labels[i]["spec"] for i in packed["kept"])
        if kept_specs:
            cmds.append("label %s size %d height fixed onTop true color black bgColor #ffffffd9" % (kept_specs, SIZE))
        run = self.execute_commands(cmds, origin="tidy") if cmds else {"ok": True, "results": []}
        return {"labels": len(labels), "kept": len(packed["kept"]), "moved": len(moved), "removed": len(dropped),
                "removed_labels": [l["text"] for l in dropped][:40], "commands": run.get("results", []), "ok": bool(run.get("ok")),
                "note": ("%d overlapping labels were removed; ask for specific residues to label them again." % len(dropped)) if dropped else ""}

    def _tables_state(self) -> List[Dict[str, Any]]:
        return [{"name": n, "rows": len(t.get("rows") or []), "columns": t.get("columns") or [],
                 "attributes": ["%s::%s" % (l["model"], l["attr"]) for l in self.layers if l.get("dataset") == n and l.get("attr")],
                 "position_column": (t.get("columns") or [""])[t["guess"]["position"]] if t.get("guess") and t["guess"].get("position") is not None else ""}
                for n, t in self.tables.items()]

    def _table_overlay(self, dataset: str, column: str, chain: Optional[str], palette: str, model: str,
                       accession: Optional[str], label: bool) -> Dict[str, Any]:
        """Color a model by a column of a user-loaded table; every scene change goes through execute_commands."""
        from .tables import table_rows, plan_overlay, attr_name, _norm
        if not self.tables:
            return {"error": "No table is loaded. The user can load a CSV/TSV with the 'Import table' button in the panel header."}
        ds = self.tables.get(dataset)
        if ds is None and (not dataset or len(self.tables) == 1):
            ds = next(iter(self.tables.values()))
        if ds is None:
            ds = next((t for t in self.tables.values() if dataset.lower() in t["name"].lower()), None)
        if ds is None:
            return {"error": "No table named '%s'. Loaded tables: %s" % (dataset, ", ".join(self.tables))}
        cols, g = ds["columns"], ds["guess"]
        ci = None
        if column:
            ci = next((i for i, c in enumerate(cols) if c == column), None)
            if ci is None:
                ci = next((i for i, c in enumerate(cols) if _norm(c) == _norm(column)), None)
        elif g.get("default_value") is not None:
            ci = g["default_value"]
        if ci is None or ci == g.get("position"):
            return {"error": "Table '%s' has no value column '%s'. Columns: %s" % (ds["name"], column, ", ".join(cols))}
        model = model or "#1"
        spec_chain = re.match(r"^\s*(#[\d.]+)\s*/\s*([A-Za-z0-9]+)\s*$", model)
        if spec_chain:   # '#1/A': the chain is part of the model spec
            model, chain = spec_chain.group(1), chain or spec_chain.group(2)
        res = self.executor.list_residues(model)
        if res.get("error"):
            return res
        resmap = res["residues"]
        chain_col = None if chain else g.get("chain")
        rows = table_rows(ds, g, ci, chain_col)
        if not rows:
            return {"error": "Column '%s' has no usable values." % cols[ci]}
        numbering = "structure residue numbers"
        numbering_map = None
        chain_status: List[Dict[str, Any]] = []
        own_numbers = str(accession or "").strip().lower() in ("none", "structure", "pdb")   # chosen: the structure's own numbers
        acc = "" if own_numbers else (accession or ds.get("accession") or "").strip()
        if not acc and not own_numbers and g.get("accession") is not None:
            acc = next((r[g["accession"]] for r in ds["rows"] if r[g["accession"]]), "")
        args = {"dataset": ds["name"], "column": cols[ci], "model": res["model"], "palette": palette or "",
                "accession": "none" if own_numbers else (accession or "")}
        base = {"dataset": ds["name"], "column": cols[ci], "model": res["model"], "numbering": numbering}
        have_chains = sorted({k.chain for k in (ResId.parse(x, res["model"]) for x in resmap) if k})
        if chain and chain not in have_chains:
            return dict(base, **self._unresolved_choices("table_overlay", args, {
                "error": "Chain %s is not in %s (chains: %s). Nothing was coloured." % (chain, res["model"], ", ".join(have_chains)),
                "mapping": "unresolved", "reason": "chain_missing", "chains_available": have_chains}))
        if acc:
            mp = self._map_positions(res["model"], acc, sorted({r["position"] for r in rows}), chain=chain)
            if mp.get("error"):
                why = re.sub(r"^Model \S+: ", "", mp["error"]).rstrip(".")
                return dict(base, numbering="UniProt %s numbering" % acc, **self._unresolved_choices("table_overlay", args, {
                    "error": "The table is in UniProt %s numbering, which cannot be placed on %s: %s. Nothing was coloured." % (
                        acc, res["model"], why),
                    "mapping": "unresolved", "reason": "uniprot_unmapped", "chains_available": have_chains,
                    "candidates": mp.get("candidates") or []}))
            else:
                numbering_map = {int(k): v for k, v in (mp.get("map") or {}).items()}
                chain_status = [dict(c) for c in (mp.get("chain_status") or [])]
                offs = mp.get("offsets") or {}
                aligned = [c for c in (mp.get("chain_status") or []) if c.get("status") == "alignment"]
                numbering = "UniProt %s numbering, %s" % (acc, "; ".join(
                    (["offsets " + ", ".join("%s:%+d" % (c, o) for c, o in sorted(offs.items()))] if offs or not aligned else [])
                    + ["%s aligned (%s%% identity)" % (c["chain"], c.get("identity")) for c in aligned]))
        attr = attr_name(ds["name"], cols[ci])
        plan = plan_overlay(rows, resmap, res["model"], attr, chains=[chain] if chain else None,
                            palette=palette or "blue-white-red", numbering_map=numbering_map, edition=self.config.edition,
                            chain_groups=res.get("chain_groups"))
        base["numbering"] = numbering
        if plan.get("mapping") == "unresolved":
            return dict(base, **self._unresolved_choices("table_overlay", args, plan))
        if plan.get("error"):
            return dict(base, **plan)
        if plan["numeric"]:
            r = self.executor.set_residue_attr(res["model"], attr, plan["assignments"])
            if r.get("error"):
                return dict(base, error=r["error"])
        cmds = list(plan["commands"])
        if label:
            from .resid import insertion_numbers, specs_by_chain
            ids = [ResId.parse(k, res["model"]) for k in list(plan["assignments"])[:60]]
            have = [ResId.parse(k, res["model"]) for k in resmap]
            cmds += ["label %s" % s for s in specs_by_chain([i for i in ids if i], insertion_numbers([h for h in have if h]), res["model"])]
        run = self.execute_commands(cmds, origin="table")
        out = dict(base, attribute=attr, select_syntax="%s::%s>0.5  (residue attribute selector: TWO colons + the attribute name; works with <, >, =)" % (res["model"], attr),
                   mapped=plan["mapped"], chains=plan["chains"], n_missing=plan["n_missing"], missing=plan["missing"][:30],
                   n_mismatches=plan["n_mismatches"], mismatches=plan["mismatches"][:10], legend=plan["legend"],
                   numeric=plan["numeric"], commands=run.get("results", []), colored=bool(run.get("ok")),
                   placed_by=plan.get("status") or {})
        if plan.get("missing_chains"):
            out["missing_chains"] = plan["missing_chains"]
            out["rows_unresolved"] = plan.get("rows_unresolved", 0)
        if run.get("skipped"):
            out["note"] = "The user declined the coloring commands."
        elif run.get("ok"):
            layer = {"dataset": ds["name"], "column": cols[ci], "model": res["model"], "chain": chain or "", "palette": palette or "blue-white-red", "attr": attr,
                     "accession": acc, "legend": plan["legend"], "mapped": plan["mapped"]}
            self.layers = [l for l in self.layers if not (l["dataset"] == layer["dataset"] and l["column"] == layer["column"])] + [layer]
            placed = plan.get("chains") or []
            if acc:
                statuses = [c for c in chain_status if c.get("chain", "").split("/")[-1] in placed] or chain_status
            else:
                statuses = [{"chain": "%s/%s" % (res["model"], c), "status": "structure"} for c in placed]
            path = str(ds.get("path") or "")
            self.annotations.append({
                "tool": "table_overlay", "label": "Table %s" % ds["name"], "database": "", "dataset": ds["name"],
                "source": "table %s%s" % (ds["name"], (" (%s)" % os.path.basename(path)) if path and not path.startswith("http") else ""),
                "column": cols[ci], "model": res["model"], "chains": placed, "chain_status": statuses, "placed_by": plan.get("status") or {},
                "numbering": "uniprot" if acc else "structure", "accession": acc, "palette": palette or "blue-white-red",
                "release": "", "fetched": "", "url": path if path.startswith("http") else "", "legend": plan["legend"], "mapped": plan["mapped"]})
        return out

    def _unresolved_choices(self, tool: str, args: Dict[str, Any], why: Dict[str, Any]) -> Dict[str, Any]:
        """An unresolved mapping as a result: what is missing, the explicit choices (each a call of `tool`), and what
        to do next. Nothing was changed on screen. The panel shows the choices as buttons in the result card."""
        out = {k: v for k, v in why.items() if k not in ("model",)}
        choices: List[Dict[str, Any]] = []
        chains = [c for c in (why.get("chains_available") or []) if c]
        model = str(args.get("model") or "#1")
        if why.get("reason") == "uniprot_unmapped":
            for cand in why.get("candidates") or []:
                if float(cand.get("identity") or 0) * 0.01 >= ALIGN_IDENTITY_CHOSEN and tool != "table_overlay":
                    choices.append({"label": "%s (%s%% identical)" % (cand["chain"], cand["identity"]), "tool": tool,
                                    "args": dict(args, model=cand["chain"])})
            if tool == "table_overlay":
                choices += [{"label": "chain %s, its own numbering" % c, "tool": tool, "args": dict(args, chain=c, accession="none")}
                            for c in chains]
        elif tool == "table_overlay":
            choices = [{"label": "chain %s" % c, "tool": tool, "args": dict(args, chain=c)} for c in chains]
        else:
            choices = [{"label": "%s/%s" % (model, c), "tool": tool, "args": dict(args, model="%s/%s" % (model, c))} for c in chains]
        out["choices"] = choices[:8]
        if choices:
            out["next"] = ("Nothing was changed. Tell the user why in one sentence and, unless their request already named "
                           "the chain, ask which one they mean (ask_user with these choices); do not pick one yourself. "
                           "Their answer is run as the matching choice, e.g. %s(%s)." % (tool, ", ".join(
                               "%s=%r" % kv for kv in sorted(choices[0]["args"].items()))))
        else:
            out["next"] = "Nothing was changed. Tell the user why in one sentence; no chain of this structure fits."
        return out

    def _model_missing(self, spec: str) -> bool:
        """True when `spec` matches nothing in the session (and we could actually check)."""
        try:
            got = self.executor.spec_atoms(spec or "")
        except Exception:  # noqa: BLE001
            return False
        return bool(got.get("used")) and got.get("atoms", 0) == 0

    def _annotate(self, model: str, accession: str, kind: str, color: str, label: bool) -> Dict[str, Any]:
        from .annotate import normalize_kind, uniprot_items, clinvar_items, build_annotation, is_accession
        if not re.match(r"^(#[0-9a-fA-F]{6}|[A-Za-z][A-Za-z ]{1,30})$", color or ""):
            color = "orange"
        kinds, only_disease, use_clinvar = normalize_kind(kind)
        acc = (accession or "").strip()
        gene = acc
        if is_accession(acc):
            info = self.executor.protein_features(acc, ["Domain"])
            gene = info.get("gene") or acc
        elif acc:
            r = self.executor.resolve_protein(acc, "human")   # gene symbol -> accession (needed to map onto PDB chains)
            if not r.get("accession"):
                return {"error": "Could not find a UniProt accession for '%s'." % accession}
            acc = r["accession"]
            gene = r.get("gene") or gene
        # Hemoglobin is two gene products (alpha on A/C, beta on B/D). Asked for "the disease
        # variants on this structure", models picked one in silence. If the structure carries several
        # UniProt entries and the user named none of them, that is a question, not a guess.
        if hasattr(self.executor, "chain_uniprot"):
            try:
                entries = [e for e in (self.executor.chain_uniprot(model).get("accessions") or []) if e]
            except Exception:  # noqa: BLE001
                entries = []
            if len(entries) > 1:
                said = self._user_text_upper
                if acc.upper() not in said and (gene or "").upper() not in said and not any(e in said for e in entries):
                    return {"error": "Model %s has chains from several proteins (UniProt %s) and the user did not say which. "
                                     "Ask with ask_user which protein or chain they mean before annotating." % (model, ", ".join(entries)),
                            "ambiguous": entries}
        if use_clinvar:
            clinvar = getattr(self.executor, "clinvar", None)
            if clinvar is None:
                from .clinvar import ClinVarClient
                clinvar = ClinVarClient(None)
            data = clinvar.missense_variants(gene)
            if "error" in data:
                return data
            items = clinvar_items(data)
            source = "ClinVar missense variants for %s (%d records, %d positions%s)" % (
                gene, data.get("searched", 0), data.get("count", 0),
                "; more may exist" if data.get("searched", 0) >= 2000 else "")
        else:
            if not is_accession(acc):
                return {"error": "annotate needs a UniProt accession (use resolve_protein) or a gene name for 'clinvar'."}
            feats = self.executor.protein_features(acc, kinds)
            if "error" in feats:
                return feats
            items = uniprot_items(feats, only_disease)
            source = "UniProt %s features: %s" % (acc, ", ".join(kinds or []))
        if not items:
            # Check the target exists before reporting "nothing to annotate": with an empty session this
            # returned quietly and the model announced the structure as open. map_positions would have
            # caught it, but it is only reached when there are items to place.
            if self._model_missing(model):
                return {"error": "No model matches '%s'. Open the structure first, then annotate it." % model}
            return {"accession": acc, "kind": kind, "count": 0, "message": "No matching annotations (%s)." % source}
        positions = sorted({p for it in items for p in it["positions"]})
        mapping = self._map_positions(model, acc, positions)
        if mapping.get("error") and mapping.get("unresolved"):
            args = {"model": model, "accession": accession, "kind": kind, "color": color, "label": label}
            return dict({"accession": acc, "kind": kind, "count": len(items), "source": source, "model": model},
                        **self._unresolved_choices("annotate", args, {
                            "error": "UniProt %s positions could not be placed on %s: %s Nothing was coloured." % (
                                acc, model, mapping["error"]),
                            "mapping": "unresolved", "reason": "uniprot_unmapped",
                            "chains_available": [c.split("/")[-1] for c in mapping.get("chains_available") or []],
                            "candidates": mapping.get("candidates") or []}))
        if mapping.get("error"):
            return mapping
        cmds, summary = build_annotation(items, mapping, color, label, edition=self.config.edition)
        if not cmds:
            return {"accession": acc, "kind": kind, "count": len(items), "source": source, **summary,
                    "message": "None of the annotated positions could be mapped onto the model."}
        res = self.execute_commands(cmds, origin="annotate")
        out = {"accession": acc, "kind": kind, "count": len(items), "source": source, **summary,
               "ok": bool(res.get("ok")), "commands_failed": sum(1 for r in res.get("results", []) if not r.get("ok")),
               "commands": res.get("results", [])}
        if res.get("skipped"):
            out["note"] = "The user declined the commands."
        if use_clinvar:
            out["legend"] = "red = pathogenic, orange = likely pathogenic, yellow = uncertain, cyan/blue = (likely) benign"
            self.figure_notes.append("ClinVar variants of %s: %s" % (gene, out["legend"]))
        if res.get("ok"):
            got = data if use_clinvar else feats
            self.annotations.append({
                "tool": "annotate", "label": ("ClinVar variants of %s" % gene) if use_clinvar else ("UniProt %s" % ", ".join(kinds or [kind])),
                "database": "ClinVar" if use_clinvar else "UniProt", "source": source, "accession": acc, "gene": gene, "kind": kind,
                "model": summary.get("model") or model, "chains": summary.get("chains") or [],
                "chain_status": [dict(c) for c in (mapping.get("chain_status") or [])],
                "placed_by": summary.get("status") or {}, "numbering": "uniprot",
                "release": str(got.get("release") or ""), "fetched": str(got.get("fetched") or ""),
                "url": ("https://www.ncbi.nlm.nih.gov/clinvar/?term=%s[gene]" % gene) if use_clinvar else ("https://rest.uniprot.org/uniprotkb/%s" % acc),
                "legend": out.get("legend") or ("%s = %s" % (color, ", ".join(kinds or [kind]))), "mapped": summary.get("mapped", 0)})
            out["pathogenic"] = [it["label"] for it in items if it.get("pathogenic")][:40]
            # which disease each pathogenic variant is recorded for, so "which of these cause X" is answered from data
            out["conditions"] = dict(list({it["label"]: it["conditions"] for it in items
                                           if it.get("pathogenic") and it.get("conditions")}.items())[:40])
            out["by_significance"] = {}
            for it in items:
                out["by_significance"][it["type"]] = out["by_significance"].get(it["type"], 0) + 1
        return out

    def _last_assistant_text(self) -> str:
        for m in reversed(self.conversation):
            if m.role == "assistant":
                t = m.text().strip()
                if t:
                    return t
        return ""

    # ------------------------------------------------------------ memory
    def _estimated_tokens(self) -> int:
        n = 0
        for m in self.conversation:
            for p in m.parts:
                if isinstance(p, TextPart):
                    n += estimate_tokens(p.text)
                elif isinstance(p, ToolResult):
                    n += estimate_tokens(p.content)
                elif isinstance(p, ToolCall):
                    n += estimate_tokens(json.dumps(p.args))
                elif isinstance(p, ImagePart) and p.b64:
                    n += 1200           # about what a picture with a long side of 1024 px costs
            n += estimate_tokens(m.meta.get("context", ""))
        return n

    def _maybe_compact(self) -> None:
        if (len(self.conversation) < self.config.compact_after_messages
                and self._estimated_tokens() < self.config.compact_after_tokens):
            return
        # keep about the last 8 messages verbatim; summarise the rest. The kept part starts at a user message:
        # Gemini refuses a history that opens with a function call (HTTP 400 on every later turn), and a cut
        # after a call would separate it from its results
        start = max(0, len(self.conversation) - 8)
        cut = start
        while cut > 0 and self.conversation[cut].role != "user":
            cut -= 1
        if cut == 0:
            # a long turn reaches back to the start: keep from the next user message instead, if there is one
            cut = next((k for k in range(start + 1, len(self.conversation)) if self.conversation[k].role == "user"), 0)
            if cut == 0:
                return      # one long turn: nothing before it to summarise
        old, recent = self.conversation[:cut], self.conversation[cut:]
        transcript = []
        for m in old:
            if m.role == "user":
                transcript.append("User: " + m.text())
            elif m.role == "assistant":
                t = m.text()
                calls = ["%s(%s)" % (c.name, json.dumps(c.args)[:200]) for c in m.tool_calls()]
                transcript.append("Assistant: " + t + (" [called: " + "; ".join(calls) + "]" if calls else ""))
            elif m.role == "tool":
                transcript.append("Results: " + "; ".join(
                    ("ERROR " if r.is_error else "") + r.content[:200] for r in m.tool_results_list()))
        try:
            msg = Message.user("Summarize the following conversation in under 200 words, keeping model numbers, "
                               "accessions, residue numbers and the current state of the scene:\n\n" + "\n".join(transcript))
            reply, u = self.provider.stream(self._system, [msg], [], on_delta=None, cancel=None)
            self.total_usage.add(u)
            new_summary = reply.text().strip()
        except Exception:
            new_summary = "\n".join(transcript)[-3000:]
        self.summary = (self.summary + "\n" + new_summary).strip() if self.summary else new_summary
        for m in old:
            m.meta.pop("context", None)
        self.archived.extend(old)
        # strip context blocks from retained old messages to save tokens
        for m in recent:
            if m.role == "user" and m is not recent[-1]:
                m.meta.pop("context", None)
        self.conversation = recent


def export_lines_for(agent, edition: str = "chimerax") -> List[str]:
    """Replayable script from the execution journal (same format as the panel's export)."""
    head = "# ChimeraX command script exported by Pellaeon" if edition != "chimera" else "# Chimera command script exported by Pellaeon Classic"
    lines = [head, ""]
    for j in agent.journal:
        if j.get("ok") and not j.get("noop"):
            lines.append(j["command"])
        elif j.get("ok"):
            lines.append("# matched nothing: %s" % j["command"])
        else:
            lines.append("# failed: %s   (%s)" % (j.get("command", ""), (j.get("error") or "")[:80].replace("\n", " ")))
    return lines
