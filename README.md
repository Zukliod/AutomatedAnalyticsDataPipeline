# Automated Analytics Data Pipeline

A Python REST service that accepts CSV or JSON records, validates their schema,
removes records containing null/blank values and duplicate records, saves the
original and cleaned payloads to IBM Cloud Object Storage, and loads the
cleaned records into an ingestion-specific table in IBM Db2.

## Run locally

Use Python 3.10 or later:

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python app.py
```

The service listens on port `8080` by default; set `PORT` to change it. Send
either a JSON object/array or a multipart upload with a `file` field:

```sh
AUTH_SCHEME="Bearer"
curl -X POST http://localhost:8080/ingest \
  -H 'Content-Type: application/json' \
  -H "Authorization: ${AUTH_SCHEME} ${INGEST_API_TOKEN}" \
  --data '[{"customer":"Ada","amount":12},{"customer":"Lin","amount":8}]'
```

Include an Authorization header containing the configured API token with each
ingestion request. The `/health` endpoint is unauthenticated for platform
health checks.

CSV uploads need a header row. JSON objects in an array must have the same
fields, and fields must contain scalar values. A record is removed if any field
is null or blank; identical records are reduced to one. Uploads are limited to
16 MiB, and each Db2 value is limited to 32,672 UTF-8 bytes.
An upload is rejected if validation/cleaning leaves no records or if two field
names would map to the same Db2 column.

## IBM Cloud configuration

Set these environment variables before starting the service:

| Variable | Description |
| --- | --- |
| `INGEST_API_TOKEN` | Required secret token for all `/ingest` requests |
| `COS_API_KEY_ID` | IBM Cloud Object Storage API key |
| `COS_INSTANCE_CRN` | Object Storage service instance CRN |
| `COS_ENDPOINT` | Object Storage endpoint for the bucket's region |
| `COS_BUCKET` | Existing bucket for raw and cleaned objects |
| `DB2_CONNECTION_STRING` | Db2 CLI connection string, including database, host, port, user, password, and `SECURITY=SSL` |
| `PORT` | Optional HTTP port (default `8080`) |

Raw objects are written to `raw/<ingestion-id>.<csv|json>` and cleaned JSON
objects to `cleaned/<ingestion-id>.json`. Each successful request creates a
Db2 table named `INGEST_<ingestion-id-prefix>` with one `VARCHAR(32672)` column
per input field. Column names are normalized to Db2-safe identifiers; schemas
whose fields normalize to the same identifier are rejected. The response
includes the ingestion ID, object keys, table name, and received/loaded/removed
record counts. `/health` provides a basic process health check.

## Tests

Run the focused tests with Python's built-in unittest runner:

```sh
python -m unittest discover -s tests -v
```