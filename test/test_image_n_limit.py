from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("CHATGPT2API_AUTH_KEY", "chatgpt2api")

from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.ai as ai_module
import services.log_service as log_service_module
from api.errors import install_exception_handlers
from services.log_service import LogService

AUTH_HEADERS = {"Authorization": "Bearer chatgpt2api"}


class ImageNLimitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.logs = LogService(Path(self._tmp.name) / "logs.jsonl")
        self.calls: list[dict] = []

        def fake_handle(payload):
            self.calls.append(payload)
            return {"created": 1, "data": [{"b64_json": "ZmFrZQ=="}]}

        def fake_require_identity(authorization):
            token = str(authorization or "").removeprefix("Bearer ").strip()
            if token != "chatgpt2api":
                from fastapi import HTTPException
                raise HTTPException(status_code=401, detail={"error": "bad key"})
            return {"id": "admin", "name": "管理员", "role": "admin"}

        self._patchers = [
            mock.patch.object(log_service_module, "log_service", self.logs),
            mock.patch.object(ai_module, "config", SimpleNamespace(image_max_n=4)),
            mock.patch.object(ai_module, "require_identity", fake_require_identity),
            mock.patch("api.support.require_identity", fake_require_identity),
            mock.patch.object(ai_module.openai_v1_image_generations, "handle", fake_handle),
        ]
        for patcher in self._patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

        app = FastAPI()
        install_exception_handlers(app)
        app.include_router(ai_module.create_router())
        self.client = TestClient(app)

    def _logs(self):
        return [item["detail"] for item in self.logs.list()]

    def test_n_over_limit_returns_400_and_is_logged(self):
        response = self.client.post(
            "/v1/images/generations", headers=AUTH_HEADERS,
            json={"prompt": "draw a cat", "n": 5},
        )

        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("n must be between 1 and 4", response.text)
        self.assertEqual(self.calls, [])
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["status"], "failed")
        self.assertIn("n must be between 1 and 4", logs[0]["error"])

    def test_n_limit_is_configurable(self):
        with mock.patch.object(ai_module, "config", SimpleNamespace(image_max_n=6)):
            response = self.client.post(
                "/v1/images/generations", headers=AUTH_HEADERS,
                json={"prompt": "draw a cat", "n": 5},
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["n"], 5)

    def test_request_validation_error_is_logged(self):
        response = self.client.post(
            "/v1/images/generations", headers=AUTH_HEADERS, json={"n": 1},
        )

        self.assertEqual(response.status_code, 422, response.text)
        logs = self._logs()
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["status"], "failed")
        self.assertIn("prompt", logs[0]["error"])

    def test_unauthenticated_validation_error_is_not_logged(self):
        response = self.client.post(
            "/v1/images/generations", headers={"Authorization": "Bearer wrong"}, json={"n": 1},
        )

        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self._logs(), [])


if __name__ == "__main__":
    unittest.main()
