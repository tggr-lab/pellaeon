# Tested models

Scores are from Pellaeon's own request sets, run through the real panel and checked by the program (the resulting ChimeraX state, the commands run, the cards shown). Local models ran on an RTX 4070 Super (12 GB). The 0.3.1 table below is from December 2026; older tables say which version they ran.

## Which model

| Want | Pick | Notes |
|---|---|---|
| Highest score in the feature comparison | ChatGPT `gpt-6-sol` | Plus/Pro subscription, sign in from Settings; about 10 s a request |
| Faster, same account | ChatGPT `gpt-6-luna` | about 7 s a request |
| Free, nothing to install | Gemini `gemini-flash-lite-latest` | free key; about 2 s a request. `gemini-4-hydrogen` scores about the same and sends about twice as many requests against the daily limit |
| Private, on a 12 GB GPU | Ollama `gemma4:12b` | runs on your computer |
| Private, faster | Ollama `qwen3.5:9b` | about 2.5 s a request; a few more mistakes on display and ligand requests |
| Private, smaller GPU | Ollama `gemma4:e4b` | more mistakes than `gemma4:12b` (table below) |
| Laptop without a large GPU | Ollama `granite4.1:3b` | experimental, about 2 GB; expect mistakes |

The ChatGPT sign-in also lists the gpt-6.1 and gpt-6.2 models; `gpt-6.1-terra` and `gpt-6.2-sol` are scored only on the questions with a computed answer. ChatGPT sometimes refuses a request as "possible biological risk" on ordinary structural biology, seen with SARS-CoV-2 spike and nanobody structures. That refusal comes from the provider; another model or provider handles the same request.

## Pellaeon 0.3.2 (December 2026)

0.3.2 fixes morphs, movies and a few command repairs (see the changelog); the table below is from 0.3.1. On 0.3.2, Gemini `gemini-flash-lite-latest` passed 139 of the 152 everyday requests, as on 0.3.1, and `gpt-6-luna` passed the 30-request check set twice. The local models were not rerun.

## Pellaeon 0.3.1 (December 2026)

Everyday requests: the 152 below, once per model (Luna twice). Measured questions: 27 questions about an open structure ("how many glycines in chain A", "closest approach of the ligand to Lys 48"), three repeats per model. The same sets were run on 0.3.0 for comparison.

