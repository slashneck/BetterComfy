"""Everything made with Better Comfy (the gallery): one JSON line per picture / video, with its settings. Changes
(favourite, marked, collections) are added as small patch lines; deleting rewrites the file when files are shredded,
so no prompt of a deleted picture stays behind."""
import json
import os
import threading
import time
import uuid

from PySide6.QtCore import QObject, Signal

from .config import BASE

_FILE = os.path.join(BASE, "history.jsonl")
_COLS = os.path.join(BASE, "collections.json")


class History(QObject):
    added = Signal(dict)
    removed = Signal(str)
    updated = Signal(str)
    changed = Signal()                  # collections changed
    reloaded = Signal()                 # a drive was plugged in or out: what shows changed
    restored = Signal()                 # entries came back (Undo)
    _bg_removed = Signal(list)

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self.items = []
        self.offline = []               # on a drive that is not plugged in: kept, not shown
        self._by_id = {}
        self._was_at = {}               # where something taken out for a moment was (Undo)
        self.collections = []           # [{"id", "name", "smart": None | {filters}}]
        self._load()
        self._load_cols()

    # ---- file
    def _load(self):
        items = {}
        order = []
        try:
            with open(_FILE, "r", encoding="utf-8") as fh:
                for ln in fh:
                    ln = ln.strip()
                    if not ln:
                        continue
                    try:
                        e = json.loads(ln)
                    except ValueError:
                        continue
                    if not isinstance(e, dict):
                        continue
                    eid = e.get("id")
                    if e.get("_deleted"):
                        items.pop(eid, None)
                    elif "_patch" in e:
                        if eid in items:
                            items[eid].update(e["_patch"])
                    elif e.get("file") or e.get("store"):
                        if eid not in items:
                            order.append(eid)
                        items[eid] = e
        except OSError:
            pass
        # what lies on a drive waits until the drives were looked at (refresh_stores); the rest must exist
        self.offline = [items[i] for i in order if i in items and items[i].get("store")]
        self.items = [items[i] for i in order if i in items and not items[i].get("store") and
                      os.path.isfile(items[i].get("file", ""))]
        self._by_id = {e["id"]: e for e in self.items}

    def refresh_stores(self):
        """Drives plugged in or out: what is on them shows or hides (nothing is forgotten)."""
        from . import stores
        changed = False
        with self._lock:
            show, hide = [], []
            for e in self.items + self.offline:
                sid = e.get("store")
                r = stores.root(sid) if sid else None
                if sid and not (r and os.path.isfile(os.path.join(r, e.get("rel") or ""))):
                    hide.append(e)
                    continue
                if sid:
                    f = os.path.join(r, e["rel"])
                    th = os.path.join(r, e["thumb_rel"]) if e.get("thumb_rel") else None
                    if e.get("file") != f or e.get("thumb") != th:
                        e["file"], e["thumb"] = f, th
                        changed = True
                show.append(e)
            if len(hide) != len(self.offline) or {id(x) for x in hide} != {id(x) for x in self.offline}:
                changed = True
            show.sort(key=lambda e: e.get("created", ""))
            self.items, self.offline = show, hide
            self._by_id = {e["id"]: e for e in self.items}
        if changed:
            self.reloaded.emit()
        return changed

    def _append(self, obj):
        os.makedirs(BASE, exist_ok=True)
        with open(_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def _rewrite(self, shred_old=False):
        """The file again with only what is there now. With shred_old the previous file is overwritten first."""
        os.makedirs(BASE, exist_ok=True)
        tmp = _FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for e in self.items + self.offline:
                fh.write(json.dumps(e, ensure_ascii=False) + "\n")
        if shred_old and os.path.isfile(_FILE):
            from . import shred
            shred.overwrite(_FILE)
        os.replace(tmp, _FILE)

    # ---- entries
    def add(self, entry):
        """Called from the main thread."""
        entry.setdefault("id", uuid.uuid4().hex[:12])
        entry.setdefault("created", time.strftime("%Y-%m-%d %H:%M:%S"))
        with self._lock:
            self.items.append(entry)
            self._by_id[entry["id"]] = entry
            self._append(entry)
        self.added.emit(entry)
        return entry

    def update(self, eid, **fields):
        e = self._by_id.get(eid)
        if e is None:
            return
        with self._lock:
            e.update(fields)
            self._append({"id": eid, "_patch": fields})
        self.updated.emit(eid)

    def remove(self, eid, purge=False):
        """Takes an entry out. purge: rewrite the file so its prompt and settings are gone from it too."""
        self.remove_many([eid], purge)

    def remove_many(self, ids, purge=False):
        ids = set(ids)
        with self._lock:
            self.items = [e for e in self.items if e.get("id") not in ids]
            for i in ids:
                self._by_id.pop(i, None)
            # the file is written again without them (a "deleted" mark would leave their prompts in it);
            # with shredding the old file is overwritten first
            self._rewrite(shred_old=purge)
        for i in ids:
            self.removed.emit(i)

    def hide_many(self, ids):
        """Out of every list at once; the gallery file changes when it is final (commit_hidden), so Undo can bring them
        back and a killed app loses nothing."""
        ids = set(ids)
        with self._lock:
            self._was_at.update({e["id"]: n for n, e in enumerate(self.items) if e.get("id") in ids})
            self.items = [e for e in self.items if e.get("id") not in ids]
            for i in ids:
                self._by_id.pop(i, None)
        for i in ids:
            self.removed.emit(i)

    def commit_hidden(self, purge=False):
        with self._lock:
            self._rewrite(shred_old=purge)

    def put_back(self, entries):
        with self._lock:
            # each back where it was (many results can share the same second)
            for e in sorted(entries, key=lambda e: self._was_at.get(e["id"], len(self.items))):
                self._by_id[e["id"]] = e
                self.items.insert(min(self._was_at.pop(e["id"], len(self.items)), len(self.items)), e)
            self._rewrite()
        self.restored.emit()

    def usage(self, ckpt=None, lora=None):
        """(how many results in the gallery were made with it, when the last one was)."""
        hits = [e.get("created", "") for e in self.items
                if (ckpt and e.get("model") == ckpt) or (lora and lora in (e.get("loras") or []))]
        return len(hits), max(hits) if hits else ""

    def get(self, eid):
        return self._by_id.get(eid)

    def recent(self, kind=None, n=None):
        out = [e for e in reversed(self.items) if kind is None or e.get("kind") == kind]
        return out[:n] if n else out

    def compact(self):
        """Rewrite the file without old lines (at start-up, when it got long)."""
        try:
            if os.path.getsize(_FILE) < 2 << 20:
                return
        except OSError:
            return
        with self._lock:
            self._rewrite()

    # ---- collections
    def _load_cols(self):
        try:
            with open(_COLS, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            self.collections = [c for c in d.get("collections", []) if c.get("id") and c.get("name")]
        except (OSError, ValueError):
            self.collections = []

    def _save_cols(self):
        os.makedirs(BASE, exist_ok=True)
        tmp = _COLS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"collections": self.collections}, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, _COLS)
        self.changed.emit()

    def collection(self, cid):
        return next((c for c in self.collections if c["id"] == cid), None)

    def add_collection(self, name, smart=None, parent=None):
        c = {"id": uuid.uuid4().hex[:8], "name": name.strip() or "Collection", "smart": smart, "parent": parent}
        self.collections.append(c)
        from . import folders
        self.collections = folders.ordered(self.collections)
        self._save_cols()
        return c

    def set_collections(self, cols):
        """A new order / new main folders and subfolders (from folders.move)."""
        self.collections = list(cols)
        self._save_cols()

    def rename_collection(self, cid, name):
        c = self.collection(cid)
        if c and name.strip():
            c["name"] = name.strip()
            self._save_cols()

    def remove_collection(self, cid):
        """The collection only - its pictures and videos stay, its subfolders move up one level."""
        from . import folders
        folders.promote_children(self.collections, cid)
        self.collections = [c for c in self.collections if c["id"] != cid]
        for e in self.items:
            if cid in (e.get("cols") or []):
                self.update(e["id"], cols=[x for x in e["cols"] if x != cid])
        self._save_cols()

    def set_in_collection(self, eids, cid, on=True):
        for eid in eids:
            e = self._by_id.get(eid)
            if e is None:
                continue
            cols = list(e.get("cols") or [])
            if on and e.get("agent"):
                self.update(eid, agent=False)   # one of Claude's into your collection: yours now, out of its reach
            if on and cid not in cols:
                cols.append(cid)
            elif not on and cid in cols:
                cols.remove(cid)
            else:
                continue
            self.update(eid, cols=cols)
        self.changed.emit()
