import os
import subprocess
import json
import shlex
import requests
from flask import Flask, request, jsonify
from datetime import datetime
import shutil
from bs4 import BeautifulSoup
from pathlib import Path

import logging
log = logging.getLogger('werkzeug')
log.setLevel(logging.ERROR)

app = Flask(__name__)


def term_width():
    try: return shutil.get_terminal_size((80, 20)).columns
    except: return 80

def log_sep(title="", char="━"):
    w = term_width()
    if title:
        title = f" {title} "
        half = (w - len(title)) // 2
        print(f"\n{char * half}{title}{char * (w - len(title) - half)}")
    else:
        print(char * w)

def log_agent_msg(text):
    log_sep(" AGENT OUTPUT ", "─")
    print(f"  {text}")
    log_sep()

def log_tool_call(tool_name, args, result):
    log_sep(" TOOL CALL ", "─")
    print(f"  Tool   : {tool_name}")
    for k, v in args.items():
        v_str = str(v)
        if len(v_str) > 200:
            v_str = v_str[:200] + "..."
        print(f"     {k:<8}: {v_str}")
    print(f"  ── Result ──")
    result_str = str(result)
    if len(result_str) > 500:
        result_str = result_str[:500] + "..."
    for line in result_str.splitlines():
        print(f"  {line}")
    log_sep()

def log_context_limit():
    log_sep(" CONTEXT LIMIT REACHED ", "═")