| Model | Everyday 0.3.0 | Everyday 0.3.1 | Questions 0.3.1 | Notes |
|---|---|---|---|---|
| `gpt-6-luna` | 276/304 | 280/304 | 54/54 (two repeats) | |
| Gemini `gemini-flash-lite-latest` | | 139/152 | 26/27 (one repeat) | free key; about 2 s a request (median) |
| Gemini `gemini-4-hydrogen` | | 138/152 | 27/27 (one repeat) | free key; slower, it thinks before answering and makes about twice as many tool calls (each one a request against a free key's daily limit) |
| `gemma4:12b` | 128/152 | 130/152 | 78/81 | |
| `gemma4:e4b` | 98/152 | 104/152 | 73/81 | |
| `granite4.1:3b` | | 81/152 | 65/81 | experimental: about 2 GB, for a laptop without a large GPU; expect mistakes |

Two of the 152 checks were corrected between the runs. On the other 150 requests, 0.3.1 against 0.3.0: Luna +1, `gemma4:12b` +2, `gemma4:e4b` +5. Most of the gain for small models is on questions and on requests where Pellaeon now finishes the step itself (an assembly, "show only", a refused command repaired, a command offered with Apply). One run per model moves a few requests either way by chance, so differences of two or three requests are not meaningful.

How these were run: the everyday and question numbers are from the release candidate one fix before 0.3.1 (Apply then offered at most three commands; one Luna request lost its fourth command to that and passes with the release). Luna's questions ran on a build from the same day before the final review fixes; the two Gemini rows on an earlier build of 0.3.1. For `gemma4:12b`, nine everyday requests failed on a local timeout of the test setup and were run again. After these runs a few more fixes went in: "only their atoms while the rest stays in cartoon" no longer hides the cartoon, more spellings of model and residue lists are repaired (`#1,#2`, `:RET,:296`, `/A:296,113,:RET`, `#3/:RET`), and "residue 296" of an open chain is read as the structure's numbering. They were checked on Luna (the 30-request canary, the questions and the sequence set, all passed) and Flash-Lite (questions unchanged at 26/27), not on the full everyday set.

## Questions with a computed answer (Pellaeon 0.3.0)

Questions whose answer is a number or a sequence letter: counts, distances, residue numbering, base pairs, B-factors, positions in a typed sequence, and finding a structure in the PDB. Pellaeon computes these with its own tools; the score says whether the model called the tool and reported its value. Written during development, so they measure regression, not an unseen benchmark.

| Model | 27 questions on open structures | 6 sequence questions | Sessions per question |
|---|---|---|---|
| `gpt-6-luna` | 81/81 | 18/18 | 3 |
| `gpt-6.1-terra` | 80/81 | 18/18 | 3 |
| `gpt-6.2-sol` | 78/81 | 18/18 | 3 |
| `gemini-4-hydrogen` | 27/27 | 6/6 | 1 |
| `gemma4:12b` | 20/27 | 5/6 | 1 |

- Every miss of the three ChatGPT models is one question: asked to open an archaeal tRNA, the model opened a correct entry of its own choice instead of asking which one.
- `gemini-4-hydrogen`: the 6 sequence questions ran on a pre-release build of 0.3.0, the 27 on the release.
- `gemma4:12b`: of its 8 misses, 5 said it could not be done, 2 gave a value without calling the tool, and 1 kept trying commands that do not exist.

## Scores (Pellaeon 0.2.8, October 2026)

| Model | Everyday requests (152 × 3) | ChimeraX features (31 × 3) | Feature comparison (19 × 2) | Time per request |
|---|---|---|---|---|
| `gpt-6-sol` | | | 35/38 | 11 s |
| `gpt-6-luna` | | | 30/38 | 8 s |
| `ministral-8b-latest` | 376/456 | 69/93 | | 3 s |
| `gemini-flash-lite-latest` | | 28/31 (one repeat) | 29/38 | 3 s |
| `gemma4:12b` | 383/456 | 80/93 | 21/38 | 5 s |
| `qwen3.5:9b` | 357/456 | | | 2.5 s |

- **Everyday requests:** 152 requests mined from RBVI tutorials, the chimerax-users list and courses (open, colour, select, measure, label, compare, save). Used during development, so these scores are tuned.
- **ChimeraX features:** 31 requests covering the [ChimeraX feature highlights](https://www.rbvi.ucsf.edu/chimerax/features.html) (maps, morphs, glycans, symmetry, membranes, MD, ...); three repeats per model, one for Gemini.
- **Feature comparison:** 19 of the harder feature requests (map fitting, membrane orientation, palettes, worms, sequence, rotamers), run twice per model.
- Time is the median per request, from the same runs. A blank cell means that set was not run on that model.
- Differences of a few requests between runs are noise: two runs of the same code differ by up to 7 of 152.

**Precise requests (32, Pellaeon 0.2.8, one repeat):** chain scopes, gaps, insertion codes, signed numbering, conditionals, preservation. `gpt-6-sol`, `gpt-6-luna`, `claude-sonnet-5.5` and `gemini-flash-lite` 32/32; `gemma4:12b` 31/32; `claude-haiku-4.5` 30/32; `ministral-8b` 28/32. Median response latency: Mistral 1.9 s, Gemini 2.1 s, Haiku 3.1 s, Sonnet 5.5 3.6 s, gemma 4.2 s, luna 5.1 s, sol 8.5 s. These 32 requests were used during development, so the scores measure regression, not an unseen benchmark.

## Free-tier limits

As seen on new free accounts in September 2026; providers change them, and paid accounts differ.

| Provider | Free allowance | In practice |
|---|---|---|
| Mistral | about 190 requests a minute | no limit reached in any run then; in December 2026 a key without a paid plan was refused |
| Gemini Flash-Lite | 15 a minute, plus a daily cap | enough for one person; a long run can hit the daily cap |
| Gemini Flash | 5 a minute | not usable: every miss was a rate limit |
| Groq | 7,000 to 8,000 input tokens a minute | not usable: about one request a minute |
| OpenRouter `openrouter/free` | 50 requests a day | about a dozen questions |

One question is two to four requests of a few thousand tokens each (the state of your structures and the tool definitions travel with it).

## Local models

Basic set of 38 requests, Pellaeon 0.2.0, September 2026. Larger did not mean better on this card: the 20B models spill out of 12 GB and slow down.

| Model | Basic set | Time | Notes |
|---|---|---|---|
| `qwen3:8b` | 38/38 | 3 s | |
| `qwen3:4b` | 37/38 | 20 s | 2.5 GB, the smallest that works |
| `gemma4:12b` | 37/38 | 8 s | the default; vision |
| `gemma4:e4b` | 37/38 | 5 s | vision, fits small cards |
| `granite4.1:8b` | 37/38 | 5 s | |
| `qwen3:14b` | 36/38 | 8 s | |
| `gpt-oss:20b` | 36/38 | 15 s | spills out of 12 GB |
| `ministral-3:3b` | 34/38 | 2 s | 3 GB; vision |
| `llama3.1:8b` | 33/38 | | |

Below 30/38 and not recommended: `command-r7b`, `cogito:8b`, `granite4:1b`, `qwen2.5:3b`, `granite4:micro`, `mistral-nemo:12b`, `lfm2.5:8b`, `llama3.2:3b`, `llama3-groq-tool-use:8b`, `granite3.3:2b`, `smollm2:1.7b`, `nemotron-mini:4b`. No tool calling, so unusable: `gemma3:12b`, `falcon3:3b`, `exaone3.5:2.4b`.

Ollama keeps the previous model loaded for a few minutes; on a full card the new one runs on the CPU until the old one unloads.


