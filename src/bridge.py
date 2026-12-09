"""ChimeraX side of the executor: runs commands on the main thread, captures
the log, and snapshots the session state. This is the only module (besides
tool.py and cmd.py) that imports ChimeraX.
"""
from __future__ import annotations

import base64
import io
import re
import os
import queue
import threading
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

from chimerax.core.logger import StringPlainTextLog

from .core.knowledge import Knowledge, load_json
from .core.prompt import gotchas_for_index, prompt_variant
from .core.uniprot import UniProtClient


class _CapturingLog(StringPlainTextLog):
    """Collect messages by level while letting them reach the ChimeraX Log too."""

    def __init__(self, logger, echo: bool = True):
        super().__init__(logger)
        self.by_level = {d: [] for d in self.LEVEL_DESCRIPTS}
        self.echo = echo

    def log(self, level, msg):
        self.by_level[self.LEVEL_DESCRIPTS[level]].append(msg)
        return not self.echo  # True = consumed (not shown elsewhere)


def _run_on_main_thread(session, func: Callable[[], Any], timeout: Optional[float] = None) -> Any:
    """Run ``func`` on ChimeraX's main thread and return its result (or re-raise)."""
    ui = session.ui
    inner = func

    def func():
        # whatever Pellaeon runs is its own work, not something the user did by hand (awareness.py)
        w = getattr(session, "_pellaeon_watcher", None)
        if w is not None:
            w.depth += 1
        try:
            return inner()
        finally:
            if w is not None:
                w.depth -= 1
    if not getattr(ui, "is_gui", False) or threading.current_thread() is threading.main_thread():
        return func()
    q: "queue.Queue" = queue.Queue()

    def wrapper():
        try:
            q.put((True, func()))
        except BaseException as e:  # noqa: BLE001
            q.put((False, e))
    ui.thread_safe(wrapper)
    ok, value = q.get(timeout=timeout)
    if ok:
        return value
    raise value


