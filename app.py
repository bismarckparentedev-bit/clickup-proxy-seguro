"""
ClickUp Proxy Seguro — proxy que restringe o que um agente pode fazer no ClickUp

Exposes a minimal, well-defined surface of ClickUp operations to the
sandboxed Claude container. The real ClickUp token never leaves the host:
the container authenticates with a separate bearer token (PROXY_TOKEN)
and only the endpoints declared here are reachable.

Available operations:
  - GET  /tasks/bugs                              — list the owner's open/qa-reject bugs (needs BUGS_LIST_ID and OWNER_USER_ID)
  - GET  /tasks/{id}                              — read a single task (includes attachments + custom_fields)
  - GET  /tasks/{id}/comments                     — read comments (includes per-comment attachments)
  - POST /tasks/{id}/comments                     — add a comment (length capped)
  - PUT  /tasks/{id}/status                       — change status (whitelist only)
  - PUT  /tasks/{id}/description                  — replace task description (markdown, length capped)
  - GET  /tasks/{id}/fields                       — list ALL custom fields including empty ones (discovery)
  - PUT  /tasks/{id}/fields/{field_id}            — set a custom field value (field_id must be UUID format)
  - GET  /tasks/{id}/attachments/{att_id}         — stream image attachment (image/* only, max 5MB)

Not exposed (intentional):
  - delete tasks / lists / spaces
  - create new tasks
  - modify task name/assignees/due-date/priority
  - download non-image attachments (PDFs, videos, etc.)
  - any operation outside the whitelist above
"""

import logging
import os
import re
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

load_dotenv()

CLICKUP_TOKEN = os.environ.get("CLICKUP_TOKEN")
PROXY_TOKEN = os.environ.get("PROXY_TOKEN")
CLICKUP_BASE = "https://api.clickup.com/api/v2"

# Lista do ClickUp que contém os bugs (list_id). Descubra pelo campo list.id
# de qualquer task em GET /tasks/{id}. Sem ela, /tasks/bugs responde 503.
BUGS_LIST_ID = os.environ.get("BUGS_LIST_ID", "").strip()
# ID do usuário ClickUp "dono" dos bugs (assignee ou custom field "Responsável").
OWNER_USER_ID = os.environ.get("OWNER_USER_ID", "").strip()

# Status que o agente pode aplicar. Ajuste ao fluxo do seu espaço no ClickUp
# com ALLOWED_STATUSES="aberto,em progresso,closed" (separados por vírgula).
ALLOWED_STATUSES = {
    s.strip().lower()
    for s in os.environ.get(
        "ALLOWED_STATUSES",
        "aberto,em progresso,bloqueado,code review,qa testing,qa reject,closed",
    ).split(",")
    if s.strip()
}

MAX_COMMENT_LEN = 10_000
MAX_ATTACHMENT_SIZE = 5 * 1024 * 1024  # 5 MB
MAX_DESCRIPTION_LEN = 50_000  # raw markdown desc — keep enough for image refs etc.

if not CLICKUP_TOKEN:
    raise SystemExit("CLICKUP_TOKEN não definido. Configure .env antes de iniciar.")
if not PROXY_TOKEN:
    raise SystemExit("PROXY_TOKEN não definido. Configure .env antes de iniciar.")


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("clickup-proxy")


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.client = httpx.AsyncClient(
        base_url=CLICKUP_BASE,
        headers={"Authorization": CLICKUP_TOKEN},
        timeout=30.0,
    )
    log.info("ClickUp client iniciado")
    try:
        yield
    finally:
        await app.state.client.aclose()
        log.info("ClickUp client encerrado")


app = FastAPI(
    title="ClickUp Proxy Seguro",
    description="Capability-restricting proxy entre o sandbox Claude e a ClickUp API.",
    version="1.0.0",
    lifespan=lifespan,
)


def verify_token(authorization: Annotated[str, Header()] = ""):
    expected = f"Bearer {PROXY_TOKEN}"
    if not authorization or authorization != expected:
        prefix = authorization[:16] if authorization else "<vazio>"
        log.warning("Auth rejeitada (header começa com: %s)", prefix)
        raise HTTPException(401, "Bearer token inválido ou ausente")


AuthRequired = Depends(verify_token)


