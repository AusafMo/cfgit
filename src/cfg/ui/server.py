# Copyright 2026 Mohammad Ausaf. Licensed under the Apache License, Version 2.0.
"""Small localhost UI server for cfgit."""
from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
from typing import Any
from urllib.parse import parse_qs, urlparse
import webbrowser

from cfg.interfaces import actions
from cfg.interfaces.actions import ActionContext


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


class CfgUIServer(ThreadingHTTPServer):
    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        config_file: str | None,
        env: str,
        author: str | None,
    ):
        super().__init__(server_address, CfgUIHandler)
        self.config_file = config_file
        self.env = env
        self.author = author

    def server_bind(self) -> None:
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name = str(self.server_address[0])
        self.server_port = int(self.server_address[1])


class CfgUIHandler(BaseHTTPRequestHandler):
    server: CfgUIServer

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._send_text(UI_HTML, content_type="text/html; charset=utf-8")
            return
        if parsed.path == "/api/health":
            self._send_json({"ok": True})
            return
        if parsed.path == "/api/schema":
            params = parse_qs(parsed.query)
            self._send_json(self._schema(params))
            return
        if parsed.path == "/api/state":
            params = parse_qs(parsed.query)
            self._send_json(self._state(params))
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        if parsed.path != "/api/action":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        try:
            payload = self._read_json()
            name = str(payload.get("action") or "")
            engine = actions.make_engine(self._ctx(payload))
            result = actions.envelope(_run_action, name, engine, payload, record=payload.get("record"))
            self._send_json(result)
        except Exception as exc:
            self._send_json(
                {"status": "error", "code": actions.EXIT_STORAGE, "message": str(exc), "data": None},
                status=HTTPStatus.INTERNAL_SERVER_ERROR,
            )

    def _ctx(self, payload: dict[str, Any] | None = None, params: dict[str, list[str]] | None = None) -> ActionContext:
        payload = payload or {}
        params = params or {}
        return ActionContext(
            config_file=_first(params, "config_file") or payload.get("config_file") or self.server.config_file,
            env=_first(params, "env") or str(payload.get("env") or self.server.env),
            author=_first(params, "author") or payload.get("author") or self.server.author,
        )

    def _schema(self, params: dict[str, list[str]]) -> dict[str, Any]:
        try:
            project = actions.load_config(_first(params, "config_file") or self.server.config_file)
            return {
                "status": "ok",
                "data": {
                    "project": project.name,
                    "config_file": str(project.path),
                    "envs": sorted(project.envs),
                    "collections": [
                        {
                            "name": item.name,
                            "id_field": item.id_field,
                            "live_when": item.live_when,
                        }
                        for item in project.collections
                    ],
                    "connections": actions.to_json(project.connections),
                    "impact": {
                        "provider": os.getenv("CFGIT_UI_IMPACT_PROVIDER")
                        or project.connections.ai_provider,
                        "model": os.getenv("CFGIT_UI_IMPACT_MODEL") or None,
                    },
                },
            }
        except Exception as exc:
            return {"status": "error", "message": str(exc), "data": None}

    def _state(self, params: dict[str, list[str]]) -> dict[str, Any]:
        ctx = self._ctx(params=params)
        engine = actions.make_engine(ctx)
        who, _ = actions.whoami(engine)
        rows, code = actions.status(engine)
        branches: list[dict[str, Any]] = []
        prs: list[dict[str, Any]] = []
        try:
            branches, _ = actions.branch_list(engine)
            prs, _ = actions.pr_list(engine, status="open")
        except Exception:
            branches = []
            prs = []
        recent, _ = actions.recent_history(engine, limit=50)
        return {
            "status": "dirty" if code == actions.EXIT_DIRTY else "ok",
            "code": code,
            "message": "",
            "data": {
                "whoami": actions.to_json(who),
                "status": actions.to_json(rows),
                "recent_history": actions.to_json(recent),
                "branches": actions.to_json(branches),
                "prs": actions.to_json(prs),
            },
        }

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 5_000_000:
            raise ValueError("request body is too large")
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        return data

    def _send_json(self, value: Any, *, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(actions.to_json(value), indent=2, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_text(self, value: str, *, content_type: str) -> None:
        body = value.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def run_ui(
    *,
    config_file: str | None = None,
    env: str = "dev",
    author: str | None = None,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
    allow_port_fallback: bool = True,
) -> int:
    server = _bind_server(
        host=host,
        port=port,
        config_file=config_file,
        env=env,
        author=author,
        allow_port_fallback=allow_port_fallback,
    )
    actual_host, actual_port = server.server_address
    url = f"http://{actual_host}:{actual_port}/"
    print(f"cfg ui listening on {url}", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\ncfg ui stopped")
    finally:
        server.server_close()
    return 0


def _bind_server(
    *,
    host: str,
    port: int,
    config_file: str | None,
    env: str,
    author: str | None,
    allow_port_fallback: bool = True,
) -> CfgUIServer:
    last_error: OSError | None = None
    candidates = range(port, port + 50) if allow_port_fallback else range(port, port + 1)
    for candidate in candidates:
        try:
            return CfgUIServer(
                (host, candidate),
                config_file=config_file,
                env=env,
                author=author,
            )
        except OSError as exc:
            last_error = exc
            if exc.errno not in {48, 98, 10048}:
                raise
            if not allow_port_fallback:
                raise OSError(f"could not bind {host}:{port}; port is already in use") from exc
    raise OSError(f"could not bind {host}:{port}-{port + 49}") from last_error


def _run_action(name: str, engine: Any, payload: dict[str, Any]) -> tuple[Any, int]:
    return actions.run_named_action(name, engine, payload)


def _first(params: dict[str, list[str]], key: str) -> str | None:
    values = params.get(key) or []
    if not values:
        return None
    return values[0] or None


def find_free_port(host: str = DEFAULT_HOST) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


UI_HTML = r"""<!doctype html>
<html lang="en" data-theme="light">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>cfgit</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Geist:wght@400..700&family=Geist+Mono:wght@400..600&display=swap" rel="stylesheet">
  <style>
    /* ============ cfgit · git workflow, cfgit skin ============ */
    :root{
      --disp:"Geist",-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;
      --body:"Geist",-apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif;
      --mono:"Geist Mono",ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace;
      /* dashed drift ring, drawn as an SVG stroke so the dashes divide the circumference
         evenly (a CSS dashed border bunches them to one side, and too many small dashes read
         as a fuzzy dotted ring). Used as a mask; color comes from --amber. 5 clean dashes:
         (4.0 dash + 2.28 gap) x5 ~= circumference 2*pi*5 = 31.4. */
      --drift-ring:url('data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 13 13"><circle cx="6.5" cy="6.5" r="5" fill="none" stroke="black" stroke-width="1.8" stroke-dasharray="4.0 2.28" stroke-linecap="butt"/></svg>');
    }
    /* LIGHT (default): the cfgit paper. Warm off-white ground, near-black ink, one
       vermilion accent for primary actions, focus and selection; drift stays ochre so it
       never reads as the accent. Matches ausafmo.com/cfgit. */
    [data-theme="light"]{
      --bg:#fbfaf8; --chrome:#f7f5f0; --panel:#ffffff; --panel2:#f6f3ec; --raise:#efebe2;
      --edge:#ece7de; --edge2:#e1dbcf; --hover:#c9c1b4;
      --ink:#1c1410; --dim:#655c55; --faint:#8a8179; --select-ink:#1c1410;
      --accent:#ec5b2c; --accent-soft:rgba(236,91,44,.12); --on-accent:#1c1410;
      /* primary action = vermilion */
      --blue:#ec5b2c; --blue2:#f06a3d;
      --amber:#a86b00; --amber-bg:rgba(201,138,20,.12);
      --moss:#1d6b3a; --moss-bg:rgba(29,107,58,.09);
      --sky:#655c55; --sky-bg:rgba(101,92,85,.09);
      --red:#b42318; --red-bg:rgba(180,35,24,.08);
      --paper:#ffffff; --paper-edge:#ece7de; --paper-ink:#1c1410; --paper-dim:#8a8179;
      --paper-del:#fcebe6; --paper-del-ink:#a3341a; --paper-add:#e9f4ec; --paper-add-ink:#1d6b3a;
      --paper-del-gut:#f6dcd3; --paper-del-gutink:#b5604a; --paper-add-gut:#d8ebdd; --paper-add-gutink:#4f8a62;
      --paper-gutter:#faf8f4;
      --glow:radial-gradient(60% 140% at 22% 0%,rgba(236,91,44,.06),transparent 70%),radial-gradient(50% 140% at 88% 0%,rgba(18,61,44,.04),transparent 70%);
      --scrim:rgba(28,20,16,.32);
      --glow-side:radial-gradient(120% 40% at 0% 0%,rgba(236,91,44,.035),transparent 70%);
      --shadow:0 1px 2px rgba(28,20,16,.04),0 24px 48px -28px rgba(60,30,10,.32);
      --card:0 0 0 1px rgba(28,20,16,.06),0 1px 2px rgba(28,20,16,.03),0 22px 50px -32px rgba(60,30,10,.28);
    }
    /* DARK: the obsidian recording slab from the product page's terminal. */
    [data-theme="dark"]{
      --bg:#0d0f13; --chrome:#111419; --panel:#141820; --panel2:#191e27; --raise:#222833;
      --edge:#1f242d; --edge2:#2b313c; --hover:#4a5160;
      --ink:#f4f5f7; --dim:#a3a9b5; --faint:#7d8492; --select-ink:#f4f5f7;
      --accent:#ec5b2c; --accent-soft:rgba(236,91,44,.18); --on-accent:#140c08;
      --blue:#ec5b2c; --blue2:#f26d40;
      --amber:#f7be5e; --amber-bg:rgba(247,190,94,.12);
      --moss:#61e396; --moss-bg:rgba(97,227,150,.10);
      --sky:#a3a9b5; --sky-bg:rgba(163,169,181,.10);
      --red:#ff8274; --red-bg:rgba(255,130,116,.12);
      --paper:#111419; --paper-edge:#1f242d; --paper-ink:#e6e8ec; --paper-dim:#7d8492;
      --paper-del:#2a1414; --paper-del-ink:#ff8274; --paper-add:#10251a; --paper-add-ink:#61e396;
      --paper-del-gut:#331818; --paper-del-gutink:#c9675c; --paper-add-gut:#132c1f; --paper-add-gutink:#4fb37a;
      --paper-gutter:#0f1216;
      --glow:radial-gradient(60% 140% at 22% 0%,rgba(236,91,44,.06),transparent 70%),radial-gradient(50% 140% at 88% 0%,rgba(97,227,150,.025),transparent 70%);
      --scrim:rgba(0,0,0,.55);
      --glow-side:radial-gradient(120% 40% at 0% 0%,rgba(236,91,44,.04),transparent 70%);
      --shadow:0 28px 60px -28px rgba(0,0,0,.7);
      --card:0 0 0 1px rgba(255,255,255,.06),0 28px 60px -32px rgba(0,0,0,.7);
    }
    *{box-sizing:border-box}
    html,body{height:100%}
    body{margin:0;background:var(--bg);color:var(--ink);font-family:var(--body);font-size:13.5px;line-height:1.5;letter-spacing:-.005em;
      -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility}
    button,input,select{font:inherit;color:inherit}
    ::selection{background:var(--accent);color:#fff}
    .mono{font-family:var(--mono)}
    *::-webkit-scrollbar{width:10px;height:10px}
    *::-webkit-scrollbar-thumb{background:var(--edge2);border-radius:6px;border:2px solid transparent;background-clip:content-box}
    *::-webkit-scrollbar-thumb:hover{background:var(--faint);background-clip:content-box}

    .app{display:grid;grid-template-columns:228px minmax(0,1fr);height:100vh;min-height:0;max-width:100vw;overflow:hidden}

    /* ---- sidebar ---- */
    .side{display:flex;flex-direction:column;gap:22px;min-height:0;overflow:auto;padding:20px 14px 14px;background:var(--glow-side),var(--chrome);border-right:1px solid var(--edge)}
    .side-brand{display:flex;flex-direction:column;gap:6px;padding:0 6px}
    .side .brand{align-items:center;gap:9px;font-size:23px}
    .proj{font-family:var(--mono);font-size:12px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .side .scopebar{display:flex;flex-direction:column;align-items:stretch;gap:12px;padding:0}
    .side .pick{display:flex;flex-direction:column;align-items:stretch;gap:5px}
    .side .pick>span:first-child{display:flex;align-items:center;gap:6px;padding:0 6px;font-family:var(--body);font-size:11.5px;font-weight:500;letter-spacing:0;text-transform:none;color:var(--faint)}
    .side .selectbox,.side .branchbox,.side .envbox{width:100%;max-width:none;min-width:0}
    .side .branch-state{margin-left:auto;font-style:normal;font-family:var(--mono);font-size:10.5px;line-height:1;color:var(--faint)}
    .side .branch-state.open{color:var(--moss)}
    .nav{display:flex;flex-direction:column;gap:2px}
    .nav-i{display:flex;align-items:center;gap:10px;height:36px;padding:0 10px;border:0;border-radius:10px;background:transparent;color:var(--dim);font-size:13.5px;font-weight:500;text-align:left;cursor:pointer;transition:background-color .12s,color .12s}
    .nav-i:hover{color:var(--ink);background:var(--panel2)}
    .nav-i.on{color:var(--ink);font-weight:600;background:var(--panel);box-shadow:var(--card)}
    .nav-i .oct{width:17px;height:17px;flex:0 0 auto}
    .nav-i .count{margin-left:auto;min-width:20px;padding:1px 7px;border-radius:999px;background:var(--panel2);color:var(--dim);font-family:var(--mono);font-size:10.5px;text-align:center}
    .nav-i.on .count{background:var(--bg)}
    .nav-i .count.hot{background:var(--amber-bg);color:var(--amber)}
    .side-foot{margin-top:auto;display:flex;flex-direction:column;gap:10px;padding-top:14px;border-top:1px solid var(--edge)}
    .side .who{gap:8px;padding:0 4px;font-size:12px;min-width:0}
    .side #whoTxt{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .side-row{display:flex;align-items:center;gap:8px}
    .side-row{justify-content:space-between}
    .side-row .ghost.icon{width:32px;padding:0;justify-content:center;flex:0 0 auto}
    #refresh.spinning .i{animation:spin .7s linear infinite}
    .side-row .seg{flex:1;justify-content:stretch}
    .side-row .seg button{flex:1;justify-content:center}

    /* ---- main ---- */
    .main{display:grid;grid-template-rows:auto minmax(0,1fr);min-width:0;min-height:0}
    .bar{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;min-width:0;padding:22px 26px 16px;border-bottom:1px solid var(--edge);background:var(--glow),var(--bg)}
    .bar-t{min-width:0}
    .app:not(.activity-mode):not(.pr-mode):not(.branches-mode) .main{grid-template-rows:minmax(0,1fr)}
    .app:not(.activity-mode):not(.pr-mode):not(.branches-mode) .bar{display:none}
    .eyebrow{font-family:var(--mono);font-size:11px;color:var(--faint);margin-bottom:4px}
    .bar h1{margin:0;font-family:var(--disp);font-weight:600;font-size:26px;line-height:1.1;letter-spacing:-.035em;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .bar .cmdset{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-end}
    .ghost.go{background:var(--blue);border-color:var(--blue);color:var(--on-accent);font-weight:600}
    .ghost.go:hover:not(:disabled){background:var(--blue2);border-color:var(--blue2)}

    .brand{display:flex;align-items:baseline;gap:7px;min-width:0;max-width:560px;overflow:hidden;color:var(--ink);font-family:var(--disp);font-weight:650;font-size:21px;line-height:1.2;letter-spacing:-.045em;white-space:nowrap}
    .brand .dot{color:var(--edge2);font-weight:400}
    .brand #projectName{font-weight:500;letter-spacing:-.03em;color:var(--dim)}
    .mark{flex:0 0 auto}
    .mark__i{position:relative;display:inline-block}
    .mark__i::after{content:"";position:absolute;left:50%;top:.1em;width:.15em;height:.15em;background:var(--accent);transform:translateX(-50%) rotate(45deg);border-radius:.02em}
    #projectName{display:block;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .repo-scope{font-family:var(--mono);font-size:10.5px;letter-spacing:.04em;color:var(--dim);background:var(--panel);box-shadow:0 0 0 1px var(--edge2);border-radius:999px;padding:1px 9px;line-height:18px}
    .who{display:flex;align-items:center;gap:9px;font-size:12.5px;color:var(--dim);min-width:0}
    .who .ava{width:22px;height:22px;border-radius:999px;display:grid;place-items:center;font-family:var(--mono);
      font-size:10px;font-weight:600;color:var(--ink);background:var(--raise);border:1px solid var(--edge2)}
    .who b{color:var(--ink);font-weight:600}
    .chip{font-family:var(--mono);font-size:10.5px;letter-spacing:.04em;
      padding:2px 9px;border-radius:999px;border:1px solid var(--edge2);color:var(--dim);line-height:1.4}
    .chip.open{color:var(--moss);border-color:var(--moss-bg);background:var(--moss-bg)}
    .chip.warn{color:var(--amber);border-color:var(--amber-bg);background:var(--amber-bg);cursor:help}
    .scopebar,.cmdset{display:flex;align-items:center;gap:7px;min-width:0}
    .pick{display:flex;align-items:center;gap:6px;min-width:0}
    .pick span{font-family:var(--mono);font-size:10px;letter-spacing:.07em;text-transform:uppercase;color:var(--faint);white-space:nowrap}
    .selectbox{position:relative;display:inline-flex;align-items:center;min-width:0;z-index:1}
    .selectbox.open{z-index:80}
    .seg{display:flex;align-items:center;height:32px;background:var(--panel2);border:1px solid var(--edge);border-radius:999px;padding:3px;gap:2px;min-width:0}
    .seg button .i{width:13px;height:13px}
    .seg button{display:inline-flex;align-items:center;gap:5px;border:0;background:transparent;color:var(--dim);height:100%;padding:0 11px;border-radius:999px;font-size:12px;font-weight:500;cursor:pointer;line-height:1}
    .seg button:hover{color:var(--ink)}
    .seg button.on{background:var(--panel);color:var(--ink);box-shadow:0 1px 2px rgba(28,20,16,.08),0 0 0 1px var(--edge)}
    .envpick{appearance:none;-webkit-appearance:none;height:32px;background:var(--panel);border:1px solid var(--edge2);border-radius:6px;color:var(--ink);min-width:0;
      padding:0 30px 0 28px;font-size:12px;font-family:var(--mono)}
    .envpick:hover{border-color:var(--hover);background:var(--panel2)}
    .selectbox .envpick{position:absolute;inset:0;width:100%;height:100%;opacity:0;pointer-events:none}
    .branchpick{width:170px;max-width:170px}
    .envbox{min-width:88px}
    .branchbox{width:170px;max-width:170px}
    .select-trigger{display:grid;grid-template-columns:auto minmax(0,1fr) auto;align-items:center;gap:8px;width:100%;height:32px;
      background:var(--panel);border:1px solid var(--edge2);border-radius:999px;color:var(--select-ink);
      padding:0 12px;font-family:var(--mono);font-size:12px;line-height:1;text-align:left;cursor:pointer}
    .select-trigger:hover,.selectbox.open .select-trigger{border-color:var(--hover);background:var(--panel)}
    .select-trigger:disabled{opacity:.5;cursor:default}
    .selectbox.branchbox .select-trigger:hover,.selectbox.branchbox.open .select-trigger{border-color:var(--moss)}
    .select-mark{width:7px;height:7px;border-radius:2px;background:var(--dim);box-shadow:0 0 0 3px var(--sky-bg);flex:0 0 auto}
    .branchbox .select-mark{background:var(--moss);box-shadow:0 0 0 3px var(--moss-bg)}
    .select-trigger .select-value{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0;color:var(--select-ink);font-weight:600}
    .select-caret{width:7px;height:7px;border-right:1.5px solid var(--dim);border-bottom:1.5px solid var(--dim);transform:rotate(45deg) translateY(-2px);justify-self:end}
    .selectbox.open .select-caret{transform:rotate(225deg) translate(-1px,-1px);border-color:var(--ink)}
    .select-menu{position:absolute;left:0;top:calc(100% + 6px);z-index:100;min-width:100%;max-width:min(420px,calc(100vw - 24px));max-height:260px;overflow:auto;
      display:none;padding:6px;background:var(--panel);border:1px solid var(--edge);border-radius:14px;box-shadow:var(--shadow)}
    .selectbox.open .select-menu{display:flex;flex-direction:column;gap:3px}
    .select-option{display:grid;grid-template-columns:18px minmax(0,1fr);align-items:center;gap:7px;width:100%;border:1px solid transparent;border-radius:8px;
      background:transparent;color:var(--select-ink);padding:8px 9px;font-family:var(--mono);font-size:12.5px;font-weight:600;line-height:1.25;text-align:left;cursor:pointer}
    .select-option:hover,.select-option:focus-visible{outline:none;color:var(--select-ink);background:var(--panel2);border-color:transparent}
    .select-option[aria-selected="true"]{color:var(--select-ink);background:var(--panel2);border-color:var(--edge2);font-weight:700}
    .branchbox .select-option[aria-selected="true"]{background:var(--moss-bg);border-color:var(--moss)}
    .select-check{color:transparent;font-weight:700}
    .select-option[aria-selected="true"] .select-check{color:var(--ink)}
    .branchbox .select-option[aria-selected="true"] .select-check{color:var(--moss)}
    .select-option .txt{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--select-ink)}
    .branch-state{font-family:var(--mono);font-size:10.5px;color:var(--dim);line-height:32px;white-space:nowrap}
    .branch-state.open{color:var(--moss)}
    .ghost{display:inline-flex;align-items:center;gap:6px;height:32px;background:var(--panel);border:1px solid var(--edge2);border-radius:999px;color:var(--ink);min-width:0;
      padding:0 14px;font-size:12px;font-weight:500;cursor:pointer;white-space:nowrap}
    .ghost:hover:not(:disabled){color:var(--ink);border-color:var(--hover);background:var(--panel)}
    .ghost:disabled{opacity:.42;cursor:default}
    button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:2px solid var(--accent);outline-offset:2px}

    /* ---- 3 columns ---- */
    .cols{display:grid;grid-template-columns:minmax(230px,268px) minmax(0,1fr) minmax(240px,280px);grid-template-areas:"rec diff hist";min-height:0;min-width:0;background:var(--bg)}
    .pane{min-height:0;min-width:0;display:flex;flex-direction:column;border-right:1px solid var(--edge);overflow:hidden;background:var(--bg)}
    .records-pane{grid-area:rec;background:var(--chrome)}
    .diff-pane{grid-area:diff}
    .history-pane{grid-area:hist;border-right:0;border-left:1px solid var(--edge)}
    .inbox-pane{display:none}
    .app.activity-mode .cols{grid-template-columns:minmax(0,1fr);grid-template-areas:"inbox"}
    .app.activity-mode .inbox-pane{display:flex;grid-area:inbox;border-right:0}
    .app.activity-mode .records-pane,.app.activity-mode .diff-pane,.app.activity-mode .history-pane{display:none}
    .app.pr-mode .cols{grid-template-columns:minmax(380px,480px) minmax(0,1fr);grid-template-areas:"hist diff"}
    .app.pr-mode .records-pane{display:none}
    .app.pr-mode .history-pane{border-left:0;border-right:1px solid var(--edge)}
    .app.branches-mode .cols{grid-template-columns:minmax(0,1fr);grid-template-areas:"hist"}
    .app.branches-mode .records-pane,.app.branches-mode .diff-pane{display:none}
    .app.branches-mode .history-pane{border:0}
    .app.branches-mode .history-pane>.ph,.app.pr-mode .history-pane>.ph{display:none}
    /* Branch/PR workflow buttons belong to their tab: hidden by default (Records/Activity),
       shown only when their tab's screen is active. */
    .cmd-branches,.cmd-pr{display:none}
    .app.branches-mode .cmd-branches{display:inline-flex}
    .app.pr-mode .cmd-pr{display:inline-flex}
        .ph{display:flex;align-items:center;gap:9px;height:44px;padding:0 16px;flex:0 0 auto;
      border-bottom:1px solid var(--edge);background:var(--bg)}
    .ph .lab{font-family:var(--disp);font-weight:600;font-size:13px;letter-spacing:-.01em;color:var(--ink)}
    .ph .sp{flex:1}
    .ph .ct{font-family:var(--mono);font-size:11px;color:var(--faint)}
    .scroll{overflow:auto;flex:1;min-height:0}

    /* ---- LEFT: Compass-style collection tree ---- */
    .find{position:relative;padding:12px 12px 6px;background:var(--chrome);flex:0 0 auto}
    .find>.i{position:absolute;left:23px;top:21px;width:14px;height:14px;color:var(--faint);pointer-events:none}
    .find>.kbd{position:absolute;right:21px;top:19px;pointer-events:none}
    .find input{width:100%;height:34px;background:var(--panel);border:1px solid var(--edge2);border-radius:10px;
      padding:0 34px 0 33px;font-size:12.5px;font-family:var(--mono)}
    .find input:focus~.kbd{opacity:0}
    .find input:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
    .find input::placeholder{color:var(--faint)}
    .filterbar{display:flex;gap:6px;padding:8px 12px 8px;flex-wrap:wrap;flex:0 0 auto;border-bottom:1px solid var(--edge)}
    .fchip{background:transparent;border:1px solid var(--edge2);border-radius:999px;color:var(--dim);
      padding:3px 10px;font-size:12px;font-weight:500;cursor:pointer;display:flex;align-items:center;gap:6px;transition:background-color .12s,color .12s}
    .fchip:hover{color:var(--ink);border-color:var(--hover)}
    .fchip.on{background:var(--ink);color:var(--bg);border-color:var(--ink)}
    .fchip .n{font-family:var(--mono);font-size:10.5px;color:var(--faint)}
    .fchip.on .n{color:var(--bg);opacity:.7}
    .tree{padding:6px 0 14px}
    .coll{user-select:none}
    .coll-h{display:flex;align-items:center;gap:8px;padding:8px 14px;cursor:pointer}
    .coll-h:hover{background:var(--panel2)}
    .tw{width:14px;text-align:center;color:var(--faint);font-size:10px;transition:transform .12s;flex:0 0 auto}
    .coll.open .tw{transform:rotate(90deg)}
    .coll-ic{width:15px;height:15px;flex:0 0 auto;color:var(--dim)}
    .coll-nm{flex:1;min-width:0;font-family:var(--mono);font-size:12.5px;font-weight:500;color:var(--ink);
      overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .coll-ct{font-family:var(--mono);font-size:10.5px;color:var(--faint)}
    .coll-warn{width:7px;height:7px;border-radius:50%;background:var(--amber);flex:0 0 auto}
    .docs{display:none}
    .coll.open .docs{display:block}
    .doc{display:flex;align-items:center;gap:9px;padding:6px 12px 6px 30px;cursor:pointer;position:relative}
    .doc::before{content:"";position:absolute;left:18px;top:0;bottom:0;width:1px;background:var(--edge)}
    .doc:hover{background:var(--panel2)}
    .doc.sel{background:var(--panel2)}
    .doc.sel::after{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;background:var(--accent)}
    .doc .st{width:7px;height:7px;border-radius:50%;flex:0 0 auto}
    .st.clean{background:var(--moss)} .st.drift{background:var(--amber);box-shadow:0 0 0 3px var(--amber-bg)} .st.new{background:var(--sky)} .st.deleted{background:var(--dim)}
    .doc .nm{flex:1;min-width:0;font-family:var(--mono);font-size:12px;display:flex;align-items:baseline;gap:0;
      overflow:hidden;white-space:nowrap}
    .doc .nm .pre{color:var(--faint);flex:0 1 auto;overflow:hidden;text-overflow:ellipsis;min-width:0}
    .doc .nm .leaf{color:var(--dim);flex:0 0 auto}
    .doc.sel .nm .leaf{color:var(--ink)}
    .doc .rt{font-family:var(--mono);font-size:10px;color:var(--faint);flex:0 0 auto}
    .doc.sel .nm{color:var(--ink)}
    /* multi-select "in context" marker (cmd/ctrl-click adds a record to the impact context) */
    .doc.ctx{background:var(--sky-bg)}
    .doc.ctx .ckx{color:var(--sky)}
    .ckx{flex:0 0 auto;width:13px;height:13px;display:grid;place-items:center;font-size:10px;color:transparent}
    .doc:hover .ckx{color:var(--edge2)}
    .doc.ctx:hover .ckx{color:var(--sky)}
    .tag{font-family:var(--mono);font-size:10px;letter-spacing:.02em;text-transform:lowercase;
      padding:1px 7px;border-radius:999px}
    .tag.drift{color:var(--amber);background:var(--amber-bg)}
    .tag.new{color:var(--sky);background:var(--sky-bg)}
    .tag.deleted{color:var(--dim)}
    .empty{padding:28px 14px;color:var(--faint);font-size:12.5px;text-align:center}

    /* ---- MIDDLE: commit graph + timeline (the signature rail) ---- */
    .ghost-pane{padding:42px 22px;color:var(--faint);font-size:13px;text-align:center;line-height:1.7}
    .ghost-pane .big{font-family:var(--disp);font-size:16px;font-weight:600;letter-spacing:-.02em;color:var(--ink);margin-bottom:6px}
    .selhdr{padding:16px;border-bottom:1px solid var(--edge);flex:0 0 auto;background:var(--bg)}
    .selhdr .nm{font-family:var(--mono);font-size:14px;font-weight:600;letter-spacing:-.01em;word-break:break-all;line-height:1.4}
    .selhdr .meta{margin-top:6px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:11.5px;color:var(--dim)}
    .rail{padding:8px 0 18px}
    .node{position:relative;padding:10px 14px 10px 40px;cursor:pointer}
    .node:hover{background:var(--panel2)}
    .node.sel{background:var(--panel2)}
    .node.sel::before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;background:var(--accent)}
    /* graph rail: vertical line + node markers */
    /* line center (20.5 + 2/2 = 21.5) is aligned to the marker center (15 + 13/2 = 21.5). */
    .node .line{position:absolute;left:20.5px;top:0;bottom:0;width:2px;background:var(--edge2)}
    .node:first-child .line{top:20px}
    .node:last-child .line{bottom:calc(100% - 20px)}
    .node .mk{position:absolute;left:15px;top:14px;width:13px;height:13px;border-radius:50%;
      background:var(--panel);border:2px solid var(--moss);z-index:1}
    .node.commit .mk{border-color:var(--ink)}
    .node.restore .mk{border-color:var(--sky)}
    .node.adopt .mk{border-color:var(--moss)}
    .node.importt .mk{border-color:var(--faint)}
    /* drift = open dashed ring in amber. A CSS `border:dashed` renders its dashes from a
       fixed origin, so they bunch to one side and the ring reads as off-center. Instead we
       draw the ring as an SVG stroke whose dash pattern divides the circumference evenly
       (perfectly symmetric), applied as a mask so it still respects the theme amber var.
       An opaque base fill (pane bg + amber tint) keeps the timeline rail from showing through. */
    .node.live .mk{border:0;z-index:2;background:linear-gradient(var(--amber-bg),var(--amber-bg)),var(--panel);
      animation:pulse 2.4s ease-in-out infinite}
    .node.live .mk::after{content:"";position:absolute;inset:0;background:var(--amber);
      -webkit-mask:var(--drift-ring) center/contain no-repeat;mask:var(--drift-ring) center/contain no-repeat}

    @keyframes pulse{0%,100%{box-shadow:0 0 0 0 var(--amber-bg)}50%{box-shadow:0 0 0 5px transparent}}
    .node .msg{font-size:13.5px;line-height:1.4;margin-bottom:5px;color:var(--ink)}
    .node.live .msg{color:var(--amber);font-weight:500}
    .node .sub{display:flex;gap:4px 8px;align-items:center;flex-wrap:wrap;font-family:var(--mono);font-size:10.5px;color:var(--faint)}
    .op{display:inline-flex;align-items:center;gap:4px;font-family:var(--mono);font-size:10px;letter-spacing:.02em;text-transform:lowercase;
      padding:1px 7px;border-radius:999px;border:1px solid var(--edge2);color:var(--dim);line-height:1.5}
    .op.r-restore{color:var(--sky);border-color:var(--sky-bg)}
    .op.r-adopt{color:var(--moss);border-color:var(--moss-bg)}
    .op.r-commit{color:var(--ink);border-color:var(--edge2)}
    .op.r-drift{color:var(--amber);border-color:var(--amber-bg);background:var(--amber-bg)}
    .selhdr .nm.title{font-family:var(--disp);font-size:16px;letter-spacing:-.02em}

    /* ---- RIGHT: paper diff (the reading surface) ---- */
    .dhead{display:flex;align-items:center;flex-wrap:wrap;gap:10px 14px;min-height:76px;padding:14px 20px;flex:0 0 auto;
      border-bottom:1px solid var(--edge);background:var(--bg)}
    .dh-l{display:flex;flex-direction:column;gap:3px;min-width:0;flex:1 1 280px}
    .dh-eyebrow{display:flex;align-items:center;gap:12px;min-height:16px;font-family:var(--mono);font-size:11px;color:var(--faint)}
    .qnav{display:inline-flex;align-items:center;gap:1px;color:var(--amber)}
    .qnav>span{margin-right:5px}
    .qnav .btn.icon{width:24px;height:24px;color:var(--dim)}
    .impact .ih .i{color:var(--dim)}
    .dh-eyebrow:empty,.dh-title:empty{display:none}
    .dh-title{display:flex;align-items:center;gap:10px;min-width:0;font-family:var(--mono);font-size:17px;font-weight:600;letter-spacing:-.02em;color:var(--ink)}
    .dh-title{flex-wrap:wrap;row-gap:4px}
    .dh-title b{min-width:0;overflow-wrap:anywhere;font-weight:600}
    .dh-title.prose b{font-family:var(--disp);font-size:18px;letter-spacing:-.025em;line-height:1.25;overflow-wrap:break-word}
    .dh-title .tag{flex:0 0 auto;white-space:nowrap;font-family:var(--mono);font-weight:500;letter-spacing:0}
    #dActs{flex-wrap:wrap;justify-content:flex-end}
    .dhead .t{font-size:12.5px;color:var(--dim);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .dhead .t b{color:var(--ink);font-family:var(--mono)}
    .dhead .sp{flex:1}
    #dActs{display:flex;align-items:center;gap:8px;min-width:0}
    /* buttons, icons and key hints: styled after coss ui (small fixed heights, 1px edge, soft
       inset), rebuilt in plain CSS. No dependency. */
    .btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;height:30px;border:1px solid var(--edge2);border-radius:999px;padding:0 13px;font-size:12.5px;cursor:pointer;
      background:var(--panel);color:var(--ink);font-weight:500;white-space:nowrap;box-shadow:0 1px 0 rgba(28,20,16,.03);transition:background-color .14s,border-color .14s,color .14s,transform .1s}
    .btn:hover:not(:disabled){border-color:var(--hover)}
    .btn:active:not(:disabled){transform:scale(.97)}
    .btn.go{background:var(--blue);border-color:var(--blue);color:var(--on-accent);font-weight:600}
    .btn.go:hover:not(:disabled){background:var(--blue2);border-color:var(--blue2)}
    .btn.warn{color:var(--amber);border-color:var(--amber-bg)}
    .btn.danger{color:var(--red);border-color:var(--red-bg)}
    .btn.danger:hover:not(:disabled){border-color:var(--red);background:var(--red-bg)}
    .btn.solid-danger{background:var(--red);border-color:var(--red);color:#fff;font-weight:600}
    .btn.quiet{background:transparent;border-color:transparent;box-shadow:none;color:var(--dim)}
    .btn.quiet:hover:not(:disabled){color:var(--ink);background:var(--panel2);border-color:transparent}
    .btn.icon{width:30px;padding:0}
    .btn:disabled{opacity:.45;cursor:default}
    .btn .i{width:14px;height:14px}
    .btn .kbd{height:16px;min-width:16px;font-size:10px;margin-right:-4px}
    .btn.go .kbd{color:var(--on-accent);background:rgba(255,255,255,.22);box-shadow:none}
    .i{width:15px;height:15px;flex:0 0 auto;fill:none;stroke:currentColor;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
    .kbd{display:inline-grid;place-items:center;min-width:18px;height:18px;padding:0 5px;border-radius:5px;font-family:var(--mono);font-size:10.5px;font-weight:500;line-height:1;
      color:var(--faint);background:var(--panel);box-shadow:inset 0 0 0 1px var(--edge2),0 1px 0 var(--edge2)}
    /* padding lives on .paper as margin (not on the scroll box) so the sticky field header
       pins flush to the visible top edge — sticky top:0 references the scroll content box. */
    .paperwrap{flex:1;min-height:0;min-width:0;overflow:auto;background:var(--bg);padding:18px}
    /* no overflow:hidden here — it would clip the sticky field header. Round the top via the
       legend; the bottom rows sit flush (the paper border still reads as rounded). */
    .paper{background:var(--paper);color:var(--paper-ink);border:0;border-radius:14px;min-width:0;
      box-shadow:var(--card);font-family:var(--mono);font-size:12.5px;margin:0 0 16px}
    .paper-h{border-radius:14px 14px 0 0}
    .paper-h{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);border-bottom:1px solid var(--paper-edge)}
    .paper-h>div{padding:9px 16px;font-size:10.5px;letter-spacing:.07em;text-transform:uppercase;color:var(--paper-dim);
      display:flex;align-items:center;gap:7px}
    .paper-h .r{border-left:1px solid var(--paper-edge)}
    .paper-h .swatch{width:8px;height:8px;border-radius:2px}
    .paper-h .l .swatch{background:var(--paper-del-ink)} .paper-h .r .swatch{background:var(--paper-add-ink)}
    .record-title{display:flex;align-items:center;gap:8px;min-height:32px;
      padding:6px 16px;background:var(--paper-gutter);border-bottom:1px solid var(--paper-edge);
      color:var(--paper-ink);font-size:11px;font-weight:600;letter-spacing:.02em}
    .record-title .op{background:rgba(43,42,37,.06);border-color:var(--paper-edge);color:var(--paper-dim)}
    .frow{border-bottom:1px solid var(--paper-edge)}
    .frow:last-child{border-bottom:0}
    /* the field name is the sticky header for its whole diff: it pins to the top of the
       scroll area and stays visible the entire time you scroll that field's lines.
       its parent .frow is tall (the full field diff), so sticky has room to travel.
       the leading fold's expand control is fused in here, so header + "expand N
       unchanged" are a single pinned bar (not two stacked bars that scroll apart). */
    .fname{position:sticky;top:0;z-index:4;display:flex;align-items:center;gap:12px;min-height:30px;
      padding:5px 16px;font-size:11px;color:var(--paper-dim);background:var(--paper-gutter);
      border-bottom:1px solid var(--paper-edge);box-shadow:0 1px 0 rgba(0,0,0,.04)}
    .fname .fnm{letter-spacing:.04em;text-transform:uppercase;font-weight:600;flex:0 0 auto}
    .fname .fhx{display:flex;align-items:center;gap:6px;margin-left:auto}
    .fname .leadfold{display:flex;align-items:center;gap:6px}
    .fpair{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
    .fside{padding:8px 16px;white-space:pre-wrap;word-break:break-word;min-height:34px;line-height:1.55}
    .fside.r{border-left:1px solid var(--paper-edge)}
    .fside.del{background:var(--paper-del);color:var(--paper-del-ink)}
    .fside.add{background:var(--paper-add);color:var(--paper-add-ink)}
    .fside.void{background:repeating-linear-gradient(45deg,transparent,transparent 7px,rgba(0,0,0,.025) 7px,rgba(0,0,0,.025) 14px)}
    /* line-aligned split diff for long multi-line strings (git split view) */
    /* row-aligned split diff: each .drow has a left + right cell; folds are expandable */
    .splitgrid{display:flex;flex-direction:column}
    .drow{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr)}
    .dcell{display:grid;grid-template-columns:38px 14px 1fr;align-items:baseline;line-height:1.5;font-size:12px;
      border-bottom:1px solid rgba(0,0,0,.04);min-width:0}
    .dcell.r{border-left:1px solid var(--paper-edge)}
    .dcell .gut{text-align:right;padding:3px 7px 3px 0;color:var(--paper-dim);user-select:none;font-size:10.5px;
      border-right:1px solid var(--paper-edge);background:var(--paper-gutter)}
    .dcell .sign{text-align:center;user-select:none;color:var(--paper-dim)}
    .dcell .tx{padding:3px 10px;white-space:pre-wrap;word-break:break-word}
    .dcell.ctx .tx{color:var(--paper-dim)}
    .dcell.del{background:var(--paper-del)} .dcell.del .tx,.dcell.del .sign{color:var(--paper-del-ink)} .dcell.del .gut{background:var(--paper-del-gut);color:var(--paper-del-gutink)}
    .dcell.add{background:var(--paper-add)} .dcell.add .tx,.dcell.add .sign{color:var(--paper-add-ink)} .dcell.add .gut{background:var(--paper-add-gut);color:var(--paper-add-gutink)}
    .dcell.void{background:repeating-linear-gradient(45deg,transparent,transparent 7px,rgba(0,0,0,.022) 7px,rgba(0,0,0,.022) 14px)}
    .foldrow{grid-template-columns:1fr}
    .foldbar{display:flex;align-items:center;justify-content:center;gap:6px;padding:4px 16px;
      background:var(--paper-gutter);border-top:1px solid var(--paper-edge);border-bottom:1px solid var(--paper-edge)}
    .fx{font-family:var(--mono);font-size:10.5px;color:var(--paper-dim);background:var(--paper);
      border:1px solid var(--paper-edge);border-radius:6px;padding:2px 10px;cursor:pointer;line-height:1.5}
    .fx:hover{color:var(--paper-ink);border-color:var(--paper-dim);background:var(--paper)}
    .nodiff{padding:34px 16px;color:var(--paper-dim);text-align:center;font-family:var(--body);font-size:13px}
    /* impact / system-overview panel (dark, sits above the paper diff) */
    .impact{margin:0 0 18px;background:var(--panel);border:0;border-radius:16px;overflow:hidden;box-shadow:var(--card)}
    .impact .ih{display:flex;align-items:center;gap:10px;padding:13px 18px;border-bottom:1px solid var(--edge)}
    .impact .ih .tt{font-family:var(--disp);font-weight:600;font-size:14px;letter-spacing:-.015em}
    .impact .ih .sp{flex:1}
    .risk{font-family:var(--mono);font-size:10.5px;letter-spacing:.02em;text-transform:lowercase;padding:2px 10px;border-radius:999px}
    .risk.low{color:var(--moss);background:var(--moss-bg)} .risk.medium{color:var(--amber);background:var(--amber-bg)}
    .risk.high,.risk.breaking{color:var(--red);background:var(--red-bg)}
    .impact .ib{padding:16px 18px;display:flex;flex-direction:column;gap:12px}
    .impact .sum{font-size:14px;line-height:1.55;color:var(--ink);letter-spacing:-.01em}
    .impact .row{display:flex;gap:8px;flex-wrap:wrap;align-items:baseline;font-size:12px;color:var(--dim)}
    .impact .row>.k{padding-top:3px}
    .impact .row .k{font-family:var(--mono);font-size:10.5px;letter-spacing:.04em;text-transform:uppercase;color:var(--faint);min-width:96px}
    .cat{font-family:var(--mono);font-size:11px;padding:2px 9px;border-radius:999px;border:0;background:var(--panel2);box-shadow:inset 0 0 0 1px var(--edge);color:var(--ink)}
    .aff{font-family:var(--mono);font-size:11.5px;color:var(--dim)}
    .codehit{line-height:1.6;overflow-wrap:anywhere}
    .imp-more{border-top:1px solid var(--edge);padding-top:10px}
    .imp-more>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--dim)}
    .imp-more>summary::-webkit-details-marker{display:none}
    .imp-more>summary::before{content:"";width:6px;height:6px;border-right:1.5px solid currentColor;border-bottom:1.5px solid currentColor;transform:rotate(-45deg);transition:transform .15s;margin-right:2px}
    .imp-more[open]>summary::before{transform:rotate(45deg)}
    .imp-more>summary:hover{color:var(--ink)}
    .imp-more>summary b{color:var(--ink);font-weight:600}
    .imp-more .ibx{display:flex;flex-direction:column;gap:11px;padding-top:12px}
    .affg{display:flex;flex-direction:column;gap:6px;min-width:0;flex:1}
    .affg details>summary{list-style:none;cursor:pointer;display:inline-flex;align-items:center;gap:6px}
    .affg details>summary::-webkit-details-marker{display:none}
    .affg details>summary .n{font-family:var(--mono);font-size:10.5px;color:var(--faint)}
    .affg details[open]>summary .cat{background:var(--ink);color:var(--bg);box-shadow:none}
    .affg .ids{display:flex;flex-wrap:wrap;gap:4px 10px;padding:6px 0 2px 4px}
    .affchips{display:flex;flex-wrap:wrap;gap:6px}
    .impact .note{font-size:12px;color:var(--faint);line-height:1.5;border-top:1px solid var(--edge);padding-top:11px}
    .impact .llm{border-top:1px solid var(--edge);padding-top:11px}
    .impact .llm .who{font-family:var(--mono);font-size:10.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--faint);margin-bottom:6px}
    .impact .llm .body{font-size:12.5px;line-height:1.6;color:var(--ink)}
    .impact .llm .lk{font-size:12px;line-height:1.5;color:var(--dim);margin-top:7px}
    .impact .llm .lkk{display:block;font-family:var(--mono);font-size:10px;letter-spacing:.04em;text-transform:uppercase;
      color:var(--faint);margin-bottom:3px}
    .impact .llm .llmul{margin:3px 0 0;padding-left:18px;display:flex;flex-direction:column;gap:3px}
    .impact .llm .llmul li{font-size:12px;line-height:1.45;color:var(--dim)}
    /* inline markdown the LLM emits: bold/italic inherit; code gets a subtle chip */
    .impact .llm strong{color:var(--ink);font-weight:600}
    .impact .llm code{font-family:var(--mono);font-size:.92em;background:var(--chip,rgba(127,127,127,.14));
      padding:1px 5px;border-radius:4px}
    .impact .off{font-size:12px;color:var(--faint)}
    .doconly .paper-h{grid-template-columns:1fr}
    .docbody{padding:14px 16px;white-space:pre-wrap;word-break:break-word;line-height:1.6;max-height:none}

    .spin{padding:30px;color:var(--faint);font-size:13px;text-align:center}
    .spinner{display:inline-block;width:11px;height:11px;margin-right:6px;vertical-align:-1px;
      border:2px solid var(--edge2);border-top-color:var(--accent);border-radius:50%;animation:spin .7s linear infinite}
    @keyframes spin{to{transform:rotate(360deg)}}
    .toast{position:fixed;bottom:20px;left:50%;transform:translateX(-50%) translateY(10px) scale(.98);background:var(--panel);
      border:0;border-radius:12px;padding:10px 14px 10px 12px;font-size:13px;z-index:60;max-width:min(520px,calc(100vw - 32px));
      box-shadow:var(--card),var(--shadow);opacity:0;transition:opacity .18s ease,transform .22s cubic-bezier(.2,.8,.2,1);pointer-events:none;display:flex;align-items:center;gap:9px}
    .toast.show{opacity:1;transform:translateX(-50%) translateY(0) scale(1)}
    .toast .ok,.toast .bad{display:grid;place-items:center;width:20px;height:20px;border-radius:50%;flex:0 0 auto}
    .toast .ok{color:var(--moss);background:var(--moss-bg)} .toast .bad{color:var(--red);background:var(--red-bg)}
    .toast .i{width:12px;height:12px;stroke-width:2.4}

    /* ---- Plotter drawings: blueprint line work after Plotter's visual grammar
       (github.com/pasqualevitiello/plotter, MIT). Primary outlines, quieter secondary
       lines, dashed absent/proposed outlines, one hatched region, mono callouts. Drawn
       here by hand for cfgit's own ideas; currentColor so both themes work. ---- */
    .plot{display:block;color:var(--ink);overflow:visible}
    .plot .p{fill:none;stroke:currentColor;stroke-width:1.25;stroke-linejoin:round;stroke-linecap:round}
    .plot .s{fill:none;stroke:currentColor;stroke-width:1;stroke-linecap:round;opacity:.42}
    .plot .g{fill:none;stroke:currentColor;stroke-width:.75;opacity:.32;stroke-dasharray:2 3}
    .plot .d{fill:none;stroke:currentColor;stroke-width:1;stroke-dasharray:4 3;opacity:.62}
    .plot .h{fill:url(#plot-hatch);stroke:none}
    .plot .hl{fill:var(--accent);opacity:.13;stroke:none}
    .plot .ar{fill:none;stroke:var(--accent);stroke-width:1.1;stroke-dasharray:3 3;stroke-linecap:round}
    .plot .ah{fill:none;stroke:var(--accent);stroke-width:1.1;stroke-linecap:round;stroke-linejoin:round}
    .plot text{font-family:var(--mono);font-size:8.5px;fill:currentColor;opacity:.62;letter-spacing:.01em}
    .plot text.acc{fill:var(--accent);opacity:1}
    .plot.draw .p{stroke-dasharray:1;stroke-dashoffset:1;animation:plotdraw .9s cubic-bezier(.6,0,.2,1) forwards}
    .plot.draw .s,.plot.draw .d,.plot.draw .g,.plot.draw text,.plot.draw .h,.plot.draw .hl,.plot.draw .ar,.plot.draw .ah{animation:plotfade .5s ease .55s both}
    @keyframes plotdraw{to{stroke-dashoffset:0}}
    @keyframes plotfade{from{opacity:0}}
    /* the drift drawing: one row slid out of the record (live), sliding back on hover (adopt) */
    .plot .slid{transition:transform .5s cubic-bezier(.65,0,.35,1)}
    .ib-hero:hover .plot .slid,.ib-hero:focus-within .plot .slid{transform:translateX(-58px)}

    /* empty state: drawing, title, one line, one action (after coss ui's Empty) */
    .empty-st{display:flex;flex-direction:column;align-items:center;text-align:center;gap:6px;padding:40px 22px 44px;color:var(--dim)}
    .empty-st .plot{width:220px;height:auto;margin-bottom:10px}
    .empty-st h4{margin:0;font-family:var(--disp);font-size:16px;font-weight:600;letter-spacing:-.02em;color:var(--ink)}
    .empty-st p{margin:0;max-width:44ch;font-size:13px;line-height:1.55}
    .empty-st .acts{margin-top:12px;display:flex;gap:8px;flex-wrap:wrap;justify-content:center}

    /* view entrance: only on navigation, never on auto-refresh */
    .rise{animation:rise .24s cubic-bezier(.2,.8,.2,1) both}
    .rise-k>*{animation:rise .26s cubic-bezier(.2,.8,.2,1) both}
    .rise-k>*:nth-child(2){animation-delay:.04s} .rise-k>*:nth-child(3){animation-delay:.08s} .rise-k>*:nth-child(4){animation-delay:.12s}
    .rise-k>*:nth-child(5){animation-delay:.16s} .rise-k>*:nth-child(6){animation-delay:.2s} .rise-k>*:nth-child(n+7){animation-delay:.24s}
    @keyframes rise{from{opacity:0;transform:translateY(8px)}}
    .tip{position:relative}
    .tip[data-tip]:hover::after,.tip[data-tip]:focus-visible::after{content:attr(data-tip);position:absolute;bottom:calc(100% + 7px);left:50%;transform:translateX(-50%);z-index:90;
      padding:5px 8px;border-radius:7px;background:var(--ink);color:var(--bg);font:500 11.5px/1.3 var(--body);white-space:nowrap;pointer-events:none;animation:plotfade .12s ease both}

    /* self-teaching remedy card: shown when an action result carries `next` */
    .remedy{position:fixed;bottom:20px;right:20px;width:min(440px,calc(100vw - 40px));background:var(--panel);
      border:0;border-radius:14px;padding:14px 16px 12px;font-size:12.5px;z-index:61;
      box-shadow:var(--card),var(--shadow);opacity:0;transform:translateY(10px);transition:opacity .18s ease,transform .22s cubic-bezier(.2,.8,.2,1);pointer-events:none}
    .remedy::before{content:"";position:absolute;left:0;top:14px;bottom:14px;width:2px;border-radius:2px;background:var(--amber)}
    .remedy.show{opacity:1;transform:translateY(0);pointer-events:auto}
    .remedy .rh{display:flex;align-items:center;gap:7px;margin-bottom:6px;font-family:var(--mono);font-size:10.5px;letter-spacing:.04em;text-transform:uppercase;color:var(--amber)}
    .remedy .rw{color:var(--ink);margin-bottom:4px;font-weight:500}
    .remedy .rr{color:var(--dim);margin-bottom:8px;line-height:1.5}
    .remedy .rd{color:var(--faint);margin-top:6px;font-size:11.5px}
    .remedy .rc{display:flex;align-items:center;gap:6px;background:var(--bg);box-shadow:inset 0 0 0 1px var(--edge);
      border-radius:8px;padding:5px 6px 5px 10px;margin:4px 0;font-family:var(--mono);font-size:11.5px}
    .remedy .rc code{flex:1;color:var(--ink);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
    .remedy .rc .cp{display:grid;place-items:center;width:24px;height:24px;border-radius:6px;cursor:pointer;color:var(--dim);flex:0 0 auto;border:none;background:none}
    .remedy .rc .cp:hover{color:var(--ink);background:var(--panel2)}
    .remedy .rc .cp .i{width:13px;height:13px}
    .remedy .rx{position:absolute;top:8px;right:8px;display:grid;place-items:center;width:26px;height:26px;border-radius:7px;cursor:pointer;color:var(--faint);border:none;background:none}
    .remedy .rx:hover{color:var(--ink);background:var(--panel2)}
    .remedy .rx .i{width:14px;height:14px}

    .mbg{position:fixed;inset:0;background:var(--scrim);backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);display:none;
      align-items:center;justify-content:center;z-index:50}
    .mbg.show{display:flex;animation:plotfade .16s ease both}
    .modal{background:var(--panel);border:0;border-radius:18px;width:min(560px,92vw);
      box-shadow:var(--card),var(--shadow);overflow:visible}
    .mbg.show .modal{animation:pop .2s cubic-bezier(.2,.8,.2,1) both}
    @keyframes pop{from{opacity:0;transform:translateY(6px) scale(.98)}}
    .modal.wide{width:min(760px,94vw)}
    .modal h3{display:flex;align-items:center;gap:10px;margin:0;padding:16px 16px 14px 20px;font-family:var(--disp);font-weight:600;font-size:16.5px;letter-spacing:-.02em;border-bottom:1px solid var(--edge)}
    .modal h3 .mi{display:grid;place-items:center;width:28px;height:28px;border-radius:9px;background:var(--panel2);box-shadow:inset 0 0 0 1px var(--edge);color:var(--ink);flex:0 0 auto}
    .modal h3 .mi.danger{color:var(--red);background:var(--red-bg);box-shadow:none}
    .modal h3 .mi.acc{color:var(--accent);background:var(--accent-soft);box-shadow:none}
    .modal h3 .mt{flex:1;min-width:0;overflow-wrap:anywhere}
    .modal .mx{margin-left:auto}
    .modal .f .sp{flex:1}
    .modal .f .hint{font-size:11.5px;color:var(--faint);display:flex;align-items:center;gap:5px;margin-right:auto}
    .mimpact{display:flex;flex-direction:column;gap:6px;padding:11px 13px;border-radius:12px;background:var(--bg);box-shadow:inset 0 0 0 1px var(--edge);font-size:12.5px;color:var(--dim);line-height:1.5}
    .mimpact .mh{display:flex;align-items:center;gap:8px;font-family:var(--mono);font-size:10.5px;letter-spacing:.04em;text-transform:uppercase;color:var(--faint)}
    .mimpact .mh .risk{margin-left:auto}
    .mimpact .sum{color:var(--ink)}
    .mlist{display:flex;flex-direction:column;gap:4px;max-height:180px;overflow:auto;font-family:var(--mono);font-size:12px}
    .mlist span{display:flex;align-items:center;gap:7px;color:var(--ink)}
    .mlist span em{font-style:normal;color:var(--faint);margin-left:auto}
    .mfield{display:flex;flex-direction:column;gap:6px}
    .mfield .hintline{font-size:11.5px;color:var(--faint)}
    .mfield .err{font-size:11.5px;color:var(--red)}
    .modal .b{padding:16px 20px;display:flex;flex-direction:column;gap:12px}
    .modal .desc{color:var(--dim);font-size:13px;line-height:1.55}
    .modal .desc b{color:var(--ink);font-family:var(--mono);font-size:12.5px}
    .modal label{font-size:11px;letter-spacing:.04em;text-transform:uppercase;color:var(--faint);font-weight:600}
    .modal input{width:100%;background:var(--bg);border:1px solid var(--edge2);border-radius:10px;padding:9px 12px;font-family:var(--mono);font-size:12.5px}
    .modal textarea{width:100%;min-height:320px;resize:vertical;background:var(--bg);border:1px solid var(--edge2);border-radius:10px;padding:9px 11px;font-family:var(--mono);font-size:12px;color:var(--ink)}
    .modal input:focus,.modal textarea:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
    .modal .f{display:flex;justify-content:flex-end;gap:9px;padding:14px 20px 16px;border-top:1px solid var(--edge)}

    /* ---- PR compare workspace ---- */
    .prwork{padding:12px;display:flex;flex-direction:column;gap:12px;min-width:0;overflow:visible}
    .prbox{position:relative;z-index:1;background:var(--panel);border:0;border-radius:16px;overflow:visible;box-shadow:var(--card)}
    .prbox .hd{display:flex;align-items:center;gap:10px;padding:13px 16px;border-bottom:1px solid var(--edge);background:transparent}
    .prbox .ttl{font-family:var(--disp);font-size:14px;font-weight:600;letter-spacing:-.015em;color:var(--ink)}
    .prbox .sp{flex:1}
    .prbox .ct{font-family:var(--mono);font-size:11px;color:var(--faint)}
    .prbox .subtle{font-size:12px;color:var(--faint);line-height:1.5}
    .prbox .bd{padding:16px;display:flex;flex-direction:column;gap:12px}
    .prbox.primary{z-index:2;box-shadow:var(--card)}
    .compare-hero{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;padding:2px 2px 0}
    .compare-hero .title{font-family:var(--disp);font-size:22px;line-height:1.15;font-weight:600;letter-spacing:-.03em;color:var(--ink)}
    .compare-hero .meta{margin-top:4px;font-family:var(--mono);font-size:11.5px;color:var(--faint)}
    .compare-hero .op{margin-top:1px}
    .compare-row{display:grid;grid-template-columns:minmax(0,1fr) 22px minmax(0,1fr);align-items:end;gap:9px}
    .compare-row .arr{font-family:var(--mono);color:var(--faint);text-align:center;padding-bottom:8px}
    .prpick{width:100%;max-width:none}
    .prselect{display:flex;flex-direction:column;gap:5px;min-width:0}
    .prselect .selectbox{width:100%;max-width:none}
    .prselect .cap,.prmsg label{font-family:var(--mono);font-size:10px;letter-spacing:.07em;text-transform:uppercase;color:var(--faint)}
    .branch-pill{display:flex;align-items:center;gap:8px;min-height:32px;border:1px solid var(--edge2);border-radius:999px;
      background:var(--bg);padding:6px 10px;font-family:var(--mono);font-size:12.5px;color:var(--select-ink);font-weight:600;min-width:0}
    .branch-pill:before{content:"";width:7px;height:7px;border-radius:2px;background:var(--moss);box-shadow:0 0 0 3px var(--moss-bg);flex:0 0 auto}
    .pr-status{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
    .pr-stat{border:1px solid var(--edge);border-radius:10px;background:var(--bg);padding:9px 10px;min-width:0}
    .pr-stat .num{display:block;font-family:var(--disp);font-size:20px;letter-spacing:-.02em;line-height:1.1;color:var(--ink);font-weight:600}
    .pr-stat .cap{display:block;margin-top:2px;font-family:var(--mono);font-size:10px;letter-spacing:.06em;text-transform:uppercase;color:var(--faint)}
    .mergebar{display:flex;align-items:center;gap:9px;min-width:0;border:1px solid var(--edge);border-radius:10px;background:var(--bg);
      padding:9px 10px;font-size:12.5px;color:var(--dim);line-height:1.35}
    .mergebar.ok{border-color:var(--moss);background:var(--moss-bg)}
    .mergebar.warn{border-color:var(--amber);background:var(--amber-bg)}
    .mergebar .check{font-family:var(--mono);font-weight:700;color:var(--moss);flex:0 0 auto}
    .mergebar.warn .check{color:var(--amber)}
    .mergebar b{color:var(--ink);font-weight:600}
    .mergebar span:last-child{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .pr-intent{border:1px solid var(--edge);border-radius:10px;background:var(--bg);padding:11px;display:flex;flex-direction:column;gap:10px}
    .pr-intent.open{border-color:var(--moss);background:var(--moss-bg)}
    .pr-intent .topline{display:flex;align-items:center;gap:8px;min-width:0;font-size:12px;color:var(--dim)}
    .pr-intent .topline b{font-family:var(--mono);font-size:12px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .pr-intent .message{font-size:12.5px;color:var(--ink);line-height:1.45}
    .prmeta{display:flex;align-items:center;gap:7px;flex-wrap:wrap;font-size:12px;color:var(--dim)}
    .prmeta b{color:var(--ink);font-weight:600}
    .prmsg{display:flex;flex-direction:column;gap:6px}
    .prmsg input{width:100%;background:var(--bg);border:1px solid var(--edge2);border-radius:10px;padding:8px 10px;font-family:var(--mono);font-size:12px;color:var(--ink)}
    .prmsg input:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
    .praction{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
    .prlist{display:flex;flex-direction:column;gap:8px}
    .prcard,.prrec{border:1px solid var(--edge);border-radius:10px;background:var(--bg);padding:10px 11px}
    .prcard{display:flex;flex-direction:column;gap:7px}
    .prcard.on{border-color:var(--moss);background:var(--moss-bg)}
    .prid{display:flex;align-items:center;gap:8px;min-width:0;font-family:var(--mono);font-size:12px;color:var(--ink)}
    .prid b{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .prrec{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;align-items:center;cursor:pointer}
    .prrec:hover{border-color:var(--hover);background:var(--panel)}
    .prrec.sel{border-color:var(--accent);background:var(--panel2);box-shadow:inset 2px 0 0 var(--accent)}
    .prrec .name{font-family:var(--mono);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .prrec .lines{font-family:var(--mono);font-size:10.5px;color:var(--faint)}
    .prrec .delta{font-family:var(--mono);font-size:10.5px;color:var(--moss);background:var(--moss-bg);border-radius:999px;padding:2px 7px}
    .pr-empty{padding:26px 16px;text-align:center;color:var(--faint);line-height:1.6}
    .branchcard{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;align-items:center;border:1px solid var(--edge);
      border-radius:10px;background:var(--bg);padding:11px;cursor:pointer}
    .branchcard:hover{border-color:var(--hover);background:var(--panel)}
    .branchcard.on{border-color:var(--accent);background:var(--panel2);box-shadow:inset 2px 0 0 var(--accent)}
    .branchcard.default.on{border-color:var(--moss);box-shadow:inset 2px 0 0 var(--moss)}
    .branch-main{display:flex;align-items:center;gap:8px;min-width:0}
    .branch-dot{width:8px;height:8px;border-radius:2px;background:var(--moss);box-shadow:0 0 0 3px var(--moss-bg);flex:0 0 auto}
    .branchcard.draft .branch-dot{background:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
    .branch-name{font-family:var(--mono);font-size:12.5px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .branch-sub{display:flex;gap:7px;align-items:center;flex-wrap:wrap;margin-top:5px;font-family:var(--mono);font-size:10.5px;color:var(--faint)}
    .branch-actions{display:flex;gap:7px;align-items:center;justify-content:flex-end;flex-wrap:wrap}
    .branch-compare{display:flex;gap:9px;align-items:end;flex-wrap:wrap;min-width:0}
    .branch-compare .prselect{flex:1 1 260px;min-width:220px}
    .branch-compare .arr{flex:0 0 22px;font-family:var(--mono);color:var(--faint);text-align:center;padding-bottom:8px}
    .branch-compare .btn{flex:0 0 auto}
    .branch-table{display:flex;flex-direction:column;border:1px solid var(--edge);border-radius:12px;overflow:hidden;background:var(--panel)}
    .branchrow{display:grid;grid-template-columns:minmax(220px,1.2fr) minmax(170px,.9fr) minmax(120px,.6fr) auto;gap:12px;align-items:center;
      padding:11px 12px;border-bottom:1px solid var(--edge)}
    .branchrow:last-child{border-bottom:0}
    .branchrow:hover{background:var(--panel2)}
    .branchrow .muted{font-size:12px;color:var(--faint);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .branchrow .prcell{font-family:var(--mono);font-size:11px;color:var(--dim)}
    .modal .selectbox,.modal .selectbox .envpick{width:100%}
    /* ---- branches ---- */
    .brwork{max-width:1080px;margin:0 auto;padding:22px 26px 60px;display:flex;flex-direction:column;gap:16px}
    .br-lede{margin:0;max-width:74ch;font-size:13.5px;line-height:1.55;color:var(--dim)}
    .br-lede b{color:var(--ink);font-weight:600}
    .brtable{display:flex;flex-direction:column;border-radius:16px;background:var(--panel);box-shadow:var(--card);overflow:hidden}
    .brrow{display:grid;grid-template-columns:28px minmax(0,1.5fr) minmax(0,.8fr) minmax(0,.8fr) 150px;align-items:center;gap:14px;padding:12px 14px 12px 16px;border-bottom:1px solid var(--edge);cursor:pointer;position:relative;transition:background-color .12s}
    .brrow:last-child{border-bottom:0}
    .brrow:hover{background:var(--panel2)}
    .brrow:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
    .brrow.cur::before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;background:var(--accent)}
    .brrow.cur .pri-ic{color:var(--accent);background:var(--accent-soft);box-shadow:none}
    .br-id{min-width:0}
    .br-n{display:flex;align-items:center;gap:8px;min-width:0}
    .br-n b{font-family:var(--mono);font-size:13px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .br-sub{margin-top:3px;font-family:var(--mono);font-size:10.5px;color:var(--faint);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .tag.work{color:var(--accent);background:var(--accent-soft)}
    .brs{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;color:var(--ink)}
    .brs .i{width:13px;height:13px;color:var(--dim)}
    .brs.dim{color:var(--faint)} .brs.chg{color:var(--moss)} .brs.live{color:var(--dim)}
    .br-a{display:flex;align-items:center;gap:4px;justify-content:flex-end}
    .cmdset .ghost:disabled{display:none}
    /* ---- pull requests: list + detail ---- */
    .prlist2{display:flex;flex-direction:column;gap:18px;padding:14px 12px 24px}
    .prsec{display:flex;flex-direction:column;gap:4px}
    .prsec-h{display:flex;align-items:center;gap:8px;padding:0 8px 4px;font-size:11.5px;font-weight:500;color:var(--faint)}
    .prsec-h span{font-family:var(--mono);font-size:10.5px}
    .pri{display:grid;grid-template-columns:28px minmax(0,1fr) auto;align-items:center;gap:10px;width:100%;padding:10px 10px;border:0;border-radius:12px;background:transparent;color:inherit;text-align:left;cursor:pointer;position:relative;transition:background-color .12s}
    .pri:hover{background:var(--panel2)}
    .pri.sel{background:var(--panel);box-shadow:var(--card)}
    .pri-ic{display:grid;place-items:center;width:28px;height:28px;border-radius:9px;background:var(--panel2);box-shadow:inset 0 0 0 1px var(--edge);color:var(--dim)}
    .pri.sel .pri-ic{color:var(--accent);background:var(--accent-soft);box-shadow:none}
    .pri-t{display:flex;flex-direction:column;gap:2px;min-width:0}
    .pri-t b{font-size:13px;font-weight:600;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .pri-t>span{display:flex;align-items:center;gap:4px;font-family:var(--mono);font-size:10.5px;color:var(--faint);overflow:hidden;white-space:nowrap}
    .pri-t .i{width:11px;height:11px}
    .pri-n{font-family:var(--mono);font-size:10.5px;color:var(--moss);white-space:nowrap}
    .pri-n.zero{color:var(--faint)}
    .tag.open{color:var(--moss);background:var(--moss-bg)}
    .dhead .t .i{width:11px;height:11px;vertical-align:-1px}
    .prnote{display:flex;align-items:flex-start;gap:10px;margin:0 0 14px;padding:12px 14px;border-radius:14px;background:var(--panel);box-shadow:var(--card);font-size:12.5px;color:var(--dim);line-height:1.5}
    .prnote>.i{margin-top:2px}
    .prnote.ok>.i{color:var(--moss)} .prnote.warn>.i{color:var(--amber)}
    .prnote b{display:block;color:var(--ink);font-weight:600}
    .propen{display:flex;flex-direction:column;gap:12px;margin:0 0 14px;padding:16px;border-radius:14px;background:var(--panel);box-shadow:var(--card)}
    .propen-t b{display:block;font-family:var(--disp);font-size:15px;font-weight:600;letter-spacing:-.015em}
    .propen-t span{font-size:12.5px;color:var(--dim)}
    .propen-f{display:flex;gap:8px}
    .propen-f input{flex:1;min-width:0;height:32px;background:var(--bg);border:1px solid var(--edge2);border-radius:10px;padding:0 12px;font-family:var(--mono);font-size:12.5px}
    .propen-f input:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-soft)}
    .prfiles{display:flex;flex-direction:column;margin:0 0 14px;border-radius:14px;background:var(--panel);box-shadow:var(--card);overflow:hidden}
    .prfiles-h{display:flex;align-items:center;gap:8px;padding:10px 14px;border-bottom:1px solid var(--edge);font-size:12px;font-weight:600}
    .prfiles-h span{font-family:var(--mono);font-size:10.5px;color:var(--faint);font-weight:400}
    .prf{display:flex;align-items:center;gap:10px;width:100%;padding:9px 14px;border:0;border-bottom:1px solid var(--edge);background:transparent;color:var(--dim);text-align:left;cursor:pointer;position:relative}
    .prf:last-child{border-bottom:0}
    .prf:hover{background:var(--panel2)}
    .prf.sel{background:var(--panel2);color:var(--ink)}
    .prf.sel::before{content:"";position:absolute;left:0;top:0;bottom:0;width:2px;background:var(--accent)}
    .prf .nm{flex:1;min-width:0;font-family:var(--mono);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--ink)}
    .prf .nm .c{color:var(--faint)}
    .prf .nm .c::after{content:":"}
    .prf .delta{font-family:var(--mono);font-size:10.5px;color:var(--moss);background:var(--moss-bg);border-radius:999px;padding:1px 8px}
    .app.pr-mode .cmd-pr{display:none}

    /* ---- inbox ---- */
    .inbox{max-width:1120px;margin:0 auto;padding:26px 26px 60px;display:flex;flex-direction:column;gap:18px}
    .ib-hero{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:24px;padding:22px 26px;border-radius:18px;background:var(--panel);box-shadow:var(--card)}
    .ib-hero .eyebrow{color:var(--amber);margin-bottom:6px}
    .ib-hero h2{margin:0;font-family:var(--disp);font-size:22px;font-weight:600;letter-spacing:-.03em;color:var(--ink);line-height:1.15}
    .ib-hero p{margin:7px 0 0;max-width:58ch;font-size:13.5px;line-height:1.55;color:var(--dim)}
    .ib-acts{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:16px}
    .ib-k{display:inline-flex;align-items:center;gap:4px;font-size:11.5px;color:var(--faint)}
    .ib-k .kbd:last-of-type{margin-right:4px}
    .ib-art .plot{width:260px;height:auto}
    .ib-clear{border-radius:18px;background:var(--panel);box-shadow:var(--card)}
    .dcards{display:grid;grid-template-columns:repeat(auto-fill,minmax(420px,1fr));gap:14px}
    .dcard{display:flex;flex-direction:column;min-width:0;background:var(--panel);border-radius:16px;box-shadow:var(--card);overflow:hidden;cursor:pointer;transition:transform .16s ease,box-shadow .16s ease}
    .dcard:hover{transform:translateY(-2px)}
    .dcard:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
    .dc-h{display:flex;align-items:center;gap:10px;padding:13px 16px;border-bottom:1px solid var(--edge);min-width:0}
    .dc-id{display:flex;flex-direction:column;gap:1px;min-width:0;flex:1}
    .dc-id .c{font-family:var(--mono);font-size:10.5px;color:var(--faint)}
    .dc-id b{font-family:var(--mono);font-size:13.5px;font-weight:600;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .dc-h .st{width:8px;height:8px;border-radius:50%;flex:0 0 auto}
    .dc-ref{display:inline-flex;align-items:center;gap:3px;flex:0 0 auto;font-family:var(--mono);font-size:11px;color:var(--faint)}
    .dc-ref .i{width:11px;height:11px}
    .dc-rows{display:flex;flex-direction:column;font-family:var(--mono);font-size:12px;min-height:84px}
    .dc-row{display:grid;grid-template-columns:minmax(120px,34%) minmax(0,1fr);border-bottom:1px solid var(--edge)}
    .dc-row:last-child{border-bottom:0}
    .dc-f{padding:8px 12px 8px 16px;color:var(--dim);overflow-wrap:break-word;align-self:center;line-height:1.35}
    .dc-v{display:flex;flex-direction:column;min-width:0}
    .dc-v span{display:flex;gap:8px;padding:4px 14px 4px 12px;line-height:1.45;min-width:0}
    .dc-v i{font-style:normal;opacity:.6;flex:0 0 auto}
    .dc-v em{font-style:normal;min-width:0;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
    .dc-v .a{background:var(--paper-del);color:var(--paper-del-ink)}
    .dc-v .b{background:var(--paper-add);color:var(--paper-add-ink)}
    .dc-v .none{font-style:italic;opacity:.75}
    .dc-more{padding:7px 16px;font-size:11.5px;color:var(--faint);font-family:var(--mono)}
    .dc-f2{display:flex;align-items:center;gap:6px;padding:10px 10px 10px 16px;border-top:1px solid var(--edge);margin-top:auto}
    .dc-f2 .m{flex:1;min-width:0;font-family:var(--mono);font-size:11px;color:var(--faint);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .skel{height:12px;margin:10px 16px;border-radius:6px;background:linear-gradient(90deg,var(--panel2),var(--raise),var(--panel2));background-size:200% 100%;animation:sk 1.2s linear infinite}
    @keyframes sk{to{background-position:-200% 0}}
    .ib-sec{display:flex;align-items:baseline;gap:10px;margin-top:14px}
    .ib-sec h3{margin:0;font-family:var(--disp);font-size:16px;font-weight:600;letter-spacing:-.02em}
    .ib-sec .ct{font-family:var(--mono);font-size:11px;color:var(--faint)}
    .feed{display:flex;flex-direction:column;background:var(--panel);border-radius:16px;box-shadow:var(--card);overflow:hidden}
    .fd{display:grid;grid-template-columns:86px minmax(150px,1fr) minmax(0,1.6fr) auto;align-items:center;gap:14px;width:100%;padding:11px 16px;border:0;border-bottom:1px solid var(--edge);background:transparent;color:inherit;text-align:left;cursor:pointer}
    .fd:last-child{border-bottom:0}
    .fd:hover{background:var(--panel2)}
    .fd .op{justify-self:start;display:inline-flex;align-items:center;gap:4px}
    .op .i{width:11px;height:11px;stroke-width:2}
    .fd-id{display:flex;flex-direction:column;min-width:0}
    .fd-id b{font-family:var(--mono);font-size:12.5px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .fd-id span{font-family:var(--mono);font-size:10.5px;color:var(--faint)}
    .fd-msg{font-size:13px;color:var(--dim);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
    .fd-meta{font-family:var(--mono);font-size:10.5px;color:var(--faint);white-space:nowrap;text-align:right}

    @media (max-width:1180px){
      .cols{grid-template-columns:minmax(230px,260px) minmax(0,1fr) minmax(220px,250px)}
      .dcards{grid-template-columns:1fr}
    }
    @media (max-width:900px){
      .app{grid-template-columns:minmax(0,1fr);grid-template-rows:auto minmax(0,1fr);height:auto;min-height:100vh;overflow-x:hidden}
      .side{flex-direction:row;flex-wrap:wrap;align-items:center;gap:10px 14px;padding:12px 14px;border-right:0;border-bottom:1px solid var(--edge);overflow:visible}
      .side-brand{flex-direction:row;align-items:center;gap:10px;padding:0;flex:1 1 auto;min-width:0}
      .side .scopebar{flex-direction:row;flex:1 1 100%;gap:8px}
      .side .pick{flex:1 1 0;min-width:0}
      .nav{flex-direction:row;flex:1 1 100%;overflow-x:auto;scrollbar-width:none;gap:4px}
      .nav::-webkit-scrollbar{display:none}
      .nav-i{flex:0 0 auto;height:34px}
      .side-foot{margin:0;flex-direction:row;align-items:center;padding:0;border:0;flex:0 0 auto}
      .side .who{display:none}
      .main{min-height:0}
      .bar{flex-direction:column;align-items:stretch;padding:16px 14px 12px}
      .bar .cmdset{justify-content:flex-start}
      .cols,.app.pr-mode .cols,.app.branches-mode .cols,.app.activity-mode .cols{grid-template-columns:minmax(0,1fr);grid-template-areas:none;grid-template-rows:none;display:flex;flex-direction:column}
      .pane{border:0;border-bottom:1px solid var(--edge);min-height:0}
      .records-pane{max-height:44vh}
      .app.pr-mode .history-pane{order:-1;max-height:46vh}
      .app.pr-mode .history-pane .scroll{max-height:46vh}
      .records-pane .scroll{max-height:30vh}
      .history-pane .scroll{max-height:none}
      .paperwrap{padding:12px;overflow:visible}
      .dhead{flex-wrap:wrap;padding:12px 14px}
      .paper{font-size:12px}
      .impact .row .k{min-width:72px}
      .inbox{padding:16px 14px 40px}
      .ib-hero{grid-template-columns:minmax(0,1fr);padding:18px}
      .ib-art{display:none}
      .dcards{grid-template-columns:minmax(0,1fr)}
      .dc-f2{flex-wrap:wrap}
      .fd{grid-template-columns:64px minmax(0,1fr);gap:4px 10px}
      .fd-msg,.fd-meta{grid-column:2;text-align:left}
    }
    @media (max-width:560px){
      body{font-size:13px}
      .selectbox{width:100%}
      .envpick{width:100%}
      .compare-row{grid-template-columns:1fr;gap:8px}
      .compare-row .arr{display:none}
      .branch-compare{grid-template-columns:1fr}
      .branch-compare .arr{display:none}
      .branchrow{grid-template-columns:1fr;align-items:start}
      .brrow{grid-template-columns:28px minmax(0,1fr);row-gap:6px}
      .brrow .br-c,.brrow .br-a{grid-column:2;justify-content:flex-start}
      .brwork{padding:16px 14px 40px}
      .pr-status{grid-template-columns:1fr}
      .filterbar{overflow:auto;flex-wrap:nowrap;padding-bottom:8px}
      .fchip{flex:0 0 auto}
      .node{padding-right:10px}
      .node .sub{font-size:10px;gap:6px}
      .paper-h,.fpair,.drow{grid-template-columns:1fr}
      .paper-h .r,.fside.r,.dcell.r{border-left:0;border-top:1px solid var(--paper-edge)}
      .paper-h>div{padding:8px 12px}
      .fside{padding:8px 12px}
      .dcell{grid-template-columns:30px 14px 1fr}
      .impact .ib{padding:12px}
      .modal textarea{min-height:220px}
    }
    @media (prefers-reduced-motion:reduce){ *{animation:none!important;transition:none!important} }
  </style>
</head>
<body>
  <!-- Lucide icons (ISC) as one sprite, plus the Plotter hatch field. Sized 0 rather than
       display:none so the hatch pattern still paints where it is used. -->
  <svg width="0" height="0" style="position:absolute;color:var(--ink)" aria-hidden="true">
    <defs><pattern id="plot-hatch" width="4.5" height="4.5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="4.5" stroke="currentColor" stroke-width=".8" opacity=".38"/></pattern></defs>
    <symbol id="i-inbox" viewBox="0 0 24 24"><path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></symbol>
    <symbol id="i-database" viewBox="0 0 24 24"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5V19A9 3 0 0 0 21 19V5"/><path d="M3 12A9 3 0 0 0 21 12"/></symbol>
    <symbol id="i-branch" viewBox="0 0 24 24"><line x1="6" x2="6" y1="3" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></symbol>
    <symbol id="i-pr" viewBox="0 0 24 24"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><line x1="6" x2="6" y1="9" y2="21"/></symbol>
    <symbol id="i-merge" viewBox="0 0 24 24"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M6 21V9a9 9 0 0 0 9 9"/></symbol>
    <symbol id="i-restore" viewBox="0 0 24 24"><path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/></symbol>
    <symbol id="i-scan" viewBox="0 0 24 24"><path d="M3 7V5a2 2 0 0 1 2-2h2"/><path d="M17 3h2a2 2 0 0 1 2 2v2"/><path d="M21 17v2a2 2 0 0 1-2 2h-2"/><path d="M7 21H5a2 2 0 0 1-2-2v-2"/><circle cx="12" cy="12" r="3"/><path d="m16 16-1.9-1.9"/></symbol>
    <symbol id="i-shield-x" viewBox="0 0 24 24"><path d="M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z"/><path d="m14.5 9.5-5 5"/><path d="m9.5 9.5 5 5"/></symbol>
    <symbol id="i-check" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></symbol>
    <symbol id="i-x" viewBox="0 0 24 24"><path d="M18 6 6 18"/><path d="m6 6 12 12"/></symbol>
    <symbol id="i-copy" viewBox="0 0 24 24"><rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/></symbol>
    <symbol id="i-up" viewBox="0 0 24 24"><path d="m18 15-6-6-6 6"/></symbol>
    <symbol id="i-down" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></symbol>
    <symbol id="i-left" viewBox="0 0 24 24"><path d="m15 18-6-6 6-6"/></symbol>
    <symbol id="i-right" viewBox="0 0 24 24"><path d="m9 18 6-6-6-6"/></symbol>
    <symbol id="i-search" viewBox="0 0 24 24"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></symbol>
    <symbol id="i-refresh" viewBox="0 0 24 24"><path d="M3 12a9 9 0 0 1 9-9 9.75 9.75 0 0 1 6.74 2.74L21 8"/><path d="M21 3v5h-5"/><path d="M21 12a9 9 0 0 1-9 9 9.75 9.75 0 0 1-6.74-2.74L3 16"/><path d="M8 16H3v5"/></symbol>
    <symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2"/><path d="M12 20v2"/><path d="m4.93 4.93 1.41 1.41"/><path d="m17.66 17.66 1.41 1.41"/><path d="M2 12h2"/><path d="M20 12h2"/><path d="m6.34 17.66-1.41 1.41"/><path d="m19.07 4.93-1.41 1.41"/></symbol>
    <symbol id="i-moon" viewBox="0 0 24 24"><path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></symbol>
    <symbol id="i-plus" viewBox="0 0 24 24"><path d="M5 12h14"/><path d="M12 5v14"/></symbol>
    <symbol id="i-trash" viewBox="0 0 24 24"><path d="M3 6h18"/><path d="M19 6v14c0 1-1 2-2 2H7c-1 0-2-1-2-2V6"/><path d="M8 6V4c0-1 1-2 2-2h4c1 0 2 1 2 2v2"/><line x1="10" x2="10" y1="11" y2="17"/><line x1="14" x2="14" y1="11" y2="17"/></symbol>
    <symbol id="i-sparkles" viewBox="0 0 24 24"><path d="M9.937 15.5A2 2 0 0 0 8.5 14.063l-6.135-1.582a.5.5 0 0 1 0-.962L8.5 9.936A2 2 0 0 0 9.937 8.5l1.582-6.135a.5.5 0 0 1 .963 0L14.063 8.5A2 2 0 0 0 15.5 9.937l6.135 1.581a.5.5 0 0 1 0 .964L15.5 14.063a2 2 0 0 0-1.437 1.437l-1.582 6.135a.5.5 0 0 1-.963 0z"/></symbol>
    <symbol id="i-alert" viewBox="0 0 24 24"><path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/></symbol>
    <symbol id="i-compare" viewBox="0 0 24 24"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><path d="M11 18H8a2 2 0 0 1-2-2V9"/></symbol>
    <symbol id="i-pen" viewBox="0 0 24 24"><path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"/></symbol>
    <symbol id="i-eye" viewBox="0 0 24 24"><path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/><circle cx="12" cy="12" r="3"/></symbol>
    <symbol id="i-commit" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><line x1="3" x2="9" y1="12" y2="12"/><line x1="15" x2="21" y1="12" y2="12"/></symbol>
    <symbol id="i-import" viewBox="0 0 24 24"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" x2="12" y1="15" y2="3"/></symbol>
    <symbol id="i-arrow-left" viewBox="0 0 24 24"><path d="m12 19-7-7 7-7"/><path d="M19 12H5"/></symbol>
  </svg>
  <div class="app activity-mode">
    <aside class="side" aria-label="cfgit">
      <div class="side-brand">
        <div class="brand"><span class="mark" aria-label="cfgit">cfg<span class="mark__i">&#305;</span>t</span><span class="repo-scope">local</span></div>
        <div class="proj" id="projectName" title="Project">cfgit</div>
      </div>
      <div class="scopebar">
        <label class="pick"><span>Environment</span><span class="selectbox envbox"><select class="envpick" id="env" title="Environment"><option>dev</option></select></span></label>
        <label class="pick"><span>Branch <em class="branch-state" id="branchState"></em></span><span class="selectbox branchbox"><select class="envpick branchpick" id="branch" title="Branch"><option>main</option></select></span></label>
      </div>
      <nav class="nav" aria-label="Views">
        <button class="nav-i on" id="navHistoryTab" type="button">
          <svg class="oct" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 12h-6l-2 3h-4l-2-3H2"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>
          Inbox <span class="count" id="navHistory">0</span>
        </button>
        <button class="nav-i" id="navRecordsTab" type="button">
          <svg class="oct" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5v14a9 3 0 0 0 18 0V5"/><path d="M3 12a9 3 0 0 0 18 0"/></svg>
          Records <span class="count" id="navRecords">0</span>
        </button>
        <button class="nav-i" id="navBranches" type="button">
          <svg class="oct" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="6" x2="6" y1="3" y2="15"/><circle cx="18" cy="6" r="3"/><circle cx="6" cy="18" r="3"/><path d="M18 9a9 9 0 0 1-9 9"/></svg>
          Branches <span class="count" id="navBranchesCount">0</span>
        </button>
        <button class="nav-i" id="navPr" type="button">
          <svg class="oct" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="18" cy="18" r="3"/><circle cx="6" cy="6" r="3"/><path d="M13 6h3a2 2 0 0 1 2 2v7"/><line x1="6" x2="6" y1="9" y2="21"/></svg>
          Pull requests <span class="count" id="navPrCount">0</span>
        </button>
      </nav>
      <div class="side-foot">
        <div class="who" id="who"><span class="ava" id="ava">·</span><span id="whoTxt">connecting…</span><span class="chip open" id="mode"></span></div>
        <div class="side-row">
          <button class="ghost icon tip" id="refresh" type="button" data-tip="Refresh (r)" aria-label="Refresh"><svg class="i" aria-hidden="true"><use href="#i-refresh"/></svg></button>
          <div class="seg" id="theme" aria-label="Theme"><button data-th="light" class="on" aria-label="Light theme"><svg class="i" aria-hidden="true"><use href="#i-sun"/></svg>Light</button><button data-th="dark" aria-label="Dark theme"><svg class="i" aria-hidden="true"><use href="#i-moon"/></svg>Dark</button></div>
        </div>
      </div>
    </aside>
    <main class="main">
      <header class="bar">
        <div class="bar-t"><div class="eyebrow" id="barEyebrow">overview</div><h1 id="barTitle">Inbox</h1></div>
        <div class="cmdset" aria-label="Branch workflow">
          <button class="ghost cmd-branches" id="branchDiff" type="button" title="Compare the working branch with main"><svg class="i" aria-hidden="true"><use href="#i-compare"/></svg>Compare</button>
          <button class="ghost cmd-branches" id="draftCommit" type="button" title="Edit the selected record on the working branch"><svg class="i" aria-hidden="true"><use href="#i-pen"/></svg>Edit record</button>
          <button class="ghost cmd-branches go" id="newBranch" type="button" title="Create a draft branch"><svg class="i" aria-hidden="true"><use href="#i-plus"/></svg>New branch</button>
          <button class="ghost cmd-pr" id="mergePr" type="button" title="Merge the open cfgit PR">Merge PR</button>
          <button class="ghost cmd-pr go" id="openPr" type="button" title="Prepare a cfgit PR for the current branch">Prepare PR</button>
        </div>
        <input id="configFile" style="display:none">
      </header>
      <div class="cols">
        <section class="pane inbox-pane"><div class="scroll" id="inbox"><div class="spin">loading…</div></div></section>
        <section class="pane records-pane">
          <div class="find"><svg class="i" aria-hidden="true"><use href="#i-search"/></svg><input id="find" placeholder="Find a record" aria-label="Find a record" autocomplete="off" spellcheck="false"><span class="kbd">/</span></div>
          <div class="filterbar" id="filters"></div>
          <div class="scroll" id="tree"><div class="spin">loading…</div></div>
        </section>
        <section class="pane diff-pane">
          <div class="dhead">
            <div class="dh-l"><div class="dh-eyebrow" id="recEyebrow"></div><div class="dh-title" id="recTitle"></div><span class="t" id="dTitle">Diff</span></div>
            <span class="sp"></span><span id="dActs"></span>
          </div>
          <div class="paperwrap" id="diff"><div class="ghost-pane">A version or a record's drift will render here, recorded against live.</div></div>
        </section>
        <section class="pane history-pane">
          <div class="ph"><span class="lab">History</span><span class="sp"></span><span class="ct" id="histCt"></span></div>
          <div class="scroll" id="hist"><div class="ghost-pane"><div class="big">No record selected</div>Pick a record to walk its history.</div></div>
        </section>
      </div>
    </main>
  </div>
  <div class="toast" id="toast"></div>
  <div class="remedy" id="remedy"></div>
  <div class="mbg" id="mbg"><div class="modal" id="modal"></div></div>

<script>
const S={records:[],recent:[],branches:[],prs:[],filter:"all",q:"",sel:null,against:new Set(),hist:[],who:null,open:{},impact:{},prBase:"main",prHead:null,prRows:[],prSel:0,branchView:null};
const $=id=>document.getElementById(id);
const esc=v=>String(v==null?"":v).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
// inline markdown for LLM narration: escape first (XSS-safe), then render the small
// subset the model actually emits — **bold**, *italic*, `code`. **bold** before
// *italic* so the bold markers aren't consumed by the italic rule.
const mdi=v=>esc(v)
  .replace(/\*\*([^*]+)\*\*/g,"<strong>$1</strong>")
  .replace(/(^|[^*])\*([^*\n]+)\*/g,"$1<em>$2</em>")
  .replace(/`([^`]+)`/g,'<code>$1</code>');
const fmt=v=>typeof v==="object"?JSON.stringify(v):String(v);
// icons from the sprite, keyboard hints, and the verb -> icon mapping the product page uses
const ic=n=>`<svg class="i" aria-hidden="true"><use href="#i-${n}"/></svg>`;
const kbd=k=>`<span class="kbd">${esc(k)}</span>`;
const OP_IC={commit:"commit",adopt:"merge",restore:"restore",import:"import",delete:"trash",merge:"pr"};
// "3h ago" for scanning, the exact time stays in the title
function ago(iso){if(!iso)return "";const t=Date.parse(iso.endsWith("Z")||/[+-]\d\d:?\d\d$/.test(iso)?iso:iso+"Z");if(isNaN(t))return "";
  const s=Math.max(0,(Date.now()-t)/1000);if(s<60)return "just now";const m=s/60;if(m<60)return Math.floor(m)+"m ago";
  const h=m/60;if(h<24)return Math.floor(h)+"h ago";const d=h/24;if(d<30)return Math.floor(d)+"d ago";return iso.slice(0,10);}
const when=iso=>(iso||"").replace("T"," ").slice(0,16);
// Plotter-grammar drawings (see the CSS note). Each one is about a cfgit idea, not a sign for it.
const PLOT={
  drift:`<svg class="plot draw" viewBox="0 0 260 150" width="260" height="150" aria-hidden="true">
    <text x="30" y="14">recorded @HEAD</text>
    <rect class="p" pathLength="1" x="30" y="22" width="120" height="104" rx="7"/>
    <line class="s" x1="30" y1="44" x2="150" y2="44"/><line class="s" x1="42" y1="33" x2="92" y2="33"/>
    <line class="s" x1="42" y1="58" x2="128" y2="58"/>
    <rect class="d" x="36" y="68" width="108" height="16" rx="3"/>
    <line class="s" x1="42" y1="96" x2="120" y2="96"/><line class="s" x1="42" y1="112" x2="104" y2="112"/>
    <g class="slid"><rect class="hl" x="94" y="68" width="108" height="16" rx="3"/><rect class="h" x="94" y="68" width="108" height="16" rx="3"/>
      <rect class="p" pathLength="1" x="94" y="68" width="108" height="16" rx="3"/></g>
    <path class="g" d="M202 68 L214 52 L240 52"/><text x="214" y="48">live</text>
    <path class="ar" d="M186 92 C 170 108, 124 108, 104 92"/><path class="ah" d="M110 91 L104 92 L106 98"/>
    <text class="acc" x="156" y="112">adopt</text>
  </svg>`,
  aligned:`<svg class="plot draw" viewBox="0 0 260 150" width="260" height="150" aria-hidden="true">
    <rect class="p" pathLength="1" x="60" y="16" width="120" height="98" rx="7"/>
    <line class="s" x1="60" y1="38" x2="180" y2="38"/><line class="s" x1="72" y1="27" x2="120" y2="27"/>
    <line class="s" x1="72" y1="52" x2="160" y2="52"/><line class="s" x1="72" y1="68" x2="150" y2="68"/>
    <line class="s" x1="72" y1="84" x2="164" y2="84"/><line class="s" x1="72" y1="100" x2="132" y2="100"/>
    <path class="g" d="M180 30 L196 22 L232 22"/><text x="196" y="18">recorded</text>
    <path class="g" d="M180 100 L196 108 L232 108"/><text x="196" y="120">live</text>
    <line class="g" x1="60" y1="118" x2="60" y2="138"/><line class="g" x1="180" y1="118" x2="180" y2="138"/>
    <line class="s" x1="60" y1="132" x2="180" y2="132"/><path class="s" d="M64 129 L60 132 L64 135 M176 129 L180 132 L176 135"/>
    <text x="104" y="146">drift = 0</text>
  </svg>`,
  branch:`<svg class="plot draw" viewBox="0 0 260 130" width="260" height="130" aria-hidden="true">
    <line class="p" pathLength="1" x1="16" y1="92" x2="244" y2="92"/>
    <path class="d" d="M70 92 C 92 92, 96 46, 122 46 L 166 46 C 192 46, 196 92, 214 92"/>
    <path class="ah" d="M208 88 L214 92 L208 97" style="stroke:currentColor;opacity:.62"/>
    <rect class="hl" x="122" y="38" width="44" height="16" rx="3"/><rect class="h" x="122" y="38" width="44" height="16" rx="3"/>
    <circle class="p" pathLength="1" cx="70" cy="92" r="4.5" style="fill:var(--bg)"/><circle class="p" pathLength="1" cx="214" cy="92" r="4.5" style="fill:var(--bg)"/>
    <circle class="s" cx="142" cy="92" r="3" style="fill:var(--bg);opacity:1;stroke-opacity:.42"/>
    <text x="16" y="112">main</text><text x="112" y="30">proposed draft</text>
  </svg>`,
  pick:`<svg class="plot draw" viewBox="0 0 260 150" width="260" height="150" aria-hidden="true">
    <rect class="s" x="86" y="18" width="112" height="78" rx="7"/><rect class="s" x="76" y="28" width="112" height="78" rx="7" style="fill:var(--bg)"/>
    <rect class="p" pathLength="1" x="66" y="38" width="112" height="84" rx="7" style="fill:var(--bg)"/>
    <rect class="h" x="67" y="39" width="110" height="18"/><line class="s" x1="66" y1="57" x2="178" y2="57"/>
    <line class="s" x1="78" y1="72" x2="150" y2="72"/><line class="s" x1="78" y1="88" x2="160" y2="88"/><line class="s" x1="78" y1="104" x2="136" y2="104"/>
    <path class="g" d="M178 48 L198 36 L236 36"/><text x="200" y="31">record</text>
    <path class="g" d="M66 122 L52 136 L20 136"/><text x="18" y="146">versions</text>
  </svg>`
};
// let dotted/underscored field paths break at their joints instead of mid-word
const wbr=v=>esc(v).replace(/([._\/])/g,"$1<wbr>");
function emptyState(plot,title,line,acts){return `<div class="empty-st rise">${PLOT[plot]||""}<h4>${esc(title)}</h4><p>${line}</p>${acts?`<div class="acts">${acts}</div>`:""}</div>`;}
const dcls=s=>s==="clean"?"clean":s==="new"?"new":s==="deleted"?"deleted":"drift";
const isDrift=s=>s!=="clean"&&s!=="new"&&s!=="deleted";

function env(){return{env:$("env").value||"dev",branch:$("branch").value||"main",config_file:$("configFile").value||null};}
function qs(){const p=new URLSearchParams(),e=env();if(e.env)p.set("env",e.env);if(e.config_file)p.set("config_file",e.config_file);return p.toString();}
async function api(action,data){const r=await fetch("/api/action",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({action,...env(),...data})});return r.json();}
function toast(msg,bad){const t=$("toast");t.innerHTML=`<span class="${bad?"bad":"ok"}">${ic(bad?"x":"check")}</span><span>${esc(msg)}</span>`;t.className="toast show"+(bad?" err":"");clearTimeout(t._t);t._t=setTimeout(()=>t.className="toast",bad?4200:2600);}
function showRemedy(nx){const r=$("remedy");if(!nx){r.className="remedy";return;}
  const cmds=(nx.commands||[]).map(c=>`<div class="rc"><code title="${esc(c)}">${esc(c)}</code><button class="cp tip" data-tip="Copy" aria-label="Copy command" onclick="navigator.clipboard&&navigator.clipboard.writeText(this.previousElementSibling.textContent);this.innerHTML=ic('check')">${ic("copy")}</button></div>`).join("");
  r.innerHTML=`<button class="rx" aria-label="Dismiss" onclick="$('remedy').className='remedy'">${ic("x")}</button>`+
    `<div class="rh">${ic("shield-x")}<span>What to do next</span></div><div class="rw">${esc(nx.why||"")}</div><div class="rr">${esc(nx.remedy||"")}</div>${cmds}`+
    (nx.docs?`<div class="rd">Docs: ${esc(nx.docs)}</div>`:"");
  r.className="remedy show";}
function initials(s){s=String(s||"");const at=s.indexOf("@");const h=at>0?s.slice(0,at):s;return (h.replace(/[^a-zA-Z0-9]/g,"").slice(0,2)||"··").toLowerCase();}

/* theme */
function setTheme(t){document.documentElement.dataset.theme=t;try{localStorage.setItem("cfgit-theme",t)}catch(e){}
  $("theme").querySelectorAll("button").forEach(b=>b.classList.toggle("on",b.dataset.th===t));}
$("theme").querySelectorAll("button").forEach(b=>b.onclick=()=>setTheme(b.dataset.th));
try{const sv=localStorage.getItem("cfgit-theme");if(sv)setTheme(sv);}catch(e){}

function directChild(el,cls){return [...el.children].find(c=>c.classList&&c.classList.contains(cls));}
function closeSelectMenus(except){
  document.querySelectorAll(".selectbox.open").forEach(box=>{
    if(box===except)return;
    box.classList.remove("open");
    const btn=directChild(box,"select-trigger");
    if(btn)btn.setAttribute("aria-expanded","false");
  });
}
function optionButtons(menu){return [...menu.querySelectorAll(".select-option")];}
function focusOption(menu,delta){
  const opts=optionButtons(menu);if(!opts.length)return;
  const cur=Math.max(0,opts.indexOf(document.activeElement));
  opts[(cur+delta+opts.length)%opts.length].focus();
}
function enhanceSelect(select){
  const box=select.closest(".selectbox");if(!box)return;
  select.tabIndex=-1;select.setAttribute("aria-hidden","true");
  let trigger=directChild(box,"select-trigger");
  let menu=directChild(box,"select-menu");
  if(!trigger){
    trigger=document.createElement("button");
    trigger.type="button";
    trigger.className="select-trigger";
    trigger.setAttribute("aria-haspopup","listbox");
    trigger.setAttribute("aria-expanded","false");
    box.appendChild(trigger);
  }
  if(!menu){
    menu=document.createElement("div");
    menu.className="select-menu";
    menu.setAttribute("role","listbox");
    box.appendChild(menu);
  }
  const selected=select.options[select.selectedIndex]||select.options[0];
  trigger.disabled=select.disabled;
  trigger.setAttribute("aria-label",select.title||select.id||"Select");
  trigger.innerHTML=`<span class="select-mark"></span><span class="select-value">${esc(selected?selected.textContent:"")}</span><span class="select-caret"></span>`;
  menu.innerHTML=[...select.options].map(o=>`<button type="button" class="select-option" role="option" data-value="${esc(o.value)}" aria-selected="${o.selected?"true":"false"}">
    <span class="select-check">✓</span><span class="txt">${esc(o.textContent)}</span>
  </button>`).join("");
  trigger.onclick=e=>{
    e.stopPropagation();
    const open=box.classList.contains("open");
    closeSelectMenus();
    if(!open&&!trigger.disabled){box.classList.add("open");trigger.setAttribute("aria-expanded","true");}
  };
  trigger.onkeydown=e=>{
    if(["Enter"," ","ArrowDown","ArrowUp"].includes(e.key)){
      e.preventDefault();
      closeSelectMenus(box);box.classList.add("open");trigger.setAttribute("aria-expanded","true");
      const opts=optionButtons(menu);const idx=Math.max(0,opts.findIndex(o=>o.getAttribute("aria-selected")==="true"));
      if(opts[idx])opts[idx].focus();
    } else if(e.key==="Escape"){closeSelectMenus();}
  };
  optionButtons(menu).forEach(opt=>{
    opt.onclick=e=>{
      e.stopPropagation();
      select.value=opt.dataset.value;
      closeSelectMenus();
      select.dispatchEvent(new Event("change",{bubbles:true}));
      enhanceSelect(select);
      trigger.focus();
    };
    opt.onkeydown=e=>{
      if(e.key==="ArrowDown"){e.preventDefault();focusOption(menu,1);}
      else if(e.key==="ArrowUp"){e.preventDefault();focusOption(menu,-1);}
      else if(e.key==="Enter"||e.key===" "){e.preventDefault();opt.click();}
      else if(e.key==="Escape"){e.preventDefault();closeSelectMenus();trigger.focus();}
    };
  });
}
function syncSelectMenus(root=document){
  root.querySelectorAll(".selectbox select").forEach(enhanceSelect);
}
document.addEventListener("click",e=>{if(!e.target.closest(".selectbox"))closeSelectMenus();});
document.addEventListener("keydown",e=>{if(e.key==="Escape")closeSelectMenus();});
syncSelectMenus();

async function loadState(isRefresh){
  const st=await fetch("/api/state?"+qs()).then(r=>r.json()).catch(e=>({error:String(e)}));
  if(st.data&&st.data.whoami){const w=st.data.whoami;S.who=w;const id=w.identity||{};
    const disp=w.identity_display||w.author||"";
    $("whoTxt").innerHTML=`<b>${esc(disp)}</b> · ${esc(w.env||"dev")}`;
    $("ava").textContent=initials(w.author||disp);
    const md=w.identity_mode||id.mode||"open";
    const mel=$("mode");if(mel){mel.textContent=w.open_mode_warning?"unaudited":md;mel.classList.toggle("warn",!!w.open_mode_warning);mel.classList.toggle("open",!w.open_mode_warning);
      mel.title=w.open_mode_warning||("identity mode: "+md);}
    if(w.open_mode_warning&&!S._warnedOpen){S._warnedOpen=true;
      showRemedy({why:"This env writes UNAUDITED.",remedy:w.open_mode_warning,commands:[],docs:"IDENTITY_AND_ATTRIBUTION.md"});}}
  // populate env options from schema
  const sc=await fetch("/api/schema?"+qs()).then(r=>r.json()).catch(()=>null);
  if(sc&&sc.data&&Array.isArray(sc.data.envs)&&sc.data.envs.length){
    const cur=$("env").value; $("env").innerHTML=sc.data.envs.map(e=>`<option ${e===cur?"selected":""}>${esc(e)}</option>`).join("");}
  if(sc&&sc.data&&sc.data.project)$("projectName").textContent=sc.data.project;
  if(sc&&sc.data&&sc.data.impact)S.impact=sc.data.impact;
  S.records=(st.data&&st.data.status)?st.data.status:[];
  S.recent=(st.data&&st.data.recent_history)?st.data.recent_history:[];
  S.branches=(st.data&&st.data.branches)?st.data.branches:[];
  S.prs=(st.data&&st.data.prs)?st.data.prs:[];
  renderRepoSummary();
  renderBranches();
  // default: open every collection that has drift, else open first
  const colls=[...new Set(S.records.map(r=>r.collection))];
  if(Object.keys(S.open).length===0){colls.forEach(c=>{S.open[c]=S.records.some(r=>r.collection===c&&isDrift(r.state));});
    if(!Object.values(S.open).some(Boolean)&&colls[0])S.open[colls[0]]=true;}
  renderFilters();renderTree();
  // Auto-default to the History/Activity view only on the FIRST load. On a refresh, softRefresh()
  // restores whatever tab you were on — so refreshing on Records (with nothing selected) must not
  // yank you to History.
  if(!isRefresh&&!S.sel&&!document.querySelector(".app")?.classList.contains("pr-mode")&&!document.querySelector(".app")?.classList.contains("branches-mode"))renderRecentHistory();
}

function branchNames(){return [...new Set((S.branches.length?S.branches.map(b=>b.name):["main"]).filter(Boolean))];}
function defaultBranch(){const names=branchNames();return names.includes("main")?"main":(names[0]||"main");}
function draftBranches(){const def=defaultBranch();return branchNames().filter(n=>n!==def);}

function renderBranches(){
  const sel=$("branch"); if(!sel)return;
  const current=sel.value||"main";
  const names=branchNames();
  sel.innerHTML=names.map(n=>`<option ${n===current?"selected":""}>${esc(n)}</option>`).join("");
  if(names.includes(current))sel.value=current; else sel.value=names[0]||"main";
  const onMain=sel.value===defaultBranch();
  const hasOpenPr=S.prs.some(p=>p.head_branch===sel.value&&p.status==="open");
  const branchState=$("branchState");
  if(branchState){
    branchState.textContent=onMain?"live":(hasOpenPr?"in review":"draft");
    branchState.title=onMain?"Main is what runs: the records in the database":(hasOpenPr?"This branch has an open pull request":"Edits on this branch stay in cfgit until a pull request merges");
    branchState.classList.toggle("open",hasOpenPr);
  }
  $("draftCommit").disabled=onMain||!S.sel;
  $("branchDiff").disabled=onMain;
  $("openPr").disabled=onMain;
  $("mergePr").disabled=onMain||!hasOpenPr;
  $("draftCommit").title=onMain?"Select a draft branch first":(!S.sel?"Select a record first":"Edit the selected record on "+sel.value);
  $("branchDiff").title=onMain?"Select a draft branch to compare with main":"Compare this branch snapshot with main";
  $("openPr").textContent=hasOpenPr?"View PR":"Prepare PR";
  $("openPr").title=onMain?"Select a draft branch first":(hasOpenPr?"Review the open pull request comparison":"Prepare a pull request comparison; opening it is explicit in the PR tab");
  $("mergePr").title=onMain?"Select a draft branch first":(hasOpenPr?"Merge the open cfgit PR":"No open PR for this branch");
  syncSelectMenus(document.querySelector(".side"));
}

function counts(){const c={all:S.records.length,drift:0,clean:0,new:0};
  for(const r of S.records){if(r.state==="clean")c.clean++;else if(r.state==="new")c.new++;else if(r.state!=="deleted")c.drift++;}return c;}
function renderRepoSummary(){
  const c=counts();
  const openPrs=S.prs.filter(p=>p.status==="open").length;
  const set=(id,html)=>{const el=$(id);if(el)el.innerHTML=html;};
  set("repoStats",`<span><b>${c.all}</b> records</span><span><b>${c.drift}</b> changed</span><span><b>${openPrs}</b> PRs</span>`);
  set("navRecords",String(c.all));
  set("navBranchesCount",String(branchNames().length));
  set("navPrCount",String(openPrs));
  set("navHistory",String(c.drift));
  const nh=$("navHistory");if(nh)nh.classList.toggle("hot",c.drift>0);
  set("recordCt",`${c.drift} changed`);
}
function setNav(active){
  ["navRecordsTab","navBranches","navPr","navHistoryTab"].forEach(id=>{const el=$(id);if(el)el.classList.toggle("on",id===active);});
  const app=document.querySelector(".app");
  if(app){
    app.classList.toggle("activity-mode",active==="navHistoryTab");
    app.classList.toggle("pr-mode",active==="navPr");
    app.classList.toggle("branches-mode",active==="navBranches");
  }
  const histLab=document.querySelector(".history-pane .ph .lab");
  if(histLab)histLab.textContent=active==="navPr"?"Pull requests":active==="navBranches"?"Branches":"History";
  const T={navHistoryTab:["overview","Inbox"],navRecordsTab:["browse","Records"],navBranches:["workflow","Branches"],navPr:["workflow","Pull requests"]}[active]||["",""];
  if($("barEyebrow"))$("barEyebrow").textContent=T[0];
  if($("barTitle"))$("barTitle").textContent=T[1];
  if(active!=="navRecordsTab")setRecHead(null);
}
// the record header above the diff: collection eyebrow, record id, state chip
function stateChip(rec){if(!rec)return "";
  const st=rec.state==="clean"?"clean":rec.state==="new"?"new":rec.state==="deleted"?"deleted":"drift";
  const style=st==="clean"?' style="color:var(--moss);background:var(--moss-bg)"':"";
  return `<span class="tag ${st==="clean"?"":dcls(rec.state)}"${style}>${st==="drift"?"changed outside cfgit":st}</span>`;}
function setRecHead(rec,key){
  const e=$("recEyebrow"),t=$("recTitle");if(!e||!t)return;
  t.classList.remove("prose");
  if(!rec&&!key){e.innerHTML="";t.innerHTML="";return;}
  const k=key||(rec?rec.collection+":"+rec.record_id:"");
  const q=driftKeys(),i=q.indexOf(k);
  const nav=(rec&&isDrift(rec.state)&&q.length>1&&i>=0)?`<span class="qnav"><span>drift ${i+1} of ${q.length}</span>
    <button class="btn quiet icon tip" data-tip="Previous (k)" id="qPrev" aria-label="Previous drifted record">${ic("up")}</button><button class="btn quiet icon tip" data-tip="Next (j)" id="qNext" aria-label="Next drifted record">${ic("down")}</button></span>`:"";
  e.innerHTML=`<span>${esc(rec?rec.collection:k.split(":")[0])}</span>${nav}`;
  t.innerHTML=`<b>${esc(rec?rec.record_id:k.split(":").slice(1).join(":"))}</b>${stateChip(rec)}`;
  const pv=$("qPrev"),nx=$("qNext");if(pv)pv.onclick=()=>stepDrift(-1);if(nx)nx.onclick=()=>stepDrift(1);}
function stepDrift(d){const q=driftKeys();if(!q.length)return;const i=q.indexOf(S.sel);
  const n=i<0?0:(i+d+q.length)%q.length;if(q[n]&&q[n]!==S.sel)selectRecord(q[n]);}
function renderFilters(){const c=counts();
  const d=[["all","All",c.all],["drift","Changed",c.drift],["clean","Unchanged",c.clean],["new","New",c.new]];
  $("filters").innerHTML=d.map(([k,l,n])=>`<button class="fchip ${S.filter===k?"on":""}" data-f="${k}">${l}<span class="n">${n}</span></button>`).join("");
  $("filters").querySelectorAll(".fchip").forEach(b=>b.onclick=()=>{S.filter=b.dataset.f;renderTree();});}

function visibleRecords(){let rs=S.records.slice();
  if(S.filter==="drift")rs=rs.filter(r=>isDrift(r.state));
  else if(S.filter==="clean")rs=rs.filter(r=>r.state==="clean");
  else if(S.filter==="new")rs=rs.filter(r=>r.state==="new");
  if(S.q){const q=S.q.toLowerCase();rs=rs.filter(r=>(r.collection+":"+r.record_id).toLowerCase().includes(q));}
  return rs;}

const COLL_IC=`<svg class="coll-ic" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4"><ellipse cx="8" cy="3.7" rx="5.3" ry="2.1"/><path d="M2.7 3.7v8.6c0 1.16 2.37 2.1 5.3 2.1s5.3-.94 5.3-2.1V3.7"/><path d="M2.7 8c0 1.16 2.37 2.1 5.3 2.1s5.3-.94 5.3-2.1"/></svg>`;
function renderTree(){
  const rs=visibleRecords();const el=$("tree");
  if(!rs.length){el.innerHTML=`<div class="empty">No records match.</div>`;return;}
  const byColl={};for(const r of rs){(byColl[r.collection]=byColl[r.collection]||[]).push(r);}
  let html="";
  for(const coll of Object.keys(byColl).sort()){
    const recs=byColl[coll].sort((a,b)=>{const o={changed_outside_cfgit:0,new:1,clean:2};return (o[a.state]??0)-(o[b.state]??0)||a.record_id.localeCompare(b.record_id);});
    const drifted=recs.filter(r=>isDrift(r.state)).length;
    const open=S.open[coll]!==false&&!!S.open[coll]||S.open[coll]===true;
    html+=`<div class="coll ${S.open[coll]?"open":""}" data-c="${esc(coll)}">
      <div class="coll-h">
        <span class="tw">▶</span>${COLL_IC}
        <span class="coll-nm">${esc(coll)}</span>
        ${drifted?`<span class="coll-warn" title="${drifted} drifted"></span>`:""}
        <span class="coll-ct">${recs.length}</span>
      </div>
      <div class="docs">${recs.map(r=>{
        const key=r.collection+":"+r.record_id;const sel=S.sel===key?"sel":"";
        const ctx=S.against.has(key)?"ctx":"";
        const right=r.state==="clean"?`<span class="rt">@${r.head_seq??""}</span>`
          :r.state==="new"?`<span class="tag new">new</span>`:r.state==="deleted"?`<span class="tag deleted">deleted</span>`:`<span class="tag drift">drift</span>`;
        const slash=r.record_id.lastIndexOf("/");
        const nmHtml=slash>=0
          ? `<span class="pre">${esc(r.record_id.slice(0,slash+1))}</span><span class="leaf">${esc(r.record_id.slice(slash+1))}</span>`
          : `<span class="leaf">${esc(r.record_id)}</span>`;
        return `<div class="doc ${sel} ${ctx}" data-k="${esc(key)}" title="${esc(r.record_id)}">
          <span class="ckx">${S.against.has(key)?"✓":"+"}</span>
          <span class="st ${dcls(r.state)}"></span>
          <span class="nm">${nmHtml}</span>${right}</div>`;}).join("")}</div></div>`;
  }
  el.innerHTML=html;
  el.querySelectorAll(".coll-h").forEach(h=>h.onclick=()=>{const c=h.parentElement.dataset.c;S.open[c]=!S.open[c];renderTree();});
  el.querySelectorAll(".doc").forEach(d=>d.onclick=e=>{
    e.stopPropagation();
    // the ✓/+ marker, or cmd/ctrl-click, toggles the record into the impact context.
    // a plain click selects it as the primary (drives diff/history).
    const onMarker=e.target.classList&&e.target.classList.contains("ckx");
    if(onMarker||e.metaKey||e.ctrlKey){toggleContext(d.dataset.k);}
    else{selectRecord(d.dataset.k);}
  });
}

const driftKeys=()=>S.records.filter(r=>isDrift(r.state)).map(r=>r.collection+":"+r.record_id);
// fromRefresh: auto-refresh calls this every 15s; when nothing changed, leave the screen alone
// so cards don't flash and entrance motion never replays.
function renderRecentHistory(fromRefresh){
  const drift=S.records.filter(r=>isDrift(r.state));
  const recent=S.recent||[];
  const sig=drift.map(r=>r.collection+":"+r.record_id+"@"+r.head_seq).join("|")+"#"+recent.map(e=>e.oid).slice(0,50).join(",");
  const wasOn=inActivityMode();
  if(fromRefresh&&wasOn&&S.inboxSig===sig&&$("inbox").querySelector(".inbox"))return;
  setNav("navHistoryTab");
  const anim=!(fromRefresh&&wasOn);
  S.inboxSig=sig;
  $("histCt").textContent=recent.length?`${recent.length} recent`:"";
  let h=`<div class="inbox">`;
  if(drift.length){
    h+=`<section class="ib-hero ${anim?"rise":""}"><div class="ib-copy"><div class="eyebrow">live drift</div>
        <h2>${drift.length} record${drift.length===1?"":"s"} changed outside cfgit</h2>
        <p>Someone edited ${drift.length===1?"this":"these"} straight in the database. Review each diff, then adopt the edit as a version or discard it and restore what cfgit recorded.</p>
        <div class="ib-acts"><button class="btn go" id="ibStart">${ic("eye")}Review ${drift.length===1?"it":"one by one"}</button><span class="ib-k">${kbd("j")}${kbd("k")} next and previous while reviewing</span></div></div>
      <div class="ib-art">${anim?PLOT.drift:PLOT.drift.replace("plot draw","plot")}</div></section>
      <div class="dcards ${anim?"rise-k":""}">`;
    drift.forEach((r,i)=>{const key=r.collection+":"+r.record_id;
      h+=`<article class="dcard" tabindex="0" data-k="${esc(key)}" aria-label="${esc(key)}, changed outside cfgit">
        <header class="dc-h"><span class="st drift"></span><div class="dc-id"><span class="c">${esc(r.collection)}</span><b title="${esc(r.record_id)}">${esc(r.record_id)}</b></div><span class="dc-ref">${esc(headRef(r))} ${ic("right")} live</span></header>
        <div class="dc-rows" id="dcr${i}"><div class="skel" style="width:70%"></div><div class="skel" style="width:55%"></div><div class="skel" style="width:62%"></div></div>
        <footer class="dc-f2"><span class="m" id="dcm${i}"></span>
          <button class="btn quiet tip" data-tip="Restore ${esc(headRef(r))} over the live edit" data-discard="${esc(key)}">${ic("restore")}Discard</button>
          <button class="btn" data-adopt="${esc(key)}">${ic("merge")}Adopt</button>
          <button class="btn go" data-review="${esc(key)}">Review${ic("right")}</button></footer>
      </article>`;});
    h+=`</div>`;
  } else {
    h+=`<section class="ib-clear">${emptyState("aligned","Everything matches","No drift. Every tracked record matches what cfgit last recorded.","")}</section>`;
  }
  h+=`<div class="ib-sec"><h3>Recent activity</h3><span class="ct">${recent.length?recent.length+" recent across all configured records":""}</span></div>`;
  if(recent.length){
    h+=`<div class="feed">`+recent.map(e=>{const key=e.collection+":"+e.record_id;const op=e.op||"commit";
      return `<button class="fd" data-k="${esc(key)}"><span class="op r-${op}">${ic(OP_IC[op]||"commit")}${esc(op)}</span>
        <span class="fd-id"><b>${esc(e.record_id)}</b><span>${esc(e.collection)}</span></span>
        <span class="fd-msg">${esc(e.message||"")}</span>
        <span class="fd-meta" title="${esc(when(e.recorded_at))}">@${e.seq} · ${esc(e.author||"")}${e.recorded_at?" · "+esc(ago(e.recorded_at)):""}</span></button>`;}).join("")+`</div>`;
  } else {
    h+=`<div class="feed"><div class="ghost-pane"><div class="big">No recorded activity yet</div>Run an import or commit and the latest changes will appear here.</div></div>`;
  }
  h+=`</div>`;
  $("inbox").innerHTML=h;
  const box=$("inbox");
  const st=$("ibStart");if(st)st.onclick=()=>selectRecord(driftKeys()[0]);
  box.querySelectorAll(".fd").forEach(n=>n.onclick=()=>selectRecord(n.dataset.k));
  box.querySelectorAll(".dcard").forEach(c=>{
    c.onclick=e=>{if(!e.target.closest("button"))selectRecord(c.dataset.k);};
    c.onkeydown=e=>{if(e.key==="Enter"&&e.target===c)selectRecord(c.dataset.k);};});
  box.querySelectorAll("[data-review]").forEach(b=>b.onclick=e=>{e.stopPropagation();selectRecord(b.dataset.review);});
  const fromCard=(k,fn)=>{const rec=recOf(k);if(!rec)return;S.sel=k;S.fromInbox=true;fn(rec);};
  box.querySelectorAll("[data-adopt]").forEach(b=>b.onclick=e=>{e.stopPropagation();fromCard(b.dataset.adopt,openAdopt);});
  box.querySelectorAll("[data-discard]").forEach(b=>b.onclick=e=>{e.stopPropagation();fromCard(b.dataset.discard,openDiscard);});
  // fill each card with the first few changed fields (recorded vs live)
  drift.forEach(async(r,i)=>{const key=r.collection+":"+r.record_id;
    const res=await api("diff",{record:key,a:"=HEAD",b:"=live"});
    const el=$("dcr"+i);if(!el)return;
    const ch=changesFrom(res)||[];
    if(!ch.length){el.innerHTML=`<div class="dc-more">No structural difference (it may be in ignored or secret fields).</div>`;return;}
    const one=v=>v==null?"":String(fmt(v)).replace(/\s+/g," ");
    el.innerHTML=ch.slice(0,3).map(c=>{const f=c.path||c.field||c.key||"";
      const b=("before"in c)?c.before:c.old,a=("after"in c)?c.after:c.new;
      const v=(cls,sign,val,none)=>`<span class="${cls}${val==null?" none":""}"${val==null?"":` title="${esc(one(val))}"`}><i>${sign}</i><em>${val==null?none:esc(one(val))}</em></span>`;
      return `<div class="dc-row"><span class="dc-f" title="${esc(f)}">${wbr(f)}</span><span class="dc-v">${v("a","−",b,"absent")}${v("b","+",a,"removed")}</span></div>`;}).join("")
      +(ch.length>3?`<div class="dc-more">+${ch.length-3} more field${ch.length-3===1?"":"s"}</div>`:"");
    const m=$("dcm"+i);if(m)m.textContent=`${ch.length} field${ch.length===1?"":"s"}`;
  });
}

function toggleContext(key){
  if(S.against.has(key))S.against.delete(key); else S.against.add(key);
  // the primary record is implicitly its own diff subject; don't also keep it in `against`
  S.against.delete(S.sel);
  renderTree();
  refreshImpactBtn();
  if(S.diffCtx&&document.querySelector("#diff .impact"))showImpact();
}
function refreshImpactBtn(){
  const b=$("aImpact"); if(!b)return;
  const n=[...S.against].filter(k=>k!==S.sel).length;
  b.innerHTML=`${ic("scan")}${n?`Impact (${n})`:"Impact"}`;
  b.title=n?`Reason this change against ${n} selected record(s)`:"Reason this change against the whole system";
}
// "Edit on <branch>": the draft-commit entry point, shown in the record view when a draft
// branch is the working branch (it used to be a header button that was disabled elsewhere).
function draftBtn(){const br=selectedBranch();return br!==defaultBranch()?`<button class="btn quiet" id="aDraft">${ic("pen")}Edit on ${esc(br)}</button>`:"";}
function bindDraftBtn(){const b=$("aDraft");if(b)b.onclick=()=>openDraftCommit();}

async function selectRecord(key){
  setNav("navRecordsTab");
  S.sel=key;S.fromInbox=false;renderBranches();renderTree();
  const rec=S.records.find(r=>r.collection+":"+r.record_id===key);
  setRecHead(rec,key);
  $("hist").innerHTML=`<div class="skel" style="width:60%;margin-top:18px"></div><div class="skel" style="width:45%"></div><div class="skel" style="width:52%"></div>`;
  $("diff").innerHTML=`<div class="spin"><span class="spinner"></span>Loading</div>`;$("dActs").innerHTML="";$("dTitle").textContent="Diff";
  const res=await api("log",{record:key,limit:60});
  S.hist=(res&&Array.isArray(res.data))?res.data:(res&&res.data&&Array.isArray(res.data.entries))?res.data.entries:[];
  renderHistory(rec);
  if(rec&&isDrift(rec.state))showDrift(rec);
  else if(S.hist.length)selectNode(S.hist[0]);
  else $("diff").innerHTML=emptyState("pick","No versions yet",`This record is <b>${esc(rec?rec.state:"")}</b>. Import or commit it to start its history.`,"");
}

function opClass(op){return op==="restore"?"restore":op==="adopt"?"adopt":op==="import"?"importt":"commit";}
function renderHistory(rec){
  const drift=rec&&isDrift(rec.state);
  $("histCt").textContent=S.hist.length?`${S.hist.length} version${S.hist.length>1?"s":""}`:"";
  let h=`<div class="rail">`;
  if(drift){h+=`<div class="node live" data-live="1"><div class="line"></div><div class="mk"></div>
    <div class="msg">Live now, edited outside cfgit</div>
    <div class="sub"><span class="op">live</span><span>uncommitted change in the database</span></div></div>`;}
  for(const e of S.hist){const sh=(e.oid||"").slice(0,7);const op=e.op||"commit";
    h+=`<div class="node ${opClass(op)}" data-seq="${e.seq}"><div class="line"></div><div class="mk"></div>
      <div class="msg">${esc(e.message||"(no message)")}</div>
      <div class="sub"><span class="op r-${op}">${ic(OP_IC[op]||"commit")}${esc(op)}</span><span>@${e.seq}</span><span>${esc(sh)}</span><span>${esc(e.author||"")}</span>${e.recorded_at?`<span title="${esc(when(e.recorded_at))}">${esc(ago(e.recorded_at))}</span>`:""}</div></div>`;}
  h+=`</div>`;
  $("hist").innerHTML=h;
  $("hist").querySelectorAll(".node").forEach(n=>{
    if(n.dataset.live)n.onclick=()=>showDrift(rec);
    else{const sq=+n.dataset.seq;n.onclick=()=>selectNode(S.hist.find(x=>x.seq===sq));}});
}
function markNode(seq,live){$("hist").querySelectorAll(".node").forEach(n=>{
  n.classList.toggle("sel",live?!!n.dataset.live:(+n.dataset.seq===seq));});}

async function showDrift(rec){
  markNode(null,true);
  S.diffCtx={a:"=HEAD",b:"=live",left:"recorded",right:"live",empty:"No structural difference (it may be in ignored or secret fields)."};
  $("dTitle").innerHTML=`Recorded <b>@${rec.head_seq??""}</b> vs live in the database`;
  $("dActs").innerHTML=draftBtn()+`<button class="btn" id="aDiscard">${ic("restore")}Discard live edit</button><button class="btn go" id="aAdopt">${ic("merge")}Adopt live edit</button>`;
  $("diff").innerHTML=`<div class="spin"><span class="spinner"></span>Computing diff</div>`;
  const res=await api("diff",{record:S.sel,a:"=HEAD",b:"=live"});
  renderDiff(res,"recorded","live",S.diffCtx.empty);
  $("aAdopt").onclick=()=>openAdopt(rec);
  $("aDiscard").onclick=()=>openDiscard(rec);
  bindDraftBtn();
  showImpact();  // auto-show the deterministic system-impact panel (no LLM call)
}
async function showImpact(opts){
  if(!S.diffCtx)return;
  const useLlm=!!(opts&&opts.llm);  // deterministic by default; LLM narration only on request
  const against=[...S.against].filter(k=>k!==S.sel);
  const btn=$("aImpact"); if(btn&&!useLlm){btn.disabled=true;btn.innerHTML=`<span class="spinner"></span>Analyzing…`;}
  // The narration call takes a few seconds; give the clicked in-panel button its own busy state.
  const busyBtn=$("aNarrate"); if(busyBtn){busyBtn.disabled=true;busyBtn.innerHTML=`<span class="spinner"></span>Narrating…`;}
  const payload={record:S.sel,a:S.diffCtx.a,b:S.diffCtx.b,use_llm:useLlm};
  if(S.impact&&S.impact.provider)payload.provider=S.impact.provider;
  if(S.impact&&S.impact.model)payload.model=S.impact.model;
  if(against.length)payload.against=against;
  const r=await api("impact",payload);
  if(btn){btn.disabled=false;}
  refreshImpactBtn();
  const d=r&&r.data?r.data:{};
  const risk=(d.risk_level||"medium").toLowerCase();
  const cats=(d.categories||[]).map(c=>`<span class="cat">${esc(c)}</span>`).join(" ")||`<span class="off">none</span>`;
  const aff=(d.affected_records||[]).map(a=>typeof a==="string"?a:(a.record_id?(a.collection?a.collection+":"+a.record_id:a.record_id):JSON.stringify(a)));
  // group affected records by collection (looked up from state when the id is bare)
  const collOf=id=>{if(id.includes(":"))return id.split(":")[0];const r=S.records.find(x=>x.record_id===id);return r?r.collection:"other";};
  const groups={};for(const id of aff){const c=collOf(id);(groups[c]=groups[c]||[]).push(id.includes(":")?id.split(":").slice(1).join(":"):id);}
  const gk=Object.keys(groups).sort((a,b)=>groups[b].length-groups[a].length);
  const affHtml=aff.length?`<div class="affg"><div class="affchips">${gk.map(c=>`<details><summary><span class="cat">${esc(c)}</span><span class="n">${groups[c].length}</span></summary><div class="ids">${groups[c].map(x=>`<span class="aff">${esc(x)}</span>`).join("")}</div></details>`).join("")}</div></div>`
    :`<span class="off">none found by static scan</span>`;
  // code_refs scan: where application code reads this record (only when the collection sets code_refs)
  const code=d.code_references||{};
  const codeHits=(code.matches||[]).map(m=>`<div class="codehit"><span class="aff">${esc(m.path||m.file)}:${esc(m.line)}</span> <span class="mono off">${esc(m.text)}</span></div>`).join("");
  const missingRoots=(code.missing_roots||[]).map(r=>`<div class="off">code_refs root not found: <span class="mono">${esc(r)}</span></div>`).join("");
  const codeHtml=code.checked?`<div class="row"><span class="k">code</span><div>${codeHits||`<span class="off">no code reference found</span>`}${code.truncated?`<div class="off">… more not shown</div>`:""}${missingRoots}</div></div>`:"";
  const llm=d.llm||{};
  let llmHtml;
  if(llm.enabled){
    const ov=llm.overview||{};
    const parts=[];
    const objLine=x=>{
      const label=x.config_id||x.record_id||x.id||x.name||x.collection||"record";
      const reason=x.reason||x.summary||x.impact||x.note||"";
      return `<strong>${esc(label)}</strong>${reason?`: ${mdi(reason)}`:""}`;
    };
    const asList=v=>Array.isArray(v)?`<ul class="llmul">${v.map(x=>`<li>${x&&typeof x==="object"?objLine(x):mdi(x)}</li>`).join("")}</ul>`:mdi(v);
    if(ov.summary)parts.push(`<div class="body">${mdi(ov.summary)}</div>`);
    if(ov.behavior_change)parts.push(`<div class="lk"><span class="lkk">behavior</span>${asList(ov.behavior_change)}</div>`);
    if(ov.blast_radius)parts.push(`<div class="lk"><span class="lkk">blast radius</span>${asList(ov.blast_radius)}</div>`);
    if(ov.unknowns&&(Array.isArray(ov.unknowns)?ov.unknowns.length:true))parts.push(`<div class="lk"><span class="lkk">unknowns</span>${asList(ov.unknowns)}</div>`);
    const fallback=(!parts.length&&(llm.text||llm.narration))?`<div class="body">${esc(llm.text||llm.narration)}</div>`:"";
    llmHtml=`<div class="llm"><div class="who">${esc(llm.provider||"llm")} · ${esc(llm.model||"")} narration</div>${parts.join("")||fallback||`<div class="off">no narration returned</div>`}</div>`;
  } else if(!useLlm){
    // deterministic-only run (the default): the impact above is computed locally. Narration
    // is opt-in and DOES send the record diff to the configured provider — say so plainly.
    const prov=(S.impact&&S.impact.provider)?esc(S.impact.provider):"the configured provider";
    llmHtml=`<div class="llm"><div class="who">LLM narration</div><div class="off">The impact above is computed locally. Narration sends this record's diff to ${prov}. <button class="btn" id="aNarrate" style="margin-left:6px">${ic("sparkles")}Narrate with LLM</button></div></div>`;
  } else {
    llmHtml=`<div class="llm"><div class="who">LLM narration</div><div class="off">Off. Enable <span class="mono">[connections]</span> in .cfg.toml for a written explanation of what this change does to the system. Everything above is computed locally, no data leaves your machine.</div></div>`;
  }
  const scopedAgainst=[...S.against].filter(k=>k!==S.sel);
  const scopeRow=scopedAgainst.length
    ? `<div class="row"><span class="k">reasoned vs</span>${scopedAgainst.map(k=>`<span class="cat">${esc(k.split(":").pop())}</span>`).join(" ")}</div>`
    : `<div class="row"><span class="k">reasoned vs</span><span class="off">the whole system. ${kbd("⌘")} click records on the left to narrow it.</span></div>`;
  const panel=`<div class="impact">
    <div class="ih">${ic("scan")}<span class="tt">System impact</span><span class="sp"></span><span class="risk ${risk}">${esc(risk)} risk</span></div>
    <div class="ib">
      <div class="sum">${esc(d.summary||"")}</div>
      <details class="imp-more"><summary>Details <b>${(d.changed_paths||[]).length}</b> changed paths · <b>${aff.length}</b> related records in <b>${gk.length}</b> collections${code.checked?` · <b>${(code.matches||[]).length}</b> code references`:""}</summary><div class="ibx">
      ${scopeRow}
      <div class="row"><span class="k">changed</span>${(d.changed_paths||[]).map(p=>`<span class="cat">${esc(p)}</span>`).join(" ")||`<span class="off">none</span>`}</div>
      <div class="row"><span class="k">categories</span>${cats}</div>
      <div class="row"><span class="k">affects</span>${affHtml}</div>
      ${codeHtml}
      ${(d.declared_links_changed&&d.declared_links_changed.length)?`<div class="row"><span class="k">links changed</span>${d.declared_links_changed.map(l=>`<span class="cat">${esc(typeof l==="string"?l:JSON.stringify(l))}</span>`).join(" ")}</div>`:""}
      </div></details>
      ${d.rollback_note?`<div class="note">↩ ${esc(d.rollback_note)}</div>`:""}
      ${llmHtml}
    </div></div>`;
  // prepend the panel above the existing paper diff
  const wrap=$("diff");
  const existing=wrap.querySelector(".impact"); if(existing)existing.remove();
  wrap.insertAdjacentHTML("afterbegin",panel);
  const nb=$("aNarrate"); if(nb)nb.onclick=()=>showImpact({llm:true});
}
async function selectNode(e){
  if(!e)return;markNode(e.seq,false);
  const isHead=S.hist.length&&e.seq===S.hist[0].seq;
  const idx=S.hist.findIndex(x=>x.seq===e.seq);
  const parent=idx>=0&&idx<S.hist.length-1?S.hist[idx+1]:null;
  $("dTitle").innerHTML=`Version <b>@${e.seq}</b> · ${esc((e.oid||"").slice(0,7))}`;
  const acts=[draftBtn()];
  if(parent)acts.push(`<button class="btn" id="aImpact">${ic("scan")}Impact</button>`);
  if(!isHead)acts.push(`<button class="btn go" id="aRestore">${ic("restore")}Restore @${e.seq}</button>`);
  $("dActs").innerHTML=acts.join("");
  $("diff").innerHTML=`<div class="spin"><span class="spinner"></span>Loading</div>`;
  if(parent){S.diffCtx={a:"@"+parent.seq,b:"@"+e.seq,left:"@"+parent.seq,right:"@"+e.seq};
    const res=await api("diff",{record:S.sel,a:"@"+parent.seq,b:"@"+e.seq});
    renderDiff(res,"@"+parent.seq,"@"+e.seq,"No field-level change from the parent version.");}
  else{S.diffCtx=null;const res=await api("show",{record:S.sel,ref:"@"+e.seq});renderDoc(res);}
  const ib=$("aImpact");if(ib)ib.onclick=()=>showImpact();bindDraftBtn();
  const rb=$("aRestore");if(rb)rb.onclick=()=>openRestore(S.records.find(r=>r.collection+":"+r.record_id===S.sel),"@"+e.seq);
  refreshImpactBtn();
}

function changesFrom(res){if(!res||!res.data)return null;const d=res.data;
  if(Array.isArray(d.changes))return d.changes;if(Array.isArray(d))return d;return null;}
// LCS line diff -> ops array of {t:'ctx'|'del'|'add', l:leftLine|null, r:rightLine|null}
function lineDiff(aStr,bStr){
  const a=String(aStr).split("\n"), b=String(bStr).split("\n");
  const n=a.length,m=b.length;
  // LCS table (lengths capped for safety; these strings are config text, fine)
  const dp=Array.from({length:n+1},()=>new Uint32Array(m+1));
  for(let i=n-1;i>=0;i--)for(let j=m-1;j>=0;j--)
    dp[i][j]=a[i]===b[j]?dp[i+1][j+1]+1:Math.max(dp[i+1][j],dp[i][j+1]);
  const ops=[];let i=0,j=0;
  while(i<n&&j<m){
    if(a[i]===b[j]){ops.push({t:"ctx",l:a[i],r:b[j]});i++;j++;}
    else if(dp[i+1][j]>=dp[i][j+1]){ops.push({t:"del",l:a[i],r:null});i++;}
    else{ops.push({t:"add",l:null,r:b[j]});j++;}
  }
  while(i<n){ops.push({t:"del",l:a[i],r:null});i++;}
  while(j<m){ops.push({t:"add",l:null,r:b[j]});j++;}
  return ops;
}
// number each op with its left/right line number, then collapse long unchanged runs
// into a fold that REMEMBERS its hidden ops so the user can expand them (git-style).
const FOLD_PAD=3, FOLD_STEP=10;   // context kept around changes; lines revealed per expand click
function numberOps(ops){
  let ln=0,rn=0;
  for(const o of ops){
    if(o.t==="ctx"){o.ln=++ln;o.rn=++rn;}
    else if(o.t==="del"){o.ln=++ln;o.rn=null;}
    else{o.ln=null;o.rn=++rn;}
  }
  return ops;
}
function foldContext(ops){
  const out=[];const keep=new Array(ops.length).fill(false);
  for(let k=0;k<ops.length;k++) if(ops[k].t!=="ctx") for(let d=-FOLD_PAD;d<=FOLD_PAD;d++){const idx=k+d;if(idx>=0&&idx<ops.length)keep[idx]=true;}
  let i=0;
  while(i<ops.length){
    if(keep[i]){out.push(ops[i]);i++;}
    else{let j=i;while(j<ops.length&&!keep[j])j++;out.push({t:"fold",hidden:ops.slice(i,j)});i=j;}
  }
  return out;
}
function lineRowHtml(o){
  if(o.t==="ctx")return `<div class="drow"><div class="dcell l ctx"><span class="gut">${o.ln}</span><span class="sign"> </span><span class="tx">${esc(o.l)}</span></div><div class="dcell r ctx"><span class="gut">${o.rn}</span><span class="sign"> </span><span class="tx">${esc(o.r)}</span></div></div>`;
  if(o.t==="del")return `<div class="drow"><div class="dcell l del"><span class="gut">${o.ln}</span><span class="sign">−</span><span class="tx">${esc(o.l)}</span></div><div class="dcell r void"></div></div>`;
  return `<div class="drow"><div class="dcell l void"></div><div class="dcell r add"><span class="gut">${o.rn}</span><span class="sign">+</span><span class="tx">${esc(o.r)}</span></div></div>`;
}
let _foldSeq=0;
const _folds={};   // id -> hidden ops, for expand-in-place
// the expand controls for one fold; `bare` returns just the buttons (for the
// merged sticky header), otherwise they're wrapped in their own scrolling row.
function foldControls(hidden){
  const id="fold"+(++_foldSeq);_folds[id]=hidden;const n=hidden.length;
  const up=`<button class="fx" data-fold="${id}" data-dir="up" title="expand above">↑</button>`;
  const dn=`<button class="fx" data-fold="${id}" data-dir="down" title="expand below">↓</button>`;
  const all=`<button class="fx" data-fold="${id}" data-dir="all">expand ${n} unchanged</button>`;
  return {id, html:`${n>FOLD_STEP*2?up:""}${all}${n>FOLD_STEP*2?dn:""}`};
}
function foldRowHtml(hidden){
  const c=foldControls(hidden);
  return `<div class="drow foldrow" data-foldid="${c.id}"><div class="foldbar">${c.html}</div></div>`;
}
// Returns {lead, body}. If the diff opens on unchanged lines, `lead` holds that
// first fold's expand controls so the caller can fuse them into the sticky field
// header (one bar, and the control stays pinned). `body` is the row grid.
function splitDiffHtml(before,after){
  const ops=foldContext(numberOps(lineDiff(before,after)));
  let lead="";let start=0;
  if(ops.length&&ops[0].t==="fold"){const c=foldControls(ops[0].hidden);lead=`<span class="leadfold" data-foldid="${c.id}">${c.html}</span>`;start=1;}
  const rows=ops.slice(start).map(o=>o.t==="fold"?foldRowHtml(o.hidden):lineRowHtml(o)).join("");
  return {lead, body:`<div class="splitgrid">${rows}</div>`};
}
// expand a fold: replace it (or reveal a chunk and keep a smaller fold)
function expandFold(id,dir){
  const hidden=_folds[id];if(!hidden)return;
  let reveal,rest;
  if(dir==="all"||hidden.length<=FOLD_STEP){reveal=hidden;rest=null;}
  else if(dir==="up"){reveal=hidden.slice(0,FOLD_STEP);rest=hidden.slice(FOLD_STEP);}
  else{reveal=hidden.slice(hidden.length-FOLD_STEP);rest=hidden.slice(0,hidden.length-FOLD_STEP);}
  // leading fold lives in the sticky header: reveal lines at the TOP of the body,
  // and keep any remainder as a fresh leading control in the header (still pinned).
  const lead=document.querySelector(`.leadfold[data-foldid="${id}"]`);
  if(lead){
    const grid=lead.closest(".frow").querySelector(".splitgrid");
    if(grid)grid.insertAdjacentHTML("afterbegin",reveal.map(lineRowHtml).join(""));
    if(rest&&rest.length){const c=foldControls(rest);lead.dataset.foldid=c.id;lead.innerHTML=c.html;}
    else{const wrap=lead.closest(".fhx");if(wrap)wrap.remove();else lead.remove();}
    bindFolds();return;
  }
  const row=document.querySelector(`.foldrow[data-foldid="${id}"]`);
  if(!row)return;
  let html=reveal.map(lineRowHtml).join("");
  // a fold expanded from one side keeps the remaining hidden lines as a new fold on the other side
  if(rest&&rest.length){const restHtml=foldRowHtml(rest);
    html=dir==="up"?html+restHtml:restHtml+html;}
  row.outerHTML=html;
  bindFolds();
}
function bindFolds(){document.querySelectorAll(".fx").forEach(b=>b.onclick=e=>{e.stopPropagation();expandFold(b.dataset.fold,b.dataset.dir);});}
function isLongText(v){return typeof v==="string"&&(v.length>120||v.indexOf("\n")>=0);}
function diffRowsHtml(ch){
  let rows="";
  for(const c of ch){const f=c.path||c.field||c.key||"";
    let before=("before"in c)?c.before:c.old, after=("after"in c)?c.after:c.new;
    const op=c.op||((before==null)?"add":(after==null)?"remove":"change");
    // long multi-line text on both sides -> git-style line-aligned split.
    // the leading fold's expand control rides inside the sticky field-name bar,
    // so the header and the "expand N unchanged" control are one pinned bar.
    if(op==="change"&&(isLongText(before)||isLongText(after))){
      const sp=splitDiffHtml(before,after);
      const lead=sp.lead?`<span class="fhx">${sp.lead}</span>`:"";
      rows+=`<div class="frow"><div class="fname"><span class="fnm">${esc(f)}</span>${lead}</div>${sp.body}</div>`;
      continue;
    }
    const lcls=op==="add"?"void":"del", rcls=op==="remove"?"void":"add";
    const lval=op==="add"?"":esc(fmt(before)), rval=op==="remove"?"":esc(fmt(after));
    rows+=`<div class="frow"><div class="fname">${esc(f)}</div><div class="fpair">
      <div class="fside ${lcls}">${lval}</div><div class="fside r ${rcls}">${rval}</div></div></div>`;}
  return rows;
}
function diffPaperHtml(ch,leftLabel,rightLabel,emptyMsg,recordLabel){
  if(!ch.length)return `<div class="paper"><div class="nodiff">${esc(emptyMsg||"No changes.")}</div></div>`;
  const record=recordLabel?`<div class="record-title"><span class="op">${ch.length} field${ch.length===1?"":"s"}</span>${esc(recordLabel)}</div>`:"";
  return `<div class="paper">
    <div class="paper-h"><div class="l"><span class="swatch"></span>${esc(leftLabel)}</div><div class="r"><span class="swatch"></span>${esc(rightLabel)}</div></div>
    ${record}${diffRowsHtml(ch)}</div>`;
}
function renderDiff(res,leftLabel,rightLabel,emptyMsg){
  const ch=changesFrom(res);
  if(!ch){const txt=res&&res.data&&res.data.text?res.data.text:JSON.stringify(res,null,2);
    $("diff").innerHTML=`<div class="paper doconly"><div class="docbody">${esc(txt)}</div></div>`;return;}
  $("diff").innerHTML=diffPaperHtml(ch,leftLabel,rightLabel,emptyMsg);
  bindFolds();
}
function renderDoc(res){const d=res&&res.data?res.data:res;const doc=d&&d.doc?d.doc:(d&&d.text?d.text:d);
  const txt=(typeof doc==="string")?doc:JSON.stringify(doc,null,2);
  $("diff").innerHTML=`<div class="paper doconly"><div class="paper-h"><div>document</div></div><div class="docbody">${esc(txt)}</div></div>`;}

/* modals: one builder so every dialog has the same parts. Esc cancels, Enter confirms
   (Cmd/Ctrl+Enter inside a textarea), focus lands on the first field. */
function modal(html){$("modal").className="modal";$("modal").innerHTML=html;$("mbg").classList.add("show");syncSelectMenus($("modal"));}
function dialog(o){
  $("modal").className="modal"+(o.wide?" wide":"");
  $("modal").innerHTML=`<h3><span class="mi ${o.tone||""}">${ic(o.icon||"check")}</span><span class="mt">${o.title}</span><button class="btn quiet icon mx" type="button" aria-label="Close" data-close>${ic("x")}</button></h3>
    <div class="b">${o.body}</div>
    <div class="f"><span class="hint">${kbd("esc")} cancel</span><button class="btn" type="button" data-close>Cancel</button><button class="btn ${o.goCls||"go"}" type="button" id="mGo">${o.go} ${kbd(o.textarea?"⌘↵":"↵")}</button></div>`;
  $("mbg").classList.add("show");syncSelectMenus($("modal"));
  $("modal").querySelectorAll("[data-close]").forEach(b=>b.onclick=closeModal);
  const go=$("mGo");
  go.onclick=async()=>{if(go.disabled)return;go.disabled=true;go.innerHTML=`<span class="spinner"></span>${esc(o.busy||"Working")}…`;await o.onGo();};
  if(o.ready)o.ready();
  const f=$("modal").querySelector("input,textarea");setTimeout(()=>{(f||go).focus();},40);
}
function closeModal(){$("mbg").classList.remove("show");if(S.fromInbox&&inActivityMode()){S.sel=null;S.fromInbox=false;}}
$("mbg").addEventListener("click",e=>{if(e.target===$("mbg"))closeModal();});
document.addEventListener("keydown",e=>{
  if(!modalOpen())return;
  if(e.key==="Escape"){e.preventDefault();closeModal();return;}
  if(e.key==="Enter"&&!e.shiftKey){const ta=e.target&&e.target.tagName==="TEXTAREA";
    if(ta&&!(e.metaKey||e.ctrlKey))return;
    const go=$("mGo");if(go&&!go.disabled){e.preventDefault();go.click();}}
});
// The free, local impact line inside a write dialog (no LLM call): risk + one-line summary.
async function impactPreview(el,label,payload){
  const box=$(el);if(!box)return;
  box.innerHTML=`<div class="mh">${ic("scan")}<span>${esc(label)}</span></div><div class="skel" style="margin:4px 0;width:70%"></div>`;
  const r=await api("impact",Object.assign({use_llm:false},payload));
  if(!$(el))return;
  const d=r&&r.data?r.data:null;
  if(!d){box.innerHTML=`<div class="mh">${ic("scan")}<span>${esc(label)}</span></div><div>${esc((r&&r.message)||"Impact unavailable.")}</div>`;return;}
  const risk=(d.risk_level||"medium").toLowerCase();
  const paths=(d.changed_paths||[]);const aff=(d.affected_records||[]).length;
  box.innerHTML=`<div class="mh">${ic("scan")}<span>${esc(label)}</span><span class="risk ${risk}">${esc(risk)} risk</span></div>
    <div class="sum">${esc(d.summary||"")}</div>
    <div>${paths.length} changed path${paths.length===1?"":"s"}${aff?` · ${aff} related record${aff===1?"":"s"}`:""}</div>`;
}
const recOf=key=>S.records.find(r=>r.collection+":"+r.record_id===key);
const headRef=rec=>rec&&rec.head_seq!=null?"@"+rec.head_seq:"HEAD";
function openAdopt(rec){const next=rec&&rec.head_seq!=null?"@"+(rec.head_seq+1):"a new version";
  dialog({icon:"merge",tone:"acc",title:`Adopt the live edit`,go:`Adopt as ${esc(next)}`,busy:"Adopting",
    body:`<div class="desc">Record the current live value of <b>${esc(rec.record_id)}</b> as ${esc(next)}, with you as the author. The database does not change.</div>
      <div class="mimpact" id="mImp"></div>
      <div class="mfield"><label for="mMsg">Reason</label><input id="mMsg" value="adopt out-of-band edit" autocomplete="off"></div>`,
    ready:()=>impactPreview("mImp","The edit you are recording",{record:S.sel,a:"=HEAD",b:"=live"}),
    onGo:async()=>{const r=await api("adopt",{record:S.sel,message:$("mMsg").value||"adopt"});after(r,"Adopted");}});}
// Discard = restore the recorded head over the live edit. cfgit keeps the discarded doc in
// the restore entry (meta.discarded_drift), so nothing is lost.
function openDiscard(rec){const ref=headRef(rec);
  dialog({icon:"restore",tone:"danger",title:`Discard the live edit`,go:`Restore ${esc(ref)}`,goCls:"solid-danger",busy:"Restoring",
    body:`<div class="desc">Put <b>${esc(rec.record_id)}</b> back to recorded <b>${esc(ref)}</b>. The live edit is overwritten in the database; cfgit keeps a copy of it in the restore entry.</div>
      <div class="mimpact" id="mImp"></div>
      <div class="mfield"><label for="mMsg">Reason</label><input id="mMsg" value="discard out-of-band edit" autocomplete="off"></div>`,
    ready:()=>impactPreview("mImp","What changes in the database",{record:S.sel,a:"=live",b:ref}),
    onGo:async()=>{const r=await api("restore",{record:S.sel,ref,message:$("mMsg").value||"discard out-of-band edit",discard_drift:true});after(r,"Restored "+ref);}});}
function openRestore(rec,ref){
  dialog({icon:"restore",title:`Restore ${esc(ref)}`,go:`Restore ${esc(ref)}`,busy:"Restoring",
    body:`<div class="desc">Write the <b>${esc(ref)}</b> version of <b>${esc(rec?rec.record_id:S.sel)}</b> back to the database as a new version on top. History keeps every version.</div>
      <div class="mimpact" id="mImp"></div>
      <div class="mfield"><label for="mMsg">Reason</label><input id="mMsg" value="restore ${esc(ref)}" autocomplete="off"></div>`,
    ready:()=>impactPreview("mImp","What changes in the database",{record:S.sel,a:"=live",b:ref}),
    onGo:async()=>{const r=await api("restore",{record:S.sel,ref:ref,message:$("mMsg").value||("restore "+ref)});after(r,"Restored");}});}
function selectedBranch(){return $("branch").value||"main";}
function openCreateBranch(){
  dialog({icon:"branch",title:"New branch",go:"Create branch",busy:"Creating",
    body:`<div class="desc">A draft branch starts from ${esc(defaultBranch())}. It is cfgit metadata only: nothing in the database changes until a pull request merges.</div>
      <div class="mfield"><label for="mName">Name</label><input id="mName" value="draft-${Date.now().toString(36)}" autocomplete="off" spellcheck="false"><span class="hintline" id="mNameHint">Letters, numbers, dots, dashes and slashes.</span></div>
      <div class="mfield"><label for="mMsg">Note <span style="text-transform:none;letter-spacing:0;font-weight:400">(optional)</span></label><input id="mMsg" value="" placeholder="what this branch is for" autocomplete="off"></div>`,
    ready:()=>{const n=$("mName"),h=$("mNameHint"),go=$("mGo");n.select&&setTimeout(()=>n.select(),50);
      n.oninput=()=>{const v=n.value.trim();const bad=!/^[A-Za-z0-9._\/-]+$/.test(v);const dup=branchNames().includes(v);
        go.disabled=!v||bad||dup;h.className=(bad&&v)||dup?"err":"hintline";
        h.textContent=dup?"A branch with this name exists.":(bad&&v)?"Use letters, numbers, dots, dashes or slashes.":"Letters, numbers, dots, dashes and slashes.";};},
    onGo:async()=>{const name=$("mName").value.trim();const r=await api("branch_create",{name,from_branch:defaultBranch(),message:$("mMsg").value||"create draft branch"});afterBranch(r,"Branch created",name);}});}
async function openDraftCommit(){
  const br=selectedBranch();
  if(br===defaultBranch()){toast("Pick a draft branch in the sidebar first",true);return;}
  if(!S.sel){toast("Select a record first",true);return;}
  const live=await api("show",{record:S.sel,ref:"live"});
  const doc=live&&live.data&&live.data.doc?live.data.doc:{};
  dialog({icon:"pen",wide:true,textarea:true,title:`Edit <span class="mono">${esc(S.sel.split(":").slice(1).join(":"))}</span> on ${esc(br)}`,go:`Commit to ${esc(br)}`,busy:"Committing",
    body:`<div class="desc">This stores a commit on <b>${esc(br)}</b> only. The database changes when its pull request merges.</div>
      <div class="mfield"><label for="mMsg">Message</label><input id="mMsg" value="draft ${esc(S.sel)}" autocomplete="off"></div>
      <div class="mfield"><label for="mDoc">Document JSON</label><textarea id="mDoc" spellcheck="false">${esc(JSON.stringify(doc,null,2))}</textarea><span class="hintline" id="mDocHint">Valid JSON</span></div>`,
    ready:()=>{const t=$("mDoc"),h=$("mDocHint"),go=$("mGo");t.oninput=()=>{try{JSON.parse(t.value);h.className="hintline";h.textContent="Valid JSON";go.disabled=false;}catch(e){h.className="err";h.textContent=e.message;go.disabled=true;}};},
    onGo:async()=>{let doc;try{doc=JSON.parse($("mDoc").value);}catch(e){toast("Invalid JSON: "+e.message,true);$("mGo").disabled=false;return;}
      const r=await api("commit",{record:S.sel,doc,branch:br,message:$("mMsg").value||"draft"});afterBranch(r,"Draft committed");}});
}
async function showBranchDiff(){
  const br=selectedBranch();
  const base=defaultBranch();
  if(br===base){toast("select a non-main branch",true);return;}
  openCompareWorkspace(base,br);
}
function branchRef(name){return S.branches.find(b=>b.name===name)||null;}
function branchBadge(name){
  const def=defaultBranch();
  if(name===def)return `<span class="tag" style="color:var(--moss);background:var(--moss-bg)">default</span>`;
  const pr=prOpenForHead(name);
  return pr?`<span class="tag" style="color:var(--moss);background:var(--moss-bg)">open PR</span>`:`<span class="op">draft</span>`;
}
function openCompareWorkspace(base,head){
  const def=defaultBranch();
  S.prBase=base||def;
  S.prHead=head||draftBranches()[0]||"";
  if(S.prHead)syncTopBranch(S.prHead);
  renderPrWorkspace();
}
function renderBranchesWorkspace(fromRefresh){
  const wasOn=inBranchesMode();
  if(fromRefresh&&wasOn&&S.brSig===prSig()+selectedBranch())return;
  setNav("navBranches");
  S.brSig=prSig()+selectedBranch();
  const names=branchNames();
  const def=defaultBranch();
  const cur=selectedBranch();
  const drafts=draftBranches();
  $("histCt").textContent=`${names.length} branch${names.length===1?"":"es"}`;
  $("dActs").innerHTML="";
  $("dTitle").textContent="Branches";
  const rows=names.map(name=>{
    const ref=branchRef(name)||{};
    const pr=prOpenForHead(name);
    const isDef=name===def;
    const upd=ref.updated_at||ref.created_at||"";
    const badges=(isDef?`<span class="tag open">default</span>`:"")+(name===cur?`<span class="tag work">working</span>`:"");
    const status=isDef?`<span class="brs live">${ic("database")}the ${esc(env().env)} database</span>`:`<span class="brs" data-bs="${esc(name)}"><span class="skel" style="width:70px;margin:0"></span></span>`;
    const prCell=isDef?`<span class="brs dim">base for pull requests</span>`:pr?`<button class="btn quiet" data-go-pr="${esc(name)}">${ic("pr")}PR open</button>`:`<span class="brs dim" data-bp="${esc(name)}">no pull request</span>`;
    return `<div class="brrow ${isDef?"default":"draft"} ${name===cur?"cur":""}" data-branch="${esc(name)}" tabindex="0">
      <span class="pri-ic">${ic("branch")}</span>
      <div class="br-id"><div class="br-n"><b>${esc(name)}</b>${badges}</div>
        <div class="br-sub">${ref.head_commit_id?esc(ref.head_commit_id.slice(0,10)):""}${ref.author?` · ${esc(ref.author)}`:""}${upd?` · <span title="${esc(when(upd))}">${esc(ago(upd))}</span>`:""}</div></div>
      <div class="br-c">${status}</div>
      <div class="br-c">${prCell}</div>
      <div class="br-a">${isDef?(name===cur?"":`<button class="btn quiet" data-use="${esc(name)}">Make working</button>`):`<button class="btn" data-branch-compare="${esc(name)}">${ic("compare")}Compare</button><button class="btn quiet icon tip" data-tip="Delete branch" aria-label="Delete ${esc(name)}" data-branch-delete="${esc(name)}">${ic("trash")}</button>`}</div>
    </div>`;
  }).join("");
  $("hist").innerHTML=`<div class="brwork ${wasOn?"":"rise-k"}">
    <p class="br-lede">A draft branch holds edits until its pull request merges. Nothing in the database changes on a branch. The <b>working</b> branch is where Edit on branch commits go.</p>
    <div class="brtable">${rows}</div>
    ${drafts.length?"":`<div class="ib-clear">${emptyState("branch","No draft branches yet","Create one to stage edits, compare them with main, and merge them through a pull request.",`<button class="btn go" id="brNew">${ic("plus")}New branch</button>`)}</div>`}
  </div>`;
  const nb=$("brNew");if(nb)nb.onclick=()=>openCreateBranch();
  const H=$("hist");
  H.querySelectorAll(".brrow").forEach(row=>{const use=()=>{if(row.dataset.branch!==selectedBranch()){syncTopBranch(row.dataset.branch);toast(`Working branch: ${row.dataset.branch}`);renderBranchesWorkspace();}};
    row.onclick=e=>{if(e.target.closest("button"))return;use();};
    row.onkeydown=e=>{if(e.key==="Enter"&&e.target===row)use();};});
  H.querySelectorAll("[data-use]").forEach(b=>b.onclick=e=>{e.stopPropagation();syncTopBranch(b.dataset.use);toast(`Working branch: ${b.dataset.use}`);renderBranchesWorkspace();});
  H.querySelectorAll("[data-go-pr]").forEach(b=>b.onclick=e=>{e.stopPropagation();S.prHead=b.dataset.goPr;renderPrWorkspace();});
  H.querySelectorAll("[data-branch-compare]").forEach(b=>b.onclick=e=>{e.stopPropagation();openCompareWorkspace(def,b.dataset.branchCompare);});
  H.querySelectorAll("[data-branch-delete]").forEach(b=>b.onclick=e=>{e.stopPropagation();openDeleteBranch(b.dataset.branchDelete);});
  // what each draft holds, compared with main
  drafts.forEach(async n=>{const r=await api("branch_diff",{range:`${def}..${n}`});
    const el=H.querySelector(`[data-bs="${CSS.escape(n)}"]`);if(!el)return;
    const k=(r&&r.status==="ok"&&r.data&&r.data.records||[]).length;
    el.className="brs"+(k?" chg":" dim");el.innerHTML=r&&r.status==="ok"?(k?`${k} record${k===1?"":"s"} changed`:"matches main"):"compare failed";
    const pc=H.querySelector(`[data-bp="${CSS.escape(n)}"]`);
    if(pc&&k)pc.outerHTML=`<button class="btn quiet" data-open-pr="${esc(n)}">${ic("pr")}Open PR</button>`;
    const op=H.querySelector(`[data-open-pr="${CSS.escape(n)}"]`);if(op)op.onclick=e=>{e.stopPropagation();S.prHead=n;renderPrWorkspace();};});
}
function openDeleteBranch(name){
  if(name===defaultBranch()){toast("The default branch cannot be deleted",true);return;}
  const pr=prOpenForHead(name);
  dialog({icon:"trash",tone:"danger",title:"Delete branch",go:"Delete branch",goCls:"solid-danger",busy:"Deleting",
    body:`<div class="desc">Delete draft branch <b>${esc(name)}</b>${pr?" and leave its open pull request without a source":""}. Nothing in the database changes; the branch and its draft commits leave the list.</div>
      <div class="mfield"><label for="mConfirm">Type <span class="mono" style="text-transform:none;letter-spacing:0;color:var(--ink)">${esc(name)}</span> to confirm</label><input id="mConfirm" autocomplete="off" spellcheck="false" placeholder="${esc(name)}"></div>`,
    ready:()=>{const c=$("mConfirm"),go=$("mGo");go.disabled=true;c.oninput=()=>{go.disabled=c.value!==name;};},
    onGo:async()=>{const r=await api("branch_delete",{name});await afterDeleteBranch(r,name);}});
}
async function afterDeleteBranch(res,name){closeModal();
  const ok=res&&res.status==="ok";
  toast(ok?"Branch deleted":(res&&res.message?res.message:"Delete failed"),!ok);
  if(ok&&S.branchView===name)S.branchView=defaultBranch();
  if(ok&&S.prHead===name)S.prHead=null;
  await loadState();
  if(inBranchesMode())renderBranchesWorkspace();
}
function prOpenForHead(head){return S.prs.find(p=>p.status==="open"&&p.head_branch===head);}
function branchOptions(names,current){return names.map(n=>`<option value="${esc(n)}" ${n===current?"selected":""}>${esc(n)}</option>`).join("");}
function syncTopBranch(name){
  const sel=$("branch");
  if(sel&&[...sel.options].some(o=>o.value===name)){sel.value=name;renderBranches();}
}
function prRecordName(row){return `${row.collection}:${row.record_id}`;}
// Pull requests: a list on the left (open PRs, then draft branches ready to open), the
// selected one on the right with its changed records and one primary action.
function prSig(){return S.prs.map(p=>p.id+":"+p.status).join(",")+"|"+S.branches.map(b=>b.name+":"+(b.head_commit_id||"")).join(",");}
function pickPrHead(){
  const def=defaultBranch(),names=branchNames(),drafts=draftBranches();
  if(S.prHead&&S.prHead!==def&&names.includes(S.prHead))return S.prHead;
  const open=S.prs.find(p=>p.status==="open"&&names.includes(p.head_branch));
  if(open)return open.head_branch;
  const cur=selectedBranch();if(cur!==def&&names.includes(cur))return cur;
  return drafts[0]||"";
}
function renderPrWorkspace(fromRefresh){
  const wasOn=inPrMode();
  if(fromRefresh&&wasOn&&S.prSigNow===prSig())return;
  setNav("navPr");
  S.prSigNow=prSig();
  const def=defaultBranch();
  const drafts=draftBranches();
  S.prHead=pickPrHead();S.prBase=def;S.prRows=[];S.prSel=0;
  const openPrs=S.prs.filter(p=>p.status==="open"&&branchNames().includes(p.head_branch));
  $("histCt").textContent=`${openPrs.length} open`;
  $("dActs").innerHTML="";
  if(!drafts.length){
    $("hist").innerHTML=emptyState("branch","No draft branches yet","A pull request starts from a draft branch. Create one, edit a record on it, then open the pull request here.",`<button class="btn go" id="prCreateBranch">${ic("plus")}New branch</button>`);
    $("recEyebrow").innerHTML="";$("recTitle").innerHTML="";$("dTitle").textContent="";
    $("diff").innerHTML="";
    $("prCreateBranch").onclick=()=>openCreateBranch();
    return;
  }
  const ready=drafts.filter(n=>!prOpenForHead(n));
  const item=(head,title,sub,badge)=>`<button class="pri ${head===S.prHead?"sel":""}" data-pr-head="${esc(head)}">
      <span class="pri-ic">${ic(badge==="open"?"pr":"branch")}</span>
      <span class="pri-t"><b>${esc(title)}</b><span>${sub}</span></span>${badge==="open"?`<span class="tag open">open</span>`:`<span class="pri-n" data-bn="${esc(head)}"></span>`}</button>`;
  $("hist").innerHTML=`<div class="prlist2 ${wasOn?"":"rise-k"}">
    ${openPrs.length?`<div class="prsec"><div class="prsec-h">Open<span>${openPrs.length}</span></div>${openPrs.map(p=>item(p.head_branch,p.message||p.head_branch,`${esc(p.base_branch||def)} ${ic("arrow-left")} ${esc(p.head_branch)} · ${(p.records||[]).length} record${(p.records||[]).length===1?"":"s"}`,"open")).join("")}</div>`:""}
    ${ready.length?`<div class="prsec"><div class="prsec-h">Draft branches<span>${ready.length}</span></div>${ready.map(n=>{const ref=branchRef(n)||{};return item(n,n,`${esc(def)} ${ic("arrow-left")} ${esc(n)}${ref.updated_at?" · "+esc(ago(ref.updated_at)):""}`,"draft");}).join("")}</div>`:""}
  </div>`;
  $("hist").querySelectorAll("[data-pr-head]").forEach(b=>b.onclick=()=>{S.prHead=b.dataset.prHead;S.prSel=0;syncTopBranch(S.prHead);
    $("hist").querySelectorAll(".pri").forEach(x=>x.classList.toggle("sel",x.dataset.prHead===S.prHead));loadPrComparison();});
  // change counts for draft branches without a PR, so "ready to open" is visible at a glance
  ready.forEach(async n=>{const r=await api("branch_diff",{range:`${def}..${n}`});const el=$("hist").querySelector(`[data-bn="${CSS.escape(n)}"]`);
    if(!el)return;const k=(r&&r.data&&r.data.records||[]).length;el.textContent=k?`${k} changed`:"no changes";el.classList.toggle("zero",!k);});
  loadPrComparison();
}
async function loadPrComparison(){
  const base=S.prBase||defaultBranch();
  const head=S.prHead;
  if(!head)return;
  const openPr=prOpenForHead(head);
  $("recEyebrow").innerHTML=`<span>${openPr?"pull request · "+esc(openPr.id):"draft branch"}</span>`;
  $("recTitle").classList.toggle("prose",!!openPr);
  $("recTitle").innerHTML=`<b>${esc(openPr?(openPr.message||head):head)}</b>${openPr?`<span class="tag open">open</span>`:`<span class="op">draft</span>`}`;
  $("dTitle").innerHTML=`<span class="mono">${esc(base)} ${ic("arrow-left")} ${esc(head)}</span>`;
  $("dActs").innerHTML="";
  $("diff").innerHTML=`<div class="spin"><span class="spinner"></span>Comparing ${esc(head)} with ${esc(base)}</div>`;
  const r=await api("branch_diff",{range:`${base}..${head}`});
  if(head!==S.prHead)return;
  if(!r||r.status!=="ok"){
    const msg=r&&r.message?r.message:"Could not compute branch diff.";
    $("diff").innerHTML=`<div class="prnote warn">${ic("alert")}<div><b>Comparison failed</b><span>${esc(msg)}</span></div></div>`;
    return;
  }
  const rows=(r.data&&r.data.records)||[];
  S.prRows=rows;
  const changed=rows.length;
  const changeCount=rows.reduce((n,row)=>n+(row.changes||[]).length,0);
  $("dTitle").innerHTML=`<span class="mono">${esc(base)} ${ic("arrow-left")} ${esc(head)}</span> · ${changed} record${changed===1?"":"s"} · ${changeCount} field change${changeCount===1?"":"s"}`;
  if(openPr){
    $("dActs").innerHTML=`<button class="btn quiet" id="prReload">${ic("refresh")}Refresh</button><button class="btn go" id="prMergeInline" ${changed?"":"disabled"}>${ic("merge")}Merge</button>`;
  }
  let top="";
  if(!changed){
    top=emptyState("branch","Nothing to merge yet",`<b class="mono">${esc(head)}</b> matches ${esc(base)}. Edit a record on this branch first: pick it as the working branch, open a record, then use Edit on ${esc(head)}.`,
      `<button class="btn" id="prUseBranch">${ic("branch")}Make it the working branch</button>`);
  } else if(!openPr){
    top=`<div class="propen"><div class="propen-t"><b>Open a pull request</b><span>Opening records the comparison for review. Nothing is written to the database until it merges.</span></div>
      <div class="propen-f"><input id="prMsg" value="merge ${esc(head)}" autocomplete="off" aria-label="Pull request title"><button class="btn go" id="prOpenInline">${ic("pr")}Open pull request</button></div></div>`;
  } else {
    top=`<div class="prnote ok">${ic("check")}<div><b>Ready to merge</b><span>Merging writes ${changed} record${changed===1?"":"s"} to the ${esc(env().env)} database. You confirm in the next step.</span></div></div>`;
  }
  $("diff").innerHTML=`${top}${changed?`<div class="prfiles" id="prRecordList"></div><div id="prDiff"></div>`:""}`;
  const ob=$("prOpenInline");if(ob)ob.onclick=()=>openPrFromWorkspace();
  const mb=$("prMergeInline");if(mb)mb.onclick=()=>mergePrFromWorkspace();
  const rb=$("prReload");if(rb)rb.onclick=()=>loadPrComparison();
  const ub=$("prUseBranch");if(ub)ub.onclick=()=>{syncTopBranch(head);toast(`Working branch: ${head}`);navRecords();};
  if(rows.length){renderPrRecordList();renderPrRecordDiff(Math.min(S.prSel||0,rows.length-1));}
}
function renderPrRecordList(){
  const list=$("prRecordList"); if(!list)return;
  const rows=S.prRows||[];
  list.innerHTML=`<div class="prfiles-h">Changed records<span>${rows.length}</span></div>`+rows.map((row,i)=>`<button class="prf ${i===(S.prSel||0)?"sel":""}" data-i="${i}">
    ${ic("database")}<span class="nm"><span class="c">${esc(row.collection)}</span>${esc(row.record_id)}</span><span class="delta">${(row.changes||[]).length} field${(row.changes||[]).length===1?"":"s"}</span></button>`).join("");
  list.querySelectorAll(".prf").forEach(r=>r.onclick=()=>renderPrRecordDiff(+r.dataset.i));
}
function renderPrRecordDiff(i){
  const row=(S.prRows||[])[i]; if(!row)return;
  S.prSel=i;
  $("prRecordList").querySelectorAll(".prf").forEach(x=>x.classList.toggle("sel",+x.dataset.i===i));
  const base=S.prBase||defaultBranch(), head=S.prHead||"";
  const box=$("prDiff");if(!box)return;
  box.innerHTML=diffPaperHtml(row.changes||[],base,head,"No field-level draft changes.");
  bindFolds();
}
async function openPrFromWorkspace(){
  const head=S.prHead;
  if(!head){toast("Pick a draft branch",true);return;}
  if(prOpenForHead(head)){toast("A pull request is already open for "+head,true);return;}
  const btn=$("prOpenInline"); if(btn){btn.disabled=true;btn.innerHTML=`<span class="spinner"></span>Opening…`;}
  const msg=($("prMsg")&&$("prMsg").value)||("merge "+head);
  const r=await api("pr_create",{base:S.prBase||defaultBranch(),head,message:msg});
  await afterPr(r,"Pull request opened",head);
}
function mergePrFromWorkspace(){openMergeModal(S.prHead);}
async function afterPr(res,verb,head){closeModal();
  const ok=res&&res.status==="ok";
  toast(ok?verb:(res&&res.message?res.message:verb+" failed"),!ok);
  showRemedy(res&&res.next);
  S.prHead=head||S.prHead;
  await loadState(true);
  S.prSigNow=null;renderPrWorkspace();
}
function openPrModal(){
  const br=selectedBranch();
  if(br===defaultBranch()){toast("select a non-main branch",true);return;}
  S.prHead=br;renderPrWorkspace();
}
// Merge is the one runtime write in the branch workflow, so it always confirms and says what it writes.
function openMergeModal(head){
  const br=head||S.prHead||selectedBranch();
  const pr=prOpenForHead(br);
  if(!pr){toast("No open pull request for "+br,true);return;}
  const rows=(S.prHead===br&&S.prRows&&S.prRows.length)?S.prRows:(pr.records||[]);
  const n=rows.length;
  const list=rows.map(r=>{const nm=r.collection?`${r.collection}:${r.record_id}`:(typeof r==="string"?r:(r.record||JSON.stringify(r)));
    const k=(r.changes||[]).length;return `<span>${ic("database")}${esc(nm)}${k?`<em>${k} field${k===1?"":"s"}</em>`:""}</span>`;}).join("");
  dialog({icon:"pr",tone:"acc",title:`Merge ${esc(pr.message||br)}`,go:`Merge and write ${n} record${n===1?"":"s"}`,busy:"Merging",
    body:`<div class="desc">This writes the draft from <b>${esc(br)}</b> into the <b>${esc(env().env)}</b> database. cfgit refuses if ${esc(pr.base_branch||defaultBranch())} moved since the pull request opened, or a record has live drift.</div>
      ${n?`<div class="mimpact"><div class="mh">${ic("database")}<span>Records written</span></div><div class="mlist">${list}</div></div>`:""}
      <div class="mfield"><label for="mMsg">Merge message</label><input id="mMsg" value="merge ${esc(br)}" autocomplete="off"></div>`,
    onGo:async()=>{const r=await api("pr_merge",{id:pr.id,message:$("mMsg").value||("merge "+br)});
      if(inPrMode())await afterPr(r,"Merged",br);else after(r,"Merged");}});
}
function inPrMode(){return document.querySelector(".app")?.classList.contains("pr-mode");}
function inBranchesMode(){return document.querySelector(".app")?.classList.contains("branches-mode");}
async function afterBranch(res,verb,nextBranch){closeModal();
  const ok=res&&res.status==="ok";
  toast(ok?verb:(res&&res.message?res.message:verb+" failed"),!ok);
  showRemedy(res&&res.next);
  await loadState();
  if(ok&&nextBranch&&[...$("branch").options].some(o=>o.value===nextBranch))$("branch").value=nextBranch;
  if(inPrMode()){if(ok&&nextBranch)S.prHead=nextBranch;renderPrWorkspace();return;}
  if(inBranchesMode()){if(ok&&nextBranch)S.branchView=nextBranch;renderBranchesWorkspace();return;}
  renderBranches();
}
async function after(res,verb){closeModal();
  const ok=res&&(res.status==="ok"||(res.data&&(res.data.oid||res.data.seq)));
  toast(ok?verb:(res&&res.message?res.message:verb+" failed"),!ok);
  showRemedy(res&&res.next);
  const fromInbox=S.fromInbox;if(fromInbox){S.sel=null;S.fromInbox=false;}
  const keep=S.sel, prMode=inPrMode(), branchesMode=inBranchesMode();await loadState(!!fromInbox);
  if(fromInbox){renderTree();renderRecentHistory();return;}
  if(prMode){renderPrWorkspace();return;}
  if(branchesMode){renderBranchesWorkspace();return;}
  if(keep)selectRecord(keep);}

/* wiring */
$("find").addEventListener("input",e=>{S.q=e.target.value;renderTree();});
$("find").addEventListener("keydown",e=>{if(e.key==="Escape"){e.target.value="";S.q="";renderTree();e.target.blur();}});
// Reload state from the server but stay on the current tab/record — used by the Refresh
// button and by auto-refresh so new drift/branches/PRs (created in a terminal or another
// tab) show up without a manual reload.
function inActivityMode(){return $("navHistoryTab")?.classList.contains("on");}
const recSig=k=>{const r=recOf(k);return r?r.state+"@"+r.head_seq:"";};
function softRefresh(manual){const keep=S.sel, prMode=inPrMode(), branchesMode=inBranchesMode(), activityMode=inActivityMode(), before=keep?recSig(keep):null;
  const rb=$("refresh");if(manual&&rb)rb.classList.add("spinning");
  return loadState(true).then(()=>{
    if(rb)setTimeout(()=>rb.classList.remove("spinning"),300);
    if(prMode){renderPrWorkspace(!manual);return;}
    if(branchesMode){renderBranchesWorkspace(!manual);return;}
    if(activityMode){renderRecentHistory(!manual);return;}
    // an open record only re-renders when its state or head moved, so a reader is never yanked
    if(keep){if(manual||before!==recSig(keep))selectRecord(keep);else{setRecHead(recOf(keep),keep);}return;}
    // Records tab with nothing selected: stay put (tree already re-rendered above).
    setNav("navRecordsTab");if(!$("diff").querySelector(".empty-st"))showRecordsEmpty();
  });}
$("refresh").onclick=()=>softRefresh(true);
// Auto-refresh: pick up out-of-band changes without a manual reload. We skip while a modal
// is open or a diff/impact panel is loading so we never yank the view out from under you.
function modalOpen(){return $("mbg").classList.contains("show");}
// Don't auto-refresh while the user is mid-read: a modal is open, or an impact panel /
// loading spinner is on screen (auto-reloading would wipe an LLM narration result).
function busy(){return modalOpen()||!!document.querySelector("#diff .impact, #diff .spin");}
function autoRefresh(){if(document.hidden||busy())return;softRefresh();}
document.addEventListener("visibilitychange",()=>{if(!document.hidden)autoRefresh();});
window.addEventListener("focus",autoRefresh);
setInterval(autoRefresh,15000);
$("env").addEventListener("change",()=>{S.sel=null;S.open={};loadState();});
$("branch").addEventListener("change",()=>{renderBranches();const br=selectedBranch();if(inPrMode()){if(br!==defaultBranch())S.prHead=br;renderPrWorkspace();}else if(inBranchesMode()){S.branchView=br;renderBranchesWorkspace();}});
// Workflow buttons live with their tab: clicking one lands on that tab's screen, then acts.
function onBranchesTab(fn){if(!inBranchesMode())renderBranchesWorkspace();fn();}
function onPrTab(fn){if(!inPrMode())renderPrWorkspace();fn();}
$("newBranch").onclick=()=>onBranchesTab(openCreateBranch);
$("draftCommit").onclick=()=>onBranchesTab(openDraftCommit);
$("branchDiff").onclick=()=>onBranchesTab(showBranchDiff);
$("openPr").onclick=()=>onPrTab(openPrModal);
$("mergePr").onclick=()=>onPrTab(openMergeModal);
function showRecordsEmpty(){$("histCt").textContent="";$("hist").innerHTML=`<div class="ghost-pane"><div class="big">No record selected</div>Its versions will show here.</div>`;$("dTitle").textContent="";$("dActs").innerHTML="";setRecHead(null);$("diff").innerHTML=emptyState("pick","Pick a record","Select a recent entry or a record to inspect its diff. Drift shows recorded against live; a version shows against its parent.",`<span class="ib-k">${kbd("/")} to find a record</span>`);}
function navRecords(){$("navRecordsTab").click();}
$("navRecordsTab").onclick=()=>{setNav("navRecordsTab");if(!S.sel)showRecordsEmpty();else{const rec=S.records.find(r=>r.collection+":"+r.record_id===S.sel);setRecHead(rec,S.sel);}$("find").focus();};
// keyboard: "/" finds a record, "r" refreshes, "g i" style shortcuts stay out of inputs
document.addEventListener("keydown",e=>{
  if(e.metaKey||e.ctrlKey||e.altKey||modalOpen())return;
  const tag=(e.target&&e.target.tagName)||"";if(/INPUT|TEXTAREA|SELECT/.test(tag))return;
  if(e.key==="/"){e.preventDefault();if(!document.querySelector(".app").classList.contains("activity-mode")&&!inPrMode()&&!inBranchesMode()){$("find").focus();}else{$("navRecordsTab").click();}}
  else if(e.key==="r"){softRefresh(true);}
  else if((e.key==="j"||e.key==="k")&&!inPrMode()&&!inBranchesMode()){
    // j/k walk the drifted records; from the Inbox, j starts the review
    if(inActivityMode()){const q=driftKeys();if(q.length)selectRecord(e.key==="j"?q[0]:q[q.length-1]);}
    else if(S.sel&&driftKeys().includes(S.sel))stepDrift(e.key==="j"?1:-1);}
});
$("navBranches").onclick=()=>renderBranchesWorkspace();
$("navHistoryTab").onclick=()=>{S.sel=null;renderTree();renderRecentHistory();};
$("navPr").onclick=()=>renderPrWorkspace();
loadState();
</script>
</body>
</html>
"""
