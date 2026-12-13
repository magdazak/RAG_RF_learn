## Chat-like Responses - Suggestions and Plan (without LangChain first)

> Status: **In progress** · Context: `POST /api/v1/query` on the `product_ast` (RF) collection
> Related: [LangChain_Integration_Plan.md](LangChain_plan/LangChain_Integration_Plan.md),
> [RF_collection_plan.md](../work_private/RF_collection_plan.md) (§9.7)

---

### 1. Problem

A query such as "What are the keywords to restart Net" (`collection_name=product_ast`,
`project=net`, `type=keyword`) returns a correct-ish but raw response:

- Plain-text answer, no fixed structure.
- Large `sources` objects (full chunk text, duplicated `heading` / `metadata.heading`).
- Latency of ~18 s with no feedback until the whole answer is ready.
- No conversation context (each request is stateless).
- The endpoint accepts form data only.

**Decision:** a "nicer, chat-like" output is mainly a **prompt + presentation** problem.
LangChain is **not required** as the base for it.

---

### 1a. Overview workflow

General view of the request flow after Steps 1-4 (LangChain-free), in three charts: a basic overview first, then two detailed charts.

**Basic overview**

```mermaid
flowchart LR
    Q["User asks a question"] --> R["Find matching RF chunks<br/>(keyword search + vector search)"]
    R --> A["LLM writes the answer<br/>from those chunks"]
    A --> O["Answer + sources<br/>returned to the user"]
    O -. "follow-up question" .-> Q
```

**Chart 1 - Question preparation and retrieval**

```mermaid
flowchart LR
    U["Client question<br/>(+ optional session_id)"] --> EP["POST /api/v1/query/json<br/>or /query/stream"]
    EP --> H{"session_id given and<br/>history exists?"}
    H -- yes --> RW["rewrite_question()<br/>LLM, temperature 0"]
    H -- no --> SQ["Standalone question"]
    RW --> SQ

    SQ --> VS["Vector search<br/>(Chroma, L2)"]
    SQ --> LX["Lexical name match<br/>+ synonym expansion"]
    VS --> RRF["Reciprocal rank fusion<br/>score 0-1, match = vector / lexical / both"]
    LX --> RRF

    RRF --> CTX["Top chunks as context<br/>+ compact sources"]
    CTX --> PR{"Chunk type?"}
    PR -- "keyword / testcase /<br/>locator / python_keyword" --> RFP["RF_SYSTEM_PROMPT"]
    PR -- "other (docs)" --> DP["Default docs prompt"]
```

**Chart 2 - Generation, delivery and memory**

```mermaid
flowchart LR
    P["Prompt<br/>(RF_SYSTEM_PROMPT or docs prompt)"] --> GEN["Ollama generate<br/>temperature 0"]

    GEN --> OUT{"Delivery"}
    OUT -- "/query/json, /query" --> RESP["Full JSON response<br/>answer + sources + session_id"]
    OUT -- "/query/stream" --> SSE["SSE events<br/>meta -> token ... -> done"]

    RESP --> MEM["Save turn to session memory<br/>(last 6 turns, 2 h TTL)"]
    SSE --> MEM
    MEM -. "next turn with same session_id" .-> H["Question preparation<br/>(chart 1)"]
```

**Reading the charts:**
- Chart 1 ends with the prompt choice; chart 2 starts from that prompt.
- Without `session_id` the flow is stateless: skip the rewrite and the memory step.
- Retrieval runs before the first streamed event, so retrieval errors are still normal HTTP errors.
- The turn is stored only after the full answer exists.

---

### 2. Observations from the sample response

1. **Answer quality**
   - `Stop Net`, `Start Net services`, `Restart services and relogin` are relevant.
   - `Net_TopMenu.click application logo` is **not** a restart keyword; it was listed because it
     appeared in the `Clean database` chunk. The prompt does not force the LLM to list only keywords
     that perform the action.
2. **Source ordering**
   - First hits have `distance: null` and `"match": "lexical"` → lexical hits are placed
     before vector hits, so the order is not by relevance.
   - Vector distances ~275–286 look like L2 distance on unnormalized vectors, not cosine.
     Check the collection's distance metric (`hnsw:space`) separately.
3. **Request format**
   - Form-encoded input is awkward for chat clients; a JSON body is preferable.

---

### 3. Plan (ordered by effort)

