# OCR and LLM extraction

`text` is the main extraction path. `ocr` and `llm` write the same staging tables under their own
`extract_method`, so they can be compared. They are for files the text method doubted and for
measuring how good they are (decisions 37 to 40). Commands are written as `crp ...`; in Docker put
`docker compose run --rm` in front.

```
uv sync --extra ocr --extra anthropic   # only what you use; text needs neither (Docker image has both)
crp extract --method ocr                    # files whose text status is partial/suspect/failed
crp extract --method ocr --force --agency potter_tx --dpi 300
crp extract --method llm --only-suspect     # same selection, with a model
crp extract --method llm --pages 1-3,7 --limit-pages 20
```

## OCR

Renders each page at `--dpi` (default 300), reads word boxes with tesseract (needs the `tesseract`
program and `pdftoppm` from poppler on PATH) and parses them with the same layout profiles as the
text method. It reads every page, not only scanned ones. Status is `files.ocr_status` with
`ocr_reason`; seconds per page are in `ocr_pages`.

## LLM

Sends a page's text lines (30 per call) to a model, or a page image if the page has no text and
the model can read images. It keeps only rows it can find on one printed line of the page (check
number, amount and date together). The printed total is never taken from the model. Status is
`files.llm_status` / `llm_reason`; every call is in `llm_calls`. A file whose pages were not all
read is `partial` ("sampled 3 of 28 pages", "2 pages unread: model cannot read images").

`--pages` picks pages of each file. `--limit-pages N` stops the whole run after N pages. The
summary line shows provider, model, calls and tokens, and cost if you set the prices.

A real test: `llama3.2:3b` on one Potter County page kept 10 rows and rejected 8 in the grounding
check. A 3B model on a CPU is not accurate enough to rely on; use it to try the plumbing.

## Providers

Set in `.env` (every variable is in `.env.example`):

```
LLM_PROVIDER=ollama          # anthropic | ollama | openai
LLM_MODEL=llama3.2:3b        # required for llm runs, no default
```

- `ollama`: a local server, default `http://localhost:11434`; set `LLM_BASE_URL` for another
  address. No key. Vision is off unless `LLM_VISION=true` for a model that reads images. A
  CPU-only model can take minutes per call: sample with `--pages` and `--limit-pages` first, and
  raise `LLM_TIMEOUT_SECONDS` if needed.
- `openai`: `LLM_API_KEY` (or `OPENAI_API_KEY`). `LLM_BASE_URL` can point at any OpenAI-style
  server.
- `anthropic`: needs `uv sync --extra anthropic`; `LLM_API_KEY` (or `ANTHROPIC_API_KEY`).

Other variables: `LLM_MAX_TOKENS` (2048), `LLM_NUM_CTX` (ollama only, 8192), `LLM_IMAGE_DPI` (150),
`LLM_TIMEOUT_SECONDS` (900), and `LLM_PRICE_IN_PER_MTOK` / `LLM_PRICE_OUT_PER_MTOK` for a cost
figure (blank means none; prices are never built in, decision 41).

## Ollama with Docker

Ollama stays on the host: `ollama serve`, `ollama pull llama3.2:3b`, `LLM_MODEL=llama3.2:3b` in
`.env`. Inside the container `localhost` is the container, so with the ollama provider and no
`LLM_BASE_URL` the container uses `CRP_OLLAMA_URL`, which compose sets to
`http://host.docker.internal:11434`. Docker Desktop provides that name; compose adds it on Linux.
`LLM_BASE_URL` wins when set. `anthropic` and `openai` never use `CRP_OLLAMA_URL`
(decision 77).