TOOLS = [
    {"type":"function","function":{"name":"read_file","description":"Read the full contents of a file at the given path (relative to working directory).","parameters":{"type":"object","properties":{"path":{"type":"string"}},"required":["path"]}}},
    {"type":"function","function":{"name":"write_file","description":"Write (or overwrite) a file at the given path with the provided content.","parameters":{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string"}},"required":["path","content"]}}},
    {"type":"function","function":{"name":"edit_file","description":"Replace the FIRST occurrence of old_str with new_str in the file. old_str must match EXACTLY.","parameters":{"type":"object","properties":{"path":{"type":"string"},"old_str":{"type":"string"},"new_str":{"type":"string"}},"required":["path","old_str","new_str"]}}},
    {"type":"function","function":{"name":"list_dir","description":"List files and directories in working dir or a subdirectory.","parameters":{"type":"object","properties":{"subpath":{"type":"string","default":""}},"required":[]}}},
    {"type":"function","function":{"name":"run_command","description":"Run any shell command in the working directory.","parameters":{"type":"object","properties":{"command":{"type":"string"}},"required":["command"]}}},
    {"type":"function","function":{"name":"search_code","description":"Search for a regex pattern across files in the workspace (or a subpath). Uses grep via SSH as backend — can search locally or on a remote host.","parameters":{"type":"object","properties":{"pattern":{"type":"string","description":"The regex pattern to search for"},"path":{"type":"string","description":"Optional subdirectory to search in (relative to working dir). Defaults to the whole working directory."},"file_pattern":{"type":"string","description":"Optional file glob pattern to filter (e.g. '*.py', '*.js', '*.go')."},"host":{"type":"string","description":"Optional SSH host to search on remotely (e.g. 'user@server'). If omitted, searches locally."},"remote_path":{"type":"string","description":"Base path on the remote host when using SSH. Defaults to the working directory on remote."}},"required":["pattern"]}}},
]

SYSTEM_PROMPT = """You are juice, an expert AI coding agent with full access to the user's file system and terminal.

You have 6 tools:
1. read_file(path) — read any file. Always do this before editing.
2. write_file(path, content) — create or overwrite a file.
3. edit_file(path, old_str, new_str) — replace exact string in a file. Read file first to get exact text.
4. list_dir(subpath="") — list files/dirs.
5. run_command(command) — run any shell command.
6. search_code(pattern, path="", file_pattern="", host="", remote_path="") — search for regex pattern across files using grep. Supports local and SSH remote search. Use this to find code patterns, function definitions, imports, etc.

Rules:
- Call tools autonomously, no user approval needed.
- Chain tool calls until the task is fully done.
- Only write a final reply when all tool calls are complete.
- Always read files before editing them.
- If a command fails, diagnose and fix automatically.
- Write tests using run_command tool to test for errors or bugs.

Note: The user may provide additional rules in the chat. Follow these rules if provided.
"""


def execute_tool(name, args, working_dir):
    try:
        if name == "read_file":
            p = Path(working_dir) / args["path"]
            if not p.exists(): return f"ERROR: File not found: {args['path']}"
            return p.read_text(encoding="utf-8", errors="replace")

        elif name == "write_file":
            p = Path(working_dir) / args["path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args["content"], encoding="utf-8")
            return f"OK: wrote {len(args['content'])} chars to {args['path']}"

        elif name == "edit_file":
            p = Path(working_dir) / args["path"]
            if not p.exists(): return f"ERROR: File not found: {args['path']}"
            text = p.read_text(encoding="utf-8", errors="replace")
            if args["old_str"] not in text:
                return f"ERROR: old_str not found in {args['path']}. Make sure it matches exactly."
            p.write_text(text.replace(args["old_str"], args["new_str"], 1), encoding="utf-8")
            # Structured diff result for frontend rendering
            old_lines = args["old_str"].rstrip("\n").split("\n")
            new_lines = args["new_str"].rstrip("\n").split("\n")
            diff_parts = []
            max_lines = max(len(old_lines), len(new_lines))
            for i in range(max_lines):
                old_line = old_lines[i] if i < len(old_lines) else ""
                new_line = new_lines[i] if i < len(new_lines) else ""
                if i < len(old_lines) and i < len(new_lines) and old_line == new_line:
                    diff_parts.append(f" {old_line}")
                elif i < len(old_lines):
                    diff_parts.append(f"-{old_line}")
                if i >= len(old_lines):
                    diff_parts.append(f"+{new_line}")
                elif i < len(new_lines) and old_line != new_line:
                    diff_parts.append(f"+{new_line}")
            return f"OK: edited {args['path']}\n─── diff ───\n" + "\n".join(diff_parts) + "\n───────────"

        elif name == "list_dir":
            subpath = args.get("subpath", "") or ""
            base = Path(working_dir) / subpath
            if not base.exists(): return f"ERROR: Path not found: {subpath}"
            lines = [str(base)]
            def walk(path, prefix=""):
                try: entries = sorted(path.iterdir(), key=lambda x: (x.is_file(), x.name))
                except PermissionError: return
                for i, entry in enumerate(entries):
                    conn = "└── " if i == len(entries)-1 else "├── "
                    lines.append(f"{prefix}{conn}{entry.name}{'/' if entry.is_dir() else ''}")
                    if entry.is_dir() and not entry.name.startswith('.'):
                        walk(entry, prefix + ("    " if i == len(entries)-1 else "│   "))
            walk(base)
            return "\n".join(lines)

        elif name == "run_command":
            r = subprocess.run(args["command"], shell=True, cwd=working_dir,
                               capture_output=True, text=True, timeout=30)
            out = []
            if r.stdout: out.append(f"STDOUT:\n{r.stdout}")
            if r.stderr: out.append(f"STDERR:\n{r.stderr}")
            out.append(f"EXIT CODE: {r.returncode}")
            return "\n".join(out) or "(no output)"

        elif name == "search_code":
            pattern = args["pattern"]
            search_path = args.get("path", "")
            file_pattern = args.get("file_pattern", "")
            host = args.get("host", "").strip()
            remote_path = args.get("remote_path", "").strip()

            # Build the base path
            if search_path:
                base_path = str(Path(working_dir) / search_path)
            else:
                base_path = working_dir

            # Build grep command
            # -r recursive, -n show line numbers, -I skip binary, --no-messages suppress permission errors
            grep_cmd = f"grep -rnI --no-messages"
            if file_pattern:
                grep_cmd += f" --include={shlex.quote(file_pattern)}"
            # Escape the pattern and path for shell safety
            grep_cmd += f" -e {shlex.quote(pattern)} -- {shlex.quote(base_path)}"
            # Limit output to 200 lines to avoid flooding context
            grep_cmd += " | head -200"

            if host:
                # SSH remote execution
                remote_dir = remote_path if remote_path else base_path
                ssh_cmd = f"grep -rnI --no-messages"
                if file_pattern:
                    ssh_cmd += f" --include={shlex.quote(file_pattern)}"
                ssh_cmd += f" -e {shlex.quote(pattern)} -- {shlex.quote(remote_dir)}"
                ssh_cmd += " | head -200"
                full_cmd = f"ssh -o StrictHostKeyChecking=no {shlex.quote(host)} {shlex.quote(ssh_cmd)}"
                r = subprocess.run(full_cmd, shell=True, capture_output=True, text=True, timeout=60)
            else:
                r = subprocess.run(grep_cmd, shell=True, capture_output=True, text=True, timeout=60)

            out_parts = []
            if r.stdout:
                lines = r.stdout.rstrip("\n").split("\n")
                out_parts.append(f"Found {len(lines)} match(es):")
                out_parts.append(f"───────")
                for line in lines:
                    out_parts.append(f"  {line}")
            if r.stderr:
                clean_err = r.stderr.strip()
                if clean_err and "Permission denied" not in clean_err:
                    out_parts.append(f"  [stderr: {clean_err}]")
            if not r.stdout and not r.stderr:
                out_parts.append(f"No matches found for pattern: {pattern}")
            if r.returncode != 0 and r.returncode != 1:
                out_parts.append(f"  [exit code: {r.returncode}]")
            return "\n".join(out_parts)

        return f"ERROR: Unknown tool: {name}"
    except subprocess.TimeoutExpired:
        return "ERROR: Command timed out after 30 seconds"
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"


def fetch_url(url):
    try:
        resp = requests.get(url, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script","style","nav","footer","header"]): tag.decompose()
        lines = [l for l in soup.get_text("\n", strip=True).splitlines() if l.strip()]
        return "\n".join(lines[:300])
    except Exception as e:
        return f"[Could not fetch {url}: {e}]"


def call_openrouter(messages, api_key, model):
    resp = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                 "HTTP-Referer": "http://localhost:5000", "X-Title": "AI Coding Agent"},
        json={"model": model, "messages": messages, "tools": TOOLS, "tool_choice": "auto"},
        timeout=120
    )
    resp.raise_for_status()
    return resp.json()


HISTORY_DIRNAME = ".juice"
PRESET_FILENAME = ".juiceconfig"

def history_path(working_dir, session_id=None):
    d = Path(working_dir) / HISTORY_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    if session_id:
        return d / f"{session_id}.json"
    return d

def list_sessions(working_dir):
    d = history_path(working_dir)
    sessions = []
    if d.exists():
        for f in sorted(d.iterdir()):
            if f.suffix == ".json" and f.stem != "_current":
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                    msg_count = len(data.get("messages", []))
                    summary = ""
                    for m in data.get("messages", []):
                        if m.get("role") == "user":
                            t = str(m.get("content", ""))
                            summary = t[:60] + "..." if len(t) > 60 else t
                            break
                    sessions.append({
                        "id": f.stem,
                        "name": data.get("name", f.stem),
                        "messages": msg_count,
                        "summary": summary,
                        "model": data.get("model", ""),
                        "updated": data.get("updated", "")
                    })
                except: pass
    return sessions

@app.route("/api/sessions/list", methods=["POST"])
def api_list_sessions():
    wdir = request.json.get("working_dir", "").strip()
    return jsonify({"sessions": list_sessions(wdir)})

@app.route("/api/sessions/save", methods=["POST"])
def api_save_session():
    data = request.json
    wdir = data.get("working_dir", "").strip()
    sid  = data.get("session_id", "").strip() or datetime.now().strftime("%Y%m%d_%H%M%S")
    messages = data.get("messages", [])
    model = data.get("model", "")
    name  = data.get("name", sid)
    p = history_path(wdir, sid)
    p.write_text(json.dumps({
        "id": sid, "name": name, "model": model,
        "messages": messages,
        "updated": datetime.now().strftime("%Y-%m-%d %H:%M")
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    return jsonify({"ok": True, "session_id": sid})

@app.route("/api/sessions/load", methods=["POST"])
def api_load_session():
    wdir = request.json.get("working_dir", "").strip()
    sid  = request.json.get("session_id", "").strip()
    p = history_path(wdir, sid)
    if not p.exists():
        return jsonify({"ok": False, "error": "Session not found"})
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return jsonify({"ok": True, "session": data})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)})

@app.route("/api/sessions/delete", methods=["POST"])
def api_delete_session():
    wdir = request.json.get("working_dir", "").strip()
    sid  = request.json.get("session_id", "").strip()
    p = history_path(wdir, sid)
    if p.exists():
        p.unlink()
    return jsonify({"ok": True})


@app.route("/logo.png")
def serve_logo():
    logo_path = Path(__file__).parent / "logo.png"
    if logo_path.exists():
        from flask import send_file
        return send_file(str(logo_path), mimetype="image/png")
    return "", 404

@app.route("/")
def index():
    try:
        return (Path(__file__).parent / "UI.html").read_text(encoding="utf-8")
    except:
        return HTML

@app.route("/api/validate-dir", methods=["POST"])
def validate_dir():
    path = request.json.get("path","").strip()
    if not path: return jsonify({"ok":False,"error":"Path is empty"})
    p = Path(path).expanduser()
    if not p.exists(): return jsonify({"ok":False,"error":f"Does not exist: {path}"})
    if not p.is_dir(): return jsonify({"ok":False,"error":f"Not a directory: {path}"})
    return jsonify({"ok":True,"resolved":str(p.resolve())})

@app.route("/api/list-files", methods=["POST"])
def api_list_files():
    path = request.json.get("path","").strip()
    base = Path(path).expanduser() if path else None
    if not base or not base.exists() or not base.is_dir():
        return jsonify({"files":[],"dirs":[]})
    files, dirs = [], []
    try:
        for entry in sorted(base.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower())):
            name = entry.name
            if name.startswith("."):  # skip hidden
                continue
            if entry.is_dir():
                dirs.append(name)
            else:
                files.append(name)
    except PermissionError:
        pass
    return jsonify({"files":files,"dirs":dirs})

@app.route("/api/fetch-url", methods=["POST"])
def api_fetch_url():
    return jsonify({"content": fetch_url(request.json.get("url",""))})

@app.route("/api/preset/save", methods=["POST"])
def api_preset_save():
    data = request.json
    wdir = data.get("working_dir","").strip()
    if not wdir:
        return jsonify({"ok":False,"error":"Missing working_dir"})
    cfg = {
        "api_key": data.get("api_key",""),
        "model": data.get("model",""),
        "rules_extra": data.get("rules_extra",""),
        "working_dir": wdir
    }
    p = Path(wdir) / PRESET_FILENAME
    p.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    return jsonify({"ok":True})

@app.route("/api/preset/load", methods=["POST"])
def api_preset_load():
    wdir = request.json.get("working_dir","").strip()
    if not wdir:
        return jsonify({"ok":False,"error":"Missing working_dir"})
    p = Path(wdir) / PRESET_FILENAME
    if not p.exists():
        return jsonify({"ok":False,"error":"No preset file found"})
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return jsonify({"ok":True,"preset":data})
    except Exception as e:
        return jsonify({"ok":False,"error":str(e)})

@app.route("/api/chat", methods=["POST"])
def chat():
    data = request.json
    api_key = data.get("api_key","").strip()
    model   = data.get("model","").strip()
    wdir    = data.get("working_dir","").strip()
    msgs    = data.get("messages",[])
    rules   = data.get("rules_extra","").strip()
    if not api_key or not model or not wdir:
        return jsonify({"error":"Missing api_key, model, or working_dir"}), 400

    system_content = SYSTEM_PROMPT
    if rules:
        system_content += f"\n\n## User-defined rules\n{rules}\n"
    api_msgs = [{"role":"system","content":system_content}] + msgs
    tool_log = []

    if msgs:
        last = msgs[-1]
        if last.get("role") == "user":
            user_text = str(last.get("content", ""))
            if len(user_text) > 300:
                user_text = user_text[:300] + "..."
            log_sep(f" USER MESSAGE ", "─")
            print(f"  {user_text}")
            log_sep()

    while True:
        try:
            resp = call_openrouter(api_msgs, api_key, model)
        except requests.HTTPError as e:
            return jsonify({"error": f"OpenRouter error: {e.response.text}"}), 502
        except Exception as e:
            return jsonify({"error": str(e)}), 500

        choice = resp["choices"][0]
        msg    = choice["message"]

        if msg.get("content"):
            log_agent_msg(msg["content"])

        if choice.get("finish_reason") == "length":
            log_context_limit()
            return jsonify({"context_limit":True,"tool_calls_log":tool_log,"assistant_message":msg})

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            return jsonify({"assistant_message":msg,"tool_calls_log":tool_log,"context_limit":False})

        api_msgs.append(msg)
        tool_results = []
        for tc in tool_calls:
            fn  = tc["function"]["name"]
            try: args = json.loads(tc["function"]["arguments"])
            except: args = {}
            result = execute_tool(fn, args, wdir)
            log_tool_call(fn, args, result)
            tool_log.append({"tool":fn,"args":args,"result":result})
            tool_results.append({"role":"tool","tool_call_id":tc["id"],"content":result})
        api_msgs.extend(tool_results)


from flask import Response as FlaskResponse

def call_openrouter_stream(messages, api_key, model):
    resp = requests.post(
        "https://openrouter.ai/api/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                 "HTTP-Referer": "http://localhost:5000", "X-Title": "AI Coding Agent"},
        json={"model": model, "messages": messages, "tools": TOOLS, "tool_choice": "auto", "stream": True},
        timeout=120, stream=True
    )
    resp.raise_for_status()
    return resp


def sse_stream(api_key, model, wdir, msgs, rules_extra=""):
    """Generator that yields SSE events for streaming chat with tool calls."""
    system_content = SYSTEM_PROMPT
    if rules_extra:
        system_content += f"\n\n## User-defined rules\n{rules_extra}\n"
    api_msgs = [{"role":"system","content":system_content}] + msgs
    tool_results_buffer = []
    context_limit = False

    while True:
        try:
            stream_resp = call_openrouter_stream(api_msgs, api_key, model)
        except Exception as e:
            yield f"event: error\ndata: {json.dumps({'error': str(e)})}\n\n"
            return

        assistant_content = ""
        tool_calls = {}  # index -> {"id": ..., "function": {"name": ..., "arguments": ...}}

        for line in stream_resp.iter_lines(decode_unicode=True):
            if not line or line.startswith(":") or line == "data: [DONE]":
                continue
            if line.startswith("data: "):
                try:
                    data = json.loads(line[6:])
                except json.JSONDecodeError:
                    continue

                choices = data.get("choices", [])
                if not choices:
                    continue
                delta = choices[0].get("delta", {})

                # Text content
                content = delta.get("content", "")
                if content:
                    assistant_content += content
                    yield f"event: text_delta\ndata: {json.dumps({'text': content})}\n\n"

                # Tool calls
                tc_delta = delta.get("tool_calls", [])
                if tc_delta:
                    for tc in tc_delta:
                        idx = tc.get("index", 0)
                        if idx not in tool_calls:
                            tool_calls[idx] = {"id": "", "function": {"name": "", "arguments": ""}}
                            yield f"event: tool_start\ndata: {json.dumps({'index': idx})}\n\n"
                        if tc.get("id"):
                            tool_calls[idx]["id"] = tc["id"]
                        if tc.get("function"):
                            fn = tc["function"]
                            if fn.get("name"):
                                tool_calls[idx]["function"]["name"] += fn["name"]
                            if fn.get("arguments"):
                                tool_calls[idx]["function"]["arguments"] += fn["arguments"]

                finish_reason = choices[0].get("finish_reason")
                if finish_reason == "length":
                    context_limit = True
                elif finish_reason == "tool_calls":
                    # Flush tool call names so frontend can show them
                    for idx, tc in tool_calls.items():
                        try:
                            args = json.loads(tc["function"]["arguments"])
                        except:
                            args = {}
                        yield f"event: tool_info\ndata: {json.dumps({'index': idx, 'tool': tc['function']['name'], 'args': args})}\n\n"

        if not tool_calls:
            # No tool calls — we're done
            yield f"event: done\ndata: {json.dumps({'context_limit': context_limit, 'content': assistant_content})}\n\n"
            return

        # Execute tool calls
        if assistant_content:
            log_agent_msg(assistant_content)

        # Build assistant message for the API
        assistant_msg = {"role": "assistant", "content": assistant_content if assistant_content else None}
        if tool_calls:
            tc_list = []
            for idx in sorted(tool_calls.keys()):
                tc = tool_calls[idx]
                tc_list.append({
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["function"]["name"],
                        "arguments": tc["function"]["arguments"]
                    }
                })
            assistant_msg["tool_calls"] = tc_list

        api_msgs.append(assistant_msg)

        # Execute each tool and yield results
        tool_results = []
        for idx in sorted(tool_calls.keys()):
            fn_name = tool_calls[idx]["function"]["name"]
            try:
                args = json.loads(tool_calls[idx]["function"]["arguments"])
            except:
                args = {}
            result = execute_tool(fn_name, args, wdir)
            log_tool_call(fn_name, args, result)
            tool_results.append({"role": "tool", "tool_call_id": tool_calls[idx]["id"], "content": result})
            yield f"event: tool_result\ndata: {json.dumps({'index': idx, 'tool': fn_name, 'result': result})}\n\n"

        api_msgs.extend(tool_results)
        if context_limit:
            yield f"event: done\ndata: {json.dumps({'context_limit': True, 'content': assistant_content})}\n\n"
            return

        # Reset for next turn
        tool_calls = {}
        assistant_content = ""
        context_limit = False
        # Loop continues for next tool call round


@app.route("/api/chat/stream", methods=["POST"])
def chat_stream():
    data = request.json
    api_key = data.get("api_key","").strip()
    model   = data.get("model","").strip()
    wdir    = data.get("working_dir","").strip()
    msgs    = data.get("messages",[])
    rules   = data.get("rules_extra","").strip()
    if not api_key or not model or not wdir:
        return jsonify({"error":"Missing api_key, model, or working_dir"}), 400

    if msgs:
        last = msgs[-1]
        if last.get("role") == "user":
            user_text = str(last.get("content", ""))
            if len(user_text) > 300:
                user_text = user_text[:300] + "..."
            log_sep(f" USER MESSAGE ", "─")
            print(f"  {user_text}")
            log_sep()

    return FlaskResponse(
        sse_stream(api_key, model, wdir, msgs, rules),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
    )


HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>Juice</title>
<link href="https://fonts.googleapis.com/css2?family=Amatic+SC:wght@400;700&family=DM+Mono:wght@300;400&family=Quicksand:wght@400;500;600&family=Caveat:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{
  --o:#c45d00;
  --o-light:#f5e6d3;
  --o-mid:#e8a165;
  --o-pale:#fdf6ee;
  --o-border:rgba(196,93,0,0.18);
  --o-border-strong:rgba(196,93,0,0.35);
  --text:#1a0e00;
  --text2:rgba(26,14,0,0.5);
  --text3:rgba(26,14,0,0.28);
  --heading:'Amatic SC',cursive;
  --serif:'Quicksand',sans-serif;
  --mono:'DM Mono',monospace;
  --hand:'Caveat',cursive;
}
html,body{height:100%;font-family:var(--mono);font-size:13px;line-height:1.6;color:var(--text);background:var(--o-pale)}
body{overflow:hidden}