class CommentBody(BaseModel):
    text: str = Field(..., min_length=1, max_length=MAX_COMMENT_LEN)


class StatusBody(BaseModel):
    status: str = Field(..., min_length=1, max_length=64)


class DescriptionBody(BaseModel):
    # `min_length=0` permite zerar a description; max segue MAX_DESCRIPTION_LEN.
    description: str = Field(..., min_length=0, max_length=MAX_DESCRIPTION_LEN)


class FieldValueBody(BaseModel):
    # Custom fields no ClickUp aceitam tipos heterogêneos (string, number,
    # bool, list, dict) dependendo do tipo do field. Não restringimos aqui —
    # passamos cru para a ClickUp API validar contra o schema do field.
    value: Any


# field_id no ClickUp é UUID v4 lowercase (8-4-4-4-12 hex).
FIELD_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _summarize_attachment(a: dict) -> dict:
    """Resume metadata de um attachment, omitindo URL crua (caller usa /attachments/<id>)."""
    return {
        "id": a.get("id"),
        "title": a.get("title"),
        "extension": a.get("extension"),
        "mimetype": a.get("mimetype"),
        "size": a.get("size"),
        "date": a.get("date"),
    }


def _summarize_custom_field(cf: dict) -> dict:
    """Resume custom field; passa o value cru (caller interpreta por type)."""
    return {
        "id": cf.get("id"),
        "name": cf.get("name"),
        "type": cf.get("type"),
        "value": cf.get("value"),
    }


def _summarize_task(t: dict) -> dict:
    return {
        "id": t.get("id"),
        "name": t.get("name"),
        "url": t.get("url"),
        "status": (t.get("status") or {}).get("status"),
        "date_updated": t.get("date_updated"),  # epoch ms (string) — usado para dedupe por versão
        "description": (t.get("description") or "")[:MAX_DESCRIPTION_LEN],
        "text_content": (t.get("text_content") or "")[:MAX_DESCRIPTION_LEN],
        "attachments": [_summarize_attachment(a) for a in (t.get("attachments") or [])],
        "custom_fields": [
            _summarize_custom_field(cf)
            for cf in (t.get("custom_fields") or [])
            if cf.get("value") is not None
        ],
    }


@app.get("/health")
async def health():
    return {"ok": True, "service": "clickup-proxy-seguro"}


def _is_owned_by_owner(task: dict) -> bool:
    """
    O dono (OWNER_USER_ID) pode ter ownership de 2 formas:
      1. `assignees[]` tradicional (clickup nativo)
      2. Custom field "Responsável", comum em espaços que separam autor e responsável
    Cobertura defensiva — value do custom field pode vir em vários formatos.
    """
    # 1. Assignees tradicionais
    if any(str(a.get("id")) == OWNER_USER_ID for a in (task.get("assignees") or [])):
        return True

    # 2. Custom field "Responsável" (também aceita "responsavel" sem acento)
    for cf in (task.get("custom_fields") or []):
        name = (cf.get("name") or "").lower()
        if "responsável" not in name and "responsavel" not in name:
            continue
        value = cf.get("value")
        if value is None:
            continue
        # Lista de user objects ou lista de IDs
        if isinstance(value, list):
            for v in value:
                if isinstance(v, dict) and str(v.get("id")) == OWNER_USER_ID:
                    return True
                if isinstance(v, (int, str)) and str(v) == OWNER_USER_ID:
                    return True
        # User object único
        elif isinstance(value, dict) and str(value.get("id")) == OWNER_USER_ID:
            return True
        # ID escalar
        elif str(value) == OWNER_USER_ID:
            return True
    return False


