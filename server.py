#!/usr/bin/env python3
"""
Servidor web para acceder al PDF Research Engine desde el celular.

Corre en la misma computadora donde ya tienes los PDFs indexados y expone
una página de búsqueda adaptada al móvil. Desde el teléfono (en la misma
WiFi) abre la dirección que se imprime al arrancar.

Reutiliza exactamente la misma base de datos (corpus.db), la misma
normalización y la misma búsqueda FTS5 que la app de escritorio (app.py),
así que ambos comparten el mismo corpus.

Uso:
    python3 server.py            # puerto 8000 por defecto
    python3 server.py --port 9000
"""

import argparse
import html
import json
import os
import socket
import sqlite3
import threading
import unicodedata
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

try:
    import fitz  # PyMuPDF
except ImportError:
    print("Falta PyMuPDF.  Instala con:  pip3 install pymupdf")
    raise SystemExit

# ── Rutas / base de datos (idénticas a app.py) ───────────────────────────────
DATA_DIR    = Path.home() / ".pdf_research_engine"
DB_PATH     = DATA_DIR / "corpus.db"
UPLOAD_DIR  = DATA_DIR / "uploads"
DATA_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

_db_lock = threading.Lock()


def normalize(text):
    """Misma normalización que app.py: quita acentos y pasa a minúsculas."""
    nfkd = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in nfkd if unicodedata.category(c) != "Mn")
    return stripped.lower()


def init_db():
    """Crea/abre la base compartida con el mismo esquema que la app."""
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


DB = init_db()


# ── Lógica de negocio ────────────────────────────────────────────────────────
def run_search(query, limit=300):
    """Misma estrategia que app.py: FTS5 con AND entre tokens, fallback LIKE."""
    norm_q = normalize(query)
    if not norm_q.strip():
        return []
    results = []
    try:
        fts_q = norm_q
        if '"' not in fts_q and not any(
                w in fts_q.upper() for w in ("AND", "OR", "NOT")):
            tokens = fts_q.split()
            if len(tokens) > 1:
                fts_q = " AND ".join(f'"{t}"' for t in tokens)
        with _db_lock:
            rows = DB.execute("""
                SELECT p.id, d.filename, d.id, p.page_num, p.content,
                       snippet(pages_fts, 0, '<<', '>>', '…', 48) as snip
                FROM pages_fts
                JOIN pages p ON p.id = pages_fts.rowid
                JOIN docs d ON d.id = p.doc_id
                WHERE pages_fts MATCH ?
                ORDER BY rank LIMIT ?
            """, (fts_q, limit)).fetchall()
        for r in rows:
            results.append({"page_id": r[0], "filename": r[1], "doc_id": r[2],
                            "page_num": r[3],
                            "snippet": r[5].replace("<<", "").replace(">>", "")})
    except Exception:
        like_pat = f"%{norm_q}%"
        with _db_lock:
            rows = DB.execute("""
                SELECT p.id, d.filename, d.id, p.page_num, p.content
                FROM pages p JOIN docs d ON d.id = p.doc_id
                WHERE p.norm_content LIKE ? LIMIT ?
            """, (like_pat, limit)).fetchall()
        for r in rows:
            results.append({"page_id": r[0], "filename": r[1], "doc_id": r[2],
                            "page_num": r[3],
                            "snippet": _extract_ctx(r[4], query)})
    return results


def _extract_ctx(text, query, w=80):
    nt, nq = normalize(text), normalize(query)
    i = nt.find(nq)
    if i == -1:
        return text[:160]
    s, e = max(0, i - w), min(len(text), i + len(nq) + w)
    c = text[s:e]
    return ("…" if s > 0 else "") + c + ("…" if e < len(text) else "")


def get_page_text(page_id):
    with _db_lock:
        row = DB.execute(
            "SELECT d.filename, p.page_num, p.content FROM pages p "
            "JOIN docs d ON d.id = p.doc_id WHERE p.id=?", (page_id,)).fetchone()
    if not row:
        return None
    return {"filename": row[0], "page_num": row[1], "content": row[2]}


