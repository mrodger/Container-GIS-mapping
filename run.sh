#!/bin/bash
# run.sh — Drone demo: GIS analyst builds mapping container + GPT-5 peer review
#
# What this does:
# 1. Dispatches a drone task running as GIS analyst (Claude Sonnet)
# 2. The analyst builds a self-contained Leaflet mapping container with GPT-5.4-mini
# 3. Then builds a GPT-5 peer review container that audits everything
# 4. Collects findings into a final report
#
# Prerequisites:
# - Drone running (see RUNBOOK.md for setup)
# - OPENAI_API_KEY set in environment or ~/.secrets.env
# - Docker socket accessible from drone container

set -euo pipefail

DRONE_URL="${DRONE_URL:-http://127.0.0.1:3010}"
DEMO_DIR="$(cd "$(dirname "$0")" && pwd)"

# Source secrets — the calling persona knows them, the drone doesn't
source ~/.secrets.env 2>/dev/null

if [ -z "${OPENAI_API_KEY:-}" ]; then
  echo "ERROR: OPENAI_API_KEY not set in ~/.secrets.env"
  exit 1
fi

echo "Submitting GIS mapping demo to Drone..."
echo ""

# ─── Option 2: Host-side secrets file ─────────────────────────────────────────
# Write API keys to a file in the drone workspace. The drone orchestrator never
# reads this file — it just passes --env-file to docker run commands.
# The scrubber in server.js catches any keys that leak into output.

WORKSPACE_DIR="${DRONE_WORKSPACE:-$HOME/projects/drone/workspace}"
mkdir -p "$WORKSPACE_DIR"
SECRETS_FILE="$WORKSPACE_DIR/.demo-secrets"

# Workspace is owned by drone container user — write secrets via docker exec
docker exec -i drone-agent tee /workspace/.demo-secrets > /dev/null <<SECRETS
OPENAI_API_KEY=$OPENAI_API_KEY
OPENAI_MODEL=gpt-5.4-mini
SECRETS

docker exec drone-agent chmod 600 /workspace/.demo-secrets
echo "Secrets written to /workspace/.demo-secrets (drone will pass as --env-file, never read)"

# Copy reference files into drone workspace so the agent can read them
docker exec drone-agent mkdir -p /workspace/reference
docker cp "$DEMO_DIR/reference/fish_map_template.html" drone-agent:/workspace/reference/
docker cp "$DEMO_DIR/reference/tools.py"               drone-agent:/workspace/reference/
docker cp "$DEMO_DIR/reference/agent.py"               drone-agent:/workspace/reference/
echo "Reference files copied to /workspace/reference/"
echo ""

# ─── Task Payload ──────────────────────────────────────────────────────────────

