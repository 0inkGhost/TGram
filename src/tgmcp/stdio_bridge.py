"""Authenticated local stdio proxy. Optional local startup before initialization only."""

import hashlib
import hmac
import http.client
import json
import re
import secrets
import sys
from pathlib import Path

MAX_REQUEST = 256 * 1024
MAX_RESPONSE = 2 * 1024 * 1024
_HEX = re.compile(r"[0-9a-f]{64}")


def bridge_key(token):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise ValueError("TGMCP_TOKEN_REQUIRED")
    return hashlib.sha256(token.encode("ascii")).digest()


def bridge_fingerprint(key):
    return hashlib.sha256(b"tgmcp-bridge-id-v1\0" + key).hexdigest()


def bridge_proof(key, port, nonce):
    return hmac.new(key, f"tgmcp-stdio-v1:{port}:{nonce}".encode("ascii"), hashlib.sha256).hexdigest()


def bridge_challenge(store, port, fingerprint, nonce):
    if not isinstance(fingerprint, str) or not isinstance(nonce, str):
        return None
    if not _HEX.fullmatch(fingerprint) or not _HEX.fullmatch(nonce):
        return None
    with store.transaction() as db:
        rows = db.execute("""SELECT token_hash FROM clients WHERE blocked=0
                             AND NOT EXISTS (SELECT 1 FROM owner_chat_routes WHERE client_id=clients.id)""")
        for row in rows:
            key = bytes.fromhex(row["token_hash"])
            if hmac.compare_digest(bridge_fingerprint(key), fingerprint):
                return bridge_proof(key, port, nonce)
    return None


def _post(port, token, key, payload, protocol):
    nonce = secrets.token_hex(32)
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        connection.connect()
        original = connection.sock
        connection.auto_open = 0  # Do not reconnect between the proof and the authenticated request.
        connection.request("GET", "/mcp/bridge-proof", headers={
            "X-Tgmcp-Bridge-Id": bridge_fingerprint(key), "X-Tgmcp-Bridge-Nonce": nonce,
        })
        proof = connection.getresponse()
        received = proof.read(65)
        if (proof.status != 200 or len(received) != 64 or connection.sock is not original
                or not hmac.compare_digest(received, bridge_proof(key, port, nonce).encode("ascii"))):
            raise RuntimeError("DAEMON_NOT_VERIFIED")
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if protocol:
            headers["MCP-Protocol-Version"] = protocol
        connection.request("POST", "/mcp", body=payload, headers=headers)
        response = connection.getresponse()
        if response.status == 202:
            response.read()
            return None
        if response.status != 200:
            raise RuntimeError("MCP_ACCESS_DENIED" if response.status in (401, 403, 503) else "MCP_REQUEST_FAILED")
        data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise RuntimeError("MCP_RESPONSE_TOO_LARGE")
        return json.loads(data)
    finally:
        connection.close()


def _emit(output, message):
    output.write(json.dumps(message, ensure_ascii=True, separators=(",", ":")).encode("utf-8") + b"\n")
    output.flush()


def _error(output, identity, message, code=-32000):
    _emit(output, {"jsonrpc": "2.0", "id": identity, "error": {"code": code, "message": message}})


def run_stdio(port, token, source, output, *, autostart=False):
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("PORT_INVALID")
    key = bridge_key(token)
    protocol = None
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from .lifecycle import ensure_started

    output_lock = threading.Lock()
    pending = threading.BoundedSemaphore(7)

    def dispatch(request, line):
        nonlocal protocol
        try:
            result = _post(port, token, key, line.strip(), protocol)
            if "id" not in request:
                return
            if (
                not isinstance(result, dict)
                or result.get("id") != request["id"]
                or result.get("jsonrpc") != "2.0"
            ):
                raise RuntimeError("INVALID_MCP_RESPONSE")
            if request["method"] == "initialize" and isinstance(
                result.get("result"), dict
            ):
                version = result["result"].get("protocolVersion")
                if isinstance(version, str) and re.fullmatch(
                    r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version
                ):
                    protocol = version
            with output_lock:
                _emit(output, result)
        except (OSError, http.client.HTTPException, ValueError, RuntimeError) as error:
            # Never print request data or the token, and never retry uncertain calls.
            reason = (
                str(error)
                if str(error)
                in {
                    "DAEMON_NOT_VERIFIED",
                    "MCP_ACCESS_DENIED",
                    "MCP_REQUEST_FAILED",
                    "MCP_RESPONSE_TOO_LARGE",
                    "INVALID_MCP_RESPONSE",
                }
                else "MCP_CONNECTION_FAILED"
            )
            if "id" in request:
                with output_lock:
                    _error(output, request["id"], reason)

    with ThreadPoolExecutor(max_workers=7) as workers:
        while line := source.readline(MAX_REQUEST + 1):
            if len(line) > MAX_REQUEST:
                with output_lock:
                    _error(output, None, "MCP_REQUEST_TOO_LARGE", -32600)
                return
            try:
                request = json.loads(line)
                if (
                    not isinstance(request, dict)
                    or request.get("jsonrpc") != "2.0"
                    or not isinstance(request.get("method"), str)
                    or ("id" in request and type(request["id"]) not in (int, str))
                ):
                    raise ValueError
            except (ValueError, UnicodeError):
                with output_lock:
                    _error(output, None, "INVALID_MCP_REQUEST", -32600)
                continue

            if autostart and request["method"] == "initialize":
                try:
                    ensure_started(port, token)
                except (OSError, RuntimeError, ValueError):
                    if "id" in request:
                        with output_lock:
                            _error(output, request["id"], "DAEMON_START_FAILED")
                    return
            params = request.get("params")
            if (
                request["method"] == "tools/call"
                and isinstance(params, dict)
                and params.get("name")
                in ("wait_for_events", "wait_for_messages", "wait_for_incoming_updates")
            ):
                if not pending.acquire(blocking=False):
                    if "id" in request:
                        with output_lock:
                            _error(output, request["id"], "INCOMING_WAIT_BUSY")
                    continue
                workers.submit(dispatch, request, line).add_done_callback(
                    lambda _: pending.release()
                )
            else:
                dispatch(request, line)


def config_text(port, client):
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("PORT_INVALID")
    command = str(Path(sys.executable).resolve())
    args = ["-I", "-B", "-m", "tgmcp", "stdio", "--port", str(port)]
    if client == "codex":
        return "[mcp_servers.tgmcp]\ncommand = " + json.dumps(command) + "\nargs = " + json.dumps(args) + (
            '\nenv_vars = ["TGMCP_TOKEN"]\n'
        )
    if client == "json":
        return json.dumps({"mcpServers": {"tgmcp": {"command": command, "args": args}}}, indent=2)
    raise ValueError("CLIENT_INVALID")
