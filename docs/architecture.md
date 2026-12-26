# Architecture

Two front doors reach the same tools: an **MCP server** for agent clients, and a
**web chat** for the browser. Everything below the door is shared — one tool
registry, one set of services, one database.

`api/services/tool_bridge.py` derives the chat providers' function declarations
*from the FastMCP server's own tool registry*, so web chat exposes exactly what
MCP exposes, minus the four mutating `sync_*` tools. A tool added to the registry
reaches both surfaces; a tool added anywhere else reaches neither.

| Surface | Tools | Transport | Auth |
|---|---|---|---|
| MCP (agent clients) | **44** | stdio, or SSE over HTTP at `/mcp` | `MCPAuthMiddleware` on HTTP; none on stdio |
| Web chat (browser) | **40** | `POST /api/chat` | `authenticate_request`, 20 req/min |

## The two front doors

```mermaid
flowchart TB
    subgraph clients["Clients"]
        agent["Agent client<br/>Claude, Cursor, …"]
        browser["Browser<br/>frontend/"]
    end

    subgraph doors["Front doors"]
        stdio["stdio<br/>python -m dau_mcp.unified_mcp_server"]
        sse["SSE over HTTP<br/>mount /mcp + MCPAuthMiddleware"]
        chat["POST /api/chat<br/>api/routes/chat.py"]
    end

    subgraph shared["Shared below the door"]
        reg["FastMCP registry<br/>dau_mcp/unified_mcp_server.py<br/>44 tools"]
        bridge["tool_bridge<br/>declarations + dispatch<br/>minus 4 sync_* tools"]
        svc["Services<br/>faculty · staff · library · timetable<br/>calendar · scholar · document"]
        db[("PostgreSQL<br/>tsvector + GIN, pg_trgm fallback")]
    end

    agent --> stdio
    agent --> sse
    browser --> chat

    stdio --> reg
    sse --> reg
    chat --> bridge
    bridge -->|"declarations + dispatch"| reg
    reg --> svc
    svc --> db
```

An agent client calls a tool **directly**: it has already decided which one. Web
chat has to *choose* a tool first, so only that path carries a model, a system
prompt and a loop. `dispatch` calls the registry's `call_tool`, so a chat tool
call runs the same tool function, and the same `mcp_analytics` tracking, as an
MCP call.

## Access via MCP

```mermaid
sequenceDiagram
    participant C as Agent client
    participant M as Transport
    participant A as MCPAuthMiddleware
    participant T as Tool function
    participant S as Service
    participant D as PostgreSQL

    C->>M: list_tools
    M-->>C: 44 tool schemas

    C->>M: call_tool(name, args)

    alt SSE over HTTP
        M->>A: Authorization: Bearer <key>
        A->>D: SELECT by sha256(key), status Active
        D-->>A: email + role
        A->>A: set user_role_var, user_email_var, client_name_var
    else stdio
        Note over M: No middleware runs.<br/>user_role_var keeps its default "User".
    end

    M->>T: invoke
    T->>T: sync_faculty_data / sync_staff_data<br/>read user_role_var and may refuse
    T->>S: query
    S->>D: SQL
    D-->>S: rows
    S-->>T: result
    T-->>C: text
```

**The role travels in a contextvar.** `api/context.py` declares it with the
default `"User"`, and only `MCPAuthMiddleware` and the chat route ever set it.
**Over stdio nothing sets it**, so it stays `"User"` for the whole process.

The four `sync_*` tools are not gated alike:

| Tool | Reads `user_role_var` | Runs for a `"User"` caller |
|---|---|---|
| `sync_faculty_data` | yes | no — returns `Unauthorized` |
| `sync_staff_data` | yes | no — returns `Unauthorized` |
| `sync_academic_documents` | no | **yes**, on every transport |
| `sync_scholar_data` | no | **yes**, on every transport |

A key with any role can therefore start a document or scholar re-scrape over
`/mcp`, and a stdio process can start one with no key at all.

## Access via web chat

