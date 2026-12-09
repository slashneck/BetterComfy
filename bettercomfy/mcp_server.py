"""`BetterComfy.exe --mcp`: the Claude connection (Model Context Protocol, over stdin / stdout). Claude starts it; it
loads no window and no Qt, and passes every request on to the running Better Comfy through its pipe (mcp_bridge.py).
Nothing here goes on the network."""
import json
import sys

PROTOCOL = "2025-11-25"

TOOLS = [
    {"name": "status", "description": "Whether Better Comfy and ComfyUI are running, and how busy the queue is.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_models", "description": "The picture models that can be used, with their family (SDXL, Pony, "
                                           "Illustrious, Flux...). 'default' is the one picked in the app.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "list_loras", "description": "The LoRAs that can be used, with trigger words (put them in the prompt) "
                                          "and what model family each was made for.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "generate_image",
     "description": "Queues pictures. Better Comfy picks steps, sampler, size and quality words for the model by "
                    "itself. Returns a job id: poll job_status until it is done, then view_picture. Pictures you "
                    "make land in their own Agent place, apart from the user's.",
     "inputSchema": {"type": "object", "required": ["prompt"], "properties": {
         "prompt": {"type": "string", "description": "What the picture shows. Tags or sentences, as fits the model."},
         "negative": {"type": "string", "description": "What to avoid (the usual negatives are added by itself)."},
         "model": {"type": "string", "description": "A name from list_models. Empty: the app's default."},
         "loras": {"type": "array", "description": "LoRAs from list_loras.", "items": {"type": "object", "properties": {
             "name": {"type": "string"}, "strength": {"type": "number"}}, "required": ["name"]}},
         "preset": {"type": "string", "enum": ["ultra", "fast", "balanced", "quality", "best"],
                    "description": "Speed against quality. Default balanced."},
         "aspect": {"type": "string", "enum": ["1:1", "4:5", "3:4", "2:3", "9:16", "9:21", "5:4", "4:3", "3:2",
                                               "16:9", "21:9"], "description": "Shape. Default 2:3 (portrait)."},
         "count": {"type": "integer", "minimum": 1, "maximum": 8, "description": "How many pictures. Default 1."},
         "seed": {"type": "integer", "description": "-1 for random."}}}},
    {"name": "job_status", "description": "How a job is going: queued, running (with progress), done or failed, "
                                          "and the ids of the pictures it made.",
     "inputSchema": {"type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}},
    {"name": "list_pictures", "description": "The pictures made through this connection, newest first, with their "
                                             "prompt and settings. The user's own pictures are not visible.",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 200}}}},
    {"name": "view_picture", "description": "Looks at one of the pictures made through this connection.",
     "inputSchema": {"type": "object", "required": ["picture_id"], "properties": {
         "picture_id": {"type": "string"}, "max_size": {"type": "integer", "minimum": 256, "maximum": 1568}}}},
    {"name": "delete_pictures", "description": "Deletes pictures made through this connection (to the Recycle Bin "
                                               "or shredded, as the user set it). The user's favourites stay.",
     "inputSchema": {"type": "object", "required": ["picture_ids"], "properties": {
         "picture_ids": {"type": "array", "items": {"type": "string"}}}}},
]


class _App:
    """The pipe to the running app, opened when first needed and again after it was closed."""

    def __init__(self):
        self.conn = None

    def call(self, tool, args):
        from multiprocessing.connection import Client
        from . import mcp_pipe as B
        for _try in range(2):
            if self.conn is None:
                k = B.key()
                if not k:
                    return {"error": "Better Comfy hasn't set up the Claude connection yet: switch it on in Better "
                                     "Comfy, Settings, Privacy."}
                try:
                    self.conn = Client(B.pipe_name(), family="AF_PIPE", authkey=k)
                except Exception:
                    return {"error": "Better Comfy isn't open, or its Claude connection is switched off. Ask the "
                                     "user to open it (Settings, Privacy, Claude connection)."}
            try:
                self.conn.send({"tool": tool, "args": args})
                return self.conn.recv()
            except (EOFError, OSError):
                self.conn = None              # the app was closed and opened again: once more
        return {"error": "Lost the connection to Better Comfy."}


def _result(res):
    if "error" in res:
        return {"content": [{"type": "text", "text": res["error"]}], "isError": True}
    r = res.get("result")
    if isinstance(r, dict) and "image" in r:
        return {"content": [{"type": "image", "data": r["image"], "mimeType": r.get("mime", "image/jpeg")},
                            {"type": "text", "text": json.dumps(r.get("info") or {}, ensure_ascii=False)}]}
    return {"content": [{"type": "text", "text": json.dumps(r, ensure_ascii=False, indent=1)}],
            "structuredContent": r if isinstance(r, dict) else {"result": r}}


def _icons():
    """The logo, small, inside the answer itself (nothing to fetch)."""
    try:
        import base64
        import io
        from PIL import Image
        from .config import resource
        with Image.open(resource("assets", "icon.png")) as im:
            im = im.convert("RGBA")
            im.thumbnail((64, 64), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "PNG")
        return [{"src": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii"),
                 "mimeType": "image/png", "sizes": ["64x64"]}]
    except Exception:
        return []


def handle(msg, app):
    """One JSON-RPC message in; the answer (or None for a notification)."""
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None                            # notifications (initialized, cancelled...): nothing to say
    if method == "initialize":
        from .config import VERSION
        want = params.get("protocolVersion") or PROTOCOL
        res = {"protocolVersion": want if want <= PROTOCOL else PROTOCOL,
               "capabilities": {"tools": {"listChanged": False}},
               "serverInfo": {"name": "better-comfy", "title": "Better Comfy", "version": VERSION,
                              "icons": _icons()},
               "instructions": "Makes pictures with the user's local ComfyUI through Better Comfy. Use list_models "
                               "and list_loras first, then generate_image, poll job_status, then view_picture. You "
                               "only ever see pictures you made yourself."}
    elif method == "ping":
        res = {}
    elif method == "tools/list":
        res = {"tools": TOOLS}
    elif method == "tools/call":
        name = params.get("name")
        if name not in {t["name"] for t in TOOLS}:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        res = _result(app.call(name, params.get("arguments") or {}))
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Unknown method: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def run():
    inp = sys.stdin.buffer if sys.stdin else None
    out = sys.stdout.buffer if sys.stdout else None
    if inp is None or out is None:
        return 2
    app = _App()
    for line in inp:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Not JSON"}}
        else:
            reply = handle(msg, app) if isinstance(msg, dict) else None
        if reply is not None:
            try:
                out.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
                out.flush()
            except OSError:
                return 1                        # nobody to answer to (Claude went away)
    return 0
