import csv
import hmac
import io
import json
import logging
import math
import os
import re
import uuid

from flask import Flask, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge


MAX_RECORD_VALUE_BYTES = 32672
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
logger = logging.getLogger(__name__)


class ValidationError(ValueError):
    pass


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def _read_records(payload, file_format):
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValidationError("uploaded file must be UTF-8 encoded") from error

    if file_format == "json":
        try:
            parsed = json.loads(text, object_pairs_hook=_json_object)
        except ValueError as error:
            raise ValidationError(f"invalid JSON: {error}") from error
        records = [parsed] if isinstance(parsed, dict) else parsed
        if not isinstance(records, list) or not records:
            raise ValidationError("JSON must contain an object or a non-empty array of objects")
    else:
        try:
            reader = csv.DictReader(io.StringIO(text, newline=""))
            if not reader.fieldnames or any(not name for name in reader.fieldnames):
                raise ValidationError("CSV must contain non-empty column headers")
            if len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise ValidationError("CSV column headers must be unique")
            records = []
            for row in reader:
                if None in row or any(value is None for value in row.values()):
                    raise ValidationError("CSV rows must have the same number of fields as the header")
                records.append(row)
        except csv.Error as error:
            raise ValidationError("invalid CSV input") from error
        if not records:
            raise ValidationError("CSV must contain at least one data row")

    if any(not isinstance(record, dict) for record in records):
        raise ValidationError("each record must be a JSON object")

    fields = list(records[0])
    if not fields or any(not isinstance(field, str) or not field.strip() for field in fields):
        raise ValidationError("records must have non-empty field names")
    expected_fields = set(fields)
    if any(set(record) != expected_fields for record in records):
        raise ValidationError("all records must have the same fields")

    for record in records:
        for field, value in record.items():
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ValidationError(f"field '{field}' must contain a scalar value")
            if isinstance(value, float) and not math.isfinite(value):
                raise ValidationError(f"field '{field}' must contain a finite number")
            if value is not None and len(str(value).encode("utf-8")) > MAX_RECORD_VALUE_BYTES:
                raise ValidationError(f"field '{field}' exceeds the Db2 column size limit")

    return [{field: record[field] for field in fields} for record in records]


def _clean_records(records):
    cleaned = []
    seen = set()
    for record in records:
        if any(value is None or (isinstance(value, str) and not value.strip()) for value in record.values()):
            continue
        signature = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if signature in seen:
            continue
        seen.add(signature)
        cleaned.append(record)
    return cleaned


def _db2_columns(fields):
    columns = {}
    for field in fields:
        column = re.sub(r"[^A-Za-z0-9_]", "_", field).upper()
        if not column or column[0].isdigit():
            column = f"C_{column}"
        if len(column) > 128:
            column = f"{column[:115]}_{uuid.uuid5(uuid.NAMESPACE_OID, field).hex[:12].upper()}"
        if column in columns.values():
            raise ValidationError("field names must map to unique Db2 column names")
        columns[field] = column
    return columns


def _detect_format(filename, content_type):
    extension = os.path.splitext(filename or "")[1].lower()
    if extension in (".csv", ".json"):
        return extension[1:]
    if content_type in ("application/json",) or content_type.endswith("+json"):
        return "json"
    if content_type in ("text/csv", "application/csv"):
        return "csv"
    raise ValidationError("upload must be a CSV or JSON file")


class IBMObjectStorage:
    def put_object(self, bucket, key, body):
        required = ("COS_API_KEY_ID", "COS_INSTANCE_CRN", "COS_ENDPOINT")
        missing = [name for name in required if not os.environ.get(name)]
        if missing or not bucket:
            raise RuntimeError("IBM Cloud Object Storage is not configured")

        import ibm_boto3
        from ibm_botocore.client import Config

        client = ibm_boto3.client(
            "s3",
            ibm_api_key_id=os.environ["COS_API_KEY_ID"],
            ibm_service_instance_id=os.environ["COS_INSTANCE_CRN"],
            config=Config(signature_version="oauth"),
            endpoint_url=os.environ["COS_ENDPOINT"],
        )
        client.put_object(Bucket=bucket, Key=key, Body=body)


