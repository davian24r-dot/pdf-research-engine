try:
    import fitz
    from PIL import Image, ImageDraw
    from PyQt5.QtWidgets import *
    from PyQt5.QtCore import *
    from PyQt5.QtGui import *
except ImportError as e:
    print(f"Dependencias faltantes: {e}\n\npip3 install pymupdf pillow PyQt5")
    raise SystemExit

import sqlite3
import os
import sys
import json
import unicodedata
import threading
import subprocess
import platform
import tempfile
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed

# ── Constantes ──────────────────────────────────────────────────────────────
C_BG       = "#18181b"
C_SURFACE  = "#27272a"
C_SURFACE2 = "#3f3f46"
C_TEXT     = "#fafafa"
C_TEXT_DIM = "#a1a1aa"
C_BLUE     = "#3b82f6"
C_GREEN    = "#22c55e"
C_RED      = "#ef4444"
C_HLBG     = "#854d0e"
C_HLFG     = "#fef08a"
C_HEADER   = "#0f0f11"
ROW_ALT    = "#2d2d30"

IS_MAC = platform.system() == "Darwin"
FONT_FAMILY = ".AppleSystemUIFont" if IS_MAC else "Segoe UI"
MONO_FAMILY = "Menlo" if IS_MAC else "Consolas"

DATA_DIR  = Path.home() / ".pdf_research_engine"
DB_PATH   = DATA_DIR / "corpus.db"
HIST_PATH = DATA_DIR / "history.json"
DATA_DIR.mkdir(parents=True, exist_ok=True)

GLOBAL_SS = f"""
    * {{ font-family: "{FONT_FAMILY}"; }}
    QMainWindow, QWidget {{ background: {C_BG}; color: {C_TEXT}; }}
    QTabWidget::pane {{ border: none; background: {C_BG}; }}
    QTabBar::tab {{
        background: {C_SURFACE}; color: {C_TEXT_DIM}; padding: 8px 20px;
        border: none; font-weight: bold; font-size: 13px;
    }}
    QTabBar::tab:selected {{ background: {C_BG}; color: {C_TEXT}; }}
    QLineEdit {{
        background: {C_SURFACE}; color: {C_TEXT}; border: 1px solid {C_SURFACE2};
        border-radius: 4px; padding: 7px 10px; font-size: 14px;
    }}
    QLineEdit:focus {{ border: 1px solid {C_BLUE}; }}
    QPushButton {{
        background: {C_BLUE}; color: {C_TEXT}; border: none; border-radius: 4px;
        padding: 8px 18px; font-weight: bold; font-size: 13px;
    }}
    QPushButton:hover {{ background: #2563eb; }}
    QPushButton:disabled {{ background: {C_SURFACE2}; }}
    QPushButton[class="danger"] {{ background: {C_RED}; }}
    QPushButton[class="danger"]:hover {{ background: #dc2626; }}
    QPushButton[class="green"] {{ background: {C_GREEN}; }}
    QTreeWidget, QListWidget {{
        background: {C_SURFACE}; color: {C_TEXT}; border: none;
        font-size: 12px; alternate-background-color: {ROW_ALT};
    }}
    QTreeWidget::item:selected, QListWidget::item:selected {{
        background: {C_BLUE};
    }}
    QHeaderView::section {{
        background: {C_SURFACE2}; color: {C_TEXT_DIM}; border: none;
        padding: 5px 8px; font-weight: bold; font-size: 12px;
    }}
    QTextEdit, QPlainTextEdit {{
        background: {C_SURFACE}; color: {C_TEXT}; border: none;
        font-family: "{MONO_FAMILY}"; font-size: 12px; padding: 8px;
    }}
    QProgressBar {{
        background: {C_SURFACE2}; border: none; border-radius: 3px; height: 8px;
        text-align: center; color: transparent;
    }}
    QProgressBar::chunk {{ background: {C_BLUE}; border-radius: 3px; }}
    QScrollBar:vertical {{
        background: {C_BG}; width: 10px; border: none;
    }}
    QScrollBar::handle:vertical {{
        background: {C_SURFACE2}; border-radius: 5px; min-height: 30px;
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
    QSplitter::handle {{ background: {C_SURFACE2}; }}
    QLabel {{ color: {C_TEXT}; }}
"""