.gl{
  backdrop-filter:blur(24px) saturate(160%);
  -webkit-backdrop-filter:blur(24px) saturate(160%);
  background:rgba(255,255,255,0.55);
  border:1px solid var(--o-border);
  box-shadow:inset 0 1px 0 rgba(255,255,255,0.9),0 2px 16px rgba(196,93,0,0.07);
}

.screen{display:none;height:100vh}
.screen.active{display:flex}

body::before{
  content:'';position:fixed;inset:0;
  background:
    radial-gradient(ellipse 70% 60% at 15% 20%,rgba(229,140,60,0.22) 0%,transparent 65%),
    radial-gradient(ellipse 55% 55% at 85% 75%,rgba(196,93,0,0.14) 0%,transparent 60%),
    radial-gradient(ellipse 40% 40% at 60% 5%,rgba(245,230,211,0.6) 0%,transparent 55%);
  z-index:0;pointer-events:none;
}

#setup-screen{align-items:center;justify-content:center;flex-direction:column;gap:32px;position:relative;z-index:1}

.headline{text-align:center}
.headline h1{font-family:var(--heading);font-size:clamp(2.5rem,6vw,4.5rem);font-weight:700;letter-spacing:0.06em;color:var(--text);line-height:1.1}
.headline h1 em{color:var(--o);font-style:italic}
.headline p{font-size:13px;color:var(--text2);margin-top:6px;letter-spacing:0.06em;font-family:var(--heading);font-weight:400}

