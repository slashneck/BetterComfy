"""The GALLERY: everything made, sorted your way - favourites, marked for deletion, collections (manual or smart),
sorting and filters, quick culling with F and X, bulk actions. Files never move: collections are just labels."""
import os
import threading
from collections import deque

from PySide6.QtCore import QEasingCurve, QMimeData, QPoint, QPointF, QRectF, QSize, Qt, QTimer, QVariantAnimation, Signal
from PySide6.QtGui import QColor, QDrag, QFont, QIcon, QKeySequence, QPainter, QPainterPath, QPen, QPixmap, QShortcut
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QSpinBox, QStyledItemDelegate, QStyleOptionViewItem,
                               QMenu, QMessageBox, QPlainTextEdit, QVBoxLayout, QWidget)

from . import folders, icons, media, theme as T
from .config import cfg
from .vault import vault
from .components import _Count, _Loader
from .widgets import (ChipBox, Combo, FileList, Player, Segmented, anims_on, button, chip, hrow, icon_button, label,
                      nice_name, set_combo)
from . import stores

SORTS = [("new", "Newest first"), ("dups", "Duplicates first"), ("old", "Oldest first"), ("model", "Checkpoint"), ("lora", "LoRA"),
         ("preset", "Preset"), ("type", "Type"), ("size", "Size")]
LIBRARY = [("all", "All", "gallery"), ("fav", "Favourites", "starf"), ("marked", "Marked for deletion", "trash"),
           ("image", "Images", "image"), ("video", "Videos", "video"), ("dups", "Duplicates", "layers")]


def _matches(e, f):
    """Does an entry fit a filter {kind, q, model, lora, fav, marked}?"""
    if f.get("kind") and e.get("kind") != f["kind"]:
        return False
    if f.get("fav") and not e.get("fav"):
        return False
    if f.get("marked") and not e.get("marked"):
        return False
    if f.get("model") and (e.get("model") or "") != f["model"]:
        return False
    if f.get("lora") and f["lora"] not in (e.get("loras") or []):
        return False
    q = (f.get("q") or "").strip().lower()
    if q and not (q in (e.get("prompt") or "").lower() or q in (e.get("model") or "").lower()
                  or q in str(e.get("seed")) or q in os.path.basename(e.get("file", "")).lower()
                  or any(q in (x or "").lower() for x in e.get("loras") or [])):
        return False
    return True


FOLDER_MIME = "application/x-bettercomfy-folder"
INDENT_ROLE = Qt.ItemDataRole.UserRole + 3     # how far an entry of the column is moved in (sub-collections)
GROUP_ROLE = Qt.ItemDataRole.UserRole + 4      # on a sub-collection: the key of its collection
LAST_ROLE = Qt.ItemDataRole.UserRole + 5       # the last sub-collection of its collection (its line ends there)
THREAD_X = Qt.ItemDataRole.UserRole + 6        # where the thread line runs down (under its collection's icon)
PASS_ROLE = Qt.ItemDataRole.UserRole + 7       # deeper down: the lines of the levels above that go on past it


class _NavDelegate(QStyledItemDelegate):
    """Draws an entry moved in by its indent. A sub-collection hangs on a thin line from its collection, like a reply
    in a thread: down from above, then right to its name (the last one ends in a corner)."""

    def paint(self, p, opt, idx):
        ind = idx.data(INDENT_ROLE) or 0
        if idx.data(GROUP_ROLE):
            r = opt.rect
            col = T.col(T.TEXT3)
            fg = idx.data(Qt.ItemDataRole.ForegroundRole)
            if fg is not None:                  # folding in or out: the line fades with the name
                col.setAlphaF(col.alphaF() * QColor(fg.color() if hasattr(fg, "color") else fg).alphaF())
            x = r.left() + int(idx.data(THREAD_X) or 18)
            mid = r.top() + r.height() / 2
            p.save()
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            pen = QPen(col, 1.4)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            path = QPainterPath()
            path.moveTo(x, r.top() - 2)
            path.lineTo(x, mid - 5)
            path.quadTo(x, mid, x + 5, mid)     # a soft corner into the line to the name
            path.lineTo(r.left() + ind - 4, mid)
            p.drawPath(path)
            if not idx.data(LAST_ROLE):
                p.drawLine(QPointF(x, mid - 5), QPointF(x, r.bottom() + 2))
            for px in idx.data(PASS_ROLE) or []:
                p.drawLine(QPointF(r.left() + px, r.top() - 2), QPointF(r.left() + px, r.bottom() + 2))
            p.restore()
        if ind:
            o = QStyleOptionViewItem(opt)
            o.rect = opt.rect.adjusted(int(ind), 0, 0, 0)
            return super().paint(p, o, idx)
        return super().paint(p, opt, idx)


class Nav(QListWidget):
    """The library column: fixed places, then your collections and their sub-collections (drop pictures onto one to
    add them, drag one to put it somewhere else or into another one)."""

    def __init__(self, page):
        super().__init__()
        self.page = page
        self.setFixedWidth(214)
        self.setSpacing(1)
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setItemDelegate(_NavDelegate(self))
        self._hint = None                       # (rect, before | after | into) while a collection is dragged
        self.setStyleSheet(f"QListWidget {{ background: transparent; }} QListWidget::item {{ padding: 6px 8px; "
                           f"border-radius: 8px; color: {T.TEXT2}; }} QListWidget::item:selected {{ background: "
                           f"{T.SURFACE3}; color: {T.TEXT}; }}")

    # ---- dragging a collection
    def startDrag(self, actions):
        it = self.currentItem()
        key = str(it.data(Qt.ItemDataRole.UserRole) or "") if it else ""
        if not key.startswith(("col:", "vcol:")):
            return
        md = QMimeData()
        md.setData(FOLDER_MIME, key.encode("utf-8"))
        dr = QDrag(self)
        dr.setMimeData(md)
        dr.setPixmap(self.viewport().grab(self.visualItemRect(it)))
        dr.exec(Qt.DropAction.MoveAction)
        self._set_hint(None)

    def _set_hint(self, hint):
        self._hint = hint
        self.viewport().update()

    def _folder_target(self, e):
        """(source key, target key, before | after | into) for a collection dragged over the column, or None."""
        src = bytes(e.mimeData().data(FOLDER_MIME)).decode("utf-8")
        it = self.itemAt(e.position().toPoint())
        key = str(it.data(Qt.ItemDataRole.UserRole) or "") if it else ""
        pre = src.split(":", 1)[0] + ":"
        if not key.startswith(pre) or key == src:
            return None
        r = self.visualItemRect(it)
        y = e.position().toPoint().y() - r.top()
        where = "before" if y < r.height() * 0.3 else "after" if y > r.height() * 0.7 else "into"
        cols = self.page._folder_cols(pre)
        if folders.move(cols, src.split(":", 1)[1], key.split(":", 1)[1], where) is None:
            if where != "into":
                return None
            where = "after"                     # can't go in there: next to it then
            if folders.move(cols, src.split(":", 1)[1], key.split(":", 1)[1], where) is None:
                return None
        return src, key, where, r

    def dragLeaveEvent(self, e):
        self._set_hint(None)
        super().dragLeaveEvent(e)

    def paintEvent(self, e):
        super().paintEvent(e)
        if not self._hint:
            return
        r, where = self._hint
        p = QPainter(self.viewport())
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(T.accent(), 2))
        if where == "into":
            fill = T.col(T.accent())
            fill.setAlpha(36)
            p.setBrush(fill)
            p.drawRoundedRect(QRectF(r).adjusted(2, 1, -2, -1), 8, 8)
        else:
            y = r.top() + 1 if where == "before" else r.bottom()
            p.drawLine(QPointF(r.left() + 10, y), QPointF(r.right() - 6, y))
            p.setBrush(T.accent())
            p.drawEllipse(QPointF(r.left() + 8, y), 3, 3)
        p.end()

    def dragEnterEvent(self, e):
        if e.mimeData().hasFormat(FOLDER_MIME):
            e.acceptProposedAction()
            return
        e.acceptProposedAction() if e.source() is self.page.grid or _outside(e) else e.ignore()

    def dragMoveEvent(self, e):
        if e.mimeData().hasFormat(FOLDER_MIME):
            t = self._folder_target(e)
            self._set_hint((t[3], t[2]) if t else None)
            e.acceptProposedAction() if t else e.ignore()
            return
        it = self.itemAt(e.position().toPoint())
        key = it.data(Qt.ItemDataRole.UserRole) if it else None
        if _outside(e):
            # files from Explorer: onto a place they can go (the vault only while it is open)
            ok = isinstance(key, str) and (key in ("all", "image", "video", "vault") or key.startswith(
                ("vcol:", "store:")) or (key.startswith("col:") and not (self.page.history.collection(key[4:]) or {})
                                         .get("smart")))
            if ok and (key == "vault" or key.startswith("vcol:")) and not vault.is_open():
                ok = key == "vault" and vault.exists()
            e.acceptProposedAction() if ok else e.ignore()
            return
        sel = self.page._selected()
        vault_sel = bool(sel) and all(x.get("vault") for x in sel)
        if isinstance(key, str) and key.startswith("vcol:"):
            ok = vault_sel
        else:
            ok = isinstance(key, str) and key.startswith("col:") and not vault_sel and \
                not (self.page.history.collection(key[4:]) or {}).get("smart")
        e.acceptProposedAction() if ok else e.ignore()

    def dropEvent(self, e):
        if e.mimeData().hasFormat(FOLDER_MIME):
            t = self._folder_target(e)
            self._set_hint(None)
            if t:
                self.page._folder_drop(t[0], t[1], t[2])
            e.acceptProposedAction()
            return
        it = self.itemAt(e.position().toPoint())
        key = it.data(Qt.ItemDataRole.UserRole) if it else ""
        if _outside(e):
            self.page.import_to(key, _paths(e))
            e.acceptProposedAction()
            return
        if key.startswith("vcol:"):
            from .vault import vault as _v
            c = _v.collection(key[5:]) if _v.is_open() else None
            sel = [x for x in self.page._selected() if x.get("vault")]
            if c and sel:
                self.page._vcol_set(sel, c, True)
        elif key.startswith("col:"):
            ids = [x["id"] for x in self.page._selected()]
            self.page.history.set_in_collection(ids, key[4:], True)
            c = self.page.history.collection(key[4:])
            self.page.app.toast(f"Added {len(ids)} to {c['name']}.", "ok")
        e.acceptProposedAction()


def _menu_name(cols, c):
    """A collection in a menu: sub-collections moved in under the one they are in."""
    d = folders.depth(cols, c)
    return ("    " * (d - 1) + "↳ " if d > 1 else "") + c["name"]


def _hide(it):
    try:
        it.setHidden(True)
    except RuntimeError:                        # the column was filled again meanwhile
        pass


def _gif_mark(p, s):
    """A small "GIF" label in the bottom left corner of a tile."""
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(0, 0, 0, 150))
    p.drawRoundedRect(QRectF(14, s - 50, 66, 36), 12, 12)
    f = p.font()
    f.setPixelSize(20)
    f.setBold(True)
    p.setFont(f)
    p.setPen(T.col("#FFFFFF"))
    p.drawText(QRectF(14, s - 50, 66, 36), Qt.AlignmentFlag.AlignCenter, "GIF")
    p.setPen(Qt.PenStyle.NoPen)


def icons_label(name):
    lb = QLabel()
    lb.setPixmap(icons.pixmap(name, 14, "#A1A1AA"))
    return lb


def _outside(e):
    """A drag of files from Explorer or another app (not from this gallery)."""
    return e.source() is None and e.mimeData().hasUrls()


def _paths(e):
    return [u.toLocalFile() for u in e.mimeData().urls() if u.isLocalFile()]


