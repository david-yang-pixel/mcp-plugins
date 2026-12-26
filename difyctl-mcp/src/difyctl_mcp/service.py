"""Account-scoped difyctl execution: authorization checks, locking, classification and results."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import time
from collections import OrderedDict, defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from .files import account_directory, prepare_download, remove_if_over_quota, remove_tree, save_output
from .policy import (OPERATION, TOOL_FOR_LEVEL, PolicyError, check_files, check_input, classify, effect_name, tool_for, words)
from .oauth import SERVICE_CLIENT
from .runner import Run, Runner, RunnerBusy, redact, redact_value
from .settings import LEVELS, SCOPES, Settings
from .store import Store

audit = logging.getLogger("difyctl_mcp.audit")
SCOPE_LEVELS = {scope: LEVELS[name] for name, scope in SCOPES.items()}
ATTENTION_STATUSES = {"suspended", "incomplete", "pending", "failed"}
EVENT_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
HELP_WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
WORKSPACE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
SESSION_ENDED = {"auth_expired", "not_logged_in"}
PREVIEW_CHARS = 2000
DESCRIPTOR_CAPACITY = 2048
HELP_PAGE_CAPACITY = 32
HELP_PAGE_MAX_BYTES = 32 * 1024
HELP_PAGE_TTL_SECONDS = 60
WARN_BEFORE_SECONDS = 3 * 24 * 3600
UNPARSED = object()
DescriptorKey = tuple[str, tuple[str, ...]]


class RWLock:
    """Many concurrent difyctl calls, or one exclusive login switch / logout / workspace change.

    Writer-preferring: once a writer waits, new readers queue behind it, so a stream of calls
    cannot keep a logout or re-authorization from ever running.
    """

    def __init__(self):
        self._readers = 0
        self._writer = False
        self._writers_waiting = 0
        self._condition = asyncio.Condition()
        self.catalog_revision = 0

    @asynccontextmanager
    async def read(self):
        async with self._condition:
            await self._condition.wait_for(lambda: not self._writer and self._writers_waiting == 0)
            self._readers += 1
        try:
            yield
        finally:
            async with self._condition:
                self._readers -= 1
                self._condition.notify_all()

    @asynccontextmanager
    async def write(self):
        async with self._condition:
            self._writers_waiting += 1
            try:
                await self._condition.wait_for(lambda: not self._writer and self._readers == 0)
            finally:
                # Also on cancellation: readers queued behind this writer must be released.
                self._writers_waiting -= 1
                self._condition.notify_all()
            self._writer = True
        try:
            yield
        finally:
            async with self._condition:
                self._writer = False
                self._condition.notify_all()


@dataclass
class Account:
    account_id: str
    email: str
    client_id: str
    config_dir: Path
    workdir: Path
    session_expires_at: int
    level: int


class Failure(Exception):
    """A structured tool error that never includes input values or credentials."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.payload = {"outcome": "failed", "exit_code": None, "result": None,
                        "error": {"code": code, "message": message}, "next_step": extra.pop("next_step", None),
                        "notices": [], "timed_out": False, **extra}
        self.payload["outcome"] = "failed"
        if not self.payload["error"]:
            self.payload["error"] = {"code": code, "message": message}


def token_level(scopes) -> int:
    levels = [SCOPE_LEVELS[s] for s in scopes or [] if s in SCOPE_LEVELS]
    return max(levels) if levels else -1


def _clean_help(run: Run) -> bool:
    return (run.exit_code == 0 and not run.timed_out and not run.truncated
            and not run.stderr.strip() and not run.notices and run.error is None)


def needs_attention(result) -> bool:
    if not isinstance(result, dict):
        return False
    return (result.get("status") in ATTENTION_STATUSES or result.get("valid") is False or
            result.get("ready") is False or bool(result.get("leaked_dependencies")))


def has_hints(result, error) -> bool:
    server = (error or {}).get("server") if isinstance(error, dict) else None
    return bool(isinstance(result, dict) and result.get("hints")) or bool(isinstance(server, dict) and server.get("hints"))