def list_docs():
    with _db_lock:
        rows = DB.execute(
            "SELECT id, filename, num_pages, size_kb, added_at "
            "FROM docs ORDER BY added_at DESC").fetchall()
    return [{"id": r[0], "filename": r[1], "num_pages": r[2],
             "size_kb": r[3], "added_at": r[4]} for r in rows]


def get_doc_path(doc_id):
    with _db_lock:
        row = DB.execute("SELECT path, filename FROM docs WHERE id=?",
                         (doc_id,)).fetchone()
    return row  # (path, filename) o None


def index_pdf(file_bytes, original_name):
    """Guarda el PDF subido en UPLOAD_DIR y lo indexa (igual que app.py)."""
    safe_name = os.path.basename(original_name or "documento.pdf")
    if not safe_name.lower().endswith(".pdf"):
        safe_name += ".pdf"
    dest = UPLOAD_DIR / safe_name
    # Evitar sobrescribir un archivo distinto con el mismo nombre
    stem, ext = os.path.splitext(safe_name)
    n = 1
    while dest.exists():
        dest = UPLOAD_DIR / f"{stem}_{n}{ext}"
        n += 1
    dest.write_bytes(file_bytes)
    path = str(dest)

    with _db_lock:
        already = DB.execute("SELECT 1 FROM docs WHERE path=?", (path,)).fetchone()
    if already:
        return {"ok": False, "filename": safe_name, "error": "Ya estaba indexado"}

    try:
        doc = fitz.open(path)
        num_pages = len(doc)
        size_kb = dest.stat().st_size / 1024.0
        pages_data = []
        for i in range(num_pages):
            text = doc[i].get_text()
            pages_data.append((i, text, normalize(text)))
        doc.close()

        with _db_lock:
            DB.execute(
                "INSERT OR IGNORE INTO docs (path,filename,num_pages,size_kb,added_at) "
                "VALUES (?,?,?,?,?)",
                (path, os.path.basename(path), num_pages, round(size_kb, 1),
                 datetime.now().strftime("%Y-%m-%d %H:%M")))
            doc_id = DB.execute("SELECT id FROM docs WHERE path=?", (path,)).fetchone()[0]
            DB.executemany(
                "INSERT INTO pages (doc_id,page_num,content,norm_content) VALUES (?,?,?,?)",
                [(doc_id, pn, c, nc) for pn, c, nc in pages_data])
            DB.commit()
        return {"ok": True, "filename": os.path.basename(path),
                "num_pages": num_pages}
    except Exception as exc:
        try:
            dest.unlink(missing_ok=True)
        except Exception:
            pass
        return {"ok": False, "filename": safe_name, "error": str(exc)}


# ── Parseo de multipart/form-data (sin dependencias externas) ────────────────
def parse_multipart(body, boundary):
    bnd = ("--" + boundary).encode()
    out = []
    for seg in body.split(bnd):
        if seg in (b"", b"--", b"--\r\n", b"\r\n"):
            continue
        if seg.startswith(b"\r\n"):
            seg = seg[2:]
        if seg.endswith(b"\r\n"):
            seg = seg[:-2]
        if b"\r\n\r\n" not in seg:
            continue
        raw_headers, content = seg.split(b"\r\n\r\n", 1)
        disp = {}
        for line in raw_headers.decode("utf-8", "replace").split("\r\n"):
            if line.lower().startswith("content-disposition"):
                for kv in line.split(";"):
                    kv = kv.strip()
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        disp[k.strip()] = v.strip().strip('"')
        out.append({"name": disp.get("name"), "filename": disp.get("filename"),
                    "content": content})
    return out


