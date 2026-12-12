# rag-farmacia — normas de dispensa por obra social (demo)

RAG local para que farmacéuticos y auxiliares consulten las normas de dispensa de cada
obra social. Todo corre local salvo la llamada al LLM (Claude Haiku 5.5, `claude-haiku-5-5`).

- **Consultas puntuales** ("¿IOMA acepta receta electrónica?") → el markdown completo de la norma va al contexto.
- **Consultas comparativas** ("¿qué obras sociales piden membrete?") → SQL sobre una tabla
  estructurada extraída de cada PDF (`v_comparativa`). Así se cubren **todas** las obras sociales,
  algo que la búsqueda vectorial top-k no garantiza.
- **Consultas abiertas** (sin obra social ni intención comparativa) → Chroma top-k=8.

## Inicio rápido (Windows, PowerShell)

### 1. Crear el venv e instalar

```powershell
cd C:\Users\joels\py\Rag\rag-farmacia
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e ".[dev]"
pre-commit install
```

> Si PowerShell bloquea `Activate.ps1`: `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`.
> La primera ingesta descarga los modelos de docling y `BAAI/bge-m3` (~2,3 GB).

### 2. Configurar `.env`

```powershell
Copy-Item .env.example .env
notepad .env
```

Completá como mínimo `ANTHROPIC_API_KEY`, `PRICE_IN_PER_MTOK` y `PRICE_OUT_PER_MTOK`
(opcional: `PRICE_IN_PER_MTOK_LONG` / `PRICE_OUT_PER_MTOK_LONG` para prompts de más de 100K tokens).
Si falta una variable obligatoria, el comando falla con un mensaje que dice cuál.

### 3. Copiar los PDFs

