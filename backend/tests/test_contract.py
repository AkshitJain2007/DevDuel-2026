"""Check the implemented API directly against the frozen v1 tables."""

import re
from pathlib import Path
from uuid import uuid4

from drf_spectacular.generators import SchemaGenerator
from jsonschema import Draft4Validator

from .support import API, FoundationCase

CONTRACT = (Path(__file__).resolve().parents[1] / "CONTRACT.md").read_text()
CORE = {
    (method.lower(), path): "201" if creation else "200"
    for method, path, creation in re.findall(r"^\|(GET|POST) (/[^ |]+)( \+)?\|", CONTRACT, re.M)
    if "/messages" not in path and "/notifications" not in path
}


def strict_shapes(node):
    """Translate OpenAPI 3.0 nullable for JSON Schema and disallow extra example fields."""
    if isinstance(node, list):
        return [strict_shapes(value) for value in node]
    if not isinstance(node, dict):
        return node
    shape = {key: strict_shapes(value) for key, value in node.items()}
    if "properties" in shape:
        shape["additionalProperties"] = False
    if shape.pop("nullable", False):
        return {"anyOf": [shape, {"type": "null"}]}
    return shape


class ContractTests(FoundationCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.schema = SchemaGenerator().get_schema(public=True)

    def test_core_operations_headers_status_and_examples(self):
        operations = {
            (method, path.removeprefix("/api/v1")): operation
            for path, methods in self.schema["paths"].items()
            for method, operation in methods.items()
            if "/messages" not in path and "/notifications" not in path
        }
        self.assertEqual(len(CORE), 21)
        self.assertEqual(set(operations), set(CORE))
        components = strict_shapes(self.schema["components"])
        for (method, path), success in CORE.items():
            with self.subTest(method=method, path=path):
                operation = operations[method, path]
                protected = path != "/health" and not path.startswith("/auth/")
                if protected:
                    self.assertEqual(operation["security"], [{"cookieAuth": []}])
                codes = operation["responses"]
                self.assertEqual({c for c in codes if c.startswith("2")}, {success})
                self.assertTrue({"400", "503"}.issubset(codes))
                if protected:
                    self.assertIn("401", codes)
                if "429" in codes:
                    self.assertIn("Retry-After", codes["429"]["headers"])
                for code, response in codes.items():
                    media = response["content"]["application/json"]
                    if code != success:
                        self.assertEqual(media["schema"]["$ref"], "#/components/schemas/ErrorResponse")
                        continue
                    self.assertIn("Success", media["examples"])
                    for sample in media["examples"].values():
                        example = sample["value"]
                        self.assertEqual(set(example), {"data", "serverTime"})
                        Draft4Validator({"components": components, **media["schema"]}).validate(example)
                if method == "post":
                    self.assertIn("403", codes)
                    headers = {p["name"] for p in operation["parameters"]
                               if p["in"] == "header" and p.get("required")}
                    expected = {"X-CSRFToken"}
                    if protected:
                        expected.add("Idempotency-Key")
                        self.assertIn("409", codes)
                    self.assertEqual(headers, expected)
                    self.assertTrue(operation["requestBody"]["required"])
                    media = operation["requestBody"]["content"]["application/json"]
                    body = media["schema"]
                    if "$ref" in body:
                        body = self.schema["components"]["schemas"][body["$ref"].split("/")[-1]]
                    self.assertFalse(body["additionalProperties"])
                    examples = media.get("examples") or {"Empty": {"value": body["example"]}}
                    for example in examples.values():
                        Draft4Validator({"components": components, **body}).validate(example["value"])

    def test_public_fields_required_nullable_and_typed(self):
        shapes = self.schema["components"]["schemas"]
        names = {"User": "PublicUser", "Session": "Session", "Location": "Location",
                 "Run": "RunOutput", "Quest": "QuestOutput", "Detail": "QuestDetail"}
        for name, component in names.items():
            fields = re.search(rf"^{name} = {{(.+)}}$", CONTRACT, re.M)[1].split(",")
            expected = {field.split(":")[0] for field in fields}
            nullable = {field.split(":")[0] for field in fields if field.endswith("|null")}
            props = shapes[component]["properties"]
            self.assertEqual(set(props), expected)
            self.assertEqual(set(shapes[component]["required"]), expected)
            self.assertEqual({key for key, value in props.items() if value.get("nullable")}, nullable)
            for key, value in props.items():
                if key == "id" or key.endswith("Id"):
                    self.assertEqual(value["format"], "uuid")
                if key.endswith("At") or key == "holdUntil":
                    self.assertEqual(value["format"], "date-time")
        for name in ("QuestListResponse", "RunListResponse", "LocationsResponse"):
            self.assertEqual(shapes[name]["properties"]["data"]["maxItems"], 100)

    def test_all_protected_routes_require_student_and_post_csrf_before_lookup(self):
        token = self.bootstrap()
        for method, path in CORE:
            if path.startswith("/auth/") or path == "/health":
                continue
            url = API.rstrip("/") + path.format(q=uuid4(), r=uuid4())
            with self.subTest(method=method, path=path):
                if method == "get":
                    self.envelope(self.client.get(url), 401, "LOGIN_REQUIRED")
                else:
                    self.envelope(self.post(url, {}, ""), 403, "CSRF")
                    self.envelope(self.post(url, {}, token), 401, "LOGIN_REQUIRED")