# ── Página web (mobile-first) ────────────────────────────────────────────────
PAGE = """<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1">
<meta name="theme-color" content="#18181b">
<title>PDF Research Engine</title>
<style>
:root{
  --bg:#18181b; --surface:#27272a; --surface2:#3f3f46; --text:#fafafa;
  --dim:#a1a1aa; --blue:#3b82f6; --green:#22c55e; --hlbg:#854d0e; --hlfg:#fef08a;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;background:var(--bg);color:var(--text);
  font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  font-size:15px;padding-bottom:40px}
header{position:sticky;top:0;z-index:10;background:#0f0f11;padding:12px 14px;
  border-bottom:1px solid var(--surface2)}
h1{font-size:16px;margin:0 0 10px}
.tabs{display:flex;gap:6px;margin-bottom:10px}
.tab{flex:1;text-align:center;padding:8px;background:var(--surface);
  color:var(--dim);border-radius:6px;font-weight:600;font-size:13px;cursor:pointer}
.tab.active{background:var(--blue);color:#fff}
.searchbar{display:flex;gap:8px}
input[type=text]{flex:1;background:var(--surface);color:var(--text);
  border:1px solid var(--surface2);border-radius:8px;padding:11px 12px;font-size:16px}
input[type=text]:focus{outline:none;border-color:var(--blue)}
button{background:var(--blue);color:#fff;border:none;border-radius:8px;
  padding:11px 16px;font-weight:600;font-size:15px;cursor:pointer}
button:disabled{background:var(--surface2)}
main{padding:12px 14px}
.view{display:none}.view.active{display:block}
.meta{color:var(--dim);font-size:13px;margin:4px 0 12px}
.card{background:var(--surface);border-radius:10px;padding:12px 14px;margin-bottom:10px;
  border:1px solid var(--surface2)}
.card .fname{font-weight:600;color:var(--blue);word-break:break-word}
.card .pg{color:var(--dim);font-size:12px;margin:2px 0 6px}
.card .snip{color:var(--text);font-size:14px;line-height:1.45}
.card .actions{margin-top:10px;display:flex;gap:8px;flex-wrap:wrap}
.card .actions a,.card .actions span{font-size:13px;color:var(--dim);
  text-decoration:none;border:1px solid var(--surface2);padding:6px 10px;border-radius:6px}
mark{background:var(--hlbg);color:var(--hlfg);border-radius:3px;padding:0 2px}
.full{white-space:pre-wrap;line-height:1.5;font-size:14px;margin-top:8px;
  max-height:340px;overflow:auto;background:var(--bg);padding:10px;border-radius:8px}
.drop{border:2px dashed var(--surface2);border-radius:12px;padding:26px 14px;
  text-align:center;color:var(--dim);margin-bottom:14px}
.drop b{color:var(--text)}
#uplog .row{display:flex;justify-content:space-between;gap:8px;padding:8px 10px;
  background:var(--surface);border-radius:8px;margin-bottom:6px;font-size:13px}
.ok{color:var(--green)}.err{color:#f87171}
.empty{color:var(--dim);text-align:center;padding:40px 0}
.spin{display:inline-block;width:16px;height:16px;border:2px solid var(--surface2);
  border-top-color:var(--blue);border-radius:50%;animation:s .7s linear infinite;
  vertical-align:middle}
@keyframes s{to{transform:rotate(360deg)}}
</style>
</head>
<body>
<header>
  <h1>📚 PDF Research Engine</h1>
  <div class="tabs">
    <div class="tab active" data-t="search">Buscar</div>
    <div class="tab" data-t="add">Agregar</div>
    <div class="tab" data-t="index">Índice</div>
  </div>
  <div class="searchbar" id="sbar">
    <input type="text" id="q" placeholder="Buscar en los PDFs…" autocomplete="off"
      enterkeyhint="search">
    <button id="go">Ir</button>
  </div>
</header>
<main>
  <div class="view active" id="v-search">
    <div class="meta" id="smeta">Escribe una consulta y toca Ir.</div>
    <div id="results"></div>
  </div>
  <div class="view" id="v-add">
    <div class="drop">
      <p><b>Subir PDFs</b></p>
      <p>Elige uno o varios archivos PDF para indexarlos.</p>
      <input type="file" id="files" accept="application/pdf,.pdf" multiple>
    </div>
    <button id="upbtn" disabled>Subir e indexar</button>
    <div id="uplog" style="margin-top:14px"></div>
  </div>
  <div class="view" id="v-index">
    <div class="meta" id="imeta">Cargando…</div>
    <div id="doclist"></div>
  </div>
</main>
<script>
const $=s=>document.querySelector(s), $$=s=>document.querySelectorAll(s);
let lastQuery="";

function esc(s){return s.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}
function tokens(q){return q.replace(/["()]/g,' ').split(/\\s+/)
  .filter(t=>t&&!['AND','OR','NOT'].includes(t.toUpperCase()));}
function norm(s){return s.normalize('NFKD').replace(/[\\u0300-\\u036f]/g,'').toLowerCase();}
function highlight(text,q){
  const esced=esc(text); const ts=tokens(q); if(!ts.length)return esced;
  // resaltar sobre versión normalizada manteniendo offsets (texto sin acentos
  // tiene misma longitud que el original tras NFKD->quitar marcas no siempre,
  // así que resaltamos de forma simple por coincidencia insensible)
  let html=esced;
  ts.forEach(t=>{
    const re=new RegExp('('+t.replace(/[.*+?^${}()|[\\]\\\\]/g,'\\\\$&')+')','gi');
    html=html.replace(re,'<mark>$1</mark>');
  });
  return html;
}

function switchTab(t){
  $$('.tab').forEach(x=>x.classList.toggle('active',x.dataset.t===t));
  $$('.view').forEach(v=>v.classList.remove('active'));
  $('#v-'+t).classList.add('active');
  $('#sbar').style.display = t==='search' ? 'flex':'none';
  if(t==='index') loadDocs();
}
$$('.tab').forEach(tb=>tb.onclick=()=>switchTab(tb.dataset.t));

async function doSearch(){
  const q=$('#q').value.trim(); if(!q)return; lastQuery=q;
  $('#smeta').innerHTML='<span class="spin"></span> Buscando…';
  $('#results').innerHTML='';
  try{
    const r=await fetch('/api/search?q='+encodeURIComponent(q));
    const data=await r.json();
    $('#smeta').textContent=data.length+' resultado'+(data.length===1?'':'s')+' para "'+q+'"';
    if(!data.length){$('#results').innerHTML='<div class="empty">Sin coincidencias.</div>';return;}
    $('#results').innerHTML=data.map(x=>`
      <div class="card">
        <div class="fname">${esc(x.filename)}</div>
        <div class="pg">Página ${x.page_num+1}</div>
        <div class="snip">${highlight(x.snippet,q)}</div>
        <div class="actions">
          <span onclick="showPage(${x.page_id},this)">Ver texto</span>
          <a href="/pdf?doc_id=${x.doc_id}#page=${x.page_num+1}" target="_blank">Abrir PDF</a>
        </div>
      </div>`).join('');
  }catch(e){ $('#smeta').textContent='Error: '+e.message; }
}
$('#go').onclick=doSearch;
$('#q').addEventListener('keydown',e=>{if(e.key==='Enter')doSearch();});

async function showPage(id,el){
  const card=el.closest('.card');
  let full=card.querySelector('.full');
  if(full){full.remove();el.textContent='Ver texto';return;}
  el.textContent='Ocultar';
  const r=await fetch('/api/page?id='+id);
  const d=await r.json();
  full=document.createElement('div');full.className='full';
  full.innerHTML=highlight(d.content||'(sin texto)',lastQuery);
  card.appendChild(full);
}

// ── Agregar ──
$('#files').addEventListener('change',()=>{ $('#upbtn').disabled = !$('#files').files.length; });
$('#upbtn').onclick=async()=>{
  const files=$('#files').files; if(!files.length)return;
  $('#upbtn').disabled=true; $('#uplog').innerHTML='';
  for(const f of files){
    const row=document.createElement('div');row.className='row';
    row.innerHTML=`<span>${esc(f.name)}</span><span class="st"><span class="spin"></span></span>`;
    $('#uplog').appendChild(row);
    const fd=new FormData(); fd.append('file',f);
    try{
      const r=await fetch('/api/upload',{method:'POST',body:fd});
      const d=await r.json();
      row.querySelector('.st').innerHTML = d.ok
        ? `<span class="ok">✓ ${d.num_pages} págs</span>`
        : `<span class="err">✗ ${esc(d.error||'error')}</span>`;
    }catch(e){ row.querySelector('.st').innerHTML='<span class="err">✗ '+esc(e.message)+'</span>'; }
  }
  $('#files').value=''; $('#upbtn').disabled=true;
};

// ── Índice ──
async function loadDocs(){
  $('#imeta').innerHTML='<span class="spin"></span> Cargando…';
  const r=await fetch('/api/docs'); const d=await r.json();
  $('#imeta').textContent=d.length+' documento'+(d.length===1?'':'s')+' indexado'+(d.length===1?'':'s');
  $('#doclist').innerHTML = d.length ? d.map(x=>`
    <div class="card">
      <div class="fname">${esc(x.filename)}</div>
      <div class="pg">${x.num_pages} págs · ${Math.round(x.size_kb)} KB · ${esc(x.added_at||'')}</div>
      <div class="actions"><a href="/pdf?doc_id=${x.id}" target="_blank">Abrir PDF</a></div>
    </div>`).join('') : '<div class="empty">Aún no hay documentos. Usa la pestaña Agregar.</div>';
}
</script>
</body>
</html>"""