class IBMDb2Loader:
    def load_records(self, records, ingestion_id):
        connection_string = os.environ.get("DB2_CONNECTION_STRING")
        if not connection_string:
            raise RuntimeError("IBM Db2 is not configured")

        import ibm_db

        fields = list(records[0]) if records else []
        if not fields:
            raise RuntimeError("cannot create a Db2 table without a record schema")

        columns = _db2_columns(fields)
        table = f"INGEST_{ingestion_id.replace('-', '').upper()[:20]}"
        quoted_columns = [f'"{column}"' for column in columns.values()]
        connection = ibm_db.connect(connection_string, "", "")
        try:
            definitions = ", ".join(f"{column} VARCHAR({MAX_RECORD_VALUE_BYTES})" for column in quoted_columns)
            ibm_db.exec_immediate(connection, f'CREATE TABLE "{table}" ({definitions})')
            if records:
                placeholders = ", ".join("?" for _ in fields)
                statement = ibm_db.prepare(
                    connection,
                    f'INSERT INTO "{table}" ({", ".join(quoted_columns)}) VALUES ({placeholders})',
                )
                for record in records:
                    values = [str(record[field]) for field in fields]
                    ibm_db.execute(statement, tuple(values))
            ibm_db.commit(connection)
        finally:
            ibm_db.close(connection)
        return table


def create_app(storage=None, database=None, ingest_token=None):
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    storage = storage or IBMObjectStorage()
    database = database or IBMDb2Loader()
    ingest_token = ingest_token if ingest_token is not None else os.environ.get("INGEST_API_TOKEN")

    @app.get("/health")
    def health():
        return jsonify({"status": "ok"})

    @app.errorhandler(RequestEntityTooLarge)
    def request_too_large(_error):
        logger.warning("Rejected upload exceeding the configured size limit")
        return jsonify({"error": "uploaded file exceeds the 16 MiB limit"}), 413

    @app.post("/ingest")
    def ingest():
        if not ingest_token:
            logger.error("Ingestion authentication is not configured")
            return jsonify({"error": "ingestion authentication is not configured"}), 503
        scheme, separator, provided_token = request.headers.get("Authorization", "").partition(" ")
        if (
            not separator
            or scheme.lower() != "bearer"
            or not hmac.compare_digest(provided_token.encode("utf-8"), ingest_token.encode("utf-8"))
        ):
            return jsonify({"error": "authentication required"}), 401, {"WWW-Authenticate": "Bearer"}

        try:
            if request.mimetype == "multipart/form-data":
                uploaded_file = request.files.get("file")
                if uploaded_file is None:
                    raise ValidationError("multipart request must include a 'file' field")
                filename = uploaded_file.filename or ""
                file_format = _detect_format(filename, uploaded_file.mimetype or "")
                raw_content = uploaded_file.read()
            else:
                filename = ""
                file_format = _detect_format("", request.mimetype or "")
                raw_content = request.get_data(cache=False)
            if not raw_content:
                raise ValidationError("uploaded file is empty")
            if len(raw_content) > MAX_UPLOAD_BYTES:
                raise ValidationError("uploaded file exceeds the 16 MiB limit")

            records = _read_records(raw_content, file_format)
            _db2_columns(list(records[0]))
            cleaned_records = _clean_records(records)
            if not cleaned_records:
                raise ValidationError("no records remain after removing null or blank values")
        except ValidationError as error:
            logger.warning("Rejected ingestion request")
            return jsonify({"error": str(error)}), 400

        ingestion_id = str(uuid.uuid4())
        raw_key = f"raw/{ingestion_id}.{file_format}"
        cleaned_key = f"cleaned/{ingestion_id}.json"
        cleaned_content = json.dumps(
            cleaned_records, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        bucket = os.environ.get("COS_BUCKET")

        try:
            storage.put_object(bucket, raw_key, raw_content)
            storage.put_object(bucket, cleaned_key, cleaned_content)
            table = database.load_records(cleaned_records, ingestion_id)
        except Exception:
            logger.exception("Ingestion failed (ingestion_id=%s)", ingestion_id)
            return jsonify({"error": "failed to store or load ingestion", "ingestion_id": ingestion_id}), 502

        return jsonify(
            {
                "ingestion_id": ingestion_id,
                "received_records": len(records),
                "loaded_records": len(cleaned_records),
                "removed_records": len(records) - len(cleaned_records),
                "raw_object": raw_key,
                "cleaned_object": cleaned_key,
                "db2_table": table,
            }
        ), 201

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