@app.get("/tasks/bugs", dependencies=[AuthRequired])
async def list_bugs():
    """Lista bugs do dono (OWNER_USER_ID) em status `aberto` ou `qa reject`,
    considerando ownership via assignees OU custom field "Responsável".

    Implementação: pagina o endpoint /list/{BUGS_LIST_ID}/task da ClickUp
    (em vez de /view/{id}/task) pra escapar de filtros server-side da view
    que podem ocultar tasks com status "qa reject" mesmo quando o dono
    era responsável. O /list endpoint também já retorna description
    e custom_fields populados, então é possível pular o fetch full por task
    na maioria dos casos.
    """
    import asyncio

    if not BUGS_LIST_ID or not OWNER_USER_ID:
        raise HTTPException(503, "Configure BUGS_LIST_ID e OWNER_USER_ID no .env para usar /tasks/bugs")

    # Pagina a lista. ClickUp /list/{id}/task devolve até 100 tasks por página
    # (page=0,1,2,...). Continuamos enquanto a página vier cheia.
    all_tasks: list[dict] = []
    page = 0
    while True:
        r = await app.state.client.get(
            f"/list/{BUGS_LIST_ID}/task",
            params={
                "page": page,
                "subtasks": "true",
                "include_closed": "false",
                "archived": "false",
            },
        )
        if r.status_code != 200:
            log.error(
                "GET /list/%s/task page=%d → %d: %s",
                BUGS_LIST_ID, page, r.status_code, r.text[:200],
            )
        r.raise_for_status()
        page_tasks = r.json().get("tasks", [])
        if not page_tasks:
            break
        all_tasks.extend(page_tasks)
        # ClickUp não devolve total — paramos quando a página veio com menos
        # de 100 itens (última página). Hard cap em 10 páginas (1000 tasks)
        # como safety net pra não rodar pra sempre.
        if len(page_tasks) < 100 or page >= 9:
            break
        page += 1

    owner_tasks = [t for t in all_tasks if _is_owned_by_owner(t)]
    filtered = [
        t
        for t in owner_tasks
        if (t.get("status") or {}).get("status", "").lower() in ("aberto", "qa reject")
    ]

    # /list/{id}/task em geral já traz description + custom_fields completos,
    # mas pra alguns casos (custom fields raros) o ClickUp omite. Pra ser
    # consistente com o comportamento anterior, ainda fazemos fetch full em
    # paralelo quando a description estiver vazia.
    async def _fetch_full(task_id: str) -> dict | None:
        try:
            tr = await app.state.client.get(f"/task/{task_id}")
            if tr.status_code == 200:
                return tr.json()
            log.warning("fetch full /task/%s → %d", task_id, tr.status_code)
        except Exception as e:
            log.warning("fetch full /task/%s exception: %s", task_id, e)
        return None

    needs_full = [t for t in filtered if not (t.get("description") or "").strip()]
    if needs_full:
        full_results = await asyncio.gather(
            *(_fetch_full(t["id"]) for t in needs_full)
        )
        by_id = {t["id"]: t for t in filtered}
        for full in full_results:
            if full and full.get("id"):
                by_id[full["id"]] = full
        enriched = [by_id[t["id"]] for t in filtered]
    else:
        enriched = filtered

    log.info(
        "GET /tasks/bugs → %d bugs (do dono: %d, list total: %d, pages: %d, full_fetched: %d)",
        len(enriched), len(owner_tasks), len(all_tasks), page + 1, len(needs_full),
    )
    return [_summarize_task(t) for t in enriched]


@app.get("/tasks/{task_id}", dependencies=[AuthRequired])
async def get_task(task_id: str):
    r = await app.state.client.get(f"/task/{task_id}")
    if r.status_code == 404:
        raise HTTPException(404, "Task não encontrada")
    r.raise_for_status()
    t = r.json()
    log.info("GET /tasks/%s → ok", task_id)
    return {
        **_summarize_task(t),
        "assignees": [
            {"id": a.get("id"), "username": a.get("username")}
            for a in t.get("assignees", [])
        ],
        "list_id": (t.get("list") or {}).get("id"),
    }


@app.get("/tasks/{task_id}/comments", dependencies=[AuthRequired])
async def get_comments(task_id: str):
    r = await app.state.client.get(f"/task/{task_id}/comment")
    if r.status_code == 404:
        raise HTTPException(404, "Task não encontrada")
    r.raise_for_status()
    data = r.json()
    comments = data.get("comments") or []
    log.info("GET /tasks/%s/comments → %d", task_id, len(comments))
    return [
        {
            "id": c.get("id"),
            "user": (c.get("user") or {}).get("username"),
            "text": c.get("comment_text"),
            "date": c.get("date"),
            "attachments": [
                _summarize_attachment(a)
                for a in (c.get("comment_attachment") or [])
            ],
        }
        for c in comments
    ]


