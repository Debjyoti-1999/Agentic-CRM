# CRM MCP Server + Agent

An MCP server that exposes CRM lead operations as tools, and a LangChain agent that talks to it. The server focuses on reliable writes: lead creation is idempotent, survives retries, restarts and concurrent callers, and recovers from unknown outcomes.

## Architecture

```
Agent (agent.ipynb, LangChain + Claude)
        |  MCP over streamable HTTP  (http://127.0.0.1:8000/mcp)
        v
server.py        MCP tools (search_lead, create_lead, get_lead, update_lead, update_lead_status)
        v
crm_service.py   Business validation, idempotent create_lead
        v
store.py         MySQL pool + idempotency state machine (idempotency_records table)
        v
crm_client.py    CRM integration layer (in-memory simulator: retries, backoff, token refresh, fault injection)
```

Supporting modules: `config.py` (settings from environment), `errors.py` (error classification), `observability.py` (tool logging and correlation IDs).

## Prerequisites

- Python 3.12
- MySQL 8.x running locally (or reachable from the server)
- An Anthropic API key (used by the agent only)

## Setup

1. **Create and activate a virtual environment**

   ```powershell
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   ```

2. **Install dependencies**

   ```powershell
   pip install mcp "pydantic[email]" pymysql python-dotenv
   pip install langchain langchain-anthropic langchain-mcp-adapters langgraph
   ```

   If you keep a `requirements.txt`, use `pip install -r requirements.txt` instead.

3. **Create the MySQL database and user**

   ```sql
   CREATE DATABASE my_local_db CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
   CREATE USER 'dev_user'@'localhost' IDENTIFIED BY '<choose-a-strong-password>';
   GRANT ALL PRIVILEGES ON my_local_db.* TO 'dev_user'@'localhost';
   FLUSH PRIVILEGES;
   ```

   The server creates the `idempotency_records` table itself at startup.

4. **Create the `.env` file** (see [Environment variables](#environment-variables)). Place it in the same folder as `config.py`, because `config.py` loads it from there:

   ```
   MCP/
   ├── .env            <- here
   ├── config.py
   ├── server.py
   └── ...
   ```

5. **Add `.env` to `.gitignore`** so credentials are never committed:

   ```
   .env
   ```

## Environment variables

Copy `.env.example` to `.env` and fill in real values. **Never commit `.env`.**


| Variable | Required | Default | Used by | Description |
|---|---|---|---|---|
| `ANTHROPIC_API_KEY` | Yes | none | agent | Anthropic API key for the Claude model. Not read by the server. |
| `CRM_MYSQL_USER` | Yes | none | server | MySQL user. Startup fails if missing. |
| `CRM_MYSQL_PASSWORD` | Yes | none | server | MySQL password. Startup fails if missing. |
| `CRM_MYSQL_DATABASE` | Yes | none | server | MySQL database name. Startup fails if missing. |
| `CRM_MYSQL_HOST` | No | `127.0.0.1` | server | MySQL host |
| `CRM_MYSQL_PORT` | No | `3306` | server | MySQL port |
| `CRM_MYSQL_POOL_SIZE` | No | `5` | server | Number of pooled MySQL connections |
| `CRM_LOG_LEVEL` | No | `INFO` | server | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `CRM_DEFAULT_TENANT` | No | `default` | server | Tenant ID used for idempotency records and CRM external IDs |
| `CRM_MAX_RETRIES` | No | `3` | server | Total attempts for transient CRM errors |
| `CRM_IDEMPOTENCY_LEASE_SECONDS` | No | `60` | server | How long an in-progress operation holds its lease before another caller may take over |
| `CRM_CONNECT_TIMEOUT_SECONDS` | No | `3` | server | CRM connect timeout |
| `CRM_READ_TIMEOUT_SECONDS` | No | `8` | server | CRM read timeout |
| `CRM_DB_PATH` | No | `crm_state.db` | server | Legacy local state path |

### `.env.example`

```
ANTHROPIC_API_KEY=your-anthropic-api-key

CRM_MYSQL_HOST=127.0.0.1
CRM_MYSQL_PORT=3306
CRM_MYSQL_USER=your_mysql_user
CRM_MYSQL_PASSWORD=your_mysql_password
CRM_MYSQL_DATABASE=your_database_name
CRM_MYSQL_POOL_SIZE=5
CRM_LOG_LEVEL=INFO
CRM_DEFAULT_TENANT=default
CRM_MAX_RETRIES=3
CRM_IDEMPOTENCY_LEASE_SECONDS=60
CRM_CONNECT_TIMEOUT_SECONDS=3
CRM_READ_TIMEOUT_SECONDS=8
CRM_DB_PATH=crm_state.db
```

Notes on the file format:

- One `NAME=value` per line, with `=` and no spaces around it.
- Quotes are optional. Avoid them unless a value contains special characters.
- Shell variables take priority over `.env`. `load_dotenv` does not override variables that are already set.

### Important: environment variables are per process

The server and the agent notebook are separate processes. Each must load its own variables:

- The server loads `.env` in `config.py` through `load_dotenv(Path(__file__).parent / ".env")`.
- The notebook calls `load_dotenv()` itself, for `ANTHROPIC_API_KEY`.

The agent never needs the MySQL credentials. It talks to the server over HTTP.

## Running

1. **Start MySQL**, then start the server from the project root:

   ```powershell
   .venv\Scripts\python.exe .\notebooks\module-2\CRM_MCP_integration\MCP\server.py
   ```

   Expected startup logs:

   ```
   INFO __main__: Starting MySQL pool host=127.0.0.1 port=3306 db=my_local_db
   INFO __main__: MySQL ping succeeded
   INFO __main__: Schema initialization completed
   ```

   The server listens on `http://127.0.0.1:8000/mcp` in stateless HTTP mode, so restarting it does not invalidate the agent's tools.

2. **Open `agent.ipynb`** and run the cells in order. The notebook loads the MCP tools, builds the agent, and starts the chat loop.

## Reliability design (summary)

- **Deterministic idempotency key and request fingerprint** stored in MySQL, so a retried `create_lead` replays the saved result instead of creating a duplicate.
- **`SELECT ... FOR UPDATE` plus the primary key** `(tenant_id, idempotency_key)` serialize concurrent callers and arbitrate insert races.
- **`IN_PROGRESS` committed before the CRM call, with a lease**, so a crashed worker leaves evidence and its operation can be taken over after the lease expires.
- **Reconcile through `external_id`** after an unknown outcome (for example, a timeout after the CRM committed), so the server checks the CRM before creating again.
- **Bounded retries with exponential backoff and jitter** for transient errors only. Unknown outcomes are never blindly retried.
- **Minimal stored results** (IDs and status only), so no personal data is kept in the idempotency table.