#### ✅ Step 1 - Better prompt 
- Add optional `system_prompt` / `prompt_template` parameter to `query_and_generate`
  (default = current behaviour, so `product_docs` is unaffected; see RF plan §9.7).
- RF prompt rules:
  - List keyword names **exactly** as in the context.
  - One-line purpose + source file per keyword.
  - Do not include keywords that do not perform the requested action.
  - If nothing matches, say so.
- Ask for Markdown with a fixed structure:
  1. Short answer
  2. Bullet list: `` `Keyword` (`file`) – purpose ``
  3. Related (optional)

---

#### ✅ Step 2 - Clean response model 
- Return structured sources (`RobotKeywordResult`): `name`, `type`, `source_file`, `args` (list),
  `score`, `snippet` (trimmed text).
- Remove duplicated `heading` / `metadata.heading`; keep full text only behind an option
  (e.g. `include_text=true`).
- Fix ordering: sort merged lexical + vector hits consistently (e.g. reciprocal rank fusion) and
  always provide a score.
- Accept a JSON body in addition to form data.

#### 3a. Implementation status of Steps 1 & 2 - tested 2026-11-14

> Before Step 4, the quick fixes 1 and 2 below are done first (see "Follow-up fixes" at the end of this section).

**Implemented**
- `src/rag/vectorstore.py`: `system_prompt` parameter on `query_and_generate`; `RF_SYSTEM_PROMPT` is used
  automatically when retrieved chunks are keyword/testcase/locator/python_keyword (docs prompt unchanged).
- `src/api/models.py`: `SourceInfo` (name, type, project, source_file, args[], tags[], score, match, snippet,
  optional text), `QueryRequest`, `QueryResponse.sources: List[SourceInfo]`.
- `src/api/routes/query.py`: shared `_run_query`, compact sources, `include_text` option,
  new `POST /api/v1/query/json` (JSON body). Form endpoint `POST /api/v1/query` kept.

**Tested** (`product_ast`, `project=net`, `type=keyword`, "keywords to restart Net")

| Check | Result |
|---|---|
| `POST /query/json` | ✅ works, ~12 s |
| `POST /query` (form) | ✅ works, ~10 s |
| Compact sources (no duplicated heading/metadata, args as list, 300-char snippet) | ✅ |
| `click application logo` no longer listed as a restart keyword | ✅ |
| Answer lists real restart keywords (`Stop Net`, `Start Net services`) | ✅ |

**Remaining problems found**
1. **Prompt compliance is only partial** (llama3.1:8b): output format varies between runs (once with
   Answer/Related sections, once just two bold lines); literal "(file)" placeholder printed in one run;
   argument text (`timeout=5 min`) merged into the keyword name; in one run the file was attributed wrongly
   (`Stop Net` → `Net_Common` instead of `NetShare`); "Related" sometimes includes loosely related items.
   → Options: stronger/shorter prompt with a concrete example, `temperature=0` via `options`, bigger model.
2. **Source ordering unchanged**: lexical hits (`score: null`) are still first and are weakly relevant
   (`Log in after Net restart`, wildfly config keyword), while the keywords that actually answer
   (`Stop Net`, `Start Net services`) are not in `sources` at all - they only appear inside other chunks' bodies.
   → Needs ranking work (e.g. rank fusion) and/or better lexical scoring (name match on `restart` + `Net` ranks
   `Stop`/`Start Net services` lower than keywords containing "restart" in the name).
3. **Distances ~275–312** still look like L2 on unnormalized vectors; `hnsw:space` not yet checked.

**Follow-up fixes (2026-12-06)**
- ✅ Fix 1 - prompt: concrete (made-up) example, explicit "no arguments / no placeholder" rules, `temperature=0`.
  Two test runs gave the identical Answer/Keywords/Related layout, real file names, no "(file)" placeholder, no
  argument text in names.
- ✅ Fix 2 - ranking: vector and lexical hits are merged with reciprocal rank fusion. `sources[].score` is now a
  0-1 relevance (higher = better) and is always set; raw vector `distance` is a separate field (null for name-only
  hits); `match` is `vector` / `lexical` / `both`. Lexical name matching now uses substring (not prefix) matching,
  so "Net" also matches names containing a longer product word.
