"""The state directory, ~/.ergon/<set>/: secrets, homes, logs and one sidecar per child."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path

log = logging.getLogger(__name__)

#: What ergon itself keeps in a set's state dir, so no agent's store can be one of these.
OWN = ("cabal", "claude", "fates", "git-hooks", "homes", "judge", "logs", "plans", "rescue", "run", "runs", "secrets",
       "serve", "work", "workspaces")


@dataclass(frozen=True)
class Holder:
    """What `run/<child>.json` records, so a second `ergon up` or `ergon run` can name who holds a port."""

    child: str
    pid: int
    pgid: int
    port: int | None
    argv: list[str]
    started_at: float


class StateDir:
    def __init__(self, set_name: str, root: Path | None = None):
        root = root or Path(os.environ.get("ERGON_HOME", "~/.ergon")).expanduser()
        self.root = root / set_name

    # Paths, one place, so the layout table in the design doc is checkable against code.
    secrets = property(lambda self: self.root / "secrets")
    cabal_home = property(lambda self: self.root / "cabal")
    homes = property(lambda self: self.root / "homes")
    logs = property(lambda self: self.root / "logs")
    run = property(lambda self: self.root / "run")
    # Receipts for the worktrees ergon made (worktrees.py); nothing else is ever listed or checked.
    worktrees_db = property(lambda self: self.root / "worktrees.db")
    # The set's Claude Code config dir. Its login is keyed to this path, so it never moves.
    claude_config = property(lambda self: self.root / "claude")

    # Nemesis's config, repository copies and findings (nemesis.py): the `store` in her dispatch.yaml.
    nemesis = property(lambda self: self.root / "nemesis")

    def store(self, name: str) -> Path:
        """What an agent that takes dispatches keeps between them (dispatch.Store)."""
        return self.root / name

    def judge(self, agent: str) -> Path:
        """In a rendered set, where the runner's token for its model part is kept (k8s_login.py)."""
        return self.root / "judge" / agent

    def work(self, agent: str) -> Path:
        """Where an agent's runner makes the workspaces of its dispatches (runner.py)."""
        return self.root / "work" / agent

    def home(self, agent: str) -> Path:
        return self.homes / agent

    def log_path(self, child: str) -> Path:
        return self.logs / f"{child}.log"

    def ensure(self) -> None:
        for d in (self.root, self.secrets, self.cabal_home, self.homes, self.logs, self.run):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o700)
        log.debug("state dir ready at %s", self.root)

    def write_secret(self, name: str, value: str) -> Path:
        """Write atomically at mode 600. The value is never logged."""
        path = self.secrets / name
        tmp = path.with_suffix(path.suffix + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(value)
        os.replace(tmp, path)
        log.debug("wrote secret %s (%d bytes)", name, len(value))
        return path

    def read_secret(self, name: str) -> str | None:
        path = self.secrets / name
        return path.read_text().strip() if path.exists() else None

    def record(self, holder: Holder) -> None:
        (self.run / f"{holder.child}.json").write_text(json.dumps(asdict(holder)))

    def holders(self) -> list[Holder]:
        out = []
        for p in sorted(self.run.glob("*.json")) if self.run.exists() else []:
            try:
                out.append(Holder(**json.loads(p.read_text())))
            except (ValueError, TypeError) as e:
                log.warning("ignoring unreadable sidecar %s: %s", p, e)
        return out

    def forget(self, child: str) -> None:
        (self.run / f"{child}.json").unlink(missing_ok=True)