def compact_events(events: list) -> list:
    compact = []
    parts = []
    template = None
    text_field = None

    def flush():
        if template is not None:
            text = "".join(parts)
            if text_field == "text":
                compact.append({**template, "data": {**template["data"], "text": text}})
            else:
                compact.append({**template, "answer": text})
            parts.clear()

    for event in events:
        name = event.get("event") if isinstance(event, dict) else None
        if name == "text_chunk" and isinstance(event.get("data"), dict) and isinstance(event["data"].get("text"), str):
            field, text = "text", event["data"]["text"]
            metadata = {**event, "data": {key: value for key, value in event["data"].items() if key != field}}
        elif name == "message" and isinstance(event.get("answer"), str):
            field, text = "answer", event["answer"]
            metadata = {key: value for key, value in event.items() if key != field}
        else:
            flush()
            template = None
            compact.append(event)
            continue
        if metadata != template or field != text_field:
            flush()
            template, text_field = metadata, field
        parts.append(text)
    flush()
    return compact


def stream_summary(events: list, *, raw_events: bool = False) -> dict:
    summary = {"status": "incomplete", "run_id": None, "task_id": None,
               "events": events if raw_events else compact_events(events)}
    order = ["incomplete", "ended", "suspended", "failed"]

    def promote(status):
        if order.index(status) > order.index(summary["status"]):
            summary["status"] = status
    for event in events:
        if not isinstance(event, dict):
            continue
        for key, target in (("workflow_run_id", "run_id"), ("task_id", "task_id")):
            if isinstance(event.get(key), str) and not summary[target]:
                summary[target] = event[key]
        name = event.get("event")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        if name == "error":
            promote("failed")
        elif name == "human_input_required":
            promote("suspended")
        elif name in ("workflow_finished", "message_end"):
            promote("failed" if data.get("status") in ("failed", "stopped") else "ended")
    return summary