def data_path(*parts: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", *parts)


def app_dirs():
    from chimerax import app_dirs as dirs
    return dirs


def pellaeon_dir(kind: str = "data") -> str:
    """Pellaeon's own folder, outside ChimeraX's per-version directory so keys and chats survive upgrades."""
    d = app_dirs()
    base = {"data": d.user_data_dir, "config": d.user_config_dir, "cache": d.user_cache_dir}[kind]
    if re.match(r"^\d+(\.\d+)*$", os.path.basename(base.rstrip("/\\"))):
        base = os.path.dirname(base.rstrip("/\\"))
    path = os.path.join(base, "Pellaeon")
    os.makedirs(path, exist_ok=True)
    return path


def chimerax_version() -> str:
    try:
        from chimerax.core import version
        return str(version)
    except Exception:
        try:
            from chimerax.core import buildinfo
            return str(buildinfo.version)
        except Exception:
            return "unknown"


def docs_dirs() -> List[str]:
    dirs = []
    try:
        from chimerax.core import toolshed
        for d in toolshed.get_help_directories():
            cmd_dir = os.path.join(d, "user", "commands")
            if os.path.isdir(cmd_dir):
                dirs.append(cmd_dir)
    except Exception:
        pass
    if not dirs:
        try:
            from chimerax import app_data_dir
            cmd_dir = os.path.join(app_data_dir, "docs", "user", "commands")
            if os.path.isdir(cmd_dir):
                dirs.append(cmd_dir)
        except Exception:
            pass
    return dirs


def registry_usage_entries(session, max_entries: int = 1200) -> Dict[str, str]:
    """usage strings for registered commands (covers commands the docs miss), with the defaults the
    usage text leaves out. ChimeraX 1.12 registers about 600 names; the old cap of 400 dropped
    everything from `select down` to `zoom` (sequence, surface, volume, view ...)."""
    out: Dict[str, str] = {}
    # Listing the commands and asking for their usage makes ChimeraX register every bundle's deferred commands. Two
    # registrations of one name log "FYI: command is replacing existing command: "measure contactArea"" (1.12 and
    # 1.14.dev) when Pellaeon starts. The scan only reads; what it makes ChimeraX log is caught,
    # and everything but those lines is logged again afterwards (another bundle's warning must not disappear).
    try:
        quiet = _HeldLog(session.logger)
        session.logger.add_log(quiet)
    except Exception:
        quiet = None
    try:
        try:
            from chimerax.core.commands import cli
            names = cli.registered_commands(multiword=True)
        except Exception:
            return out
        for name in names[:max_entries]:
            try:
                text = re.sub(r"<[^>]+>", "", cli.usage(session, name, show_hidden=False))
                defaults = _usage_defaults(name)
                out[name] = text + ("\nDefaults: " + defaults if defaults else "")
            except Exception:
                continue
    finally:
        if quiet is not None:
            session.logger.remove_log(quiet)
            quiet.replay(session.logger)
    return out


class _HeldLog(StringPlainTextLog):
    """Holds what is logged while it is attached, with its level, to log it again after remove_log; the
    "replacing existing command" notices of a registry scan are dropped."""

    def log(self, level, msg):
        self._msgs.append((level, msg))
        return True

    def replay(self, logger):
        for level, msg in self._msgs:
            if "replacing existing command" in msg:
                continue
            try:
                text = msg[:-1] if msg.endswith("\n") else msg
                if level >= self.LEVEL_ERROR:
                    logger.error(text)
                elif level >= self.LEVEL_WARNING:
                    logger.warning(text)
                else:
                    logger.info(text)
            except Exception:  # noqa: BLE001
                pass
        self._msgs = []


def _usage_defaults(name: str) -> str:
    """`pad 0.05, clip true` for a registered command: the plain-value defaults of its options."""
    import inspect
    from chimerax.core.commands import cli
    c = cli.Command(None)
    c.current_text = name
    c._find_command_name(no_aliases=True)
    ci = c._ci
    if ci is None or c.amount_parsed != len(name):
        return ""
    try:
        params = inspect.signature(ci._function).parameters
    except (TypeError, ValueError):
        return ""
    hidden = set(getattr(ci, "_hidden", ()) or ())
    pairs = []
    for py_name in ci._keyword:
        if py_name in hidden:
            continue
        p = params.get(py_name)
        if p is None or p.default is inspect.Parameter.empty or p.default is None or p.default == "":
            continue
        if isinstance(p.default, (bool, int, float, str)):
            pairs.append("%s %s" % (cli.user_kw(py_name), str(p.default).lower() if isinstance(p.default, bool) else p.default))
    return ", ".join(pairs[:14])


# Color keys and the pellaeon_title label describe the structure they were drawn for. Closing that
# structure left them on screen, over whatever was opened next; now they go with it.
# a key made by an attribute coloring (`color bfactor #1 key true`, `mlp #1 key true`) belongs to that structure too
_OVERLAY_RE = re.compile(r"^\s*(key\s+(?!delete\b)\S|2dlabels\s+(create|change)\s+pellaeon_title\b|"
                         r"(colou?r\s+(bfactor|byattr\w*)|mlp|coulombic)\b.*\bkey\s+(true|t|yes|1)\b)", re.I)


def _entry_metadata(m) -> str:
    """Method, resolution and citation from the mmCIF header: asked for 7kkj's resolution and journal, models
    answered from memory (2.7 A in Nature Communications; 1.60 A in Nature) even after reading the Log."""
    try:
        from chimerax.mmcif import get_mmcif_tables_from_metadata
        refine, em, exptl, cit = get_mmcif_tables_from_metadata(m, ["refine", "em_3d_reconstruction", "exptl", "citation"])
    except Exception:  # noqa: BLE001
        return ""
    parts = []

    def first(tab, field):
        try:
            v = tab.fields([field])[0][0] if tab is not None else ""
        except Exception:  # noqa: BLE001
            return ""
        return "" if v in ("?", ".", None) else str(v)
    method = first(exptl, "method")
    res = first(refine, "ls_d_res_high") or first(em, "resolution")
    if method:
        parts.append(method.lower())
    if res:
        try:
            parts.append("%.2f A resolution" % float(res))
        except ValueError:
            pass
    title, journal, year = first(cit, "title"), first(cit, "journal_abbrev"), first(cit, "year")
    if journal or title:
        parts.append("published %s%s%s" % (journal, (" " + year) if year else "", (': "%s"' % title[:90]) if title else ""))
    return "; ".join(parts)


def parse_error(session, text: str) -> str:
    """ChimeraX's own parser, without executing: the error it would raise, or "". About 3 ms.

    The parse phase of chimerax.core.commands.cli.Command.run, stopped before the function call.
    A malformed command (`select :10 add`, `cartoon style helix tube`, `color #1 rde`) is caught
    here with zero side effects, so the model gets the usage on the first try and nothing before
    it in the batch has to be undone."""
    return parse_error_and_hint(session, text)[0]


def parse_error_and_hint(session, text: str) -> "tuple[str, str]":
    """(parser error, hint) — the hint names the word the parser stopped at and, from the command's
    registration, what could stand there. "" and "" for a command that parses."""
    from chimerax.core.commands import cli
    c = cli.Command(session)
    c._reset()
    c.current_text = text

    def fail(err: str) -> "tuple[str, str]":
        try:
            return err, _parse_hint(c, err)
        except Exception:  # noqa: BLE001
            return err, ""

    try:
        while True:
            c._find_command_name(True)
            if c._error:
                return fail(str(c._error))
            if not c._ci:
                if len(c.current_text) > c.amount_parsed and c.current_text[c.amount_parsed] == ";":
                    c.amount_parsed += 1
                    continue
                return "", ""
            prev = c._process_positional_arguments()
            if c._error:
                return fail(str(c._error))
            c._process_keyword_arguments(True, prev)
            if c._error:
                return fail(str(c._error))
            missing = [kw for kw in c._ci._required_arguments if kw not in c._kw_args]
            if missing:
                return fail("Missing required %s" % ", ".join('"%s"' % m for m in missing))
            for cond in c._ci._postconditions:
                if not cond.check(c._kw_args):
                    return fail(str(cond.error_message()))
            rest = c.current_text[c.amount_parsed:]
            if not rest.strip():
                return "", ""
            if rest.lstrip().startswith(";"):
                c.amount_parsed = len(c.current_text) - len(rest.lstrip()) + 1
                c._ci = None
                c._kw_args = {}
                continue
            return fail("Unexpected text after the command: %r" % rest.strip()[:40])
    except Exception:  # noqa: BLE001  (the parser is not ours to debug; let the real run report)
        return "", ""


# The parser's "Expected a keyword" says nothing about which word was wrong or what the command takes.
# The registration (CmdDesc) knows both, so the hint is built from it: a subcommand written after the
# spec (`surface #1 style mesh`), a misspelt option (`thick` for thickness), a built-in class after a
# spec (`show #1 ligand atoms`), or simply the list of options. One less round trip for the model.
_KW_ERR_RE = re.compile(r"\bor a keyword$|^Expected a keyword$|^Expected fewer arguments|^Unexpected text after")
_ARG_ERR_RE = re.compile(r'^(?:Missing or invalid|Invalid) "(\w+)" argument')
_CLASS_WORDS = ("protein", "nucleic", "ligand", "solvent", "ions", "water", "backbone", "sidechain", "helix",
                "strand", "coil", "sel", "main", "side", "ribbon")


def _annotation_text(ann) -> str:
    from chimerax.core.commands import cli
    if isinstance(ann, cli.EnumOf):
        ids = list(ann.ids)
        return "one of " + ", ".join("'%s'" % i for i in ids[:16]) + (", ..." if len(ids) > 16 else "")
    if isinstance(ann, cli.Or):
        parts = [_annotation_text(a) for a in ann.annotations]
        return " or ".join(p for p in parts if p)
    name = getattr(ann, "name", None)
    return str(name) if name else ""


# first words of commands a repair never touches: they write files, delete or close things, or open windows
_NO_REPAIR_WORDS = {"delete", "close", "save", "marker", "markers", "sequence", "ui", "tool", "open", "toolshed", "alias",
                    "runscript", "cd", "shell", "remotecontrol", "python", "pyscript", "exit", "quit", "stop", "combine",
                    "split", "changechains", "renumber", "swapaa", "swapna", "addh", "delete", "movie", "snapshot", "log"}


_ENTRY_NAMES_CACHE: Dict[Tuple[int, int, str], Dict[str, List[str]]] = {}


def _chain_entry_names(m) -> Dict[str, List[str]]:
    """chain id -> UniProt entry names (HBB_HUMAN) from the file's reference tables; {} when there are none."""
    key = (id(m), int(getattr(m, "num_chains", 0) or 0), str(getattr(m, "name", "")))
    if key in _ENTRY_NAMES_CACHE:
        return _ENTRY_NAMES_CACHE[key]
    out: Dict[str, List[str]] = {}
    try:
        from chimerax.atomic import uniprot_ids
        for e in uniprot_ids(m):
            name = (getattr(e, "uniprot_name", "") or "").upper()
            ch = getattr(e, "chain_id", None)
            if name and ch and name not in out.setdefault(ch, []):
                out[ch].append(name)
    except Exception:  # noqa: BLE001
        out = {}
    if len(_ENTRY_NAMES_CACHE) > 200:
        _ENTRY_NAMES_CACHE.clear()
    _ENTRY_NAMES_CACHE[key] = out
    return out


_DISPLAY_FAMILIES = {"color", "colour", "cartoon", "surface", "show", "hide", "style", "transparency", "size", "label",
                     "lighting", "graphics", "ribbon", "rainbow"}


def strict_parse(session, t: str, command_name: str = "") -> bool:
    """ChimeraX's parser accepts the whole line as one command: no parser crash counts as a parse, and no spec is
    read as plain text (`color byattribute #1/B:1-10` reads the spec as the attribute name). Nothing is executed."""
    from chimerax.core.commands import cli
    c2 = cli.Command(session)
    c2._reset()
    c2.current_text = t
    try:
        c2._find_command_name(True)
        if c2._error or not c2._ci:
            return False
        new_name = " ".join(str(c2.command_name or "").split()).lower()
        if command_name and new_name != " ".join(command_name.split()).lower() \
                and new_name.split()[0] not in _DISPLAY_FAMILIES:
            # a repair changes which command runs only within display commands (`cartoon #1 hide` -> `cartoon hide #1`,
            # `color #1 bfactor` -> `color bfactor #1`); never elsewhere (`coordset #1 slider` opens a window)
            return False
        prev = c2._process_positional_arguments()
        if c2._error:
            return False
        c2._process_keyword_arguments(True, prev)
        if c2._error or c2.current_text[c2.amount_parsed:].strip():
            return False
        if any(kw not in c2._kw_args for kw in c2._ci._required_arguments):
            return False
        if not all(cond.check(c2._kw_args) for cond in c2._ci._postconditions):
            return False
    except Exception:  # noqa: BLE001
        return False
    # a keyword value that is a spec read as text; an empty value (`open`'s rest_of_line) is not one
    return not any(isinstance(v, str) and v[:1] and v[:1] in "#/:@~" for v in c2._kw_args.values())


def _list_items_match(session, tok: str) -> bool:
    """A residue list under a chain that a repair wrote (`#3/A:296,113,RET`): every item matches atoms under that
    chain. Tokens without a chain or with atom names are not checked."""
    m = re.match(r"^(.*/[^:]*):([^@]+)$", tok)
    if not m or "," not in m.group(2):
        return True
    from chimerax.core.commands import AtomSpecArg
    for item in m.group(2).split(","):
        try:
            spec, _, _ = AtomSpecArg.parse(m.group(1) + ":" + item, session)
            if not len(spec.evaluate(session).atoms):
                return False
        except Exception:  # noqa: BLE001
            return False
    return True


def repair_command(session, text: str) -> "Optional[Tuple[str, str]]":
    """(repaired text, kind) for a command the parser refused, when exactly one small edit that keeps the model's
    words parses (core.cmdrepair); None otherwise. Nothing is executed."""
    from chimerax.core.commands import cli
    from .core.cmdrepair import repair
    c = cli.Command(session)
    c._reset()
    c.current_text = text
    try:
        c._find_command_name(True)
    except Exception:  # noqa: BLE001
        return None
    ci = c._ci
    name = c.command_name or ""

    def enum_owners(word: str) -> List[str]:
        if ci is None:
            return []
        low = word.lower()
        owners = []
        for k, ann in list(ci._keyword.items()):
            anns = list(ann.annotations) if isinstance(ann, cli.Or) else [ann]
            if any(isinstance(a, cli.EnumOf) and low in [str(i).lower() for i in a.ids] for a in anns):
                owners.append(cli.user_kw(k))
        return owners

    if (name.split() or [""])[0].lower() in _NO_REPAIR_WORDS:
        return None                      # commands that change files, models or windows are never rewritten

    def strict_parses(t: str) -> bool:
        if not strict_parse(session, t, name):
            return False
        if not all(_list_items_match(session, tok) for tok in set(t.split()) - set(text.split())):
            return False     # `#1/A:100,200,:LIG` -> `/A:...,LIG` must not drop a LIG that is in another chain
        try:   # the repair must not change what the undo check decides (`marker #1 delete` -> `marker delete #1`)
            from .undo import needs_session
            return bool(needs_session(session, t)) == bool(needs_session(session, text))
        except Exception:  # noqa: BLE001
            return False

    keywords = {cli.user_kw(k) for k in ci._keyword} if ci is not None else set()
    return repair(text, strict_parses, enum_owners, command_words=len(name.split()) if name else 1, keywords=keywords)


def _parse_hint(c, err: str) -> str:
    from chimerax.core.commands import cli
    ci = c._ci
    if ci is None:
        return ""
    command_name = " ".join(str(getattr(c, "command_name", "") or "").split())
    text = c.current_text
    kw_map = getattr(ci, "_keyword_map", {}) or {}
    hidden = set(getattr(ci, "_hidden", ()) or ())
    options = sorted({kw for kw in kw_map if kw_map[kw][0] not in hidden}, key=str.lower)
    m = _ARG_ERR_RE.match(err)
    if m:
        arg = m.group(1)
        py_name = kw_map.get(arg, (None,))[0] or arg
        ann = ci._keyword.get(py_name) or ci._optional.get(py_name) or ci._required.get(py_name)
        if ann is None:
            return ""
        desc = _annotation_text(ann)
        default = _default_of(ci, py_name)
        if isinstance(ann, cli.EnumOf) and default is not None and str(default).lower() not in [str(i).lower() for i in ann.ids]:
            default = None      # `alg` defaults to the Python value 'Needleman-Wunsch', which is not one of its ids
        if not desc and default is None:
            return ""
        return "%s takes %s%s." % (arg, desc or "a value", (" (default %r)" % (default,)) if default is not None else "")
    if not _KW_ERR_RE.search(err):
        return ""
    rest = text[c.amount_parsed:].strip()
    bad = rest.split()[0] if rest else ""
    if not bad:
        return ""
    bad_l = bad.lower().rstrip(",;")
    prefix = command_name + " "
    subs = [n for n in cli.registered_commands(multiword=True) if n.startswith(prefix)]
    sub = next((n for n in subs if n[len(prefix):].lower() == bad_l), None)
    if sub:
        try:
            usage_line = cli.usage(c._session(), sub, show_hidden=False).split("\n")[0]
        except Exception:  # noqa: BLE001
            usage_line = ""
        usage_line = re.sub(r"<[^>]+>", "", usage_line)[:300]
        return ("'%s' is a subcommand, and it goes right after '%s', before the specifier: %s ... . Usage: %s"
                % (bad, command_name, sub, usage_line or sub))
    if bad.endswith(","):
        return ("'%s' ends with a comma, so the specifier ended there. Two specifiers are joined with a space or |, "
                "not a comma: %s #1/A:25 #1/B:25 ..." % (bad, command_name))
    if bad in ("&", "|"):
        return ("The specifier stopped before '%s' because what follows it is not specifier syntax. Classes combine "
                "with | inside parentheses, e.g. #1 & (helix | strand); an attribute test has two colons, e.g. "
                "#1::bfactor>50." % bad)
    if bad_l in _CLASS_WORDS:
        return ("'%s' is a built-in class, not an option of %s. Join it to the specifier with &: %s #1 & %s ..."
                % (bad, command_name, command_name, bad_l))
    import difflib
    lowered = {o.lower(): o for o in options}
    close = difflib.get_close_matches(bad_l, list(lowered), n=2, cutoff=0.7)
    close = [lowered[x] for x in close] + [o for o in options if o.lower().startswith(bad_l) and lowered.get(bad_l) != o]
    close = list(dict.fromkeys(close))[:2]
    shown = ", ".join(options[:24]) + (", ..." if len(options) > 24 else "")
    if close:
        return "'%s' is not an option of %s; did you mean %s? Options: %s" % (
            bad, command_name, " or ".join(close), shown)
    if not options and not subs:
        return "%s takes no options after '%s'." % (command_name, bad)
    out = "'%s' is not an option of %s." % (bad, command_name)
    positional = []
    for py_name, ann in (list(ci._required.items()) + list(ci._optional.items()))[:4]:
        desc = _annotation_text(ann).replace(" or nothing", "")
        if desc and py_name not in ("objects", "atoms", "models", "residues", "spec", "surfaces", "volumes"):
            if len(desc) > 140:
                desc = desc[:140].rsplit(",", 1)[0] + ", ..."
            positional.append("%s (%s)" % (cli.user_kw(py_name), desc))
    if positional:
        out += " Positional after the specifier: %s." % "; ".join(positional)
    if options:
        out += " Options: %s." % shown
    if subs:
        out += " Subcommands: %s." % ", ".join(s[len(prefix):] for s in subs[:16])
    return out


def _default_of(ci, py_name: str):
    """The Python default of a command's keyword, when it is a plain value worth telling the model."""
    import inspect
    try:
        p = inspect.signature(ci._function).parameters.get(py_name)
    except (TypeError, ValueError):
        return None
    if p is None or p.default is inspect.Parameter.empty or p.default is None:
        return None
    return p.default if isinstance(p.default, (bool, int, float, str)) else None


def _alignments(session) -> list:
    return list(getattr(getattr(session, "alignments", None), "alignments", []) or [])


def _track_overlays(session, commands: List[str], results: List[Dict[str, Any]]) -> None:
    if not any(r.get("ok") and _OVERLAY_RE.match(str(r.get("command", ""))) for r in results):
        return
    from chimerax.atomic import all_atomic_structures
    structs = list(all_atomic_structures(session))
    ids = set(re.findall(r"#(\d+)", " ".join(commands)))
    # a key that names no model belongs to the only structure, never to "all of them"
    owners = [m for m in structs if m.id and str(m.id[0]) in ids] or (structs if len(structs) == 1 else [])
    if not owners:
        return
    session._pellaeon_overlay_owners = owners
    if getattr(session, "_pellaeon_overlay_handler", None) is None:
        session._pellaeon_overlay_handler = session.triggers.add_handler("remove models", _models_removed)


def _models_removed(trigger_name, models):
    session = next((m.session for m in models if getattr(m, "session", None) is not None), None)
    owners = getattr(session, "_pellaeon_overlay_owners", None) if session is not None else None
    if not owners or not any(m in owners for m in models):
        return
    session._pellaeon_overlay_owners = None
    if getattr(session.ui, "is_gui", False):
        # not from inside the trigger that is closing models: after the next frame
        def once(*_):
            _clear_overlays(session)
            from chimerax.core.triggerset import DEREGISTER
            return DEREGISTER
        session.triggers.add_handler("new frame", once)
    else:
        _clear_overlays(session)


def _overlay_models(session) -> list:
    out = []
    try:
        from chimerax.color_key.model import get_model
        key = get_model(session, create=False)
        if key is not None and not key.deleted:
            out.append(key)
    except Exception:  # noqa: BLE001
        pass
    try:
        from chimerax.label.label2d import session_labels
        lm = session_labels(session, create=False)
        lbl = lm.named_label("pellaeon_title") if lm is not None else None
        if lbl is not None and lbl.drawing is not None:
            out.append(lbl.drawing)
    except Exception:  # noqa: BLE001
        pass
    return out


def _sync_overlays(session) -> None:
    """The key and title describe their structures: hidden while all of those are hidden (a morph hides its inputs and
    the key stayed over the morph), shown again with them."""
    owners = [m for m in (getattr(session, "_pellaeon_overlay_owners", None) or []) if not getattr(m, "deleted", False)]
    if not owners:
        return
    shown = any(m.display and m.parents_displayed for m in owners)
    for o in _overlay_models(session):
        if bool(o.display) != shown:
            o.display = shown


def _clear_overlays(session) -> None:
    removed = []
    try:
        from chimerax.color_key.model import get_model
        key = get_model(session, create=False)
        if key is not None and not key.deleted:
            key.delete()
            removed.append("color key")
    except Exception:  # noqa: BLE001
        pass
    try:
        from chimerax.label.label2d import session_labels
        lm = session_labels(session, create=False)
        lbl = lm.named_label("pellaeon_title") if lm is not None else None
        if lbl is not None:
            lbl.delete()
            removed.append("title")
    except Exception:  # noqa: BLE001
        pass
    if removed:
        session.logger.info("Pellaeon: removed the %s drawn for the closed structure." % " and ".join(removed))


_REMOTE_FILE_RE = re.compile(r"^\s*(open|runscript)\s+(https?://\S+\.(?:py|cxc|pdb|cif|mmcif|ent|pdb\.gz|cif\.gz))(\s.*)?$", re.I)
_HELP_RE = re.compile(r"^\s*(?:help|open\s+help:(?:user/)?(?:commands/)?)\s*([A-Za-z0-9_ ]*?)(?:\.html)?\s*$", re.I)

class ChimeraXExecutor:
    """Executor implementation for the agent. Safe to call from any thread."""

    def __init__(self, session, log=None):
        self.session = session
        self.last_error: Optional[str] = None
        self.uniprot = UniProtClient(os.path.join(pellaeon_dir("cache"), "uniprot"))
        from .core.clinvar import ClinVarClient
        self.clinvar = ClinVarClient(os.path.join(pellaeon_dir("cache"), "clinvar"))
        self._knowledge: Optional[Knowledge] = None
        self._log = log or session.logger.info
        try:   # one watcher per session; a second executor (a headless `pellaeon` command) must not wipe what it saw
            from .awareness import watcher
            _run_on_main_thread(session, lambda: watcher(session))
        except Exception:  # noqa: BLE001  (awareness is a convenience; Pellaeon works without it)
            pass

    # ---------------------------------------------------------- what the user did by hand
    def begin_turn(self) -> Dict[str, Any]:
        from .awareness import watcher
        w = watcher(self.session)
        changes = _run_on_main_thread(self.session, w.begin_turn)
        # PELLAEON_AWARENESS=off: the evaluation baseline without the manual-change report
        return {} if os.environ.get("PELLAEON_AWARENESS", "on") == "off" else changes

    def end_turn(self) -> None:
        from .awareness import watcher
        w = watcher(self.session)
        _run_on_main_thread(self.session, w.end_turn)

    def reset_awareness(self) -> None:
        from .awareness import watcher
        w = watcher(self.session)
        _run_on_main_thread(self.session, w.reset)

    # ---------------------------------------------------------- knowledge
    @property
    def knowledge(self) -> Knowledge:
        if self._knowledge is None:
            cheat = {}
            try:
                cheat = load_json(data_path("cheatsheet.json"))
            except Exception:
                pass
            entries = _run_on_main_thread(self.session, lambda: registry_usage_entries(self.session))
            workflows, recipe_library = [], []
            for name, target in (("tutorials.json", "workflows"), ("recipe_library.json", "recipes")):
                try:
                    data = load_json(data_path(name))
                    if target == "workflows":
                        workflows = data.get("workflows", data) if isinstance(data, dict) else data
                    else:
                        recipe_library = data.get("recipes", data) if isinstance(data, dict) else data
                except Exception:
                    pass
            guides = []
            gdir = data_path("guides")
            if os.path.isdir(gdir):
                for name in sorted(os.listdir(gdir)):
                    if name.endswith(".txt"):
                        try:
                            with open(os.path.join(gdir, name), "r", encoding="utf-8", errors="replace") as f:
                                guides.append((name[:-4].replace("_", " "), f.read()))
                        except Exception:
                            pass
            gotchas = None
            tool_names: List[str] = []
            if prompt_variant() in ("e", "e2"):
                # variants e and e2 serve the command gotchas as passages instead of carrying them in the static prompt
                try:
                    with open(data_path("gotchas.md"), "r", encoding="utf-8") as f:
                        gotchas = gotchas_for_index(f.read(), prompt_variant())
                    from .core.tools import ALL_TOOLS
                    tool_names = [t.name for t in ALL_TOOLS]
                except Exception:
                    gotchas = None
            self._knowledge = Knowledge(pellaeon_dir("cache"), chimerax_version(), docs_dirs(),
                                        cheatsheet=cheat, registry_entries=entries,
                                        workflows=workflows, recipe_library=recipe_library, guides=guides, log=self._log,
                                        gotchas=gotchas, tool_names=tool_names)
        return self._knowledge

    def ensure_index(self, progress=None):
        return self.knowledge.ensure(progress)

    def rebuild_index(self, progress=None):
        return self.knowledge.rebuild(progress)

    # ---------------------------------------------------------- commands
    def _update_graphics(self) -> bool:
        """Build pending ribbon/atom geometry now (normally done at the next redraw). True when anything was open."""
        try:
            from chimerax.atomic import all_atomic_structures
            structures = all_atomic_structures(self.session)
            for s in structures:
                s.update_graphics_if_needed()
            return len(structures) > 0
        except Exception:  # noqa: BLE001
            return False

    def run_commands(self, commands: List[str], cancel=None) -> List[Dict[str, Any]]:
        """Run a batch, one main-thread hop per command: the window stays live between commands, and a Stop
        pressed while one runs is seen before the next starts. A download for `open <url>` happens on the
        calling thread, before the hop, so the main thread never waits on the network."""
        batch = _run_on_main_thread(self.session, lambda: self._batch_begin(commands))
        results: List[Dict[str, Any]] = []
        finished = True
        self.last_error = None       # a batch stopped before its end keeps no error from an earlier one
        for cmd in commands:
            if cancel is not None and cancel.is_set():
                finished = False
                break
            entry: Dict[str, Any] = {"command": cmd, "ok": False, "info": [], "warnings": [], "error": ""}
            rm = _REMOTE_FILE_RE.match(cmd)
            if rm:
                # `open https://.../flip.py` makes ChimeraX save a copy in ~/Downloads every time; fetch it into
                # Pellaeon's cache and run the local copy instead
                try:
                    from . import analysis
                    local = analysis.fetch_to_cache(rm.group(2), "recipes" if rm.group(2).lower().endswith((".py", ".cxc")) else "downloads")
                    cmd = "%s %s%s" % ("runscript" if local.lower().endswith(".py") else "open",
                                       ('"%s"' % local) if " " in local else local, rm.group(3) or "")
                    entry["command"] = cmd
                    entry["fetched_from"] = rm.group(2)
                except Exception as e:  # noqa: BLE001
                    entry["error"] = "Could not download %s: %s" % (rm.group(2), e)
                    results.append(entry)
                    self.last_error = entry["error"]
                    finished = False
                    break
            _run_on_main_thread(self.session, lambda: self._run_one_main(cmd, entry))
            results.append(entry)
            if not entry["ok"]:
                self.last_error = "%s -> %s" % (cmd, entry["error"])
                finished = False
                break
        if finished:
            self.last_error = None
        _run_on_main_thread(self.session, lambda: self._batch_end(commands, results, batch))
        return results

    def _batch_begin(self, commands: List[str]) -> Dict[str, Any]:
        """Main thread: what is open before the batch, for the report of what it opened."""
        self.last_returns: Dict[str, Any] = {}   # values returned by commands (e.g. matchmaker's atom pairs)
        try:
            from .analysis import before_batch
            before_batch(self.session, commands)
        except Exception:  # noqa: BLE001  (bookkeeping must never fail a command batch)
            pass
        return {"tools": set(id(t) for t in self.session.tools.list()),
                "alignments": set(id(a) for a in _alignments(self.session))}

    def _run_one_main(self, cmd: str, entry: Dict[str, Any]) -> None:
        """Main thread: run one command and fill in its result entry."""
        from chimerax.core.commands import run
        from chimerax.core.errors import UserError, NotABug
        models_before = set(id(m) for m in self.session.models.list())
        hm = _HELP_RE.match(cmd)
        if hm:
            # `help X` opens a browser (the system browser in a headless run); answer with the usage text instead
            entry["ok"] = True
            entry["not_run"] = True
            entry["info"] = [self.command_usage(hm.group(1)) if hm.group(1) else
                             "help opens the documentation browser; ask for a command's usage instead."]
            return
        if re.match(r"^\s*movie\s+record\b", cmd, re.I):
            try:   # an encode that was refused leaves the recorder running; every later `movie record` then fails
                mv = getattr(self.session, "movie", None)
                if mv is not None and mv.is_recording():
                    run(self.session, "movie stop", log=False)
                    run(self.session, "movie reset", log=False)
                    entry["note"] = "A recording left running by an earlier request was stopped and its frames cleared first."
            except Exception:  # noqa: BLE001
                pass
        perr, phint = parse_error_and_hint(self.session, cmd)
        if perr and "repair" not in {x.strip() for x in os.environ.get("PELLAEON_OFF", "").split(",")}:
            try:
                fixed = repair_command(self.session, cmd)
            except Exception:  # noqa: BLE001  (a repair must never cost the refusal message)
                fixed = None
            if fixed:
                # the parser refused the model's line; exactly one edit that keeps its words parses: run that one
                entry["repaired_from"] = cmd
                entry["repair_kind"] = fixed[1]
                entry["refused_with"] = perr
                cmd = fixed[0]
                entry["command"] = cmd
                perr, phint = "", ""
        if perr:
            entry["error"] = perr
            if phint:
                entry["parse_hint"] = phint
            entry["not_run"] = True     # refused by the parser; nothing changed
            return
        with _CapturingLog(self.session.logger, echo=True) as cap:
            try:
                self.last_returns[cmd] = run(self.session, cmd, log=True, return_list=True)
                entry["ok"] = True
            except (UserError, NotABug) as e:
                if "No displayed objects" in str(e) and self._update_graphics():
                    # `view #1/B` right after `cartoon #1/B` in the same batch: the ribbon exists only after
                    # the next redraw, so the view found nothing to look at. Build it and try once more.
                    try:
                        self.last_returns[cmd] = run(self.session, cmd, log=True, return_list=True)
                        entry["ok"] = True
                    except (UserError, NotABug) as e2:
                        entry["error"] = str(e2)
                else:
                    entry["error"] = str(e)
            except Exception as e:  # noqa: BLE001
                entry["error"] = "%s: %s" % (e.__class__.__name__, e)
                entry["traceback"] = traceback.format_exc()[-1500:]
        # ChimeraX calls the info level "note"; drop the command echo line
        infos = cap.by_level.get("note", []) + cap.by_level.get("info", [])
        entry["info"] = [m.strip() for m in infos
                         if m.strip() and not m.startswith("Executing:") and m.strip() != cmd.strip()][:20]
        entry["warnings"] = [m.strip() for m in cap.by_level.get("warning", []) if m.strip()][:10]
        errs = [m.strip() for m in cap.by_level.get("error", []) + cap.by_level.get("bug", []) if m.strip()]
        if errs and not entry["error"]:
            entry["error"] = errs[0]
            entry["ok"] = False
        elif errs:
            entry["error_log"] = errs[:3]
        # trim very long info dumps. Read-only reports keep more: `log metadata` of an entry with many authors
        # was cut before its resolution line and a model then invented one; a long `info residues` list is
        # also summarized as ranges before it is cut (the first dozen residues were reported as the answer)
        reading = cmd.split()[0].lower() in ("log", "info", "measure") if cmd.split() else False
        if reading:
            from .core.fixups import residue_ranges_summary
            summary = residue_ranges_summary("\n".join(entry["info"]))
            if summary:
                entry["summary"] = summary
        if reading:   # a listing is counted here: models asked "how many atoms" miscounted the lines themselves
            whole = "\n".join(entry["info"])
            listed = {k: len(re.findall(r"(?m)^%s id " % k, whole)) for k in ("atom", "residue", "chain", "model")}
            listed = {k + "s": n for k, n in listed.items() if n > 1}
            if listed:
                entry["listed"] = listed
            if any(len(m) > 3000 for m in entry["info"]):
                entry["truncated"] = "the listing is cut short here; the counts in 'listed' are for the whole of it"
        entry["info"] = [m[:3000 if reading else 500] for m in entry["info"]]
        try:   # e.g. `define centroid` makes #1.2 and says nothing about its number
            made = [m for m in self.session.models.list() if id(m) not in models_before]
            if made:
                entry["new_models"] = ["#%s %s" % (m.id_string, m.name) for m in made][:8]
        except Exception:  # noqa: BLE001
            pass

    def _batch_end(self, commands: List[str], results: List[Dict[str, Any]], batch: Dict[str, Any]) -> None:
        """Main thread: the windows the batch opened, and the bookkeeping for overlays and undo."""
        new = [t for t in self.session.tools.list() if id(t) not in batch["tools"] and t.tool_name != "Pellaeon"]
        self.last_new_tools = [t.tool_name for t in new]
        if not getattr(self.session.ui, "is_gui", False):   # headless: an alignment is the window it would have opened
            self.last_new_tools += ["Sequence Viewer" for a in _alignments(self.session) if id(a) not in batch["alignments"]]
        self.session._pellaeon_opened_tools = [t for t in getattr(self.session, "_pellaeon_opened_tools", [])
                                               if t in self.session.tools.list()] + new
        try:
            _track_overlays(self.session, commands, results)
            _sync_overlays(self.session)
        except Exception:  # noqa: BLE001  (bookkeeping must never fail a command batch)
            pass
        try:
            from .analysis import note_checkpoint_activity
            note_checkpoint_activity(self.session, commands, results)
        except Exception:  # noqa: BLE001  (bookkeeping must never fail a command batch)
            pass
        w = getattr(self.session, "_pellaeon_watcher", None)
        if w is not None:
            w.absorb()     # commands run outside a request (panel re-run, chips) are Pellaeon's, not the user's

    def app_version(self) -> str:
        return chimerax_version()

    def command_usage(self, name: str) -> str:
        def f():
            from chimerax.core.commands import cli
            try:
                return cli.usage(self.session, name.strip(), show_hidden=False)
            except Exception as e:  # noqa: BLE001
                # try the first word only (e.g. "cartoon style" -> "cartoon")
                first = name.strip().split()[0] if name.strip() else ""
                try:
                    return cli.usage(self.session, first, show_hidden=False)
                except Exception:
                    return "No such command: %s (%s)" % (name, e)
        return _run_on_main_thread(self.session, f)

    def search_docs(self, query: str, k: int = 5) -> List[Dict[str, Any]]:
        return self.knowledge.search(query, k)

    def resolve_protein(self, query: str, organism: str = "human") -> Dict[str, Any]:
        return self.uniprot.resolve(query, organism)

    def protein_features(self, accession: str, kinds: Optional[List[str]] = None) -> Dict[str, Any]:
        return self.uniprot.features(accession, kinds)

    def protein_sequence(self, accession: str) -> str:
        return self.uniprot.sequence(accession)

    def find_structures(self, accession: str, method: str = "", ligand: str = "", limit: int = 10) -> Dict[str, Any]:
        if not hasattr(self, "_beacons"):
            from .core.beacons import BeaconsClient
            self._beacons = BeaconsClient(os.path.join(pellaeon_dir("cache"), "beacons"))
        return self._beacons.structures(accession, method=method, ligand=ligand, limit=limit)

    def search_pdb(self, query: str, organism: str = "", molecule: str = "", method: str = "", alone: bool = False,
                   limit: int = 8) -> Dict[str, Any]:
        if not hasattr(self, "_pdbsearch"):
            from .core.pdbsearch import PdbSearchClient
            self._pdbsearch = PdbSearchClient(os.path.join(pellaeon_dir("cache"), "pdbsearch"))
        return self._pdbsearch.search(query, organism=organism, molecule=molecule, method=method, alone=alone, limit=limit)

    def prepare_compare(self, reference: str, other: str, chain: Optional[str] = None) -> Dict[str, Any]:
        from .analysis import prepare_compare
        return _run_on_main_thread(self.session, lambda: prepare_compare(self.session, reference, other, chain))

    def compute_displacement(self, prep: Dict[str, Any]) -> Dict[str, Any]:
        from .analysis import compute_displacement
        returns = []

        def flatten(v):
            if isinstance(v, dict):
                returns.append(v)
            elif isinstance(v, (list, tuple)):
                for x in v:
                    flatten(x)
        for cmd, val in getattr(self, "last_returns", {}).items():
            if cmd.startswith(("matchmaker", "mm ")):
                flatten(val)
        return _run_on_main_thread(self.session, lambda: compute_displacement(self.session, prep, returns))

    # the membrane view and the GPCRdb models are put together by the agent (core/agent.py): the lookups below
    # run on its thread, the scene is read in short hops, and every command goes through execute_commands
    def membrane_target(self, model: str, pdb: Optional[str] = None) -> Dict[str, Any]:
        from .analysis import membrane_target
        return _run_on_main_thread(self.session, lambda: membrane_target(self.session, model, pdb))

    def opm_candidates(self, accession: str) -> Dict[str, Any]:
        """PDB entries of a receptor to try on OPM, from GPCRdb (network only)."""
        from .core import gpcrdb
        entry = gpcrdb.entry_for_accession(accession)
        return {"entry": entry, "pdb": gpcrdb.opm_order(gpcrdb.structures(entry).get("structures") or [])}

    def opm_fetch(self, pdb_id: str) -> str:
        """OPM's oriented coordinates for a PDB entry, downloaded into the cache (network only)."""
        from . import analysis
        return analysis.fetch_to_cache("https://opm-assets.storage.googleapis.com/pdb/%s.pdb" % pdb_id.lower())

    def membrane_frame(self, ref: str) -> Dict[str, Any]:
        from .analysis import membrane_frame
        return _run_on_main_thread(self.session, lambda: membrane_frame(self.session, ref))

    def membrane_geometry(self, model: str) -> Dict[str, Any]:
        from .analysis import membrane_geometry
        return _run_on_main_thread(self.session, lambda: membrane_geometry(self.session, model))

    def membrane_from_topology(self, model: str, accession: str, slabs: bool, why: str, feats: Dict[str, Any]) -> Dict[str, Any]:
        from .analysis import membrane_from_topology
        return _run_on_main_thread(self.session, lambda: membrane_from_topology(self.session, model, accession, slabs, why, feats))

    def view_axis(self, model: str = "", axis: str = "short") -> Dict[str, Any]:
        from .analysis import view_axis
        return _run_on_main_thread(self.session, lambda: view_axis(self.session, model or "", axis or "short"))

    def gpcr_lookup(self, protein: str, open_states: Optional[List[str]] = None) -> Dict[str, Any]:
        """GPCRdb's structure list and multistate models for a receptor (network only)."""
        from .core import gpcrdb
        return gpcrdb.lookup(protein, open_states, os.path.join(pellaeon_dir("cache"), "gpcrdb"))

    def sequence_identity(self, spec: str = "", chain: Optional[str] = None) -> Dict[str, Any]:
        from .analysis import sequence_identity
        return _run_on_main_thread(self.session, lambda: sequence_identity(self.session, spec, chain))

    def snow(self, amount: str = "normal", stop: bool = False) -> Dict[str, Any]:
        from .snow import snow
        return _run_on_main_thread(self.session, lambda: snow(self.session, amount, stop))

    def snowing(self) -> bool:
        try:
            return any(type(m).__name__ == "SnowModel" for m in self.session.models.list())
        except Exception:  # noqa: BLE001
            return False

    def close_windows(self, which: str = "sequence") -> Dict[str, Any]:
        from .analysis import close_windows
        return _run_on_main_thread(self.session, lambda: close_windows(
            self.session, which, getattr(self.session, "_pellaeon_opened_tools", [])))

    def checkpoint_request(self, request_text: str) -> Dict[str, Any]:
        """Record a restore point before this request changes anything (see undo_last_request). The result says
        whether a session file was saved (`cxs_path`) or why not (`save_error`, `cap_reason`)."""
        from .analysis import checkpoint_request as _checkpoint
        cache_dir = os.path.join(pellaeon_dir("cache"), "checkpoints")
        return _run_on_main_thread(self.session, lambda: _checkpoint(self.session, request_text, cache_dir))

    def finish_request(self) -> None:
        """The request has ended: keep what it changed for undo_last_request."""
        from .analysis import finish_request as _finish
        _run_on_main_thread(self.session, lambda: _finish(self.session))

    def pending_undo(self, direct: bool = False) -> Dict[str, Any]:
        from .analysis import pending_undo
        return _run_on_main_thread(self.session, lambda: pending_undo(self.session, direct))

    def undo_last_request(self, direct: bool = False) -> Dict[str, Any]:
        from .analysis import undo_last_request
        return _run_on_main_thread(self.session, lambda: undo_last_request(self.session, direct))

    def key_palette_stops(self, colors: List[str]) -> Dict[str, Any]:
        from .analysis import key_palette_stops
        return _run_on_main_thread(self.session, lambda: key_palette_stops(self.session, colors))

    def label_layout(self) -> Dict[str, Any]:
        from .analysis import label_layout
        return _run_on_main_thread(self.session, lambda: label_layout(self.session))

    def distance_fallback(self, args: str) -> Dict[str, Any]:
        from .analysis import distance_fallback
        return _run_on_main_thread(self.session, lambda: distance_fallback(self.session, args))

    def named_views(self) -> List[str]:
        """Names of views saved with `view name` in this session (read-only)."""
        def work():
            try:
                from chimerax.std_commands.view import _named_views
                return sorted(_named_views(self.session).views.keys())
            except Exception:  # noqa: BLE001
                return []
        return _run_on_main_thread(self.session, work)

    def check_command(self, text: str) -> "Tuple[bool, str]":
        """(True, command) when ChimeraX's parser accepts it, (True, repaired) when the one-edit repair does,
        else (False, error). Nothing runs."""
        def work():
            if strict_parse(self.session, text):
                return True, text
            from .core.agent import switched_off
            fixed = None if switched_off("repair") else repair_command(self.session, text)
            return (True, fixed[0]) if fixed else (False, parse_error(self.session, text) or "not a complete command")
        return _run_on_main_thread(self.session, work)

    def same_residues(self, model_ids: List[str]) -> Optional[bool]:
        """Whether every listed atomic model has the same residues (chain, number, name), as `morph ... same true`
        assumes; None when a model is missing."""
        def work():
            from chimerax.atomic import AtomicStructure
            by_id = {m.id_string: m for m in self.session.models.list() if isinstance(m, AtomicStructure)}
            sigs = []
            for mid in model_ids:
                m = by_id.get(str(mid).lstrip("#"))
                if m is None:
                    return None
                sigs.append([(r.chain_id, r.number, r.insertion_code, r.name) for r in m.residues])
            return all(s == sigs[0] for s in sigs[1:])
        return _run_on_main_thread(self.session, work)

    def spec_atoms(self, text: str) -> Dict[str, Any]:
        from .analysis import spec_atoms
        return _run_on_main_thread(self.session, lambda: spec_atoms(self.session, text))

    def visible_snapshot(self) -> Dict[str, Any]:
        from .analysis import visible_snapshot
        return _run_on_main_thread(self.session, lambda: visible_snapshot(self.session))

    def key_text_metrics(self, labels: List[str], font_size: int, font: str = "Arial", bold: bool = False,
                         italic: bool = False, command: str = "") -> Dict[str, Any]:
        """Key label sizes (analysis.key_text_metrics); {} for a `command` ChimeraX would refuse."""
        from .analysis import key_text_metrics

        def measure():
            if command and parse_error(self.session, command):
                return {}
            return key_text_metrics(self.session, labels, font_size, font, bold, italic)
        return _run_on_main_thread(self.session, measure)

    def key_status(self) -> Dict[str, Any]:
        from .analysis import key_status
        return _run_on_main_thread(self.session, lambda: key_status(self.session))

    def selection_snapshot(self) -> Dict[str, Any]:
        from .analysis import selection_snapshot
        return _run_on_main_thread(self.session, lambda: selection_snapshot(self.session))

    def selection_restore(self, snap: Dict[str, Any]) -> int:
        from .analysis import selection_restore
        return _run_on_main_thread(self.session, lambda: selection_restore(self.session, snap))

    def selection_count(self) -> int:
        from .analysis import selection_count
        return _run_on_main_thread(self.session, lambda: selection_count(self.session))

    def has_surface(self, spec: str) -> Optional[bool]:
        from .analysis import has_surface
        return _run_on_main_thread(self.session, lambda: has_surface(self.session, spec))

    def surface_models_for(self, spec: str) -> List[str]:
        from .analysis import surface_models_for
        return _run_on_main_thread(self.session, lambda: surface_models_for(self.session, spec))

    def spec_residue_keys(self, spec: str):
        from .analysis import spec_residue_keys
        return _run_on_main_thread(self.session, lambda: spec_residue_keys(self.session, spec))

    def same_targets(self, specs: List[str], spec: str) -> Optional[bool]:
        from .analysis import same_targets
        return _run_on_main_thread(self.session, lambda: same_targets(self.session, specs, spec))

    def residues_named(self, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        from .analysis import residues_named
        return _run_on_main_thread(self.session, lambda: residues_named(self.session, items))

    def residue_provenance(self, res_spec: str, journal, with_environment: bool = False) -> Dict[str, Any]:
        from .analysis import residue_provenance
        return _run_on_main_thread(self.session, lambda: residue_provenance(self.session, res_spec, journal, with_environment))

    def figure_info(self) -> Dict[str, Any]:
        from .analysis import figure_info
        return _run_on_main_thread(self.session, lambda: figure_info(self.session))

    def residue_colors(self) -> List[List[Any]]:
        from .analysis import residue_colors
        return _run_on_main_thread(self.session, lambda: residue_colors(self.session))

    def find_sequence(self, seq: str) -> List[str]:
        from .analysis import find_sequence
        return _run_on_main_thread(self.session, lambda: find_sequence(self.session, seq))

    def chain_sequence(self, spec: str) -> Dict[str, Any]:
        from .analysis import chain_sequence
        return _run_on_main_thread(self.session, lambda: chain_sequence(self.session, spec))

    def residue_groups(self, group: str, spec: str = "", min_length: Any = None, max_length: Any = None,
                       ordinal: Any = None, count: Any = None) -> Dict[str, Any]:
        from .analysis import residue_groups
        return _run_on_main_thread(self.session, lambda: residue_groups(self.session, group, spec, min_length, max_length,
                                                                        ordinal, count))

    def spec_numbers(self, spec: str, attribute: str = "", to: str = "") -> Dict[str, Any]:
        from .analysis import spec_numbers
        return _run_on_main_thread(self.session, lambda: spec_numbers(self.session, spec, attribute, to))

    def count_residues(self, spec: str) -> int:
        from .analysis import count_residues
        return _run_on_main_thread(self.session, lambda: count_residues(self.session, spec))

    def list_residues(self, model: str) -> Dict[str, Any]:
        from .analysis import list_residues
        return _run_on_main_thread(self.session, lambda: list_residues(self.session, model))

    def set_residue_attr(self, model: str, attr: str, values: Dict[str, Any]) -> Dict[str, Any]:
        from .analysis import set_residue_attr
        return _run_on_main_thread(self.session, lambda: set_residue_attr(self.session, model, attr, values))

    def mutation_effect(self, model: str = "#1", variant: str = "", residue: str = "", to: str = "", chain: str = "") -> Dict[str, Any]:
        from .mutation import mutation_effect_spec
        return _run_on_main_thread(self.session, lambda: mutation_effect_spec(self.session, model, variant, residue, to, chain))

    def map_positions(self, model: str, accession: str, positions: List[int], chain: Optional[str] = None,
                      sequence: Optional[str] = None) -> Dict[str, Any]:
        from .analysis import map_positions
        return _run_on_main_thread(self.session, lambda: map_positions(self.session, model, accession, positions, chain, sequence))

    def chain_uniprot(self, model: str) -> Dict[str, Any]:
        from .analysis import chain_uniprot
        return _run_on_main_thread(self.session, lambda: chain_uniprot(self.session, model))

    def run_python(self, code: str) -> Dict[str, Any]:
        def f():
            import contextlib
            from chimerax.core.commands import run
            buf = io.StringIO()
            ns = {"session": self.session, "run": run}
            try:
                from .analysis import before_batch
                before_batch(self.session, [], reason="can change anything")
            except Exception:  # noqa: BLE001
                pass
            try:
                with contextlib.redirect_stdout(buf):
                    exec(compile(code, "<pellaeon>", "exec"), ns)
                try:   # run_python can do anything: the undo fast path (close what was opened) no longer applies
                    from .analysis import mark_checkpoint_dirty
                    mark_checkpoint_dirty(self.session)
                except Exception:  # noqa: BLE001
                    pass
                return {"ok": True, "stdout": buf.getvalue()[-4000:]}
            except Exception as e:  # noqa: BLE001
                return {"ok": False, "stdout": buf.getvalue()[-2000:], "error": "%s: %s" % (e.__class__.__name__, e),
                        "traceback": traceback.format_exc()[-1500:]}
        return _run_on_main_thread(self.session, f)

    def look_at_view(self) -> Dict[str, Any]:
        def f():
            try:
                img = self.session.main_view.image(width=800, height=600, supersample=1)
                bio = io.BytesIO()
                img.save(bio, format="PNG")
                return {"text": "Screenshot of the current view attached.",
                        "png_b64": base64.b64encode(bio.getvalue()).decode("ascii")}
            except Exception as e:  # noqa: BLE001
                return {"text": "Could not capture the view: %s" % e}
        return _run_on_main_thread(self.session, f)

    # ---------------------------------------------------------- state
    def get_state(self) -> Dict[str, Any]:
        return _run_on_main_thread(self.session, self._get_state_main)

    def _get_state_main(self) -> Dict[str, Any]:
        session = self.session
        state: Dict[str, Any] = {"models": [], "selection": {}, "background": None}
        try:
            from chimerax.atomic import AtomicStructure, selected_atoms, selected_residues
        except Exception:
            AtomicStructure = None  # type: ignore
            selected_atoms = selected_residues = None  # type: ignore
        try:
            for m in session.models.list():
                if m.parent is not None and getattr(m.parent, "id", None) is not None and m.parent.id != ():
                    # skip deep submodels except atomic structures
                    if AtomicStructure is None or not isinstance(m, AtomicStructure):
                        continue
                entry: Dict[str, Any] = {"id": "#" + m.id_string, "name": m.name, "type": m.__class__.__name__,
                                         "display": bool(getattr(m, "display", True))}
                if AtomicStructure is not None and not isinstance(m, AtomicStructure):
                    entry["note"] = "not a structure: a key, label or surface model; do not compare or annotate it"
                if AtomicStructure is not None and isinstance(m, AtomicStructure):
                    try:   # polymer residues; the raw count includes waters, ions and ligands and misleads
                        entry["num_residues"] = int(sum(len(c.existing_residues) for c in m.chains))
                        entry["num_residues_all"] = int(m.num_residues)
                    except Exception:  # noqa: BLE001
                        entry["num_residues"] = int(m.num_residues)
                    if "alphafold" in (m.name or "").lower():
                        entry["note"] = "AlphaFold model, colored by pLDDT confidence when opened: dark blue very high, light blue confident, yellow low, orange very low"
                    entry["num_atoms"] = int(m.num_atoms)
                    try:   # a morph or trajectory: a weak model played `coordset #3` when the morph was #4 and gave up
                        if int(m.num_coordsets) > 1:
                            entry["frames"] = int(m.num_coordsets)
                            entry["play"] = "coordset #%s 1,%d" % (m.id_string, int(m.num_coordsets))
                    except Exception:  # noqa: BLE001
                        pass
                    meta = _entry_metadata(m)
                    if meta:
                        entry["entry"] = meta
                    try:   # the residue names of ligands and ions: models guessed "STI" for 1stp's biotin (BTN)
                        a = m.atoms
                        cats = a.structure_categories
                        het = {}
                        for kind in ("ligand", "ions"):
                            names = sorted(set(a.filter(cats == kind).unique_residues.names))
                            if names:
                                het[kind] = names[:12]
                        if het:
                            entry["hets"] = het
                            names = _het_names(m, set(het.get("ligand", [])))
                            if names:
                                entry["het_names"] = names
                    except Exception:  # noqa: BLE001
                        pass
                    try:   # a displayed model that shows nothing: the model cannot see that "everything went blank"
                        def surface_shown(ch):
                            if not getattr(ch, "display", False) or ch.__class__.__name__ != "MolecularSurface":
                                return False
                            mask = getattr(ch, "triangle_mask", None)   # `hide surfaces` empties the mask, display stays True
                            return mask is None or bool(mask.any())
                        if m.display and not m.atoms.displays.any() and not m.residues.ribbon_displays.any() and not any(
                                surface_shown(ch) for ch in m.child_models()):
                            entry["shown"] = "nothing: all atoms, cartoon and surface are hidden"
                    except Exception:  # noqa: BLE001
                        pass
                    chains = []
                    entry_names = _chain_entry_names(m)
                    for c in m.chains:
                        try:
                            res = c.existing_residues
                            nums = res.numbers
                            rng = "%d-%d" % (int(nums.min()), int(nums.max())) if len(nums) else ""
                        except Exception:
                            rng = ""
                        try:   # residues of the chain's sequence with no coordinates ("how many are missing" was answered "cannot tell")
                            missing = int(c.num_residues) - int(c.num_existing_residues)
                        except Exception:  # noqa: BLE001
                            missing = 0
                        chains.append({"id": c.chain_id, "range": rng, "missing": max(0, missing),
                                       "residues": int(sum(1 for r in res if r.polymer_type != 0)),
                                       "description": (c.description or "")[:40] if getattr(c, "description", None) else ""})
                        # not shown in the state text; read by core.chainnames (request words -> chains)
                        if len(getattr(c, "description", None) or "") > 40:
                            chains[-1]["description_full"] = c.description
                        if entry_names.get(c.chain_id):
                            chains[-1]["entry_names"] = entry_names[c.chain_id]
                        chains[-1]["polymer"] = int(getattr(c, "polymer_type", 0) or 0)   # 1 protein, 2 nucleic
                    entry["chains"] = chains[:26]
                    if len(chains) > 26:
                        entry["all_chains"] = chains   # not shown in the state text; core.chainnames reads every chain
                    entry["n_chains"] = len(chains)
                    try:
                        ligs = m.atoms.filter(m.atoms.structure_categories == "ligand")
                        if len(ligs):
                            entry["ligands"] = sorted(set(r.name for r in ligs.residues))[:10]
                    except Exception:
                        pass
                if m.__class__.__name__ == "Volume":
                    try:   # plane indices and "the level now shown": the model needs the grid size and contour levels
                        entry.pop("note", None)
                        entry["grid"] = "x".join(str(int(n)) for n in m.data.size)
                        entry["levels"] = [round(float(sf.level), 4) for sf in m.surfaces][:4]
                        entry["style"] = "image" if getattr(m, "image_shown", False) else "surface"
                    except Exception:  # noqa: BLE001
                        pass
                state["models"].append(entry)
        except Exception as e:  # noqa: BLE001
            state["error"] = "could not list models: %s" % e
        try:
            if selected_atoms is not None:
                atoms = selected_atoms(session)
                res = selected_residues(session)
                sel: Dict[str, Any] = {"num_atoms": len(atoms), "num_residues": len(res)}
                if len(res):
                    sel["spec"] = _residues_spec(res)
                if 0 < len(res) <= 6 and os.environ.get("PELLAEON_AWARENESS", "on") != "off":
                    # "what is this?" after a click: the residue names, not only a spec
                    try:
                        from .awareness import describe_selection
                        sel["names"] = describe_selection(session).get("text", "")
                    except Exception:  # noqa: BLE001
                        pass
                state["selection"] = sel
        except Exception:
            pass
        try:
            rgba = session.main_view.background_color
            state["background"] = "rgb(%d,%d,%d)" % tuple(int(255 * c) for c in rgba[:3])
        except Exception:
            pass
        try:
            # named views ("view name pocket" / "view pocket"): the model can only go back to a
            # bookmark it knows exists
            from chimerax.std_commands.view import _named_views
            names = sorted(_named_views(session).keys())
            if names:
                state["views"] = names[:20]
        except Exception:
            pass
        if self.last_error:
            state["last_error"] = self.last_error
        return state


def _het_names(m, codes) -> Dict[str, str]:
    """Common names of the ligand codes (CAU -> (S)-Carazolol): users name the drug, the state lists the code.
    From the mmCIF chem_comp table: the first synonym, else the name when it is short."""
    out: Dict[str, str] = {}
    if not codes:
        return out
    try:
        from chimerax.mmcif import get_mmcif_tables_from_metadata
        table = get_mmcif_tables_from_metadata(m, ["chem_comp"])[0]
        if table is None:
            return out
        try:
            rows = table.fields(["id", "name", "pdbx_synonyms"], allow_missing_fields=True)
        except Exception:  # noqa: BLE001
            rows = [(i, n, "") for i, n in table.fields(["id", "name"])]
        for cid, name, syn in rows:
            if cid not in codes:
                continue
            syn = (syn or "").strip()
            pick = syn.split(";")[0].strip() if syn and syn != "?" else ""
            if not pick and name and len(name) <= 32:
                pick = name.strip()
            if pick and pick.upper() != cid.upper():
                out[cid] = pick[:40]
    except Exception:  # noqa: BLE001
        pass
    return out


def _residues_spec(residues, max_len: int = 200) -> str:
    """Compact spec like '#1/A:10-15,42' for a residue collection."""
    by_model: Dict[str, Dict[str, List[int]]] = {}
    for r in residues:
        mid = "#" + r.structure.id_string
        by_model.setdefault(mid, {}).setdefault(r.chain_id, []).append(int(r.number))
    parts = []
    for mid, chains in by_model.items():
        for cid, nums in chains.items():
            nums = sorted(set(nums))
            ranges = []
            start = prev = nums[0]
            for n in nums[1:]:
                if n == prev + 1:
                    prev = n
                    continue
                ranges.append("%d-%d" % (start, prev) if start != prev else str(start))
                start = prev = n
            ranges.append("%d-%d" % (start, prev) if start != prev else str(start))
            parts.append("%s/%s:%s" % (mid, cid, ",".join(ranges)))
    spec = " ".join(parts)
    return spec if len(spec) <= max_len else spec[:max_len] + "…"


# --------------------------------------------------------------------------------------
# Contact comparison (append-only). Attached to ChimeraXExecutor here instead of being
# written inside the class body so that this file only ever grows at the end.
# --------------------------------------------------------------------------------------

def _matchmaker_returns(executor) -> List[Dict[str, Any]]:
    """The dicts the last matchmaker command returned (its residue correspondence lives there)."""
    returns: List[Dict[str, Any]] = []

    def flatten(v):
        if isinstance(v, dict):
            returns.append(v)
        elif isinstance(v, (list, tuple)):
            for x in v:
                flatten(x)
    for cmd, val in getattr(executor, "last_returns", {}).items():
        if cmd.startswith(("matchmaker", "mm ")):
            flatten(val)
    return returns


def _residue_pairing(self, prep: Dict[str, Any]) -> Dict[str, Any]:
    from .analysis import residue_pairing
    returns = _matchmaker_returns(self)
    return _run_on_main_thread(self.session, lambda: residue_pairing(self.session, prep, returns))


def _residue_contacts(self, model_spec: str, cutoff: float = 4.0,
                      restrict: Optional[str] = None) -> Dict[str, Any]:
    from .analysis import residue_contacts
    return _run_on_main_thread(self.session, lambda: residue_contacts(self.session, model_spec, cutoff, restrict))


ChimeraXExecutor.residue_pairing = _residue_pairing
ChimeraXExecutor.residue_contacts = _residue_contacts
