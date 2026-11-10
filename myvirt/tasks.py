"""In-memory background task registry (downloads and other long jobs)."""
import threading
import time
import uuid
from typing import Callable

from fastapi import APIRouter

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

_lock = threading.Lock()
_tasks: dict[str, dict] = {}
_MAX = 200


class Task:
    def __init__(self, tid: str):
        self.id = tid

    def update(self, progress: float | None = None, message: str | None = None) -> None:
        with _lock:
            t = _tasks[self.id]
            if progress is not None:
                t["progress"] = max(0.0, min(100.0, progress))
            if message is not None:
                t["message"] = message

    @property
    def cancelled(self) -> bool:
        with _lock:
            return _tasks[self.id].get("cancel", False)


def start(kind: str, description: str, fn: Callable[[Task], str | None]) -> str:
    tid = uuid.uuid4().hex[:12]
    with _lock:
        _tasks[tid] = {"id": tid, "kind": kind, "description": description, "status": "running",
                       "progress": 0.0, "message": "", "started": time.time(), "finished": None}
        if len(_tasks) > _MAX:
            done = sorted((t for t in _tasks.values() if t["status"] != "running"),
                          key=lambda t: t["started"])
            for t in done[: len(_tasks) - _MAX]:
                _tasks.pop(t["id"], None)

    def run():
        task = Task(tid)
        try:
            msg = fn(task)
            status, message = "ok", msg or "done"
        except Exception as e:  # noqa: BLE001 – surface any failure to the UI
            status, message = "error", str(getattr(e, "detail", "") or e) or e.__class__.__name__
        with _lock:
            _tasks[tid].update(status=status, message=message, finished=time.time())
            if status == "ok":
                _tasks[tid]["progress"] = 100.0

    threading.Thread(target=run, name=f"task-{tid}", daemon=True).start()
    return tid


@router.get("")
def list_tasks():
    with _lock:
        return sorted((dict(t) for t in _tasks.values()), key=lambda t: -t["started"])


@router.post("/{tid}/cancel")
def cancel(tid: str):
    with _lock:
        if tid in _tasks and _tasks[tid]["status"] == "running":
            _tasks[tid]["cancel"] = True
    return {"ok": True}