@app.get("/tasks/{task_id}/attachments/{attachment_id}", dependencies=[AuthRequired])
async def get_attachment(task_id: str, attachment_id: str):
    """
    Stream do binário de um anexo. Restrições:
      - mimetype DEVE começar com image/
      - tamanho máximo: 5 MB
      - attachment_id deve pertencer à task ou aos comments dela
    """
    # 1. Buscar task pra localizar o anexo (tanto na task quanto nos comments)
    rt = await app.state.client.get(f"/task/{task_id}")
    if rt.status_code == 404:
        raise HTTPException(404, "Task não encontrada")
    rt.raise_for_status()
    t = rt.json()

    candidates = list(t.get("attachments") or [])

    # comments também podem ter anexos
    rc = await app.state.client.get(f"/task/{task_id}/comment")
    if rc.status_code == 200:
        for c in (rc.json().get("comments") or []):
            candidates.extend(c.get("comment_attachment") or [])

    att = next((a for a in candidates if a.get("id") == attachment_id), None)
    if not att:
        raise HTTPException(404, "Anexo não encontrado nesta task")

    # 2. Validar mimetype — só imagens
    mimetype = (att.get("mimetype") or "").lower()
    if not mimetype.startswith("image/"):
        log.warning(
            "GET attach %s/%s REJEITADO: mimetype '%s' não é image/*",
            task_id, attachment_id, mimetype,
        )
        raise HTTPException(415, f"Mimetype '{mimetype}' não permitido. Só image/*.")

    # 3. Validar tamanho declarado (se conhecido)
    declared_size = att.get("size")
    if isinstance(declared_size, int) and declared_size > MAX_ATTACHMENT_SIZE:
        raise HTTPException(
            413,
            f"Anexo > {MAX_ATTACHMENT_SIZE} bytes (declarado: {declared_size}).",
        )

    url = att.get("url")
    if not url:
        raise HTTPException(500, "URL do anexo ausente na resposta do ClickUp")

    # 4. Download streaming, com limite hard
    chunks: list[bytes] = []
    total = 0
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as dl:
        # ClickUp attachments às vezes são CDN signed (sem auth), às vezes precisam token.
        # Tentamos primeiro sem auth (CDN público é o caso mais comum).
        try:
            async with dl.stream("GET", url) as r:
                if r.status_code == 401 or r.status_code == 403:
                    raise httpx.HTTPStatusError("auth needed", request=r.request, response=r)
                r.raise_for_status()
                cl = r.headers.get("content-length")
                if cl and int(cl) > MAX_ATTACHMENT_SIZE:
                    raise HTTPException(413, f"Anexo > {MAX_ATTACHMENT_SIZE} bytes (content-length).")
                async for chunk in r.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > MAX_ATTACHMENT_SIZE:
                        raise HTTPException(413, f"Anexo > {MAX_ATTACHMENT_SIZE} bytes (streaming).")
                    chunks.append(chunk)
        except httpx.HTTPStatusError:
            # Fallback: tenta com token do ClickUp
            chunks.clear()
            total = 0
            async with dl.stream(
                "GET", url, headers={"Authorization": CLICKUP_TOKEN}
            ) as r:
                r.raise_for_status()
                cl = r.headers.get("content-length")
                if cl and int(cl) > MAX_ATTACHMENT_SIZE:
                    raise HTTPException(413, f"Anexo > {MAX_ATTACHMENT_SIZE} bytes (content-length).")
                async for chunk in r.aiter_bytes(chunk_size=65536):
                    total += len(chunk)
                    if total > MAX_ATTACHMENT_SIZE:
                        raise HTTPException(413, f"Anexo > {MAX_ATTACHMENT_SIZE} bytes (streaming).")
                    chunks.append(chunk)

    content = b"".join(chunks)
    log.info(
        "GET /tasks/%s/attachments/%s → %d bytes (%s)",
        task_id, attachment_id, total, mimetype,
    )
    return Response(content=content, media_type=mimetype)


@app.post("/tasks/{task_id}/comments", dependencies=[AuthRequired])
async def post_comment(task_id: str, body: CommentBody):
    r = await app.state.client.post(
        f"/task/{task_id}/comment",
        json={"comment_text": body.text},
    )
    if r.status_code == 404:
        raise HTTPException(404, "Task não encontrada")
    r.raise_for_status()
    log.info("POST /tasks/%s/comments → %d chars", task_id, len(body.text))
    return {"ok": True, "id": r.json().get("id")}


