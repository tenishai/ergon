"""Run by check-image.sh inside the image: Temperance's and Constance's `run` tool, called through
their rendered bundles, runs a pull request's code as the runner user (agents issue 266)."""
import asyncio
import os
import re
import sys
from pathlib import Path

import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

RUNNER_UID = "10002"
root = Path("/tmp/e/fates")
secret = Path("/tmp/e/only-agent")
secret.write_text("the seat's credential\n")
secret.chmod(0o600)
src = root / "workspaces" / "pr.1" / "src"
src.mkdir(parents=True)
(src / "a.py").write_text(f"""import os
print("uid", os.getuid())
try:
    print("read", open("{secret}").read())
except PermissionError:
    print("refused")
""")


def fill(value: str) -> str:
    """daedalus's ${NAME:-default}, with nothing set in the environment."""
    return re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", value)


async def probe(seat: str) -> str:
    bundle = yaml.safe_load((root / "fates" / seat / "agent.yaml").read_text())
    (server,) = bundle["tools"]["servers"]
    command, *args = [fill(a) for a in server["command"]]
    env = {"PATH": os.environ["PATH"], **{k: fill(v) for k, v in server["env"].items()}}
    async with stdio_client(StdioServerParameters(command=command, args=args, env=env)) as (r, w), \
            ClientSession(r, w) as session:
        await session.initialize()
        result = await session.call_tool("run", {"argv": ["python3", "a.py"], "workspace": "pr.1"})
        return "".join(c.text for c in result.content if c.type == "text")


for seat in ("temperance", "constance"):
    out = asyncio.run(probe(seat))
    if f"uid {RUNNER_UID}\n" not in out or "refused" not in out or "credential" in out:
        sys.exit(f"{seat}: {out}")
    print(f"{seat}: its probes run as uid {RUNNER_UID} and can't read the seat's files")