# ── HTTP handler ─────────────────────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    server_version = "PDFResearchEngine/1.0"

    def log_message(self, fmt, *args):
        pass  # silencioso

    def _send_json(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            body = PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/search":
            q = (qs.get("q", [""])[0]).strip()
            self._send_json(run_search(q))
            return

        if path == "/api/page":
            try:
                pid = int(qs.get("id", ["0"])[0])
            except ValueError:
                self._send_json({"error": "id inválido"}, 400); return
            page = get_page_text(pid)
            if page is None:
                self._send_json({"error": "no encontrado"}, 404); return
            self._send_json(page)
            return

        if path == "/api/docs":
            self._send_json(list_docs())
            return

        if path == "/pdf":
            try:
                did = int(qs.get("doc_id", ["0"])[0])
            except ValueError:
                self.send_error(400, "doc_id invalido"); return
            row = get_doc_path(did)
            if not row or not os.path.exists(row[0]):
                self.send_error(404, "PDF no encontrado"); return
            try:
                data = Path(row[0]).read_bytes()
            except Exception:
                self.send_error(500, "No se pudo leer el PDF"); return
            fname = html.escape(row[1] or "documento.pdf")
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'inline; filename="{fname}"')
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_error(404, "No encontrado")

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/api/upload":
            self.send_error(404, "No encontrado"); return

        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype or "boundary=" not in ctype:
            self._send_json({"ok": False, "error": "Se esperaba multipart/form-data"}, 400)
            return
        boundary = ctype.split("boundary=", 1)[1].strip().strip('"')

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            self._send_json({"ok": False, "error": "Cuerpo vacío"}, 400); return

        body = self.rfile.read(length)
        parts = parse_multipart(body, boundary)
        filepart = next((p for p in parts if p.get("filename")), None)
        if not filepart:
            self._send_json({"ok": False, "error": "No se recibió archivo"}, 400); return

        result = index_pdf(filepart["content"], filepart["filename"])
        self._send_json(result)


def get_lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()
    return ip


def main():
    ap = argparse.ArgumentParser(description="Servidor web del PDF Research Engine")
    ap.add_argument("--port", type=int, default=8000, help="Puerto (por defecto 8000)")
    ap.add_argument("--host", default="0.0.0.0",
                    help="Dirección de escucha (por defecto 0.0.0.0 = toda la red)")
    args = ap.parse_args()

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    ip = get_lan_ip()
    ndocs = len(list_docs())
    print("─" * 56)
    print("  PDF Research Engine — servidor web")
    print("─" * 56)
    print(f"  Documentos indexados : {ndocs}")
    print(f"  Base de datos        : {DB_PATH}")
    print()
    print("  Abre desde el CELULAR (en la misma WiFi):")
    print(f"      http://{ip}:{args.port}")
    print()
    print(f"  En esta computadora:  http://localhost:{args.port}")
    print("─" * 56)
    print("  Ctrl+C para detener.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor detenido.")
        httpd.server_close()


if __name__ == "__main__":
    main()
