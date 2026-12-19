#!/usr/bin/env python3
"""Local-only FastAPI MVP for authorized QQ group exports and JSON messages.

Security defaults:
  * listen on 127.0.0.1:8000 only (startup script/main enforce this);
  * Bearer token required for every endpoint;
  * exports and message reads limited to the local allow-list;
  * one background worker executes exports sequentially (never concurrently);
  * only files created by this service or explicitly seeded by local config
    are readable; API inputs never select arbitrary filesystem paths.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

import qq_exporter
from qq_txt_parser import TxtFormatError, parse_native_txt, query_messages


ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG = ROOT / "api_config.json"
DEFAULT_DATA_DIR = ROOT / "data" / "api_tasks"
HOST = "127.0.0.1"
PORT = 8000
_PLACEHOLDER_TOKEN_RE = re.compile(
    r"(?:CHANGE[_ -]?ME|REPLACE[_ -]?WITH|YOUR[_ -]?(?:TOKEN|SECRET)|PLACEHOLDER|TODO|UNIT-TEST)",
    re.IGNORECASE,
)
_KNOWN_PLACEHOLDER_TOKENS = {
    "unit-test-token-0123456789",
    "replace_with_a_long_random_token",
    "change_me_to_a_long_random_token",
}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Settings:
    token: str
    authorized_groups: set[str]
    data_dir: Path = DEFAULT_DATA_DIR
    export_timeout_seconds: float = 300.0
    seed_exports: dict[str, Path] = field(default_factory=dict)


def load_settings(config_path: str | os.PathLike | None = None) -> Settings:
    cfg: dict[str, Any] = {}
    path = Path(config_path) if config_path is not None else Path(os.environ.get("QQ_API_CONFIG", str(DEFAULT_CONFIG)))
    if path.is_file():
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
    token = os.environ.get("QQ_API_TOKEN", cfg.get("token", ""))
    groups_raw = os.environ.get("QQ_AUTHORIZED_GROUPS")
    if groups_raw is not None:
        groups = [x.strip() for x in groups_raw.split(",") if x.strip()]
    else:
        groups = cfg.get("authorized_groups", [])
    if (not isinstance(token, str) or len(token.strip()) < 16
            or token.strip().lower() in _KNOWN_PLACEHOLDER_TOKENS
            or _PLACEHOLDER_TOKEN_RE.search(token)):
        raise ValueError(
            "API token missing, too short, or a known placeholder; generate a random token "
            "with secrets.token_hex(32) and set QQ_API_TOKEN or api_config.json"
        )
    if not isinstance(groups, list) or not groups:
        raise ValueError("authorized_groups allow-list is empty or invalid")
    normalized = set()
    for g in groups:
        gs = str(g)
        if not re.fullmatch(r"\d{5,12}", gs):
            raise ValueError("authorized_groups contains a non-numeric group id")
        normalized.add(gs)
    base = path.parent if path.is_file() else ROOT
    data_raw = os.environ.get("QQ_API_DATA_DIR", cfg.get("data_dir", str(DEFAULT_DATA_DIR)))
    data_dir = Path(data_raw)
    if not data_dir.is_absolute():
        data_dir = (base / data_dir).resolve()
    timeout = float(os.environ.get("QQ_EXPORT_TIMEOUT", cfg.get("export_timeout_seconds", 300.0)))
    if timeout <= 0:
        raise ValueError("export timeout must be positive")
    seeds: dict[str, Path] = {}
    for g, p in cfg.get("seed_exports", {}).items():
        gp = Path(p)
        if not gp.is_absolute():
            gp = (base / gp).resolve()
        if g not in normalized:
            raise ValueError("seed_exports contains a non-authorized group")
        if not (gp.is_file() and gp.suffix.lower() == ".txt"):
            raise ValueError("seed_exports path missing or not .txt")
        seeds[g] = gp
    return Settings(token=token, authorized_groups=normalized, data_dir=data_dir,
                    export_timeout_seconds=timeout, seed_exports=seeds)


class ExportRequest(BaseModel):
    group_id: str = Field(pattern=r"^\d{5,12}$", description="Authorized numeric QQ group id")


class ExportService:
    """In-memory task registry plus a single-consumer asyncio worker."""

    def __init__(self, settings: Settings, exporter: Callable[..., dict[str, Any]] | None = None):
        self.settings = settings
        self.exporter = exporter or qq_exporter.export_group
        self.tasks: dict[str, dict[str, Any]] = {}
        self.artifacts: dict[str, dict[str, Any]] = {}
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.worker: asyncio.Task | None = None
        self.current_task_id: str | None = None
        self._parse_cache: dict[tuple[str, int, int], dict[str, Any]] = {}
        self.active_exports = 0
        self.max_active_exports = 0
        self.data_dir_error: str | None = None
        for gid, path in settings.seed_exports.items():
            self.register_artifact(gid, path, task_id=None)

    def register_artifact(self, group_id: str, path: Path, task_id: str | None) -> None:
        p = Path(path).resolve()
        if not p.is_file() or p.suffix.lower() != ".txt":
            raise ValueError("artifact must be an existing .txt")
        parsed = parse_native_txt(p)  # validates format before registering
        st = p.stat()
        self.artifacts[group_id] = {
            "path": p, "task_id": task_id, "sha256": parsed["metadata"]["sha256"],
            "file_size": st.st_size, "registered_at": _utcnow(),
        }
        self._parse_cache[(str(p), st.st_size, st.st_mtime_ns)] = parsed

    async def start(self) -> None:
        # Best-effort startup check; a transient/bad path must not kill the
        # worker. Each task retries its own mkdir inside structured error
        # handling, so service can recover when the directory becomes valid.
        self.data_dir_error = None
        try:
            self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.data_dir_error = type(exc).__name__
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run_worker(), name="qq-serial-export-worker")

    async def stop(self) -> None:
        worker = self.worker
        self.worker = None
        if worker is not None and not worker.done():
            worker.cancel()
            try:
                await worker
            except asyncio.CancelledError:
                pass

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok", "service": "qq-export-mvp", "bind": f"{HOST}:{PORT}",
            "authorized_groups": sorted(self.settings.authorized_groups),
            "queue_size": self.queue.qsize(), "worker_running": bool(self.worker and not self.worker.done()),
            "current_task_id": self.current_task_id, "serial_exports": True,
            "artifacts_available": sorted(self.artifacts),
            "data_dir_ready": self.settings.data_dir.is_dir(), "data_dir_error": self.data_dir_error,
        }

    def submit(self, group_id: str) -> dict[str, Any]:
        if group_id not in self.settings.authorized_groups:
            raise PermissionError("group_not_authorized")
        task_id = uuid.uuid4().hex
        now = _utcnow()
        task = {
            "task_id": task_id, "group_id": group_id, "status": "queued",
            "created_at": now, "started_at": None, "finished_at": None,
            "record_count": None, "result": None, "error": None,
        }
        self.tasks[task_id] = task
        self.queue.put_nowait(task_id)
        return copy.deepcopy(task)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        task = self.tasks.get(task_id)
        return copy.deepcopy(task) if task is not None else None

    async def _run_worker(self) -> None:
        while True:
            task_id = await self.queue.get()
            task = self.tasks.get(task_id)
            tracked = False
            try:
                if task is None:
                    continue
                self.current_task_id = task_id
                self.active_exports += 1
                tracked = True
                self.max_active_exports = max(self.max_active_exports, self.active_exports)
                task["status"] = "running"
                task["started_at"] = _utcnow()
                try:
                    # Path construction, directory creation, export, artifact
                    # registration and parsing errors all belong to this task.
                    output = (self.settings.data_dir / f"{task['group_id']}_{task_id}.txt").resolve()
                    output.parent.mkdir(parents=True, exist_ok=True)
                    self.data_dir_error = None
                    result = await asyncio.to_thread(
                        self.exporter,
                        task["group_id"], output,
                        consent=True,
                        timeout_seconds=self.settings.export_timeout_seconds,
                        auto_open=True,
                    )
                    if not isinstance(result, dict):
                        raise TypeError("exporter did not return a dict")
                    task["result"] = result
                    if result.get("status") == "SUCCESS":
                        # Registration validates actual file presence/format.
                        self.register_artifact(task["group_id"], output, task_id=task_id)
                        task["record_count"] = result.get("record_count")
                        task["status"] = "succeeded"
                    else:
                        task["status"] = "failed"
                        task["error"] = {
                            "code": result.get("error_code") or "EXPORT_FAILED",
                            "reason": result.get("error_reason") or "exporter returned non-success",
                        }
                except Exception as exc:
                    task["status"] = "failed"
                    task["error"] = {"code": "EXPORTER_EXCEPTION", "reason": f"{type(exc).__name__}: {exc}"[:300]}
                finally:
                    task["finished_at"] = _utcnow()
            except Exception as exc:
                # Defense in depth for bookkeeping/setup failures. Ordinary
                # task faults must never terminate the serial worker.
                if task is not None:
                    task["status"] = "failed"
                    task["error"] = {"code": "WORKER_ERROR", "reason": f"{type(exc).__name__}: {exc}"[:300]}
                    task["finished_at"] = _utcnow()
            finally:
                if tracked:
                    self.current_task_id = None
                    self.active_exports -= 1
                self.queue.task_done()

    def messages(self, group_id: str, *, start_time: str | None, end_time: str | None,
                 page: int, page_size: int) -> dict[str, Any]:
        if group_id not in self.settings.authorized_groups:
            raise PermissionError("group_not_authorized")
        artifact = self.artifacts.get(group_id)
        if artifact is None:
            raise FileNotFoundError("no_export_for_group")
        p: Path = artifact["path"]
        if not p.is_file():
            raise FileNotFoundError("artifact_missing")
        st = p.stat()
        key = (str(p), st.st_size, st.st_mtime_ns)
        parsed = self._parse_cache.get(key)
        if parsed is None:
            parsed = parse_native_txt(p)
            self._parse_cache[key] = parsed
        result = query_messages(parsed["messages"], start_time=start_time, end_time=end_time,
                                page=page, page_size=page_size)
        meta = parsed["metadata"]
        return {
            "group_id": group_id,
            "task_id": artifact.get("task_id"),
            "source": {
                "file_name": p.name, "file_size": meta["file_size"], "sha256": meta["sha256"],
                "encoding": meta["encoding"], "bom": meta["bom"], "empty_history": meta["empty_history"],
            },
            **result,
        }


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"code": code, "message": message})


def create_app(settings: Settings | None = None, *, exporter: Callable[..., dict[str, Any]] | None = None) -> FastAPI:
    settings = settings or load_settings()
    service = ExportService(settings, exporter=exporter)
    bearer = HTTPBearer(auto_error=False)

    def require_token(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
        if credentials is None or credentials.scheme.lower() != "bearer" or not secrets.compare_digest(credentials.credentials, settings.token):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"code": "unauthorized", "message": "valid Bearer token required"},
                headers={"WWW-Authenticate": "Bearer"},
            )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await service.start()
        try:
            yield
        finally:
            await service.stop()

    app = FastAPI(
        title="QQ Group Export Local MVP", version="0.1.0", lifespan=lifespan,
        description="Local-only authorized QQ group export and JSON message API.",
    )
    app.state.service = service
    app.state.settings = settings

    @app.get("/health", dependencies=[Depends(require_token)])
    async def health():
        return service.health()

    @app.post("/exports", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_token)])
    async def create_export(request: ExportRequest):
        try:
            task = service.submit(request.group_id)
        except PermissionError:
            raise _error(403, "group_not_authorized", "该群号不在本地授权 allow-list 中")
        return task

    @app.get("/exports/{task_id}", dependencies=[Depends(require_token)])
    async def get_export(task_id: str):
        task = service.get_task(task_id)
        if task is None:
            raise _error(404, "task_not_found", "未知 task_id")
        return task

    @app.get("/groups/{group_id}/messages", dependencies=[Depends(require_token)])
    async def get_group_messages(
        group_id: str,
        start_time: str | None = Query(default=None, description="ISO-8601, 本地 Asia/Shanghai；含边界"),
        end_time: str | None = Query(default=None, description="ISO-8601, 本地 Asia/Shanghai；含边界"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=500),
    ):
        try:
            return service.messages(group_id, start_time=start_time, end_time=end_time, page=page, page_size=page_size)
        except PermissionError:
            raise _error(403, "group_not_authorized", "该群号不在本地授权 allow-list 中")
        except FileNotFoundError as exc:
            raise _error(404, str(exc), "该授权群尚无可用导出，请先创建导出任务或配置 seed_exports")
        except (ValueError, TxtFormatError) as exc:
            raise _error(422, "invalid_query_or_export_format", str(exc))

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local QQ export API (fixed bind 127.0.0.1:8000)")
    parser.add_argument("--config", default=os.environ.get("QQ_API_CONFIG", str(DEFAULT_CONFIG)))
    args = parser.parse_args(argv)
    import uvicorn
    try:
        settings = load_settings(args.config)
    except Exception as exc:
        raise SystemExit(f"API configuration error: {exc}")
    app = create_app(settings)
    # Access logging is off by default: request paths can contain real group
    # IDs and error context may contain local paths. If a deployment enables
    # Uvicorn access logs, treat them as private local data.
    uvicorn.run(app, host=HOST, port=PORT, log_level="info", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
