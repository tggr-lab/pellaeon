"""Tool definitions exposed to the model, and the Executor protocol.

The agent never touches ChimeraX directly: it calls an ``Executor``. Inside
ChimeraX the executor is ``bridge.ChimeraXExecutor`` (runs on the main
thread); in tests it is a fake.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol

from .schema import ToolSpec


class Executor(Protocol):
    def run_commands(self, commands: List[str]) -> List[Dict[str, Any]]: ...
    def get_state(self) -> Dict[str, Any]: ...
    def command_usage(self, name: str) -> str: ...
    def search_docs(self, query: str, k: int = 5) -> List[Dict[str, Any]]: ...
    def resolve_protein(self, query: str, organism: str = "human") -> Dict[str, Any]: ...
    def protein_features(self, accession: str, kinds: Optional[List[str]] = None) -> Dict[str, Any]: ...
    def run_python(self, code: str) -> Dict[str, Any]: ...
    # read-only helpers used by the agent's compare/annotate orchestration (mutations go through execute_commands)
    def prepare_compare(self, reference: str, other: str, chain: Optional[str] = None) -> Dict[str, Any]: ...
    def compute_displacement(self, prep: Dict[str, Any]) -> Dict[str, Any]: ...
    def map_positions(self, model: str, accession: str, positions: List[int], chain: Optional[str] = None,
                      sequence: Optional[str] = None) -> Dict[str, Any]: ...
    def chain_uniprot(self, model: str) -> Dict[str, Any]: ...
    def residue_pairing(self, prep: Dict[str, Any]) -> Dict[str, Any]: ...
    def residue_contacts(self, model_spec: str, cutoff: float = 4.0, restrict: Optional[str] = None) -> Dict[str, Any]: ...
    def look_at_view(self) -> Dict[str, Any]: ...


RUN_COMMANDS = ToolSpec(
    "run_commands",
    "Run one or more ChimeraX commands in order. Put several related commands in ONE call. "
    "Execution stops at the first failing command; you get each command's log output, "
    "warnings and the exact error text.",
    {
        "type": "object",
        "properties": {
            "commands": {
                "type": "array",
                "items": {"type": "string"},
                # Deliberately not a runnable request: with a real accession here, small models
                # opened alphafold:P07550 on turns that had nothing to do with it.
                "description": "ChimeraX commands, one per item, each a command name followed by its arguments",
            }
        },
        "required": ["commands"],
    },
)

GET_STATE = ToolSpec(
    "get_state",
    "Describe what is currently open in ChimeraX: model ids and names, chains with residue "
    "counts, the current selection, background color. Call it after opening structures or when "
    "the user refers to 'it', 'this', 'the selected', 'the other one'.",
    {"type": "object", "properties": {}},
)

COMMAND_USAGE = ToolSpec(
    "command_usage",
    "Get the exact syntax (usage line and options) of a ChimeraX command from the running "
    "ChimeraX. Use it when a command fails with a syntax/keyword error or you are unsure of an option.",
    {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "Command name, e.g. 'color', 'cartoon style', 'distance'"}},
        "required": ["name"],
    },
)

SEARCH_DOCS = ToolSpec(
    "search_docs",
    "Search the ChimeraX user documentation (commands, atom specifiers, color names) for a topic. "
    "Returns the most relevant passages. Use it for unfamiliar tasks or options.",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What you want to know, e.g. 'measure distance between two residues'"},
            "k": {"type": "integer", "description": "Number of passages (default 5)", "default": 5},
        },
        "required": ["query"],
    },
)

RESOLVE_PROTEIN = ToolSpec(
    "resolve_protein",
    "Look up a protein by gene symbol or name in UniProt and return its accession (needed for "
    "'open alphafold:ACCESSION'), gene, full name, organism and length. NEVER guess accessions; "
    "always call this first when the user names a gene or protein. If the result carries an \"ambiguous\" list, the name matched several proteins: ask the user which one with ask_user before opening anything.",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Gene symbol or protein name, e.g. 'ADRB2', 'ADRB2', 'human insulin receptor'"},
            "organism": {"type": "string", "description": "Organism name or NCBI taxon id; default 'human'", "default": "human"},
        },
        "required": ["query"],
    },
)

PROTEIN_FEATURES = ToolSpec(
    "protein_features",
    "Fetch UniProt sequence annotations for an accession as residue ranges: domains, "
    "transmembrane/topological regions, binding sites, disulfides, glycosylation, variants. "
    "Use these ranges to color or select regions (e.g. 'color the transmembrane helices').",
    {
        "type": "object",
        "properties": {
            "accession": {"type": "string", "description": "UniProt accession, e.g. P07550"},
            "kinds": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional filter, e.g. [\"Transmembrane\", \"Domain\", \"Binding site\"]",
            },
        },
        "required": ["accession"],
    },
)

ASK_USER = ToolSpec(
    "ask_user",
    "Ask the user a short clarifying question when the request is genuinely ambiguous "
    "(e.g. which of two open models). Offer options when possible. This ends your turn.",
    {
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "options": {"type": "array", "items": {"type": "string"}, "description": "Optional short choices"},
        },
        "required": ["question"],
    },
)

RUN_PYTHON = ToolSpec(
    "run_python",
    "Run Python code inside ChimeraX with the variable `session` available (and `run(session, cmd)`). "
    "Only for things commands cannot do (custom calculations, loops over residues). "
    "The user must approve it. Print what you want returned.",
    {
        "type": "object",
        "properties": {"code": {"type": "string"}},
        "required": ["code"],
    },
)

LOOK_AT_VIEW = ToolSpec(
    "look_at_view",
    "Take a screenshot of the current 3D view and look at it. Use it to review a figure like a colleague would: is the "
    "subject framed and large enough, is anything clipped, do labels overlap or hide the structure, are the colors "
    "distinguishable, is the background right? Then FIX what you saw with commands (view, zoom, turn, label, hide, color) "
    "and look again to confirm. Also use it whenever the user asks how it looks or to review/check/adjust the view.",
    {"type": "object", "properties": {}},
)

COMPARE = ToolSpec(
    "compare_structures",
    "Superpose one model onto another (matchmaker), compute per-residue CA displacement, color the moved model by "
    "displacement (gray unchanged -> red 6 A) and return RMSD, mean/max displacement, the most shifted residues and "
    "contiguous moving regions. Use for 'what changed between these two structures'.",
    {"type": "object", "properties": {
        "reference": {"type": "string", "description": "reference model spec, e.g. '#1'"},
        "other": {"type": "string", "description": "model to superpose and color, e.g. '#2'"},
        "chain": {"type": "string", "description": "optional chain id to restrict the comparison, e.g. 'A'"}},
     "required": ["reference", "other"]},
)

ANNOTATE = ToolSpec(
    "annotate",
    "Overlay UniProt annotations on a model: color the residues and label them. kind: 'variant' (natural variants), "
    "'disease' (variants linked to a disease), 'domain', 'transmembrane', 'topology', 'binding', 'active', 'site', "
    "'glycosylation', 'disulfide', 'modified', 'ptm', 'region', 'motif', and 'clinvar' (ClinVar missense variants colored by "
    "clinical significance: red pathogenic, yellow uncertain, blue benign; accepts a gene symbol). Known, pathogenic or disease "
    "mutations of a human protein = 'clinvar'. This shows REPORTED variants; AlphaMissense (fetch_annotation) is a prediction and "
    "is a different request. Needs the UniProt accession (resolve_protein). "
    "Numbering matches AlphaFold models; PDB entries may be offset.",
    {"type": "object", "properties": {
        "model": {"type": "string", "description": "model spec, e.g. '#1'"},
        "accession": {"type": "string"},
        "kind": {"type": "string"},
        "color": {"type": "string", "description": "color name, default orange"},
        "label": {"type": "boolean", "description": "add labels (default true)"}},
     "required": ["model", "accession", "kind"]},
)

TABLE_OVERLAY = ToolSpec(
    "table_overlay",
    "Color a structure by a column of a table the user loaded (see 'Loaded tables' in the state). Numeric columns get a "
    "color ramp, text columns one color per category; residues missing from the table stay gray. Reports how many table "
    "positions were placed, which were not found, and reference-residue mismatches. Never invent values: if no table is "
    "loaded, say the user can load one with the Import table button.",
    {"type": "object", "properties": {
        "dataset": {"type": "string", "description": "table name as listed in the state (optional when only one is loaded)"},
        "column": {"type": "string", "description": "column to color by (optional: the first numeric column)"},
        "model": {"type": "string", "description": "model spec, default '#1'"},
        "chain": {"type": "string", "description": "restrict to one chain id (optional; otherwise the table's chain column or every chain)"},
        "palette": {"type": "string", "description": "blue-white-red (default), white-red, blue-white, viridis, rainbow, gray-orange-red, green-white-magenta"},
        "accession": {"type": "string", "description": "UniProt accession if the table uses UniProt numbering instead of the structure's residue numbers"},
        "label": {"type": "boolean", "description": "also label the placed residues (default false)"}},
     "required": []},
)

TIDY_LABELS = ToolSpec(
    "tidy_labels",
    "Make the current 3D labels readable: compute where every label lands on screen, nudge overlapping ones to a free spot "
    "nearby, remove the ones that cannot fit, and restyle them (fixed size, on top, white background). Call it when the user "
    "says labels overlap, are unreadable, too small, too many, or asks to tidy/clean them up. Returns counts and what was removed.",
    {"type": "object", "properties": {"keep": {"type": "string", "description": "optional atom spec of labels that must stay even if crowded, e.g. the selection"}},
     "required": []},
)

EXPLAIN_RESIDUE = ToolSpec(
    "explain_residue",
    "Why does a residue look the way it does, and what surrounds it? Returns its current ribbon/atom colors, labels, Pellaeon "
    "attributes (table values, displacement) and the recorded commands that colored, styled or labeled it, newest first, with "
    "their origin, plus its measured surroundings: secondary structure, burial, neighbouring residues, hydrogen bonds, salt "
    "bridges, nearest ligand, other chains it touches. Use it for 'why is this red?', 'what colored residue 87?', 'is it buried?', "
    "'what does this residue interact with?'. Answer from what it returns; never guess.",
    {"type": "object", "properties": {"residue": {"type": "string", "description": "residue spec, e.g. '#1/A:87' (use the selection spec from the state for 'this')"}},
     "required": ["residue"]},
)

SAVE_FIGURE = ToolSpec(
    "save_figure",
    "Save the current view as a figure BUNDLE, not just a picture: a folder with the image, a ChimeraX session, the "
    "replayable command script, a per-residue color table, the sources of every model and a report with the legend, Methods "
    "and sources, written only from what actually ran. Use it whenever the user wants to save/export a figure or picture. "
    "The image save asks for the user's OK. Optional close-up: a second image of an atom spec.",
    {"type": "object", "properties": {
        "name": {"type": "string", "description": "figure name (folder and file prefix), e.g. 'hemoglobin_pocket'"},
        "width": {"type": "integer", "description": "pixels, default 2400"},
        "height": {"type": "integer", "description": "pixels, default 1800"},
        "closeup": {"type": "string", "description": "optional atom spec to also render zoomed in, e.g. '#1/A:87 :<6'"},
        "transparent": {"type": "boolean", "description": "transparent background (default false)"}},
     "required": []},
)

COMPARE_CONTACTS = ToolSpec(
    "compare_contacts",
    "Compare the INTERACTIONS of two conformations: superpose them, collect every residue-residue contact in each "
    "(salt bridges, hydrogen-bond-capable pairs, van der Waals contacts) and report which contacts are lost, gained "
    "and kept, matched through the alignment rather than by residue number. Draws lost contacts as red dashes on the "
    "reference and gained ones as green dashes on the other model. Use it for 'which contacts are lost when it opens', "
    "'what does the ligand touch in the closed form but not the open one', 'which salt bridges break'. Use "
    "compare_structures instead when the question is how far things MOVED. Call it ONCE per request and report that "
    "result; do not repeat it at other cutoffs.",
    {"type": "object", "properties": {
        "reference": {"type": "string", "description": "reference model spec, e.g. '#1' (the form whose contacts can be 'lost')"},
        "other": {"type": "string", "description": "model to compare against it, e.g. '#2'"},
        "chain": {"type": "string", "description": "optional chain id to restrict the comparison, e.g. 'A'"},
        "restrict": {"type": "string", "description": "optional atom spec limiting one side of every contact, e.g. a ligand ':AP5' or '/A:87'; use it for 'what does the ligand/this residue touch'"},
        "cutoff": {"type": "number", "description": "heavy-atom distance in A that counts as a contact (default 4.0)"}},
     "required": ["reference", "other"]},
)

FETCH_ANNOTATION = ToolSpec(
    "fetch_annotation",
    "Fetch a published per-residue annotation from a database and color the structure by it. "
    "source='alphamissense': AlphaMissense predicted pathogenicity for a HUMAN protein, per position the mean over "
    "the 19 substitutions (0 benign, 1 pathogenic; classes at the published cutoffs 0.34 / 0.564); needs a UniProt "
    "accession and works on any model of that protein, AlphaFold included. source='conservation': ConSurf-DB "
    "evolutionary conservation grades 1 (variable) to 9 (conserved); indexed by PDB entry and chain ONLY, so give a "
    "4-character PDB ID, not an accession; there is none for an AlphaFold model without a PDB entry. Reports how many "
    "residues were colored and the value range. Never invent these numbers: if the source has no data, say so.",
    {"type": "object", "properties": {
        "source": {"type": "string", "enum": ["alphamissense", "conservation"], "description": "which database"},
        "protein": {"type": "string", "description": "UniProt accession for alphamissense (P07550); 4-character PDB ID for conservation (1UBQ)"},
        "model": {"type": "string", "description": "model spec to color, default '#1'"},
        "chain": {"type": "string", "description": "chain id; conservation needs it when the entry has several chains"}},
     "required": ["source", "protein"]},
)

MAP_NUMBERING = ToolSpec(
    "map_numbering",
    "Translate UniProt (sequence) positions into this structure's residue numbers, or say which are missing. "
    "Use it for 'where is UniProt residue 87 in this structure', 'which residue is the S1 pocket Asp', or "
    "before coloring positions taken from a paper, a database or the user's notes: structure numbering often "
    "differs from UniProt numbering (missing initiator Met, expression tags, construct boundaries).",
    {"type": "object", "properties": {
        "model": {"type": "string", "description": "model spec, e.g. '#1'"},
        "protein": {"type": "string", "description": "UniProt accession (P07550) or gene/protein name; the chain's own UniProt entry when omitted"},
        "positions": {"type": "array", "items": {"type": "integer"}, "description": "UniProt positions to map"}},
     "required": ["model", "positions"]},
)

APPLY_FIGURE_STYLE = ToolSpec(
    "apply_figure_style",
    "Re-use the look of a saved figure bundle on what is open now: replays that bundle's styling commands "
    "(colors, cartoon/surface style, lighting, background, silhouettes) but not its open/close/save steps. "
    "Use it for 'make this look like my pocket figure' or 'use the lab style'. The user names the figure "
    "(folder name in the figures directory) or gives a path.",
    {"type": "object", "properties": {
        "figure": {"type": "string", "description": "figure name (folder under the figures directory) or a folder/.cxc path"},
        "model": {"type": "string", "description": "apply to this model instead of the one the bundle names (optional)"}},
     "required": ["figure"]},
)

SEQUENCE_IDENTITY = ToolSpec(
    "sequence_identity",
    "Percent sequence identity between the chains of several open structures, every pair, as a table. Aligns the full "
    "chain sequences (Needleman-Wunsch, BLOSUM-62) in the background: NO windows open. Use it for 'sequence identity', "
    "'how similar are the sequences', 'percent identity between these'. Do not use `sequence align` / `sequence chain` "
    "for this: they open one viewer window per alignment.",
    {"type": "object", "properties": {
        "models": {"type": "string", "description": "which structures or chains: '#1-4', '#1,3', '#1/A #2/B', or '' for every open structure"},
        "chain": {"type": "string", "description": "chain id to use in every model (optional; default: the longest protein chain of each)"}},
     "required": []},
)

CLOSE_WINDOWS = ToolSpec(
    "close_windows",
    "Close tool windows ChimeraX has no command for closing: which='sequence' closes every sequence viewer and its "
    "alignment; which='opened' closes the tool windows your own commands opened in this conversation.",
    {"type": "object", "properties": {
        "which": {"type": "string", "enum": ["sequence", "opened"], "description": "default 'sequence'"}},
     "required": []},
)

MEMBRANE_VIEW = ToolSpec(
    "membrane_view",
    "Orient a membrane protein in the membrane: fetches the OPM (Orientations of Proteins in Membranes) coordinates for a "
    "PDB entry, superposes the model on them, looks from the side with the EXTRACELLULAR side up and the cytoplasm down, "
    "and draws the two membrane boundaries. Use for 'extracellular on top', 'in the membrane', 'membrane view'. The model "
    "needs a PDB id (its own, or a close homologue's via pdb).",
    {"type": "object", "properties": {
        "model": {"type": "string", "description": "model spec, e.g. '#1'"},
        "pdb": {"type": "string", "description": "PDB entry to take the orientation from when the model is not itself a PDB entry (e.g. an AlphaFold model)"},
        "slabs": {"type": "boolean", "description": "draw the two membrane planes (default true)"}},
     "required": ["model"]},
)

VIEW_AXIS = ToolSpec(
    "view_axis",
    "Look straight down a principal axis of an assembly. axis='short' (default) looks down the axis of least extent: "
    "the symmetry axis of a ring, disc, hexagonal bilayer or capsid face ('look down the sixfold axis', 'top view'); "
    "'long' looks along a rod or filament end-on; 'side' shows a rod broadside with its axis horizontal; 'upright' is the same side view with the "
    "long axis vertical ('from the side with the helices standing upright', a membrane receptor's helix bundle). Use it "
    "whenever the user asks for a view along an axis or from the side; plain `view` cannot do that.",
    {"type": "object", "properties": {
        "model": {"type": "string", "description": "model or atom spec to orient on, e.g. '#2' (default: everything shown)"},
        "axis": {"type": "string", "enum": ["short", "long", "side", "upright"], "description": "which principal axis to look along"}}},
)

GPCR_STATES = ToolSpec(
    "gpcr_states",
    "GPCRdb for a G-protein-coupled receptor: its experimental structures with activation state, ligand, method and "
    "resolution, and optionally its AlphaFold-Multistate models: open_states=['inactive','active'] opens both as new models, "
    "superposed, ready for a morph animation. Use for 'active and inactive', 'what structures exist for this receptor', "
    "'animate the state change'. protein: UniProt accession (P25116) or entry name (PAR1_HUMAN); use resolve_protein for a gene name.",
    {"type": "object", "properties": {
        "protein": {"type": "string"},
        "open_states": {"type": "array", "items": {"type": "string", "enum": ["inactive", "active"]},
                        "description": "which multistate models to open (optional; [] lists structures only)"}},
     "required": ["protein"]},
)

UNDO_LAST_REQUEST = ToolSpec(
    "undo_last_request",
    "Undo the LAST user request: restore ChimeraX to how it was immediately before that request ran. Closes the "
    "model(s) it opened when that is all it did, or restores the whole saved session when it also colored, styled, "
    "moved the view, labeled or deleted anything. ChimeraX itself has no general undo command; use this tool "
    "whenever the user says undo, revert, go back, or that a change should be taken back. Asks the user to confirm "
    "before restoring. No arguments; only the single most recent request can be undone.",
    {"type": "object", "properties": {}},
)

FIND_STRUCTURES = ToolSpec(
    "find_structures",
    "Which structures exist for a protein: PDB entries (method, resolution, residues covered, chains, bound ligands "
    "as CCD id and chemical name, partner proteins, year) plus the AlphaFold model, from 3D-Beacons. Needs the UniProt "
    "accession (resolve_protein first). Use it when the user asks which/what structures exist, for the best or "
    "highest-resolution one, or for one bound to a ligand or partner; then open the chosen entry with `open <id>`. "
    "Sorted by coverage then resolution.",
    {"type": "object", "properties": {
        "accession": {"type": "string", "description": "UniProt accession, e.g. P07550"},
        "method": {"type": "string", "description": "xray, em or nmr to keep one method (optional)"},
        "ligand": {"type": "string", "description": "keep entries whose ligands match this CCD id or chemical-name fragment (optional)"},
        "limit": {"type": "integer", "description": "entries to return (default 10)"}},
     "required": ["accession"]},
)

SNOW = ToolSpec(
    "snow",
    "Make it snow in the 3D view (or stop): small white flakes drift down around what is shown, as one extra model. "
    "The user's structures are not changed. Only when the user asks for snow.",
    {"type": "object", "properties": {
        "amount": {"type": "string", "enum": ["light", "normal", "heavy"], "description": "default 'normal'"},
        "stop": {"type": "boolean", "description": "true to stop the snow"}},
     "required": []},
)

MUTATION_EFFECT = ToolSpec(
    "mutation_effect",
    "Structural effect of a substitution (L99A, Arg175His) in an open structure: places the new side chain's likely "
    "rotamers and reports clashes, contacts and partners lost or gained, size and charge change. Checks the wild type "
    "first. place=true also makes the mutation, only when asked. Not a stability or pathogenicity prediction.",
    {"type": "object", "properties": {
        "variant": {"type": "string", "description": "e.g. 'L99A' (structure numbering)"},
        "model": {"type": "string", "description": "default '#1'"},
        "chain": {"type": "string"},
        "place": {"type": "boolean", "description": "also make the mutation (default false)"}},
     "required": ["variant"]},
)

SEARCH_PDB = ToolSpec(
    "search_pdb",
    "Find real PDB entries from a description, when the user names a kind of structure and no id: 'a human tRNA', 'an "
    "archaeal tRNA', 'a tRNA synthetase-tRNA complex', 'a nucleosome', 'a DNA quadruplex'. Searches the RCSB PDB by text, "
    "with optional filters, and returns each entry's title, method, resolution, size and its molecules with organism "
    "and chains. Never recall a PDB id from memory: ids you remember are often another organism or another molecule. "
    "For the entries of one named protein use resolve_protein and find_structures instead.",
    {"type": "object", "properties": {
        "query": {"type": "string", "description": "what to find, a few words: 'tRNA', 'aminoacyl-tRNA synthetase tRNA complex'"},
        "organism": {"type": "string", "description": "source organism or group of the molecule: 'human', 'archaea', "
                                                      "'Escherichia coli' (optional)"},
        "molecule": {"type": "string", "description": "'protein', 'rna' or 'dna': the type of the molecule the organism "
                                                      "and query describe (optional)"},
        "method": {"type": "string", "description": "xray, em or nmr (optional)"},
        "alone": {"type": "boolean", "description": "true for entries holding only that one molecule, no partners (optional)"},
        "limit": {"type": "integer", "description": "entries to return (default 8)"}},
     "required": ["query"]},
)

CALCULATE = ToolSpec(
    "calculate",
    "Arithmetic on numbers you already have from the state block or tool results: a sum, difference, mean, ratio, "
    "percentage, largest or smallest, or a unit change. Use it for every calculation, however simple; never work a "
    "number out yourself and never leave the user an unevaluated formula. Functions: mean, sum, min, max, median, stdev, "
    "count, percent(part, whole), sqrt, abs, round, log, log10, exp. Report the result (or one of its rounded forms).",
    {"type": "object", "properties": {
        "expression": {"type": "string", "description": "e.g. '(19.895 + 11.785) / 2', 'mean(19.895, 11.785)', 'percent(27, 78)'"},
        "convert": {"type": "string", "description": "optional unit change of the result: 'A to nm', 'A2 to nm2', 'Da to kDa', "
                                                     "'deg to rad', 'kcal/mol to kJ/mol'"}},
     "required": ["expression"]},
)

COUNT_ATOMS = ToolSpec(
    "count_atoms",
    "Exact counts for an atom spec, computed by ChimeraX: atoms, residues, chains and the residues by name (how many "
    "GLY, HOH, ligands...), with polymer residues counted apart from waters, ligands and ions. With attribute='bfactor' or 'occupancy' also the mean, minimum and maximum over the atoms "
    "and which atom holds each. Never count items in a list or a log yourself, and never average numbers yourself: you "
    "miscount. Use it for 'how many glycines in chain A' (spec '#1/A:GLY'), 'how many waters' ('#1:HOH'), 'how many "
    "atoms in the ligand', 'average B-factor of the CA atoms' ('#1/A@CA', attribute 'bfactor'), 'which residue has the "
    "highest B-factor', 'which chain has the most histidines' ('#1:HIS'), 'what percentage is helix' ('#1'), 'what "
    "fraction of chain A is glycine' ('#1/A:GLY'), 'how many GC and AT base pairs' ('#1 & nucleic', field `base_pairs`), "
    "'radius of gyration of chain A' ('#1/A & protein'), 'largest distance between any two CA atoms of chain A' "
    "('#1/A@CA', field `largest_distance_A`: the maximum over every pair, with the pair), 'smallest distance between "
    "any two lysine NZ atoms' ('#1/A:LYS@NZ', field `smallest_distance_between_residues_A`); never measure a few pairs "
    "you picked and call the largest or smallest of them the answer. "
    "How many residues carry an insertion code (184A): field `residues_with_insertion_codes`. Not for sequence motifs such as CCA (that is sequence_positions with motif). It changes nothing on screen and does not select.",
    {"type": "object", "properties": {
        "spec": {"type": "string", "description": "a ChimeraX atom spec, like '#1/A:GLY', '#1/A@CA', 'ligand', "
                                                  "'#1 & protein' (protein atoms only) or '#1/A & protein'"},
        "attribute": {"type": "string", "description": "'bfactor' (pLDDT for predicted models) or 'occupancy' (optional)"},
        "to": {"type": "string", "description": "a second atom spec (optional): also returns the closest approach between "
                                                "the two, the smallest distance over all atom pairs, like spec 'ligand' "
                                                "to '#1/A:189@OD1,OD2' for 'how close does the ligand get to Asp 189'"}},
     "required": ["spec"]},
)

SEQUENCE_POSITIONS = ToolSpec(
    "sequence_positions",
    "Exact positions in a sequence the user typed (RNA, DNA or protein), counting from 1: the letters at positions "
    "start..end with their neighbours, every position of a motif, the length and letter counts. Never count positions "
    "in a sequence yourself, and never retype a sequence to answer: you miscount. Use it for 'what is at position 34', "
    "'positions 34-36', 'where is GAA', 'how long is this sequence', 'how many G', 'the reverse complement'. "
    "With chain='#1/A' it answers the same for an open chain: its full sequence, which amino acid or nucleotide a "
    "residue number is, the residue number of the Nth residue, the last N residues (start=-N), where a motif starts, "
    "how many residues are missing from the model. Never recite a chain's sequence from memory.",
    {"type": "object", "properties": {
        "sequence": {"type": "string", "description": "the sequence, or '' for the one the user typed"},
        "chain": {"type": "string", "description": "an open chain instead of a typed sequence, like '#1/A' (optional). "
                                                   "start and end are then answered both as residue numbers and as "
                                                   "positions counted from the chain start"},
        "start": {"type": "integer", "description": "first position, counting from 1 (optional). A negative number counts "
                                                     "from the end: -4 is the last four. Never work out the end yourself"},
        "end": {"type": "integer", "description": "last position, inclusive (optional; default start)"},
        "motif": {"type": "string", "description": "letters to find (optional)"},
        "transform": {"type": "string", "description": "'reverse_complement', 'complement' or 'reverse' of the sequence "
                                                       "(or of start..end), for a nucleic acid (optional)"}},
     "required": []},
)

# Off unless PELLAEON_ON=segments (agent.switched_on): a new tool changes the prompt for small models, so it is
# measured on its own first. Not in ALL_TOOLS or SHORT_DESCRIPTIONS while it is behind the switch.
RESIDUE_GROUPS = ToolSpec(
    "residue_groups",
    "Exact ChimeraX specs for residue groups, computed from the open structure: helix, strand or coil (loop) segments, "
    "filtered by length and ordinal per chain, or each chain's first/last residues. Use it for 'loops longer than 10', "
    "'the second helix', 'first and last residue'; never guess residue ranges. Put the returned spec in your command.",
    {"type": "object", "properties": {
        "group": {"type": "string", "enum": ["helix", "strand", "coil", "first", "last", "ends"],
                  "description": "coil = loops; ends = first and last"},
        "spec": {"type": "string", "description": "model or chains, like '#1' or '#1/A' (default: every open model)"},
        "min_length": {"type": "integer", "description": "at least this many residues ('longer than 10' is 11)"},
        "max_length": {"type": "integer", "description": "at most this many residues"},
        "ordinal": {"type": "integer", "description": "1 first, 2 second, -1 last (default: every)"},
        "count": {"type": "integer", "description": "residues at each end, for first/last/ends (default 1)"}},
     "required": ["group"]},
)

ALL_TOOLS = [RUN_COMMANDS, COMPARE, COMPARE_CONTACTS, ANNOTATE, FETCH_ANNOTATION, TABLE_OVERLAY, TIDY_LABELS, EXPLAIN_RESIDUE, SAVE_FIGURE, MAP_NUMBERING, APPLY_FIGURE_STYLE, GET_STATE, COMMAND_USAGE, SEARCH_DOCS, RESOLVE_PROTEIN,
             PROTEIN_FEATURES, ASK_USER, RUN_PYTHON, LOOK_AT_VIEW, SEQUENCE_IDENTITY, CLOSE_WINDOWS, MEMBRANE_VIEW, GPCR_STATES, VIEW_AXIS, UNDO_LAST_REQUEST,
             MUTATION_EFFECT, FIND_STRUCTURES, SEQUENCE_POSITIONS, COUNT_ATOMS, SEARCH_PDB, CALCULATE, SNOW]


# Prompt variant "d" (PELLAEON_PROMPT=d): the same tools with one- or two-sentence descriptions. The full
# descriptions above stay as they are, so variant "a" is byte-identical; the parameter schemas are shared.
# Every description costs input tokens on every call, and small models react to the bytes.
SHORT_DESCRIPTIONS = {
    "run_commands": "Run ChimeraX commands in order, the related commands of one request in ONE call; stops at the first failure "
                    "and returns each command's output and the exact error.",
    "get_state": "What is open in ChimeraX: models, chains with residue counts, selection, background. Call it after opening "
                 "something or when the user says 'it', 'this', 'the selected', 'the other one'.",
    "command_usage": "Exact usage line and options of a ChimeraX command; use it after a syntax or keyword error or when unsure of an option.",
    "search_docs": "Search the ChimeraX documentation (commands, atom specifiers, color names); returns the most relevant passages.",
    "resolve_protein": "UniProt lookup of a gene or protein name: accession (for 'open alphafold:ACCESSION'), gene, name, organism, "
                       "length. Always call it first for a named gene or protein and NEVER guess accessions; an \"ambiguous\" list in "
                       "the result means ask_user which protein before opening anything.",
    "protein_features": "UniProt annotations of an accession as residue ranges (domains, transmembrane and topological regions, "
                        "binding sites, disulfides, glycosylation, variants), for coloring or selecting those regions.",
    "ask_user": "Ask the user one short clarifying question when the request is genuinely ambiguous (e.g. which of two open models), "
                "with options when possible; ends your turn.",
    "run_python": "Run Python inside ChimeraX (`session`, `run(session, cmd)`) for what commands cannot do; the user must approve it. "
                  "Print what you want returned.",
    "look_at_view": "Screenshot the current 3D view and look at it (framing, clipping, label overlap, colors, background), then FIX "
                    "what you saw with commands and look again. Use it whenever the user asks how it looks or to review or adjust the view.",
    "compare_structures": "Superpose one model on another (matchmaker), color the moved one by per-residue CA displacement (gray "
                          "unchanged -> red 6 A) and return RMSD, mean/max displacement, the most shifted residues and moving "
                          "regions. For 'what changed between these two structures'.",
    "annotate": "Color and label a model's residues from UniProt annotations (needs the accession from resolve_protein). kind: "
                "variant, disease, domain, transmembrane, topology, binding, active, site, glycosylation, disulfide, modified, "
                "ptm, region, motif, or clinvar (ClinVar missense variants, red pathogenic / yellow uncertain / blue benign: the "
                "kind for known, pathogenic or disease mutations of a human protein; AlphaMissense is a prediction, fetch_annotation).",
    "table_overlay": "Color a structure by a column of a table the user loaded (see 'Loaded tables' in the state): a color ramp for "
                     "numbers, one color per category for text, gray for residues not in the table; reports placed and unfound "
                     "positions. Never invent values; with no table loaded, say the user can load one with the Import table button.",
    "tidy_labels": "Make the 3D labels readable: move overlapping labels apart, remove those that cannot fit, restyle them (fixed "
                   "size, on top, white background). Call it when the user says labels overlap, are unreadable, too small or too "
                   "many, or asks to tidy them.",
    "explain_residue": "Why a residue looks the way it does and what surrounds it: colors, labels, attributes, the recorded commands "
                       "that colored, styled or labeled it, and its measured surroundings (secondary structure, burial, neighbours, "
                       "hydrogen bonds, salt bridges, nearest ligand, chains it touches). For 'why is this red?', 'what colored "
                       "residue 87?', 'is it buried?'; answer from what it returns, never guess.",
    "save_figure": "Save the current view as a figure bundle: image, ChimeraX session, replayable script, per-residue colors, "
                   "sources and a report with legend and Methods from what actually ran (the image save asks the user's OK). Use "
                   "it whenever the user wants to save or export a figure or picture.",
    "compare_contacts": "Compare the INTERACTIONS of two conformations: superpose them and report the residue-residue contacts "
                        "(salt bridges, hydrogen-bond-capable pairs, van der Waals) lost, gained and kept, drawn as red (lost) and "
                        "green (gained) dashes. For 'which contacts or salt bridges are lost', 'what does the ligand touch in one "
                        "form but not the other'; compare_structures is for how far things MOVED; call it ONCE per request.",
    "fetch_annotation": "Fetch a published per-residue annotation and color the structure by it: source 'alphamissense' is predicted "
                        "pathogenicity of a HUMAN protein (0 benign to 1 pathogenic; needs a UniProt accession), source "
                        "'conservation' is ConSurf-DB grades 1 (variable) to 9 (conserved), indexed by PDB entry and chain ONLY "
                        "(give a 4-character PDB ID; none for an AlphaFold model without one). Reports the residues colored and the "
                        "value range; never invent these numbers.",
    "map_numbering": "Translate UniProt positions into this structure's residue numbers, or say which are missing. Use it before "
                     "coloring positions quoted from a paper, a database or the user's notes: structure numbering often differs "
                     "from UniProt numbering.",
    "apply_figure_style": "Replay the styling commands of a saved figure bundle (colors, styles, lighting, background, silhouettes; "
                          "not its open/close/save steps) on what is open now. For 'make this look like my pocket figure', 'use the lab style'.",
    "sequence_identity": "Percent sequence identity between the chains of several open structures, every pair, as a table, aligned "
                         "in the background with NO windows opened. For 'sequence identity', 'how similar are the sequences', "
                         "'percent identity'; never `sequence align`/`sequence chain`, which open viewer windows.",
    "close_windows": "Close tool windows ChimeraX has no command for: which='sequence' closes every sequence viewer and its "
                     "alignment, which='opened' the tool windows your own commands opened.",
    "membrane_view": "Orient a membrane protein in the membrane from the OPM coordinates of a PDB entry: superposes the model, looks "
                     "from the side with the EXTRACELLULAR side up and draws the two membrane boundaries. For 'extracellular on "
                     "top', 'in the membrane', 'membrane view'; the model needs a PDB id (its own or a homologue's via pdb).",
    "view_axis": "Look straight down a principal axis of an assembly: axis='short' (default) is the symmetry axis of a ring, disc, "
                 "bilayer or capsid face ('down the sixfold axis', 'top view'), 'long' a rod end-on, 'side' a rod broadside, 'upright' "
                 "a side view with the long axis vertical (helices standing up). Use it for any view along an axis or from the "
                 "side; plain `view` cannot.",
    "gpcr_states": "GPCRdb for a G-protein-coupled receptor: its experimental structures (activation state, ligand, method, "
                   "resolution) and optionally its AlphaFold-Multistate models, open_states=['inactive','active'] opening both "
                   "superposed for a morph. For 'active and inactive', 'what structures exist for this receptor', 'animate the "
                   "state change'; protein is a UniProt accession or entry name (resolve_protein for a gene).",
    "undo_last_request": "Undo the LAST user request: restore ChimeraX to how it was just before it ran (closes what it opened, or "
                         "restores the saved session), after the user confirms. ChimeraX has no general undo command: use this "
                         "whenever the user says undo, revert, go back or take a change back; no arguments.",
    "find_structures": "Which structures exist for a protein (3D-Beacons): PDB entries with method, resolution, coverage, chains, "
                       "bound ligands, partners and year, plus the AlphaFold model, sorted by coverage then resolution; needs the "
                       "UniProt accession (resolve_protein first). For which/what structures exist, the best or highest-resolution "
                       "one, or one bound to a ligand or partner; then `open <id>`.",
    "snow": "Snow in the 3D view, on request: amount light|normal|heavy, or stop=true.",
    "mutation_effect": "Structural effect of a substitution (L99A, Arg175His) in an open structure, wild type checked first: the new "
                       "side chain's likely rotamers, clashes, contacts and partners lost or gained, size and charge change. "
                       "place=true also makes the mutation, only when asked; not a stability or pathogenicity prediction.",
    "search_pdb": "Find real PDB entries from a description with no id ('an archaeal tRNA', 'a synthetase-tRNA complex'): "
                  "text search of the RCSB PDB with organism, molecule (protein/rna/dna), method and alone filters. Never "
                  "recall a PDB id from memory.",
    "calculate": "Arithmetic on numbers you already have (sum, mean, ratio, percent, min, max, unit change). Use it for every "
                 "calculation; never compute in your head or leave a formula unevaluated.",
    "count_atoms": "Exact counts for an atom spec (atoms, residues, chains, residues by name, per chain, helix/strand percentages, base pairs of a duplex, radius of gyration, largest and smallest distance between two of its atoms) and, with attribute "
                   "'bfactor' or 'occupancy', the mean, min and max and where. With `to`, the closest distance between the spec and a "
                   "second spec (an atom and a residue's side-chain oxygens, a ligand and a residue): use it, not the distance "
                   "command, which takes exactly two atoms. Never count a list or average yourself.",
    "sequence_positions": "Exact letters at positions start..end of a sequence the user typed (counting from 1), every "
                          "position of a motif, the length, letter counts, the reverse complement. With chain='#1/A' the same for an "
                          "open chain (its sequence, what a residue number is, the Nth residue, missing residues); start=-N is the last N. Never "
                          "count positions yourself or recite a chain's sequence from memory.",
}


def short_descriptions(specs: List[ToolSpec]) -> List[ToolSpec]:
    """The same tools with their SHORT_DESCRIPTIONS (a tool without one keeps its description); the parameter schemas are shared."""
    return [ToolSpec(t.name, SHORT_DESCRIPTIONS.get(t.name, t.description), t.parameters) for t in specs]


import re as _re

# Tool shortlisting: a specialised tool is offered only when the request (or a tool already used in this
# conversation) calls for it. Every description costs input tokens on every request, and small models pick
# worse from long tool lists. The patterns are deliberately generous: a missed tool costs more than a spare one.
_GATES = {
    "gpcr_states": r"gpcr|receptor|\b(in)?active\b|\bstates?\b|multistate|gpcrdb|morph|conformation|agonist|antagonist",
    "membrane_view": r"membrane|bilayer|\bopm\b|lipid|extracellular|intracellular|cytoplasm|cytosol|transmembrane|periplasm",
    "view_axis": r"axis|symmetry|\w+fold\b|down the|top view|end[- ]on|side view|side[- ]on|from the side|sideways|upright|standing up|vertical|look(ing)? (down|along|straight)|along the|broadside|face on",
    "sequence_identity": r"identit|identical|similar|homolog|sequence|percent",
    "search_pdb": r"\b(open|load|fetch|get|find|show|search)\b.{0,60}\b(structure|complex|pdb|entry|entries|model)|\bpdb\b|"
                  r"\b(open|load|fetch|find|search for)\s+(a|an|some|any)\b",
    "calculate": r"average|mean|sum|total|add|differ|ratio|percent|fraction|times|twice|half|convert|\bin (nm|kda|angstrom)|how much (more|less|larger|smaller)|combined|altogether",
    "count_atoms": r"how many|count|number of|average|mean|highest|lowest|largest|smallest|maxim|minim|b-?factor|plddt|occupanc|percent|fraction|close|near|insertion|base.?pairs?|helix|helical|strand|sheet|which chain|most|radius of gyration|farthest|furthest|far apart|diameter|longest|span",
    "sequence_positions": r"sequence|position|nucleotide|triplet|codon|motif|complement|residue|amino|\baa\b|peptide|[A-Z]{20}|\b\d+(st|nd|rd|th)\b|\b(first|last) \d+|[ACGTU]{10}",
    "close_windows": r"window|viewer|panel|dialog|close\b.*\b(sequence|alignment)",
    "undo_last_request": r"\bundo|revert|go back|take (it |that )?back|put (it|that) back|as it was|restore|previous (state|view|look)|\bback to\b|roll ?back",
    "apply_figure_style": r"\bstyle\b|look like|same look|lab style|like (my|the) .{0,20}(figure|picture)",
    "compare_contacts": r"contact|interact|salt[- ]?bridge|h-?bond|hydrogen[- ]?bond|\blost\b|\bgain|\bbreak|\bform(s|ed)?\b|touch|interface|rewir",
    "compare_structures": r"compar|differ|chang|\bmove|moved|superpos|superimpos|\balign|rmsd|displace|versus|\bvs\.?\b|between (the )?(two|both|these|them)|open(ed|s)? (and|vs)",
    "fetch_annotation": r"alphamissense|missense|pathogen|conserv|consurf|evolution|variab|predict",
    "annotate": r"variant|mutation|mutant|disease|domain|transmembrane|topolog|binding|active site|\bsites?\b|glycos|disulfide|modif|\bptm|phospho|region|motif|clinvar|pathogen|annotat|feature|uniprot|signal|propeptide|helices|strands",
    "protein_features": r"variant|mutation|disease|domain|transmembrane|topolog|binding|active site|\bsites?\b|glycos|disulfide|modif|\bptm|phospho|region|motif|annotat|feature|uniprot|signal|propeptide",
    "save_figure": r"\bsave|export|figure|picture|\bimage|\bpng|\bjpe?g|\btiff?|render|publication|snapshot|screenshot|\bpic\b|bundle|"
                   r"\bpaper\b|manuscript|methods",
}
_GATE_RE = {k: _re.compile(v, _re.I) for k, v in _GATES.items()}


def shortlist(specs: List[ToolSpec], text: str, used: Optional[set] = None) -> List[ToolSpec]:
    """Drop the gated tools the request does not call for; keep any tool already used in the conversation."""
    used = used or set()
    return [t for t in specs if t.name not in _GATE_RE or t.name in used or _GATE_RE[t.name].search(text or "")]


def tool_specs(allow_python: bool = False, vision: bool = False,
               tables: bool = False, compact: bool = False, edition: str = "chimerax", mutation: bool = False,
               structures: bool = False, variant: str = "a", snow: bool = False) -> List[ToolSpec]:
    """The tools offered to the model this turn.

    Every tool costs input tokens on each request, so the ones that only apply in a
    particular situation are offered only in that situation: table_overlay once the user
    has loaded a table, and tidy_labels / explain_residue whenever there is room (the
    panel's chips reach both of those directly if the model is not told about them).
    variants "d" and "e" (prompt.prompt_variant) offer the same tools with SHORT_DESCRIPTIONS.
    """
    specs = [RUN_COMMANDS, GET_STATE, COMMAND_USAGE, SEARCH_DOCS, RESOLVE_PROTEIN,
             PROTEIN_FEATURES, COMPARE, COMPARE_CONTACTS, ANNOTATE, FETCH_ANNOTATION, ASK_USER, SAVE_FIGURE]
    if tables:
        specs.append(TABLE_OVERLAY)
    # tidy_labels and explain_residue are demanded by nudges, map_numbering by a gotcha: a tool the
    # prompt orders the model to call must be on the list, compact or not
    specs.extend([TIDY_LABELS, EXPLAIN_RESIDUE, MAP_NUMBERING, SEQUENCE_POSITIONS, COUNT_ATOMS, SEARCH_PDB, CALCULATE])
    if edition == "chimerax":
        specs.extend([SEQUENCE_IDENTITY, CLOSE_WINDOWS, MEMBRANE_VIEW, GPCR_STATES, VIEW_AXIS, UNDO_LAST_REQUEST])
        if mutation:   # only when the request names a substitution or a mutation: no cost otherwise
            specs.append(MUTATION_EFFECT)
        if snow:       # only when the request says snow: every other request sees the same tool list as before
            specs.append(SNOW)
        if structures:   # only when the request asks which structures exist / the best one / one bound to something
            specs.append(FIND_STRUCTURES)
    if not compact:
        specs.append(APPLY_FIGURE_STYLE)
    if allow_python:
        specs.append(RUN_PYTHON)
    if vision:
        specs.append(LOOK_AT_VIEW)
    return short_descriptions(specs) if variant in ("d", "e", "e2") else specs
