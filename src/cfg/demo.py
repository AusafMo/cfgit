# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""`cfg demo`: a throwaway database, a few sample config records, and the core cfgit story
played with real commands: a tracked change, an out-of-band edit, the refusal, the diff,
adopt, discard and restore. Nothing outside a temp directory is touched.

The database is a real Postgres: embedded (the `pgserver` package, no Docker) when it is
installed, else a `postgres:16-alpine` Docker container. All database access goes through
cfgit's own Postgres adapter.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, redirect_stdout
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Iterator
import uuid

ONE_LINER = "uvx --python 3.12 --from 'cfgit[demo]' cfg demo"
KEEP_DIR = Path(tempfile.gettempdir()) / "cfgit-demo"
AUTHOR = "you@cfgit.demo"

SEED = {
    "agent_configs": {
        "planner": {"model": "gpt-4.1", "temperature": 0.7, "retry": {"max": 2, "backoff_ms": 400},
                    "tools": ["search", "calendar"]},
        "refund_resolution": {"model": "claude-sonnet-4.5", "temperature": 0.2, "auto_approve_under_usd": 50},
    },
    "feature_flags": {
        "new_checkout": {"enabled": False, "rollout_pct": 0, "owners": ["payments"]},
    },
}

CONFIG = """[project]
name = "cfgit-demo"

[history]
history_collection = "cfgit_history"
heads_collection = "cfgit_heads"

[[collection]]
name = "agent_configs"
id_field = "config_id"

[[collection]]
name = "feature_flags"
id_field = "flag"

[env.dev]
database = "postgres"
uri = {uri}
needs_approval = false

[env.dev.identity]
mode = "open"
"""


class DemoUnavailable(RuntimeError):
    pass


# --- the database ---------------------------------------------------------------------------


@contextmanager
def _embedded_postgres(data_dir: Path, *, keep: bool) -> Iterator[str]:
    try:
        import pgserver
    except ImportError as exc:
        raise DemoUnavailable("embedded Postgres (pgserver) is not installed") from exc
    server = pgserver.get_server(str(data_dir), cleanup_mode=None if keep else "delete")
    try:
        yield server.get_uri()
    finally:
        if not keep:
            server.cleanup()


@contextmanager
def _docker_postgres(*, keep: bool) -> Iterator[str]:
    if shutil.which("docker") is None:
        raise DemoUnavailable("Docker is not installed")
    name = "cfgit-demo" if keep else f"cfgit-demo-{uuid.uuid4().hex[:8]}"
    run = ["docker", "run", "-d", "--name", name, "-e", "POSTGRES_PASSWORD=demo", "-e", "POSTGRES_DB=cfgit",
           "-p", "127.0.0.1::5432", "postgres:16-alpine"]
    if not keep:
        run.insert(3, "--rm")
    started = subprocess.run(run, capture_output=True, text=True)
    if started.returncode != 0:
        raise DemoUnavailable(f"could not start a Postgres container: {started.stderr.strip()}")
    try:
        port = subprocess.run(["docker", "port", name, "5432/tcp"], capture_output=True, text=True,
                              check=True).stdout.strip().splitlines()[0].rsplit(":", 1)[1]
        yield f"postgresql://postgres:demo@127.0.0.1:{port}/cfgit"
    finally:
        if not keep:
            subprocess.run(["docker", "stop", name], capture_output=True)


@contextmanager
def demo_database(work: Path, *, keep: bool) -> Iterator[tuple[str, str]]:
    """Yield (uri, kind): embedded Postgres when available, else Docker."""
    problems = []
    with ExitStack() as stack:
        for kind, start in (("embedded Postgres", lambda: _embedded_postgres(work / "pgdata", keep=keep)),
                            ("Docker Postgres", lambda: _docker_postgres(keep=keep))):
            try:
                uri = stack.enter_context(start())
            except DemoUnavailable as exc:
                problems.append(str(exc))
                continue
            yield uri, kind  # the walkthrough runs once, on the first backend that started
            return
    raise DemoUnavailable(
        "cfg demo needs a throwaway Postgres: " + "; ".join(problems) + ".\n"
        f"Run it with uv, which brings everything:  {ONE_LINER}\n"
        "or install Docker, or pip install 'cfgit[demo]' on Python 3.9-3.12."
    )