class _Grid(FileList):
    """The gallery grid: drags its pictures out as files (vault ones too: decrypted for the drop, see
    Window.drag_out_files), and takes pictures dropped in from outside (imported into the place that is shown)."""

    def __init__(self, page):
        super().__init__()
        self.page = page
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)

    def mimeData(self, items):
        md = super().mimeData(items)
        locked = [self.page._get(it.data(Qt.ItemDataRole.UserRole)) for it in items]
        locked = [e for e in locked if e and e.get("vault")]
        if locked:
            from PySide6.QtCore import QUrl
            md.setUrls(list(md.urls()) + [QUrl.fromLocalFile(p) for p in self.page.app.drag_out_files(locked)])
        return md

    def dragEnterEvent(self, e):
        if _outside(e):
            e.acceptProposedAction()
        else:
            super().dragEnterEvent(e)

    def dragMoveEvent(self, e):
        if _outside(e):
            e.acceptProposedAction()
        else:
            e.ignore()                          # its own pictures don't move inside it

    def dropEvent(self, e):
        if _outside(e):
            self.page.import_to(self.page.place, _paths(e))
            e.acceptProposedAction()
        else:
            e.ignore()


class GalleryPage(QWidget):
    _vthumb_ready = Signal(str, int, object)       # vault entry id, lock generation, decrypted thumbnail bytes
    _dups_found = Signal(object)
    title = "Gallery"
    subtitle = "Everything you made"

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.history = app.history
        self.cur = None
        self.place = "all"
        self.stack = None               # the stack of look-alikes being gone through
        self._dup_cache = None
        self._later = {}                # row -> (item, what makes its picture): filled in as they are reached
        self._later_timer = QTimer(self, interval=0, timeout=self._load_later)
        self._dup_busy = False
        self._dups_found.connect(self._got_dups)
        self._open = None               # the collection whose sub-collections are folded out ("col:id" / "vcol:id")
        self.flt = {}                   # model / lora filters on top of the place
        h = QHBoxLayout(self)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)

        # ---- library column
        navw = QWidget()
        navw.setObjectName("PanelR")
        navw.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        nv = QVBoxLayout(navw)
        nv.setContentsMargins(12, 16, 10, 12)
        nv.setSpacing(6)
        self.nav = Nav(self)
        self.nav.currentItemChanged.connect(lambda cur, _p: cur and self._go(cur.data(Qt.ItemDataRole.UserRole)))
        self.nav.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.nav.customContextMenuRequested.connect(self._nav_menu)
        nv.addWidget(self.nav, 1)
        nv.addWidget(button("New collection", self._new_collection, "Ghost", "plus"))
        self.dup_btn = button("Find duplicates", self._dup_menu, "Ghost", "layers",
                              "Stacks pictures that look the same or alike in what is open here (a collection, "
                              "the vault…). Nothing is deleted.")
        nv.addWidget(self.dup_btn)
        imp = button("Import…", self._import, "Ghost", "upload",
                     "Bring pictures and videos in from a folder or another app (or drop them onto the gallery)")
        nv.addWidget(imp)
        h.addWidget(navw)

        # ---- grid
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(20, 16, 16, 12)
        lv.setSpacing(10)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search prompts, models, LoRAs, seeds…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _t: self._st.start())
        self._st = QTimer(self, singleShot=True, interval=200, timeout=self.fill)
        self.filter_btn = button("Filter", self._filter_menu, "Ghost", "tag")
        self.sort = Combo(10)
        for k, t in SORTS:
            self.sort.addItem(t, k)
        self.sort.setFixedWidth(150)
        set_combo(self.sort, self.app_cfg("gallery_sort", "new"))
        self.sort.currentIndexChanged.connect(lambda _i: (self._save_sort(), self.fill()))
        self.size = Segmented([("s", "S"), ("m", "M"), ("l", "L")], self._size, "m", expand=False, height=34)
        lv.addWidget(hrow(self.search, self.filter_btn, self.sort, self.size, spacing=8))
        self.chips = hrow(spacing=6)
        self.chip_lay = self.chips.layout()
        self.save_smart = button("Save as smart collection", self._save_smart, "Ghost", "plus")
        lv.addWidget(self.chips)
        self.banner = QWidget()
        self.banner.setObjectName("MarkBanner")
        self.banner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.banner.setStyleSheet(f"#MarkBanner {{ background: {T.rgba(T.BAD, 22)}; border: 1px solid "
                                  f"{T.rgba(T.BAD, 70)}; border-radius: 12px; }}")
        bh = QHBoxLayout(self.banner)
        bh.setContentsMargins(14, 8, 10, 8)
        self.banner_text = label("", None)
        bh.addWidget(self.banner_text, 1)
        bh.addWidget(button("Unmark all", self._unmark_all, "Ghost"))
        self.del_marked = button("Delete all marked", self._delete_marked, "Danger", "trash")
        bh.addWidget(self.del_marked)
        lv.addWidget(self.banner)
        self.stack_text = label("", "Muted")
        self.stack_bar = hrow(button("Back", self._leave_stack, "Ghost", "arrow"), self.stack_text, None, spacing=8)
        self.stack_bar.hide()
        lv.addWidget(self.stack_bar)
        # the vault: a bar while it is open, a lock panel while it is locked
        self.vbar = QWidget()
        self.vbar.setObjectName("VaultBar")
        self.vbar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.vbar.setStyleSheet(f"#VaultBar {{ background: {T.rgba(T.accent(), 22)}; border: 1px solid "
                                f"{T.rgba(T.accent(), 70)}; border-radius: 12px; }}")
        vb = QHBoxLayout(self.vbar)
        vb.setContentsMargins(14, 8, 10, 8)
        self.vbar_text = label("", None)
        vb.addWidget(self.vbar_text, 1)
        vb.addWidget(button("Lock the vault", lambda: self.app.lock_vault(), "Accent", "lock"))
        lv.addWidget(self.vbar)
        self.lockpanel = QWidget()
        lp = QVBoxLayout(self.lockpanel)
        lp.addStretch(1)
        ic = QLabel()
        ic.setPixmap(icons.pixmap("lock", 56, T.accent().name()))
        ic.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lp.addWidget(ic)
        self.lock_title = label("The vault is locked", "H2")
        self.lock_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lock_text = label("", "Muted", wrap=True)
        self.lock_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lock_text.setFixedWidth(440)
        self.lock_btn = button("Unlock", lambda: self.app.ensure_vault(), "Accent", "unlock")
        self.lock_btn.setMinimumWidth(160)
        lp.addWidget(self.lock_title)
        lp.addWidget(hrow(None, self.lock_text, None))
        lp.addWidget(hrow(None, self.lock_btn, None))
        lp.addStretch(2)
        lv.addWidget(self.lockpanel, 1)
        self.grid = _Grid(self)
        self.grid.file_of = lambda eid: (self.history.get(eid) or {}).get("file")       # (vault: nothing)
        self.grid.setViewMode(QListWidget.ViewMode.IconMode)
        self.grid.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.grid.setMovement(QListWidget.Movement.Static)
        self.grid.setUniformItemSizes(True)
        self.grid.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.grid.setSpacing(6)
        self.grid.currentItemChanged.connect(lambda cur, _p: cur and self.show(cur.data(Qt.ItemDataRole.UserRole)))
        self.grid.itemDoubleClicked.connect(lambda it: self._view())
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._menu)
        self.grid.setStyleSheet("QListWidget::item { padding: 3px; border-radius: 12px; }"
                                "QListWidget::item:selected { background: #222226; }")
        lv.addWidget(self.grid, 1)
        self.empty = label("", "Muted")
        self.empty.setObjectName("Note")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        lv.addWidget(self.empty, 1)
        self.count = label("", "Faint")
        self.hint = label("F favourite  ·  X mark for deletion  ·  Del delete  ·  Enter view big", "Faint")
        self.hint.setStyleSheet("color:#4A4A52; font-size:11px;")
        lv.addWidget(hrow(self.count, None, self.hint))
        h.addWidget(left, 1)

        # ---- details
        side = QWidget()
        side.setObjectName("Panel")
        side.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        side.setFixedWidth(380)
        sv = QVBoxLayout(side)
        sv.setContentsMargins(16, 16, 16, 16)
        sv.setSpacing(10)
        self.player = Player()
        self.player.setMinimumSize(300, 300)
        self.player.click_pauses = False
        self.player.setToolTip("Click: view big (zoom, ← →)")
        self.player.clicked.connect(self._view)
        self._shown = []
        self._rows = {}
        self.player.message("Pick something", "Its settings show here.")
        sv.addWidget(self.player, 1)
        # a GIF plays in a loop: one small line below it, the number (white) can be clicked and typed into
        self.gif_fps = _Count()
        self.gif_fps.setRange(1, 120)
        self.gif_fps.setSuffix(" fps")
        self.gif_fps.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.gif_fps.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.gif_fps.setFixedSize(54, 20)
        self.gif_fps.setCursor(Qt.CursorShape.IBeamCursor)
        self.gif_fps.setStyleSheet(f"QSpinBox {{ background: transparent; border: none; border-radius: 4px; padding: 0; "
                                   f"color: {T.TEXT}; font-weight: 600; }} QSpinBox:hover {{ background: {T.SURFACE3}; }}"
                                   f" QSpinBox:focus {{ background: {T.SURFACE3}; }}")
        self.gif_fps.setToolTip("Click and type a speed for this GIF (Enter). Settings, Play GIFs at sets it for all.")
        self.gif_fps.editingFinished.connect(self._gif_fps_set)
        self.gif_note = label("", "Faint")
        self.gif_reset = label(f'<a href="#" style="color: {T.TEXT3}; text-decoration: underline;">use setting</a>',
                               "Faint")
        self.gif_reset.setTextFormat(Qt.TextFormat.RichText)
        self.gif_reset.linkActivated.connect(lambda _l: self._gif_fps_reset())
        self.gif_reset.setToolTip("Back to the speed from Settings (Play GIFs at)")
        self.gif_row = hrow(label("GIF at", "Faint"), self.gif_fps, self.gif_note, self.gif_reset, None, spacing=4)
        self.gif_row.setFixedHeight(22)
        self.gif_row.hide()
        sv.addWidget(self.gif_row)
        self.fav_btn = icon_button("star", lambda: self._flag("fav"), "Favourite (F)", size=17)
        self.mark_btn = icon_button("trash", lambda: self._flag("marked"), "Mark for deletion (X)", size=17)
        self.col_btn = icon_button("layers", self._col_menu, "Collections", size=17)
        self.name = label("", "H3", sel=True)
        self.name.setMinimumWidth(10)
        sv.addWidget(hrow(self.name, None, self.fav_btn, self.mark_btn, self.col_btn, spacing=2))
        self.meta = label("", "Faint", wrap=True, sel=True)
        sv.addWidget(self.meta)
        self.prompt = QPlainTextEdit()
        self.prompt.setReadOnly(True)
        self.prompt.setMaximumHeight(110)
        sv.addWidget(self.prompt)
        self.b = {}
        acts = [("reuse", "Reuse", "refresh"), ("start", "Use as start", "image"), ("animate", "Animate", "video"), ("extend", "Extend", "arrow"),
                ("upscale", "Upscale", "scale"), ("inpaint", "Edit", "edit"), ("compare", "Comparison", "gallery"),
                ("trimcrop", "Trim and crop", "crop"), ("export", "Export…", "download"), ("stack", "Open stack", "layers"), ("keep", "Keep", "check"), ("copyprompt", "Copy prompt", "copy"),
                ("folder", "Show in folder", "folder"),
                ("move_vault", "To vault", "lock"), ("take_out", "Take out", "unlock"), ("delete", "Delete", "trash")]
        for k, t, ic in acts:
            self.b[k] = button(t, lambda k=k: self._act(k), "Ghost" if k != "reuse" else None, ic)
        acts_box = ChipBox(4)           # wraps: never cut off, whatever is shown for the picked item
        for k in ("reuse", "start", "animate", "extend", "upscale", "inpaint", "trimcrop", "compare", "stack", "keep", "export", "copyprompt", "folder",
                  "move_vault", "take_out", "delete"):
            acts_box.add(self.b[k])
        sv.addWidget(acts_box)
        self.multi = label("", "Faint")
        self.multi_join = button("Join", lambda: self.app.join_entries(self._selected()), "Ghost", "film")
        self.multi_anim = button("Animate", lambda: self.app.animate_entries(self._selected()), "Ghost", "video")
        self.multi_side = button("Side by side", self._side_by_side, "Ghost", "gallery",
                                 "Up to 4 pictures next to each other: zoom one and all follow")
        self.multi_export = button("Export…", lambda: self.app.export_entries(self._selected()), "Ghost", "download")
        self.multi_row = hrow(self.multi, None, self.multi_side, self.multi_export, self.multi_anim, self.multi_join, spacing=4)
        sv.addWidget(self.multi_row)
        self.grid.itemSelectionChanged.connect(self._sel_changed)
        h.addWidget(side)

        self.loader = _Loader()
        self.loader.done.connect(self._loaded)
        self._icons = {}
        self.thumb = 168
        for k, fn in (("F", lambda: self._flag("fav")), ("X", lambda: self._flag("marked")),
                      ("Delete", lambda: self._act("delete")), ("Return", self._view)):
            sc = QShortcut(QKeySequence(k), self.grid, activated=fn)
            sc.setContext(Qt.ShortcutContext.WidgetShortcut)
        self.history.added.connect(self._changed)
        self.history.removed.connect(self._changed)
        self.history.restored.connect(self._changed)
        for sig in (self.history.added, self.history.removed, self.history.updated, self.history.restored):
            sig.connect(self._forget_dups)
        self.history.updated.connect(self._updated)
        self.history.changed.connect(self._fill_nav)
        self.history.reloaded.connect(self.drives_changed)
        self._dirty = True
        self._fill_nav()
        self._enable()

    # ------------------------------------------------------------------ helpers
    def app_cfg(self, k, d):
        from .config import cfg
        return cfg.get(k, d) or d

    def _save_sort(self):
        from .config import cfg
        cfg.set("gallery_sort", self.sort.currentData())

    def _changed(self, *_):
        if self.isVisible():
            self.fill()
        else:
            self._dirty = True
        self._fill_nav()

    def _updated(self, eid):
        e = self.history.get(eid)
        if e is None:
            return
        if self.isVisible():
            # it may leave the current place (unfavourited in Favourites ...): a full refill keeps it right
            if not self._in_place(e):
                self.fill()
            else:
                for i in range(self.grid.count()):
                    it = self.grid.item(i)
                    if it.data(Qt.ItemDataRole.UserRole) == eid:
                        it.setIcon(self._icon(e))
                        break
            if self.cur and self.cur["id"] == eid:
                self._flags_ui()
        else:
            self._dirty = True
        self._nav_counts_later()

    def _nav_counts_later(self):
        if not hasattr(self, "_nc"):
            self._nc = QTimer(self, singleShot=True, interval=150, timeout=self._fill_nav)
        self._nc.start()

    def showEvent(self, e):
        super().showEvent(e)
        if self._dirty:
            self.fill()

    def _size(self, k):
        self.thumb = {"s": 120, "m": 168, "l": 240}[k]
        self._icons.clear()
        self.fill()

    # ------------------------------------------------------------------ library column
    def _fill_nav(self):
        cur = self.place
        agent = [e for e in self.history.items if e.get("agent")]
        items = [e for e in self.history.items if not e.get("agent")]
        loose = [e for e in items if not self._filed(e)]
        ventries = list(vault.entries) if vault.is_open() else []
        counts = {"all": len(loose), "fav": sum(1 for e in items + ventries if e.get("fav")),
                  "marked": sum(1 for e in items + ventries if e.get("marked")),
                  "image": sum(1 for e in loose if e.get("kind") == "image"),
                  "video": sum(1 for e in loose if e.get("kind") == "video"),
                  "dups": len(self._dup_groups())}
        self.nav.blockSignals(True)
        self.nav.clear()

        def head(text):
            it = QListWidgetItem(text.upper())
            it.setFlags(Qt.ItemFlag.NoItemFlags)
            it.setForeground(T.col(T.TEXT3))
            f = it.font()
            f.setPixelSize(11)
            f.setBold(True)
            it.setFont(f)
            it.setSizeHint(QSize(0, 30))
            self.nav.addItem(it)
        head("Library")
        for key, text, ic in LIBRARY:
            if key == "dups" and not counts[key]:
                continue
            col = "#F5B041" if key == "fav" else ("#FF8A8A" if key == "marked" else "#A1A1AA")
            it = QListWidgetItem(icons.icon(ic, col, 16), f"{text}   {counts[key]}")
            it.setData(Qt.ItemDataRole.UserRole, key)
            self.nav.addItem(it)
            if key == cur:
                self.nav.setCurrentItem(it)
        head("Private")
        vt = (f"Vault   {sum(1 for e in vault.entries if not self._filed(e))}" if vault.is_open() else
              "Vault   locked") if vault.exists() else "Vault"
        it = QListWidgetItem(icons.icon("lock", T.accent().name(), 16), vt)
        it.setData(Qt.ItemDataRole.UserRole, "vault")
        it.setToolTip("Encrypted pictures and videos, only shown here after you unlock it")
        self.nav.addItem(it)
        if cur == "vault":
            self.nav.setCurrentItem(it)
        if vault.is_open():
            self._folder_items("vcol:", vault.collections, vault.entries, 14, T.accent().name(), cur)
        if agent or cur == "agent":
            head("Agent")
            it = QListWidgetItem(icons.icon("sparkle", "#A1A1AA", 16), f"Made by Claude   {len(agent)}")
            it.setData(Qt.ItemDataRole.UserRole, "agent")
            it.setToolTip("What Claude made through the MCP. It stays here, apart from your own pictures. Move one to "
                          "your library and it becomes yours")
            self.nav.addItem(it)
            if cur == "agent":
                self.nav.setCurrentItem(it)
        if stores.all_stores():
            head("Drives")
            vis = list(items) + (list(vault.entries) if vault.is_open() else [])
            it = QListWidgetItem(icons.icon("monitor", "#A1A1AA", 16),
                                 f"This PC   {sum(1 for e in vis if not e.get('store'))}")
            it.setData(Qt.ItemDataRole.UserRole, "store:pc")
            it.setToolTip("What is kept on this computer")
            self.nav.addItem(it)
            if cur == "store:pc":
                self.nav.setCurrentItem(it)
            for s in stores.all_stores():
                on = bool(stores.root(s["id"]))
                n = sum(1 for e in vis if e.get("store") == s["id"])
                it = QListWidgetItem(icons.icon("usb", "#A1A1AA" if on else "#4A4A50", 16),
                                     f"{stores.label(s)}   {n}" if on else stores.label(s))
                it.setData(Qt.ItemDataRole.UserRole, "store:" + s["id"])
                if on:
                    it.setToolTip(f"{stores.root(s['id'])}\nRight click pictures, Move to, to put them here")
                    if cur == "store:" + s["id"]:
                        self.nav.setCurrentItem(it)
                else:
                    it.setFlags(Qt.ItemFlag.NoItemFlags)
                    it.setForeground(T.col(T.TEXT3))
                    it.setToolTip("Plug it in and what is on it shows up here (vault files once the vault is open)")
                self.nav.addItem(it)
        head("Collections")
        if not self.history.collections:
            it = QListWidgetItem("None yet")
            it.setFlags(Qt.ItemFlag.NoItemFlags)
            it.setForeground(T.col(T.TEXT3))
            self.nav.addItem(it)
        self._folder_items("col:", self.history.collections, items, 0, "#A1A1AA", cur)
        self.nav.blockSignals(False)

    def _folder_items(self, pre, cols, entries, indent, colour, cur):
        """The collections, and under each its sub-collections (folded in unless it is the one open)."""
        for c in folders.ordered(cols):
            key = pre + c["id"]
            n = sum(1 for e in entries if self._in_col(e, c, cols))
            if folders.is_main(c):
                kids = folders.children(cols, c["id"])
                it = QListWidgetItem(icons.icon("sparkle" if c.get("smart") else "layers", colour, 16),
                                     f"{c['name']}   {n}")
                it.setData(INDENT_ROLE, indent)
                tip = ("Smart collection: everything that fits its filter" if c.get("smart") else
                       "Drop pictures here to add them")
                if kids:
                    tip += (f"\n{len(kids)} sub-collection{'s' if len(kids) != 1 else ''}: they fold out when you "
                            "open it, and it shows what is in them too")
                it.setToolTip(tip + "\nDrag it to put it somewhere else, or right click")
            else:
                # no icon: a thin line from the collection it is in shows where it belongs (deeper: further in)
                d = folders.depth(cols, c) - 2
                it = QListWidgetItem(f"{c['name']}   {n}")
                it.setData(INDENT_ROLE, indent + 34 + 18 * d)
                it.setData(THREAD_X, indent + 19 + 18 * d)
                it.setData(GROUP_ROLE, pre + folders.root(cols, c)["id"])
                it.setData(LAST_ROLE, folders.children(cols, c["parent"])[-1]["id"] == c["id"])
                runs, a = [], folders.find(cols, c["parent"])
                while a and a.get("parent"):
                    if folders.children(cols, a["parent"])[-1]["id"] != a["id"]:
                        runs.append(indent + 19 + 18 * (folders.depth(cols, a) - 2))
                    a = folders.find(cols, a["parent"])
                it.setData(PASS_ROLE, runs)
                it.setToolTip("A sub-collection: only what is in it" +
                              (" and its own sub-collections" if folders.children(cols, c["id"]) else "") +
                              ". Drag it or right click to move it")
            it.setData(Qt.ItemDataRole.UserRole, key)
            self.nav.addItem(it)
            if not folders.is_main(c) and self._open != it.data(GROUP_ROLE):
                it.setHidden(True)              # (only works once it is in the list)
            if key == cur:
                self.nav.setCurrentItem(it)

    def _folder_cols(self, pre):
        return self.history.collections if pre == "col:" else (vault.collections if vault.is_open() else [])

    def _group(self, key):
        """The collection to fold out for a place: itself (when it has sub-collections), or the top one a
        sub-collection is in."""
        key = str(key or "")
        if not key.startswith(("col:", "vcol:")):
            return None
        pre, cid = key.split(":", 1)
        pre += ":"
        cols = self._folder_cols(pre)
        c = folders.find(cols, cid)
        if not c:
            return None
        if c.get("parent"):
            return pre + folders.root(cols, c)["id"]
        return key if folders.children(cols, cid) else None

    def _sub_items(self, group):
        if not group:
            return []
        return [self.nav.item(i) for i in range(self.nav.count()) if self.nav.item(i).data(GROUP_ROLE) == group]

    def _fold(self, group):
        """Folds the open collection's sub-collections in and the new one's out."""
        if group == self._open:
            return
        old, new = self._sub_items(self._open), self._sub_items(group)
        self._open = group
        if not anims_on() or not self.isVisible():
            for it in old:
                it.setHidden(True)
            for it in new:
                it.setHidden(False)
            return
        if old:
            self._slide(old, opening=False, then=lambda: [_hide(it) for it in old])
        if new:
            for it in new:
                it.setSizeHint(QSize(0, 0))
                it.setHidden(False)
            self._slide(new, opening=True)

    def _set_folders(self, pre, cols):
        if pre == "col:":
            self.history.set_collections(cols)
        else:
            vault.set_collections(cols)
        self._open = self._group(self.place)
        self._fill_nav()
        self.fill()

    def _folder_drop(self, src, tgt, where):
        pre = src.split(":", 1)[0] + ":"
        cols = folders.move(self._folder_cols(pre), src.split(":", 1)[1], tgt.split(":", 1)[1], where)
        if cols is None:
            self.app.toast(f"That would go deeper than {folders.MAX_DEPTH} levels.", "info")
            return
        self._set_folders(pre, cols)

    def _folder_menu(self, m, pre, c):
        """Moving a collection: up, down, into another one, out of the one it is in."""
        cols = self._folder_cols(pre)
        m.addSeparator()
        for d, text, ic in ((-1, "Move up", "up"), (1, "Move down", "down")):
            new = folders.step(cols, c["id"], d)
            a = m.addAction(icons.icon(ic, "#A1A1AA", 16), text)
            a.setEnabled(new is not None)
            a.triggered.connect(lambda _=False, new=new: self._set_folders(pre, new))
        if c.get("parent"):
            new = folders.move(cols, c["id"], c["parent"], "after")
            parent = folders.find(cols, c["parent"]) or {"name": ""}
            m.addAction(icons.icon("layers", "#A1A1AA", 16), f"Take it out of '{parent['name']}'").triggered.connect(
                lambda: self._set_folders(pre, new))
        sub = m.addMenu(icons.icon("layers", "#A1A1AA", 16), "Put it inside")
        mine = folders.family(cols, c["id"])
        for x in folders.ordered(cols):
            if x["id"] in mine or x["id"] == c.get("parent"):
                continue
            new = folders.move(cols, c["id"], x["id"], "into")
            if new is not None:
                sub.addAction("    " * (folders.depth(cols, x) - 1) + x["name"]).triggered.connect(
                    lambda _=False, new=new: self._set_folders(pre, new))
        sub.setEnabled(not sub.isEmpty())

    def _in_col(self, e, c, cols=None):
        """In the collection - also in any of its sub-collections."""
        cols = self.history.collections if cols is None else cols
        for x in [c] + folders.descendants(cols, c["id"]):
            if x.get("smart"):
                if _matches(e, x["smart"]):
                    return True
            elif x["id"] in (e.get("cols") or []):
                return True
        return False

    def _get(self, eid):
        return self.history.get(eid) or (vault.get(eid) if vault.is_open() else None)

    def vault_changed(self):
        """Opened, locked or changed: thumbnails decrypted for it go when it locks. Its collections slide out from
        under the Vault entry when it opens, and back in when it locks."""
        was_open, now_open = getattr(self, "_nav_open", False), vault.is_open()
        self._nav_open = now_open
        if was_open and not now_open and anims_on() and self.isVisible():
            items = self._vcol_items()
            if items:
                # pictures and thumbnails go at once; only the collection entries shrink away afterwards
                self._vault_changed(nav=False)
                self._slide(items, opening=False, then=self._fill_nav)
                return
        self._vault_changed()
        if now_open and not was_open and anims_on() and self.isVisible():
            items = self._vcol_items()
            if items:
                self._slide(items, opening=True)

    def _vcol_items(self):
        return [self.nav.item(i) for i in range(self.nav.count())
                if str(self.nav.item(i).data(Qt.ItemDataRole.UserRole) or "").startswith("vcol:")
                and not self.nav.item(i).isHidden()]

    def _slide(self, items, opening, then=None):
        """The vault's collections grow out of (or shrink back into) the Vault entry, one after the other."""
        full = max(24, self.nav.visualItemRect(items[0]).height() or 32)
        col = T.col(T.TEXT2)
        n = len(items)
        lag = 0.35 / max(1, n)

        def step(v):
            for k, it in enumerate(items):
                t = min(1.0, max(0.0, (v - k * lag) / (1.0 - lag * (n - 1)) if n > 1 else v))
                t = t if opening else 1.0 - t
                try:
                    it.setSizeHint(QSize(0, int(full * t)))
                    c = QColor(col)
                    c.setAlphaF(t)
                    it.setForeground(c)
                except RuntimeError:
                    return
            self.nav.doItemsLayout()
        anim = QVariantAnimation(self, startValue=0.0, endValue=1.0, duration=240 + 60 * min(n, 6),
                                 easingCurve=QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(step)
        step(0.0)

        def done():
            for it in items:
                try:
                    it.setSizeHint(QSize())             # back to its natural height
                    it.setData(Qt.ItemDataRole.ForegroundRole, None)
                except RuntimeError:
                    pass
            self.nav.doItemsLayout()
            if then:
                then()
        anim.finished.connect(done)
        anim.start()
        self._slide_anim = anim

    def _vault_changed(self, nav=True):
        self._dup_cache = None
        if not vault.is_open():
            if hasattr(self, "_vthumbs"):
                self._vgen += 1
                self._vthumbs, self._vdata = {}, {}
                self._vqueue.clear()
            if self.cur and self.cur.get("vault"):
                self.cur = None
            if self.place.startswith("vcol:"):
                self.place = "vault"            # locked: its collections are hidden, the lock panel shows
        if nav:
            self._fill_nav()
        if self.isVisible():
            self.fill()
        else:
            self._dirty = True

    def _filed(self, e):
        """In a collection you filled yourself: then it leaves the general lists (Settings, App)."""
        if e.get("vault"):
            return bool(e.get("cols")) and cfg.get("vault_collections_leave", True)
        if not cfg.get("collections_leave", True):
            return False
        manual = {c["id"] for c in self.history.collections if not c.get("smart")}
        return any(c in manual for c in e.get("cols") or [])

    def _in_place(self, e):
        p = self.place
        if e.get("agent") or p == "agent":      # the agent's results only show in their own place
            return bool(e.get("agent")) and p == "agent"
        if p.startswith("store:"):
            return (e.get("store") or "pc") == p[6:]
        if p == "vault":
            return bool(e.get("vault")) and not self._filed(e)
        if p.startswith("vcol:"):
            c = vault.collection(p[5:])
            return bool(e.get("vault")) and bool(c) and self._in_col(e, c, vault.collections)
        if p in ("fav", "marked"):
            return bool(e.get(p))
        if p == "dups":
            return e.get("dup") in self._dup_groups()
        if p in ("image", "video"):
            return e.get("kind") == p and not self._filed(e)
        if p.startswith("col:"):
            c = self.history.collection(p[4:])
            return bool(c) and self._in_col(e, c)
        return not self._filed(e)

    def _go(self, key):
        if not key:
            return
        self._fold(self._group(key))
        self.place = key
        self.stack = None
        self.fill()

    def _new_collection(self, ids=None, parent=None):
        name, ok = QInputDialog.getText(self, "New sub-collection" if parent else "New collection", "Name:")
        if not ok or not name.strip():
            return None
        c = self.history.add_collection(name, parent=parent)
        if ids:
            self.history.set_in_collection(ids, c["id"], True)
        self.place = "col:" + c["id"]
        self._open = self._group(self.place)
        self._fill_nav()
        self.fill()
        return c

    def _nav_menu(self, pos):
        it = self.nav.itemAt(pos)
        key = it.data(Qt.ItemDataRole.UserRole) if it else None
        if key == "vault" and vault.is_open():
            m = QMenu(self)
            m.addAction(icons.icon("plus", "#A1A1AA", 16), "New vault collection…").triggered.connect(
                lambda: self._new_vcol())
            m.exec(self.nav.mapToGlobal(pos))
            return
        if key and key.startswith("vcol:") and vault.is_open():
            c = vault.collection(key[5:])
            if c:
                m = QMenu(self)
                m.addAction("Rename…").triggered.connect(lambda: self._rename_vcol(c))
                if folders.can_hold(vault.collections, c):
                    m.addAction(icons.icon("plus", "#A1A1AA", 16), "New sub-collection…").triggered.connect(
                        lambda: self._new_vcol(parent=c["id"]))
                self._folder_menu(m, "vcol:", c)
                m.addSeparator()
                m.addAction(icons.icon("trash", "#FF8A8A", 16), "Delete the collection (keeps its pictures)"
                            ).triggered.connect(lambda: self._del_vcol(c))
                m.addAction(icons.icon("plus", "#A1A1AA", 16), "New vault collection…").triggered.connect(
                    lambda: self._new_vcol())
                m.exec(self.nav.mapToGlobal(pos))
            return
        if not key or not key.startswith("col:"):
            return
        c = self.history.collection(key[4:])
        m = QMenu(self)
        m.addAction("Rename…").triggered.connect(lambda: self._rename(c))
        if folders.can_hold(self.history.collections, c) and not c.get("smart"):
            m.addAction(icons.icon("plus", "#A1A1AA", 16), "New sub-collection…").triggered.connect(
                lambda: self._new_collection(parent=c["id"]))
        self._folder_menu(m, "col:", c)
        m.addSeparator()
        m.addAction(icons.icon("trash", "#FF8A8A", 16), "Delete the collection (keeps its pictures)").triggered.connect(
            lambda: self._del_collection(c))
        m.exec(self.nav.mapToGlobal(pos))

    # ---- vault collections
    def _new_vcol(self, ids=None, parent=None):
        name, ok = QInputDialog.getText(self, "New sub-collection" if parent else "New vault collection", "Name:")
        if not ok or not name.strip() or not vault.is_open():
            return None
        c = vault.add_collection(name, parent=parent)
        if ids:
            vault.set_in_collection(ids, c["id"], True)
        self.place = "vcol:" + c["id"]
        self._open = self._group(self.place)
        self._fill_nav()
        self.fill()
        return c

    def _rename_vcol(self, c):
        name, ok = QInputDialog.getText(self, "Rename collection", "Name:", text=c["name"])
        if ok and name.strip():
            vault.rename_collection(c["id"], name)
            self._fill_nav()

    def _del_vcol(self, c):
        kids = " Its sub-collections move up one level." if folders.children(vault.collections, c["id"]) else ""
        if QMessageBox.question(self, "Collection", f"Delete the collection '{c['name']}'? Its pictures and videos stay "
                                                    f"in the vault.{kids}") == QMessageBox.StandardButton.Yes:
            if self.place == "vcol:" + c["id"]:
                self.place = "vault"
            vault.remove_collection(c["id"])
            self._fill_nav()
            self.fill()

    def _vcol_menu(self, entries, pos=None):
        """Vault collections for vault pictures: in or out (ticks), or a new one."""
        if not entries or not vault.is_open():
            return
        m = QMenu(self)
        for c in folders.ordered(vault.collections):
            inside = all(c["id"] in (e.get("cols") or []) for e in entries)
            a = m.addAction(_menu_name(vault.collections, c))
            a.setCheckable(True)
            a.setChecked(inside)
            a.triggered.connect(lambda _=False, c=c, inside=inside: self._vcol_set(entries, c, not inside))
        if vault.collections:
            m.addSeparator()
        m.addAction(icons.icon("plus", "#A1A1AA", 16), "New vault collection…").triggered.connect(
            lambda: self._new_vcol([e["id"] for e in entries]))
        m.exec(pos or self.col_btn.mapToGlobal(self.col_btn.rect().bottomLeft()))

    def _vcol_set(self, entries, c, on):
        vault.set_in_collection([e["id"] for e in entries], c["id"], on)
        self._fill_nav()
        self.fill()
        self.app.toast(f"{'Added to' if on else 'Taken out of'} {c['name']}.", "ok")

    def _rename(self, c):
        name, ok = QInputDialog.getText(self, "Rename collection", "Name:", text=c["name"])
        if ok and name.strip():
            self.history.rename_collection(c["id"], name)

    def _del_collection(self, c):
        kids = " Its sub-collections move up one level." if folders.children(self.history.collections,
                                                                             c["id"]) else ""
        if QMessageBox.question(self, "Collection", f"Delete the collection '{c['name']}'? Its pictures and videos stay "
                                                    f"in the gallery.{kids}") == QMessageBox.StandardButton.Yes:
            if self.place == "col:" + c["id"]:
                self.place = "all"
            self.history.remove_collection(c["id"])
            self.fill()

    # ------------------------------------------------------------------ filters
    def _filter_menu(self):
        items = self.history.items
        models = sorted({e.get("model") for e in items if e.get("model")}, key=lambda x: nice_name(x).lower())
        loras = sorted({x for e in items for x in (e.get("loras") or []) if x}, key=lambda x: nice_name(x).lower())
        m = QMenu(self)
        mm = m.addMenu(icons.icon("image", "#A1A1AA", 16), "Checkpoint / model")
        for x in models:
            a = mm.addAction(nice_name(x))
            a.setCheckable(True)
            a.setChecked(self.flt.get("model") == x)
            a.triggered.connect(lambda _=False, x=x: self._set_filter("model", x))
        if not models:
            mm.addAction("Nothing yet").setEnabled(False)
        lm = m.addMenu(icons.icon("lora", "#A1A1AA", 16), "LoRA")
        for x in loras:
            a = lm.addAction(nice_name(x))
            a.setCheckable(True)
            a.setChecked(self.flt.get("lora") == x)
            a.triggered.connect(lambda _=False, x=x: self._set_filter("lora", x))
        if not loras:
            lm.addAction("Nothing yet").setEnabled(False)
        if self.flt:
            m.addSeparator()
            m.addAction("Clear filters").triggered.connect(lambda: (self.flt.clear(), self.fill()))
        m.exec(self.filter_btn.mapToGlobal(self.filter_btn.rect().bottomLeft()))

    def _set_filter(self, k, v):
        if self.flt.get(k) == v:
            self.flt.pop(k, None)
        else:
            self.flt[k] = v
        self.fill()

    def _chips(self):
        while self.chip_lay.count():
            w = self.chip_lay.takeAt(0).widget()
            if w and w is not self.save_smart:
                w.deleteLater()
        for k, title in (("model", "Model"), ("lora", "LoRA")):
            if self.flt.get(k):
                c = chip(f"{title}: {nice_name(self.flt[k])}   ✕", None, False, "Remove this filter")
                c.clicked.connect(lambda _=False, k=k: (self.flt.pop(k, None), self.fill()))
                self.chip_lay.addWidget(c)
        active = bool(self.flt) or bool(self.search.text().strip())
        self.chip_lay.addWidget(self.save_smart)
        self.save_smart.setVisible(active)
        self.chip_lay.addStretch(1)
        self.chips.setVisible(active)

    def _current_filter(self):
        f = dict(self.flt)
        if self.search.text().strip():
            f["q"] = self.search.text().strip()
        if self.place in ("fav", "marked"):
            f[self.place] = True
        elif self.place in ("image", "video"):
            f["kind"] = self.place
        return f

    def _save_smart(self):
        f = self._current_filter()
        name, ok = QInputDialog.getText(self, "Smart collection", "Name (it always shows everything that fits the "
                                                                  "current search and filters):")
        if ok and name.strip():
            c = self.history.add_collection(name, smart=f)
            self.flt.clear()
            self.search.clear()
            self.place = "col:" + c["id"]
            self._fill_nav()
            self.fill()

    # ------------------------------------------------------------------ grid
    def _icon(self, e):
        key = (e["id"], self.thumb, bool(e.get("fav")), bool(e.get("marked")), e.get("store"), e.get("thumb"))
        if e.get("vault"):
            return self._vicon(e)
        if key not in self._icons:
            s = self.thumb * 2
            pm = QPixmap(e.get("thumb") or e["file"])
            out = QPixmap(s, s)
            out.fill(Qt.GlobalColor.transparent)
            p = QPainter(out)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            path = QPainterPath()
            path.addRoundedRect(QRectF(0, 0, s, s), 20, 20)
            p.setClipPath(path)
            p.fillRect(out.rect(), T.col(T.SURFACE2))
            if not pm.isNull():
                pm = pm.scaled(s, s, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                if e.get("marked"):
                    p.setOpacity(0.38)
                p.drawPixmap((s - pm.width()) // 2, (s - pm.height()) // 2, pm)
                p.setOpacity(1.0)
            p.setClipping(False)
            if e.get("kind") == "video":
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(0, 0, 0, 150))
                p.drawRoundedRect(QRectF(14, s - 50, 92, 36), 12, 12)
                p.drawPixmap(QPointF(22, s - 44), icons.pixmap("play", 24, "#FFFFFF"))
                f = p.font()
                f.setPixelSize(22)
                f.setBold(True)
                p.setFont(f)
                p.setPen(T.col("#FFFFFF"))
                p.drawText(QRectF(50, s - 50, 56, 36), Qt.AlignmentFlag.AlignVCenter, f"{e.get('seconds', '')}s")
            if e.get("fav"):
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(0, 0, 0, 140))
                p.drawEllipse(QPointF(s - 34, 34), 22, 22)
                p.drawPixmap(QPointF(s - 50, 18), icons.pixmap("starf", 32, "#F5B041", dpr=1.0))
            if e.get("marked"):
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(T.col(T.BAD))
                p.drawEllipse(QPointF(34, 34), 22, 22)
                p.drawPixmap(QPointF(19, 19), icons.pixmap("trash", 30, "#FFFFFF", dpr=1.0))
            if e.get("store"):
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(0, 0, 0, 150))
                p.drawEllipse(QPointF(s - 34, s - 34), 22, 22)
                p.drawPixmap(QPointF(s - 49, s - 49), icons.pixmap("usb", 30, "#FFFFFF", dpr=1.0))
            if media.is_gif(e):
                _gif_mark(p, s)
            p.end()
            out.setDevicePixelRatio(2.0)
            self._icons[key] = QIcon(out)
        return self._icons[key]

    def _vicon(self, e):
        """A vault thumbnail: decrypted in the background (a lock tile until then), only ever in memory and
        forgotten when the vault locks."""
        if not hasattr(self, "_vthumbs"):
            self._vthumbs, self._vdata, self._vgen, self._vqueue, self._vbusy = {}, {}, 0, deque(), False
            self._vph = {}                              # the lock tiles shown until a thumbnail is decrypted
            self._vthumb_ready.connect(self._vthumb_done)
        key = self._vkey(e)
        if key in self._vthumbs:
            return self._vthumbs[key]
        if e["id"] in self._vdata:
            self._vthumbs[key] = self._vrender(e, self._vdata[e["id"]])
            return self._vthumbs[key]
        self._vqueue.append(e)
        if not self._vbusy:
            self._vbusy = True
            threading.Thread(target=self._vwork, args=(self._vgen,), daemon=True).start()
        ph = (e.get("kind"), self.thumb)
        if ph not in self._vph:
            self._vph[ph] = self._vrender(e, None)
        return self._vph[ph]

    def _vwork(self, gen):
        while gen == self._vgen:
            try:
                e = self._vqueue.popleft()
            except IndexError:
                self._vbusy = False
                if not self._vqueue:                    # nothing came in while it was stopping
                    return
                self._vbusy = True
                continue
            try:
                data = vault.read(e, "thumb_blob") or b""
            except Exception:
                data = b""
            try:
                self._vthumb_ready.emit(e["id"], gen, data)
            except RuntimeError:                        # the window closed meanwhile
                return
        self._vbusy = False

    def _vthumb_done(self, eid, gen, data):
        if gen != self._vgen or not vault.is_open():
            return
        self._vdata[eid] = data
        e = vault.get(eid)
        if e is None:
            return
        ic = self._vthumbs[self._vkey(e)] = self._vrender(e, data)
        groups = self._dup_groups()
        if not self.stack and e.get("dup") in groups:
            ic = self._stack_icon(e, len(groups[e["dup"]]))
        it = self._rows.get(eid)
        if it is not None:
            try:
                it.setIcon(ic)
            except RuntimeError:                        # the grid was refilled meanwhile
                pass

    def _vkey(self, e):
        return (e["id"], self.thumb, bool(e.get("fav")), bool(e.get("marked")), e.get("store"))

    def _vrender(self, e, data):
        s = self.thumb * 2
        src = QPixmap()
        if data:
            src.loadFromData(data)
        out = QPixmap(s, s)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, s, s), 20, 20)
        p.setClipPath(path)
        p.fillRect(out.rect(), T.col(T.SURFACE2))
        if not src.isNull():
            src = src.scaled(s, s, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                             Qt.TransformationMode.SmoothTransformation)
            if e.get("marked"):
                p.setOpacity(0.38)
            p.drawPixmap((s - src.width()) // 2, (s - src.height()) // 2, src)
            p.setOpacity(1.0)
        p.setClipping(False)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 150))
        p.drawEllipse(QPointF(s - 34, s - 34), 22, 22)
        p.drawPixmap(QPointF(s - 49, s - 49), icons.pixmap("lock", 30, "#FFFFFF", dpr=1.0))
        if e.get("kind") == "video":
            p.drawEllipse(QPointF(34, s - 34), 22, 22)
            p.drawPixmap(QPointF(21, s - 47), icons.pixmap("play", 26, "#FFFFFF", dpr=1.0))
        if media.is_gif(e):
            _gif_mark(p, s)
            p.setBrush(QColor(0, 0, 0, 150))
        if e.get("marked"):
            p.setBrush(T.col(T.BAD))
            p.drawEllipse(QPointF(34, 34), 22, 22)
            p.drawPixmap(QPointF(19, 19), icons.pixmap("trash", 30, "#FFFFFF", dpr=1.0))
            p.setBrush(QColor(0, 0, 0, 150))
        elif e.get("store"):
            p.drawEllipse(QPointF(34, 34), 22, 22)
            p.drawPixmap(QPointF(19, 19), icons.pixmap("usb", 30, "#FFFFFF", dpr=1.0))
        if e.get("fav"):
            p.drawEllipse(QPointF(s - 34, 34), 22, 22)
            p.drawPixmap(QPointF(s - 50, 18), icons.pixmap("starf", 32, "#F5B041", dpr=1.0))
        p.end()
        out.setDevicePixelRatio(2.0)
        return QIcon(out)

    def _move_menu(self, m, sel):
        """Move to: this PC or one of the drives (Settings, Drives)."""
        if not stores.all_stores():
            return
        sub = m.addMenu(icons.icon("usb", "#A1A1AA", 16), "Move to")
        here = {e.get("store") or None for e in sel}
        a = sub.addAction(icons.icon("monitor", "#A1A1AA", 16), "This PC")
        a.setEnabled(here != {None})
        a.triggered.connect(lambda: self.app.move_to_store(sel, None))
        for s in stores.all_stores():
            a = sub.addAction(icons.icon("usb", "#A1A1AA", 16), stores.label(s))
            a.setEnabled(bool(stores.root(s["id"])) and here != {s["id"]})
            a.triggered.connect(lambda _=False, sid=s["id"]: self.app.move_to_store(sel, sid))

    def drives_changed(self):
        """A drive plugged in or out, or pictures moved: tiles, places and counts again."""
        self._icons.clear()
        if hasattr(self, "_vthumbs"):
            self._vthumbs = {}
        if self.place.startswith("store:") and self.place != "store:pc" and not stores.root(self.place[6:]):
            self.place = "all"
        self._changed()

    # ---- importing from outside
    def _import(self):
        from PySide6.QtWidgets import QFileDialog
        exts = " ".join("*" + x for x in self.app.IMPORT_EXT)
        files, _f = QFileDialog.getOpenFileNames(self, "Import pictures and videos", "", f"Pictures and videos ({exts})")
        if files:
            self.import_to(self.place, files)

    def import_to(self, key, paths):
        """Files from outside into a place: the vault (or one of its collections), a drive, a collection, or
        simply the gallery."""
        key = key or "all"
        if not paths:
            return
        if key == "vault" or key.startswith("vcol:"):
            self.app.import_files(paths, into_vault=True, col=key[5:] if key.startswith("vcol:") else None)
        elif key.startswith("store:") and key != "store:pc":
            self.app.import_files(paths, sid=key[6:])
        elif key.startswith("col:") and not (self.history.collection(key[4:]) or {}).get("smart"):
            self.app.import_files(paths, col=key[4:])
        else:
            self.app.import_files(paths)

    def _sorted(self, items):
        k = self.sort.currentData()
        if k == "old":
            return sorted(items, key=lambda e: e.get("created", ""))
        if k == "model":
            return sorted(items, key=lambda e: (nice_name(e.get("model") or "~").lower(), e.get("created", "")),
                          reverse=False)
        if k == "lora":
            return sorted(items, key=lambda e: (nice_name((e.get("loras") or ["~"])[0]).lower(), e.get("created", "")))
        if k == "preset":
            order = {"ultra": 0, "fast": 1, "draft": 1, "balanced": 2, "quality": 3, "best": 4}
            return sorted(items, key=lambda e: (order.get(e.get("preset"), 9), e.get("created", "")))
        if k == "type":
            return sorted(items, key=lambda e: (e.get("kind", ""), e.get("created", "")))
        if k == "size":
            return sorted(items, key=lambda e: -(int(e.get("w") or 0) * int(e.get("h") or 0)))
        out = sorted(items, key=lambda e: e.get("created", ""), reverse=True)
        if k == "dups":                         # stacks of look-alikes on top, newest first in each part
            groups = self._dup_groups()
            out.sort(key=lambda e: e.get("dup") not in groups)
        return out

    def fill(self):
        self._dirty = False
        f = dict(self.flt)
        if self.search.text().strip():
            f["q"] = self.search.text().strip()
        in_vault = self.place == "vault" or self.place.startswith("vcol:")
        source = (vault.entries if vault.is_open() else []) if in_vault else self.history.items
        if self.place.startswith("store:") or self.place in ("fav", "marked"):
            source = list(self.history.items) + (list(vault.entries) if vault.is_open() else [])
        groups = self._dup_groups()
        if self.stack not in groups:
            self.stack = None
        if self.stack:
            items = self._sorted(list(groups[self.stack]))
        else:
            items = [e for e in source if self._in_place(e) and _matches(e, f)]
            items = self._sorted(items)
            seen, piled = set(), []         # look-alikes are one pile of pictures: only the top one shows
            for e in items:
                g = e.get("dup")
                if g in groups:
                    if g in seen:
                        continue
                    seen.add(g)
                piled.append(e)
            items = piled
        self.stack_bar.setVisible(bool(self.stack))
        if self.stack:
            self.stack_text.setText(f"A stack of {len(items)}: press Keep on what should stand alone, X marks for deletion.")
        keep = self.cur["id"] if self.cur else None
        self._shown = items[:5000]
        self.grid.blockSignals(True)
        self.grid.clear()
        self._rows = {}
        self.grid.setIconSize(QSize(self.thumb, self.thumb))
        self.grid.setGridSize(QSize(self.thumb + 14, self.thumb + 14))
        self._later = {}
        for row, e in enumerate(self._shown):
            piled = not self.stack and e.get("dup") in groups
            make = (lambda e=e: self._stack_icon(e, len(groups[e["dup"]]))) if piled else (lambda e=e: self._icon(e))
            icon = self._cached_icon(e, piled, groups)
            it = QListWidgetItem(icon if icon is not None else self._blank_icon(), "")
            if icon is None:
                self._later[row] = (it, make)
            it.setData(Qt.ItemDataRole.UserRole, e["id"])
            self.grid.addItem(it)
            self._rows[e["id"]] = it
            if e["id"] == keep:
                self.grid.setCurrentItem(it)
        self.grid.blockSignals(False)
        if self._later:
            self._later_timer.start()
        self.count.setText(f"{len(items)} item{'s' if len(items) != 1 else ''}")
        self.grid.setVisible(bool(items))
        self.empty.setVisible(not items)
        self.empty.setText({"fav": "No favourites yet. Press F (or the star) on anything you like.",
                            "store:pc": "Nothing here.",
                            "marked": "Nothing marked. Press X on what should go, then delete them all at once here.",
                            }.get(self.place, "Nothing here yet. Everything you generate shows up here, with its "
                                              "settings." if not (f or self.place.startswith("col:")) else
                                  "Nothing fits here."))
        if self.place.startswith("store:") and self.place != "store:pc" and not items:
            self.empty.setText("Nothing on this drive yet. Right click pictures (vault ones too), Move to, or drop "
                               "pictures from a folder here.")
        locked = in_vault and not vault.is_open()
        self.lockpanel.setVisible(locked)
        self.vbar.setVisible(in_vault and vault.is_open())
        self.vbar_text.setText(f"{len(vault.entries)} in the vault  ·  decrypted only in memory, never to disk")
        if locked:
            self.grid.hide()
            self.empty.hide()
            made = vault.exists()
            self.lock_title.setText("The vault is locked" if made else "Your vault")
            self.lock_text.setText("Unlock it to see what is inside." if made else
                                   "A place for pictures and videos only you can open: encrypted with your password "
                                   "(Argon2id + AES-256-GCM), only ever decrypted in memory. Turn on Private next to "
                                   "Generate to make things straight into it, or move pictures in from the gallery.")
            self.lock_btn.setText("Unlock" if made else "Make the vault")
        elif in_vault and not items:
            self.empty.setText("The vault is empty. Turn on Private (the lock next to Generate) or use 'To vault' on a "
                               "picture.")
        marked = sum(1 for e in self.history.items if e.get("marked")) + \
            (sum(1 for e in vault.entries if e.get("marked")) if vault.is_open() else 0)
        self.banner.setVisible(self.place == "marked" and marked > 0)
        if in_vault and vault.is_open():
            marked = sum(1 for e in vault.entries if e.get("marked"))
            self.banner.setVisible(marked > 0)
        self.banner_text.setText(f"{marked} marked for deletion")
        self._chips()
        if self.cur and (not self._get(self.cur["id"]) or self.cur["id"] not in {e["id"] for e in self._shown}):
            self.cur = None
            self.player.message("Pick something", "Its settings show here.")
            self.name.setText("")
            self.meta.setText("")
            self.prompt.setPlainText("")
        self._enable()

    # ------------------------------------------------------------------ details
    def show(self, eid):
        e = self._get(eid)
        if e is None:
            return
        self.cur = e
        self.name.setText((e.get("name") or f"Private {'video' if e.get('kind') == 'video' else 'picture'}")
                         if e.get("vault") else nice_name(e["file"]))
        p = e.get("params") or {}
        bits = [f"{e.get('w')} × {e.get('h')}", f"seed {e.get('seed')}" if e.get("seed") is not None else "",
                nice_name(e.get("model") or "")]
        if e.get("kind") == "video":
            bits[1:1] = [f"{e.get('seconds')} s · {int(e.get('fps', 16))} fps · {e.get('loop', '')}"]
        else:
            bits.append(p.get("preset", ""))
        if e.get("loras"):
            bits.append("LoRAs: " + ", ".join(nice_name(x) for x in e["loras"] if x))
        cols = [self.history.collection(c) for c in e.get("cols") or []]
        if any(cols):
            bits.append("In: " + ", ".join(c["name"] for c in cols if c))
        bits.append(e.get("created", ""))
        if e.get("took"):
            bits.append(f"made in {e['took']:.0f}s")
        self.meta.setText("  ·  ".join(b for b in bits if b))
        self.prompt.setPlainText(e.get("final_prompt") or e.get("prompt") or "")
        gif = media.is_gif(e)
        self.gif_row.hide()
        if not self.stack and e["kind"] == "image" and not gif and e.get("dup") in self._dup_groups():
            pile = self._dup_groups()[e["dup"]]
            self.player.show_image(self._collage([e] + [x for x in pile if x is not e]), f"Stack of {len(pile)}")
        elif e.get("vault"):
            if e["kind"] == "video":
                self.player.message("Loading…")
                self.loader.load(e["id"], None, e)
            else:
                pm = QPixmap()
                pm.loadFromData(vault.read(e))
                self.player.show_image(pm, "In the vault")
                if gif:
                    self.loader.load(e["id"], None, gif=e)
        elif gif:
            self.player.show_image(e["file"])
            self.loader.load(e["id"], e["file"], gif=e)
        elif e["kind"] == "video":
            self.player.show_image(e.get("thumb") or "", "Loading…", fade=False)
            self.loader.load(e["id"], e["file"])
        else:
            self.player.show_image(e["file"])
        self._flags_ui()
        self._enable()

    def _flags_ui(self):
        e = self.cur or {}
        self.fav_btn.setIcon(icons.icon("starf" if e.get("fav") else "star", "#F5B041" if e.get("fav") else "#A1A1AA", 17))
        self.mark_btn.setIcon(icons.icon("trash", "#FF6B6B" if e.get("marked") else "#A1A1AA", 17))
        self.fav_btn.setToolTip("Favourite (F)" + ("  ·  on" if e.get("fav") else ""))
        self.mark_btn.setToolTip("Marked for deletion (X) - delete all marked ones from 'Marked for deletion'"
                                 if e.get("marked") else "Mark for deletion (X)")

    def _loaded(self, key, frames, fps):
        if self.cur and self.cur["id"] == key and frames:
            self.player.play(frames, fps, f"{fps:.0f} fps")
            if media.is_gif(self.cur):
                self._gif_ui(fps)

    # ---- GIFs: their speed
    def _gif_ui(self, fps):
        e = self.cur
        self.gif_fps.blockSignals(True)
        self.gif_fps.setValue(int(round(fps)))
        self.gif_fps.blockSignals(False)
        own = bool(e.get("gif_fps"))
        self.gif_note.setText("· its own" if own else "· from Settings")
        self.gif_reset.setVisible(own)
        self.gif_row.show()

    def _gif_fps_set(self):
        e = self.cur
        if not e or not media.is_gif(e):
            return
        v = int(self.gif_fps.value())
        if v == int(round(media.gif_fps(e))):
            return
        self._gif_store(e, v)

    def _gif_fps_reset(self):
        if self.cur and media.is_gif(self.cur):
            self._gif_store(self.cur, None)

    def _gif_store(self, e, v):
        """Its own speed (None: the one from Settings), kept with it - in the vault's encrypted list for vault ones."""
        if e.get("vault"):
            vault.update(e["id"], gif_fps=v)
        else:
            self.history.update(e["id"], gif_fps=v)
            e = self.history.get(e["id"]) or e
        self.cur = e
        fps = media.gif_fps(e)
        if self.player.frames and len(self.player.frames) > 1:
            self.player.play(self.player.frames, fps, f"{fps:.0f} fps")
        self._gif_ui(fps)

    def _selected(self):
        sel = [self._get(i.data(Qt.ItemDataRole.UserRole)) for i in self.grid.selectedItems()]
        return [x for x in sel if x] or ([self.cur] if self.cur else [])

    def _sel_changed(self):
        sel = self._selected()
        n = len(sel)
        vids = len([e for e in sel if e["kind"] == "video"])
        pics = n - vids
        self.multi_row.setVisible(n > 1)
        self.multi.setText(f"{n} selected  ·  F, X and Del work on all of them")
        self.multi_join.setVisible(vids > 1)
        self.multi_anim.setVisible(pics > 0)
        self.multi_side.setVisible(self._side_ok(sel))

    def _enable(self):
        on = self.cur is not None
        for k, b in self.b.items():
            b.setEnabled(on)
        for b in (self.fav_btn, self.mark_btn, self.col_btn):
            b.setEnabled(on)
        # nothing picked: the buttons of a normal picture (greyed out)
        img = not on or self.cur["kind"] == "image"
        inv = on and bool(self.cur.get("vault"))
        self.b["animate"].setVisible(img)
        in_pile = on and self.cur.get("dup") in self._dup_groups()
        self.b["stack"].setVisible(in_pile and not self.stack)
        self.b["keep"].setVisible(in_pile and bool(self.stack))
        self.b["keep"].setToolTip("Out of the stack: it stands alone again and won't be stacked next time")
        self.b["start"].setVisible(img)
        self.b["start"].setToolTip("A new picture from this one: the Image page with it as the start picture")
        self.b["upscale"].setVisible(img)
        self.b["inpaint"].setVisible(img)
        self.b["extend"].setVisible(not img)
        self.b["compare"].setVisible(on and bool(self.cur.get("group")) and not inv)
        self.b["folder"].setVisible(True)
        self.b["move_vault"].setVisible(not inv)
        self.b["take_out"].setVisible(inv)
        for b in (self.fav_btn, self.mark_btn):
            b.setVisible(True)
        self.b["folder"].setToolTip("Show where its encrypted file is" if inv else "Show in folder")
        self.col_btn.setToolTip("Vault collections" if inv else "Collections")
        if hasattr(self, "multi_row"):
            self._sel_changed()

    # ------------------------------------------------------------------ actions
    def _flag(self, key):
        sel = self._selected()
        if not sel:
            return
        on = self.app.toggle_flag(sel, key)
        if key == "marked" and on and len(sel) == 1 and self.place not in ("marked",):
            self._next()                # culling: on to the next one

    def _next(self):
        r = self.grid.currentRow()
        if 0 <= r < self.grid.count() - 1:
            self.grid.setCurrentRow(r + 1)

    def _in_vault(self):
        return self.place == "vault" or self.place.startswith("vcol:")

    def _unmark_all(self):
        if vault.is_open() and (self._in_vault() or self.place == "marked"):
            ids = [x["id"] for x in vault.entries if x.get("marked")]
            if ids:
                vault.update_many(ids, marked=False)
                self.vault_flags(ids)
            if self._in_vault():
                return
        was = [x for x in self.history.items if x.get("marked")]
        for e in was:
            self.history.update(e["id"], marked=False)
        self.fill()
        if was:
            def again():
                for e in was:
                    self.history.update(e["id"], marked=True)
                self.fill()
            self.app.toasts.show_toast(f"Unmarked {len(was)}.", "info", 8000, ("Undo", again))

    def _side_ok(self, sel):
        return 2 <= len(sel) <= 4 and all(e.get("kind") == "image" and not e.get("vault") for e in sel)

    def _side_by_side(self):
        from .compare import CompareDialog
        sel = self._selected()
        if self._side_ok(sel):
            CompareDialog(self, [e["file"] for e in sel]).exec()

    def _delete_marked(self):
        if vault.is_open() and (self._in_vault() or self.place == "marked"):
            marked = [x for x in vault.entries if x.get("marked")]
            if marked:
                self.app.delete_vault(marked)
            if self._in_vault():
                return
        marked = [x for x in self.history.items if x.get("marked")]
        if marked:
            self.app.delete_entries(marked)

    def vault_flags(self, ids):
        """Favourite / marked changed on vault items: their tiles, the order and the banner again."""
        if hasattr(self, "_vthumbs"):
            self._vthumbs = {k: v for k, v in self._vthumbs.items() if k[0] not in set(ids)}
        if self.cur and self.cur.get("vault"):
            self.cur = vault.get(self.cur["id"]) or self.cur
            self._flags_ui()
        self.fill()

    def _col_menu(self, entries=None, pos=None):
        entries = entries or self._selected()
        if not entries:
            return
        if entries[0].get("vault"):
            return self._vcol_menu([e for e in entries if e.get("vault")], pos)
        m = QMenu(self)
        manual = [c for c in folders.ordered(self.history.collections) if not c.get("smart")]
        for c in manual:
            inside = all(c["id"] in (e.get("cols") or []) for e in entries)
            a = m.addAction(_menu_name(self.history.collections, c))
            a.setCheckable(True)
            a.setChecked(inside)
            a.triggered.connect(lambda _=False, c=c, inside=inside: self.history.set_in_collection(
                [e["id"] for e in entries], c["id"], not inside))
        if manual:
            m.addSeparator()
        m.addAction(icons.icon("plus", "#A1A1AA", 16), "New collection…").triggered.connect(
            lambda: self._new_collection([e["id"] for e in entries]))
        m.exec(pos or self.col_btn.mapToGlobal(self.col_btn.rect().bottomLeft()))

    def _act(self, k):
        if not self.cur:
            return
        if k == "copyprompt" and self.cur.get("vault"):
            self.app.result_action(k, self.cur, self)
            return
        if k == "copyprompt":
            from PySide6.QtWidgets import QApplication
            QApplication.clipboard().setText(self.cur.get("prompt") or "")
            self.app.toast("Prompt copied.", "ok")
            return
        if k == "delete":
            sel = self._selected()
            vsel = [e for e in sel if e.get("vault")]
            psel = [e for e in sel if not e.get("vault")]
            if vsel:
                self.app.delete_vault(vsel)
            if psel:
                self.app.delete_entries(psel)
            return
        if k == "move_vault":
            self.app.move_to_vault([e for e in self._selected() if not e.get("vault")])
            return
        if k == "trimcrop":
            self.app.edit_entry(self.cur)
            return
        if k == "export":
            self.app.export_entries(self._selected())
            return
        if k == "stack":
            self._enter_stack(self.cur.get("dup"))
            return
        if k == "keep":
            self._keep(self.cur)
            return
        if k == "take_out":
            self.app.take_out_of_vault([e for e in self._selected() if e.get("vault")])
            return
        self.app.result_action(k, self.cur, self)

    def _dup_groups(self):
        """Stack number -> its pictures (a stack of one is no stack). Counted once per change."""
        if self._dup_cache is None:
            out = {}
            for e in list(self.history.items) + (list(vault.entries) if vault.is_open() else []):
                if e.get("dup"):
                    out.setdefault(e["dup"], []).append(e)
            self._dup_cache = {g: v for g, v in out.items() if len(v) > 1}
        return self._dup_cache

    def _collage(self, pile):
        """The preview of a stack: up to 4 of its pictures; the 4th says how many more there are."""
        n = len(pile)
        w, gap = 900, 12
        half = (w - gap) // 2
        show = pile[:4]
        h = half if n == 2 else w
        rects = {2: [(0, 0, half, half), (half + gap, 0, half, half)],
                 3: [(0, 0, half, half), (half + gap, 0, half, half), (0, half + gap, w, half)]}.get(
            len(show), [(0, 0, half, half), (half + gap, 0, half, half), (0, half + gap, half, half),
                        (half + gap, half + gap, half, half)])
        out = QPixmap(w, h)
        out.fill(Qt.GlobalColor.transparent)
        p = QPainter(out)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for i, (e, (x, y, rw, rh)) in enumerate(zip(show, rects)):
            if e.get("vault"):
                pm = QPixmap()
                try:
                    pm.loadFromData(getattr(self, "_vdata", {}).get(e["id"]) or vault.read(e, "thumb_blob") or b"")
                except Exception:
                    pass
            else:
                pm = QPixmap(e.get("thumb") or e["file"])
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(x, y, rw, rh), 22, 22)
            p.save()
            p.setClipPath(clip)
            p.fillRect(QRectF(x, y, rw, rh), T.col(T.SURFACE2))
            if not pm.isNull():
                pm = pm.scaled(rw, rh, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
                p.drawPixmap(x + (rw - pm.width()) // 2, y + (rh - pm.height()) // 2, pm)
            if i == 3 and n > 4:
                p.fillRect(QRectF(x, y, rw, rh), QColor(0, 0, 0, 170))
                f = QFont(self.font())
                f.setPixelSize(96)
                f.setBold(True)
                p.setFont(f)
                p.setPen(QColor(255, 255, 255))
                p.drawText(QRectF(x, y, rw, rh), Qt.AlignmentFlag.AlignCenter, f"+{n - 3}")
            p.restore()
        p.end()
        return out

    def _blank_icon(self):
        key = ("blank", self.thumb, T.MODE)
        if key not in self._icons:
            s = self.thumb * 2
            out = QPixmap(s, s)
            out.fill(Qt.GlobalColor.transparent)
            p = QPainter(out)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.col(T.SURFACE2))
            p.drawRoundedRect(QRectF(0, 0, s, s), 20, 20)
            p.end()
            out.setDevicePixelRatio(2.0)
            self._icons[key] = QIcon(out)
        return self._icons[key]

    def _cached_icon(self, e, piled, groups):
        """Its picture if it is ready (or the vault's own way of making one), else None."""
        if e.get("vault"):
            return self._stack_icon(e, len(groups[e["dup"]])) if piled else self._vicon(e)
        key = (("stack", e["id"], len(groups[e["dup"]]), self.thumb, bool(e.get("fav")), bool(e.get("marked")), e.get("thumb"))
               if piled else (e["id"], self.thumb, bool(e.get("fav")), bool(e.get("marked")), e.get("store"), e.get("thumb")))
        return self._icons.get(key)

    def _load_later(self):
        """A few pictures per moment, starting with those on screen, so the window never freezes."""
        if not self._later:
            self._later_timer.stop()
            return
        top = self.grid.indexAt(QPoint(8, 8)).row()
        start = max(top, 0)
        near = [r for r in range(start, start + 48) if r in self._later][:6]
        for row in near or list(self._later)[:6]:
            it, make = self._later.pop(row)
            try:
                it.setIcon(make())
            except RuntimeError:        # the list was filled anew in the meantime
                pass

    def _stack_icon(self, e, n):
        """Its normal tile on top of two more, with how many there are."""
        key = ("stack", e["id"], n, self.thumb, bool(e.get("fav")), bool(e.get("marked")), e.get("thumb"))
        store = self._icons
        if e.get("vault"):
            # kept with the other decrypted vault tiles: in memory only, forgotten when the vault locks
            self._vicon(e)
            key += (e["id"] in self._vdata,)
            store = self._vthumbs
        if key not in store:
            s = self.thumb * 2
            out = QPixmap(s, s)
            out.fill(Qt.GlobalColor.transparent)
            p = QPainter(out)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            top = self._icon(e).pixmap(QSize(self.thumb, self.thumb))
            inner = int(s * 0.88)
            step = int(s * 0.05)
            p.setPen(QPen(T.col(T.BG), 3))
            for i, col in ((2, T.SURFACE3), (1, T.BORDER_HI)):
                p.setBrush(QColor(col))
                p.drawRoundedRect(QRectF(i * step, s - inner - i * step, inner, inner), 18, 18)
            p.drawPixmap(QRectF(0, s - inner, inner, inner), top, QRectF(top.rect()))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(T.accent())
            r = QRectF(s - 84, s - 62, 72, 48)
            p.drawRoundedRect(r, 24, 24)
            f = QFont(self.font())
            f.setPixelSize(28)
            f.setBold(True)
            p.setFont(f)
            p.setPen(T.on_accent())
            p.drawText(r, Qt.AlignmentFlag.AlignCenter, str(n))
            p.end()
            out.setDevicePixelRatio(2.0)
            store[key] = QIcon(out)
        return store[key]

    def _forget_dups(self, *_a):
        self._dup_cache = None

    def _enter_stack(self, g):
        self.stack = g
        self.fill()

    def _leave_stack(self):
        self.stack = None
        self.fill()

    def _keep(self, e):
        if e.get("vault"):
            vault.update(e["id"], dup=None, dup_keep=True)
            self._dup_cache = None
        else:
            self.history.update(e["id"], dup=None, dup_keep=True)
        self.fill()
        self._fill_nav()

    def _adopt(self, entries):
        """Pictures Claude made become yours: into the library, and out of Claude's reach."""
        for x in entries:
            self.history.update(x["id"], agent=False)
        self._fill_nav()
        self.fill()
        n = len(entries)
        self.app.toast(f"{'They are' if n != 1 else 'It is'} in your library now. Claude can't see "
                       f"{'them' if n != 1 else 'it'} any more.", "ok")

    def _dup_menu(self):
        """How strict: the same picture only, look-alikes (the same scene drawn again) or loosely alike."""
        from . import dup
        m = QMenu(self)
        m.setToolTipsVisible(True)
        cur = cfg.get("dup_level") or dup.DEFAULT
        for k in ("same", "alike", "loose"):
            a = m.addAction(dup.NAMES[k])
            a.setCheckable(True)
            a.setChecked(k == cur)
            a.setToolTip(dup.TIPS[k])
            a.triggered.connect(lambda _=False, k=k: (cfg.set("dup_level", k), self._find_dups(k)))
        m.exec(self.dup_btn.mapToGlobal(self.dup_btn.rect().topLeft()) - QPoint(0, m.sizeHint().height()))

    def _find_dups(self, level=None):
        from . import dup
        level = level or cfg.get("dup_level") or dup.DEFAULT
        if self._dup_busy:
            return
        scope = self._dup_scope()
        if not scope:
            self.app.toast("Nothing here to look through.", "info")
            return
        self._dup_busy = True
        self.app.toast(f"Looking for look-alikes among {len(scope)} here…", "info")
        items = [e for e in scope if not e.get("dup_keep")]
        plain = [e for e in items if not e.get("vault")]
        locked = [e for e in items if e.get("vault")]

        def from_vault(e):
            import io
            return io.BytesIO(vault.read(e, "thumb_blob") or b"")

        def work():
            res = []
            try:
                res = dup.groups(plain, level=level)
                if locked:                      # vault ones only among themselves, read in memory only
                    res += dup.groups(locked, load=from_vault, level=level)
            except Exception:
                pass
            self._dups_found.emit((scope, res))
        threading.Thread(target=work, daemon=True).start()

    def _dup_scope(self):
        """What Find duplicates looks through: only what the place that is open holds (the album or sub-album, the
        vault or one of its albums, a drive…). Duplicates: the gallery's stacks again (never the vault from there)."""
        ventries = list(vault.entries) if vault.is_open() else []
        if self.place == "dups":
            return [e for e in self.history.items if e.get("dup")]
        in_vault = self.place == "vault" or self.place.startswith("vcol:")
        source = ventries if in_vault else list(self.history.items)
        if self.place.startswith("store:") or self.place in ("fav", "marked"):
            source = list(self.history.items) + ventries
        return [e for e in source if self._in_place(e)]

    def _got_dups(self, found):
        from . import dup
        self._dup_busy = False
        scope, res = found
        open_ = vault.is_open()
        # what was looked through starts over; stacks elsewhere stay as they are
        old = [e for e in scope if e.get("dup")]
        for e in old:
            if not e.get("vault"):
                self.history.update(e["id"], dup=None)
        if open_:
            vault.update_many([e["id"] for e in old if e.get("vault")], dup=None)
        for pile in res:
            g = dup.new_id()
            if pile[0].get("vault"):
                if open_:
                    vault.update_many([e["id"] for e in pile], dup=g)
                continue
            for e in pile:
                self.history.update(e["id"], dup=g)
        self._dup_cache = None
        self.fill()
        self._fill_nav()
        n = len(res)
        self.app.toast(f"{n} stack{'s' if n != 1 else ''} of look-alikes. Nothing was deleted." if n else
                       "No look-alikes found.", "ok")

    def _view(self):
        if self.cur and not self.stack and self.cur.get("dup") in self._dup_groups():
            self._enter_stack(self.cur["dup"])
            return
        if self.cur:
            ids = [e["id"] for e in self._shown]
            i = ids.index(self.cur["id"]) if self.cur["id"] in ids else 0
            self.app.view(self._shown or [self.cur], i, on_move=self._follow)

    def _follow(self, e):
        """The viewer moved on: the gallery follows (selection + details)."""
        for i in range(self.grid.count()):
            if self.grid.item(i).data(Qt.ItemDataRole.UserRole) == e["id"]:
                self.grid.setCurrentRow(i)
                self.grid.scrollToItem(self.grid.item(i))
                break

    def _open(self, e):
        if e:
            os.startfile(e["file"])

    def _menu(self, pos):
        it = self.grid.itemAt(pos)
        if it is None:
            return
        e = self._get(it.data(Qt.ItemDataRole.UserRole))
        if e is None:
            return
        sel = self._selected() or [e]
        many = len(sel) > 1
        m = QMenu(self)
        if e.get("vault"):
            if not many:
                m.addAction(icons.icon("eye", "#A1A1AA", 16), "View").triggered.connect(self._view)
                m.addAction(icons.icon("refresh", "#A1A1AA", 16), "Reuse settings").triggered.connect(
                    lambda: self.app.result_action("reuse", e, self))
                if e["kind"] == "image":
                    for k, t, ic in (("animate", "Animate (private)", "video"), ("upscale", "Upscale (private)…", "scale"),
                                     ("inpaint", "Edit a part (private)…", "edit")):
                        m.addAction(icons.icon(ic, "#A1A1AA", 16), t).triggered.connect(
                            lambda _=False, k=k: self.app.result_action(k, e, self))
                else:
                    m.addAction(icons.icon("arrow", "#A1A1AA", 16), "Extend (private)").triggered.connect(
                        lambda: self.app.result_action("extend", e, self))
            allfav = all(x.get("fav") for x in sel)
            allmark = all(x.get("marked") for x in sel)
            m.addSeparator()
            m.addAction(icons.icon("starf" if not allfav else "star", "#F5B041", 16),
                        ("Remove from favourites" if allfav else "Favourite") + (f" ({len(sel)})" if many else "")
                        ).triggered.connect(lambda: self.app.toggle_flag(sel, "fav"))
            m.addAction(icons.icon("trash", "#FF8A8A", 16),
                        ("Unmark" if allmark else "Mark for deletion") + (f" ({len(sel)})" if many else "")
                        ).triggered.connect(lambda: self.app.toggle_flag(sel, "marked"))
            if not many:
                m.addAction(icons.icon("crop", "#A1A1AA", 16), "Trim, crop, turn…").triggered.connect(
                    lambda: self.app.edit_entry(e))
                m.addAction(icons.icon("folder", "#A1A1AA", 16), "Show where its file is").triggered.connect(
                    lambda: self.app.result_action("folder", e, self))
            m.addAction(icons.icon("layers", "#A1A1AA", 16), "Vault collections…").triggered.connect(
                lambda: self._vcol_menu(sel, self.grid.mapToGlobal(pos)))
            if self.place.startswith("vcol:"):
                c = vault.collection(self.place[5:])
                if c:
                    m.addAction(icons.icon("close", "#A1A1AA", 16), f"Take out of '{c['name']}'").triggered.connect(
                        lambda: self._vcol_set(sel, c, False))
            m.addAction(icons.icon("unlock", "#A1A1AA", 16), f"Take out of the vault{f' ({len(sel)})' if many else ''}"
                        ).triggered.connect(lambda: self.app.take_out_of_vault(sel))
            self._move_menu(m, sel)
            m.addAction(icons.icon("trash", "#FF8A8A", 16), f"Delete{f' {len(sel)} items' if many else ''}"
                        ).triggered.connect(lambda: self.app.delete_vault(sel))
            m.exec(self.grid.mapToGlobal(pos))
            return
        claude = [x for x in sel if x.get("agent")]
        if claude:
            m.addAction(icons.icon("download", "#A1A1AA", 16),
                        f"Move to my library{f' ({len(claude)})' if len(claude) > 1 else ''}").triggered.connect(
                lambda: self._adopt(claude))
            m.addSeparator()
        if not many:
            m.addAction(icons.icon("external", "#A1A1AA", 16), "Open").triggered.connect(lambda: self._open(e))
            m.addAction(icons.icon("refresh", "#A1A1AA", 16), "Reuse settings").triggered.connect(
                lambda: self.app.result_action("reuse", e, self))
        allfav = all(x.get("fav") for x in sel)
        allmark = all(x.get("marked") for x in sel)
        m.addAction(icons.icon("starf" if not allfav else "star", "#F5B041", 16),
                    ("Remove from favourites" if allfav else "Favourite") + (f" ({len(sel)})" if many else "")
                    ).triggered.connect(lambda: self.app.toggle_flag(sel, "fav"))
        m.addAction(icons.icon("trash", "#FF8A8A", 16),
                    ("Unmark" if allmark else "Mark for deletion") + (f" ({len(sel)})" if many else "")
                    ).triggered.connect(lambda: self.app.toggle_flag(sel, "marked"))
        m.addAction(icons.icon("layers", "#A1A1AA", 16), "Collections…").triggered.connect(
            lambda: self._col_menu(sel, self.grid.mapToGlobal(pos)))
        m.addSeparator()
        if not many:
            if e["kind"] == "image":
                m.addAction(icons.icon("video", "#A1A1AA", 16), "Animate").triggered.connect(
                    lambda: self.app.result_action("animate", e, self))
                m.addAction(icons.icon("scale", "#A1A1AA", 16), "Upscale…").triggered.connect(
                    lambda: self.app.result_action("upscale", e, self))
                m.addAction(icons.icon("edit", "#A1A1AA", 16), "Edit a part…").triggered.connect(
                    lambda: self.app.result_action("inpaint", e, self))
                m.addAction(icons.icon("copy", "#A1A1AA", 16), "Copy picture").triggered.connect(
                    lambda: self.app.result_action("copy", e, self))
            else:
                m.addAction(icons.icon("arrow", "#A1A1AA", 16), "Extend from last frame").triggered.connect(
                    lambda: self.app.result_action("extend", e, self))
            m.addAction(icons.icon("crop", "#A1A1AA", 16), "Trim, crop, turn…").triggered.connect(
                lambda: self.app.edit_entry(e))
            m.addAction(icons.icon("folder", "#A1A1AA", 16), "Show in folder").triggered.connect(
                lambda: self.app.result_action("folder", e, self))
            if e.get("group"):
                m.addAction(icons.icon("gallery", "#A1A1AA", 16), "Show the comparison").triggered.connect(
                    lambda: self.app.open_compare(e["group"]))
        if len([x for x in sel if x["kind"] == "video"]) > 1:
            m.addAction(icons.icon("film", "#A1A1AA", 16), "Join into one video").triggered.connect(
                lambda: self.app.join_entries(sel))
        if many and any(x["kind"] == "image" for x in sel):
            m.addAction(icons.icon("video", "#A1A1AA", 16), "Animate all").triggered.connect(
                lambda: self.app.animate_entries(sel))
        m.addSeparator()
        m.addAction(icons.icon("lock", "#A1A1AA", 16), f"Move to the vault{f' ({len(sel)})' if many else ''}"
                    ).triggered.connect(lambda: self.app.move_to_vault(sel))
        self._move_menu(m, sel)
        m.addAction(icons.icon("trash", "#FF8A8A", 16), f"Delete{f' {len(sel)} items' if many else ''}"
                    ).triggered.connect(lambda: self.app.delete_entries(sel))
        m.exec(self.grid.mapToGlobal(pos))