class Service:
    def __init__(self, settings: Settings, store: Store, runner: Runner):
        self.settings, self.store, self.runner = settings, store, runner
        self.locks: dict[str, RWLock] = defaultdict(RWLock)
        self.running: dict[str, int] = defaultdict(int)
        self.descriptors: OrderedDict[DescriptorKey, tuple[float, dict]] = OrderedDict()
        self.descriptor_flights: dict[DescriptorKey, asyncio.Future] = {}
        self.help_pages: OrderedDict[DescriptorKey, tuple[float, bytes]] = OrderedDict()

    # Identity ------------------------------------------------------------------
    def renewal(self) -> Failure:
        return Failure("dify_login_required",
                       f"The service token's Dify account ({self.settings.service_email}) has no valid Dify login.",
                       next_step=f"Open {self.settings.renew_url} in a browser and approve the Dify login as "
                                 f"{self.settings.service_email}; the service token then works again unchanged.",
                       renew_url=self.settings.renew_url)

    def account(self, token, required_level: int) -> Account:
        service = token is not None and token.client_id == SERVICE_CLIENT
        if service and not token.subject:
            raise self.renewal()
        if token is None or not token.subject:
            raise Failure("oauth_required", "This tool needs an OAuth access token issued after a Dify login.")
        level = min(token_level(token.scopes), self.settings.max_level)
        if required_level > level:
            raise Failure("insufficient_scope", f"Token scope does not allow {effect_name(required_level)} tools.",
                          next_step="Reconnect and approve the " + SCOPES[effect_name(required_level)] + " scope.")
        user = self.store.user(token.subject)
        if service and (not user or not user["config_dir"] or user["session_expires_at"] <= int(time.time())):
            raise self.renewal()
        if not user or not user["config_dir"]:
            raise Failure("not_logged_in", "No Dify login is stored for this account.",
                          next_step="Reconnect this MCP server to authorize again.")
        return Account(token.subject, user["email"], token.client_id, Path(user["config_dir"]),
                       account_directory(self.settings.users_dir, token.subject) / "work", user["session_expires_at"], level)

    def end_session(self, account: Account) -> bool:
        """Expire and revoke only if this is still the account's active Dify login."""
        with self.store.lock:
            if self.store.end_session(account.account_id, str(account.config_dir)) != 1:
                return False
            self.store.revoke_account(account.account_id)
        self.clear_descriptors(account.account_id)
        return True

    def clear_descriptors(self, account_id: str) -> None:
        self.locks[account_id].catalog_revision += 1
        for cache in (self.descriptors, self.descriptor_flights, self.help_pages):
            for key in [key for key in cache if key[0] == account_id]:
                del cache[key]

    def cache_descriptor(self, key: DescriptorKey, data: dict) -> None:
        self.descriptors[key] = (time.monotonic() + self.settings.descriptor_ttl_seconds, data)
        self.descriptors.move_to_end(key)
        if len(self.descriptors) > DESCRIPTOR_CAPACITY:
            self.descriptors.popitem(last=False)

    # Running -------------------------------------------------------------------
    async def _run(self, account: Account, args: list[str], *, stdin: bytes | None = None,
                   timeout: float | None = None) -> Run:
        # Fail fast instead of queueing: each run holds a process and up to 64 MiB of captured output.
        if self.running[account.account_id] >= self.settings.max_account_runs:
            raise Failure("busy", f"This account already has {self.settings.max_account_runs} difyctl calls running.",
                          retry_after_seconds=5, next_step="Wait for running calls to finish, then retry.")
        self.running[account.account_id] += 1
        try:
            await asyncio.to_thread(account.workdir.mkdir, mode=0o700, parents=True, exist_ok=True)
            return await self.runner.run(args, config_dir=account.config_dir, cwd=account.workdir, stdin=stdin,
                                         timeout=timeout or self.settings.timeout_seconds)
        except RunnerBusy:
            raise Failure("busy", "The server is at its difyctl concurrency limit.", retry_after_seconds=5,
                          next_step="Retry in a few seconds.") from None
        finally:
            self.running[account.account_id] -= 1

    async def _descriptor_reply(self, account: Account, op_words: list[str], *, dotted: bool = False) -> tuple[Run, object]:
        """Share only exact catalog metadata. Each caller handles its own output and errors."""
        key = (account.account_id, tuple(op_words))
        operation = ".".join(op_words)
        args = ["help", operation, "--json"] if dotted else ["help", *op_words, "--json"]
        while True:
            cached = self.descriptors.get(key)
            if cached and cached[0] > time.monotonic():
                self.descriptors.move_to_end(key)
                return Run(0, "", ""), cached[1]
            if cached:
                del self.descriptors[key]
            pending = self.descriptor_flights.get(key)
            if pending is None:
                break
            # A cancelled caller must not cancel the lookup for other callers.
            required_args, reply, error = await asyncio.shield(pending)
            if required_args is not None and required_args != args:
                continue  # Retry with our own spelling after a non-exact response.
            if error is not None:
                raise error
            if reply is not None:
                return reply
            # The lookup's owner was cancelled; another caller can take over.
        pending = asyncio.get_running_loop().create_future()
        self.descriptor_flights[key] = pending
        try:
            run = await self._run(account, args, timeout=None if dotted else 60)
            data = run.json(UNPARSED)
            # Dotted help and execution's split arguments can also return search results,
            # diagnostics or aliases. Don't discard or replay those on a later cache hit.
            exact = _clean_help(run) and isinstance(data, dict) and data.get("op") == operation
            if exact and self.descriptor_flights.get(key) is pending and key not in self.descriptors:
                self.cache_descriptor(key, data)
            pending.set_result((None if exact else args, (run, data), None))
            return run, data
        except asyncio.CancelledError:
            pending.set_result((None, None, None))
            raise
        except Exception as exc:
            pending.set_result((args, None, exc))
            raise
        finally:
            if self.descriptor_flights.get(key) is pending:
                del self.descriptor_flights[key]

    async def descriptor(self, account: Account, op_words: list[str]) -> dict:
        run, data = await self._descriptor_reply(account, op_words)
        if run.exit_code != 0 or run.timed_out or not isinstance(data, dict):
            shaped = await self.shape(account, "help", run, parsed=data)
            raise Failure("help_failed", "Could not read the operation descriptor.", **shaped)
        if "op" not in data:
            candidates = [e.get("id") for e in data.get("entries", []) if isinstance(e, dict)][:20]
            raise Failure("unknown_operation", "No single catalog operation matches; check difyctl_help.",
                          result={"candidates": candidates})
        return data

    async def execute(self, token, tool_level: int, operation: str, data, *, timeout_seconds=None,
                      stream: bool = False, only=None, raw_events: bool = False, max_output_chars: int | None = None,
                      tool: str = "") -> dict:
        started = time.monotonic()
        account = None
        op = operation
        result = None
        try:
            account = self.account(token, tool_level)
            try:
                op_words = words(operation)
                data = {} if data is None else data
                if only is not None and (not isinstance(only, list) or len(only) > 20 or
                                         any(not isinstance(o, str) or not EVENT_NAME.fullmatch(o) for o in only)):
                    raise PolicyError("invalid_input", "only must be a list of event names such as workflow_started.")
                timeout = self.settings.timeout_seconds if timeout_seconds is None else timeout_seconds
                if type(timeout) is not int or not 1 <= timeout <= self.settings.max_timeout_seconds:
                    raise PolicyError("invalid_input", f"timeout_seconds must be 1-{self.settings.max_timeout_seconds}.")
                output_limit = self.settings.max_output_chars if max_output_chars is None else max_output_chars
                if type(output_limit) is not int or not 1 <= output_limit <= self.settings.max_output_chars:
                    raise PolicyError("invalid_input", f"max_output_chars must be 1-{self.settings.max_output_chars}.")
                async with self.locks[account.account_id].read():
                    # A login switch may have replaced the config directory while this call waited.
                    account = self.account(token, tool_level)
                    descriptor = await self.descriptor(account, op_words)
                    op, level = classify(descriptor)
                    if level > self.settings.max_level:
                        raise PolicyError("forbidden_operation", f"{op} is {effect_name(level)}; this server allows at most {self.settings.max_effect}.")
                    if level > tool_level:
                        raise PolicyError("wrong_tool", f"{op} is a {effect_name(level)} operation; use {TOOL_FOR_LEVEL[level]}.",
                                          next_step=f"Call {TOOL_FOR_LEVEL[level]} after confirming with the user.")
                    if level > account.level:
                        raise PolicyError("insufficient_scope", f"{op} needs the {SCOPES[effect_name(level)]} scope.")
                    payload = check_input(op, descriptor, data, allow_include_secret=self.settings.allow_include_secret)
                    await asyncio.to_thread(check_files, descriptor, data, account.workdir)
                    args = [*op.split("."), "--input", "@-", "--json"]
                    kind = descriptor.get("kind")
                    streaming = bool(stream or only or raw_events)
                    if streaming:
                        if kind != "sse":
                            raise PolicyError("invalid_input", "stream, only and raw_events apply to streaming (sse) operations.")
                        args.append("--stream")
                        for name in only or []:
                            args += ["--only", name]
                    download = None
                    if kind == "file":
                        # A unique name per call: concurrent downloads of the same op must not share a file.
                        name = f"{op}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(6)}"
                        download = account.workdir / "downloads" / name
                        await asyncio.to_thread(prepare_download, self.settings.quota, account.workdir, download)
                        args += ["--output", str(download)]
                    try:
                        run = await self._run(account, args, stdin=payload, timeout=timeout)
                    except (Exception, asyncio.CancelledError):
                        if download is not None:
                            await asyncio.to_thread(download.unlink, missing_ok=True)
                        raise
                    if download is not None:
                        if run.exit_code != 0 or run.timed_out:
                            await asyncio.to_thread(download.unlink, missing_ok=True)
                        elif await asyncio.to_thread(remove_if_over_quota, self.settings.quota, account.workdir, download):
                            raise Failure("quota_exceeded", "The downloaded file exceeded the storage quota and was deleted.",
                                          next_step="Free space by waiting for files to expire (24 hours), then retry.")
                    result = await self.shape(account, op, run, stream=streaming, raw_events=raw_events, data=data,
                                              max_output_chars=output_limit)
            except PolicyError as exc:
                raise Failure(exc.code, exc.message, **exc.extra) from None
            return result
        except Failure as failure:
            result = failure.payload
            return result
        finally:
            self.audit(tool, account, token, op, data, result, started)

    async def shape(self, account: Account, op: str, run: Run, *, parsed=UNPARSED, stream: bool = False,
                    raw_events: bool = False, data=None, max_output_chars: int | None = None) -> dict:
        """Turn a difyctl run into outcome/result/error/next_step without leaking credentials."""
        if stream:
            parsed = stream_summary(run.events(), raw_events=raw_events)
        elif parsed is UNPARSED:
            parsed = run.json(UNPARSED)
        result = redact_value(parsed) if parsed is not UNPARSED else None
        error = redact_value(run.error)
        if run.exit_code != 0 and error is None:
            stderr = redact(run.stderr.strip())[:PREVIEW_CHARS]
            stdout = redact(run.stdout.strip())[:PREVIEW_CHARS]
            message = stderr.splitlines()[0] if stderr else f"difyctl exited with code {run.exit_code}."
            error = {"code": "cli_error", "message": message, "stderr_excerpt": stderr, "stdout_excerpt": stdout}
        code = error.get("code") if isinstance(error, dict) else None
        lines = run.notices
        if len(lines) > 20:
            lines = [*lines[:9], f"{len(lines) - 19} notice lines omitted.", *lines[-10:]]
        notices = [redact(line)[:PREVIEW_CHARS] for line in lines]
        out = {"outcome": "success", "exit_code": run.exit_code, "result": result, "error": error,
               "next_step": None, "notices": notices, "timed_out": run.timed_out}
        if run.exit_code == 0 and parsed is UNPARSED and run.stdout.strip():
            out["raw_output"] = redact(run.stdout.strip())[:PREVIEW_CHARS]
        if run.truncated:
            out["notices"].append("Output exceeded the capture limit and was truncated.")
        remaining = account.session_expires_at - int(time.time())
        if 0 < remaining < WARN_BEFORE_SECONDS:
            out["notices"].append(f"The Dify login of {account.email} expires in {remaining // 3600} hours and cannot be "
                                  f"extended: open {self.settings.renew_url} and approve a new Dify login before then.")
        if run.exit_code != 0 and not run.timed_out:
            out["outcome"] = "failed"
        elif needs_attention(result) or run.timed_out:
            out["outcome"] = "needs_attention"
        if run.exit_code == 6:
            self.clear_descriptors(account.account_id)
        if run.timed_out:
            run_id = result.get("run_id") if isinstance(result, dict) else None
            if not result:
                out["outcome"] = "failed"
            out["run_id"] = run_id
            app_id = (data or {}).get("app_id") if isinstance(data, dict) else None
            out["next_step"] = (f"The run may still be going on Dify. Check it with difyctl_read operation describe.run "
                                f"and input {json.dumps({'app_id': app_id, 'run_id': run_id})}." if run_id else
                                "The call timed out; nothing was retried. Raise timeout_seconds or check the result in Dify.")
        elif run.exit_code == 4 and code in SESSION_ENDED:
            if self.end_session(account):
                out["next_step"] = "The Dify login has ended. All MCP tokens for this account were revoked; reconnect to authorize again."
            else:
                out["next_step"] = "This call used an expired Dify login. Check difyctl_status before retrying."
        elif run.exit_code == 4 and code == "access_denied":
            out["next_step"] = "Dify denied this request for this account/workspace; check the role or the error's server code. Tokens are unchanged."
        elif run.exit_code == 6:
            out["next_step"] = "The catalog is unavailable or changed: call difyctl_refresh_catalog, then retry."
        elif run.exit_code == 7:
            out["retry_after_seconds"] = 60
            out["next_step"] = "Rate limited by Dify. Wait 60 seconds before trying again; nothing was retried automatically."
        elif run.exit_code == 2:
            out["next_step"] = "difyctl rejected the input locally; read the descriptor with difyctl_help and fix input."
        elif has_hints(result, error):
            out["next_step"] = "Follow hints: pass each hint's op as operation and its input as input to the matching tool."
        text = json.dumps(result, ensure_ascii=False)
        limit = max_output_chars if max_output_chars is not None else self.settings.max_output_chars
        if len(text) > limit:
            preview = text[:min(PREVIEW_CHARS, limit)]
            try:
                path = await asyncio.to_thread(save_output, account.workdir, op, text, self.settings.quota)
            except PolicyError as exc:
                out["result"] = {"output_file": None, "size_chars": len(text), "preview": preview}
                out["notices"].append("Result too large to return and not saved: " + exc.message)
            else:
                out["result"] = {"output_file": path, "size_chars": len(text), "preview": preview}
                out["notices"].append(f"Result saved to {path}; read it in parts with difyctl_get_file.")
        return out

    def audit(self, tool, account, token, op, data, result, started) -> None:
        app_id = data.get("app_id") if isinstance(data, dict) and isinstance(data.get("app_id"), str) else None
        audit.info(json.dumps({
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "account": account.account_id if account else (getattr(token, "subject", None)),
            "client": getattr(token, "client_id", None), "tool": tool, "operation": op, "app_id": app_id,
            "exit_code": (result or {}).get("exit_code"), "outcome": (result or {}).get("outcome"),
            "error": ((result or {}).get("error") or {}).get("code") if isinstance((result or {}).get("error"), dict) else None,
            "duration_ms": int((time.monotonic() - started) * 1000)}))

    # Other tools -------------------------------------------------------------------
    async def simple(self, token, level: int, tool: str, args: list[str], *, exclusive: bool = False,
                     after=None) -> dict:
        started = time.monotonic()
        account, result = None, None
        try:
            account = self.account(token, level)
            lock = self.locks[account.account_id]
            async with (lock.write() if exclusive else lock.read()):
                account = self.account(token, level)
                revision = lock.catalog_revision
                if tool == "difyctl_help":
                    run, parsed = await self._help_reply(account, args, revision)
                else:
                    run = await self._run(account, args)
                    parsed = run.json(UNPARSED)
                if after and run.exit_code == 0 and not run.timed_out:
                    await after(account, parsed, revision)
                result = await self.shape(account, " ".join(args[:2]), run, parsed=parsed)
            return result
        except Failure as failure:
            result = failure.payload
            return result
        finally:
            self.audit(tool, account, token, " ".join(args[:2]), None, result, started)

    async def _help_reply(self, account: Account, args: list[str], revision: int) -> tuple[Run, object]:
        terms = args[1:-1]
        # Multi-word queries can be keyword searches even if they look like operation names.
        if len(terms) == 1 and "." in terms[0] and OPERATION.fullmatch(terms[0]):
            return await self._descriptor_reply(account, words(terms[0]), dotted=True)
        # Keep literal help pages separate from operation metadata: a keyword
        # listing must never be used to classify an executable operation.
        key = (account.account_id, tuple(terms))
        cached = self.help_pages.get(key)
        if cached is not None:
            if cached[0] > time.monotonic():
                self.help_pages.move_to_end(key)
                return Run(0, "", ""), json.loads(cached[1])
            del self.help_pages[key]
        run = await self._run(account, args)
        data = run.json(UNPARSED)
        if (not _clean_help(run) or not isinstance(data, dict) or not data
                or revision != self.locks[account.account_id].catalog_revision):
            return run, data
        if terms and data.get("op") == ".".join(terms):
            try:
                self.cache_descriptor((account.account_id, tuple(words(data["op"]))), data)
            except PolicyError:
                return run, data
        elif not terms:
            if not all(isinstance(item, dict) and "count" in item for item in data.values()):
                return run, data
        elif not (set(data) <= {"entries", "total"} and isinstance(data.get("entries"), list) and data["entries"]):
            return run, data
        # Bound retained serialized output to 1 MiB and avoid copying oversized pages.
        ttl = min(HELP_PAGE_TTL_SECONDS, self.settings.descriptor_ttl_seconds)
        if ttl > 0 and len(run.stdout) <= HELP_PAGE_MAX_BYTES:
            raw = run.stdout.encode()
            if len(raw) <= HELP_PAGE_MAX_BYTES:
                self.help_pages[key] = time.monotonic() + ttl, raw
                self.help_pages.move_to_end(key)
                if len(self.help_pages) > HELP_PAGE_CAPACITY:
                    self.help_pages.popitem(last=False)
        return run, data

    async def help(self, token, query: str | None) -> dict:
        terms = (query or "").split()
        if len(terms) > 12 or any(not HELP_WORD.fullmatch(t) for t in terms):
            return Failure("invalid_input", "query must be up to 12 plain words or one operation id.").payload
        result = await self.simple(token, LEVELS["read"], "difyctl_help", ["help", *terms, "--json"])
        if result.get("exit_code") == 0:
            result["result"] = annotate(result["result"])
            if not terms:
                result["mcp_usage"] = MCP_USAGE
        return result

    async def status(self, token) -> dict:
        started = time.monotonic()
        account, result = None, None
        try:
            account = self.account(token, LEVELS["read"])
            async with self.locks[account.account_id].read():
                account = self.account(token, LEVELS["read"])
                version_args, login_args = ["version", "--json"], ["login", "--resume", "--json"]
                if min(self.settings.max_account_runs, self.settings.max_concurrent_runs) == 1:
                    version = await self._run(account, version_args)
                    login = await self._run(account, login_args)
                else:
                    # Wait for both children before releasing the account lock, even when one fails.
                    version, login = await asyncio.gather(self._run(account, version_args), self._run(account, login_args),
                                                          return_exceptions=True)
                    for run in (version, login):
                        if isinstance(run, BaseException):
                            raise run
                result = await self.shape(account, "login resume", login)
            if result["outcome"] != "failed" and not result["timed_out"]:
                result = self.status_view(account, token, version, result)
            return result
        except Failure as failure:
            result = failure.payload
            return result
        finally:
            self.audit("difyctl_status", account, token, None, None, result, started)

    def status_view(self, account: Account, token, version: Run, login_view: dict) -> dict:
        versions = version.json()
        versions = versions if isinstance(versions, dict) else {}
        client = (versions.get("client") or {}).get("version") if isinstance(versions.get("client"), dict) else None
        server = (versions.get("server") or {}).get("version") if isinstance(versions.get("server"), dict) else None
        saved = login_view["result"] if isinstance(login_view["result"], dict) else {}
        remaining = account.session_expires_at - int(time.time())
        warnings = []
        if remaining < WARN_BEFORE_SECONDS:
            warnings.append(f"The Dify login expires in {max(remaining, 0) // 3600} hours; Dify logins cannot be "
                            f"extended, so open {self.settings.renew_url} (or reconnect) and approve again before it ends.")
        if client and server and client != server:
            warnings.append(f"difyctl {client} differs from the Dify server {server}; operations may be missing or changed.")
        return {"outcome": "needs_attention" if warnings else "success", "exit_code": 0,
                "result": {"account": {"account_id": account.account_id, "email": account.email},
                           "server": saved.get("server") or self.settings.dify_server,
                           "workspace_id": saved.get("workspace_id"), "difyctl_version": client,
                           "server_version": server, "session_expires_at": account.session_expires_at,
                           "session_expires_in_seconds": max(remaining, 0),
                           "scopes": [s for s in token.scopes if s in SCOPE_LEVELS], "client_id": account.client_id},
                "error": None, "next_step": None, "notices": warnings, "timed_out": False}

    async def _clear_catalog(self, account: Account, _parsed, _revision) -> None:
        self.clear_descriptors(account.account_id)

    async def refresh_catalog(self, token) -> dict:
        return await self.simple(token, LEVELS["read"], "difyctl_refresh_catalog", ["refresh", "cache", "--json"],
                                 after=self._clear_catalog)

    async def use_workspace(self, token, workspace_id: str) -> dict:
        if not isinstance(workspace_id, str) or not WORKSPACE_ID.fullmatch(workspace_id):
            return Failure("invalid_input", "workspace_id must be a Dify workspace id.").payload
        return await self.simple(token, LEVELS["write"], "difyctl_use_workspace",
                                 ["use", "workspace", workspace_id, "--json"], exclusive=True,
                                 after=self._clear_catalog)

    async def logout(self, token) -> dict:
        async def finish(account, _parsed, _revision):
            with self.store.lock:
                replaced = self.store.clear_session(account.account_id)
                self.store.revoke_account(account.account_id)
            self.clear_descriptors(account.account_id)
            await asyncio.to_thread(remove_tree, replaced, self.settings.sessions_dir)

        result = await self.simple(token, LEVELS["destructive"], "difyctl_logout", ["logout", "--json"],
                                   exclusive=True, after=finish)
        if result["exit_code"] == 0:
            result["next_step"] = "Logged out of Dify; all MCP tokens of this account were revoked."
        return result


MCP_USAGE = (
    "Run catalog operations with difyctl_read / difyctl_write / difyctl_destructive by effect "
    "(see mcp_tool on each entry). `difyctl <op> --a-b x` maps to {operation: \"<op>\", input: {\"a_b\": \"x\"}}. "
    "Hints {op, input} in results can be passed back as operation and input. Login is handled by MCP OAuth."
)


def annotate(value):
    """Add mcp_tool to descriptors and help entries so clients pick the right tool."""
    if isinstance(value, list):
        return [annotate(v) for v in value]
    if not isinstance(value, dict):
        return value
    value = {k: annotate(v) for k, v in value.items()}
    if isinstance(value.get("op"), str):
        value["mcp_tool"] = tool_for(value["op"], value.get("effect"))
        examples = value.get("examples")
        if isinstance(examples, list) and value["mcp_tool"].startswith("difyctl_"):
            value["mcp_examples"] = [{"tool": value["mcp_tool"], "arguments": {"operation": value["op"], "input": e.get("input", {})}}
                                     for e in examples if isinstance(e, dict)]
    elif isinstance(value.get("id"), str) and ("effect" in value or "summary" in value):
        value["mcp_tool"] = tool_for(value["id"], value.get("effect"))
    return value
