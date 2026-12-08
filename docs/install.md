# Installation

Three steps: install the panel, choose an AI when the panel first opens, press **Run a first request**.

Pellaeon comes in two editions. Pick the one for the program you use.

| | ChimeraX edition | Classic edition (old Chimera 1.x) |
|---|---|---|
| Runs | inside UCSF ChimeraX 1.9+ as a docked panel | as a small program next to UCSF Chimera 1.x, panel in your browser |
| Install | from ChimeraX's own Toolshed, or one line typed into ChimeraX | unzip, double-click |
| Needs | ChimeraX | Chimera 1.x and Python 3.9+ |
| Extras | click-to-ask, displacement-colored comparisons, in-place annotations | superposition (RMSD), annotations |

Both use the same AI providers, the same panel and the same safety rules.

## ChimeraX edition

Pellaeon is on the [ChimeraX Toolshed](https://cxtoolshed.rbvi.ucsf.edu/apps/chimeraxpellaeon), the bundle
catalogue built into ChimeraX, so ChimeraX installs and updates it for you.

1. Install [UCSF ChimeraX](https://www.cgl.ucsf.edu/chimerax/download.html) 1.9 or newer.
2. Start ChimeraX and install Pellaeon, from the menu or from the command line. **From the menu:** **Tools ▸ More Tools…** opens the Toolshed; find **Pellaeon** (category *General*) and press **Install**. **From the command line:** paste this into the **Command:** line at the bottom of the window and press Enter:

```
toolshed install ChimeraX-Pellaeon
```

3. Open **Tools ▸ General ▸ Pellaeon**. The panel opens as a floating window (drag it onto an edge to dock it) and asks you to choose an AI. The `pellaeon` command works on the ChimeraX command line too.

No terminal, no Python installation, no administrator rights. It works the same on Windows, macOS and Linux.

**Straight from GitHub instead:** this one line fetches the newest release from the
[releases page](https://github.com/tggr-lab/pellaeon/releases), installs it and opens the panel. Use it to pick up a
release before it reaches the Toolshed.

```
open https://github.com/tggr-lab/pellaeon/releases/latest/download/install_pellaeon.py
```

**Offline install:** get the `.whl` file from the [releases page](https://github.com/tggr-lab/pellaeon/releases) and type (quotes needed when the path has spaces):

```
toolshed install "C:\Users\you\Downloads\chimerax_pellaeon-<version>-py3-none-any.whl"
```

`<version>` is a placeholder: type the name of the file you actually downloaded.

**Uninstall:** `toolshed uninstall ChimeraX-Pellaeon` in ChimeraX.

## Classic edition (Chimera 1.x)

1. Install [Python 3.9 or newer](https://www.python.org/downloads/). On Windows tick **Add Python to PATH** in the installer.
2. Download `pellaeon-classic.zip` from the [releases page](https://github.com/tggr-lab/pellaeon/releases) and unzip it anywhere.
3. Windows: double-click **Start Pellaeon Classic.cmd**. macOS: double-click **Start Pellaeon Classic.command**. Linux: `./start.sh`.
   A small launcher window opens and your browser shows the Pellaeon panel.
4. In the launcher press **Launch Chimera** (it starts Chimera with its REST server and connects by itself), or start Chimera yourself, open **Tools ▸ Utilities ▸ RESTServer**, type the port shown in the Reply Log into the launcher and press **Test**.
5. Optional: `python install.py` puts a **Pellaeon Classic** shortcut on your desktop and Start menu.

## Choosing an AI

The first time the panel opens it shows provider cards. There is one decision to make: **local or cloud**. Local (Ollama) needs no account and no key, but needs a machine with a reasonable GPU and a one-time model download of a few GB. Cloud needs a key, or a ChatGPT Plus/Pro account.

If you have a ChatGPT Plus or Pro account, press **Sign in with ChatGPT**: no key, and its `gpt-6-sol` has the highest score in the feature comparison on [Tested models](models.md). Otherwise start with Google Gemini: the free key takes two minutes at [aistudio.google.com/apikey](https://aistudio.google.com/apikey), needs a Google account but no credit card, and Pellaeon uses `gemini-flash-lite-latest` on it, which answers in a couple of seconds and makes fewer requests than Gemini 4 Hydrogen. In the EEA, the UK or Switzerland, read [Google's terms](https://ai.google.dev/gemini-api/terms) first, because they limit the free tier there; a local model through Ollama avoids the question. If you would rather not send anything to a provider, install Ollama and pull `qwen3:8b` instead.

| Option | How to get a key | Free allowance (September 2026, new account) |
|---|---|---|
| **ChatGPT** (recommended with a Plus/Pro account) | no key: press **Sign in with ChatGPT** and sign in in the browser; the plan's usage limits apply | included in the subscription |
| **Ollama** (local) | no key: install [Ollama](https://ollama.com/download), then press **Pull** next to `gemma4:12b` in Pellaeon's settings (needs a 12 GB GPU; `qwen3:8b` on 8 GB, `qwen3:4b` on a machine without a GPU) | free, no limit |
| **Google Gemini** (recommended) | [aistudio.google.com/apikey](https://aistudio.google.com/apikey), Google account, no credit card | free tier, with limits per minute and per day |
| **Mistral** | [console.mistral.ai/api-keys](https://console.mistral.ai/api-keys), a paid plan is needed: a key without one was refused in December 2026 | paid |
| **Anthropic Claude** | [console.anthropic.com](https://console.anthropic.com/settings/keys); Claude Pro/Max subscriptions cannot be used by third-party tools | none, pay per use |
| **OpenAI** | [platform.openai.com](https://platform.openai.com/api-keys) | none, pay per use |
| **OpenRouter** | one key, many models | 50 requests a day in total |
| **Groq** | one key, many models | 7000 to 8000 input tokens a minute, about one request a minute |
| **LM Studio, llama.cpp, vLLM** | no key: enter the address of any local server that speaks the OpenAI protocol | free, no limit |

Press **Test connection**, then **Save & use** or **Run a first request** (it saves the settings and has the AI open ubiquitin and color it by chain). Keys are stored privately on your computer (system keyring or a private file), never in ChimeraX sessions or files you share. Environment variables (`MISTRAL_API_KEY`, `GOOGLE_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`) are picked up automatically.

Which model to run on the provider you picked, and how each one did on Pellaeon's own request sets, is on [Tested models](models.html).

Signed in with ChatGPT, the model list includes the gpt-6.1 models (Sol, Terra). **Reasoning effort** (Settings ▸ Advanced) lists the levels the chosen ChatGPT model takes and marks the one it uses on its own; left on Default, it follows the model. For Claude the list is fixed.

When a limit is hit Pellaeon waits and retries rather than failing, and on the tightest tiers it automatically shortens its prompt to fit. A quota that resets tomorrow is reported plainly instead of being retried.

## Privacy

With a local Ollama server, model requests are processed on your computer. Fetching structures and annotations still contacts external databases (PDB, AlphaFold DB, UniProt, ClinVar, ConSurf-DB). With a cloud provider, your request, the list of open models, the current selection, the commands you ran by hand in ChimeraX since your previous request (with their output) and any table you loaded are sent to that provider. Screenshots of the 3D view are shared only when the review-the-view option is enabled in Settings; a picture you attach to a request is sent with it.

Gemini's free tier is an evaluation tier, and Google may use your requests to improve its models. For unpublished work, use a local model through Ollama, or check the provider's data-handling terms before you paste a key: [Mistral](https://mistral.ai/terms), [Google](https://ai.google.dev/gemini-api/terms).

This website counts page visits with [GoatCounter](https://www.goatcounter.com/), which sets no cookies and keeps no profile of visitors. The Pellaeon program does not contact it.

## Reporting a problem

The **?** button in the panel has *Report a problem…*: it copies a report to the clipboard and opens a new [GitHub issue](https://github.com/tggr-lab/pellaeon/issues), empty, in your browser. The report has the Pellaeon and ChimeraX versions, the provider and model, and the last two turns of the chat with the commands that ran and their errors. Paths and web addresses are replaced; keys from Settings are not part of the report. Nothing is in the address of the page: paste the report, read it, and post it only if you are happy with it, since the chat itself may contain things you typed. *Copy report* puts the same text on the clipboard for an email, and *Copy chat* copies the whole conversation.

## Updating

ChimeraX edition: ChimeraX notes available bundle updates in **Tools ▸ More Tools…**; `toolshed update ChimeraX-Pellaeon` on the command line does the same thing. If you installed from GitHub, run that install line again and it fetches the newest release. Classic edition: unzip the new zip over the old folder; your settings and chats live elsewhere and are kept.

## Where things are stored

| | Windows | macOS | Linux |
|---|---|---|---|
| ChimeraX edition | `%LOCALAPPDATA%\UCSF\ChimeraX\Pellaeon\` | `~/Library/Application Support/ChimeraX/Pellaeon/` | `~/.local/share/ChimeraX/Pellaeon/` |
| Classic edition | `%LOCALAPPDATA%\Pellaeon-Classic\` | `~/Library/Application Support/Pellaeon-Classic/` | `~/.local/share/pellaeon-classic/` |

Chats are saved there as JSON, and `learned.json` holds the command corrections Pellaeon learns, each tied to the ChimeraX version it was learned under (Settings ▸ *Remember command fixes*; *view* lists them). Delete the folder to start clean.