Copiá los PDFs en **`C:\Users\joels\py\Rag\rag-farmacia\data\pdfs\`**, uno por obra social,
con nombre **`<OBRA_SOCIAL>.pdf`**: `IOMA.pdf`, `PAMI.pdf`, `OSDE.pdf`. El nombre sin extensión es el
`os_id` (usá MAYÚSCULAS y `_` en vez de espacios, p. ej. `SWISS_MEDICAL.pdf`). Agregá ese `os_id` y sus
alias en `aliases.yaml`.

Para probar sin normas reales, hay 3 normas **ficticias** de ejemplo:

```powershell
python scripts\generar_pdfs_ejemplo.py
```

### 4. Ingesta

```powershell
python -m rag_farmacia.cli ingest
python -m rag_farmacia.cli ingest --force
```

La primera es incremental. La segunda reprocesa todo aunque los PDFs no hayan cambiado.

### 5. Consultar

```powershell
python -m rag_farmacia.cli ask "¿Qué obras sociales piden membrete?"
python -m rag_farmacia.cli table
```

`ask` imprime la respuesta con citas, la ruta, los tokens, el costo estimado y el `run_id`.
`table` muestra `v_comparativa`; también se exporta a `data\comparativa.xlsx`.

### 6. UI

```powershell
streamlit run app.py
```

### 7. Evaluación

```powershell
python -m rag_farmacia.cli eval
python -m rag_farmacia.cli eval-compare <batch_a> <batch_b>
```

El reporte queda en `eval\reports\<batch_id>.md` y `.csv`.

### Tests y secretos

```powershell
pytest
pre-commit run gitleaks --all-files
```

Los tests no llaman al LLM ni a docling ni descargan modelos: todo está mockeado.

(Con el venv activado también existe el atajo `rag-farmacia <comando>`.)

## Dónde edito qué

| Archivo | Para qué |
|---|---|
| `aliases.yaml` | Alias de cada obra social (clave = nombre del PDF). Se comparan sin mayúsculas ni tildes, con fuzzy match (`FUZZY_THRESHOLD`). |
| `eval\golden_set.csv` | Preguntas de evaluación sobre las normas reales cargadas (IOMA, OSPEPBA, Recetario Solidario), verificadas contra el texto de cada PDF. Las de las normas ficticias quedaron en `eval\golden_set_ejemplo.csv`. Si cargás otra versión de una norma, revisá que las respuestas esperadas sigan valiendo. |
| `.env` | API key, precios, modelo, umbrales. |

Formato de `golden_set.csv`: `id, pregunta, tipo, os_esperadas, respuesta_esperada, campo_esperado, cita_esperada`.
- `os_esperadas`: `IOMA;OSDE` o `*` (todas las cargadas).
- Con `campo_esperado` (p. ej. `requiere_membrete`), `respuesta_esperada` es el valor esperado en la tabla:
  único (`si`) o por obra social (`IOMA=si;OSDE=no`). Se compara exacto, normalizado.
- Sin `campo_esperado`, `respuesta_esperada` es texto libre: lo califica un LLM juez de 0 a 2.
- `cita_esperada`: `IOMA:3;OSDE:2`, es decir la obra social y la página que la respuesta tiene que citar.
- **No usar datos reales de pacientes.**

## Qué pasa cuando reemplazo un PDF

1. Pisás `data\pdfs\IOMA.pdf` con la versión nueva, con el mismo nombre.
2. Corrés `python -m rag_farmacia.cli ingest`. Calcula el SHA-256 de cada PDF:
   - las obras sociales con hash igual muestran "Sin cambios" y no se tocan (no hay llamadas al LLM);
   - IOMA tiene hash distinto, así que se borran sus chunks en Chroma y sus filas en `atributos_os`, se
     reconvierte con docling, `version` sube en 1, se reindexa, se reextrae y se reexporta
     `comparativa.xlsx`. Sus FAQs verificadas (fase 2) pasan a `estado='revisar'`.
3. Para verificarlo:

```powershell
python -m rag_farmacia.cli chunks IOMA
```

Muestra la versión vigente en SQLite y los chunks por versión en Chroma. Tiene que figurar solo la versión nueva, p. ej. `{2: 14}`.

```powershell
python -m rag_farmacia.cli table
```

La columna `version` de IOMA subió en 1.

Si borrás un PDF de la carpeta, la obra social queda **inactiva**: sale de la comparativa y de las
búsquedas, pero su historial se conserva. Si un PDF falla al procesarse (p. ej. sin API key),
no se registra la versión nueva y se reintenta en la próxima ingesta.

## Diseño: reglas primero, LLM solo donde aporta

| Paso | ¿LLM? | Por qué |
|---|---|---|
| Ingesta (hash, docling, versionado, reemplazo) | No | Es puramente mecánico y tiene que ser reproducible. |
| **(a) Extracción de atributos** | **Sí** | Cada norma redacta lo mismo de forma distinta ("receta digital", "prescripción electrónica", "RE"; "vence a los 30 días" vs. "validez: un mes"), y a veces el dato está en una tabla y otras en un párrafo. Las reglas o regex no escalan a esa variedad. El LLM solo **extrae**: el prompt le prohíbe inferir (si no figura literal, va `no_especificado`), y el código valida con Pydantic (con 1 reintento pasando el error), verifica que cada `cita_textual` sea una subcadena real del markdown (si no lo es, marca `cita_verificada=0`) y corrige la página según dónde aparece la cita. |
| Chunking, embeddings, búsqueda | No | Se hace con modelos locales (`bge-m3`) y Chroma. |
| Ruteo | Solo para desempatar | Las reglas resuelven casi todo: obras sociales nombradas (alias + fuzzy) y palabras clave comparativas. **(c)** Cuando hay señales contradictorias (intención comparativa **y** obras sociales nombradas, p. ej. "¿cuáles recetarios acepta IOMA?"), las reglas no alcanzan para decidir la intención, así que decide un clasificador de 3 etiquetas. Queda logueado y en `runs.ruta_por_llm`. |
| **(b) Redacción de la respuesta** | **Sí** | Hay que convertir filas o texto normativo en una respuesta breve en rioplatense, con citas `[OS, pág. N, versión V]` y "No figura en la norma cargada de <OS>" cuando falta el dato. El contexto lo arma el código, nunca el LLM. |
| Guardas | No | Se estiman los tokens del prompt; si superan `MAX_PROMPT_TOKENS` (90.000), se recorta a top-k chunks por obra social y se loguea (Haiku 5.5 cobra 5x arriba de 100K tokens). |
| Evaluación | Solo el juez | Ruta, obras sociales, campo y cita se miden de forma determinística. El LLM juez califica solo las respuestas de texto libre. |

### Nota sobre `temperature=0`

Claude Haiku 5.5 **rechaza** valores de `temperature` distintos del default (devuelve 400), así que no se envía.
La variabilidad se controla con `LLM_EFFORT=low` (piensa poco), prompts estrictos, contexto armado
por código y validación determinística de la salida. Si cambiás a un modelo que lo acepte, poné
`LLM_TEMPERATURE=0` en `.env`.

## Estructura

```
data/pdfs/        PDFs <OBRA_SOCIAL>.pdf (gitignored)
data/processed/   markdown de docling con <!-- page N --> (gitignored)
data/chroma/      índice vectorial (gitignored)
data/app.db       SQLite: documentos, atributos_os, v_comparativa, runs, eval_resultados, feedback, faq_verificadas
eval/             golden_set.csv y reports/
src/rag_farmacia/ config, db, ingest, extract, index, router, answer, llm, prompts, evaluate, cli
app.py            UI Streamlit
scripts/          generador de PDFs ficticios de ejemplo
tests/            pytest (LLM, embedder y docling mockeados)
```

## Registro de ejecuciones (`runs`)

Cada `ask` deja una fila con: ruta, si la decidió el LLM, obras sociales detectadas, ids del contexto
(filas, documentos o chunks), hashes de los documentos usados, modelo, `version_prompt` (hash de los
textos de los prompts), respuesta, tokens, costo estimado (con los precios de `.env`), latencia y error.
No se guardan headers ni la configuración del cliente.

## Fase 2 (preparada)

- Tablas `feedback(run_id, rating, correccion, autor, timestamp)` y
  `faq_verificadas(pregunta, respuesta, os_id, sha256_doc, estado)`.
- Implementado: si cambia el `sha256` de una obra social, sus FAQs pasan a `estado='revisar'`.
- **TODO:** usar las FAQs `vigente` como contexto prioritario en `answer.ask()`. Antes de armar el
  contexto por ruta, buscar FAQs de las OS detectadas cuyo `sha256_doc` coincida con el documento
  vigente; si hay match semántico alto, anteponerlas al contexto marcadas como "respuesta verificada".

## Seguridad

- No hay credenciales en el código. Todo sale de `.env` (gitignored); solo se commitea `.env.example`, sin valores.
- `.pre-commit-config.yaml` corre gitleaks en cada commit.
- La API key nunca se imprime ni se loguea (`Settings` la excluye del `repr`).
- Las normas ficticias de ejemplo y el golden set no tienen datos de pacientes.

## Login y despliegue (Streamlit Community Cloud)

La UI pide usuario y contraseña (`APP_USER` / `APP_PASSWORD`). Si faltan, la app no abre.

El deploy usa `RETRIEVAL_MODE=full`: las preguntas abiertas mandan las normas completas al contexto, sin
Chroma ni `bge-m3`, que no entran en el plan gratuito. Sirve mientras las normas activas entren en
`MAX_PROMPT_TOKENS`; con muchas más obras sociales hay que volver a la búsqueda vectorial.

1. Regenerá los datos del deploy después de cada ingesta: `python scripts\preparar_demo.py`. Escribe
   `demo_data/` (solo markdown y atributos de las normas activas, que tienen que ser **públicas**). Commit y push.
2. En https://share.streamlit.io: **Create app**, este repo, archivo `app.py`, Python 3.12.
3. En **Advanced settings > Secrets** (nunca en el repo), con tus valores:

```toml
ANTHROPIC_API_KEY = ""
PRICE_IN_PER_MTOK = "0.10"
PRICE_OUT_PER_MTOK = "0.50"
APP_USER = ""
APP_PASSWORD = ""
RETRIEVAL_MODE = "full"
MAX_CONSULTAS_DIA = "200"
```

El disco es efímero: el historial y el contador diario se reinician con la app. Si actualizás `demo_data/`,
reiniciala desde **Manage app > Reboot**.
