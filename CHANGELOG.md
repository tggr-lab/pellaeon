# Changelog

Notes for earlier versions are on the [releases page](https://github.com/tggr-lab/pellaeon/releases).

## 0.3.2 (2026-12-09)

Fixes found by running the rhodopsin tutorial as one chat, start to end, on Gemini Flash-Lite.

- A morph of two structures whose residues differ (a ligand numbered differently, a missing loop) no longer drops those residues: `same true` is used only when the residues match.
- "Color the morph by how far each residue moved from #1": with both models named, Pellaeon runs the comparison itself, and a later recolor in the same reply (by B-factor, which is zero in a morph) is dropped. A morph still on its first frame (identical to #1) is compared at its last frame.
- Superimposing two structures keeps their colors; only a request to color by displacement recolors them. A color key and title made for a structure hide while that structure is hidden (a morph hides its inputs) and come back with it.
- "Hide the ligands in 3pxo" hides them in every chain, not only in chain A, unless the request names a chain.
- More commands that ChimeraX refuses are repaired: `hide ligand,ions` (classes joined with commas), `hide #1 ~protein`, a residue list written as `(:BMA,:NAG)`, `movie record` with a video format or quality, and `movie encode format mp4`. A recording left running by a refused command is stopped before a new one starts.
- A residue styled as sticks but not shown is shown first; a style of a whole model after a show of something else is left as written.

## 0.3.1 (2026-12-08)

More of the work moves from the model into Pellaeon. The model reads what you want and writes the reply; Pellaeon computes, checks and repairs where a rule can decide, and steps aside when it cannot.

- A measured question ("how many glycines are in chain A?", "which chain has the most residues?", "what is the average B-factor of the ligand?") is computed by Pellaeon before the model answers, and the reply carries that number. Pellaeon only does this when it understood every word of the question and the question names one target; otherwise the model answers as before. A question that comes with a request ("colour chain B red and tell me how many lysines it has") is measured as asked, even when the model measured something else.
- In the answer to a how-to question ("how do I open a ligand from the CCD?"), the commands are shown with an Apply button instead of being run. Clicking it runs exactly the command shown, with undo. Only commands ChimeraX accepts are offered, at most eight.
- A command ChimeraX refuses is repaired when exactly one small edit that keeps the model's words makes it valid (`color #1 bfactor` becomes `color bfactor #1`). A repair never changes a command into one that opens a window or does something else.
- "Show only chain B" hides the rest when the model only drew chain B. Asked for the biological assembly of an entry that defines one, Pellaeon builds it when the model only listed it. In "Ask before every command" mode both are confirmed first.
- Tool arguments laid out wrongly by the model (`count_atoms #1,protein,helix`, `spec:solvent`) are read as meant, and the reply says how they were read. A filter that correctly matches nothing stays zero. A command sent under a tool's name runs the tool. A PDB id sent to AlphaFold (`open alphafold:7kkl`) opens the PDB entry, unless the request asks for AlphaFold. `view side` turns the structure side-on, unless you saved a view called "side".
- A typed PDB id or UniProt accession is opened without a question, and UniProt entry names (HBB_HUMAN) are looked up exactly.
- Local models: an empty answer from a small model is retried once without the tool list; a reply is capped at 8192 tokens, so a model caught in a loop stops instead of holding the GPU.
- One request runs at most 100 commands, then stops and says so.
- Gemini's suggested model is Flash-Lite again. Since 0.3.0 it answers the sequence-position questions it used to get wrong, it scores about the same as Gemini 4 Hydrogen, and it makes about half as many tool calls per request, so it sends fewer requests against a free key's daily limit. A Gemini setup saved under 0.3.0 keeps Hydrogen; choose `gemini-flash-lite-latest` in Settings to switch.

## 0.3.0 (2026-12-06)

Answers a tool can compute are now computed, and the panel shows where each number came from.

- Letters at positions of a sequence you type ("what triplet is at positions 34-36 of ...") are read by Pellaeon before the model answers, and a reply that states different letters is corrected. A small model on 0.2.16 gave a wrong triplet here. The same holds for the reverse complement, the transcript, the translation and the length of a typed sequence, and for the residue at a position of an open chain; a residue number matches the residue without an insertion code (184 is not 184A).
- One counting tool answers what used to be worked out by the model from command output: atoms, residues and chains of any spec, counts by residue name, by chain, by element and by secondary structure with percentages, the minimum, maximum and mean of an attribute such as B-factor, base pairs of a duplex, radius of gyration, the closest approach of two sets, the largest distance between any two atoms of a set and the smallest between atoms of different residues, each with the pair.
- A calculator tool does the arithmetic (ratios, percentages, unit conversions) instead of the model. Its card says the numbers came from the model.
- A question about the largest or smallest value over every pair of a set is checked after the reply: a value that came from a few measured pairs the model picked is not shown as the answer. The reply says it was not computed over all pairs.
- Scripts are opt-in. "Allow scripts in this chat" in the panel menu (or "Allow scripts in every chat" in Settings) lets the model propose a Python script for what no tool covers. Each script is shown before it runs, with Run and Don't run, and its result is labelled "from a script". Unlike the built-in tools, a script can change your session and files on your computer, and the card says so. Off by default.
- A search tool finds PDB entries by description ("open an archaeal tRNA"), and Pellaeon says which entry it chose, or asks when several fit.
- The panel: each computed value sits on one line under the reply, with what it is out of and a source tag ("computed by ChimeraX", "computed by Pellaeon from the sequence you typed", "from RCSB", "from a script", "arithmetic by Pellaeon on the model's numbers"); a click opens a sentence saying what was computed and the raw data. Undo, Copy command and Run again are buttons under the reply. The steps are folded. The token count is a tooltip unless "Show command details" is on. Replies keep a readable width in a wide panel. The chips above the box that need an open structure hide when nothing is open.
- Settings: ChatGPT, Gemini and Ollama come first and the other providers are under "More providers". Refresh list says how many models it found. Reasoning effort also applies to Gemini. ChatGPT sign-in lists the gpt-6.2 models.
- Gemini's suggested model is Gemini 4 Hydrogen. Mistral is no longer listed as free: a key without a paid plan was refused in December 2026.
- G-U and G-T base pairs are counted only by the wobble geometry.
- "Make it snow" adds falling snow around what is shown, as one extra model that changes nothing else; "stop the snow" or closing that model ends it. Offered as a chip in December.

## 0.2.16 (2026-12-05)

- Gemini no longer fails on every request after a long chat with "HTTP 400: Please ensure that function call turn comes immediately after a user turn or after a function response turn". When a long chat was shortened to fit, the part kept could start with one of the model's tool calls, which Gemini refuses; the shortened chat then stayed below the limit, so every later request failed until ChimeraX restarted. The part kept now always starts at a request, and a chat saved in that state opens without the error.

## 0.2.15 (2026-12-04)

- Structure prediction from a protein name works for proteins outside the usual model organisms. The UniProt lookup dropped the organism for any organism outside its short built-in list, so a viral protein came back as an unrelated protein from another organism, or as nothing: "coat protein" of satellite tobacco mosaic virus is now P17574, and the SARS-CoV-2 spike is P0DTC2 rather than a rice protein. The organism is now always kept as a filter. A vague organism ("a virus", "bacteria") is asked about instead of guessed; a name that only occurs inside other organisms' names ("jellyfish", "firefly") returns the matches with their organisms, for a choice; more spellings are understood (murine, bovine, the forms of E. coli, scientific names). Lookups for human proteins answer as before.
- `openfold predict`, `boltz predict`, `esmfold predict` and `alphafold predict` are given the UniProt accession from the lookup, one per chain (`openfold predict P17574,P17574` for a dimer), and ChimeraX fetches the sequence. A predict command whose chain is a protein name, a placeholder (`MSAE...`), a sequence written from memory or an accession nobody looked up is not run; the model is told how to do it instead. A sequence the user pasted, or one taken from an open structure, runs as before.
- `openfold install` and `boltz install`, which download about 10 and 15 GB, ask first, also in Never ask mode and in any abbreviated or quoted form (`openf i`, `"boltz" install`). `log save` typed as `log sav` or `log "save"` asks too, as `log save` always did.
- Classic: `pellaeon-classic.zip` is now on the releases page, with the license and third-party notice inside.
- Classic: long command output no longer stops at 20 lines, which gave wrong counts, and a command Chimera rejects for a missing `spec` now shows as failed.
- Site: Gemini is the suggested free start; the Mistral entry says a key needs phone verification. Two screenshots no longer show a home path.

## 0.2.14 (2026-10-31)

- The prompt is about half as long: the command notes moved from the prompt into the documentation search, and the tool descriptions are shorter. Every request costs about 50% fewer input tokens. The three models it was compared on, Gemini Flash-Lite, ChatGPT `gpt-6-luna` and Ollama `gemma4:12b`, showed no loss in one run each of Pellaeon's request set; Mistral was only partly re-run. `PELLAEON_PROMPT=a` brings back the long prompt. Pellaeon Classic keeps it.
- A picture can go with a request: paste it into the box, drop it on the panel, or pick it with the button next to the box ("make mine look like this" with a figure from a paper, or a screenshot of an error). It shows as a thumbnail above the box until Send, then in the request. The model gets it at a long side of 1024 pixels (ChatGPT, Gemini, Claude, OpenAI-compatible servers, and Ollama models with vision); a model that cannot see images gets the request without it and the reply says so. Saved conversations keep the thumbnails and put the pictures in a folder next to the file.
- Ten everyday how-tos are now in Pellaeon's notes, each with its command and its catch: the crystal neighbours within a distance (`crystalcontacts`, where `sym` builds the assembly and `unitcell` the cell), superposing an NMR ensemble with one RMSD per model, changing several residues in one `swapaa`, the first and last residue of a chain when the numbers are not known, moving a 3D label toward the camera, opening a ligand on its own from the Chemical Component Dictionary (a component file downloaded from RCSB does not open), an alpha-carbon trace as a thin cartoon, orienting the camera to the reference after a superposition without undoing it, colouring by conservation with or without an alignment file, and showing a chain's sequence without closing the viewer behind the user's back.
- A figure comes with its report. Save figure (the chip, Figure report… under ?, or a request for a figure for the paper) writes, next to the image at publication size, the session and the script, a `<name>_report.md`, the same as HTML, and a `figure.json`: the legend (structures open with PDB id or AlphaFold accession and the chains shown, what the colours mean from the colour commands that ran, the key's labels, label count, background), a Methods paragraph citing ChimeraX and Pellaeon, every annotation source with its version and retrieval date and how its residues were placed on each chain (UniProt reference, offset, or alignment), and the commands that produced the view. Every sentence comes from recorded facts; a fact that was not recorded says "(not recorded)". These files replace the draft legend and `<name>.json` of earlier bundles. UniProt fetches now keep the release they came from, and ClinVar, AlphaMissense and ConSurf-DB fetches the day they were made.
- The legend's facts are checked further: a chain shown only as a molecular surface counts as shown; the colours include commands typed by hand before the request, and `color #1 white target s` is kept as a surface colour rather than a whole-model one; GPCRdb AlphaFold-Multistate models coloured by B-factor are said to be coloured by pLDDT. The report lists only the files that were written and says when the image was not saved.
- Database lookups (GPCRdb, OPM, UniProt) no longer freeze the window for as long as the download takes: they run off ChimeraX's main thread. The GPCRdb models and the membrane view fetch their data on Pellaeon's own thread and touch the scene in short steps; their commands (open, rename, matchmaker, the planes and the view) are in the journal and the history like any other. Stop pressed during a lookup opens nothing.
- Stop pressed while a batch runs ends it after the command that is running: the rest do not run, and the result says which. Commands run one at a time, so the window stays live between them.
- ChatGPT sign-in lists the gpt-6.1 models (Sol, Terra).
- The reasoning effort list in Settings shows the levels the chosen ChatGPT model takes and marks the one it uses unless told otherwise (low for the gpt-6.1 models). Without the catalog the list is low, medium, high, as before.
- A question records no restore point, so Undo after a question still reaches the last request that changed something. The restore point is saved just before a request's first change, not at its start. One slow save no longer switches off session copies for the rest of the session (two slow saves in a row do, and the Undo message says so, as it does when the session is over the atom limit).
- When no copy of the session could be saved before a request changes something, a notice says so before the change: Undo will only close the models the request opens.
- Undo covers what the panel runs on its own too: a table placed from the Tables page, a chain chosen on a result card and a command run again from the transcript each record a restore point, and the Undo button names them. `measure rotation`, `contactarea`, `symmetry`, `sasa` and `mapvalues` count as changes (they make a model or set an attribute), so a request made of them can be undone. A request that opened models into an empty session and then coloured them is undone by closing them, where it used to say it could not be undone. With snapshot undo, `~bond`, `marker delete` and `marker change` save a session file first, and a model closed since the request is reported as no longer open instead of being matched to one reopened under its id.
- Stop pressed while the membrane view is being built closes OPM's reference model instead of leaving it open; Stop before the first command of a batch says so.
- A learned fix is kept only when the command that ran is a corrected form of the one refused: the same command, mostly the same option words, the same models and residues, and it changed something. `surface #1 style mesh` followed by `surface #1` is no longer a lesson, nor is a word swapped for an unlike one (`modeStrand` for `modeHelix`) or a value changed (`transparency 50` for `transparency 0`). Each entry remembers the ChimeraX version and the registration of its command, and is dropped under another version or a changed registration. A refusal is offered the fixes for the same kind of refusal only, and undoing or complaining about a turn removes what it taught. A command corrected onto another chain, submodel, model range or key label is not a fix either. Fixes learned by earlier versions, before entries carried a ChimeraX version, are kept and stamped with the running ChimeraX at the first start rather than dropped.
- A title that had been deleted by hand is made afresh without running the batch's earlier commands a second time.
- The documentation index is rebuilt whenever what it is built from changes: the bundled notes, examples and recipes, the commands' usage lines, or the manual's pages. Before, it was rebuilt only when the number of entries changed, so an edit that kept the count left old passages in place. Indexes built from older inputs are removed.
- Undo from snapshots, behind `PELLAEON_UNDO=snapshot` (off by default): each request records the state it changes, in memory, and Undo puts that back with a three-way merge, so a change made by hand since the request is kept. A session file is written only before a command that deletes, replaces or runs code. A stack of requests can be undone in turn.
- Package metadata links the website and the Zenodo DOI.
- `src/data/NOTICE.md` lists the ChimeraX and Chimera documentation material Pellaeon bundles and who owns it.

## 0.2.13 (2026-10-15)

- GPCRdb models download again: GPCRdb moved its multistate model address, so opening the inactive and active models failed with a message saying the model did not exist. The new address is tried first and the old one second, and the message now says whether the model is missing or the download failed.
- Reporting a problem and sharing learned fixes copy the text to the clipboard and open an empty GitHub page. Nothing from the chat is in the address any more, so nothing leaves the computer until you paste and post it.
- One scrubber covers commands, error text and exports, including entries stored by earlier versions; it also replaces user names in home folders and quoted paths with spaces.
- A tool written as a command line (`compare_structures #2 to #1`) is read in the order it states: #2 is placed on #1, the reference. A joining word (to, onto, and, with) is no longer taken for a chain, and a comma after a model (`#1, #2`) is no longer part of it.
- A `;` inside quoted text (`2dlabels text "A; B"`) no longer splits the command in two. Commands are split where ChimeraX splits them: a quote opens a string only at the start of a word, and `alias` and `perframe` keep the rest of their line.
- Commands repeated over submodels (`surface #2.1` ... `surface #2.60`) are merged into one command on the parent only when the parent matches exactly the same atoms and models. Four copies out of ten, or the pseudobond submodels of a structure, are no longer widened to the whole model.
- Two plain `select` commands in one batch, where nothing used the first before the second replaced it, now run as written: a request to replace the selection is no longer turned into a union. The result states what the selection holds and gives the command for each reading (`select add` for both sets, `select subtract` for the first without the second).
- What a batch changed on screen is now measured by identity, not only by count: showing different atoms, cartoon residues or a different selection of the same size is reported. Labels count with their text, colour and size; 2D labels, pseudobonds, volumes, atom size and the field of view are covered. A model that is hidden, itself or through a parent, does not report its recolouring as visible. "No visible change" is said only when every command of the batch is one the check covers; otherwise the result says which commands were not measured (lighting, background, cartoon geometry and the like).
- A residue keeps its chain, number, insertion code and model wherever Pellaeon names it: table positions such as 82A, residue lists and table values, annotation colouring (a range no longer takes in 82A to 82C), picking, Explain residue, the figure colour table, and the most shifted residues and segments of a comparison. A table placed on an NMR ensemble (`#1`) reaches every model.
- UniProt positions map to every chain of that protein (both alpha chains of haemoglobin, both chains of a homodimer), and each placed residue states how it was placed: by the file's UniProt reference (exact or offset) or by aligning the chain to the UniProt sequence. The chain is aligned when the file's numbering is not a constant offset of UniProt (gaps and insertion codes, as in trypsin and antibody entries), when the file's reference no longer matches the UniProt sequence, or when the file has none. A chain the file assigns to another protein is not used, and a single chain is no longer taken 1:1 for any accession.
- A mapping without a basis now changes nothing and says so in the result card, with a button per chain to choose from: a table whose chain is not in the structure (it used to go on every chain), a chain asked for that the structure lacks, a table without a chain on a structure of several molecules, a table or annotation in UniProt numbering that cannot be placed (tables used to fall back to the structure's own numbering), and a table whose reference residues differ from the structure at more than one in five placed rows. The card and the model say which chains exist; choosing one runs the overlay on it, and a table can be placed by the structure's own numbers on purpose (accession `none`). The card also says how the residues were placed. A chain can be written into the model spec (`#1/A`) for annotations and fetched annotations.
- An Undo button in the panel's top bar restores ChimeraX to how it was before the last request, with no model turn. Its tooltip names the request it would undo, and it is disabled when there is nothing to undo. The Undo chip under the composer does the same.
- The Undo button's tooltip and the confirmation for an undo asked in words say what undoing does: close the models the request opened, or reopen the session saved before it, in which case anything done since is lost too.
- A colour key left over from an earlier colouring is removed. When a batch recolours the structure so that fewer than half of the key's colours remain on any displayed atom, cartoon or surface (TM helices coloured after a pLDDT key), the key and Pellaeon's legend title go in the same batch, and the result card and the reply say so. A request that mentions the key or legend keeps it; the model is then told which key no longer matches and how to remove it.
- A colour key whose labels would overlap or run off the window is drawn longer. The labels are measured in the key's font against the window, and the key is lengthened, moved in from the edge, or given a smaller font when it would pass 80% of the window width. Pellaeon's own ConSurf key overlapped in a window about 950 pixels wide. The readable-labels setting covers keys too.
- The Undo message lists the models you have open (#1), not their submodels, and notices no longer cover the row of suggestion buttons.
- A key in the colours of a ChimeraX palette that has numeric stops (the AlphaFold confidence palette, 0 to 100) and leaves its middle labels empty gets those stops as labels.
- The quick actions What is nearby? and Why this color? put your selection back when they finish, so the next action still means the residue you clicked.

## 0.2.12 (2026-10-03)

- Every batch reports what it changed on screen, from a comparison of the view before and after it: atoms or cartoon shown, recoloured, moved, surfaces, labels, selection. A batch that changed nothing visible says so and why; colouring atoms that are hidden (`color ... target a` on a cartoon) gets the fix in the same result, instead of a reply that claims success. A complaint ("it is not") carries what the previous batch did change.
- The context states what the colours on screen mean, from the colour commands that ran (white = #1:ala,val,...; a scheme such as `color bfactor` replaces it), so a legend or a "what does green mean" starts from that instead of from a documentation example.

## 0.2.11 (2026-10-02)

- Prompt examples and bundled notes revised; a generic command-line overview is no longer part of the documentation index. Provider labels and privacy wording made precise.

## 0.2.10 (2026-10-02)

- Panel header: the provider line no longer slides under the autonomy menu in a narrow dock. The title block shrinks with an ellipsis, the provider is named short ("Mistral · ministral-8b-latest"; the full name is the tooltip), the line hides below 480 px and the title below 380 px, leaving the logo with the tooltip.

## 0.2.9 (2026-10-02)

- A **?** button in the panel: *Report a problem…* opens a new GitHub issue in the browser, prefilled with the Pellaeon and ChimeraX versions, the provider and model, and the last two turns of the chat with the commands that ran and their errors (paths and web addresses replaced; nothing is sent until the user posts it there); *Copy report* puts the same text on the clipboard, *Copy chat* the whole conversation as text, and the commands export sits there too.
- A deliberate `select X` followed by `select clear` runs as written (0.2.7 dropped the clear); a prompt line says a plain `select` already replaces the selection. A reply that describes a blocked batch as done, or an absent residue as selected, is sent back to the model once for a restatement; the facts are appended only if it insists (before, the correction was appended after the false claim, which read as a contradiction).

## 0.2.8 (2026-10-02)

- "Sequence identity is not the analysis I am requesting" no longer counts as asking for it: the negation after the phrase is read too.

## 0.2.7 (2026-10-02)

- Protein lookup: the organism word is a filter, not part of the name ("human ubiquitin"); the gene and name searches are merged and ranked by how well the name matches, so "lysozyme" is Lysozyme C and not a lysozyme-like protein; several equal matches resolve nothing and the model asks (ubiquitin: UBB, UBC or UBD), and a name no human protein carries is reported as such instead of a random hit. A residue spec without a chain takes the chain the request names (`color #1:63 green` after "His63 in chain B" becomes `#1/B:63`). A blocked selection request is told the one command it needs, with the complement syntax. An existing surface gets its model id for `surface style` even after a redundant `surface` command, and a chain spec without a model id (`/D`) is handled too. `select X` followed by `select clear` in one batch drops the clear. A `select add` of an absent residue is reported as absent.

## 0.2.6 (2026-10-02)

- Residue names in a request are now resolved with their sign and insertion code and within the chains named (`Gly184A`, `Thr-3`, `Ser82A in chain B`); a name that does not match what sits there gets no spec and the reply reports the mismatch. A request's insertion codes list the whole cluster (82, 82A, 82B, 82C). Exclusion is decided by the structure: a second set inside the first, with an inversion to follow or exclusion wording, is subtracted. A residue that does not exist in an existing chain is stated as absent in the reply, and a selection request runs no display commands. `renumber` and `changechains` run only when asked. "A surface for chain D only" hides other surfaces, before making the new one, and never the cartoons; "without changing any other chain" drops model-wide hides. `surface style` is given a surface model id, since a chain or residue spec is accepted by ChimeraX and does nothing. "Do not answer with sequence identity" no longer counts as asking for it. The state block says how many residues a chain has, apart from its numbering range.

## 0.2.5 (2026-10-01)

- A `select` that matches nothing no longer wipes the current selection (ChimeraX clears it; Pellaeon restores it and says so); "excluding residue 15" subtracts instead of adding, and a `select ~sel` the model adds to exclude is dropped; `surface style #1 mesh` with no surface open gets `surface #1` first; residue names in a request (Leu8) are resolved to specs and a mismatch is flagged; a sequence-identity question goes to the identity tool, and `compare_structures` refuses it; "the model" with two structures open asks which.
- `find_structures`: which structures exist for a protein, from 3D-Beacons (EBI): PDB entries with method, resolution, residues covered, chains, bound ligands and partner proteins, plus the AlphaFold model. Offered when the request asks which structures exist, for the best-resolved one, or for one bound to something; the method is filtered as the request words it (crystal, cryo-EM, NMR).
- Learned fixes: when ChimeraX refuses a command and a command with the same first word runs later in the same turn, the pair is kept in `learned.json` in Pellaeon's data folder and offered to the model the next time that command comes up, both up front and when the same refusal happens again. A complaint right after removes what that turn learned. Settings has the switch and a "view" page to forget entries; a "Share with the Pellaeon project" button on that page opens a prefilled GitHub discussion in the browser for the user to read and post, or not. Nothing is sent by Pellaeon itself. Paths and URLs in stored commands are replaced before storing.
- The static prompt is shorter: the identity section merges its repeated rules, and the worked examples (recipes) are no longer pasted into it; they stay reachable through documentation search. Fewer input tokens per request, same results.


## 0.2.4 (2026-09-30)

- A command the parser refuses now comes back with a hint built from ChimeraX's own command registration: the word the parser stopped at, whether it is a subcommand that belongs right after the command name (`surface #1 style mesh`), a misspelt option (`thick` for `thickness`), a built-in class that needs `&` (`show #1 ligand atoms`), or the list of options; an invalid option value names the allowed values and the default. The registry usage lines in the documentation index cover all registered commands (the old cap of 400 left out everything from `sequence` to `zoom`) and carry the defaults.

## 0.2.3 (2026-09-26)

- Fixes: signing out of ChatGPT during a token refresh no longer restores the tokens; a reply cut off after a tool call runs nothing; `mutation_effect` builds the substitution only when the request asks for it; a palette name inside quoted label text is left alone; `measure sasa` of a residue asked for "in isolation" is not rewritten; `clip model #1 false` keeps the surface exempt when the request says "and its surface"; the UniProt-topology membrane orientation refuses PDB-numbered structures; "Review the view" also works with vision-capable Ollama models.
- ChatGPT is the first provider card and defaults to gpt-6-sol, the highest score in the feature comparison; recommended for anyone with a Plus or Pro account (no key to create).
- `view #1/B` right after `cartoon #1/B` in the same batch no longer fails with "No displayed objects specified": the ribbon geometry is built before the view is fitted.
- New provider: ChatGPT (Plus/Pro subscription). Settings ▸ Sign in with ChatGPT opens the browser, the tokens stay in the private key store, no API key; uses the Codex backend's models within the plan's usage limits. Sign out removes the tokens.
- New logo in the panel header.
- The manual index keeps the description of every command page. For 68 of 149 pages (among them snfg, kvfinder, mlp, nucleotides, preset) only the usage line was indexed, so requests in plain words did not find those commands.
- Docs retrieval: option names are found from plain words ("maximum intensity projection" finds `maximumIntensityProjection`), function words and bare numbers no longer count, an option's name stays with its description (`lighting gentle`), usage lines never displace a command's other passages, and a workflow is filed under its most specific command instead of the `open` it starts with. `tools/retrieval_bench.py` measures this offline.
- "3D print" no longer counts as a request to print, which had blocked `struts`.
- `clip model #1 false` asked for while slicing a surface runs as `#!1`: the structure unclipped, its surface still clipped.
- `snfg`, `worm` and `vr` are in the command directory; `snfg #1` runs as `snfg show structures #1`.
- "Each chain" with a palette runs `rainbow ... chains`; viridis, magma, plasma, inferno, cividis and turbo (not built into ChimeraX) are written out as colors.
- A command whose residue name matches nothing names the residue codes that exist (e.g. CAU for carazolol), also when ChimeraX reports a different error.
- `fitmap` of atoms says that the average map value is not a correlation.
- Placeholder paths such as `path/to/your_file.json` are never opened.
- H-bonds, contacts or clashes "between chain A and chain B" written as `restrict cross` run restricted to the other chain; `cross` pairs the chain with every other chain.
- A rainbow "from N to C" runs along each chain even when the model adds `chains`; `cartoon ... smooth off` runs as `smooth 0`.
- membrane_view tries older GPCRdb structures first (OPM lacks most recent entries) and, when OPM has none, orients a UniProt-numbered model from UniProt topology (extracellular helix ends up), with approximate boundaries.
- "Run the corrected command" is nudged only after a failed ChimeraX command, not after a tool reports that data is unavailable.
- Review the view switches on screenshots for a provider that can see them.
- What you do by hand in ChimeraX between two requests (commands typed or run from menus, their output or error, selections, models opened, closed, shown or hidden, whether the view moved) is passed to the model as a short note, so "this", "that one" and "the one I just opened" refer to it. Nothing is added when nothing changed.
- A question about one residue ("is residue 30 buried?", "what does His87 touch?") is answered from those measurements, taken before the model replies.
- `measure sasa` of a residue or range is measured inside its structure (`measure sasa #1 & ~solvent sum #1:30`); measured alone, a buried residue came out fully exposed.
- New tool `mutation_effect`, offered only when a request names a substitution (L99A, p.Arg175His) or a mutation: places the likely rotamers of the new side chain on the fixed backbone and reports clashes, contacts and polar partners lost or gained, size and charge change, and notes such as a likely cavity or a proline in a helix. It checks the wild-type residue first. `place` makes the mutation with `swapaa`.
- `show #N` on a hidden model also shows the model (`show #N models`); alone it shows only the atoms of a model that stays hidden.
- The session state says when a displayed model shows nothing (all atoms, cartoon and surface hidden).
- `compare_contacts` also ranks residues by the share of their contacts that change between the two conformations.
- `explain_residue` also reports a residue's measured surroundings: secondary structure, burial, neighbouring residues, hydrogen bonds, salt bridges, nearest ligand and other chains it touches.
- ConSurf key: the ends are labelled "variable" and "conserved"; the yellow "too few sequences" bin appears only when a residue has that grade; ligands, ions and waters keep their colors.

## 0.2.2 (2026-09-24)

Changed:

- The panel opens as a floating window.
- Default scope is "exactly what was asked": no extra coloring, windows or suggestions. Settings ▸ Advanced ▸ "take some initiative" restores them.
- Sequence identity between open structures is reported as a table; no alignment windows are opened. "Close those sequence windows" closes any that are.
- Keys, legends and titles are removed together with the structure they belong to.

New tools, also available without a model as `pellaeon tool ...` commands:

- `membrane_view`: OPM orientation, membrane planes on request. AlphaFold models of GPCRs use their nearest GPCRdb structure.
- `gpcr_states`: GPCRdb structures and inactive/active AlphaFold models of a receptor.
- `view_axis`: look down a principal axis of an assembly.
- `undo_last_request`: restore the session to its state before the previous request (chip in the panel).
- ConSurf coloring uses ConSurf's nine grades; ClinVar variants are numbered by the MANE transcript and carry their condition names.

Fixed:

- Every command is parsed by ChimeraX before it runs. Invalid syntax from the model is rewritten (rainbow with a palette, submodel ranges, helical `sym`, class selectors) instead of failing.
- A request for help on a command is answered with the usage text in the panel; it no longer opens a browser.
- Files fetched from URLs are kept in Pellaeon's cache, not in the Downloads folder.
- Tables in replies render as tables.
- Default local model is `gemma4:12b`.

