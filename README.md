# PDF Research Engine

Motor de búsqueda de texto completo sobre tus PDFs (corpus de péptidos, etc.).
Indexa documentos en una base SQLite con FTS5 y permite buscar al instante.

Tiene **dos formas de uso** que comparten exactamente el mismo corpus
(`~/.pdf_research_engine/corpus.db`):

| | Archivo | Para qué |
|---|---|---|
| 🖥️ App de escritorio | `app.py` | Interfaz nativa (PyQt5) en tu computadora |
| 📱 Servidor web / móvil | `server.py` | Buscar, ver y subir PDFs **desde el celular** |

## Instalación

```bash
pip3 install -r requirements.txt
```

## App de escritorio

```bash
python3 app.py
```

## Ver el proyecto desde el celular 📱

La app de escritorio (PyQt5) **no corre en teléfonos**, pero `server.py`
levanta una página web adaptada al móvil sobre el **mismo** corpus.

1. En la computadora que tiene los PDFs indexados, ejecuta:

   ```bash
   python3 server.py
   ```

   Verás algo así:

   ```
   Abre desde el CELULAR (en la misma WiFi):
       http://192.168.1.40:8000
   ```

2. Conecta el celular a la **misma red WiFi** que la computadora.
3. Abre esa dirección en el navegador del teléfono.

Desde el celular puedes:

- **Buscar** en todos los PDFs indexados (misma búsqueda FTS5, sin acentos).
- **Ver el texto** de la página que coincide, con los términos resaltados.
- **Abrir el PDF** original.
- **Subir PDFs nuevos** desde la pestaña *Agregar*: se indexan al momento y
  quedan disponibles también en la app de escritorio.

### Opciones

```bash
python3 server.py --port 9000      # cambiar el puerto
python3 server.py --host 127.0.0.1 # solo esta máquina (no expone a la red)
```

### Notas

- No requiere dependencias extra: usa solo la librería estándar de Python y
  PyMuPDF (ya incluido en `requirements.txt`).
- Está pensado para una **red local de confianza** (misma WiFi). No incluye
  autenticación, así que no lo expongas directamente a internet sin protección.
- Los PDFs que subes desde el celular se guardan en
  `~/.pdf_research_engine/uploads/`.