- ⚠️ Still open: `Stop Net` / `Start Net services` are not in `sources` (their names don't contain "restart", so
  neither method retrieves them; the LLM finds them in other chunks' bodies). Ideas: query expansion with
  synonyms (restart -> stop/start), or boost chunks referenced from top hits. When only vector hits exist,
  score is purely rank-based (top = 1.0), not an absolute confidence.
- ✅ Retrieval gap fixed (2026-12-13): deterministic synonym expansion (`_SYNONYM_GROUPS`, `_expand_word()` in
  `src/rag/vectorstore.py`) on the lexical name match only (no extra LLM call). "restart" now also matches names
  containing "stop" / "start". Re-tested "keywords to restart Net": `Stop Net` and `Start Net services` are now in
  `sources` (match `lexical`), next to `Start Net and log in`, `Log in after Net restart` (`both`) and
  `Clean database` (`vector`).
- ✅ Fix 3 checked (2026-12-13): the collection config is empty (`{}`), so Chroma uses its default metric, L2.
  This explains distances ~275-312. Changing it means recreating the collection with `hnsw:space=cosine` - not done yet.

<details>
<summary>ℹ️  Why a cosine rebuild is useful</summary>

  - L2 depends on vector length as well as direction; text embeddings are usually compared by direction (angle),
    and cosine is the standard metric for that.
  - With cosine, `distance` has a known range (0 = same direction, up to 2), so raw values are easier to read and compare.

  **Why it is not urgent**
  - RRF uses only rank positions, not raw distances. The metric therefore changes only the order of vector hits, and only
    when the embeddings are not normalized. For normalized vectors, L2 and cosine rank the same.
  - The displayed `score` is already a rank-based 0-1 value and does not depend on the metric.

  **Correction:** `hnsw:space` is fixed at collection creation, so the collection must be recreated. Re-embedding is
  probably **not** needed: read the stored vectors (`get(include=["embeddings"])`) and upsert them into the new cosine
  collection, as long as the same embedding model is used. Re-embedding is only needed if the model changes or the
  vectors were never stored.

</details>

**Next:** 
1. ~~Step 3 (streaming)~~ done, 
2. Step 5 (chat UI; step 4 is implemented) - can use `/query/stream`, ⚠️TODO ⚠️
3. cosine collection rebuild when convenient (see Fix 3).

---

#### ✅ Step 3 - Streaming (2026-12-13)

**Why streaming is useful:** a full answer takes ~10-20 s to generate, and without streaming the client sees nothing
until the last token is ready. With streaming the sources arrive immediately and the answer text appears word by word
while the LLM is still writing, as in common chat apps. Total time is the same, but the *perceived* wait drops from
~10-20 s to only the retrieval time (a few seconds, not measured) until the first visible output. It also lets a client show the sources first, and cancel a
long or wrong answer early.

- `src/rag/vectorstore.py`: prompt building moved into `build_prompt()` (shared with `query_and_generate`, behaviour
  unchanged); new `stream_answer()` wraps `ollama.generate(stream=True)` and yields tokens.
- `src/api/routes/query.py`: new `POST /api/v1/query/stream` (JSON body = `QueryRequest`), Server-Sent Events:
  - `meta` - `{session_id, rewritten_question, sources}` (sent first, before any token)
  - `token` - `{text}` (repeated)
  - `done` - `{processing_time, used_web_search}`
  - `error` - `{detail}` (only if generation fails after the stream started)
- Retrieval errors (unknown collection, Ollama down) are still normal HTTP errors, because retrieval runs before the
  stream starts (shared `_to_http_error()`). The chat turn is stored only after the full answer was generated.
- **Tested:** `meta` event with sources arrives first, then `token` events (`curl -N`). Not yet tested: a follow-up
  with `session_id` over the stream, and an error mid-stream.
- Note: the `rewrite_question` LLM call for follow-ups still runs before the first event (~+5-10 s).

Example:
```powershell
curl.exe -N -X POST http://localhost:8000/api/v1/query/stream -H "Content-Type: application/json" --data-binary "@q.json"
```

---

#### ✅ Step 4 - Simple chat memory
- Optional `session_id` on `POST /query` (form) and `POST /query/json`; echoed in the response.
- `src/api/dependencies.py`: in-memory store, last 6 turns per session, 2 h idle TTL, max 500 sessions.
- `src/rag/vectorstore.py`: `rewrite_question()` - one extra LLM call (temperature 0) that turns a follow-up into a
  standalone question; falls back to the original on any failure. Skipped when the session has no history.
- Response has `rewritten_question` (only set when it differs from the question) for debugging.
- `DELETE /api/v1/query/session/{session_id}` clears a session.
- Without `session_id` behaviour is unchanged (stateless).

**Tested** (2 turns, `product_ast`, `project=net`, `type=keyword`): 
- session is kept, follow-up "and which of them only stops it?" was rewritten to "Which of the keywords only stops Net?", 
- delete works
- Costs one extra LLM call per follow-up (~+5-10 s).

**Open:** 
- the follow-up answer was poor because retrieval for "stops" did not return `Stop Net` (same gap as the
**open item in 3a**: no synonym/query expansion). 
- Memory itself works; retrieval is the bottleneck.
- Only the question and answer text are stored - not the sources.

**Fix (2026-12-06): "arguments of 'Stop Net'" returned "No matching keyword found"**
- Cause: retrieval, not the LLM. The follow-up was rewritten correctly, but the name match needed ALL meaningful
  words of the question to be in the keyword name ("parameters", "arguments", "needed" broke it), so the `Stop Net`
  chunk was not in the context.
- Fix: `_lexical_name_matches` now also matches when the full keyword name appears in the question (exact-name
  hits rank first). `RF_SYSTEM_PROMPT` got a rule for questions about one named keyword (describe its
  `[Arguments]` / `[Documentation]`, or say it takes no arguments).
- Re-tested: "The `Stop Net` keyword takes no arguments." with `Stop Net` in `sources`.
- Limit: this only helps when the question names the keyword. Vague questions still depend on vector search.

<details>
<summary>How to test the chat without UI?</summary>

Reuse the same `session_id` for every turn of one conversation.

**1. Swagger UI (easiest)** - open `http://localhost:8000/docs`, use `POST /api/v1/query/json` and enter the same
`session_id` in each request body:

```json
{"question": "What are the keywords to restart Net", "collection_name": "product_ast", "project": "net", "type": "keyword", "session_id": "my-chat"}
```

Then the follow-up with the same `session_id`:

```json
{"question": "and which of them only stops it?", "collection_name": "product_ast", "project": "net", "type": "keyword", "session_id": "my-chat"}
```

Check `rewritten_question` in the response to see what was actually searched.

**2. PowerShell**

```powershell
$u = 'http://localhost:8000/api/v1/query/json'
function Ask($q) {
  $body = @{question=$q; collection_name='product_ast'; project='net'; type='keyword'; session_id='my-chat'} | ConvertTo-Json
  $r = Invoke-RestMethod -Method Post -Uri $u -ContentType 'application/json' -Body $body -TimeoutSec 180
  "rewritten: $($r.rewritten_question)"
  $r.answer
}
Ask 'What are the keywords to restart Net'
Ask 'and which of them only stops it?'
```

Reset the conversation:

```powershell
Invoke-RestMethod -Method Delete -Uri 'http://localhost:8000/api/v1/query/session/my-chat'
```

**3. Terminal chat loop** (reuses `Ask` from option 2; empty line quits)

```powershell
while ($true) {
  $q = Read-Host 'You'
  if (-not $q) { break }
  Ask $q
}
```
> Note: this option can be tested with `chat_cli.py` (from the repo root)

**Notes**
- Each follow-up takes ~20 s (one extra LLM call for the rewrite).
- The first turn of a session has no rewrite, so `rewritten_question` is null.
- Sessions are in memory: a server restart clears them, and so does the `DELETE` call.
- Do not paste real product names into saved logs or docs; mask them first.

</details>

---

#### Step 5 - Chat UI (optional)
- Small Streamlit or Gradio page calling the API (streaming + sources panel). No LangChain needed.

---

### 4. When LangChain becomes worth it

- Agent routing (LLM chooses between keyword search, test search, web search tools).
- Multi-query retrieval or re-ranking across several collections.
- Preference for maintained memory/streaming building blocks over custom code.

**Risks that still apply** (see LangChain plan §6): metadata `where` filters, scores dropped by
`create_retrieval_chain`, MMR being the wrong default for exact keyword lookup. The existing hybrid
lexical + vector search with `where` filters is custom behaviour LangChain would make harder.

---

### 5. Recommendation

1. Do **Steps 1 and 2** now.
2. Add **Step 3** if latency is annoying, **Step 4** if real multi-turn chat is wanted.
3. Revisit LangChain only for agent-style needs.

### 6. Acceptance criteria

- Answers list only keywords that perform the requested action, in a consistent Markdown format.
- `sources` are compact, ordered by relevance, always with a score.
- `product_docs` queries behave as before (defaults unchanged).
- (Optional) tokens stream to the client; follow-up questions work via `session_id`.

### 7. Files likely affected

| File | Change |
|---|---|
| `src/rag/vectorstore.py` | `system_prompt` parameter; hybrid result ordering/scores |
| `src/api/routes/query.py` | JSON body support, structured sources, streaming, `session_id` |
| `src/api/models.py` | `RobotKeywordResult`, updated query request/response models |
| `src/api/dependencies.py` | in-memory chat session store (Step 4) |

---

<details>
<summary><strong>ℹ️  Glossary</strong></summary>

#### Reciprocal rank fusion (RRF)

**What it is:** a way to merge several ranked lists into one ranking. Only the rank position of each hit is used,
not its raw score, so lists with incomparable scales can be combined (here: Chroma vector distances and lexical name matches).

**Where:** `_fuse_rankings()` in `src/rag/vectorstore.py`, constant `RRF_K = 60`.

**How it works:**
1. Each list is ranked from best to worst (rank `r` starts at 1).
2. A hit at rank `r` in a list adds `1 / (RRF_K + r)` to its score.
3. A chunk found by several methods gets the sum of its contributions and is marked `match = "both"`.
4. The total is normalized to 0-1 by dividing by the best possible score (`2 / (RRF_K + 1)` when lexical hits exist,
   otherwise `1 / (RRF_K + 1)`). Rank 1 in both lists gives `1.0`.
5. Hits are sorted by score and cut to `n_results`.

**Example** (lexical hits present): rank 1 only in the vector list gives `0.5`; rank 1 in both lists gives `1.0`;
rank 3 only in the lexical list gives about `0.4`.

**Effect of `RRF_K`:** a higher value makes rank position matter less (rank 1 and rank 5 score closer together);
a lower value favours the top positions more strongly. `60` is the common default from the original RRF paper.

**Why it is used here:**
- Vector distances (L2, unnormalized) and lexical matches (no distance) cannot be compared directly.
- A chunk that is found by both methods is ranked first without any manual weighting.
- It fixes the earlier ordering problem where lexical hits were always listed first.

**Limits:**
- The score is relative to the result list, not an absolute confidence. If only one method returns hits, the top hit still gets `1.0`.
- RRF ignores how far apart the scores are; a very confident vector hit at rank 2 counts the same as a weak one at rank 2.

#### Pydantic `BaseModel`

Base class that validates input data against its type hints and serializes it to JSON. Used in `src/api/models.py` (`SourceInfo`, `QueryRequest`, `QueryResponse`).

#### `Field(...)`

Pydantic field metadata: constraints (`min_length`, `ge`, `le`, `max_length`) and descriptions shown in the API docs. `...` means the field is required. Example: `Field(..., min_length=1)`.

#### `default_factory`

Callable that creates a new default value for each instance, e.g. `Field(default_factory=list)`. Avoids sharing one mutable default list between instances.

#### `Form(...)`

FastAPI parameter that reads a value from a form-encoded request body instead of JSON. `...` means required. Used by `POST /api/v1/query`.

#### Singleton (module-level cache)

One shared object created once at module level and reused on every call. Example: `_chroma_client` in `src/api/dependencies.py`, created on first use by `get_chroma_client()`.

#### `deque(maxlen=N)`

Double-ended queue with a fixed maximum size. When full, appending drops the oldest item automatically. Used to keep the last 6 chat turns per session.

#### `Literal[...]`

Type hint that restricts a value to a fixed set of literal values. FastAPI rejects other values. Used for the `type` and `project` filters.

#### `# noqa`

Inline comment that tells the linter to ignore warnings on that line, optionally for a specific rule. Example: `except Exception:  # noqa: BLE001` in `dependencies.py`.

#### TTL (time to live)

Time after which stored data expires and is removed. Used for background jobs (24 h) and idle chat sessions (2 h of inactivity).

#### Upsert

Single operation that inserts a record or replaces it if the id already exists. ChromaDB `collection.upsert()` is used in `build_vectorstore()`, so re-processing the same document overwrites its chunks.

#### L2 distance vs cosine (`hnsw:space`)

L2 is the straight-line (Euclidean) distance between two vectors; cosine measures the angle between them. `hnsw:space` sets the metric of a ChromaDB collection's index. The current collection uses the default (L2). Changing it requires recreating the collection and re-embedding all chunks (Fix 3).

#### `temperature`

LLM sampling parameter that controls randomness of the output. `0` gives the most deterministic answer. Used for the question rewrite and the answer generation.

</details>
