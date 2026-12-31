"""Phase 2 independent Gemini connectivity diagnostic.

This script is intentionally independent from the application's chat graph and
from the ``GeminiClient`` wrapper for its primary layer. It:

  1. inspects the real ``.env`` file safely (hygiene, key metadata, model id;
     NEVER prints the key value);
  2. checks DNS -> TCP -> TLS with timings and classifies transport failures;
  3. runs layered live tests with per-layer timing:
       A1  direct REST call (httpx) to ``generateContent``
       A2  direct ``google-genai`` SDK call
       B   ``langchain_google_genai.ChatGoogleGenerativeAI`` invoke
       C   existing project LLM factory (``GeminiClient._default_model_factory``)
       D   minimal LangGraph node calling the same model
  4. prints the actual response text and duration for every layer;
  5. classifies failures into DNS / TCP connect / TLS / connect timeout /
     read timeout / HTTP 400 / 401 / 403 / 404 (invalid model) / 429 / 5xx /
     SDK error / invalid model-project;
  6. treats TCP/TLS reachability as *network only* — never as API success.

Exit code 0 only when a direct independent layer (A1 or A2) returns the actual
model text containing ``GEMINI_OK``.

Usage (from the project root):

    .\\venv\\Scripts\\python.exe scripts\\test_gemini_connectivity.py
    .\\venv\\Scripts\\python.exe scripts\\test_gemini_connectivity.py --layers A1,A2
    .\\venv\\Scripts\\python.exe scripts\\test_gemini_connectivity.py --model gemini-3.5-flash --timeout 30
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import socket
import ssl
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

HOST = "generativelanguage.googleapis.com"
PORT = 443
DEFAULT_PROMPT = "Reply with exactly: GEMINI_OK"
EXPECTED = "GEMINI_OK"
DEFAULT_MODEL_FALLBACK = "gemini-3.5-flash"

SECRET_ENV_NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY")

RETRYABLE_CATEGORIES = {
    "http_429_rate_limited",
    "http_5xx_server_error",
    "read_timeout",
    "connect_timeout",
    "tcp_connect_failure",
}


# --------------------------------------------------------------------------- #
# Safe formatting helpers (never leak the key)
# --------------------------------------------------------------------------- #
def sanitize(text: Any, secret: str | None) -> str:
    s = "" if text is None else str(text)
    if secret:
        s = s.replace(secret, "<redacted>")
        enc = quote(secret, safe="")
        if enc != secret:
            s = s.replace(enc, "<redacted>")
    s = re.sub(
        r"(?i)(key|api_key|apikey|x-goog-api-key)([\s=:\"']+)([A-Za-z0-9._\-]{6,})",
        r"\1\2<redacted>",
        s,
    )
    s = re.sub(r"\s+", " ", s).strip()
    return s[:500]


def key_metadata(value: str | None) -> dict[str, Any]:
    """Describe a key without revealing any part of it."""
    if value is None:
        return {"present": False}
    stripped = value.strip()
    return {
        "present": True,
        "length": len(value),
        "stripped_length": len(stripped),
        "outer_whitespace": value != stripped,
        "quoted": len(stripped) >= 2 and stripped[0] in "\"'" and stripped[-1] == stripped[0],
        "internal_whitespace": any(ch.isspace() for ch in stripped),
        "starts_with_AIza": stripped.startswith("AIza"),
        "starts_with_AQ": stripped.startswith("AQ.") or stripped.startswith("AQ"),
        "has_control_chars": any(ord(ch) < 32 for ch in value),
    }


def read_dotenv(path: Path) -> tuple[dict[str, str], dict[str, Any]]:
    """Minimal independent .env parser + hygiene report (no external deps)."""
    report: dict[str, Any] = {"path": str(path), "exists": path.exists()}
    values: dict[str, str] = {}
    if not path.exists():
        return values, report
    raw = path.read_bytes()
    report.update(
        {
            "size_bytes": len(raw),
            "utf8_bom": raw[:3] == b"\xef\xbb\xbf",
            "crlf_lines": raw.count(b"\r\n"),
            "lf_lines": raw.count(b"\n"),
        }
    )
    text = raw.decode("utf-8-sig", errors="replace")
    keys: list[str] = []
    flags: dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            keys.append(f"<malformed:{len(stripped)}chars>")
            continue
        name, value = stripped.split("=", 1)
        name = name.strip()
        if name.startswith("export "):
            name = name[len("export "):].strip()
        keys.append(name)
        # strip one layer of matching quotes, as python-dotenv does for simple values
        clean = value
        if len(clean) >= 2 and clean[0] in "\"'" and clean[-1] == clean[0]:
            clean = clean[1:-1]
        values[name] = clean
        if name in SECRET_ENV_NAMES:
            flags[name] = key_metadata(value)
        elif name in ("GEMINI_MODEL", "AI_GEMINI_TIMEOUT_SECONDS", "AI_GEMINI_MAX_RETRIES", "AI_GEMINI_MAX_OUTPUT_TOKENS", "AI_GEMINI_THINKING_BUDGET"):
            flags[name] = {"raw": value, "outer_whitespace": value != value.strip(), "quoted": value != value.strip("\"'") and value[:1] in "\"'"}
    report["keys"] = keys
    report["secret_metadata"] = {k: v for k, v in flags.items() if k in SECRET_ENV_NAMES}
    report["config_values"] = {k: v for k, v in flags.items() if k not in SECRET_ENV_NAMES}
    # non-secret project hints
    if "GEMINI_API_PROJECT_NAME" in values:
        report["project_name_set"] = bool(values["GEMINI_API_PROJECT_NAME"].strip())
    if "GEMINI_PROJECT_NUMBER" in values:
        report["project_number_set"] = bool(values["GEMINI_PROJECT_NUMBER"].strip())
    # explicit flag if the env file contains real-looking key material
    for k in SECRET_ENV_NAMES:
        meta = flags.get(k)
        if isinstance(meta, dict) and meta.get("present"):
            report[f"{k.lower()}_looks_like_standard_AIza"] = meta.get("starts_with_AIza", False)
    return values, report


# --------------------------------------------------------------------------- #
# Error classification
# --------------------------------------------------------------------------- #
def _exc_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    return chain


def classify_http_error(status: int | None, body_text: str, secret: str | None) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    msg = ""
    api_status = ""
    try:
        data = json.loads(body_text)
        err = data.get("error") if isinstance(data, dict) else None
        if isinstance(err, dict):
            parsed = err
            msg = str(err.get("message") or "")
            api_status = str(err.get("status") or "")
    except Exception:
        msg = body_text or ""
    safe_msg = sanitize(msg, secret)

    category = f"http_{status or 'unknown'}"
    lower = msg.lower()
    if status == 400:
        if "api key" in lower or "api_key_invalid" in lower or "key not valid" in lower:
            category = "invalid_api_key"
        elif "project" in lower:
            category = "invalid_model_project"
        else:
            category = "http_400_invalid_argument"
    elif status == 401:
        category = "http_401_unauthenticated"
    elif status == 403:
        category = "invalid_model_project" if "project" in lower else "http_403_permission_denied"
    elif status == 404:
        if "model" in lower:
            category = "invalid_model"
        elif "project" in lower:
            category = "invalid_model_project"
        else:
            category = "http_404_not_found"
    elif status == 429:
        category = "http_429_rate_limited"
    elif status is not None and 500 <= status <= 599:
        category = f"http_5xx_server_error"
    return {
        "category": category,
        "http_status": status,
        "api_status": api_status or None,
        "message": safe_msg,
        "raw_error": parsed or None,
    }


def classify_exception(exc: BaseException, secret: str | None, *, phase: str = "request") -> dict[str, Any]:
    """Classify a transport/SDK exception without leaking secrets."""
    chain = _exc_chain(exc)
    names = [type(e).__name__ for e in chain]
    detail: dict[str, Any] = {
        "category": "sdk_error",
        "exception_types": names,
        "http_status": None,
        "api_status": None,
        "message": sanitize(str(exc), secret),
        "phase": phase,
    }
    # HTTP status carried directly by SDK errors (google.genai APIError.code, httpx.HTTPStatusError)
    for e in chain:
        status = None
        if isinstance(getattr(e, "code", None), int):
            status = e.code
        elif isinstance(getattr(e, "status_code", None), int):
            status = e.status_code
        if isinstance(status, int) and 100 <= status <= 599:
            detail["http_status"] = status
        api_status = getattr(e, "status", None)
        if isinstance(api_status, str) and api_status.isupper():
            detail["api_status"] = api_status
        msg = getattr(e, "message", None)
        if isinstance(msg, str) and msg:
            detail["message"] = sanitize(msg, secret)

    # transport-first classification
    if any(isinstance(e, socket.gaierror) for e in chain):
        detail["category"] = "dns_failure"
        return detail
    if any("ConnectTimeout" in n for n in names):
        detail["category"] = "connect_timeout"
        return detail
    if any("ReadTimeout" in n for n in names):
        detail["category"] = "read_timeout"
        return detail
    if any(isinstance(e, ssl.SSLError) for e in chain):
        detail["category"] = "tls_failure"
        return detail
    if any(isinstance(e, (socket.timeout, TimeoutError)) for e in chain) or any("Timeout" in n for n in names):
        detail["category"] = "connect_timeout" if phase == "connect" else "read_timeout"
        return detail
    if any(isinstance(e, (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)) for e in chain):
        detail["category"] = "tcp_connect_failure"
        return detail
    if any(isinstance(e, OSError) for e in chain) and detail["http_status"] is None:
        detail["category"] = "tcp_connect_failure"
        return detail

    if detail["http_status"] is not None:
        classified = classify_http_error(detail["http_status"], detail["message"], secret)
        detail["category"] = classified["category"]
        if classified.get("api_status"):
            detail["api_status"] = classified["api_status"]
        return detail

    lower = detail["message"].lower()
    if "api key" in lower and ("not valid" in lower or "invalid" in lower):
        detail["category"] = "invalid_api_key"
    elif "timeout" in lower or "timed out" in lower:
        detail["category"] = "read_timeout"
    elif "name or service not known" in lower or "getaddrinfo" in lower:
        detail["category"] = "dns_failure"
    return detail


# --------------------------------------------------------------------------- #
# Network pre-checks (DNS / TCP / TLS)
# --------------------------------------------------------------------------- #
def check_network(timeout: float) -> dict[str, Any]:
    out: dict[str, Any] = {}
    t0 = time.perf_counter()
    try:
        infos = socket.getaddrinfo(HOST, PORT, type=socket.SOCK_STREAM)
        addrs = sorted({info[4][0] for info in infos})
        out["dns"] = {"ok": True, "duration_ms": round((time.perf_counter() - t0) * 1000, 1), "addresses": addrs[:6]}
    except Exception as exc:  # noqa: BLE001
        out["dns"] = {"ok": False, "duration_ms": round((time.perf_counter() - t0) * 1000, 1), "error": classify_exception(exc, None, phase="connect")}
        out["tcp"] = {"skipped": True}
        out["tls"] = {"skipped": True}
        return out

    t0 = time.perf_counter()
    sock = None
    try:
        sock = socket.create_connection((HOST, PORT), timeout=min(timeout, 10.0))
        out["tcp"] = {"ok": True, "duration_ms": round((time.perf_counter() - t0) * 1000, 1)}
    except Exception as exc:  # noqa: BLE001
        out["tcp"] = {"ok": False, "duration_ms": round((time.perf_counter() - t0) * 1000, 1), "error": classify_exception(exc, None, phase="connect")}
        out["tls"] = {"skipped": True}
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        return out

    t0 = time.perf_counter()
    try:
        ctx = ssl.create_default_context()
        with ctx.wrap_socket(sock, server_hostname=HOST) as tls_sock:
            out["tls"] = {
                "ok": True,
                "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                "tls_version": tls_sock.version(),
            }
    except Exception as exc:  # noqa: BLE001
        out["tls"] = {"ok": False, "duration_ms": round((time.perf_counter() - t0) * 1000, 1), "error": classify_exception(exc, None, phase="connect")}
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return out


# --------------------------------------------------------------------------- #
# Response text extraction
# --------------------------------------------------------------------------- #
def extract_sdk_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str) and text:
        return text
    candidates = getattr(response, "candidates", None) or []
    parts: list[str] = []
    for cand in candidates:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", None) or []:
            t = getattr(part, "text", None)
            if isinstance(t, str):
                parts.append(t)
    return "".join(parts)


def extract_langchain_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(getattr(block, "text", None), str):
                parts.append(block.text)
        return " ".join(parts)
    return str(content or "")


def match_ok(text: str | None) -> bool:
    return bool(text) and EXPECTED in text


# --------------------------------------------------------------------------- #
# Layer A1: direct REST (httpx)
# --------------------------------------------------------------------------- #
def layer_rest(*, api_key: str, model: str, prompt: str, timeout: float) -> dict[str, Any]:
    import httpx

    url = f"https://{HOST}/v1beta/models/{model}:generateContent"
    generation_config: dict[str, Any] = {"temperature": 0, "maxOutputTokens": 512}
    if model.lower().startswith("gemini-3"):
        # Gemini 3 Flash spends reasoning tokens by default; give the reply room.
        generation_config["thinkingConfig"] = {"thinkingBudget": 0}
    payload = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": generation_config,
    }
    headers = {"x-goog-api-key": api_key, "content-type": "application/json"}
    started = time.perf_counter()
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=min(timeout, 10.0)), follow_redirects=False) as client:
            resp = client.post(url, headers=headers, json=payload)
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        body = resp.text
        if resp.status_code == 200:
            text = ""
            usage = None
            try:
                data = resp.json()
                usage = data.get("usageMetadata")
                for cand in data.get("candidates", []) or []:
                    for part in (cand.get("content") or {}).get("parts", []) or []:
                        if isinstance(part.get("text"), str):
                            text += part["text"]
            except Exception as exc:  # noqa: BLE001
                return {
                    "layer": "A1-rest", "ok": False, "matched": False, "duration_ms": duration_ms,
                    "error": {"category": "sdk_error", "message": f"HTTP 200 but invalid JSON body: {sanitize(str(exc), api_key)}"},
                }
            return {
                "layer": "A1-rest", "ok": True, "matched": match_ok(text), "text": text.strip(),
                "http_status": 200, "duration_ms": duration_ms, "usage": usage, "model": model,
            }
        error = classify_http_error(resp.status_code, body, api_key)
        # Try to list available models on HTTP errors (helpful for 404 invalid model / 400 bad key)
        error["available_models"] = list_models_hint(api_key=api_key, client_timeout=min(timeout, 10.0))
        return {
            "layer": "A1-rest", "ok": False, "matched": False, "http_status": resp.status_code,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1), "error": error, "model": model,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "layer": "A1-rest", "ok": False, "matched": False, "model": model,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": classify_exception(exc, api_key, phase="request"),
        }


def list_models_hint(*, api_key: str, client_timeout: float) -> dict[str, Any]:
    """Best-effort model listing after an HTTP error; never prints the key."""
    import httpx

    try:
        with httpx.Client(timeout=httpx.Timeout(client_timeout, connect=min(client_timeout, 5.0))) as client:
            resp = client.get(
                f"https://{HOST}/v1beta/models",
                params={"pageSize": 100},
                headers={"x-goog-api-key": api_key},
            )
        if resp.status_code != 200:
            return {"http_status": resp.status_code}
        data = resp.json()
        names = [m.get("name", "").removeprefix("models/") for m in data.get("models", []) if isinstance(m, dict)]
        gemini = [n for n in names if "gemini" in n.lower()]
        return {"http_status": 200, "total": len(names), "gemini_models": gemini[:25]}
    except Exception as exc:  # noqa: BLE001
        return {"error": classify_exception(exc, api_key, phase="request")}


# --------------------------------------------------------------------------- #
# Layer A2: direct google-genai SDK
# --------------------------------------------------------------------------- #
def layer_sdk(*, api_key: str, model: str, prompt: str, timeout: float) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        from google import genai
        from google.genai import types

        http_options = types.HttpOptions(
            timeout=int(timeout * 1000),
            retry_options=types.HttpRetryOptions(attempts=1),
        )
        client = genai.Client(api_key=api_key, http_options=http_options)
        config_kwargs: dict[str, Any] = {"temperature": 0, "max_output_tokens": 512}
        if model.lower().startswith("gemini-3"):
            config_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(**config_kwargs),
        )
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        text = extract_sdk_text(response).strip()
        usage = getattr(response, "usage_metadata", None)
        usage_dict = None
        if usage is not None:
            usage_dict = {
                "prompt_tokens": getattr(usage, "prompt_token_count", None),
                "completion_tokens": getattr(usage, "candidates_token_count", None),
                "total_tokens": getattr(usage, "total_token_count", None),
            }
        return {
            "layer": "A2-sdk", "ok": True, "matched": match_ok(text), "text": text,
            "http_status": 200, "duration_ms": duration_ms, "usage": usage_dict, "model": model,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "layer": "A2-sdk", "ok": False, "matched": False, "model": model,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": classify_exception(exc, api_key, phase="request"),
        }


# --------------------------------------------------------------------------- #
# Layer B: ChatGoogleGenerativeAI
# --------------------------------------------------------------------------- #
def build_chat_google(*, api_key: str, model: str, timeout: float, max_output_tokens: int = 512):
    from langchain_google_genai import ChatGoogleGenerativeAI

    kwargs: dict[str, Any] = {
        "model": model,
        "google_api_key": api_key,
        "max_retries": 0,
        "timeout": timeout,
        "max_output_tokens": max_output_tokens,
        "temperature": 0,
    }
    if model.lower().startswith("gemini-3"):
        # Gemini 3 Flash spends reasoning tokens by default; keep budget for visible text.
        kwargs["thinking_budget"] = 0
    return ChatGoogleGenerativeAI(**kwargs)


def layer_langchain(*, api_key: str, model: str, prompt: str, timeout: float) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        from langchain_core.messages import HumanMessage

        llm = build_chat_google(api_key=api_key, model=model, timeout=timeout)
        resp = llm.invoke([HumanMessage(content=prompt)])
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        text = extract_langchain_text(getattr(resp, "content", resp)).strip()
        usage = getattr(resp, "usage_metadata", None)
        return {
            "layer": "B-ChatGoogleGenerativeAI", "ok": True, "matched": match_ok(text),
            "text": text, "http_status": 200, "duration_ms": duration_ms,
            "usage": usage if isinstance(usage, dict) else None, "model": model,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "layer": "B-ChatGoogleGenerativeAI", "ok": False, "matched": False, "model": model,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": classify_exception(exc, api_key, phase="request"),
        }


# --------------------------------------------------------------------------- #
# Layer C: existing project LLM factory
# --------------------------------------------------------------------------- #
def layer_project_factory(*, api_key: str, model: str, prompt: str, timeout: float) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        from app.conversational_ai.llm.gemini_client import GeminiClient
        from app.core.config import load_ai_settings
        from langchain_core.messages import HumanMessage

        settings = load_ai_settings()
        effective_model = model or settings.gemini_model
        effective_timeout = min(float(settings.gemini_timeout_seconds), float(timeout))
        llm = GeminiClient._default_model_factory(
            effective_model,
            api_key,
            effective_timeout,
            settings.gemini_max_output_tokens,
            settings.gemini_thinking_budget,
        )
        resp = llm.invoke([HumanMessage(content=prompt)])
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        text = extract_langchain_text(getattr(resp, "content", resp)).strip()
        usage = getattr(resp, "usage_metadata", None)
        return {
            "layer": "C-project-factory", "ok": True, "matched": match_ok(text),
            "text": text, "http_status": 200, "duration_ms": duration_ms,
            "usage": usage if isinstance(usage, dict) else None, "model": effective_model,
            "effective_timeout": effective_timeout,
            "settings": {
                "gemini_model": settings.gemini_model,
                "gemini_timeout_seconds": settings.gemini_timeout_seconds,
                "gemini_max_retries": settings.gemini_max_retries,
                "gemini_max_output_tokens": settings.gemini_max_output_tokens,
                "gemini_thinking_budget": settings.gemini_thinking_budget,
                "gemini_key_source": settings.gemini_key_source,
            },
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "layer": "C-project-factory", "ok": False, "matched": False, "model": model,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": classify_exception(exc, api_key, phase="request"),
        }


def layer_project_ping(*, timeout: float) -> dict[str, Any]:
    """Existing GeminiClient.ping() with its own safe classifier."""
    started = time.perf_counter()
    try:
        from app.conversational_ai.llm.gemini_client import GeminiClient
        from app.core.config import load_ai_settings

        settings = load_ai_settings()
        client = GeminiClient(settings)
        result = client.ping(timeout_seconds=timeout)
        return {
            "layer": "C2-project-ping", "ok": bool(result.get("ok")), "matched": bool(result.get("ok")),
            "text": None, "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "ping": result,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "layer": "C2-project-ping", "ok": False, "matched": False,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": classify_exception(exc, None, phase="request"),
        }


# --------------------------------------------------------------------------- #
# Layer D: minimal LangGraph node
# --------------------------------------------------------------------------- #
def layer_langgraph(*, api_key: str, model: str, prompt: str, timeout: float) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        from langchain_core.messages import HumanMessage
        from langgraph.graph import END, START, StateGraph
        from typing import TypedDict

        class State(TypedDict, total=False):
            message: str
            answer: str
            model: str

        def gemini_node(state: State) -> State:
            llm = build_chat_google(api_key=api_key, model=model, timeout=timeout)
            resp = llm.invoke([HumanMessage(content=state["message"])])
            return {"answer": extract_langchain_text(getattr(resp, "content", resp)).strip(), "model": model}

        builder = StateGraph(State)
        builder.add_node("gemini", gemini_node)
        builder.add_edge(START, "gemini")
        builder.add_edge("gemini", END)
        graph = builder.compile()
        result = graph.invoke({"message": prompt})
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        text = (result or {}).get("answer", "")
        return {
            "layer": "D-langgraph-node", "ok": True, "matched": match_ok(text),
            "text": text, "http_status": 200, "duration_ms": duration_ms, "model": model,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "layer": "D-langgraph-node", "ok": False, "matched": False, "model": model,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "error": classify_exception(exc, api_key, phase="request"),
        }


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def print_result(result: dict[str, Any]) -> None:
    name = result.get("layer")
    if result.get("ok"):
        mark = "SUCCESS" if result.get("matched") else "NO_MATCH"
        print(f"[{name}] {mark} in {result.get('duration_ms')} ms (model={result.get('model')})")
        print(f"    response_text: {result.get('text')!r}")
        if result.get("usage"):
            print(f"    usage: {result.get('usage')}")
    else:
        err = result.get("error") or {}
        print(f"[{name}] FAILED in {result.get('duration_ms')} ms (model={result.get('model')})")
        print(f"    category={err.get('category')} http_status={err.get('http_status')} api_status={err.get('api_status')}")
        if err.get("exception_types"):
            print(f"    exception_types={err.get('exception_types')}")
        if err.get("message"):
            print(f"    message={err.get('message')!r}")
        if err.get("available_models"):
            print(f"    available_models={err.get('available_models')}")
        if err.get("phase"):
            print(f"    phase={err.get('phase')}")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase 2 independent Gemini connectivity diagnostic (never prints keys).")
    parser.add_argument("--layers", default="A1,A2,B,C,D", help="Comma-separated layers to run (A1,A2,B,C,D). C2 ping is included with C.")
    parser.add_argument("--model", default="", help="Override model id (default: .env GEMINI_MODEL or project default).")
    parser.add_argument("--timeout", type=float, default=30.0, help="Per-attempt timeout in seconds (default 30).")
    parser.add_argument("--retries", type=int, default=1, help="Extra attempts for transient failures (429/5xx/timeouts); default 1.")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT, help="Prompt text (default: exact GEMINI_OK reply).")
    args = parser.parse_args(argv)

    layers = {x.strip().upper() for x in args.layers.split(",") if x.strip()}
    # Suppress library log lines so the diagnostic output stays single-stream and machine-readable.
    logging.disable(logging.CRITICAL)
    print("=== Phase 2 Gemini connectivity diagnostic ===")
    print(f"timestamp_utc: {datetime.now(timezone.utc).isoformat()}")
    print(f"python: {sys.version.split()[0]}  cwd: {ROOT}")
    print(f"prompt: {args.prompt!r}  expected_token: {EXPECTED}")
    print("NOTE: TCP/TLS reachability is checked separately and is NOT treated as API success.")
    print()

    # ---- Local package versions ------------------------------------------ #
    print("--- [local packages] ---")
    try:
        import importlib.metadata as md

        for pkg in ("google-genai", "langchain-google-genai", "langchain-core", "langgraph", "httpx"):
            try:
                print(f"  {pkg}: {md.version(pkg)}")
            except Exception:
                print(f"  {pkg}: NOT INSTALLED")
    except Exception as exc:  # noqa: BLE001
        print(f"  version lookup failed: {type(exc).__name__}")
    print()

    # ---- .env inspection -------------------------------------------------- #
    env_path = ROOT / ".env"
    dotenv_values, env_report = read_dotenv(env_path)
    print("--- [.env inspection] ---")
    print(f"  path: {env_report.get('path')} exists={env_report.get('exists')}")
    if env_report.get("exists"):
        print(f"  size_bytes={env_report.get('size_bytes')} utf8_bom={env_report.get('utf8_bom')} crlf={env_report.get('crlf_lines')} lf={env_report.get('lf_lines')}")
        print(f"  keys: {env_report.get('keys')}")
        for key_name, meta in (env_report.get("secret_metadata") or {}).items():
            print(f"  {key_name} metadata: {meta}")
        for k, v in (env_report.get("config_values") or {}).items():
            print(f"  {k}: {v}")
        print(f"  project_name_set={env_report.get('project_name_set')} project_number_set={env_report.get('project_number_set')}")
        # Detect the credential type hint without printing the value
        key_val = dotenv_values.get("GEMINI_API_KEY") or dotenv_values.get("GOOGLE_API_KEY") or ""
        if key_val and not key_val.strip().startswith("AIza"):
            print("  WARNING: key does not start with 'AIza' (standard Gemini API key prefix). It may be an OAuth/ephemeral/other credential. Value not printed.")
    # Process env overrides (names only)
    env_override_names = [k for k in SECRET_ENV_NAMES if k in os.environ]
    print(f"  process_env_secret_overrides: {env_override_names or 'none'}")
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        if k in os.environ:
            v = os.environ[k]
            safe_v = re.sub(r"//[^/@]+@", "//<redacted>@", v)
            print(f"  env {k}={safe_v}")
    print()

    # Resolve effective key/model using the project's own settings loader, but
    # only print metadata. The key used is exactly what production would load.
    try:
        from app.core.config import load_ai_settings

        settings = load_ai_settings()
        using_project_settings = True
    except Exception as exc:  # noqa: BLE001
        settings = None
        using_project_settings = False
        print(f"[settings] load_ai_settings failed: {type(exc).__name__}: {str(exc)[:200]}")

    if using_project_settings and settings is not None:
        api_key = settings.gemini_api_key or ""
        project_model = settings.gemini_model
        print("--- [effective project settings] ---")
        print(f"  gemini_model={project_model!r} key_source={settings.gemini_key_source!r}")
        print(f"  key_metadata={key_metadata(api_key)}")
        print(f"  timeout_seconds={settings.gemini_timeout_seconds} max_retries={settings.gemini_max_retries} max_output_tokens={settings.gemini_max_output_tokens} thinking_budget={settings.gemini_thinking_budget}")
    else:
        api_key = dotenv_values.get("GEMINI_API_KEY") or dotenv_values.get("GOOGLE_API_KEY") or ""
        project_model = (dotenv_values.get("GEMINI_MODEL") or DEFAULT_MODEL_FALLBACK).strip()
    model = (args.model or project_model or DEFAULT_MODEL_FALLBACK).strip()
    print(f"  resolved_model={model!r}")
    if not api_key:
        print("RESULT: FAILED — no Gemini API key found in .env or process environment (key not printed).")
        return 2
    if any(ch.isspace() for ch in api_key.strip()) or api_key != api_key.strip():
        print("WARNING: key contains outer/internal whitespace; layers use the stripped value.")
    api_key = api_key.strip()
    print()

    # ---- Network pre-checks ---------------------------------------------- #
    print("--- [network pre-check: DNS / TCP / TLS] ---")
    net = check_network(args.timeout)
    for stage in ("dns", "tcp", "tls"):
        info = net.get(stage) or {}
        if info.get("skipped"):
            print(f"  {stage}: skipped")
        elif info.get("ok"):
            extra = f" addresses={info.get('addresses')}" if stage == "dns" else (f" tls_version={info.get('tls_version')}" if stage == "tls" else "")
            print(f"  {stage}: OK in {info.get('duration_ms')} ms{extra}")
        else:
            err = info.get("error") or {}
            print(f"  {stage}: FAILED in {info.get('duration_ms')} ms category={err.get('category')} exception_types={err.get('exception_types')} message={err.get('message')!r}")
    print("  (network reachability does not prove API success)")
    print()

    # ---- Run layers ------------------------------------------------------- #
    results: list[dict[str, Any]] = []

    def run_layer(name: str, fn, *, announce: bool = True) -> None:
        attempts: list[dict[str, Any]] = []
        res: dict[str, Any] = {}
        max_attempts = max(1, int(args.retries) + 1)
        for attempt in range(1, max_attempts + 1):
            started = time.perf_counter()
            try:
                res = fn()
            except Exception as exc:  # noqa: BLE001 - diagnostic must never crash mid-run
                res = {
                    "layer": name, "ok": False, "matched": False, "model": model,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    "error": classify_exception(exc, api_key, phase="request"),
                }
            error = res.get("error") or {}
            attempts.append(
                {
                    "attempt": attempt,
                    "ok": bool(res.get("ok")),
                    "matched": bool(res.get("matched")),
                    "duration_ms": res.get("duration_ms"),
                    "category": error.get("category"),
                    "http_status": error.get("http_status"),
                }
            )
            if res.get("ok") and res.get("matched"):
                break
            # `ok=True` with a non-matching text is a real model answer, not a transient failure.
            if res.get("ok"):
                break
            if error.get("category") not in RETRYABLE_CATEGORIES or attempt >= max_attempts:
                break
            wait = min(2.0 * attempt, 5.0)
            print(f"  [{name}] attempt {attempt} transient failure ({error.get('category')}); retrying in {wait:.1f}s")
            sys.stdout.flush()
            time.sleep(wait)
        res["attempts"] = attempts
        results.append(res)
        if announce:
            print_result(res)
            if len(attempts) > 1:
                print(f"    attempts: {attempts}")
        sys.stdout.flush()

    print("--- [layered live tests] ---")
    if "A1" in layers:
        run_layer("A1-rest", lambda: layer_rest(api_key=api_key, model=model, prompt=args.prompt, timeout=args.timeout))
    if "A2" in layers:
        run_layer("A2-sdk", lambda: layer_sdk(api_key=api_key, model=model, prompt=args.prompt, timeout=args.timeout))
    if "B" in layers:
        run_layer("B-ChatGoogleGenerativeAI", lambda: layer_langchain(api_key=api_key, model=model, prompt=args.prompt, timeout=args.timeout))
    if "C" in layers:
        run_layer("C-project-factory", lambda: layer_project_factory(api_key=api_key, model=model, prompt=args.prompt, timeout=args.timeout))
        try:
            ping_res = layer_project_ping(timeout=args.timeout)
        except Exception as exc:  # noqa: BLE001
            ping_res = {"layer": "C2-project-ping", "ok": False, "duration_ms": 0.0, "error": classify_exception(exc, api_key, phase="request")}
        results.append(ping_res)
        print(f"[C2-project-ping] ok={ping_res.get('ok')} in {ping_res.get('duration_ms')} ms -> {json.dumps(ping_res.get('ping') or ping_res.get('error'), default=str)[:500]}")
    if "D" in layers:
        run_layer("D-langgraph-node", lambda: layer_langgraph(api_key=api_key, model=model, prompt=args.prompt, timeout=args.timeout))
    print()

    # ---- Summary ---------------------------------------------------------- #
    print("--- [summary] ---")
    for res in results:
        status = "SUCCESS" if res.get("ok") and res.get("matched") else ("NO_MATCH" if res.get("ok") else "FAILED")
        err = res.get("error") or {}
        detail = f"text={res.get('text')!r}" if res.get("ok") else f"category={err.get('category')} http={err.get('http_status')} api_status={err.get('api_status')}"
        print(f"  {res.get('layer'):28} {status:8} {res.get('duration_ms')} ms  {detail}")

    independent = [r for r in results if r.get("layer") in ("A1-rest", "A2-sdk")]
    success = any(r.get("ok") and r.get("matched") for r in independent)
    if success:
        winner = next(r for r in independent if r.get("ok") and r.get("matched"))
        print(f"\nRESULT: SUCCESS -- actual Gemini response via {winner.get('layer')}: {winner.get('text')!r} in {winner.get('duration_ms')} ms (model={winner.get('model')})")
        return 0
    # Identify the most relevant failure stage for the independent layer
    first_fail = next((r for r in independent if not r.get("ok")), independent[0] if independent else None)
    if first_fail:
        err = first_fail.get("error") or {}
        print(f"\nRESULT: FAILED -- independent layer {first_fail.get('layer')} failed at category={err.get('category')} http_status={err.get('http_status')} message={err.get('message')!r}")
    else:
        print(f"\nRESULT: INCOMPLETE -- independent layer A1/A2 was not executed (only layers {sorted(layers)} ran); independent API success is not claimed.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
