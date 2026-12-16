"""Backends of a `DeepAgent`, resolved per run from the `thread_id`.

The `thread_id` is only known when a run starts (`RunService` puts it in
`config["configurable"]`), so a `DeepAgent` takes either a backend instance or a
function `(thread_id) -> backend`, called at the start of every run.

    DeepAgent(..., backend=StateBackend())                                  # virtual files only
    DeepAgent(..., backend=partial(default_backend, workspace="/workspace/"))  # + tmp/agents_fs/{thread_id}
    DeepAgent(..., backend=lambda tid: CompositeBackend(...))               # anything else

`remove_thread_dir()` is called by `RunService.delete()` when the last run of a
thread is deleted.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend, StateBackend
from deepagents.backends.protocol import BackendProtocol

from backend.config import SKILLS_DIR, get_settings

SKILLS_ROUTE = "/skills/"
_SAFE_THREAD_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def thread_dir(thread_id: str, *, create: bool = True) -> Path:
    """`tmp/agents_fs/{thread_id}` (`settings.agents_fs_dir`), created if needed.

    The thread id comes from the API, so it is checked before being used as a folder name.
    """
    if not thread_id or not _SAFE_THREAD_ID.match(thread_id) or ".." in thread_id:
        raise ValueError(f"thread_id {thread_id!r} can't be used as a folder name (letters, digits, '_', '-', '.')")
    path = get_settings().agents_fs_dir.resolve() / thread_id
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def remove_thread_dir(thread_id: str) -> bool:
    """Delete the on-disk workspace of a thread. Returns False if there was none."""
    try:
        path = thread_dir(thread_id, create=False)
    except ValueError:
        return False
    if not path.is_dir():
        return False
    shutil.rmtree(path)
    return True


def skills_backend() -> FilesystemBackend:
    """`backend/skills/`, mounted under `/skills/` (made read-only by `DeepAgent`'s default permissions)."""
    return FilesystemBackend(root_dir=SKILLS_DIR, virtual_mode=True)


def default_backend(
    thread_id: str | None,
    *,
    workspace: str | None = None,
    routes: dict[str, BackendProtocol] | None = None,
    sandbox: bool = False,
) -> CompositeBackend:
    """Default filesystem of a `DeepAgent`.

    - `/`: virtual files in the graph state (`StateBackend`, kept per thread by the checkpointer).
    - `/skills/`: the `backend/skills/` folder.
    - `workspace` (e.g. `"/workspace/"`): real files in `tmp/agents_fs/{thread_id}`. Off by default.
    - `routes`: extra `{prefix: backend}` routes.
    - `sandbox=True`: `/` becomes a `LocalShellBackend` rooted in `tmp/agents_fs/{thread_id}`,
      which adds the `execute` tool (shell commands). No isolation: development only.
      Execution needs the *default* backend to be a sandbox, so in this mode every file
      outside the routes is on disk and the `files` state key stays empty.
    """
    all_routes: dict[str, BackendProtocol] = {SKILLS_ROUTE: skills_backend()}
    if (workspace or sandbox) and not thread_id:
        raise ValueError("an on-disk workspace needs a thread_id: run the graph with config['configurable']['thread_id']")
    if workspace and not sandbox:
        prefix = "/" + workspace.strip("/") + "/"
        all_routes[prefix] = FilesystemBackend(root_dir=thread_dir(thread_id), virtual_mode=True)
    all_routes.update(routes or {})
    default: BackendProtocol = (
        LocalShellBackend(root_dir=thread_dir(thread_id), virtual_mode=True) if sandbox else StateBackend()
    )
    return CompositeBackend(default=default, routes=all_routes)
