import io
import json
import unittest

from app import create_app


class FakeStorage:
    def __init__(self):
        self.objects = []

    def put_object(self, bucket, key, body):
        self.objects.append((bucket, key, body))


class FakeDatabase:
    def __init__(self):
        self.loaded = None

    def load_records(self, records, ingestion_id):
        self.loaded = (records, ingestion_id)
        return f"INGEST_{ingestion_id.replace('-', '').upper()[:20]}"


class IngestionTests(unittest.TestCase):
    def setUp(self):
        self.storage = FakeStorage()
        self.database = FakeDatabase()
        self.client = create_app(self.storage, self.database, ingest_token="test-token").test_client()
        self.client.environ_base["HTTP_AUTHORIZATION"] = "{} {}".format("Bearer", "test-token")

    def test_json_upload_cleans_null_and_duplicate_records(self):
        response = self.client.post(
            "/ingest",
            json=[
                {"customer": "Ada", "amount": 12},
                {"customer": "Ada", "amount": 12},
                {"customer": None, "amount": 4},
                {"customer": "Lin", "amount": 8},
            ],
        )

        self.assertEqual(response.status_code, 201)
        result = response.get_json()
        self.assertEqual(result["received_records"], 4)
        self.assertEqual(result["loaded_records"], 2)
        self.assertEqual(result["removed_records"], 2)
        self.assertEqual(len(self.storage.objects), 2)
        self.assertEqual(self.storage.objects[0][1], result["raw_object"])
        self.assertEqual(json.loads(self.storage.objects[1][2]), [
            {"customer": "Ada", "amount": 12},
            {"customer": "Lin", "amount": 8},
        ])
        self.assertEqual(len(self.database.loaded[0]), 2)

    def test_csv_multipart_upload(self):
        response = self.client.post(
            "/ingest",
            data={"file": (io.BytesIO(b"name,score\nAda,9\n"), "scores.csv")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(self.database.loaded[0], [{"name": "Ada", "score": "9"}])
        self.assertTrue(self.storage.objects[0][1].endswith(".csv"))

    def test_rejects_mismatched_json_schema_before_writing(self):
        response = self.client.post(
            "/ingest",
            json=[{"name": "Ada"}, {"score": 9}],
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.storage.objects, [])
        self.assertIsNone(self.database.loaded)

    def test_rejects_duplicate_csv_headers(self):
        response = self.client.post(
            "/ingest",
            data={"file": (io.BytesIO(b"name,name\nAda,Lin\n"), "records.csv")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.storage.objects, [])

    def test_rejects_fields_that_collide_after_db2_normalization(self):
        response = self.client.post(
            "/ingest",
            json=[{"first-name": "Ada", "first name": "Lin"}],
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.storage.objects, [])
        self.assertIsNone(self.database.loaded)

    def test_rejects_upload_with_no_records_after_cleaning(self):
        response = self.client.post("/ingest", json=[{"name": None}])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.storage.objects, [])

    def test_rejects_values_larger_than_db2_column_limit(self):
        response = self.client.post("/ingest", json=[{"name": "x" * 32673}])

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.storage.objects, [])

    def test_rejects_unsupported_media_type(self):
        response = self.client.post("/ingest", data=b"not a supported format", content_type="text/plain")

        self.assertEqual(response.status_code, 400)

    def test_invalid_json_does_not_expose_parser_details(self):
        response = self.client.post("/ingest", data=b"{", content_type="application/json")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": "invalid ingestion request"})

    def test_health_endpoint(self):
        response = self.client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})

    def test_ingest_requires_bearer_token(self):
        response = self.client.post(
            "/ingest",
            json=[{"name": "Ada"}],
            headers={"Authorization": ""},
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.storage.objects, [])

    def test_ingest_requires_token_configuration(self):
        client = create_app(self.storage, self.database, ingest_token="").test_client()
        response = client.post("/ingest", json=[{"name": "Ada"}])

        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.storage.objects, [])

    def test_rejects_csv_rows_with_missing_fields(self):
        response = self.client.post(
            "/ingest",
            data={"file": (io.BytesIO(b"name,score\nAda\n"), "scores.csv")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.storage.objects, [])


if __name__ == "__main__":
    unittest.main()
