"""The app's side of the Claude connection (MCP). Claude starts `BetterComfy.exe --mcp` (see mcp_server.py), which
passes each request on to this running app through a named pipe on this PC. The pipe only opens with a key that lies
in this Windows account's own app folder, so no other account and nothing on the network can use it.

What Claude can do here is kept narrow on purpose:
- it sees the model and LoRA names (it needs them to make anything),
- it makes pictures, which are marked as the agent's, saved in their own Agent folder and shown in their own place,
- it sees, lists and deletes only those. Your own pictures, their prompts, your collections and the vault don't
  exist for it."""
import base64
import copy
import os
import queue
import threading
import time

from PySide6.QtCore import QBuffer, QIODevice, QObject, Qt, Signal
from PySide6.QtGui import QImage

from .config import cfg
from .mcp_pipe import key, pipe_name


class ToolError(Exception):
    """A message for Claude: what went wrong and what to do instead."""


class Bridge(QObject):
    _call = Signal(object)                    # (tool, args, reply queue): run on the window's thread

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.log = []                           # (time, tool) of this session, for Settings, Privacy
        self._listener = None
        self._stop = False
        self._closed = False
        self._call.connect(self._run, Qt.ConnectionType.QueuedConnection)

    # ---- on / off
    def running(self):
        return self._listener is not None and not self._stop

    def start(self):
        self._stop = False
        if self._listener is not None:
            return
        from multiprocessing.connection import Listener
        try:
            self._listener = Listener(pipe_name(), family="AF_PIPE", authkey=key(create=True))
        except OSError:
            self._listener = None             # another Better Comfy of this account has it
            return
        threading.Thread(target=self._accept, args=(self._listener,), daemon=True).start()

    def stop(self):
        """Switched off or the panic key: every request is refused from now on (a pipe that was open stays reserved
        by Windows until the app closes, so it isn't closed here)."""
        self._stop = True

    def close(self):
        """The app closes."""
        self._stop = self._closed = True
        lst, self._listener = self._listener, None
        if lst is not None:
            try:
                lst.close()
            except OSError:
                pass

    def _accept(self, lst):
        while not self._closed:
            try:
                conn = lst.accept()
            except Exception:                  # closed, or a caller without the key
                if self._closed:
                    return
                time.sleep(0.2)
                continue
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            while not self._closed:
                try:
                    req = conn.recv()
                except (EOFError, OSError):
                    return
                if not isinstance(req, dict):
                    continue
                q = queue.Queue()
                self._call.emit((str(req.get("tool") or ""), req.get("args") or {}, q))
                try:
                    res = q.get(timeout=120)
                except queue.Empty:
                    res = {"error": "Better Comfy didn't answer in time."}
                conn.send(res)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _run(self, call):
        tool, args, q = call
        if self._stop or not cfg.get("mcp_on"):
            q.put({"error": "The Claude connection is switched off in Better Comfy (Settings, Privacy)."})
            return
        self.log.append((time.time(), tool))
        del self.log[:-500]
        fn = getattr(self, "t_" + tool, None)
        try:
            if fn is None:
                raise ToolError(f"Unknown tool: {tool}")
            q.put({"result": fn(**args) if isinstance(args, dict) else fn()})
        except ToolError as e:
            q.put({"error": str(e)})
        except TypeError as e:
            q.put({"error": f"Wrong arguments: {e}"})
        except Exception as e:                 # never take the app down for a request
            q.put({"error": f"Something went wrong: {e.__class__.__name__}"})

    # ---- the agent's own pictures
    def _agent_entries(self):
        return [e for e in reversed(self.app.history.items) if e.get("agent")]

    def _agent(self, eid):
        e = self.app.history.get(str(eid))
        if not e or not e.get("agent"):
            raise ToolError(f"No picture of yours with the id {eid}. Only pictures made through this connection "
                            "can be seen or changed.")
        return e

    @staticmethod
    def _brief(e):
        return {"id": e["id"], "kind": e.get("kind"), "created": e.get("created"), "prompt": e.get("prompt", ""),
                "negative": e.get("negative", ""), "model": e.get("model"), "loras": e.get("loras") or [],
                "seed": e.get("seed"), "width": e.get("w"), "height": e.get("h"), "favourite": bool(e.get("fav")),
                "file_name": os.path.basename(e.get("file") or "")}

    # ---- tools
    def t_status(self):
        link, q = self.app.link, self.app.queue
        mine = [j for j in q.jobs if (j.get("params") or {}).get("agent")]
        return {"comfyui_running": bool(link.running()),
                "jobs_waiting": sum(1 for j in q.jobs if j["status"] in ("queued", "running")),
                "your_jobs_waiting": sum(1 for j in mine if j["status"] in ("queued", "running")),
                "your_pictures": len(self._agent_entries())}

    def t_list_models(self):
        from . import workflows as W
        out = []
        for name, src, kind in self.app.link.picture_models():
            fam = W.family_of({"ckpt": name, "model_src": src, "family": "auto"}, kind)
            out.append({"name": name, "family": W.FAMILIES.get(fam, {}).get("name", fam)})
        if not out:
            raise ToolError("No picture models found. Is ComfyUI set up in Better Comfy?")
        return {"models": out, "default": self.app.pages["image"].p.get("ckpt") or out[0]["name"]}

    def t_list_loras(self):
        from . import loras as L
        out = []
        for name in self.app.link.lists.get("loras") or []:
            n = L.notes(name)
            out.append({"name": name, "trigger_words": L.triggers(name), "made_for": n.get("made_for") or "",
                        "strength": n.get("strength") or 1.0})
        return {"loras": out}

    def t_generate_image(self, prompt, negative="", model="", loras=None, preset="balanced", aspect="2:3", count=1,
                         seed=-1):
        from . import workflows as W
        prompt = str(prompt or "").strip()
        if not prompt:
            raise ToolError("Give a prompt: what the picture should show.")
        models = {name: (src, kind) for name, src, kind in self.app.link.picture_models()}
        model = model or self.app.pages["image"].p.get("ckpt") or next(iter(models), "")
        if model not in models:
            raise ToolError(f"Unknown model '{model}'. Use list_models for the names.")
        if preset not in W.IMAGE_PRESET:
            raise ToolError(f"Unknown preset '{preset}'. Pick one of: {', '.join(W.IMAGE_PRESET)}.")
        if aspect not in W.ASPECT:
            raise ToolError(f"Unknown aspect '{aspect}'. Pick one of: {', '.join(W.ASPECT)}.")
        have = set(self.app.link.lists.get("loras") or [])
        los = []
        for lo in loras or []:
            name = lo.get("name") if isinstance(lo, dict) else str(lo)
            if name not in have:
                raise ToolError(f"Unknown LoRA '{name}'. Use list_loras for the names.")
            los.append({"file": name, "strength": float((lo.get("strength") if isinstance(lo, dict) else None) or 1.0),
                        "on": True})
        count = max(1, min(8, int(count)))
        p = copy.deepcopy(W.IMAGE_DEFAULT)
        p.update(prompt=prompt, negative=str(negative or ""), ckpt=model, model_src=models[model][0], loras=los,
                 preset=preset, aspect=aspect, count=count, seed=int(seed), agent=True)
        fam = W.family_of(p, models[model][1])
        miss = W.engine_parts(fam, p, self.app.link.lists or {})[3]
        if miss:
            raise ToolError(f"This model needs its {' and '.join(miss)}, which aren't there yet. Pick another model.")
        before = {j["id"] for j in self.app.queue.jobs}
        self.app._queue_image(p, "Claude: " + prompt.replace("\n", " ")[:62])
        job = next((j for j in reversed(self.app.queue.jobs) if j["id"] not in before), None)
        if job is None:
            raise ToolError("The job couldn't be queued.")
        return {"job_id": job["id"], "pictures": count,
                "note": "Queued. Ask job_status with this id; the pictures appear in list_pictures when done."}

    def t_job_status(self, job_id):
        j = self.app.queue.job(str(job_id))
        if j is None or not (j.get("params") or {}).get("agent"):
            raise ToolError(f"No job of yours with the id {job_id}.")
        ids = [x for x in j.get("outputs") or [] if (self.app.history.get(x) or {}).get("agent")]
        return {"status": j["status"], "progress": round(float(j.get("progress") or 0), 2), "step": j.get("text") or "",
                "error": j.get("error") or "", "picture_ids": ids}

    def t_list_pictures(self, limit=20):
        items = self._agent_entries()[:max(1, min(200, int(limit)))]
        return {"pictures": [self._brief(e) for e in items], "total": len(self._agent_entries())}

    def t_view_picture(self, picture_id, max_size=1024):
        e = self._agent(picture_id)
        if e.get("kind") != "image":
            raise ToolError("Only pictures can be viewed.")
        img = QImage(e["file"])
        if img.isNull():
            raise ToolError("Its file is gone.")
        side = max(256, min(1568, int(max_size)))
        if max(img.width(), img.height()) > side:
            img = img.scaled(side, side, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        img.save(buf, "JPEG", 90)
        return {"image": base64.b64encode(bytes(buf.data())).decode("ascii"), "mime": "image/jpeg",
                "info": self._brief(e)}

    def t_delete_pictures(self, picture_ids):
        entries = [self._agent(i) for i in picture_ids or []]
        if not entries:
            raise ToolError("Name the pictures to delete (their ids).")
        kept = [e["id"] for e in entries if e.get("fav")]
        self.app.delete_entries([e for e in entries if not e.get("fav")], ask=False)
        return {"deleted": [e["id"] for e in entries if not e.get("fav")], "kept_favourites": kept}
