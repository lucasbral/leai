import base64
import io
import json
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from leai.ai import AsyncGatewayClient, get_llm_client
from leai.ai.agent import AgentExecutionEngine
from leai.ai.async_gateway_client import GatewayAPIError, inspect_jwt_token
from leai.config import LeaiConfig
from leai.models import ColumnMeta, SchemaMetadata, TableMeta


class _DummyHTTPResponse:
    def __init__(self, payload: dict | str, status: int = 200):
        self.status = status
        if isinstance(payload, dict):
            self._body = json.dumps(payload).encode("utf-8")
        else:
            self._body = payload.encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _make_http_error(status: int, body: dict | str, headers: dict | None = None) -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
    return urllib.error.HTTPError(
        url="https://gateway.example.test/v1/ai-platform/infer/completions",
        code=status,
        msg=f"HTTP {status}",
        hdrs=headers or {},
        fp=io.BytesIO(raw),
    )


def _make_jwt(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


class TestAsyncGatewayClient(unittest.TestCase):
    def test_sync_inference_strict_payload_and_usage(self):
        client = AsyncGatewayClient(
            api_key="tok-123",
            model="gemma-4-e4b-it",
            base_url="https://gw.test/v1/ai-platform",
            max_tokens=1024,
            sync_char_limit=8000,
        )
        captured = {}

        def fake_urlopen(req, timeout=None, context=None):
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _DummyHTTPResponse(
                {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "model": "gemma-4-e4b-it",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = client.generate_text("Olá", system_prompt="Seja objetivo.")

        self.assertEqual(res, "OK")
        self.assertEqual(captured["url"], "https://gw.test/v1/ai-platform/infer/completions")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer tok-123")
        self.assertIn("Traceparent", captured["headers"])
        self.assertIsNotNone(client.last_traceparent)
        self.assertEqual(client.last_total_tokens, 15)

        # Closed contract: no unsupported fields
        self.assertEqual(
            set(captured["body"].keys()),
            {"model", "messages", "temperature", "stream", "max_tokens", "response_format"},
        )
        self.assertIs(captured["body"]["stream"], False)

    def test_auto_routes_to_async_when_above_char_limit(self):
        client = AsyncGatewayClient(
            api_key="tok-123",
            model="gemma-4-e4b-it",
            base_url="https://gw.test/v1/ai-platform",
            sync_char_limit=50,
            poll_interval=0.2,
        )
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append((req.get_method(), req.full_url))
            if req.full_url.endswith("/infer/async/generate"):
                return _DummyHTTPResponse({"request_id": "req-abc", "status": "accepted"}, status=202)
            if req.full_url.endswith("/infer/results/req-abc"):
                if len(calls) == 2:
                    raise _make_http_error(409, {"error": {"code": "conflict", "message": "Job ainda em processamento."}})
                return _DummyHTTPResponse(
                    {
                        "id": "chatcmpl-2",
                        "object": "chat.completion",
                        "model": "gemma-4-e4b-it",
                        "request_id": "req-abc",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Async OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                    }
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep", return_value=None):
            res = client.generate_text("x" * 100)

        self.assertEqual(res, "Async OK")
        self.assertEqual(client.last_request_id, "req-abc")
        self.assertEqual(
            calls,
            [
                ("POST", "https://gw.test/v1/ai-platform/infer/async/generate"),
                ("GET", "https://gw.test/v1/ai-platform/infer/results/req-abc"),
                ("GET", "https://gw.test/v1/ai-platform/infer/results/req-abc"),
            ],
        )

    def test_sync_503_timeout_falls_back_to_async(self):
        client = AsyncGatewayClient(
            api_key="tok",
            model="gemma-4-e4b-it",
            base_url="https://gw.test/v1/ai-platform",
            execution_mode="auto",
            poll_interval=0.2,
        )
        urls = []

        def fake_urlopen(req, timeout=None, context=None):
            urls.append(req.full_url)
            if req.full_url.endswith("/infer/completions"):
                raise _make_http_error(503, {"error": {"code": "unavailable", "message": "Inferência síncrona excedeu o tempo-limite"}})
            if req.full_url.endswith("/infer/async/generate"):
                return _DummyHTTPResponse({"request_id": "req-fb", "status": "accepted"}, status=202)
            if req.full_url.endswith("/infer/results/req-fb"):
                return _DummyHTTPResponse(
                    {
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "Fallback OK"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
                    }
                )
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep", return_value=None):
            self.assertEqual(client.generate_text("curto"), "Fallback OK")
        self.assertEqual(len(urls), 3)

    def test_retry_after_and_edge_html_error(self):
        client = AsyncGatewayClient(
            api_key="tok",
            model="gemma-4-e4b-it",
            base_url="https://gw.test/v1/ai-platform",
            max_retries=3,
        )
        attempts = 0

        def fake_urlopen(req, timeout=None, context=None):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise _make_http_error(429, {"error": {"code": "quota_exceeded", "message": "Saturado"}}, headers={"Retry-After": "2"})
            raise _make_http_error(502, "<html><body>Bad Gateway</body></html>")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep") as mock_sleep:
            with self.assertRaises(GatewayAPIError) as ctx:
                client.generate_text("oi")

        mock_sleep.assert_called_once_with(2)
        self.assertEqual(ctx.exception.status, 502)
        self.assertIn("Bad Gateway", ctx.exception.message)

    def test_async_timeout_triggers_cancel(self):
        client = AsyncGatewayClient(
            api_key="tok",
            model="gemma-4-e4b-it",
            base_url="https://gw.test/v1/ai-platform",
            execution_mode="async",
            poll_interval=0.2,
            max_poll_time=1.0,
        )
        called_urls = []

        def fake_urlopen(req, timeout=None, context=None):
            called_urls.append(req.full_url)
            if req.full_url.endswith("/infer/async/generate"):
                return _DummyHTTPResponse({"request_id": "req-to", "status": "accepted"}, status=202)
            if req.full_url.endswith("/infer/results/req-to"):
                raise _make_http_error(409, {"error": {"code": "conflict", "message": "processing"}})
            if req.full_url.endswith("/infer/cancel/req-to"):
                return _DummyHTTPResponse({"message": "Cancelamento solicitado.", "request_id": "req-to"})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        monotonic_vals = iter([0.0, 0.5, 2.0])
        with (
            patch("urllib.request.urlopen", side_effect=fake_urlopen),
            patch("time.sleep", return_value=None),
            patch("time.monotonic", side_effect=lambda: next(monotonic_vals)),
        ):
            with self.assertRaises(TimeoutError):
                client.generate_text("teste")

        self.assertIn("https://gw.test/v1/ai-platform/infer/cancel/req-to", called_urls)

    def test_agent_tool_calling_via_json_schema_end_to_end(self):
        client = AsyncGatewayClient(
            api_key="tok",
            model="gemma-4-e4b-it",
            base_url="https://gw.test/v1/ai-platform",
            tool_calling="json_schema",
            poll_interval=0.2,
        )
        schema = SchemaMetadata(
            schema_name="HR",
            tables=[
                TableMeta(
                    name="FUNCIONARIOS",
                    schema_name="HR",
                    columns=[ColumnMeta(name="ID", data_type="NUMBER", nullable=False)],
                    primary_keys=["ID"],
                )
            ],
        )
        cfg = LeaiConfig(schemas=["HR"])
        engine = AgentExecutionEngine(schemas=[schema], config=cfg, client=client, max_iterations=3)

        turn_requests = []
        pending_results = {}

        def fake_urlopen(req, timeout=None, context=None):
            if req.full_url.endswith("/infer/async/generate") or req.full_url.endswith("/infer/completions"):
                body = json.loads(req.data.decode("utf-8"))
                turn_requests.append(body)
                if len(turn_requests) == 1:
                    content = json.dumps(
                        {
                            "mode": "tool_calls",
                            "tool_calls": [{"name": "get_table_schema", "arguments_json": '{"table_name": "FUNCIONARIOS"}'}],
                            "final_answer": "",
                        }
                    )
                else:
                    content = json.dumps(
                        {
                            "mode": "final_answer",
                            "tool_calls": [],
                            "final_answer": "A tabela FUNCIONARIOS possui a coluna ID (NUMBER).",
                        }
                    )
                resp_payload = {
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                }
                if req.full_url.endswith("/infer/async/generate"):
                    rid = f"job-{len(turn_requests)}"
                    pending_results[rid] = resp_payload
                    return _DummyHTTPResponse({"request_id": rid, "status": "accepted"}, status=202)
                return _DummyHTTPResponse(resp_payload)

            if "/infer/results/" in req.full_url:
                rid = req.full_url.rsplit("/", 1)[-1]
                return _DummyHTTPResponse(pending_results[rid])

            raise AssertionError(f"Unexpected URL: {req.full_url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep", return_value=None):
            answer = engine.run([{"role": "user", "content": "Qual o schema de FUNCIONARIOS?"}])

        self.assertIn("FUNCIONARIOS", answer)
        self.assertEqual(len(engine.last_tool_audits), 1)
        self.assertEqual(engine.last_tool_audits[0].tool_name, "get_table_schema")

        # Verify second request sanitized role="tool" into C10-compatible "user" message
        second_roles = {m["role"] for m in turn_requests[1]["messages"]}
        self.assertTrue(second_roles.issubset({"system", "user", "assistant"}))
        self.assertNotIn("tool", second_roles)
        self.assertEqual(turn_requests[0]["temperature"], 0.0)
        self.assertEqual(turn_requests[0]["response_format"]["type"], "json_schema")

    def test_factory_instantiates_gateway_and_custom_protocol_provider(self):
        cfg = LeaiConfig.model_validate(
            {
                "schemas": ["HR"],
                "ai": {
                    "default_provider": "corp_hml",
                    "providers": {
                        "corp_hml": {
                            "protocol": "async_gateway",
                            "base_url": "http://10.0.0.10:8080/v1/ai-platform",
                            "api_key": "secret-tok",
                            "model": "gemma-4-e4b-it",
                            "sync_char_limit": 4000,
                            "endpoints": {
                                "sync_path": "/custom/sync",
                            },
                        }
                    },
                },
            }
        )

        client = get_llm_client(cfg)
        self.assertIsInstance(client, AsyncGatewayClient)
        self.assertEqual(client.base_url, "http://10.0.0.10:8080/v1/ai-platform")
        self.assertEqual(client.sync_char_limit, 4000)
        self.assertEqual(client.endpoints.sync_path, "/custom/sync")
        self.assertEqual(client.endpoints.async_submit_path, "/infer/async/generate")

        gw_default = get_llm_client(LeaiConfig(schemas=["HR"]), provider_override="gateway")
        self.assertIsInstance(gw_default, AsyncGatewayClient)

    def test_inspect_jwt_token_states(self):
        now = int(time.time())
        valid_tok = _make_jwt({"exp": now + 60 * 86400, "scope": "infer rag", "iss": "hml"})
        expiring_tok = _make_jwt({"exp": now + 5 * 86400, "scope": "infer"})
        expired_tok = _make_jwt({"exp": now - 100})

        v_info = inspect_jwt_token(valid_tok)
        self.assertIsNotNone(v_info)
        self.assertIs(v_info["is_expired"], False)
        self.assertGreaterEqual(v_info["days_remaining"], 59)
        self.assertEqual(v_info["scopes"], ["infer", "rag"])

        e_info = inspect_jwt_token(expiring_tok)
        self.assertIsNotNone(e_info)
        self.assertLessEqual(e_info["days_remaining"], 5)

        x_info = inspect_jwt_token(expired_tok)
        self.assertIsNotNone(x_info)
        self.assertIs(x_info["is_expired"], True)

        self.assertIsNone(inspect_jwt_token("sk-not-a-jwt"))

    def test_test_connection_and_doctor_integration(self):
        from rich.console import Console

        from leai.doctor import run_diagnostics

        client = AsyncGatewayClient(
            api_key="tok",
            model="gemma-4-e4b-it",
            base_url="https://gw.test/v1/ai-platform",
        )

        with patch("urllib.request.urlopen", return_value=_DummyHTTPResponse({"model": "gemma-4-e4b-it", "choices": []})):
            ok = client.test_connection()
        self.assertIs(ok["success"], True)
        self.assertEqual(ok["status"], 200)

        with patch(
            "urllib.request.urlopen",
            side_effect=_make_http_error(401, {"error": {"code": "unauthorized", "message": "Token invalido"}}),
        ):
            auth_fail = client.test_connection()
        self.assertIs(auth_fail["success"], False)
        self.assertEqual(auth_fail["error_type"], "auth")
        self.assertEqual(auth_fail["status"], 401)

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            bad_ca_client = AsyncGatewayClient(
                api_key="tok",
                model="gemma-4-e4b-it",
                base_url="https://gw.test/v1/ai-platform",
                ca_bundle=str(tmp_path / "missing.pem"),
            )
            ca_fail = bad_ca_client.test_connection()
            self.assertIs(ca_fail["success"], False)
            self.assertEqual(ca_fail["error_type"], "ca_bundle")

            now = int(time.time())
            cfg = LeaiConfig.model_validate(
                {
                    "schemas": ["HR"],
                    "rawPath": str(tmp_path / "raw"),
                    "annotationsPath": str(tmp_path / "annotations"),
                    "docPath": str(tmp_path / "docs"),
                    "updates_log_path": str(tmp_path / "logs"),
                    "ai": {
                        "default_provider": "gateway",
                        "providers": {
                            "gateway": {
                                "protocol": "async_gateway",
                                "base_url": "https://gw.test/v1/ai-platform",
                                "api_key": _make_jwt({"exp": now + 30 * 86400, "scope": "infer"}),
                                "model": "gemma-4-e4b-it",
                            }
                        },
                    },
                }
            )
            buf = io.StringIO()
            con = Console(file=buf, force_terminal=False)
            with patch("urllib.request.urlopen", return_value=_DummyHTTPResponse({"model": "gemma-4-e4b-it"})):
                result = run_diagnostics(cfg, console=con)
            self.assertIs(result, True)
            output = buf.getvalue()
            self.assertIn("gw.test", output)
            self.assertIn("JWT", output)