```mermaid
sequenceDiagram
    participant B as Browser
    participant R as POST /api/chat
    participant P as Provider (Gemini / OpenAI)
    participant X as tool_bridge.dispatch
    participant S as Services
    participant D as PostgreSQL

    B->>R: message + history + Bearer token
    R->>D: authenticate_request — dau_sk_ key, or Google ID token
    D-->>R: email + role
    R->>D: log to mcp_analytics

    opt message contains sync / scrape / reload / update database
        R->>S: faculty and/or staff scraper (worker thread)
        S->>D: replace directory rows
        R-->>B: sync summary — request ends here
    end

    R->>R: set user_role_var / user_email_var

    R->>S: resolve_caller (worker thread)
    S-->>R: CallerIdentity
    R->>R: build_system_instruction(caller context, campus time)

    loop up to MAX_TOOL_TURNS (8)
        R->>P: history + 40 tool declarations
        P-->>R: tool_calls, or final text
        alt the model asked for tools
            R->>X: dispatch(name, args)
            X->>S: service call
            S->>D: SQL
            D-->>S: rows
            S-->>X: result
            X-->>R: result appended to history
        else the model answered
            R-->>B: answer
        end
    end

    Note over R,P: Providers are tried in LLM_PROVIDER_ORDER.<br/>If every provider fails, a library query goes to<br/>the library fallback and anything else to the<br/>rule-based engine in fallback.py.
```

Four things in that route catch developers out:

- **Keyword sync runs before the role is read.** The `sync` / `scrape` /
  `reload` / `update database` check in `chat_endpoint` matches substrings of
  the lowercased message and runs the faculty and staff scrapers for any
  authenticated caller. `sync` alone matches inside words such as
  "asynchronous", which starts the full scrape.

- **Every blocking call goes to a worker thread** via `_run_blocking`, under a
  deadline. There is one uvicorn worker, so a hung database on the event loop
  would stall every concurrent request, not just the one that triggered it.
- **Campus time, not server time.** A naive `now()` in a UTC container is 5h30m
  off, which makes every "right now" answer confidently wrong.
- **Identity is an enhancement.** If `resolve_caller` fails the chat degrades to
  a bare caller and the chat still answers.

## Where things live

| Concern | File |
|---|---|
| MCP tool registry, all 44 tools | `dau_mcp/unified_mcp_server.py` |
| Per-domain tool definitions | `dau_mcp/*_mcp_server.py` |
| Declarations + dispatch for chat providers | `api/services/tool_bridge.py` |
| HTTP MCP authentication and role publication | `api/middleware/mcp_auth.py` |
| Web chat route, auth, provider order, fallbacks | `api/routes/chat.py` |
| System prompt and the Gemini tool loop | `api/services/gemini.py` |
| OpenAI-compatible provider | `api/services/openai_service.py` |
| Rule-based answers when no provider is reachable | `api/services/fallback.py` |
| Request-scoped role and email | `api/context.py` |
| Behavioural eval set | `evals/cases.yaml` |

## Document search

Document QA uses **PostgreSQL full-text search** — a term-based inverted index.
No embeddings, no vector similarity.

Documents are split into chunks at ingestion time; each chunk carries a
pre-computed `tsvector` (column `document_chunks.search_vector`). The GIN index
on that column turns a query like _"what is the grading policy"_ into an
inverted-index lookup — fast even over hundreds of thousands of chunks.

The search flow inside `api/services/document_service.py`:

1. **Parse** — `websearch_to_tsquery('english', query)` converts natural text
   into a `tsquery`. Understands Boolean operators (`OR`, `AND NOT`), quoted
   phrases (`"exact match"`), and English stemming.
2. **Match** — the `@@` operator checks each chunk's `tsvector` against the
   parsed query against the GIN index.
3. **Filter** — results are narrowed by collection, status = active, optional
   program/year, and defaults to latest year when no year is specified.
4. **Score** — `ts_rank()` ranks matches by how often the query terms occur;
   it ignores how close together they are.
   Top 8 chunks are returned with page-level citation metadata
   (`"Title, page 12 (url)"`).

Because it's lexical, a query for _"syllabus"_ matches chunks containing
_"syllabuses"_ (the English stemmer folds regular plurals) but not _"syllabi"_,
which the stemmer leaves as its own lexeme, and not _"course outline"_. A
concept phrased in different words from the query is not found. The `pg_trgm`
extension is installed, and document search does not use it.

```mermaid
flowchart LR
    subgraph ingestion["Ingestion"]
        pdf["PDF documents"] --> chunk["Split into chunks"]
        chunk --> tsvec["Generate tsvector<br/>(english stemmer)"]
        tsvec --> ginx[("GIN index<br/>search_vector")]
    end

    subgraph query_path["Query time"]
        q["user query"] --> parse["websearch_to_tsquery"]
        parse --> match["tsvector @@ tsquery<br/>(inverted-index lookup)"]
        match --> filter["collection · status · program · year"]
        filter --> score["ts_rank scoring"]
        score --> limit["top 8 + citation"]
    end
```

The two-table design (`documents` → `document_chunks`) means search results
always carry a precise page reference and source URL.
