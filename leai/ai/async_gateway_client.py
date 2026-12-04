from __future__ import annotations

import base64
import json
import re
import secrets
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from leai.ai.base import BaseLLMClient
from leai.ai.openai_client import extract_embedded_tool_calls
from leai.config import GatewayEndpointsConfig


class GatewayAPIError(RuntimeError):
    """Structured HTTP error raised by AsyncGatewayClient without exposing credentials."""

    def __init__(
        self,
        status: int,
        code: str | None,
        message: str,
        request_id: str | None = None,
        traceparent: str | None = None,
    ):
        self.status = status
        self.code = code
        self.message = message
        self.request_id = request_id
        self.traceparent = traceparent
        parts = [f"HTTP {status}"]
        if code:
            parts.append(code)
        detail = f"{' '.join(parts)}: {message}"
        if request_id:
            detail += f" [request_id {request_id}]"
        if traceparent:
            detail += f" [traceparent {traceparent}]"
        super().__init__(detail)


def inspect_jwt_token(token: str | None) -> dict[str, Any] | None:
    """Decodes an RFC 7519 JWT payload without verifying signature to inspect expiration and claims.

    Returns None if the token is not a JWT.
    """
    if not token or not isinstance(token, str):
        return None
    parts = token.strip().split(".")
    if len(parts) != 3:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw_bytes = base64.urlsafe_b64decode(payload_b64 + padding)
        claims = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None

    if not isinstance(claims, dict):
        return None

    now = time.time()
    exp = claims.get("exp")
    days_remaining: int | None = None
    is_expired = False
    if isinstance(exp, (int, float)):
        delta = exp - now
        is_expired = delta <= 0
        days_remaining = int(delta // 86400)

    raw_scope = claims.get("scope")
    if isinstance(raw_scope, str):
        scopes = [s for s in raw_scope.split() if s]
    elif isinstance(raw_scope, list):
        scopes = [str(s) for s in raw_scope if s]
    else:
        scopes = []

    return {
        "iss": claims.get("iss"),
        "sub": claims.get("sub"),
        "client_id": claims.get("client_id"),
        "exp": exp,
        "is_expired": is_expired,
        "days_remaining": days_remaining,
        "scopes": scopes,
    }


def _compact_tools_prompt(tools: list[dict[str, Any]]) -> str:
    """Formats OpenAI-style tool definitions into a compact, token-efficient reference."""
    lines: list[str] = ["AVAILABLE TOOLS:"]
    for t in tools:
        fn = t.get("function", t) if isinstance(t, dict) else {}
        name = fn.get("name", "")
        if not name:
            continue
        desc = (fn.get("description") or "").strip().splitlines()[0][:200]
        params = fn.get("parameters") or {}
        props = params.get("properties") or {}
        required = set(params.get("required") or [])
        arg_specs: list[str] = []
        for p_name, p_schema in props.items():
            p_type = p_schema.get("type", "string") if isinstance(p_schema, dict) else "string"
            req_mark = "*" if p_name in required else "?"
            arg_specs.append(f"{p_name}{req_mark}:{p_type}")
        sig = ", ".join(arg_specs)
        lines.append(f"- {name}({sig}): {desc}")
    return "\n".join(lines)


class AsyncGatewayClient(BaseLLMClient):
    """Generic LLM client for closed-contract HTTP AI gateways with sync/async routing and json_schema tool emulation."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        temperature: float = 0.05,
        timeout: float = 300.0,
        num_ctx: int | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        keep_alive: str | None = None,
        options: dict[str, Any] | None = None,
        endpoints: GatewayEndpointsConfig | dict[str, str] | None = None,
        execution_mode: str = "auto",
        sync_char_limit: int = 8000,
        sync_timeout: float = 45.0,
        poll_interval: float = 2.5,
        max_poll_time: float = 900.0,
        max_retries: int = 5,
        tool_calling: str = "json_schema",
        ssl_verify: bool = True,
        ca_bundle: str | None = None,
        traceparent: bool = True,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(
            api_key=api_key or "",
            model=model or "default",
            base_url=(base_url or "http://localhost:8080/v1/ai-platform").rstrip("/"),
            temperature=temperature,
            timeout=timeout,
            num_ctx=num_ctx,
            max_tokens=max_tokens,
            top_p=top_p,
            keep_alive=keep_alive,
            options=options,
        )
        if isinstance(endpoints, GatewayEndpointsConfig):
            self.endpoints = endpoints
        elif isinstance(endpoints, dict):
            self.endpoints = GatewayEndpointsConfig.model_validate(endpoints)
        else:
            self.endpoints = GatewayEndpointsConfig()

        self.execution_mode = (execution_mode or "auto").lower()
        self.sync_char_limit = max(1, int(sync_char_limit))
        self.sync_timeout = float(sync_timeout)
        self.poll_interval = max(0.2, float(poll_interval))
        self.max_poll_time = max(1.0, float(max_poll_time))
        self.max_retries = max(1, int(max_retries))
        self.tool_calling = (tool_calling or "json_schema").lower()
        self.ssl_verify = bool(ssl_verify)
        self.ca_bundle = ca_bundle.strip() if isinstance(ca_bundle, str) and ca_bundle.strip() else None
        self.traceparent_enabled = bool(traceparent)
        self.extra_headers = dict(headers) if headers else {}

        self.last_traceparent: str | None = None
        self.last_request_id: str | None = None

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        if not self.ssl_verify:
            return ssl._create_unverified_context()
        if self.ca_bundle:
            return ssl.create_default_context(cafile=self.ca_bundle)
        return None

    @staticmethod
    def _new_traceparent() -> str:
        return f"00-{secrets.token_hex(16)}-{secrets.token_hex(8)}-01"

    def _build_headers(self, traceparent: str | None = None, content_type: str = "application/json") -> dict[str, str]:
        req_headers = {
            "Content-Type": content_type,
            "User-Agent": "LEAI-CLI",
        }
        req_headers.update(self.extra_headers)
        if self.api_key:
            req_headers["Authorization"] = f"Bearer {self.api_key}"
        if traceparent:
            req_headers["traceparent"] = traceparent
        return req_headers

    def _request_raw(
        self,
        method: str,
        path: str,
        *,
        body_bytes: bytes | None = None,
        content_type: str = "application/json",
        timeout: float = 60.0,
        accept_statuses: tuple[int, ...] = (),
        traceparent: str | None = None,
    ) -> dict[str, Any] | None:
        clean_path = path if path.startswith("/") else f"/{path}"
        url = f"{self.base_url}{clean_path}"
        ssl_ctx = self._build_ssl_context()
        wait = 1

        for attempt in range(1, self.max_retries + 1):
            req = urllib.request.Request(
                url,
                data=body_bytes,
                headers=self._build_headers(traceparent=traceparent, content_type=content_type),
                method=method.upper(),
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                    raw_text = resp.read().decode("utf-8", errors="replace")
                    if not raw_text.strip():
                        return {}
                    return json.loads(raw_text)
            except urllib.error.HTTPError as exc:
                status = exc.code
                resp_headers = exc.headers or {}
                raw_err = exc.read().decode("utf-8", errors="replace")

                retry_after_val = resp_headers.get("Retry-After")
                should_retry = status == 429 or (status == 503 and retry_after_val is not None)
                if should_retry and attempt < self.max_retries:
                    try:
                        sleep_s = max(1, int(retry_after_val)) if retry_after_val is not None else wait
                    except (TypeError, ValueError):
                        sleep_s = wait
                    time.sleep(sleep_s)
                    wait = min(wait * 2, 30)
                    continue

                if status in accept_statuses:
                    return None

                err_code: str | None = None
                err_msg = raw_err[:200].strip() or f"HTTP {status}"
                err_rid: str | None = None
                err_tp: str | None = traceparent
                try:
                    parsed_err = json.loads(raw_err)
                    if isinstance(parsed_err, dict) and isinstance(parsed_err.get("error"), dict):
                        err_obj = parsed_err["error"]
                        err_code = err_obj.get("code")
                        err_msg = err_obj.get("message") or err_msg
                        err_rid = err_obj.get("request_id")
                        err_tp = err_obj.get("traceparent") or err_tp
                except (ValueError, TypeError):
                    pass

                raise GatewayAPIError(
                    status=status,
                    code=err_code,
                    message=err_msg,
                    request_id=err_rid,
                    traceparent=err_tp,
                ) from exc
            except urllib.error.URLError as exc:
                raise RuntimeError(f"Connection error with AI gateway ({self.base_url}): {exc.reason}") from exc

        raise RuntimeError(f"AI gateway request exhausted retries ({method} {clean_path})")

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float = 60.0,
        accept_statuses: tuple[int, ...] = (),
        traceparent: str | None = None,
    ) -> dict[str, Any] | None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        return self._request_raw(
            method,
            path,
            body_bytes=body_bytes,
            content_type="application/json",
            timeout=timeout,
            accept_statuses=accept_statuses,
            traceparent=traceparent,
        )

    @staticmethod
    def _sanitize_messages(
        messages: list[dict[str, Any]],
        system_prompt: str | None = None,
    ) -> list[dict[str, str]]:
        """Normalizes internal LEAI messages (including tool calls/results) into strict C10 roles."""
        sanitized: list[dict[str, str]] = []
        if system_prompt and system_prompt.strip():
            sanitized.append({"role": "system", "content": system_prompt.strip()})

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = (msg.get("role") or "user").lower()
            content = msg.get("content")
            content_str = content if isinstance(content, str) else (json.dumps(content, ensure_ascii=False) if content is not None else "")

            if role == "tool":
                tool_name = msg.get("name") or "tool"
                text = f"[TOOL RESULT: {tool_name}]\n{content_str.strip() or '(empty)'}"
                sanitized.append({"role": "user", "content": text})
            elif role == "assistant":
                tcs = msg.get("tool_calls") or []
                if tcs:
                    tc_lines = []
                    for tc in tcs:
                        fn = tc.get("function", {}) if isinstance(tc, dict) else {}
                        fn_name = fn.get("name") or tc.get("name", "")
                        fn_args = fn.get("arguments", "{}")
                        tc_lines.append(f"- {fn_name}({fn_args})")
                    combined = (content_str.strip() + "\n" if content_str.strip() else "") + "[TOOL CALLS]\n" + "\n".join(tc_lines)
                    sanitized.append({"role": "assistant", "content": combined})
                elif content_str.strip():
                    sanitized.append({"role": "assistant", "content": content_str.strip()})
            elif role in ("system", "user"):
                if content_str.strip():
                    sanitized.append({"role": role, "content": content_str.strip()})
            else:
                if content_str.strip():
                    sanitized.append({"role": "user", "content": content_str.strip()})

        if not sanitized:
            sanitized.append({"role": "user", "content": "Continue."})
        return sanitized

    def _build_payload(
        self,
        messages: list[dict[str, str]],
        *,
        response_format: dict[str, Any] | None = None,
        temperature_override: float | None = None,
    ) -> dict[str, Any]:
        """Builds a strictly closed-contract payload without unsupported fields."""
        is_json_schema = isinstance(response_format, dict) and response_format.get("type") == "json_schema"
        temp = 0.0 if is_json_schema else (temperature_override if temperature_override is not None else self.temperature)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": temp,
            "stream": False,
        }
        if self.max_tokens is not None:
            payload["max_tokens"] = self.max_tokens
        if self.top_p is not None:
            payload["top_p"] = self.top_p
        if response_format is not None:
            payload["response_format"] = response_format
        return payload

    def _infer_async(self, payload: dict[str, Any], *, traceparent: str | None = None) -> dict[str, Any]:
        accepted = self._request_json(
            "POST",
            self.endpoints.async_submit_path,
            payload=payload,
            timeout=max(60.0, self.sync_timeout),
            traceparent=traceparent,
        )
        if not accepted or "request_id" not in accepted:
            raise RuntimeError(f"Invalid async submission response from AI gateway: {accepted}")

        rid = str(accepted["request_id"])
        self.last_request_id = rid
        results_path = self.endpoints.async_results_path.format(request_id=rid)
        cancel_path = self.endpoints.async_cancel_path.format(request_id=rid)

        deadline = time.monotonic() + self.max_poll_time
        try:
            while time.monotonic() < deadline:
                time.sleep(self.poll_interval)
                res = self._request_json(
                    "GET",
                    results_path,
                    timeout=30.0,
                    accept_statuses=(409,),
                    traceparent=traceparent,
                )
                if res is not None:
                    return res
        except (KeyboardInterrupt, Exception) as exc:
            try:
                self._request_json("POST", cancel_path, timeout=15.0, traceparent=traceparent)
            except Exception:
                pass
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise

        try:
            self._request_json("POST", cancel_path, timeout=15.0, traceparent=traceparent)
        except Exception:
            pass
        raise TimeoutError(f"AI gateway async job {rid} timed out after {self.max_poll_time}s")

    @staticmethod
    def _should_fallback_to_async(exc: GatewayAPIError) -> bool:
        if exc.status in (503, 504):
            return True
        if exc.status == 422:
            msg_low = (exc.message or "").lower()
            return any(token in msg_low for token in ("8000", "caracteres", "characters", "excede", "exceed", "async"))
        return False

    def _infer(
        self,
        messages: list[dict[str, str]],
        *,
        response_format: dict[str, Any] | None = None,
        temperature_override: float | None = None,
    ) -> dict[str, Any]:
        traceparent = self._new_traceparent() if self.traceparent_enabled else None
        self.last_traceparent = traceparent
        self.last_request_id = None

        payload = self._build_payload(
            messages,
            response_format=response_format,
            temperature_override=temperature_override,
        )
        total_chars = sum(len(m["content"]) for m in messages)
        use_async = self.execution_mode == "async" or (self.execution_mode == "auto" and total_chars > self.sync_char_limit)

        if not use_async:
            try:
                resp = self._request_json(
                    "POST",
                    self.endpoints.sync_path,
                    payload=payload,
                    timeout=self.sync_timeout,
                    traceparent=traceparent,
                )
            except GatewayAPIError as exc:
                if self.execution_mode == "auto" and self._should_fallback_to_async(exc):
                    resp = self._infer_async(payload, traceparent=traceparent)
                else:
                    raise
        else:
            resp = self._infer_async(payload, traceparent=traceparent)

        if not isinstance(resp, dict) or not resp.get("choices"):
            raise RuntimeError(f"Unexpected response structure from AI gateway: {resp}")

        if resp.get("request_id"):
            self.last_request_id = str(resp["request_id"])

        usage = resp.get("usage") or {}
        self.record_usage(
            prompt_tokens=usage.get("prompt_tokens") or 0,
            completion_tokens=usage.get("completion_tokens") or 0,
            total_tokens=usage.get("total_tokens"),
        )
        return resp

    def generate_text(self, prompt: str, system_prompt: str | None = None) -> str:
        messages = self._sanitize_messages([{"role": "user", "content": prompt}], system_prompt=system_prompt)
        resp = self._infer(messages, response_format={"type": "text"})
        return resp["choices"][0]["message"]["content"]

    def generate_json(self, prompt: str, system_prompt: str | None = None) -> dict[str, Any]:
        sys_text = (system_prompt or "") + "\nIMPORTANT: Respond ONLY with a valid JSON object, without markdown tags or comments."
        messages = self._sanitize_messages([{"role": "user", "content": prompt}], system_prompt=sys_text.strip())
        resp = self._infer(messages, response_format={"type": "text"}, temperature_override=0.0)
        raw_output = resp["choices"][0]["message"]["content"] or ""

        cleaned = raw_output.strip()
        if cleaned.startswith("```json"):
            cleaned = cleaned[7:]
        elif cleaned.startswith("```"):
            cleaned = cleaned[3:]
        cleaned = cleaned.removesuffix("```").strip()

        try:
            return json.loads(cleaned)
        except json.JSONDecodeError as exc:
            match = re.search(r"(\{.*\})", cleaned, re.DOTALL)
            if match:
                return json.loads(match.group(1))
            raise ValueError(f"Could not parse AI gateway response as JSON: {cleaned[:200]}") from exc

    def generate_chat(self, messages: list[dict[str, str]], system_prompt: str | None = None) -> str:
        sanitized = self._sanitize_messages(messages, system_prompt=system_prompt)
        resp = self._infer(sanitized, response_format={"type": "text"})
        return resp["choices"][0]["message"]["content"]

    def generate_chat_with_tools(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        system_prompt: str | None = None,
        tool_choice_mode: str = "auto",
    ) -> tuple[str | None, list[dict[str, Any]]]:
        if not tools or self.tool_calling == "disabled" or tool_choice_mode == "none":
            return self.generate_chat(messages, system_prompt=system_prompt), []

        tools_catalog = _compact_tools_prompt(tools)
        valid_names = set()
        for t in tools:
            fn = t.get("function", t) if isinstance(t, dict) else {}
            if fn.get("name"):
                valid_names.add(fn["name"])

        if self.tool_calling == "prompt":
            return self._generate_tools_via_prompt(messages, tools, tools_catalog, system_prompt)

        # Default: strict json_schema emulation
        mode_enum = ["tool_calls"] if tool_choice_mode == "required" else ["tool_calls", "final_answer"]
        protocol_instruction = (
            f"\n\n{tools_catalog}\n\n"
            "TOOL EXECUTION PROTOCOL (STRICT JSON):\n"
            "- If you need to inspect database objects, schemas, code, or documentation, set mode='tool_calls', "
            "populate tool_calls with {name, arguments_json} (where arguments_json is a valid JSON string), and leave final_answer empty.\n"
            "- Only when you have verified all facts and are ready to answer the user, set mode='final_answer', "
            "leave tool_calls as [], and put your complete response in final_answer."
        )
        full_sys = ((system_prompt or "") + protocol_instruction).strip()
        sanitized = self._sanitize_messages(messages, system_prompt=full_sys)

        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "agent_turn",
                "schema": {
                    "type": "object",
                    "properties": {
                        "mode": {"type": "string", "enum": mode_enum},
                        "tool_calls": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "arguments_json": {"type": "string"},
                                },
                                "required": ["name", "arguments_json"],
                                "additionalProperties": False,
                            },
                        },
                        "final_answer": {"type": "string"},
                    },
                    "required": ["mode", "tool_calls", "final_answer"],
                    "additionalProperties": False,
                },
            },
        }

        try:
            resp = self._infer(sanitized, response_format=response_format)
        except GatewayAPIError as exc:
            if exc.status == 422:
                return self._generate_tools_via_prompt(messages, tools, tools_catalog, system_prompt)
            raise

        choice = resp["choices"][0]
        raw_content = choice["message"]["content"] or ""
        if choice.get("finish_reason") == "length":
            raise RuntimeError("AI gateway truncated structured tool-calling JSON (finish_reason=length); increase max_tokens.")

        try:
            parsed = json.loads(raw_content)
        except json.JSONDecodeError:
            return extract_embedded_tool_calls(raw_content, tools=tools)

        mode = parsed.get("mode")
        raw_tcs = parsed.get("tool_calls") or []
        final_answer = (parsed.get("final_answer") or "").strip()

        if mode == "tool_calls" and raw_tcs:
            parsed_calls: list[dict[str, Any]] = []
            for idx, tc in enumerate(raw_tcs):
                fn_name = (tc.get("name") or "").strip()
                if valid_names and fn_name not in valid_names:
                    continue
                args_str = tc.get("arguments_json") or "{}"
                try:
                    args_dict = json.loads(args_str) if isinstance(args_str, str) else (args_str if isinstance(args_str, dict) else {})
                except Exception:
                    args_dict = {}
                parsed_calls.append(
                    {
                        "id": f"call_{fn_name}_{idx}",
                        "name": fn_name,
                        "arguments": args_dict,
                    }
                )
            if parsed_calls:
                return None, parsed_calls

        return final_answer or None, []

    def _generate_tools_via_prompt(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tools_catalog: str,
        system_prompt: str | None = None,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        prompt_instr = (
            f'\n\n{tools_catalog}\n\nTo invoke a tool, respond with <tool_call>{{"name": "...", "arguments": {{...}}}}</tool_call>.'
        )
        full_sys = ((system_prompt or "") + prompt_instr).strip()
        sanitized = self._sanitize_messages(messages, system_prompt=full_sys)
        resp = self._infer(sanitized, response_format={"type": "text"})
        content = resp["choices"][0]["message"]["content"] or ""
        return extract_embedded_tool_calls(content, tools=tools)

    def list_models(self) -> list[dict[str, str]]:
        model_id = self.model or "default"
        return [{"id": model_id, "name": model_id}]

    def test_connection(self, timeout: float = 15.0) -> dict[str, Any]:
        """Performs an active connectivity, TLS, and authentication check against the AI gateway."""
        if self.ca_bundle:
            from pathlib import Path

            if not Path(self.ca_bundle).expanduser().exists():
                return {
                    "success": False,
                    "error_type": "ca_bundle",
                    "error": f"CA bundle file not found: {self.ca_bundle}",
                }

        traceparent = self._new_traceparent() if self.traceparent_enabled else None
        payload = self._build_payload(
            [{"role": "user", "content": "ok"}],
            response_format={"type": "text"},
            temperature_override=0.0,
        )
        payload["max_tokens"] = 1

        clean_path = self.endpoints.sync_path if self.endpoints.sync_path.startswith("/") else f"/{self.endpoints.sync_path}"
        url = f"{self.base_url}{clean_path}"
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body_bytes,
            headers=self._build_headers(traceparent=traceparent),
            method="POST",
        )
        ssl_ctx = self._build_ssl_context()
        start = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
                data = json.loads(raw) if raw.strip() else {}
                return {
                    "success": True,
                    "status": getattr(resp, "status", 200),
                    "latency_ms": elapsed_ms,
                    "model": data.get("model") or self.model,
                    "traceparent": traceparent,
                }
        except urllib.error.HTTPError as exc:
            elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
            raw_err = exc.read().decode("utf-8", errors="replace")
            err_msg = raw_err[:200].strip() or f"HTTP {exc.code}"
            err_code = None
            try:
                parsed = json.loads(raw_err)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                    err_code = parsed["error"].get("code")
                    err_msg = parsed["error"].get("message") or err_msg
            except Exception:
                pass
            return {
                "success": False,
                "status": exc.code,
                "error_type": "auth" if exc.code in (401, 403) else "http",
                "code": err_code,
                "error": err_msg,
                "latency_ms": elapsed_ms,
                "traceparent": traceparent,
            }
        except urllib.error.URLError as exc:
            reason = exc.reason
            is_ssl = isinstance(reason, ssl.SSLError) or "CERTIFICATE" in str(reason).upper() or "SSL" in str(reason).upper()
            return {
                "success": False,
                "error_type": "tls" if is_ssl else "network",
                "error": str(reason),
                "traceparent": traceparent,
            }
        except Exception as exc:
            return {
                "success": False,
                "error_type": "unknown",
                "error": str(exc),
                "traceparent": traceparent,
            }

    @staticmethod
    def _encode_multipart_file(field_name: str, filename: str, content: bytes, mime_type: str) -> tuple[bytes, str]:
        boundary = f"----LeaiBoundary{secrets.token_hex(12)}"
        safe_name = filename.replace('"', "_")
        lines = [
            f"--{boundary}\r\n".encode("utf-8"),
            f'Content-Disposition: form-data; name="{field_name}"; filename="{safe_name}"\r\n'.encode("utf-8"),
            f"Content-Type: {mime_type}\r\n\r\n".encode("utf-8"),
            content,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ]
        return b"".join(lines), f"multipart/form-data; boundary={boundary}"

    def _extract_async(
        self,
        body_bytes: bytes,
        content_type: str,
        *,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        accepted = self._request_raw(
            "POST",
            self.endpoints.extract_async_path,
            body_bytes=body_bytes,
            content_type=content_type,
            timeout=120.0,
            traceparent=traceparent,
        )
        if not accepted or "request_id" not in accepted:
            raise RuntimeError(f"Invalid async extraction response from AI gateway: {accepted}")

        rid = str(accepted["request_id"])
        self.last_request_id = rid
        results_path = self.endpoints.extract_results_path.format(request_id=rid)
        cancel_path = self.endpoints.extract_cancel_path.format(request_id=rid)
        poll_s = max(3.0, self.poll_interval)
        deadline = time.monotonic() + self.max_poll_time

        try:
            while time.monotonic() < deadline:
                time.sleep(poll_s)
                res = self._request_json("GET", results_path, timeout=30.0, traceparent=traceparent)
                if not isinstance(res, dict):
                    continue
                status = res.get("status")
                if status == "success":
                    resultado = res.get("resultado")
                    if not isinstance(resultado, dict):
                        raise RuntimeError(f"Extraction {rid} succeeded without result payload.")
                    return resultado
                if status in ("error", "cancelled", "canceled"):
                    raise RuntimeError(f"Extraction {rid} terminated with status '{status}'.")
        except (KeyboardInterrupt, Exception) as exc:
            if not isinstance(exc, RuntimeError):
                try:
                    self._request_json("POST", cancel_path, timeout=15.0, traceparent=traceparent)
                except Exception:
                    pass
            raise

        try:
            self._request_json("POST", cancel_path, timeout=15.0, traceparent=traceparent)
        except Exception:
            pass
        raise TimeoutError(f"AI gateway extraction job {rid} timed out after {self.max_poll_time}s")

    def extract_bytes(
        self,
        content: bytes,
        filename: str,
        mime_type: str = "text/plain",
        *,
        force_async: bool = False,
    ) -> dict[str, Any]:
        """Extracts text from raw bytes via sync/async gateway endpoints and returns contract C1."""
        traceparent = self._new_traceparent() if self.traceparent_enabled else None
        self.last_traceparent = traceparent
        self.last_request_id = None

        body_bytes, content_type = self._encode_multipart_file("file", filename, content, mime_type)
        sync_byte_limit = 20_000_000

        if not force_async and len(content) <= sync_byte_limit:
            try:
                res = self._request_raw(
                    "POST",
                    self.endpoints.extract_sync_path,
                    body_bytes=body_bytes,
                    content_type=content_type,
                    timeout=60.0,
                    traceparent=traceparent,
                )
                if isinstance(res, dict):
                    if res.get("request_id"):
                        self.last_request_id = str(res["request_id"])
                    return res
            except GatewayAPIError as exc:
                if exc.status not in (413, 504):
                    raise

        return self._extract_async(body_bytes, content_type, traceparent=traceparent)

    def rag_index(self, extraction_result: dict[str, Any], *, timeout: float = 300.0) -> dict[str, Any]:
        """Indexes a C1 extraction payload into the gateway RAG archive."""
        traceparent = self._new_traceparent() if self.traceparent_enabled else None
        self.last_traceparent = traceparent
        res = self._request_json(
            "POST",
            self.endpoints.rag_index_path,
            payload={"resultado": extraction_result},
            timeout=timeout,
            traceparent=traceparent,
        )
        return res or {}

    def rag_list(self, limit: int = 100, after: str | None = None) -> dict[str, Any]:
        """Lists documents indexed by the active credential in the RAG archive."""
        traceparent = self._new_traceparent() if self.traceparent_enabled else None
        self.last_traceparent = traceparent
        params: dict[str, Any] = {"limite": max(1, min(500, int(limit)))}
        if after:
            params["apos"] = after
        query = urllib.parse.urlencode(params)
        sep = "&" if "?" in self.endpoints.rag_list_path else "?"
        res = self._request_json(
            "GET",
            f"{self.endpoints.rag_list_path}{sep}{query}",
            timeout=30.0,
            traceparent=traceparent,
        )
        return res or {"documentos": [], "proximo": None}

    def rag_list_all(self, limit: int = 100) -> list[dict[str, Any]]:
        """Paginates through all documents indexed by the active credential."""
        docs: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            page = self.rag_list(limit=limit, after=cursor)
            docs.extend(page.get("documentos") or [])
            cursor = page.get("proximo")
            if not cursor:
                break
        return docs

    def rag_search(self, query: str, top_k: int = 5, min_score: float | None = None) -> dict[str, Any]:
        """Searches chunks in the gateway RAG archive."""
        traceparent = self._new_traceparent() if self.traceparent_enabled else None
        self.last_traceparent = traceparent
        payload: dict[str, Any] = {"consulta": query, "top_k": max(1, min(50, int(top_k)))}
        if min_score is not None:
            payload["score_minimo"] = float(min_score)
        res = self._request_json(
            "POST",
            self.endpoints.rag_search_path,
            payload=payload,
            timeout=30.0,
            traceparent=traceparent,
        )
        return res or {"total": 0, "trechos": []}

    def rag_delete(self, request_id: str) -> dict[str, Any]:
        """Removes all chunks of a document from the gateway RAG archive by request_id."""
        traceparent = self._new_traceparent() if self.traceparent_enabled else None
        self.last_traceparent = traceparent
        path = self.endpoints.rag_delete_path.format(request_id=urllib.parse.quote(request_id, safe=""))
        res = self._request_json("DELETE", path, timeout=30.0, traceparent=traceparent)
        return res or {}
