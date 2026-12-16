# ClickUp Proxy Seguro

Proxy em Python (FastAPI) para um agente de IA usar o ClickUp **sem nunca ver o token real**.
O agente só alcança as operações liberadas aqui, e cada pedido é validado antes de chegar à API do ClickUp.

## Por que existe

O token pessoal do ClickUp dá acesso a tudo: apagar listas, mudar responsáveis, criar tarefas em qualquer espaço.
Entregar esse token a um agente que roda num contêiner é arriscado. O proxy fica no meio:

```
[Agente / contêiner]                [Proxy — sua máquina]                 [ClickUp]
        │  Bearer PROXY_TOKEN              │  Authorization: CLICKUP_TOKEN        │
        │ ───────────────────────────────▶ │ ───────────────────────────────────▶ │
        │  POST /tasks/123/comments        │  POST /api/v2/task/123/comment       │
   conhece só o                       guarda o token                     acesso total,
   PROXY_TOKEN                        real do ClickUp                    agora restrito
```

- O **token do ClickUp** fica só no `.env` da máquina que roda o proxy.
- O **agente** recebe outro segredo, o `PROXY_TOKEN`. Se vazar, basta gerar outro; o ClickUp não fica exposto.
- Cada pedido passa por **validação**: token correto, corpo dentro do esquema (Pydantic), status numa lista permitida, tamanhos limitados.

## Operações liberadas

| Método | Caminho | O que faz | Limite |
|---|---|---|---|
| `GET` | `/health` | Verificação de saúde | sem autenticação |
| `GET` | `/tasks/bugs` | Bugs abertos ou reprovados no QA do dono configurado | precisa de `BUGS_LIST_ID` e `OWNER_USER_ID` |
| `GET` | `/tasks/{id}` | Lê uma tarefa (campos vazios filtrados) | |
| `GET` | `/tasks/{id}/comments` | Lê os comentários | |
| `POST` | `/tasks/{id}/comments` | Adiciona comentário | até 10.000 caracteres |
| `PUT` | `/tasks/{id}/status` | Muda o status | só os de `ALLOWED_STATUSES` |
| `PUT` | `/tasks/{id}/description` | Substitui a descrição (markdown) | até 50.000 caracteres |
| `GET` | `/tasks/{id}/fields` | Lista todos os campos personalizados | |
| `PUT` | `/tasks/{id}/fields/{field_id}` | Altera um campo personalizado | `field_id` precisa ser UUID |
| `GET` | `/tasks/{id}/attachments/{att_id}` | Baixa anexo de imagem | só `image/*`, até 5 MB |

**Fora de propósito:** criar ou apagar tarefas, listas e espaços; mudar nome, responsáveis, prioridade ou prazo;
baixar anexos que não sejam imagem; webhooks e usuários. Liberar qualquer um deles exige editar o `app.py`: o agente não tem como pedir.

## Como usar

1. Copie o exemplo de configuração e preencha:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

   - `CLICKUP_TOKEN`: seu token do ClickUp (Settings → Apps).
   - `PROXY_TOKEN`: um segredo aleatório, por exemplo `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
   - Opcional: `BUGS_LIST_ID`, `OWNER_USER_ID` e `ALLOWED_STATUSES`.

2. Inicie o proxy no Windows:

   ```powershell
   .\run.ps1
   ```

   O script cria o ambiente virtual na primeira vez, instala as dependências e sobe o servidor.
   Em Linux ou macOS: `python -m venv venv && venv/bin/pip install -r requirements.txt && venv/bin/uvicorn app:app --port 8765`.

3. Teste:

   ```bash
   curl http://localhost:8765/health
   curl -H "Authorization: Bearer SEU_PROXY_TOKEN" http://localhost:8765/tasks/abc123
   ```

   A documentação interativa fica em http://localhost:8765/docs.

4. No contêiner do agente, configure só a URL do proxy (`http://host.docker.internal:8765`) e o `PROXY_TOKEN`.

## Tecnologias

Python 3.10+, FastAPI, httpx (cliente assíncrono), Pydantic e Uvicorn.

## Segurança

- Nunca faça commit do `.env` (ele já está no `.gitignore`).
- O `run.ps1` escuta em `0.0.0.0` para o contêiner alcançar a máquina. Se o agente roda na própria máquina, troque para `127.0.0.1`.
- Os logs registram pedidos recusados, sem mostrar segredos.

---

Projeto de [Bismarck Parente](https://bismarckparentedev-bit.github.io/).