@app.put("/tasks/{task_id}/status", dependencies=[AuthRequired])
async def update_status(task_id: str, body: StatusBody):
    status_lower = body.status.strip().lower()
    if status_lower not in ALLOWED_STATUSES:
        log.warning("PUT /tasks/%s/status REJEITADO: %s", task_id, body.status)
        raise HTTPException(
            400,
            f"Status '{body.status}' não permitido. Use um de: {sorted(ALLOWED_STATUSES)}",
        )
    r = await app.state.client.put(
        f"/task/{task_id}",
        json={"status": status_lower},
    )
    if r.status_code == 404:
        raise HTTPException(404, "Task não encontrada")
    r.raise_for_status()
    log.info("PUT /tasks/%s/status → %s", task_id, status_lower)
    return {"ok": True, "status": status_lower}


@app.put("/tasks/{task_id}/description", dependencies=[AuthRequired])
async def update_description(task_id: str, body: DescriptionBody):
    """
    Substitui a description (markdown) de uma task. NÃO faz merge — sobrescreve
    o conteúdo inteiro. Caller deve incluir o conteúdo anterior no body se
    quiser preservar partes (idiomático: append no fim, prefix no início).
    """
    r = await app.state.client.put(
        f"/task/{task_id}",
        json={"description": body.description},
    )
    if r.status_code == 404:
        raise HTTPException(404, "Task não encontrada")
    r.raise_for_status()
    log.info(
        "PUT /tasks/%s/description → %d chars",
        task_id, len(body.description),
    )
    return {"ok": True, "chars": len(body.description)}


@app.get("/tasks/{task_id}/fields", dependencies=[AuthRequired])
async def list_fields(task_id: str):
    """
    Lista TODOS os custom fields da task (inclusive os com value=None).
    Útil pra agentes descobrirem os field_ids antes de chamar
    PUT /tasks/{id}/fields/{field_id}. O GET /tasks/{id} normal filtra os
    vazios pra reduzir ruído nos prompts.
    """
    r = await app.state.client.get(f"/task/{task_id}")
    if r.status_code == 404:
        raise HTTPException(404, "Task não encontrada")
    r.raise_for_status()
    t = r.json()
    fields = [_summarize_custom_field(cf) for cf in (t.get("custom_fields") or [])]
    log.info("GET /tasks/%s/fields → %d fields", task_id, len(fields))
    return fields


@app.put("/tasks/{task_id}/fields/{field_id}", dependencies=[AuthRequired])
async def update_custom_field(task_id: str, field_id: str, body: FieldValueBody):
    """
    Atualiza o valor de um custom field específico. O `field_id` deve ser
    o UUID retornado por GET /tasks/{id}/fields (ou /tasks/{id}).

    O `value` é passado cru pra ClickUp — o schema depende do tipo do field:
      - text/short_text: string
      - number: number
      - drop_down: index (int)
      - labels: list[str] (UUIDs das labels)
      - users: list[int] (user IDs)
      - date: epoch ms (int)
      - checkbox: bool
    Erros de tipo retornam 400 do ClickUp upstream.
    """
    if not FIELD_ID_RE.match(field_id):
        log.warning("PUT /tasks/%s/fields/%s REJEITADO: field_id mal formado", task_id, field_id)
        raise HTTPException(400, "field_id deve ser UUID v4 (lowercase, 8-4-4-4-12)")
    r = await app.state.client.post(
        f"/task/{task_id}/field/{field_id}",
        json={"value": body.value},
    )
    if r.status_code == 404:
        raise HTTPException(404, "Task ou field não encontrado")
    if r.status_code >= 400:
        # Surface o erro do ClickUp pra o caller ver detalhes do schema.
        log.warning(
            "PUT /tasks/%s/fields/%s → %d: %s",
            task_id, field_id, r.status_code, r.text[:200],
        )
        raise HTTPException(r.status_code, f"ClickUp upstream: {r.text[:200]}")
    log.info("PUT /tasks/%s/fields/%s → ok", task_id, field_id)
    return {"ok": True}
