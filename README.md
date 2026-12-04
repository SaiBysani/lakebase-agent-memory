# Lakebase agent memory

A lightweight LLM-powered assistant that demonstrates a persistent agent-memory pattern on Databricks Apps and Lakebase Postgres. It is not a production autonomous agent.

The server keeps no chat history. Each request reads saved facts from a Lakebase Postgres table, and the browser sends only the current message. Every row is stored for one synthetic user id, `demo_user`.

## Architecture

The Databricks App is a FastAPI server (`app/app.py`) and a static chat page (`app/static/`).

1. On startup the app connects to Lakebase and creates schema `agent_memory` and table `agent_memory.memories` if they are missing. It then grants `USAGE` on the schema and `SELECT, DELETE` on the table to the Postgres role `databricks_superuser`. A failed grant is logged and startup continues.
2. The page starts empty. It calls `GET /api/health`, which reports whether Lakebase is connected, the model name, the table name, the process id, a boot id, and the time the process started. The page shows the model, the table, and the process start time. If Lakebase is down, health returns HTTP 503 and the page says Lakebase is unavailable.
3. Sending a message posts that string alone to `POST /api/chat`. The message must be 1 to 2000 characters. Earlier messages stay in the browser tab only and are not sent.
4. The server asks the model serving endpoint whether the message explicitly asks the assistant to remember a fact. The extraction prompt requires JSON only: `{"remember": <string or null>}`. A non-empty string is the fact.
5. If a fact was extracted, the server looks for a row with the same `user_id` and the same `fact`. When that row exists, it keeps the row. Otherwise it inserts a row for `demo_user`.
6. The server selects every fact for `demo_user`, ordered by `created_at`, then `id`.
7. A second model call writes the reply from that list. The prompt tells the model to answer in one short sentence, to answer questions about the user only from those rows, and to reply exactly `I don't have that saved in my memory yet.` when the rows do not contain the answer. When a fact was just extracted, the prompt also tells the model to confirm the save.
8. The API returns the reply, the saved id and fact when a fact was extracted (including an exact duplicate that was not inserted again), how many rows were read, how many milliseconds that read took, and the boot id. The page labels the reply "Saved to Lakebase" when a fact was extracted. Otherwise, when at least one row was read, it shows that count.

Both model calls use temperature 0. The endpoint name is the `SERVING_ENDPOINT` environment variable. When that variable is unset, the code uses `databricks-meta-llama-3-3-70b-instruct`.

The database connection reads `LAKEBASE_ENDPOINT`, `PGHOST`, `PGDATABASE` (default `databricks_postgres`), `PGUSER`, and `PGPORT` (default `5432`). When `LAKEBASE_ENDPOINT` is unset and `PGHOST` is set, the app lists Lakebase projects, branches, and endpoints and uses the endpoint whose host matches `PGHOST`. When `PGUSER` is unset, the app uses the current Databricks user's user name.

## Prerequisites