def _adapter(config_file: Path):
    from cfg.adapters.postgres import PostgresAdapter
    from cfg.core.config import load_config

    project = load_config(config_file)
    last: Exception | None = None
    for _ in range(60):  # a fresh container takes a few seconds to accept connections
        try:
            return PostgresAdapter(project=project, env_name="dev")
        except Exception as exc:  # noqa: BLE001 - retry until the server is up
            last = exc
            time.sleep(0.5)
    raise DemoUnavailable(f"the demo database did not come up: {last}")


# --- the walkthrough ------------------------------------------------------------------------


class _Player:
    def __init__(self, config_file: Path, *, step: bool, pace: float) -> None:
        self.config_file = config_file
        self.step = step and sys.stdin.isatty()
        self.pace = pace if sys.stdout.isatty() else 0.0
        self.color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")

    def _style(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def say(self, text: str) -> None:
        print()
        print(self._style(f"# {text}", "38;5;180"))

    def pause(self) -> None:
        if self.step:
            input(self._style("  (Enter for the next step)", "2"))
        elif self.pace:
            time.sleep(self.pace)

    def cfg(self, *args: str) -> int:
        from cfg.cli.main import main

        shown = " ".join(f"'{a}'" if a.startswith("=") or " " in a else a for a in args)
        print(self._style("$ ", "38;5;208") + f"cfg {shown}")
        sys.stdout.flush()
        code = main(["--config-file", str(self.config_file), "--env", "dev", "--author", AUTHOR, *args])
        sys.stdout.flush()
        sys.stderr.flush()
        self.pause()
        return code


def _story(player: _Player, adapter) -> None:
    player.say("Three live config records: two agent configs and a feature flag. Start tracking them.")
    player.cfg("import", "--all", "-m", "start tracking")
    player.cfg("status")

    player.say("A normal change goes through cfgit: versioned, drift-guarded, reversible.")
    player.cfg("set", "agent_configs:planner", "temperature=0.3", "-m", "calmer planner")

    player.say("Meanwhile someone edits the planner straight in the database, outside cfgit.")
    live = adapter.get_record("agent_configs", "planner")
    adapter.put_record("agent_configs", "planner", {**live, "model": "gpt-5-mini"})
    print("  (planner.model changed to gpt-5-mini directly in Postgres)")
    player.pause()
    player.cfg("status")

    player.say("The next cfgit write refuses instead of silently overwriting that edit, and says why.")
    player.cfg("set", "agent_configs:planner", "retry.max=5", "-m", "more retries")
    player.cfg("diff", "agent_configs:planner", "=HEAD", "=live")

    player.say("Keep the outside edit: adopt records it as a version. Then the write goes through.")
    player.cfg("adopt", "agent_configs:planner", "-m", "keep the model switch")
    player.cfg("set", "agent_configs:planner", "retry.max=5", "-m", "more retries")

    player.say("Someone flips the checkout flag to 100% in the database. This time, throw it away.")
    flag = adapter.get_record("feature_flags", "new_checkout")
    adapter.put_record("feature_flags", "new_checkout", {**flag, "enabled": True, "rollout_pct": 100})
    print("  (feature_flags.new_checkout set to enabled, 100% directly in Postgres)")
    player.pause()
    player.cfg("restore", "feature_flags:new_checkout", "=HEAD", "--discard-drift", "-m", "undo unreviewed flip")

    player.say("Every version is kept. Roll the planner back to where it started.")
    player.cfg("log", "agent_configs:planner", "--limit", "3")
    player.cfg("restore", "agent_configs:planner", "@1", "-m", "back to the original")
    player.cfg("status")


def _next_steps(config_file: Path, *, kept: bool, kind: str) -> None:
    print()
    print("That's cfgit: history, diffs and rollback for live database records, and it never")
    print("overwrites a change it did not record. Your own data: https://github.com/AusafMo/cfgit#quick-start")
    print()
    if kept:
        mcp = {"command": "uvx", "args": ["--from", "cfgit[mcp,postgres]", "cfg-mcp"],
               "env": {"CFG_CONFIG": str(config_file)}}
        print(f"The demo database is still running ({kind}). Try commands on it:")
        print(f"  export CFG_CONFIG={config_file}")
        print("  cfg status")
        print()
        print("Give it to your agent and watch the same refusal happen there. MCP server config:")
        print("  " + json.dumps(mcp))
        print(f"  (Claude Code: claude mcp add --transport stdio --env CFG_CONFIG={config_file} cfgit-demo"
              " -- uvx --from 'cfgit[mcp,postgres]' cfg-mcp)")
        print()
        print("Stop it when you're done:  cfg demo --stop")
    else:
        print("Hand it to your agent next: claude plugin install cfgit --marketplace AusafMo/cfgit")
        print("To keep the demo database for that, rerun with --keep.")


def run(*, step: bool = False, keep: bool = False, pace: float = 0.6) -> int:
    clean_env = {k: os.environ.pop(k) for k in ("CFG_CONFIG", "CFG_ENV", "CFG_AUTHOR", "CFG_OUTPUT") if k in os.environ}
    os.environ["CFG_OUTPUT"] = "human"
    os.environ["CFGIT_NO_UPDATE_CHECK"] = "1"
    # results (stdout) and hints (stderr) must interleave in order even when piped
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)
    work = KEEP_DIR if keep else Path(tempfile.mkdtemp(prefix="cfgit-demo-"))
    if keep and work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    config_file = work / ".cfg.toml"
    try:
        print("Starting a throwaway Postgres...")
        with demo_database(work, keep=keep) as (uri, kind):
            config_file.write_text(CONFIG.format(uri=json.dumps(uri)), encoding="utf-8")
            adapter = _adapter(config_file)
            for collection, records in SEED.items():
                adapter.ensure_live_table(collection)
                for record_id, doc in records.items():
                    adapter.seed_record(collection, record_id, doc)
            print(f"Using {kind}; config in {config_file}")
            from cfg.cli.main import main

            with open(os.devnull, "w") as quiet, redirect_stdout(quiet):
                main(["--config-file", str(config_file), "--env", "dev", "--author", AUTHOR, "init"])
            _story(_Player(config_file, step=step, pace=pace), adapter)
            _next_steps(config_file, kept=keep, kind=kind)
        return 0
    except DemoUnavailable as exc:
        print(f"cfg demo: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        print("\ncfg demo: stopped; cleaned up.", file=sys.stderr)
        return 130
    finally:
        os.environ.pop("CFG_OUTPUT", None)
        os.environ.update(clean_env)
        if not keep:
            shutil.rmtree(work, ignore_errors=True)


def stop() -> int:
    """Stop a database left running by `cfg demo --keep` and remove its files."""
    stopped = _stop_embedded(KEEP_DIR / "pgdata")
    if shutil.which("docker"):
        found = subprocess.run(["docker", "ps", "-aq", "--filter", "name=^cfgit-demo$"],
                               capture_output=True, text=True).stdout.strip()
        if found and subprocess.run(["docker", "rm", "-f", "cfgit-demo"], capture_output=True).returncode == 0:
            stopped = True
    shutil.rmtree(KEEP_DIR, ignore_errors=True)
    print("cfg demo: stopped the demo database." if stopped else "cfg demo: nothing was running.")
    return 0


def _stop_embedded(data_dir: Path) -> bool:
    pid_file = data_dir / "postmaster.pid"
    if not pid_file.exists():
        return False
    try:
        import pgserver

        pgserver.get_server(str(data_dir), cleanup_mode="stop").cleanup()
        return True
    except Exception:  # noqa: BLE001 - pgserver missing here (e.g. another Python): stop it by pid
        pass
    try:
        import signal

        os.kill(int(pid_file.read_text().splitlines()[0]), signal.SIGTERM)
        for _ in range(40):
            if not pid_file.exists():
                break
            time.sleep(0.25)
        return True
    except (OSError, ValueError, IndexError):
        return False
