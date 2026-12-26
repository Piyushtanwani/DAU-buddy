# Architecture

Two front doors reach the same tools: an **MCP server** for agent clients, and a
**web chat** for the browser. Everything below the door is shared — one tool
registry, one set of services, one database.

The registry is the part worth internalising. `api/services/tool_bridge.py`
derives the chat providers' function declarations *from the FastMCP server's own
tool registry*, so web chat exposes exactly what MCP exposes, minus the four
mutating `sync_*` tools. There is no second declaration list to keep in step.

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
    bridge -->|"reads the registry"| reg
    reg --> svc
    bridge -->|"dispatch"| svc
    svc --> db
```

An agent client calls a tool **directly**: it has already decided which one. Web
chat has to *choose* a tool first, which is why only that path carries a model,
a system prompt and a loop.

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
    T->>T: sync_* tools read user_role_var and may refuse
    T->>S: query
    S->>D: SQL
    D-->>S: rows
    S-->>T: result
    T-->>C: text
```

**The role travels in a contextvar, not an argument.** `api/context.py` declares
it with the default `"User"`, and only `MCPAuthMiddleware` and the chat route
ever set it. A `sync_*` tool reads it at call time and refuses a caller without
the privilege.

The consequence is worth stating plainly: **over stdio nothing sets the role**,
so it stays `"User"` for the whole process. Privileged tools are therefore
unavailable on that transport, which is the conservative direction to fail, but
it does mean stdio and HTTP are not interchangeable for administrative work.

## Access via web chat

```mermaid
sequenceDiagram
    participant B as Browser
    participant R as "POST /api/chat"
    participant P as Provider (Gemini / OpenAI)
    participant X as tool_bridge.dispatch
    participant S as Services
    participant D as PostgreSQL

    B->>R: message + history + Bearer token
    R->>D: authenticate_request — dau_sk_ key, or Google ID token
    D-->>R: email + role
    R->>D: log to mcp_analytics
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

    Note over R,P: Providers are tried in LLM_PROVIDER_ORDER.<br/>If every provider fails, the rule-based<br/>engine in fallback.py answers instead.
```

Three things in that loop catch developers out:

- **Every blocking call goes to a worker thread** via `_run_blocking`, under a
  deadline. There is one uvicorn worker, so a hung database on the event loop
  would stall every concurrent request, not just the one that triggered it.
- **Campus time, not server time.** A naive `now()` in a UTC container is 5h30m
  off, which makes every "right now" answer confidently wrong.
- **Identity is an enhancement.** If `resolve_caller` fails the chat degrades to
  a bare caller rather than returning an error.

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
4. **Score** — `ts_rank()` ranks matches by term frequency and proximity.
   Top 8 chunks are returned with page-level citation metadata
   (`"Title, page 12 (url)"`).

Because it's lexical, not semantic, a query for _"syllabus"_ will match chunks
containing _"syllabuses"_ or _"syllabi"_ (stemming works) but won't match
_"course outline"_. If broader recall is needed the path is either
`pg_trgm` fuzzy matching (already available in the database) or a vector
index — neither is wired up yet.

```mermaid
flowchart LR
    subgraph ingestion["Ingestion"]
        pdf["PDF documents"] --> chunk["Split into chunks"]
        chunk --> tsvec["Generate tsvector<br/>(english stemmer)"]
        tsvec --> ginx[("GIN index<br/>search_vector")]
    end

    subgraph query_path["Query time"]
        q["user query"] --> parse["websearch_to_tsquery"]
        parse --> match["tsvector @@ tsquery
(inverted-index lookup)"]
        match --> filter["collection · status · program · year"]
        filter --> score["ts_rank scoring"]
        score --> limit["top 8 + citation"]
    end
```

The two-table design (`documents` → `document_chunks`) means search results
always carry a precise page reference and source URL — no guesswork for the
consumer.