def normalize(text):
    nfkd = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in nfkd if unicodedata.category(c) != "Mn")
    return stripped.lower()


def init_db():
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA cache_size=-32000")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS docs (
            id INTEGER PRIMARY KEY, path TEXT UNIQUE, filename TEXT,
            num_pages INTEGER, size_kb REAL, added_at TEXT
        );
        CREATE TABLE IF NOT EXISTS pages (
            id INTEGER PRIMARY KEY, doc_id INTEGER, page_num INTEGER,
            content TEXT, norm_content TEXT,
            FOREIGN KEY(doc_id) REFERENCES docs(id) ON DELETE CASCADE
        );
    """)
    try:
        conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
            norm_content, content='pages', content_rowid='id',
            tokenize='unicode61 remove_diacritics 2')""")
    except Exception:
        conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
            norm_content, content='pages', content_rowid='id',
            tokenize='unicode61')""")
    conn.executescript("""
        CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
            INSERT INTO pages_fts(rowid, norm_content) VALUES (new.id, new.norm_content);
        END;
        CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
            INSERT INTO pages_fts(pages_fts, rowid, norm_content)
            VALUES ('delete', old.id, old.norm_content);
        END;
    """)
    conn.commit()
    return conn


def load_history():
    if HIST_PATH.exists():
        try:
            data = json.loads(HIST_PATH.read_text("utf-8"))
            if not isinstance(data, list):
                return []
            out = []
            for item in data:
                if isinstance(item, str):
                    out.append(item)
                elif isinstance(item, dict) and "query" in item:
                    out.append(item["query"])
            seen = set()
            deduped = []
            for q in out:
                if q not in seen:
                    seen.add(q)
                    deduped.append(q)
            return deduped[-50:]
        except Exception:
            return []
    return []


def save_history(history):
    HIST_PATH.write_text(json.dumps(history[-50:], ensure_ascii=False), "utf-8")


# ── Signals ─────────────────────────────────────────────────────────────────
class WorkerSignals(QObject):
    results = pyqtSignal(list, str)
    log = pyqtSignal(str, str)
    progress = pyqtSignal(int, int)
    done = pyqtSignal()
    preview = pyqtSignal(object, object)
    error = pyqtSignal(str)
    status_reset = pyqtSignal()


# ── Main Window ─────────────────────────────────────────────────────────────
class PDFResearchEngine(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("PDF Research Engine")
        self.resize(1440, 900)
        self.setMinimumSize(1000, 650)

        self.db = init_db()
        self.db_lock = threading.Lock()
        self.history = load_history()
        self.results_data = []
        self.current_doc_path = None
        self.current_page = 0
        self.current_total_pages = 0
        self.current_query = ""
        self.indexing = False
        self.signals = WorkerSignals()
        self.signals.results.connect(self._show_results)
        self.signals.log.connect(self._append_log)
        self.signals.progress.connect(self._update_progress)
        self.signals.done.connect(self._finish_indexing)
        self.signals.preview.connect(self._display_preview)
        self.signals.error.connect(lambda m: self.pv_info.setText(m))
        self.signals.status_reset.connect(lambda: self._set_status("Listo"))

        self._build_ui()
        self._refresh_index_tab()

    # ── UI ──────────────────────────────────────────────────────────────────
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        main_vbox = QVBoxLayout(central)
        main_vbox.setContentsMargins(0, 0, 0, 0)
        main_vbox.setSpacing(0)

        # Header
        header = QFrame()
        header.setFixedHeight(52)
        header.setStyleSheet(f"background: {C_HEADER};")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(16, 0, 16, 0)
        title = QLabel("PDF Research Engine")
        title.setStyleSheet(f"font-size: 17px; font-weight: bold; color: {C_TEXT}; background: transparent;")
        hl.addWidget(title)
        hl.addStretch()
        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet(f"color: {C_GREEN}; font-size: 11px; background: transparent;")
        self.status_label = QLabel("Listo")
        self.status_label.setStyleSheet(f"color: {C_GREEN}; font-size: 12px; background: transparent;")
        hl.addWidget(self.status_dot)
        hl.addWidget(self.status_label)
        main_vbox.addWidget(header)

        # Tabs
        self.tabs = QTabWidget()
        main_vbox.addWidget(self.tabs)

        self.tabs.addTab(self._build_search_tab(), "  Buscar  ")
        self.tabs.addTab(self._build_add_tab(), "  Agregar documentos  ")
        self.tabs.addTab(self._build_index_tab(), "  Índice  ")

    def _set_status(self, text, color=C_GREEN):
        self.status_label.setText(text)
        self.status_label.setStyleSheet(f"color: {color}; font-size: 12px; background: transparent;")
        self.status_dot.setStyleSheet(f"color: {color}; font-size: 11px; background: transparent;")

    # ── TAB BUSCAR ──────────────────────────────────────────────────────────
    def _build_search_tab(self):
        w = QWidget()
        vbox = QVBoxLayout(w)
        vbox.setContentsMargins(12, 10, 12, 6)

        # Search bar
        top = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Buscar en todos los PDFs…")
        self.search_input.returnPressed.connect(self._do_search)
        top.addWidget(self.search_input, 1)

        btn = QPushButton("Buscar")
        btn.setCursor(Qt.PointingHandCursor)
        btn.clicked.connect(self._do_search)
        top.addWidget(btn)

        self.result_count = QLabel("")
        self.result_count.setStyleSheet(f"color: {C_TEXT_DIM}; font-size: 12px;")
        top.addWidget(self.result_count)

        tip = QLabel('Tip: usa AND/OR/NOT o "frase exacta"')
        tip.setStyleSheet(f"color: {C_TEXT_DIM}; font-size: 11px;")
        top.addWidget(tip)
        vbox.addLayout(top)

        # Body splitter H
        body = QSplitter(Qt.Horizontal)
        vbox.addWidget(body, 1)

        # Left vertical splitter
        left = QSplitter(Qt.Vertical)
        body.addWidget(left)

        # Results tree
        self.result_tree = QTreeWidget()
        self.result_tree.setAlternatingRowColors(True)
        self.result_tree.setHeaderLabels(["Archivo", "Pág.", "Fragmento"])
        self.result_tree.setColumnWidth(0, 200)
        self.result_tree.setColumnWidth(1, 50)
        self.result_tree.setRootIsDecorated(False)
        self.result_tree.currentItemChanged.connect(self._on_result_select)
        self.result_tree.itemDoubleClicked.connect(lambda: self._open_pdf())
        left.addWidget(self.result_tree)

        # Text view
        self.text_view = QTextEdit()
        self.text_view.setReadOnly(True)
        left.addWidget(self.text_view)

        # History
        hist_w = QWidget()
        hist_vbox = QVBoxLayout(hist_w)
        hist_vbox.setContentsMargins(0, 0, 0, 0)
        hist_label = QLabel("Historial")
        hist_label.setStyleSheet(f"color: {C_TEXT_DIM}; font-weight: bold; padding: 4px 8px;")
        hist_vbox.addWidget(hist_label)
        self.hist_list = QListWidget()
        self.hist_list.itemDoubleClicked.connect(self._on_hist_dblclick)
        hist_vbox.addWidget(self.hist_list)
        left.addWidget(hist_w)

        left.setSizes([350, 200, 120])

        # Preview panel
        prev_w = QWidget()
        prev_vbox = QVBoxLayout(prev_w)
        prev_vbox.setContentsMargins(0, 0, 0, 0)
        prev_vbox.setSpacing(0)

        pv_header = QFrame()
        pv_header.setStyleSheet(f"background: {C_SURFACE2};")
        pvh = QHBoxLayout(pv_header)
        pvh.setContentsMargins(8, 6, 8, 6)
        self.pv_info = QLabel("Sin vista previa")
        self.pv_info.setStyleSheet("font-size: 12px; background: transparent;")
        pvh.addWidget(self.pv_info, 1)

        for txt, slot in [("◀", self._prev_page), ("▶", self._next_page),
                           ("Abrir PDF", self._open_pdf)]:
            b = QPushButton(txt)
            b.setCursor(Qt.PointingHandCursor)
            b.setFixedHeight(28)
            b.clicked.connect(slot)
            pvh.addWidget(b)
        prev_vbox.addWidget(pv_header)

        self.pv_scroll = QScrollArea()
        self.pv_scroll.setStyleSheet(f"background: {C_SURFACE};")
        self.pv_scroll.setWidgetResizable(True)
        self.pv_label = QLabel()
        self.pv_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.pv_scroll.setWidget(self.pv_label)
        prev_vbox.addWidget(self.pv_scroll, 1)

        body.addWidget(prev_w)
        body.setSizes([650, 550])

        self._refresh_history()
        return w

    # ── TAB AGREGAR ─────────────────────────────────────────────────────────
    def _build_add_tab(self):
        w = QWidget()
        sp = QSplitter(Qt.Horizontal)
        layout = QVBoxLayout(w)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.addWidget(sp)

        # Left controls
        left = QWidget()
        left.setStyleSheet(f"background: {C_SURFACE}; border-radius: 6px;")
        lv = QVBoxLayout(left)
        lv.setContentsMargins(16, 20, 16, 20)

        lbl = QLabel("Agregar PDFs al índice")
        lbl.setStyleSheet("font-weight: bold; font-size: 14px; background: transparent;")
        lv.addWidget(lbl)
        lv.addSpacing(10)

        for txt, slot in [("Agregar carpeta", self._add_folder),
                           ("Agregar archivos sueltos", self._add_files)]:
            b = QPushButton(txt)
            b.setCursor(Qt.PointingHandCursor)
            b.setFixedHeight(38)
            b.clicked.connect(slot)
            lv.addWidget(b)
            lv.addSpacing(6)

        lv.addSpacing(16)
        self.add_progress = QProgressBar()
        self.add_progress.setValue(0)
        lv.addWidget(self.add_progress)

        self.add_status = QLabel("")
        self.add_status.setStyleSheet(f"color: {C_TEXT_DIM}; font-size: 12px; background: transparent;")
        self.add_status.setWordWrap(True)
        lv.addWidget(self.add_status)
        lv.addStretch()
        sp.addWidget(left)

        # Right log
        right = QWidget()
        right.setStyleSheet("background: #0c0c0c; border-radius: 6px;")
        rv = QVBoxLayout(right)
        rv.setContentsMargins(10, 8, 10, 8)
        log_lbl = QLabel("Log")
        log_lbl.setStyleSheet(f"color: {C_TEXT_DIM}; font-weight: bold; background: transparent;")
        rv.addWidget(log_lbl)
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setStyleSheet(
            f"background: #0c0c0c; color: {C_GREEN}; font-family: '{MONO_FAMILY}'; font-size: 12px;")
        rv.addWidget(self.log_text)
        sp.addWidget(right)
        sp.setSizes([300, 600])
        return w

    def _append_log(self, msg, tag):
        color = {"ok": C_GREEN, "err": C_RED, "info": C_TEXT_DIM}.get(tag, C_GREEN)
        self.log_text.append(f'<span style="color:{color}">{msg}</span>')

    # ── TAB ÍNDICE ──────────────────────────────────────────────────────────
    def _build_index_tab(self):
        w = QWidget()
        vbox = QVBoxLayout(w)
        vbox.setContentsMargins(6, 6, 6, 6)

        self.idx_tree = QTreeWidget()
        self.idx_tree.setAlternatingRowColors(True)
        self.idx_tree.setHeaderLabels(["Nombre", "Páginas", "Tamaño (KB)", "Fecha indexación"])
        self.idx_tree.setColumnWidth(0, 420)
        self.idx_tree.setColumnWidth(1, 80)
        self.idx_tree.setColumnWidth(2, 100)
        self.idx_tree.setRootIsDecorated(False)
        vbox.addWidget(self.idx_tree, 1)

        bottom = QHBoxLayout()
        del_btn = QPushButton("Eliminar seleccionado")
        del_btn.setProperty("class", "danger")
        del_btn.setStyleSheet(f"background: {C_RED};")
        del_btn.setCursor(Qt.PointingHandCursor)
        del_btn.clicked.connect(self._delete_selected_doc)
        bottom.addWidget(del_btn)
        bottom.addStretch()
        self.idx_count = QLabel("")
        self.idx_count.setStyleSheet(f"color: {C_TEXT_DIM}; font-size: 12px;")
        bottom.addWidget(self.idx_count)
        vbox.addLayout(bottom)
        return w

    # ── Búsqueda ────────────────────────────────────────────────────────────
    def _do_search(self):
        query = self.search_input.text().strip()
        if not query:
            return
        self.current_query = query
        self._set_status("Buscando…", "#f59e0b")
        threading.Thread(target=self._search_worker, args=(query,), daemon=True).start()

    def _search_worker(self, query):
        norm_q = normalize(query)
        results = []
        try:
            fts_q = norm_q
            if '"' not in fts_q and not any(
                    w in fts_q.upper() for w in ("AND", "OR", "NOT")):
                tokens = fts_q.split()
                if len(tokens) > 1:
                    fts_q = " AND ".join(f'"{t}"' for t in tokens)
            with self.db_lock:
                rows = self.db.execute("""
                    SELECT p.id, d.filename, d.path, p.page_num, p.content,
                           snippet(pages_fts, 0, '<<', '>>', '…', 48) as snip
                    FROM pages_fts
                    JOIN pages p ON p.id = pages_fts.rowid
                    JOIN docs d ON d.id = p.doc_id
                    WHERE pages_fts MATCH ?
                    ORDER BY rank LIMIT 500
                """, (fts_q,)).fetchall()
            for r in rows:
                results.append({"page_id": r[0], "filename": r[1], "path": r[2],
                                "page_num": r[3], "content": r[4],
                                "snippet": r[5].replace("<<", "").replace(">>", "")})
        except Exception:
            like_pat = f"%{norm_q}%"
            with self.db_lock:
                rows = self.db.execute("""
                    SELECT p.id, d.filename, d.path, p.page_num, p.content
                    FROM pages p JOIN docs d ON d.id = p.doc_id
                    WHERE p.norm_content LIKE ? LIMIT 500
                """, (like_pat,)).fetchall()
            for r in rows:
                results.append({"page_id": r[0], "filename": r[1], "path": r[2],
                                "page_num": r[3], "content": r[4],
                                "snippet": self._extract_ctx(r[4], query)})
        if query not in self.history:
            self.history.append(query)
            self.history = self.history[-50:]
            save_history(self.history)
        self.signals.results.emit(results, query)

    def _extract_ctx(self, text, query, w=80):
        nt, nq = normalize(text), normalize(query)
        i = nt.find(nq)
        if i == -1:
            return text[:160]
        s, e = max(0, i - w), min(len(text), i + len(nq) + w)
        c = text[s:e]
        return ("…" if s > 0 else "") + c + ("…" if e < len(text) else "")

    def _show_results(self, results, query):
        self.results_data = results
        self.result_tree.clear()
        for r in results:
            item = QTreeWidgetItem([r["filename"], str(r["page_num"] + 1), r["snippet"]])
            self.result_tree.addTopLevelItem(item)
        self.result_count.setText(f"{len(results)} resultados")
        self._set_status("Listo")
        self._refresh_history()

    # ── Selección resultado ─────────────────────────────────────────────────
    def _on_result_select(self, current, previous):
        if not current:
            return
        idx = self.result_tree.indexOfTopLevelItem(current)
        if idx < 0 or idx >= len(self.results_data):
            return
        r = self.results_data[idx]
        self._show_text(r["content"], self.current_query)
        self.current_doc_path = r["path"]
        self.current_page = r["page_num"]
        try:
            doc = fitz.open(r["path"])
            self.current_total_pages = len(doc)
            doc.close()
        except Exception:
            self.current_total_pages = 0
        self._render_preview()

    def _show_text(self, content, query):
        self.text_view.clear()
        if not query:
            self.text_view.setPlainText(content)
            return
        norm_q = normalize(query)
        words = [w.strip('"') for w in norm_q.split()
                 if w.strip('"') and w.upper() not in ("AND", "OR", "NOT")]
        cursor = self.text_view.textCursor()
        fmt_normal = QTextCharFormat()
        fmt_normal.setForeground(QColor(C_TEXT))
        fmt_hl = QTextCharFormat()
        fmt_hl.setBackground(QColor(C_HLBG))
        fmt_hl.setForeground(QColor(C_HLFG))

        norm_c = normalize(content)
        events = []
        for word in words:
            start = 0
            while True:
                pos = norm_c.find(word, start)
                if pos == -1:
                    break
                events.append((pos, pos + len(word)))
                start = pos + 1
        events.sort()
        merged = []
        for s, e in events:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))

        prev = 0
        for s, e in merged:
            if prev < s:
                cursor.insertText(content[prev:s], fmt_normal)
            cursor.insertText(content[s:e], fmt_hl)
            prev = e
        if prev < len(content):
            cursor.insertText(content[prev:], fmt_normal)

    # ── Preview PDF ─────────────────────────────────────────────────────────
    def _render_preview(self):
        if not self.current_doc_path or not os.path.exists(self.current_doc_path):
            return
        threading.Thread(target=self._render_worker, daemon=True).start()

    def _render_worker(self):
        try:
            doc = fitz.open(self.current_doc_path)
            page = doc[self.current_page]
            zoom = 1.8
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat)
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            first_y = None

            if self.current_query:
                draw = ImageDraw.Draw(img)
                norm_q = normalize(self.current_query)
                words = [w.strip('"') for w in norm_q.split()
                         if w.strip('"') and w.upper() not in ("AND", "OR", "NOT")]
                for word in words:
                    rects = page.search_for(word)
                    for rect in rects:
                        x0, y0 = int(rect.x0 * zoom), int(rect.y0 * zoom)
                        x1, y1 = int(rect.x1 * zoom), int(rect.y1 * zoom)
                        draw.rectangle([x0 - 2, y0 - 2, x1 + 2, y1 + 2],
                                        outline="#facc15", width=2)
                        overlay = Image.new("RGBA", (x1 - x0 + 4, y1 - y0 + 4),
                                             (250, 204, 21, 60))
                        region = img.crop((x0 - 2, y0 - 2, x1 + 2, y1 + 2)).convert("RGBA")
                        blended = Image.alpha_composite(region, overlay).convert("RGB")
                        img.paste(blended, (x0 - 2, y0 - 2))
                        if first_y is None:
                            first_y = y0
            doc.close()
            self.signals.preview.emit(img, first_y)
        except Exception as exc:
            self.signals.error.emit(f"Error: {exc}")

    def _display_preview(self, img, first_y):
        data = img.tobytes("raw", "RGB")
        qimg = QImage(data, img.width, img.height, img.width * 3, QImage.Format_RGB888)
        pixmap = QPixmap.fromImage(qimg)
        self.pv_label.setPixmap(pixmap)
        self.pv_label.adjustSize()

        name = os.path.basename(self.current_doc_path) if self.current_doc_path else ""
        self.pv_info.setText(f"{name}  —  Página {self.current_page + 1}/{self.current_total_pages}")

        if first_y is not None:
            QTimer.singleShot(100, lambda: self.pv_scroll.verticalScrollBar().setValue(
                max(0, first_y - 80)))

    def _prev_page(self):
        if self.current_page > 0:
            self.current_page -= 1
            self._render_preview()

    def _next_page(self):
        if self.current_page < self.current_total_pages - 1:
            self.current_page += 1
            self._render_preview()

    def _open_pdf(self):
        if not self.current_doc_path or not os.path.exists(self.current_doc_path):
            return
        self._set_status("Abriendo PDF…", "#f59e0b")
        threading.Thread(target=self._open_pdf_worker, daemon=True).start()

    def _open_pdf_worker(self):
        try:
            doc = fitz.open(self.current_doc_path)
            query = self.current_query
            norm_q = normalize(query) if query else ""
            words = []
            if norm_q:
                words = [w.strip('"') for w in norm_q.split()
                         if w.strip('"') and w.upper() not in ("AND", "OR", "NOT")]

            if words:
                yellow = (1, 0.95, 0.6)
                for page in doc:
                    for word in words:
                        rects = page.search_for(word)
                        for rect in rects:
                            annot = page.add_highlight_annot(rect)
                            annot.set_colors(stroke=yellow)
                            annot.set_opacity(0.45)
                            annot.update()

            base = os.path.splitext(os.path.basename(self.current_doc_path))[0]
            tmp_dir = os.path.join(tempfile.gettempdir(), "pdf_research_engine")
            os.makedirs(tmp_dir, exist_ok=True)
            tmp_path = os.path.join(tmp_dir, f"{base}_highlighted.pdf")
            doc.save(tmp_path)
            doc.close()

            pg = self.current_page + 1
            if IS_MAC:
                script = (f'tell application "Preview"\n'
                          f'  open POSIX file "{tmp_path}"\n'
                          f'  activate\nend tell\ndelay 0.5\n'
                          f'tell application "System Events"\n'
                          f'  tell process "Preview"\n'
                          f'    keystroke "g" using {{option down, command down}}\n'
                          f'    delay 0.3\n    keystroke "{pg}"\n'
                          f'    keystroke return\n  end tell\nend tell')
                subprocess.run(["osascript", "-e", script], capture_output=True)
            else:
                os.startfile(tmp_path)
        except Exception:
            pass
        self.signals.status_reset.emit()

    # ── Historial ───────────────────────────────────────────────────────────
    def _refresh_history(self):
        self.hist_list.clear()
        for q in reversed(self.history):
            self.hist_list.addItem(q)

    def _on_hist_dblclick(self, item):
        self.search_input.setText(item.text())
        self._do_search()

    # ── Indexación ──────────────────────────────────────────────────────────
    def _add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Seleccionar carpeta con PDFs")
        if not folder:
            return
        pdfs = []
        for root_dir, _, files in os.walk(folder):
            for f in files:
                if f.lower().endswith(".pdf"):
                    pdfs.append(os.path.join(root_dir, f))
        if not pdfs:
            self.signals.log.emit("No se encontraron PDFs en la carpeta.", "info")
            return
        self._index_files(pdfs)

    def _add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Seleccionar PDFs", "",
                                                 "PDF (*.pdf)")
        if files:
            self._index_files(files)

    def _index_files(self, pdf_paths):
        if self.indexing:
            self.signals.log.emit("Ya hay una indexación en curso.", "info")
            return
        self.indexing = True
        self._set_status("Indexando…", "#f59e0b")
        threading.Thread(target=self._index_worker, args=(pdf_paths,), daemon=True).start()

    def _index_worker(self, pdf_paths):
        with self.db_lock:
            existing = set(r[0] for r in self.db.execute("SELECT path FROM docs").fetchall())
        new_pdfs = [p for p in pdf_paths if p not in existing]
        skipped = len(pdf_paths) - len(new_pdfs)
        total = len(new_pdfs)

        if skipped:
            self.signals.log.emit(f"Omitidos {skipped} PDFs ya indexados.", "info")
        if total == 0:
            self.signals.log.emit("Todos los PDFs ya estaban indexados.", "info")
            self.signals.done.emit()
            return

        self.signals.progress.emit(0, total)
        done_count = [0]
        err_count = [0]
        lock = threading.Lock()

        def process_one(path):
            try:
                doc = fitz.open(path)
                num_pages = len(doc)
                size_kb = os.path.getsize(path) / 1024.0
                pages_data = []
                for i in range(num_pages):
                    text = doc[i].get_text()
                    pages_data.append((i, text, normalize(text)))
                doc.close()

                with self.db_lock:
                    self.db.execute(
                        "INSERT OR IGNORE INTO docs (path,filename,num_pages,size_kb,added_at) VALUES (?,?,?,?,?)",
                        (path, os.path.basename(path), num_pages, round(size_kb, 1),
                         datetime.now().strftime("%Y-%m-%d %H:%M")))
                    doc_id = self.db.execute("SELECT id FROM docs WHERE path=?", (path,)).fetchone()[0]
                    self.db.executemany(
                        "INSERT INTO pages (doc_id,page_num,content,norm_content) VALUES (?,?,?,?)",
                        [(doc_id, pn, c, nc) for pn, c, nc in pages_data])
                    self.db.commit()
                self.signals.log.emit(f"  ✓ {os.path.basename(path)} ({num_pages} págs)", "ok")
            except Exception as exc:
                self.signals.log.emit(f"  ✗ {os.path.basename(path)}: {exc}", "err")
                with lock:
                    err_count[0] += 1
            with lock:
                done_count[0] += 1
            self.signals.progress.emit(done_count[0], total)

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(process_one, p) for p in new_pdfs]
            for f in as_completed(futures):
                pass

        ok = done_count[0] - err_count[0]
        self.signals.log.emit(f"\nIndexación completada: {ok} OK, {err_count[0]} errores\n",
                              "ok" if err_count[0] == 0 else "info")
        self.signals.done.emit()

    def _update_progress(self, current, total):
        self.add_progress.setMaximum(total)
        self.add_progress.setValue(current)
        self.add_status.setText(f"Procesado {current}/{total}")

    def _finish_indexing(self):
        self.indexing = False
        self._set_status("Listo")
        self._refresh_index_tab()

    # ── Índice ──────────────────────────────────────────────────────────────
    def _refresh_index_tab(self):
        self.idx_tree.clear()
        with self.db_lock:
            rows = self.db.execute(
                "SELECT filename, num_pages, size_kb, added_at, id FROM docs ORDER BY added_at DESC"
            ).fetchall()
        for r in rows:
            item = QTreeWidgetItem([r[0], str(r[1]), f"{r[2]:.0f}", r[3]])
            item.setData(0, Qt.UserRole, r[4])
            self.idx_tree.addTopLevelItem(item)
        self.idx_count.setText(f"{len(rows)} documentos indexados")

    def _delete_selected_doc(self):
        item = self.idx_tree.currentItem()
        if not item:
            return
        doc_id = item.data(0, Qt.UserRole)
        name = item.text(0)
        reply = QMessageBox.question(self, "Confirmar",
                                      f"¿Eliminar '{name}' del índice?",
                                      QMessageBox.Yes | QMessageBox.No)
        if reply != QMessageBox.Yes:
            return
        with self.db_lock:
            page_ids = [r[0] for r in self.db.execute(
                "SELECT id FROM pages WHERE doc_id=?", (doc_id,)).fetchall()]
            for pid in page_ids:
                self.db.execute(
                    "INSERT INTO pages_fts(pages_fts,rowid,norm_content) "
                    "VALUES('delete',?,(SELECT norm_content FROM pages WHERE id=?))",
                    (pid, pid))
            self.db.execute("DELETE FROM pages WHERE doc_id=?", (doc_id,))
            self.db.execute("DELETE FROM docs WHERE id=?", (doc_id,))
            self.db.commit()
        self._refresh_index_tab()


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyleSheet(GLOBAL_SS)
    window = PDFResearchEngine()
    window.show()
    sys.exit(app.exec_())