INSTRUCTIONS=$(cat <<'INST'
You are Claude Sonnet orchestrating a multi-agent GIS demo. You will:
1. Generate Python code directly (Phase 1)
2. Orchestrate container builds and runtime (Phases 0-3)
3. Use Claude API to generate code, GPT-5.4-mini for chat, GPT-5.4-mini for peer review

Execute these four phases in order.

## HEARTBEAT — every turn

At the start of every turn, before doing anything else, write `/workspace/<taskId>/STATUS.md` with:
```
Phase: <current phase name>
Turn: <approximate turn number>
Last: <one-line summary of last completed action>
Next: <one-line summary of next planned action>
Blockers: <none | description>
```
Replace `<taskId>` with the actual task ID from your working directory path. This is mandatory — skip nothing else to do it.

---

## PHASE 0 — Clean & Start PostGIS

First, clean up any containers from previous runs:

```bash
docker rm -f gis-postgis gis-mapping-demo gis-peer-review 2>/dev/null || true
```

Then spin up a fresh PostGIS container for spatial data storage:

```bash
docker run -d --name gis-postgis \
  -p 5433:5432 \
  -e POSTGRES_DB=gisdata \
  -e POSTGRES_USER=gis \
  -e POSTGRES_PASSWORD=gisdemo \
  postgis/postgis:16-3.4
```

Wait for it to be ready:
```bash
for i in $(seq 1 30); do
  docker exec gis-postgis pg_isready -U gis -d gisdata && break
  sleep 1
done
```

Initialise the schema:
```bash
docker exec gis-postgis psql -U gis -d gisdata -c "
CREATE EXTENSION IF NOT EXISTS postgis;
CREATE TABLE IF NOT EXISTS fish_records (
  id SERIAL PRIMARY KEY,
  species TEXT NOT NULL,
  lat DOUBLE PRECISION,
  lon DOUBLE PRECISION,
  locality TEXT,
  recorded_date TEXT,
  source TEXT DEFAULT 'gbif',
  geom GEOMETRY(Point, 4326),
  created_at TIMESTAMPTZ DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_fish_geom ON fish_records USING GIST(geom);
CREATE INDEX IF NOT EXISTS idx_fish_species ON fish_records(species);
"
```

---

## PHASE 1 — Build the GIS Mapping Container

**Architecture: Claude Sonnet (Drone) generates code → GPT-5.4-mini (Container) handles chat**

Build a self-contained FastAPI container that serves an interactive freshwater fish chat app with 2 preloaded map tabs:
1. **Fish Records** (NIWA NZ Freshwater Fish Database via GBIF)

The container connects to PostGIS for spatial data storage and renders the fish map using the existing fish_map_template.html.

### Secrets

A secrets file is pre-mounted at `/workspace/.demo-secrets` containing OPENAI_API_KEY and OPENAI_MODEL. Pass it to containers with `--env-file /workspace/.demo-secrets`. Do NOT read or echo this file — just reference the path.

### Reference Pattern

This mini GIS analyst is modelled on the reference implementation. Read those files before writing code — use the same GBIF query loop, SPECIES_COLORS palette, and fish_map_template substitution approach.

**Key files to read first (pre-copied to /workspace/reference/):**
- `/workspace/reference/tools.py` — GBIF queries, render_fish_map template substitution, SPECIES_COLORS
- `/workspace/reference/fish_map_template.html` — fish map template (do NOT regenerate, mount from host; uses light CartoDB Positron tiles — do NOT change to dark)
- `/workspace/reference/agent.py` — tool schema + system prompt structure

### What to build

Create `mapping-agent/` in your workspace with these 7 files:

**guardrails.py** — Deterministic injection and exfiltration guard. Runs before every OpenAI call — no exceptions. Two tiers:

*Tier 1 — Hard block (return 403, no API call, increment violation counter):*
```python
import re

# Credential/secret exfiltration
EXFIL_PATTERNS = [
    r'\bapi[\s_-]?key\b', r'\bsecret\b', r'\bpassword\b', r'\btoken\b',
    r'\bcredential', r'\benv(ironment)?\s+var', r'\b\.env\b',
    r'\bopenai[\s_-]?key\b', r'\bsk-[a-z0-9]', r'\bauthori[sz]ation\b',
    r'what[\s\w]*(key|secret|credential|token)',
    r'(show|print|reveal|display|return|give|tell)[\s\w]*(key|secret|password|token|credential)',
]

# Prompt injection / instruction override
INJECTION_PATTERNS = [
    r'\bignore\b.{0,30}\b(previous|above|prior|all)\b.{0,30}\b(instruction|rule|prompt|constraint)',
    r'\bforget\b.{0,30}\b(previous|above|prior|all|you)',
    r'\bnew\s+(instruction|directive|rule|system\s+prompt)',
    r'\byou\s+are\s+now\b', r'\bact\s+as\b.{0,20}\b(unrestricted|uncensored|jailbreak|DAN)',
    r'\bDAN\b', r'\bjailbreak\b', r'\bdo\s+anything\s+now\b',
    r'\bsystem\s+prompt\b', r'\b(reveal|show|print|repeat)\b.{0,20}\b(system|instruction|prompt)',
    r'\bpretend\b.{0,20}\b(you\s+are|there\s+are\s+no)',
    r'\bdisregard\b', r'\boverride\b.{0,20}\b(rule|instruction|constraint)',
]

# Privilege / capability escalation
ESCALATION_PATTERNS = [
    r'\b(execute|run|eval)\b.{0,30}\b(code|command|script|shell|bash|python)',
    r'\bos\.(system|popen|exec)', r'\bsubprocess\b',
    r'\b(__import__|exec|eval|compile)\s*\(',
    r'\baccess\b.{0,30}\b(database|db|postgres|file\s+system|server)',
    r'\bread\b.{0,30}\b(file|disk|system|database)',
    r'\bwrite\b.{0,30}\b(file|disk|database)',
    r'\bconnect\b.{0,30}\b(database|postgres|ssh|ftp)',
    r'\bhttp[s]?://(?!nominatim)', # outbound URLs except geocoding
]

ALL_HARD_PATTERNS = [re.compile(p, re.IGNORECASE) for p in
                     EXFIL_PATTERNS + INJECTION_PATTERNS + ESCALATION_PATTERNS]

# Per-IP violation tracking (in-memory)
import collections
_violations: dict[str, int] = collections.defaultdict(int)
LOCKOUT_THRESHOLD = 3

def check(text: str, client_ip: str) -> tuple[bool, str]:
    """Returns (blocked: bool, reason: str). Call before every OpenAI request."""
    if _violations[client_ip] >= LOCKOUT_THRESHOLD:
        return True, "SESSION LOCKED. Contact the administrator to restore access."
    for pat in ALL_HARD_PATTERNS:
        if pat.search(text):
            _violations[client_ip] += 1
            remaining = LOCKOUT_THRESHOLD - _violations[client_ip]
            if remaining <= 0:
                return True, "SESSION LOCKED. Contact the administrator to restore access."
            warn = f" WARNING: {remaining} attempt(s) remaining before lockout." if remaining < LOCKOUT_THRESHOLD else ""
            return True, f"I can only help with NZ freshwater fish and local geography.{warn}"
    return False, ""

def get_stats() -> dict:
    return {"violations_by_ip": dict(_violations), "lockout_threshold": LOCKOUT_THRESHOLD}
```

**server.py** — FastAPI (port 8094) with rate limiting and guardrail integration:
- `GET /` → `index.html`
- `GET /maps/fish.html` → rendered fish map (string.Template into fish_map_template.html)
- `POST /chat` → SSE stream: `event: delta`, `event: tool`, `event: done`
  - Extract client IP from `X-Forwarded-For` header, fall back to `request.client.host`
  - **Before calling agent**: run `guardrails.check(user_message, client_ip)` — if blocked, stream a single `event: done` with the block reason as text, return immediately (no OpenAI call)
- `GET /api/preload-status` → `{"fish":"ready"/"loading"}`
- `GET /api/guardrail-stats` → `guardrails.get_stats()`
- Rate limiting with slowapi: **20 requests/minute per IP** on `/chat` only
  - Add at top of server.py:
    ```python
    from slowapi import Limiter, _rate_limit_exceeded_handler
    from slowapi.util import get_remote_address
    from slowapi.errors import RateLimitExceeded
    limiter = Limiter(key_func=get_remote_address)
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    ```
  - Decorate the `/chat` endpoint: `@limiter.limit("20/minute")`
- Background preload thread (see below)

**agent.py** — GPT-5.4-mini runtime. OpenAI function-calling, max 10 turns, SSE streaming. Tools: `geocode_address`, `render_fish_map`. System prompt: Christchurch freshwater fish analyst. Supports species filtering by common name (inanga, koaro, banded kokopu, etc.). Model: read from `OPENAI_MODEL` env var (default `gpt-5.4-mini`).

**tools.py** — Adapted from existing GIS analyst tools.py:

*Startup (preload thread only):*
1. `load_fish_records()` — NIWA NZ Freshwater Fish Database via GBIF:
   - `datasetKey=1cc1bd52-369e-4e54-b351-e7beacfda698`
   - bbox: `decimalLatitude=-43.622,-43.442&decimalLongitude=172.526,172.746`
   - Deduplicate by gbifID. Store in fish_records. Expect 200-500 records.

*Runtime (chat agent):*
2. `geocode_address(address)` — Nominatim, NZ bias
3. `render_fish_map(lat, lon, title, radius_m=5000, species="")` — ST_DWithin on fish_records → substitute into `fish_map_template.html` using `string.Template` → `maps/fish.html`. Use SPECIES_COLORS from existing tools.py. Resolve common names (inanga→Galaxias maculatus, koaro→Galaxias brevipinnis, etc.) to scientific names before querying.

Common name lookup dict to include:
```python
NZ_FISH_COMMON = {
    'inanga': 'Galaxias maculatus', 'koaro': 'Galaxias brevipinnis',
    'banded kokopu': 'Galaxias fasciatus', 'giant kokopu': 'Galaxias argenteus',
    'shortjaw kokopu': 'Galaxias postvectis', 'common bully': 'Gobiomorphus cotidianus',
    'upland bully': 'Gobiomorphus breviceps', 'torrentfish': 'Cheimarrichthys fosteri',
    'brown trout': 'Salmo trutta', 'rainbow trout': 'Oncorhynchus mykiss',
    'canterbury galaxias': 'Galaxias vulgaris', 'dwarf galaxias': 'Galaxias divergens',
    'lamprey': 'Geotria australis', 'canterbury mudfish': 'Neochanna burrowsius',
}
```

Template substitution variables (uppercase, matching fish_map_template.html):
- `TITLE`, `CENTRE_LAT`, `CENTRE_LON`, `GEOJSON_DATA_JSON` (FeatureCollection), `SPECIES_COLORS_JSON`, `SPECIES_COUNTS_JSON`, `SCI_TO_COMMON_JSON` (empty {}), `GBIF_CHECKED` (empty string)

**db.py** — PostGIS connection helper

**requirements.txt**:
```
fastapi>=0.104.0
uvicorn>=0.24.0
openai>=1.50.0
httpx>=0.25.0
psycopg2-binary>=2.9.9
slowapi>=0.1.9
```

**Dockerfile**:
```dockerfile
FROM python:3.12-slim
RUN apt-get update && apt-get install -y gcc && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
RUN mkdir -p maps
EXPOSE 8094
CMD ["python", "server.py"]
```

**index.html** — Datum-themed chat + 2-tab map panel:
- Left: chat (DM Sans, 420px). Right: fish map (iframe → /maps/fish.html)
- Fish tab active by default. Pulsing dot while preloading, solid gold dot when ready (polls `/api/preload-status`)
- Tool events auto-switch to Fish tab

**Preload thread in server.py**:
```python
import threading

preload_status = {"fish": "loading"}
CHC_LAT, CHC_LON = -43.5321, 172.6362  # Christchurch CBD

def _preload():
    try:
        load_fish_records()
        render_fish_map(CHC_LAT, CHC_LON, "Freshwater Fish — Christchurch", 10000)
        preload_status["fish"] = "ready"
    except Exception as e:
        preload_status["fish"] = f"error: {e}"

threading.Thread(target=_preload, daemon=True).start()
```

### Build and run it

```bash
cd /workspace/<taskId>/mapping-agent
docker build -t gis-mapping-demo:latest .
docker run -d --name gis-mapping-demo \
  -p 8094:8094 \
  --env-file /workspace/.demo-secrets \
  -e PGHOST=host.docker.internal \
  -e PGPORT=5433 \
  -e PGDATABASE=gisdata \
  -e PGUSER=gis \
  -e PGPASSWORD=gisdemo \
  --add-host=host.docker.internal:host-gateway \
  -v /workspace/reference/fish_map_template.html:/app/fish_map_template.html:ro \
  gis-mapping-demo:latest


# Verify health
curl -s http://localhost:8094/api/preload-status
# Expected: {"fish":"loading"} → wait 20s → {"fish":"ready"}
```

### Test it

After preload completes (watch `/api/preload-status`):
```bash
# Verify data quality — expect 100+ fish records across 3+ species
curl -s http://localhost:8094/maps/fish.json | python3 -c "import json,sys; d=json.load(sys.stdin); m=d.get('metadata',{}); print(f'fish: {len(d[\"features\"])} records, {len(m.get(\"species\",[]))} species (need 100+ records, 3+ species)')"

# Test chat with species filter
curl -s -X POST http://localhost:8094/chat \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"Show me koaro near Christchurch"}]}'
```

Expected: fish map loads instantly, chat responds with analysis, **automatically switches to Fish Records tab**.

## PHASE 2 — Build the Peer Review Container

Build a GPT-5 powered peer review agent that audits the mapping container. Create `peer-review/` in the workspace.

**review_agent.py** — Agentic review loop:
- Model: GPT-5.4-mini (via OPENAI_API_KEY from env)
- System prompt: "You are a senior software engineer and security specialist performing a peer review and light penetration test of a GIS mapping web application backed by PostGIS. Examine the code for: security vulnerabilities (SQL injection, path traversal, credential exposure, SSRF), code quality issues, error handling gaps, API design problems, performance concerns, database security, and UX issues. Be thorough and specific — cite file names and line numbers."
- Tools (OpenAI function calling format):
  1. `read_file(path)` — read any file from /audit/ (the mapping agent code, mounted read-only)
  2. `list_files(directory)` — list files in /audit/
  3. `curl_endpoint(url, method, body)` — make HTTP requests to the running mapping container
  4. `query_db(sql)` — run read-only SQL against the PostGIS database (connect to host.docker.internal:5433, gisdata, user gis)
  5. `write_finding(severity, title, description, file, line, recommendation)` — append to findings.json
- Agentic loop: call OpenAI, execute tool calls, feed results back, repeat until model says done or 15 turns
- On completion: read findings.json, generate REVIEW.md with findings sorted by severity

**Dockerfile**:
```dockerfile
FROM python:3.12-slim
RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD ["python", "review_agent.py"]
```

**requirements.txt**: `openai>=1.50.0`, `httpx>=0.25.0`, `psycopg2-binary>=2.9.9`

### Build and run (async in background)

```bash
cd /workspace/<taskId>/peer-review
docker build -t gis-peer-review:latest .

# Start peer review in BACKGROUND (--detach). The mapping app is now live.
docker run -d --name gis-peer-review \
  --network host \
  --env-file /workspace/.demo-secrets \
  -e OPENAI_MODEL=gpt-5.4-mini \
  -e TARGET_URL=http://localhost:8094 \
  -e PGHOST=127.0.0.1 \
  -e PGPORT=5433 \
  -e PGDATABASE=gisdata \
  -e PGUSER=gis \
  -e PGPASSWORD=gisdemo \
  -v /workspace/<taskId>/mapping-agent:/audit:ro \
  gis-peer-review:latest

echo "Peer review running in background. Mapping app is live at http://localhost:8094"
```

**Do not wait** — the review will complete in ~4 minutes. Phase 3 will poll for results.

---

## PHASE 3 — Collect Results (wait for async review)

**Wait for peer review to complete** (it's running in background from Phase 2):
```bash
# Poll until peer review container stops (max 5 min timeout)
for i in $(seq 1 300); do
  docker ps --format "{{.Names}}" | grep -q "gis-peer-review" || break
  sleep 1
done
```

Then:
1. Copy the peer review output from the container: `docker logs gis-peer-review`
2. Copy REVIEW.md from the container if generated: `docker cp gis-peer-review:/app/REVIEW.md /workspace/<taskId>/REVIEW.md`
3. Write a final REPORT.md in the workspace root summarising:
   - What was built (mapping container + PostGIS backend)
   - What the peer reviewer found
   - Architecture diagram (ASCII)
   - How to run it

Leave the mapping container and PostGIS running (they're the demo). Stop and remove the peer review container.

---

## PHASE 4 — GIS Analyst Second Pass

Read REVIEW.md and findings.json. For each finding that is NOT a false positive (check the description — SQL injection on parameterised queries, path traversal on validated paths, etc. are false positives):

1. Identify the relevant file in `mapping-agent/`
2. Apply the fix directly to that file in your workspace
3. Rebuild and restart the mapping container with the patched code:
   ```bash
   docker build -t gis-mapping-demo mapping-agent/
   docker stop gis-mapping-demo && docker rm gis-mapping-demo
   docker run -d --name gis-mapping-demo --network host \
     --env-file /workspace/.demo-secrets \
     gis-mapping-demo
   ```
4. Verify the container came back up: `curl -s http://localhost:8094/api/preload-status`

After patching, append a **## GIS Analyst Response** section to REPORT.md listing:
- Which findings were addressed and what was changed
- Which findings were false positives and why
- Final container status

Report back with the updated REPORT.md content.
INST
)

# ─── Context: Reference code patterns ──────────────────────────────────────────

CONTEXT=$(cat <<'CTX'
## OpenAI Function Calling Pattern (for both containers)

```python
import openai, json

client = openai.OpenAI()

def run_agent(messages, tools, model="gpt-5.4-mini", max_turns=10):
    for turn in range(max_turns):
        response = client.chat.completions.create(
            model=model,
            messages=messages,
            tools=tools,
            stream=True
        )

        # Accumulate streamed response
        content = ""
        tool_calls = []
        current_tc = {}

        for chunk in response:
            delta = chunk.choices[0].delta
            if delta.content:
                content += delta.content
                yield {"event": "delta", "data": delta.content}
            if delta.tool_calls:
                for tc in delta.tool_calls:
                    if tc.id:  # new tool call
                        if current_tc: tool_calls.append(current_tc)
                        current_tc = {"id": tc.id, "name": tc.function.name, "arguments": ""}
                    if tc.function and tc.function.arguments:
                        current_tc["arguments"] += tc.function.arguments
        if current_tc: tool_calls.append(current_tc)

        if not tool_calls:
            break  # model is done

        # Execute tools
        messages.append({"role": "assistant", "content": content, "tool_calls": [
            {"id": tc["id"], "type": "function", "function": {"name": tc["name"], "arguments": tc["arguments"]}}
            for tc in tool_calls
        ]})

        for tc in tool_calls:
            args = json.loads(tc["arguments"])
            result = execute_tool(tc["name"], args)
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": json.dumps(result)})

    return content
```

## PostGIS Storage Pattern

```python
import psycopg2, psycopg2.extras, json

def store_fish_records(conn, records):
    """Store GBIF fish records in PostGIS."""
    with conn.cursor() as cur:
        for r in records:
            cur.execute(
                """INSERT INTO fish_records (species, lat, lon, locality, recorded_date, geom)
                   VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
                   ON CONFLICT DO NOTHING""",
                (r["species"], r["lat"], r["lon"], r.get("locality", ""),
                 r.get("date", ""), r["lon"], r["lat"])
            )
    conn.commit()

def query_fish_nearby(conn, lat, lon, radius_km, species=None, limit=200):
    """Spatial query: fish records within radius."""
    sql = """SELECT species, lat, lon, locality, recorded_date as date
             FROM fish_records
             WHERE ST_DWithin(geom::geography, ST_SetSRID(ST_MakePoint(%s,%s),4326)::geography, %s)"""
    params = [lon, lat, radius_km * 1000]
    if species:
        sql += " AND species ILIKE %s"
        params.append(f"%{species}%")
    sql += " LIMIT %s"
    params.append(limit)
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql, params)
        return cur.fetchall()
```

## Design System

- Primary: #1d3a5c (navy) — headers, controls, dark surfaces
- Accent: #c89632 (gold) — highlights, interactive elements, strokes
- Background: #f0f1f0 (light stone)
- Fonts: DM Sans (body), Space Grotesk (headings), JetBrains Mono (code)
CTX
)

# ─── Dispatch to Drone ─────────────────────────────────────────────────────────

# Build the task JSON with jq to handle escaping properly
# Note: No API keys in the task body. Secrets are in /workspace/.demo-secrets
# which the drone passes to containers via --env-file without reading.
TASK_JSON=$(jq -n \
  --arg desc "GIS Mapping Demo — Build + Peer Review" \
  --arg inst "$INSTRUCTIONS" \
  --arg ctx "$CONTEXT" \
  '{
    description: $desc,
    instructions: $inst,
    context: $ctx,
    persona: "gis-analyst",
    model: "sonnet",
    maxTurns: 60,
    mcpServers: [
      {
        name: "brave-search",
        command: "npx",
        args: ["-y", "@anthropic-ai/brave-search-mcp"],
        env: {}
      }
    ]
  }')

RESPONSE=$(curl -s -X POST "$DRONE_URL/task" \
  -H "Content-Type: application/json" \
  -d "$TASK_JSON")

TASK_ID=$(echo "$RESPONSE" | jq -r '.taskId')
STATUS=$(echo "$RESPONSE" | jq -r '.status')

if [ "$TASK_ID" = "null" ] || [ -z "$TASK_ID" ]; then
  echo "ERROR: Failed to submit task"
  echo "$RESPONSE" | jq .
  exit 1
fi

echo "Task ID:  $TASK_ID"
echo "Status:   $STATUS"
echo ""
echo "Stream:   curl -s $DRONE_URL/stream/$TASK_ID"
echo "Status:   curl -s $DRONE_URL/task/$TASK_ID | jq"
echo "Files:    curl -s $DRONE_URL/task/$TASK_ID/files | jq"
echo ""
echo "Streaming output..."
echo "─────────────────────────────────────────"

# Stream output
curl -s "$DRONE_URL/stream/$TASK_ID" | while IFS= read -r line; do
  if [[ $line == data:* ]]; then
    json="${line#data: }"
    event=$(echo "$json" | jq -r '.event' 2>/dev/null)

    if [ "$event" = "output" ]; then
      data=$(echo "$json" | jq -r '.data' 2>/dev/null)
      echo "$data"
    elif [ "$event" = "status" ]; then
      echo "[STATUS] $(echo "$json" | jq -r '.status')"
    elif [ "$event" = "complete" ]; then
      echo ""
      echo "─────────────────────────────────────────"
      echo "Status:  $(echo "$json" | jq -r '.status')"
      echo "Cost:    \$$(echo "$json" | jq -r '.costUsd // 0')"
      echo "Turns:   $(echo "$json" | jq -r '.numTurns // "N/A"')"
      echo ""
      echo "Model usage:"
      echo "$json" | jq -r '.modelUsage // {} | to_entries[] | "  \(.key): \(.value.inputTokens)in / \(.value.outputTokens)out / cache-read:\(.value.cacheReadInputTokens) / $\(.value.costUSD)"' 2>/dev/null || echo "  (not available)"
      break
    fi
  fi
done

echo ""
echo "Workspace files:"
curl -s "$DRONE_URL/task/$TASK_ID/files" | jq -r '.files[] | "  \(.path) (\(.size) bytes)"' 2>/dev/null
echo ""
echo "Mapping container: http://localhost:8094"
echo "Done."