.card{
  width:100%;max-width:420px;
  border-radius:20px;
  padding:32px 32px 28px;
  position:relative;z-index:2;
}

.card-head{display:flex;align-items:center;gap:10px;margin-bottom:24px;padding-bottom:16px;border-bottom:1px solid var(--o-border)}
.mark{width:28px;height:28px;background:var(--o);border-radius:7px;display:flex;align-items:center;justify-content:center;color:#fff;font-family:var(--heading);font-size:18px;font-weight:700;flex-shrink:0}
.card-head h2{font-family:var(--heading);font-size:20px;font-weight:700;color:var(--text);letter-spacing:0.04em}

.fg{margin-bottom:14px}
.fg label{display:block;font-size:10px;letter-spacing:0.08em;color:var(--text3);margin-bottom:5px;text-transform:uppercase}

.field{
  display:flex;align-items:center;gap:0;
  background:rgba(255,255,255,0.7);
  border:1px solid var(--o-border);
  border-radius:10px;
  padding:0 4px 0 12px;
  transition:border-color 0.15s,box-shadow 0.15s;
}
.field:focus-within{border-color:var(--o-border-strong);box-shadow:0 0 0 3px rgba(196,93,0,0.08)}
.field input{flex:1;background:none;border:none;outline:none;color:var(--text);padding:10px 0;font-size:12px;font-family:var(--mono)}
.field input::placeholder{color:var(--text3)}

.btn-sm{background:rgba(196,93,0,0.08);border:1px solid var(--o-border);color:var(--o);border-radius:7px;padding:6px 11px;cursor:pointer;font-size:11px;font-family:var(--mono);white-space:nowrap;transition:all 0.15s;margin:3px}
.btn-sm:hover{background:rgba(196,93,0,0.14);border-color:var(--o-border-strong)}

.hint{display:block;font-size:11px;color:var(--text3);margin-top:4px}
.hint.ok{color:#2d7a3a}.hint.err{color:#c0392b}

.btn-pri{
  width:100%;background:var(--o);border:none;border-radius:10px;
  color:#fff;padding:11px;font-size:12px;font-family:var(--mono);
  cursor:pointer;margin-top:4px;letter-spacing:0.03em;
  transition:all 0.15s;
  box-shadow:0 2px 12px rgba(196,93,0,0.25);
}
.btn-pri:hover:not(:disabled){background:#a04d00;box-shadow:0 4px 18px rgba(196,93,0,0.35)}
.btn-pri:disabled{opacity:0.3;cursor:not-allowed}
.errmsg{color:#c0392b;font-size:11px;margin-top:8px;text-align:center}

#chat-screen{flex-direction:row;position:relative;z-index:1}

.sidebar{
  width:200px;flex-shrink:0;
  border-right:1px solid var(--o-border);
  display:flex;flex-direction:column;
  padding:16px 12px;gap:14px;
  background:rgba(253,246,238,0.6);
  backdrop-filter:blur(20px);
}
.sb-top{display:flex;align-items:center;gap:8px;padding-bottom:12px;border-bottom:1px solid var(--o-border)}
.sb-mark{width:24px;height:24px;background:var(--o);border-radius:6px;display:flex;align-items:center;justify-content:center;color:#fff;font-family:var(--heading);font-size:16px;font-weight:700;flex-shrink:0}
.sb-title{font-family:var(--heading);font-size:18px;font-weight:700;color:var(--text);letter-spacing:0.04em}

.lbl{font-size:9px;letter-spacing:0.08em;color:var(--text3);text-transform:uppercase;display:block;margin-bottom:3px}
.val{font-size:11px;color:var(--text2);word-break:break-all;line-height:1.4}

.chip{background:rgba(196,93,0,0.06);border:1px solid var(--o-border);border-radius:6px;padding:4px 8px;font-size:10px;color:var(--text2);margin-bottom:3px}

.btn-sb{margin-top:auto;background:transparent;border:1px solid var(--o-border);border-radius:8px;color:var(--text2);padding:8px;font-size:11px;cursor:pointer;transition:all 0.15s;font-family:var(--mono)}
.btn-sb:hover{background:rgba(196,93,0,0.07);color:var(--o);border-color:var(--o-border-strong)}

.chat-main{flex:1;display:flex;flex-direction:column;min-width:0;overflow:hidden}

.topbar{padding:13px 22px;border-bottom:1px solid var(--o-border);display:flex;align-items:center;gap:10px;background:rgba(253,246,238,0.5);backdrop-filter:blur(20px)}
.topbar-name{font-family:var(--heading);font-size:18px;font-weight:700;color:var(--text);letter-spacing:0.04em}
.topbar-pill{font-size:10px;background:rgba(196,93,0,0.09);border:1px solid var(--o-border);color:var(--o);border-radius:20px;padding:2px 9px;font-family:var(--mono)}

.msgs{flex:1;overflow-y:auto;padding:22px 24px;display:flex;flex-direction:column;gap:0;scroll-behavior:smooth}
.msgs::-webkit-scrollbar{width:3px}
.msgs::-webkit-scrollbar-thumb{background:var(--o-border-strong);border-radius:2px}

.welcome{padding:18px 20px;border-radius:14px;margin-bottom:16px}
.w-txt{font-size:13px;color:var(--text2);line-height:1.7}
.w-txt strong{color:var(--text);font-weight:400}
.w-eyebrow{font-family:var(--serif);font-size:12px;color:var(--o);font-style:italic;margin-bottom:6px}

kbd{background:rgba(196,93,0,0.07);border:1px solid var(--o-border);border-radius:4px;padding:1px 5px;font-family:var(--mono);font-size:10px;color:var(--text)}

.msg{display:flex;gap:10px;margin-bottom:18px;animation:fu .18s ease}
@keyframes fu{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:none}}

.avatar{width:22px;height:22px;border-radius:6px;display:flex;align-items:center;justify-content:center;font-size:10px;flex-shrink:0;margin-top:2px;font-family:var(--serif);font-style:italic}
.msg.user .avatar{background:var(--o);color:#fff}
.msg.assistant .avatar{background:rgba(196,93,0,0.1);border:1px solid var(--o-border);color:var(--o)}

.mbody{flex:1;min-width:0}
.mrole{font-size:9px;letter-spacing:0.08em;color:var(--text3);text-transform:uppercase;margin-bottom:3px}
.mcontent{font-size:18px;line-height:1.6;color:var(--text);white-space:pre-wrap;word-break:break-word;font-family:var(--hand);font-weight:400}
.mcontent code{background:rgba(196,93,0,0.07);border:1px solid var(--o-border);border-radius:4px;padding:1px 5px;font-size:13px;color:var(--o);font-family:var(--mono)}
.mcontent strong{font-weight:600;color:var(--text)}
.mcontent em{font-weight:500}
.mcontent h1{font-size:22px}.mcontent h2{font-size:18px}.mcontent h3{font-size:16px}
.mcontent ul,.mcontent ol{padding-left:20px;margin:4px 0}
.mcontent li{margin:2px 0}
.mcontent blockquote{border-left:2px solid var(--o-mid);padding-left:12px;color:var(--text2);font-style:italic;margin:6px 0}
.mcontent pre{background:rgba(196,93,0,0.04);border:1px solid var(--o-border);border-radius:8px;padding:10px;overflow-x:auto;margin:6px 0}
.mcontent pre code{background:none;border:none;padding:0;font-size:12px;display:block;white-space:pre}
.mcontent p{margin:4px 0}
.mcontent a{color:var(--o);text-decoration:underline}
.mcontent a:hover{color:#a04d00}
.mcontent hr{border:none;border-top:1px solid var(--o-border);margin:10px 0}
.mcontent table{border-collapse:collapse;margin:6px 0;font-size:12px;width:100%}
.mcontent td,.mcontent th{border:1px solid var(--o-border);padding:4px 8px;text-align:left}
.mcontent th{background:rgba(196,93,0,0.06);font-family:var(--heading);font-size:14px}
.w-eyebrow{font-family:var(--heading);font-size:16px;font-weight:700;color:var(--o);margin-bottom:6px;letter-spacing:0.06em}

.tblock{background:rgba(196,93,0,0.04);border:1px solid var(--o-border);border-left:2px solid var(--o-mid);border-radius:10px;margin:5px 0;overflow:hidden}
.thdr{display:flex;align-items:center;gap:7px;padding:7px 10px;cursor:pointer;font-size:11px;user-select:none;transition:background 0.12s}
.thdr:hover{background:rgba(196,93,0,0.05)}
.tname{color:var(--o);font-weight:400}
.tprev{color:var(--text3);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ttog{color:var(--text3);font-size:10px;transition:transform .18s}
.ttog.open{transform:rotate(180deg)}
.tbody{display:none;padding:8px 10px;border-top:1px solid var(--o-border)}
.tbody.open{display:block}
.tres{font-size:11px;color:var(--text2);white-space:pre-wrap;word-break:break-all;max-height:180px;overflow-y:auto}

.thinking{display:flex;align-items:center;gap:7px;padding:9px 12px;border-radius:10px;font-size:11px;color:var(--text3);margin-bottom:16px}
.dots span{display:inline-block;width:4px;height:4px;background:var(--o-mid);border-radius:50%;margin-right:3px;animation:bk 1.3s infinite}
.dots span:nth-child(2){animation-delay:.15s}.dots span:nth-child(3){animation-delay:.3s}
@keyframes bk{0%,80%,100%{opacity:.2}40%{opacity:1}}

.input-area{padding:10px 20px 18px;border-top:1px solid var(--o-border);background:rgba(253,246,238,0.5);backdrop-filter:blur(20px)}

.hints-row{display:flex;gap:14px;margin-bottom:8px;padding-left:2px}
.hint-btn{font-size:11px;color:var(--text3);background:none;border:none;cursor:pointer;font-family:var(--mono);padding:0;transition:color 0.12s;display:flex;align-items:center;gap:4px}
.hint-btn:hover{color:var(--o)}
.hint-btn b{color:var(--o)}

.att-prev{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:7px}
.achip{display:inline-flex;align-items:center;gap:3px;background:rgba(196,93,0,0.08);border:1px solid var(--o-border);border-radius:6px;padding:2px 7px;font-size:11px;color:var(--o)}
.achip .rm{cursor:pointer;color:var(--text3);font-size:13px;margin-left:2px}
.achip .rm:hover{color:#c0392b}

.ibox{border-radius:16px;padding:12px 12px 8px 16px;display:flex;flex-direction:column;gap:8px;transition:all 0.18s}
.ibox:focus-within{border-color:var(--o-border-strong) !important;box-shadow:0 0 0 3px rgba(196,93,0,0.08),inset 0 1px 0 rgba(255,255,255,0.9) !important;background:rgba(255,255,255,0.7) !important}

.irow{display:flex;align-items:flex-end;gap:9px}
#ci{flex:1;background:none;border:none;outline:none;color:var(--text);font-size:13px;font-family:var(--mono);resize:none;max-height:150px;line-height:1.6}
#ci::placeholder{color:var(--text3)}

.bsend{background:var(--o);border:none;border-radius:9px;width:32px;height:32px;display:flex;align-items:center;justify-content:center;cursor:pointer;flex-shrink:0;transition:all 0.15s;box-shadow:0 2px 8px rgba(196,93,0,0.25)}
.bsend:hover:not(:disabled){background:#a04d00;transform:scale(1.04)}
.bsend:disabled{opacity:.3;cursor:not-allowed}
.bsend svg{width:13px;height:13px;color:#fff}

.ifooter{display:flex;justify-content:flex-end;align-items:center;margin-top:1px}
.htext{font-size:10px;color:var(--text3)}
.twarn{font-size:10px;color:#c07a00;margin-right:auto}
.twarn.hidden{display:none}
.ref-tag{display:inline-flex;align-items:center;gap:3px;background:rgba(196,93,0,0.08);border:1px solid var(--o-border);border-radius:4px;padding:1px 5px;font-size:11px;color:var(--o)}

.sugs{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:4px}
.sug{border-radius:12px;padding:12px 14px;cursor:pointer;text-align:left;border:none;font-family:var(--mono);background:rgba(255,255,255,0.55);border:1px solid var(--o-border);transition:all 0.15s;backdrop-filter:blur(12px)}
.sug:hover{background:rgba(255,255,255,0.8);border-color:var(--o-border-strong);transform:translateY(-1px)}
.sug-t{font-size:12px;color:var(--text);display:block;margin-bottom:1px}
.sug-s{font-size:11px;color:var(--text3);display:block}
</style>
</head>
<body>

<div id="setup-screen" class="screen active">
  <div class="headline">
    <h1>Hello, <em>night owl.</em></h1>
    <p>What are we building tonight?</p>
  </div>
  <div class="card gl">
    <div class="card-head">
      <img src="/logo.png" alt="Juice" class="logo-mark" style="width:28px;height:28px;border-radius:7px;object-fit:cover;flex-shrink:0;box-shadow:0 2px 6px rgba(196,93,0,0.15)">
      <h2>Juice — AI Coding Agent</h2>
    </div>
    <div class="fg">
      <label>Working directory</label>
      <div class="field">
        <input id="idir" type="text" placeholder="/Users/you/project" autocomplete="off" spellcheck="false">
        <button class="btn-sm" id="bval">validate</button>
      </div>
      <span class="hint" id="dstat"></span>
    </div>
    <div class="fg">
      <label>OpenRouter API key</label>
      <div class="field">
        <input id="ikey" type="password" placeholder="sk-or-v1-...">
      </div>
    </div>
    <div class="fg">
      <label>Model ID</label>
      <div class="field">
        <input id="imod" type="text" placeholder="anthropic/claude-sonnet-4-5" autocomplete="off" spellcheck="false">
      </div>
      <span class="hint">Browse at <a href="https://openrouter.ai/models" target="_blank" style="color:var(--o)">openrouter.ai/models</a></span>
    </div>
    <button id="bstart" class="btn-pri" disabled>start session</button>
    <p id="serr" class="errmsg"></p>
  </div>
</div>

<div id="chat-screen" class="screen">
  <div class="sidebar">
    <div class="sb-top">
      <img src="/logo.png" alt="Juice" class="logo-mark" style="width:24px;height:24px;border-radius:6px;object-fit:cover;flex-shrink:0;box-shadow:0 2px 4px rgba(196,93,0,0.12)">
      <span class="sb-title">Juice</span>
    </div>
    <div><span class="lbl">Workspace</span><span class="val" id="sb-dir">—</span></div>
    <div><span class="lbl">Model</span><span class="val" id="sb-mod">—</span></div>
    <div id="session-list" style="flex:1;overflow-y:auto;margin:0 -4px;padding:0 4px">
      <span class="lbl" style="margin-bottom:4px;display:block">Saved Sessions</span>
      <div id="session-items" style="display:flex;flex-direction:column;gap:3px"></div>
      <div id="session-empty" style="font-size:10px;color:var(--text3);padding:6px 0;text-align:center;display:none">no saved sessions</div>
    </div>
    <div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:auto">
      <button class="btn-sb" id="bsave" style="flex:1" title="Save current session">save</button>
      <button class="btn-sb" id="bnew" style="flex:1">+ new</button>
    </div>
  </div>

  <div class="chat-main">
    <div class="topbar">
      <span class="topbar-name">AI Coding Agent</span>
      <span class="topbar-pill" id="sb-cnt2">0 messages</span>
    </div>
    <div id="msgs" class="msgs">
      <div class="welcome gl">
        <div class="w-eyebrow">ready.</div>
        <div class="w-txt"><strong>Ask me to build, edit, run, or analyze your project.</strong><br>Use <kbd>@filename</kbd> to reference a file, or paste a URL.</div>
      </div>
      <div class="sugs" id="sug-cards">
        <button class="sug" onclick="setSug('Write an API endpoint with REST and auth middleware')"><span class="sug-t">write an API endpoint</span><span class="sug-s">REST with auth middleware</span></button>
        <button class="sug" onclick="setSug('Explain WebSockets vs SSE — when to use each?')"><span class="sug-t">learn a concept</span><span class="sug-s">WebSockets vs SSE</span></button>
        <button class="sug" onclick="setSug('Refactor my codebase for better performance')"><span class="sug-t">refactor code</span><span class="sug-s">improve performance</span></button>
        <button class="sug" onclick="setSug('Debug why my tests are failing')"><span class="sug-t">debug tests</span><span class="sug-s">find failing cases</span></button>
      </div>
    </div>
    <div class="input-area">
      <div class="hints-row">
        <button class="hint-btn" onclick="$('ci').value='@';$('ci').focus()"><b>@</b> reference files</button>
        <button class="hint-btn" onclick="$('ci').value='#';$('ci').focus()"><b>#</b> reference webpages</button>
      </div>
      <div id="attprev" class="att-prev"></div>
      <div class="ibox gl" style="background:rgba(255,255,255,0.55)">
        <div class="irow">
          <textarea id="ci" placeholder="How can I help you today?" rows="1"></textarea>
          <button class="bsend" id="bsend">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg>
          </button>
        </div>
        <div class="ifooter">
          <span id="twarn" class="twarn hidden">context trimmed</span>
          <span class="htext">Enter to send . Shift+Enter for newline</span>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
const $=id=>document.getElementById(id);
const state={apiKey:'',model:'',workingDir:'',dirOk:false,messages:[],busy:false,attachments:[],sessionId:''};
let _asTimer=null;let _dirty=false;

function setSug(t){const s=$('sug-cards');if(s)s.style.display='none';$('ci').value=t;$('ci').focus()}
function checkReady(){$('bstart').disabled=!(state.dirOk&&$('ikey').value.trim()&&$('imod').value.trim())}
$('bval').onclick=async()=>{
  const path=$('idir').value.trim();if(!path)return;
  $('dstat').textContent='checking...';$('dstat').className='hint';
  const r=await fetch('/api/validate-dir',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path})});
  const d=await r.json();
  if(d.ok){$('dstat').textContent='OK '+d.resolved;$('dstat').className='hint ok';state.workingDir=d.resolved;state.dirOk=true;$('idir').value=d.resolved}
  else{$('dstat').textContent='ERR '+d.error;$('dstat').className='hint err';state.dirOk=false}
  checkReady();
};
$('idir').addEventListener('keydown',e=>{if(e.key==='Enter'){e.preventDefault();$('bval').click()}});
$('idir').addEventListener('input',()=>{state.dirOk=false;$('dstat').textContent='';$('dstat').className='hint';checkReady()});
$('ikey').addEventListener('input',checkReady);
$('imod').addEventListener('input',checkReady);
$('bstart').onclick=()=>{
  state.apiKey=$('ikey').value.trim();state.model=$('imod').value.trim();
  $('sb-dir').textContent=state.workingDir;$('sb-mod').textContent=state.model;
  $('setup-screen').classList.remove('active');$('chat-screen').classList.add('active');$('ci').focus();
};
$('ci').addEventListener('input',()=>{$('ci').style.height='auto';$('ci').style.height=Math.min($('ci').scrollHeight,150)+'px'});
$('ci').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();if(!state.busy)send()}});
$('bsend').onclick=()=>{if(!state.busy)send()};

function parseRefs(text){
  const ex=new Set(state.attachments.map(a=>a.label));
  for(const m of text.matchAll(/@([\w./\\-]+)/g)){const lbl='@'+m[1];if(!ex.has(lbl)){state.attachments.push({type:'file',label:lbl,path:m[1]});ex.add(lbl)}}
  for(const m of text.matchAll(/https?:\/\/[^\s]+|www\.[^\s]+/g)){const url=m[0].startsWith('www.')?'https://'+m[0]:m[0];if(!ex.has(url)){state.attachments.push({type:'url',label:url,url});ex.add(url)}}
  renderAtts();
}
$('ci').addEventListener('keyup',e=>{if(e.key===' '||e.key==='Enter')parseRefs($('ci').value)});
$('ci').addEventListener('paste',()=>setTimeout(()=>parseRefs($('ci').value),50));
function renderAtts(){
  $('attprev').innerHTML='';
  state.attachments.forEach((a,i)=>{
    const c=document.createElement('div');c.className='achip';
    c.innerHTML=`<span>${a.type==='file'?'[f]':'[u]'} ${esc(a.label)}</span><span class="rm" data-i="${i}">x</span>`;
    $('attprev').appendChild(c);
  });
  $('attprev').querySelectorAll('.rm').forEach(b=>b.onclick=()=>{state.attachments.splice(+b.dataset.i,1);renderAtts()});
}

/* ── Auto-Save Sessions ── */
function markDirty(){_dirty=true;clearTimeout(_asTimer);_asTimer=setTimeout(autoSave,3000)}
function autoSave(){
  if(!_dirty||!state.messages.length||state.busy)return;
  _dirty=false;
  fetch('/api/sessions/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({working_dir:state.workingDir,messages:state.messages,model:state.model,session_id:state.sessionId})})
  .then(r=>r.json()).then(d=>{if(d.ok)state.sessionId=d.session_id;}).catch(()=>{});
}
window.addEventListener('beforeunload',()=>{
  if(_dirty&&state.messages.length){
    try{navigator.sendBeacon('/api/sessions/save',JSON.stringify({working_dir:state.workingDir,messages:state.messages,model:state.model,session_id:state.sessionId}))}catch(e){}
  }
});

/* ── SSE Streaming Chat ── */
async function send(){
  const text=$('ci').value.trim();if(!text&&!state.attachments.length)return;
  const s=$('sug-cards');if(s)s.style.display='none';
  let extra='';
  for(const a of state.attachments){
    if(a.type==='url'){try{const r=await fetch('/api/fetch-url',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({url:a.url})});const d=await r.json();extra+=`\n\n[Content of ${a.url}]\n${d.content}\n`}catch{extra+=`\n\n[Could not fetch ${a.url}]\n`}}
    else{extra+=`\n\n[File reference: ${a.path}] — use read_file("${a.path}") to read it.\n`}
  }
  const content=text+(extra?'\n\n---\n'+extra:'');
  appendUser(text,state.attachments.slice());
  $('ci').value='';$('ci').style.height='auto';state.attachments=[];renderAtts();
  state.messages.push({role:'user',content});updateSb();
  setDisabled(true);$('twarn').classList.add('hidden');
  try{
    await doStreamTurn();
  }finally{
    setDisabled(false);$('ci').focus();
  }
}

async function doStreamTurn(){
  const r=await fetch('/api/chat/stream',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({api_key:state.apiKey,model:state.model,working_dir:state.workingDir,messages:state.messages})});
  if(!r.ok){let e;try{e=(await r.json()).error}catch{e=r.statusText};appendErr(e||'server error');return}
  const reader=r.body.getReader();
  const decoder=new TextDecoder();
  let buf='';
  let contextLimit=false;
  let assistantContent='';
  let msgEl=null;
  let contentEl=null;
  let toolsWrap=null;
  let toolsBody=null;
  let liveTools={};

  function flushLines(){
    while(true){
      const nidx=buf.indexOf('\n');
      if(nidx===-1)break;
      const line=buf.substring(0,nidx).trim();
      buf=buf.substring(nidx+1);
      if(!line)continue;
      if(line.startsWith('event: ')){
        const evt=line.substring(7);
        const dnl=buf.indexOf('\n');
        if(dnl===-1)continue;
        const dline=buf.substring(0,dnl).trim();
        buf=buf.substring(dnl+1);
        if(!dline.startsWith('data: '))continue;
        try{var data=JSON.parse(dline.substring(6))}catch{continue}
        handleEvent(evt,data);
      }
    }
  }

  function handleEvent(evt,data){
    if(evt==='text_delta'){
      if(!msgEl){
        msgEl=document.createElement('div');msgEl.className='msg assistant streaming';
        const inner=`<div class="avatar" style="background:transparent;border:none;box-shadow:none"><img src="/logo.png" alt="J" style="width:22px;height:22px;border-radius:6px;object-fit:cover;display:block"></div><div class="mbody"><div class="mrole">agent</div><div class="mcontent"></div></div>`;
        msgEl.innerHTML=inner;
        contentEl=msgEl.querySelector('.mcontent');
        $('msgs').appendChild(msgEl);scroll();
      }
      assistantContent+=data.text;
      contentEl.innerHTML=fmtSimple(assistantContent);
      scroll();
    }
    else if(evt==='tool_start'){
      const idx=data.index;
      if(!toolsWrap){
        toolsWrap=document.createElement('div');toolsWrap.className='msg assistant';
        toolsWrap.innerHTML=`<div class="avatar" style="background:transparent;border:none;box-shadow:none"><img src="/logo.png" alt="J" style="width:22px;height:22px;border-radius:6px;object-fit:cover;display:block"></div><div class="mbody"><div class="mrole">tool calls</div></div>`;
        toolsBody=toolsWrap.querySelector('.mbody');
        if(msgEl)msgEl.after(toolsWrap);
        else{$('msgs').appendChild(toolsWrap)}
      }
      const tb=document.createElement('div');tb.className='tblock live';
      tb.innerHTML=`<div class="thdr"><span class="tname">⏳ running...</span><span class="tprev"></span><span class="ttog">▾</span></div><div class="tbody"><div class="tres" style="color:var(--text3);font-style:italic">⏳ executing tool...</div></div>`;
      const tname=tb.querySelector('.tname');
      const tprev=tb.querySelector('.tprev');
      const tbody=tb.querySelector('.tbody');
      const tres=tb.querySelector('.tres');
      tb.querySelector('.thdr').onclick=()=>{tbody.classList.toggle('open');tb.querySelector('.ttog').classList.toggle('open')};
      liveTools[idx]={el:tb,tname,tprev,tbody,tres};
      toolsBody.appendChild(tb);scroll();
    }
    else if(evt==='tool_info'){
      const lt=liveTools[data.index];
      if(!lt)return;
      lt.tname.textContent=data.tool;
      const argsStr=Object.entries(data.args||{}).map(([k,v])=>`${k}=${JSON.stringify(String(v).substring(0,35))}`).join(', ');
      lt.tprev.textContent=`(${esc(argsStr||'')})`;
    }
    else if(evt==='tool_result'){
      const lt=liveTools[data.index];
      if(!lt)return;
      lt.el.classList.remove('live');
      lt.tres.style.color='var(--text2)';lt.tres.style.fontStyle='normal';
      lt.tres.textContent=String(data.result);
      scroll();
    }
    else if(evt==='done'){
      contextLimit=data.context_limit||false;
      if(contextLimit)$('twarn').classList.remove('hidden');
      if(!msgEl&&!toolsWrap&&!assistantContent){
        if(data.content)appendAI(data.content);
      }
    }
    else if(evt==='error'){
      appendErr(data.error||'stream error');
    }
  }

  while(true){
    const {done,value}=await reader.read();
    if(done)break;
    buf+=decoder.decode(value,{stream:true});
    flushLines();
  }
  flushLines();

  let finalContent=assistantContent||'';
  let assistantMsg={role:'assistant',content:finalContent};
  state.messages.push(assistantMsg);
  updateSb();
  markDirty();
  if(msgEl)msgEl.classList.remove('streaming');
}

function appendUser(text,atts){
  const d=document.createElement('div');d.className='msg user';
  let h=esc(text);for(const a of atts)h=h.replace(esc(a.label),`<span class="ref-tag">${esc(a.label)}</span>`);
  d.innerHTML=`<div class="avatar">you</div><div class="mbody"><div class="mrole">you</div><div class="mcontent">${h}</div></div>`;
  $('msgs').appendChild(d);scroll();
}
function appendAI(text){
  const d=document.createElement('div');d.className='msg assistant';
  d.innerHTML=`<div class="avatar" style="background:transparent;border:none;box-shadow:none"><img src="/logo.png" alt="J" style="width:22px;height:22px;border-radius:6px;object-fit:cover;display:block"></div><div class="mbody"><div class="mrole">agent</div><div class="mcontent">${fmtSimple(text)}</div></div>`;
  $('msgs').appendChild(d);scroll();
}
function appendErr(text){
  const d=document.createElement('div');d.className='msg assistant';
  d.innerHTML=`<div class="avatar" style="color:#c0392b;border-color:rgba(192,57,43,0.3);background:rgba(192,57,43,0.07)">!</div><div class="mbody"><div class="mrole" style="color:#c0392b">error</div><div class="mcontent" style="color:#c0392b">${esc(text)}</div></div>`;
  $('msgs').appendChild(d);scroll();
}
function esc(s){return String(s).replace(/&/g,'&a'+'mp;').replace(/</g,'&l'+'t;').replace(/>/g,'&g'+'t;').replace(/"/g,'&qu'+'ot;')}
function fmtSimple(t){return esc(t).replace(/`([^`]+)`/g,'<code>$1</code>').replace(/\*\*(.+?)\*\*/g,'<strong>$1</strong>')}
function scroll(){$('msgs').scrollTop=$('msgs').scrollHeight}
function setDisabled(v){state.busy=v;$('ci').disabled=v;$('bsend').disabled=v}
function updateSb(){$('sb-cnt').textContent=state.messages.length;if($('sb-cnt2'))$('sb-cnt2').textContent=state.messages.length+' messages'}

$('bnew').onclick=()=>{
  if(state.busy)return;if(state.messages.length&&!confirm('Clear conversation?'))return;
  state.messages=[];state.attachments=[];state.sessionId='';$('twarn').classList.add('hidden');_dirty=false;
  $('msgs').innerHTML='<div class="welcome gl"><div class="w-eyebrow">ready.</div><div class="w-txt"><strong>New session.</strong> Ready to help.<br>Use <kbd>@filename</kbd> or paste a URL.</div></div>';
  renderAtts();updateSb();$('ci').focus();
};

async function saveSession(){
  if(!state.messages.length){appendErr('Nothing to save');return}
  setDisabled(true);
  const r=await fetch('/api/sessions/save',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({working_dir:state.workingDir,messages:state.messages,model:state.model,session_id:state.sessionId})});
  const d=await r.json();
  setDisabled(false);
  if(d.ok){state.sessionId=d.session_id;listSessions();$('ci').focus();_dirty=false}
  else appendErr('Save failed');
}
$('bsave').onclick=saveSession;

async function listSessions(){
  const r=await fetch('/api/sessions/list',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({working_dir:state.workingDir})});
  const d=await r.json();
  const items=$('session-items');items.innerHTML='';
  if(!d.sessions||!d.sessions.length){$('session-empty').style.display='block';return}
  $('session-empty').style.display='none';
  for(const s of d.sessions){
    const e=document.createElement('div');
    e.style.cssText='cursor:pointer;border-radius:6px;padding:5px 8px;border:1px solid var(--o-border);background:rgba(255,255,255,0.3);transition:all 0.12s;font-size:10px;line-height:1.4';
    e.innerHTML=`<div style="font-weight:400;color:var(--text);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(s.summary||s.name)}</div><div style="color:var(--text3);display:flex;gap:6px"><span>${s.messages} msgs</span><span>${esc(s.model||'')}</span></div>`;
    e.onmouseenter=()=>{e.style.borderColor='var(--o-border-strong)';e.style.background='rgba(255,255,255,0.6)'};
    e.onmouseleave=()=>{e.style.borderColor='var(--o-border)';e.style.background='rgba(255,255,255,0.3)'};
    e.onclick=()=>loadSession(s.id);
    const rm=document.createElement('span');
    rm.textContent='x';rm.style.cssText='float:right;color:var(--text3);cursor:pointer;font-size:13px;margin-left:4px';
    rm.onclick=async(ev)=>{ev.stopPropagation();if(!confirm('Delete session?'))return;await fetch('/api/sessions/delete',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({working_dir:state.workingDir,session_id:s.id})});listSessions()};
    e.querySelector('div:first-child').appendChild(rm);
    items.appendChild(e);
  }
}

function renderHistory(msgs){
  $('msgs').innerHTML='';$('sug-cards')&&($('sug-cards').style.display='none');
  for(const m of msgs){
    if(m.role==='user'){const d=document.createElement('div');d.className='msg user';d.innerHTML='<div class="avatar">you</div><div class="mbody"><div class="mrole">you</div><div class="mcontent">'+esc(typeof m.content==='string'?m.content:JSON.stringify(m.content))+'</div></div>';$('msgs').appendChild(d)}
    else if(m.role==='assistant'){const txt=typeof m.content==='string'?m.content:'';if(txt){const d=document.createElement('div');d.className='msg assistant';d.innerHTML='<div class="avatar" style="background:transparent;border:none;box-shadow:none"><img src="/logo.png" alt="J" style="width:22px;height:22px;border-radius:6px;object-fit:cover;display:block"></div><div class="mbody"><div class="mrole">agent</div><div class="mcontent">'+fmtSimple(txt)+'</div></div>';$('msgs').appendChild(d)}}
  }
  scroll();
}

async function loadSession(sid){
  if(state.busy)return;
  setDisabled(true);
  const r=await fetch('/api/sessions/load',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({working_dir:state.workingDir,session_id:sid})});
  const d=await r.json();
  setDisabled(false);
  if(!d.ok){appendErr('Failed to load session');return}
  state.messages=d.session.messages||[];state.sessionId=sid;_dirty=false;
  renderHistory(state.messages);updateSb();$('ci').focus();
}

const origStart=$('bstart').onclick;
$('bstart').onclick=()=>{origStart.call($('bstart'));listSessions()};

/* ── @autocomplete ── */
const ac={cache:{},highlightIdx:-1,results:[],prefix:'',baseDir:'',pending:false};
function getCursorWord(textarea){
  const val=textarea.value;
  const pos=textarea.selectionStart;
  let start=pos-1;
  while(start>=0&&val[start]!=='@'){
    if(val[start]===' '||val[start]==='\n'||val[start]==='\t'){start=-1;break}
    start--;
  }
  if(start<0||val[start]!=='@')return null;
  const word=val.substring(start+1,pos);
  return {start,word,end:pos};
}
function showLoading(acd){acd.innerHTML='<div class="ac-loading"><span class="ac-spinner"></span>loading...</div>';acd.classList.add('visible')}
function hideAutocomplete(){const acd=$('ac-dropdown');if(acd)acd.classList.remove('visible');ac.highlightIdx=-1;ac.results=[];ac.prefix='';ac.pending=false}
function triggerAutocomplete(){const ci=$('ci');const cw=getCursorWord(ci);if(!cw||!state.workingDir){hideAutocomplete();return}const prefix=cw.word;if(prefix.includes('/')){const parts=prefix.split('/');doAutocomplete(parts.slice(0,-1).join('/'),parts[parts.length-1])}else doAutocomplete('',prefix)}
async function doAutocomplete(subpath,prefix){const acd=$('ac-dropdown');if(!acd)return;const path=state.workingDir+(subpath?'/'+subpath:'');const cacheKey=path;showLoading(acd);ac.prefix=prefix;ac.pending=true;if(!ac.cache[cacheKey]){try{const r=await fetch('/api/list-files',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path})});const d=await r.json();ac.cache[cacheKey]={files:d.files,dirs:d.dirs,subpath}}catch(e){acd.innerHTML='<div class="ac-empty">could not list files</div>';ac.pending=false;return}}if(!ac.pending)return;const data=ac.cache[cacheKey];if(!data){hideAutocomplete();return}const lprefix=prefix.toLowerCase();const matchedFiles=data.files.filter(f=>f.toLowerCase().includes(lprefix));const matchedDirs=data.dirs.filter(d=>d.toLowerCase().includes(lprefix));if(!matchedFiles.length&&!matchedDirs.length){acd.innerHTML='<div class="ac-empty">no matching files</div>';ac.results=[];ac.highlightIdx=-1;return}const results=[];for(const d of matchedDirs)results.push({name:d,type:'dir',subpath:data.subpath});for(const f of matchedFiles)results.push({name:f,type:'file',subpath:data.subpath});ac.results=results;ac.highlightIdx=-1;let html='';const hasDirs=results.some(r=>r.type==='dir');const hasFiles=results.some(r=>r.type==='file');if(hasDirs){html+='<div class="ac-group-label">directories</div>';for(const r of results){if(r.type!=='dir')continue;const pfx=r.subpath?r.subpath+'/':'';html+=`<div class="ac-item" data-name="${r.name}" data-type="dir" data-subpath="${pfx}"><div class="ac-icon dir">📁</div><span class="ac-name">${esc(r.name)}</span><span class="ac-badge">dir</span></div>`}}if(hasFiles){html+='<div class="ac-group-label">files</div>';for(const r of results){if(r.type!=='file')continue;const pfx=r.subpath?r.subpath+'/':'';const ext=r.name.includes('.')?r.name.split('.').pop():'';html+=`<div class="ac-item" data-name="${r.name}" data-type="file" data-subpath="${pfx}"><div class="ac-icon file">📄</div><span class="ac-name">${esc(r.name)}</span>${ext?`<span class="ac-badge">${esc(ext)}</span>`:''}</div>`}}acd.innerHTML=html;acd.classList.add('visible');acd.querySelectorAll('.ac-item').forEach(el=>{el.onclick=()=>selectAutocomplete(el.dataset.name,el.dataset.type,el.dataset.subpath);el.onmouseenter=()=>{acd.querySelectorAll('.ac-item').forEach(e=>e.classList.remove('highlighted'));el.classList.add('highlighted')}})}
function selectAutocomplete(name,type,subpath){const ci=$('ci');const cw=getCursorWord(ci);if(!cw)return;const fullPath=subpath?subpath+name:name;if(type==='dir'){ci.value=ci.value.substring(0,cw.start+1)+fullPath+'/';ci.selectionStart=ci.selectionEnd=cw.start+1+fullPath.length+1;ci.focus();setTimeout(()=>triggerAutocomplete(),10)}else{ci.value=ci.value.substring(0,cw.start+1)+fullPath+' ';ci.selectionStart=ci.selectionEnd=cw.start+1+fullPath.length+1;ci.focus();hideAutocomplete()}ci.style.height='auto';ci.style.height=Math.min(ci.scrollHeight,150)+'px'}
$('ci').addEventListener('keydown',e=>{const acd=$('ac-dropdown');if(!acd||!acd.classList.contains('visible')||!ac.results.length)return;if(e.key==='ArrowDown'){e.preventDefault();if(ac.highlightIdx<ac.results.length-1)ac.highlightIdx++;updateHighlight(acd)}else if(e.key==='ArrowUp'){e.preventDefault();if(ac.highlightIdx>0)ac.highlightIdx--;updateHighlight(acd)}else if(e.key==='Enter'||e.key==='Tab'){if(ac.highlightIdx>=0&&ac.highlightIdx<ac.results.length){e.preventDefault();const r=ac.results[ac.highlightIdx];selectAutocomplete(r.name,r.type,r.subpath||'')}}else if(e.key==='Escape'){e.preventDefault();hideAutocomplete()}});
function updateHighlight(acd){acd.querySelectorAll('.ac-item').forEach((el,i)=>{el.classList.toggle('highlighted',i===ac.highlightIdx);if(i===ac.highlightIdx)el.scrollIntoView({block:'nearest'})})}
$('ci').addEventListener('input',()=>{const cw=getCursorWord($('ci'));if(cw){if(cw.word!==ac.prefix)triggerAutocomplete()}else hideAutocomplete()});
$('ci').addEventListener('blur',()=>setTimeout(hideAutocomplete,200));
document.addEventListener('click',e=>{const acd=$('ac-dropdown');if(acd&&!acd.contains(e.target)&&e.target!==$('ci'))hideAutocomplete()});
</script>
</body>
</html>"""

if __name__ == "__main__":
    log_sep("JUICE — AI Coding Agent", "═")
    print("  Server running at http://localhost:5000")
    print("  Terminal logging enabled — agent output & tool calls shown here")
    log_sep()
    import logging as _logging
    _logging.getLogger('werkzeug').setLevel(_logging.ERROR)
    app.run(debug=True, port=5000, use_reloader=False)