- A Databricks workspace. [Databricks Free Edition](https://docs.databricks.com/aws/en/getting-started/free-edition) includes Lakebase Postgres and Databricks Apps. Account limits are listed in [Free Edition limitations](https://docs.databricks.com/aws/en/getting-started/free-edition-limitations).
- The [Databricks CLI](https://docs.databricks.com/aws/en/dev-tools/cli/install), logged in to that workspace.
- A [Lakebase Postgres](https://docs.databricks.com/aws/en/oltp/projects/get-started) project. A new project includes a `production` branch, a `databricks_postgres` database, and compute for that branch.
- A model serving endpoint the app can query. The sample resource and the code default both name `databricks-meta-llama-3-3-70b-instruct`. Use another chat endpoint when that one is not available in your workspace. See [Model serving](https://docs.databricks.com/aws/en/machine-learning/model-serving/) and [Add a model serving endpoint to a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/model-serving).

Attaching the project to an app requires `CAN MANAGE` on the Lakebase project.

## Setup

### 1. Sign in

```bash
databricks auth login --host <your-workspace-host>
```

### 2. Create a Lakebase project and database

Open Lakebase Postgres from the workspace app switcher and create a project. Pick a display name and a Postgres version. The new project has a `production` branch and a database named `databricks_postgres`. The resource name looks like `projects/<your-lakebase-project>`.

The same flow is covered in [Get a Postgres database](https://docs.databricks.com/aws/en/oltp/projects/get-started) and [Manage projects](https://docs.databricks.com/aws/en/oltp/projects/manage-projects).

### 3. Create the memory table

In the Lakebase SQL editor, on the `production` branch and the `databricks_postgres` database, run the statements from `init_db` in `app/app.py`:

```sql
CREATE SCHEMA IF NOT EXISTS agent_memory;

CREATE TABLE IF NOT EXISTS agent_memory.memories (
    id          BIGSERIAL PRIMARY KEY,
    user_id     TEXT        NOT NULL,
    fact        TEXT        NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

On startup the app runs those two statements again (`CREATE ... IF NOT EXISTS`), then:

```sql
GRANT USAGE ON SCHEMA agent_memory TO databricks_superuser;
GRANT SELECT, DELETE ON agent_memory.memories TO databricks_superuser;
```

### 4. Configure app.yaml and the app resources

Edit `app-create.json` so the Lakebase paths and the serving endpoint are yours. The file in this repo uses project id `lakebase-agent-memory-demo`, database resource `databricks-postgres`, and serving endpoint `databricks-meta-llama-3-3-70b-instruct`. Replace them:

```json
{
  "name": "lakebase-memory-demo",
  "description": "Lakebase Postgres persistent agent memory demo",
  "resources": [
    {"name": "postgres", "postgres": {
      "branch": "projects/<your-lakebase-project>/branches/production",
      "database": "projects/<your-lakebase-project>/branches/production/databases/<your-database>",
      "permission": "CAN_CONNECT_AND_CREATE"}},
    {"name": "llm", "serving_endpoint": {
      "name": "<your-serving-endpoint>",
      "permission": "CAN_QUERY"}}
  ]
}
```

Copy `<your-database>` from the `name` field of:

```bash
databricks postgres list-databases projects/<your-lakebase-project>/branches/production
```

`app/app.yaml` is the app source config. It starts Uvicorn and sets `SERVING_ENDPOINT` from the `llm` resource. `valueFrom: llm` resolves to the serving endpoint name.

```yaml
command: ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
env:
  - name: SERVING_ENDPOINT
    valueFrom: llm
```

For a Lakebase Autoscaling resource, `valueFrom: postgres` resolves to the endpoint path (`projects/.../branches/.../endpoints/...`). The code reads that path from `LAKEBASE_ENDPOINT`. The shipped `app.yaml` leaves `LAKEBASE_ENDPOINT` unset and resolves the endpoint from `PGHOST` instead. To pass the endpoint path in directly, add this entry under `env`:

```yaml
  - name: LAKEBASE_ENDPOINT
    valueFrom: postgres
```

When the app is deployed with a database resource, Databricks sets `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGSSLMODE`, and `PGAPPNAME` for the first database resource. See [Add a Lakebase resource to a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/lakebase) and [Define environment variables in a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/environment-variables).

Outside Databricks Apps, export the same values the code reads. The database password is generated in the process, so there is no password variable to set.

```bash
export PGHOST=<your-lakebase-host>
export PGPORT=5432
export PGDATABASE=databricks_postgres
export PGUSER=<your-postgres-role>
export LAKEBASE_ENDPOINT=projects/<your-lakebase-project>/branches/production/endpoints/<your-endpoint>
export SERVING_ENDPOINT=<your-serving-endpoint>
```

### 5. Create and deploy the app

From the repository root, after `app-create.json` points at your project:

```bash
databricks apps create lakebase-memory-demo --json @app-create.json
```

The app name must be unique in the workspace and may contain only lowercase letters, numbers, and hyphens.

The deployed source is the `app/` directory, because `app.py` and `app.yaml` live there. Upload that directory, then deploy it. The [deploy guide](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/deploy) uses `databricks sync --watch` while you are editing. For a single upload, omit `--watch`:

```bash
databricks sync app /Workspace/Users/<your-email>/lakebase-memory-demo
databricks apps deploy lakebase-memory-demo \
  --source-code-path /Workspace/Users/<your-email>/lakebase-memory-demo
```

`requirements.txt` installs `databricks-sdk>=0.81.0` (this is the SDK line that includes `generate_database_credential`) and `psycopg[binary]>=3.2`. Pip-based Databricks Apps already provide FastAPI and Uvicorn, so those packages are not listed. See [Manage dependencies for a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/dependencies).

Command reference: [apps command group](https://docs.databricks.com/aws/en/dev-tools/cli/reference/apps-commands).

### 6. Test: save a fact, restart, ask again

1. Open the app. The status pill should say Connected to Lakebase. The footer shows `agent_memory.memories`, the model name, and the time this process started. The first database connection retries up to 4 times while scale-to-zero compute wakes up. Until that succeeds, the pill says Lakebase is unavailable.
2. Send a message that explicitly asks the assistant to remember a fact. For example: `Please remember that I am working on a customer churn project.`
3. The page tags the reply Saved to Lakebase when the API returns a saved fact. Confirm the row in the Lakebase SQL editor:

```sql
SELECT id, user_id, fact, created_at
FROM agent_memory.memories
ORDER BY created_at, id;
```

`user_id` is `demo_user`. Sending the same fact again does not insert a second row.
4. Restart the app. The rows stay in Lakebase. The new process gets a new start time:

```bash
databricks apps stop lakebase-memory-demo
databricks apps start lakebase-memory-demo
```

Reload the page. The chat area is empty, and the footer start time has changed.
5. Ask about the saved fact. For example: `What am I working on?` The server reads `agent_memory.memories` again, and the page shows how many memories were read.

## How authentication works

`WorkspaceClient()` is constructed with no arguments. In Databricks Apps that client is the app service principal. Locally it uses your Databricks CLI profile.

No database password is stored in this repo. `Lakebase._password` calls `w.postgres.generate_database_credential(endpoint=...)` and passes the returned token to psycopg as the password, with `sslmode=require`. The call does not set `ttl` or `expire_time`. The Databricks SDK documents the default lifetime of that credential as one hour. The app caches the token in the process and requests a new one when the cache is older than 1800 seconds (about every 30 minutes). A lock keeps that refresh to one thread.

## Production notes

This demo keeps one shared memory for the hardcoded user `demo_user`.

**User isolation.** Inserts and selects always use `user_id = 'demo_user'`. The handlers do not read a viewer id, so everyone who can open the app shares those rows.

**Authentication.** `GET /api/health` and `POST /api/chat` do not check who is calling. Databricks Apps controls who can open the app URL. Lakebase and the model endpoint are called as the `WorkspaceClient` identity, which is the app service principal after deploy.

**Privacy.** Facts are stored as plain text in `agent_memory.memories`. The save path logs the fact text. The user message is sent to the model twice (once to extract a fact, once to answer), and the saved facts are included in the answer prompt.

**Retention.** The app has no update, delete, or expiry path. An exact duplicate fact for `demo_user` is left as the existing row. Rows remain after a restart, a redeploy, or `databricks apps stop`. The startup grant allows `databricks_superuser` to select and delete rows. Clear the demo with:

```sql
DELETE FROM agent_memory.memories;
```

## Cleanup

Stop the app, then delete the Lakebase project so its compute does not keep billing. A new project's production compute can scale to zero after inactivity. Deleting the project removes the instance:

```bash
databricks apps stop lakebase-memory-demo
databricks postgres delete-project projects/<your-lakebase-project>
```

That delete is a soft delete. The project id stays reserved until the retention window ends, or until you permanently delete it:

```bash
databricks postgres delete-project projects/<your-lakebase-project> --purge
```

See [Manage projects](https://docs.databricks.com/aws/en/oltp/projects/manage-projects) and [apps stop / apps delete](https://docs.databricks.com/aws/en/dev-tools/cli/reference/apps-commands). `databricks apps delete lakebase-memory-demo` removes the app itself.

## Documentation

- [Databricks Apps](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/)
- [Deploy a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/deploy)
- [Add a Lakebase resource to a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/lakebase)
- [Add a model serving endpoint to a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/model-serving)
- [Define environment variables in a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/environment-variables)
- [Manage dependencies for a Databricks app](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/dependencies)
- [Get a Postgres database](https://docs.databricks.com/aws/en/oltp/projects/get-started)
- [Manage Lakebase projects](https://docs.databricks.com/aws/en/oltp/projects/manage-projects)
- [Connect a custom Databricks app to Lakebase](https://docs.databricks.com/aws/en/oltp/projects/tutorial-databricks-apps-autoscaling)
- [Databricks CLI](https://docs.databricks.com/aws/en/dev-tools/cli/install)
- [Databricks Free Edition](https://docs.databricks.com/aws/en/getting-started/free-edition)

## Files

| Path | Role |
| --- | --- |
| `app/app.py` | FastAPI server: Lakebase connection, save, load, model calls, `/api/health`, `/api/chat` |
| `app/app.yaml` | Uvicorn command and `SERVING_ENDPOINT` mapped from the `llm` resource |
| `app/requirements.txt` | `databricks-sdk` and `psycopg` |
| `app/static/` | Chat page (`index.html`, `app.js`, `style.css`) |
| `app-create.json` | App definition: Lakebase database resource (`CAN_CONNECT_AND_CREATE`) and model endpoint (`CAN_QUERY`) |
