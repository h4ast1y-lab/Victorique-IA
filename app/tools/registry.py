import asyncio
import inspect
import json
from typing import Dict, Any, Callable, List, Optional

from app.config import settings
from app.security.permissions import ActionCategory, security_manager
from app.spotify import tools as spotify_tools
from app.tools.file_tools import (
    list_directory, read_file, search_files, write_file, create_directory, delete_file
)
from app.tools.office import create_document, edit_pdf, edit_spreadsheet, edit_word
from app.tools.organizer import move_files, rename_file
from app.tools.system_tools import calculate, get_system_info, get_system_metrics
from app.tools.web_search import search_web, read_url
from app.rag.retrieval import retrieve
from app.tools.catalog import DISCOVER, DISCOVERY_SCHEMA


_SHORT_DESCRIPTIONS = {
    "search_history": "Find short excerpts in this chat history. Use when an earlier detail is missing.",
    "search_documents": "Search indexed text. Empty query + document reads sequentially. Repeat with next_offset. Cite file and page.",
    "list_directory": "List a directory.",
    "read_file": "Read file text or matching passages. Word ¶n identifies paragraphs.",
    "search_files": "Find files by name or pattern.",
    "get_system_info": "Get computer and OS details.",
    "get_system_metrics": "Measure CPU, RAM, GPU, VRAM and temperatures.",
    "spotify_tocar": "Play an item on Spotify.",
    "spotify_buscar": "Find Spotify items and their URIs.",
    "spotify_fila": "Queue a Spotify track or episode.",
    "spotify_controlar": "Control Spotify playback.",
    "spotify_tocando": "Get current Spotify playback and queue.",
    "write_file": "Write a text file.",
    "edit_word": (
        "Edit DOCX. Read ¶ indices first. Ops: replace(find,replace,count?), append_paragraph(text,style?), "
        "append_heading(text,level), append_table(rows), insert_paragraph(text,before|after), "
        "set_paragraph(index,text), delete_paragraph(index). Use original ¶ indices."
    ),
    "edit_spreadsheet": (
        "Edit Excel/CSV. Ops: set_cells(sheet?,cells:{A1:value}), append_rows(sheet?,rows), "
        "insert_rows(sheet?,at,rows), delete_rows(sheet?,start,count), add_sheet(name,rows?), "
        "rename_sheet(sheet,new_name), delete_sheet(sheet)."
    ),
    "edit_pdf": (
        "Edit PDF pages. Ops: keep_pages(pages:'1-3,5'), delete_pages(pages), rotate(pages?,degrees), "
        "merge(paths), metadata(title?,author?). Create DOCX to rewrite PDF text."
    ),
    "create_document": "Create DOCX/PPTX from Markdown (# starts slides), XLSX/CSV from tables, or MD/TXT. Extension selects format.",
    "create_directory": "Create a directory.",
    "delete_file": "Move file or directory to reversible quarantine.",
    "move_files": "Move items as a batch. Never overwrite destinations.",
    "rename_file": "Rename in place without overwriting.",
    "search_web": "Search the web.",
    "read_url": "Read a public web page.",
}
_PARAMETER_HINTS = {
    "path": "Full path.",
    "url": "Public URL.",
    "output_path": "Optional separate output file.",
    "operations": "Ordered objects with op and its arguments.",
    "start_page": "First page/section, 1-based. Default 1.",
    "end_page": "Last page/section, inclusive. Default first + 2.",
    "pedido": "Search text or Spotify URI.",
}


def _compact_parameters(parameters):
    return {
        **parameters,
        "properties": {
            name: {**prop, "description": _PARAMETER_HINTS[name]}
            if name in _PARAMETER_HINTS and prop.get("description") else prop
            for name, prop in parameters.get("properties", {}).items()
        },
    }


def _tell_library(tool_name: str, params: Dict[str, Any]) -> None:
    """Reads, listings and writes become scenes in the Biblioteca (app/library)."""
    try:
        from app.library import activity
        activity.record_tool(tool_name, params)
    except Exception:
        pass


def _schema(properties: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


class ToolDefinition:
    def __init__(
        self,
        name: str,
        description: str,
        category: ActionCategory,
        func: Callable,
        risk_description: str = "",
        parameters: Optional[Dict[str, Any]] = None,
        always_confirm: bool = False,
    ):
        self.name = name
        self.description = description
        self.category = category
        self.func = func
        self.risk_description = risk_description
        self.parameters = parameters or _schema({})
        # Destructive tools ask for approval even when turbo mode is on.
        self.always_confirm = always_confirm

    @property
    def is_protected(self) -> bool:
        """Category-based: true for tools that normally need user approval."""
        return self.category in (ActionCategory.REQUIRES_AUTH, ActionCategory.EXTERNAL)

    @property
    def needs_approval(self) -> bool:
        if self.always_confirm:
            return True
        if getattr(settings, "turbo_mode", False):
            # Turbo (opt-in): escrita e internet rodam sem interromper o fluxo.
            return False
        return self.is_protected


class ToolRegistry:
    def __init__(self):
        self.tools: Dict[str, ToolDefinition] = {}
        self._register_default_tools()

    def register(self, tool: ToolDefinition):
        self.tools[tool.name] = tool

    def _register_default_tools(self):
        self.register(ToolDefinition(
            name="search_documents",
            description=(
                "Find short passages across indexed documents and chat attachments. "
                "Use precise keywords. Use an empty query with a document name to read it in batches. "
                "Pass next_offset as offset with the same filters to continue. Cite document and page."
            ),
            category=ActionCategory.FREE,
            func=retrieve,
            parameters=_schema({
                "query": {"type": "string"},
                "document": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "offset": {"type": "integer", "minimum": 0},
            }, required=["query"]),
        ))
        self.register(ToolDefinition(
            name="search_history",
            description="Find earlier messages in this conversation when details are missing.",
            category=ActionCategory.FREE,
            func=None,
            parameters=_schema({"query": {"type": "string"}}, required=["query"]),
        ))
        # Category 1: Free (acesso livre para leitura e exploração no computador)
        self.register(ToolDefinition(
            name="list_directory",
            description="Lista arquivos e pastas em qualquer diretório ou disco do computador (ex.: 'C:\\', 'D:\\', 'C:\\Users\\Usuário\\Downloads').",
            category=ActionCategory.FREE,
            func=list_directory,
            parameters=_schema({
                "path": {
                    "type": "string",
                    "description": "Caminho do diretório a listar (ex.: 'C:\\', 'D:\\Livros', 'C:\\Users\\Usuário\\Documents'). Use '.' para a pasta de dados.",
                },
            }),
        ))
        self.register(ToolDefinition(
            name="read_file",
            description=(
                "Lê o conteúdo em texto de arquivos no computador, incluindo PDF, EPUB, Word (.docx), "
                "Excel (.xlsx/.xls), PowerPoint (.pptx) e CSV. Documentos longos vêm em partes "
                "(páginas, seções, planilhas ou slides; padrão 1-3) e 'query' busca trechos. "
                "No Word, [¶n] numera os parágrafos; nas planilhas, colunas em letras e linhas numeradas."
            ),
            category=ActionCategory.FREE,
            func=read_file,
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho completo do arquivo a ler (ex.: 'C:\\caminho\\arquivo.pdf')."},
                "start_page": {
                    "type": "integer",
                    "description": "Parte inicial (1-based): página do PDF, seção do Word, planilha ou slide. Padrão: 1.",
                },
                "end_page": {
                    "type": "integer",
                    "description": "Página/seção final (1-based). Padrão: start_page + 2 (lê 3 páginas por vez).",
                },
                "query": {
                    "type": "string",
                    "description": "Termo opcional para buscar dentro do arquivo e retornar só os trechos encontrados.",
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Máximo de caracteres retornados (padrão 6000).",
                },
            }, required=["path"]),
        ))
        self.register(ToolDefinition(
            name="search_files",
            description="Busca arquivos por nome ou padrão glob em qualquer pasta ou disco do computador.",
            category=ActionCategory.FREE,
            func=search_files,
            parameters=_schema({
                "path": {"type": "string", "description": "Diretório base da busca (ex.: 'C:\\Users\\Usuário', 'D:\\')."},
                "pattern": {
                    "type": "string",
                    "description": "Padrão glob, por exemplo '*.txt', '*.pdf', '*.py'.",
                },
            }),
        ))
        self.register(ToolDefinition(
            name="calculate",
            description="Executa cálculos matemáticos seguros (+, -, *, /, //, %, **).",
            category=ActionCategory.FREE,
            func=calculate,
            parameters=_schema({
                "expression": {
                    "type": "string",
                    "description": "Expressão matemática, por exemplo '(144 ** 0.5) * 15'.",
                },
            }, required=["expression"]),
        ))
        self.register(ToolDefinition(
            name="get_system_info",
            description="Obtém informações do sistema operacional e armazenamento.",
            category=ActionCategory.FREE,
            func=get_system_info,
        ))
        self.register(ToolDefinition(
            name="get_system_metrics",
            description="Obtém métricas em tempo real de hardware: RAM (usada/total), VRAM/GPU (temperatura e uso da placa de vídeo) e CPU.",
            category=ActionCategory.FREE,
            func=get_system_metrics,
        ))
        # Spotify (app/spotify/tools.py): play, queue, pause, volume... Free:
        # controlling the music is harmless.
        for name in spotify_tools.NAMES:
            schema = spotify_tools.SCHEMAS[name]
            self.register(ToolDefinition(
                name=name,
                description=spotify_tools.DESCRIPTIONS[name],
                category=ActionCategory.FREE,
                func=spotify_tools.FUNCTIONS[name],
                parameters=_schema(schema["properties"], schema["required"]),
            ))

        # Category 2: Requires explicit user authorization
        self.register(ToolDefinition(
            name="write_file",
            description="Cria ou sobrescreve um arquivo em diretório autorizado.",
            category=ActionCategory.REQUIRES_AUTH,
            func=write_file,
            risk_description="Esta ação irá criar ou modificar um arquivo no seu computador.",
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho do arquivo a criar/sobrescrever."},
                "content": {"type": "string", "description": "Conteúdo textual completo do arquivo."},
                "overwrite": {
                    "type": "boolean",
                    "description": "Se falso, recusa sobrescrever um arquivo existente.",
                },
            }, required=["path", "content"]),
        ))
        self.register(ToolDefinition(
            name="edit_word",
            description=(
                "Edita um documento Word (.docx) preservando a formatação. Leia antes com read_file "
                "(os [¶n] numeram os parágrafos). Operações, aplicadas em ordem: "
                "{op:'replace', find, replace, count?}; {op:'append_paragraph', text, style?}; "
                "{op:'append_heading', text, level}; {op:'append_table', rows:[[...]]}; "
                "{op:'insert_paragraph', text, before|after: n}; {op:'set_paragraph', index: n, text}; "
                "{op:'delete_paragraph', index: n}. Os números ¶ são os da leitura, mesmo depois "
                "de outras operações. Editado no lugar, o original vai antes para a Reserva; "
                "anexos do chat geram uma cópia em Documentos/Victorique."
            ),
            category=ActionCategory.REQUIRES_AUTH,
            func=edit_word,
            risk_description="O documento Word será alterado (o original fica guardado na Reserva).",
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho do .docx."},
                "operations": {"type": "array", "items": {"type": "object"},
                               "description": "Lista de operações (veja a descrição)."},
                "output_path": {"type": "string",
                                "description": "Opcional: salvar a versão editada em outro arquivo."},
            }, required=["path", "operations"]),
        ))
        self.register(ToolDefinition(
            name="edit_spreadsheet",
            description=(
                "Edita uma planilha Excel (.xlsx/.xlsm; um .xls antigo vira .xlsx) ou um CSV. "
                "Operações: {op:'set_cells', sheet?, cells:{'A1': valor ou '=FÓRMULA'}}; "
                "{op:'append_rows', sheet?, rows:[[...]]}; {op:'insert_rows', sheet?, at, rows}; "
                "{op:'delete_rows', sheet?, start, count}; {op:'add_sheet', name, rows?}; "
                "{op:'rename_sheet', sheet, new_name}; {op:'delete_sheet', sheet}. "
                "O original vai antes para a Reserva."
            ),
            category=ActionCategory.REQUIRES_AUTH,
            func=edit_spreadsheet,
            risk_description="A planilha será alterada (o original fica guardado na Reserva).",
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho da planilha (.xlsx, .xlsm, .xls, .csv, .tsv)."},
                "operations": {"type": "array", "items": {"type": "object"},
                               "description": "Lista de operações (veja a descrição)."},
                "output_path": {"type": "string",
                                "description": "Opcional: salvar a versão editada em outro arquivo."},
            }, required=["path", "operations"]),
        ))
        self.register(ToolDefinition(
            name="edit_pdf",
            description=(
                "Edita as páginas de um PDF: {op:'keep_pages', pages:'1-3,5'} (extrair/reordenar), "
                "{op:'delete_pages', pages}, {op:'rotate', pages?, degrees}, "
                "{op:'merge', paths:[outros PDFs]}, {op:'metadata', title?, author?}. "
                "O texto dentro do PDF não é editável: para reescrever, crie um .docx com create_document. "
                "Use output_path para gerar um PDF novo; sem ele, o original vai para a Reserva."
            ),
            category=ActionCategory.REQUIRES_AUTH,
            func=edit_pdf,
            risk_description="O PDF será alterado ou um novo PDF será criado.",
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho do PDF."},
                "operations": {"type": "array", "items": {"type": "object"},
                               "description": "Lista de operações (veja a descrição)."},
                "output_path": {"type": "string", "description": "Opcional: arquivo PDF de saída."},
            }, required=["path", "operations"]),
        ))
        self.register(ToolDefinition(
            name="create_document",
            description=(
                "Cria um documento novo: .docx ou .pptx a partir de texto estilo Markdown "
                "(# títulos, - listas, tabelas | a | b |; no .pptx cada # é um slide), "
                ".xlsx a partir de 'rows' ou 'sheets', .csv a partir de 'rows', ou .md/.txt."
            ),
            category=ActionCategory.REQUIRES_AUTH,
            func=create_document,
            risk_description="Um novo documento será criado no seu computador.",
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho do arquivo novo (a extensão define o tipo)."},
                "content": {"type": "string", "description": "Texto estilo Markdown (docx, pptx, md, txt)."},
                "title": {"type": "string", "description": "Título opcional do documento."},
                "rows": {"type": "array", "items": {"type": "array"},
                         "description": "Linhas da tabela (xlsx, csv); a primeira é o cabeçalho."},
                "sheets": {"type": "object",
                           "description": "Para .xlsx com várias planilhas: {nome: [[linhas]]}."},
                "overwrite": {"type": "boolean",
                              "description": "Substituir um arquivo existente (o antigo vai para a Reserva)."},
            }, required=["path"]),
        ))
        self.register(ToolDefinition(
            name="create_directory",
            description="Cria uma nova pasta em diretório autorizado.",
            category=ActionCategory.REQUIRES_AUTH,
            func=create_directory,
            risk_description="Esta ação criará um novo diretório no sistema.",
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho da pasta a criar."},
            }, required=["path"]),
        ))
        self.register(ToolDefinition(
            name="delete_file",
            description=(
                "Descarta um arquivo ou pasta: o item vai para a Reserva (_Quarentena) dentro da "
                "pasta autorizada. Nada é apagado de verdade, e o usuário pode desfazer."
            ),
            category=ActionCategory.REQUIRES_AUTH,
            func=delete_file,
            risk_description="O item sairá do lugar e irá para a Reserva (_Quarentena). Pode ser desfeito.",
            always_confirm=True,
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho do arquivo/pasta a descartar."},
                "recursive": {
                    "type": "boolean",
                    "description": "Necessário para enviar uma pasta não vazia à Reserva.",
                },
            }, required=["path"]),
        ))
        self.register(ToolDefinition(
            name="move_files",
            description=(
                "Move vários arquivos/pastas de uma vez, segundo um plano origem → destino "
                "(caminhos completos). O usuário vê o plano inteiro antes de aprovar; tudo fica "
                "no histórico e pode ser desfeito. Destinos existentes nunca são sobrescritos."
            ),
            category=ActionCategory.REQUIRES_AUTH,
            func=move_files,
            risk_description="Os itens listados mudarão de pasta conforme o plano. Pode ser desfeito.",
            always_confirm=True,
            parameters=_schema({
                "moves": {
                    "type": "array",
                    "description": "Plano: lista de {origem, destino}, ambos caminhos completos.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "origem": {"type": "string"},
                            "destino": {"type": "string"},
                        },
                        "required": ["origem", "destino"],
                    },
                },
                "descricao": {"type": "string", "description": "Resumo do plano (ex.: 'Separar PDFs por ano')."},
            }, required=["moves"]),
        ))
        self.register(ToolDefinition(
            name="rename_file",
            description="Renomeia um arquivo ou pasta na mesma pasta (sem sobrescrever). Pode ser desfeito.",
            category=ActionCategory.REQUIRES_AUTH,
            func=rename_file,
            risk_description="O item será renomeado. Pode ser desfeito.",
            always_confirm=True,
            parameters=_schema({
                "path": {"type": "string", "description": "Caminho atual do arquivo/pasta."},
                "new_name": {"type": "string", "description": "Novo nome, sem pastas."},
            }, required=["path", "new_name"]),
        ))

        # Category 3: External (Internet)
        self.register(ToolDefinition(
            name="search_web",
            description="Realiza pesquisa de informações na internet.",
            category=ActionCategory.EXTERNAL,
            func=search_web,
            risk_description="Esta ação conectará à internet para buscar informações externas.",
            parameters=_schema({
                "query": {"type": "string", "description": "Consulta de pesquisa."},
                "max_results": {
                    "type": "integer",
                    "description": "Número máximo de resultados (1 a 10).",
                },
            }, required=["query"]),
        ))
        self.register(ToolDefinition(
            name="read_url",
            description="Acessa e lê o conteúdo textual de uma página da web pública a partir de sua URL.",
            category=ActionCategory.EXTERNAL,
            func=read_url,
            risk_description="Esta ação conectará à internet para ler o conteúdo da página web informada.",
            parameters=_schema({
                "url": {"type": "string", "description": "URL completa da página web (ex.: 'https://exemplo.com/artigo')."},
                "max_chars": {
                    "type": "integer",
                    "description": "Limite máximo de caracteres a extrair (padrão 6000).",
                },
            }, required=["url"]),
        ))

    @staticmethod
    def _resource_target(params: Dict[str, Any]) -> str:
        for key in ("path", "query", "expression", "url", "pedido", "acao"):
            if params.get(key) is not None:
                return str(params.get(key))
        moves = params.get("moves")
        if isinstance(moves, list):
            return f"{len(moves)} item(ns) no plano"
        return "local"

    @staticmethod
    def _normalize_params(tool: ToolDefinition, params: Dict[str, Any]) -> Dict[str, Any]:
        """Drops unknown keys and checks required fields before execution."""
        schema = tool.parameters or {}
        properties = schema.get("properties") or {}
        cleaned = {k: v for k, v in params.items() if k in properties}
        missing = [k for k in schema.get("required", []) if k not in cleaned]
        if missing:
            raise ValueError(
                "Parâmetros obrigatórios ausentes: " + ", ".join(missing)
            )
        return cleaned

    async def _run_tool(self, tool: ToolDefinition, params: Dict[str, Any]) -> Dict[str, Any]:
        """Executes an already-authorized/free tool. Internal use only."""
        resource_target = self._resource_target(params)
        try:
            params = self._normalize_params(tool, params)
            if inspect.iscoroutinefunction(tool.func):
                result = await tool.func(**params)
            else:
                # File, OCR and Office tools block (disk, big documents); in a
                # thread they no longer freeze every other request and stream.
                result = await asyncio.to_thread(tool.func, **params)

            security_manager.log_action(
                action_type=tool.name,
                category=tool.category,
                resource=resource_target,
                authorized=True,
                details="Executed successfully"
            )
            _tell_library(tool.name, params)
            return {"status": "success", "result": result}
        except Exception as e:
            security_manager.log_action(
                action_type=tool.name,
                category=tool.category,
                resource=resource_target,
                authorized=True,
                details=f"Execution error: {str(e)}"
            )
            return {"status": "error", "error": str(e)}

    async def execute_tool(
        self,
        name: str,
        params: Dict[str, Any],
        authorized: bool = False,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Public entry point used by the HTTP API and by the model tool-calling
        loop.

        `authorized` is accepted only for backward compatibility and is NEVER
        trusted: protected and external tools always create a pending
        authorization request, resolved server-side by the user.
        """
        tool = self.tools.get(name)
        if not tool:
            return {"error": f"Ferramenta desconhecida: '{name}'", "status": "error"}
        if not isinstance(params, dict):
            return {"error": "Parâmetros inválidos: esperado um objeto JSON.", "status": "error"}

        try:
            params = self._normalize_params(tool, params)
        except ValueError as e:
            return {"status": "error", "error": str(e)}

        if name == "search_history":
            import asyncio
            from app.memory.conversation_store import conversation_store
            conversation_id = (context or {}).get("conversation_id")
            if not conversation_id:
                return {"status": "error", "error": "Busca disponível somente na conversa atual."}
            excerpts = await asyncio.to_thread(conversation_store.search_history, conversation_id, params["query"])
            return {"status": "success", "result": {"excerpts": excerpts}}

        if name == "search_documents":
            scope = context or {}
            try:
                result = await tool.func(
                    **params, project_id=scope.get("project_id"),
                    conversation_id=scope.get("conversation_id"),
                    include_library=scope.get("include_library", True),
                )
                return {"status": "success", "result": result}
            except (ValueError, TypeError, OSError) as exc:
                return {"status": "error", "error": str(exc)}

        resource_target = self._resource_target(params)

        if tool.needs_approval:
            action_id = security_manager.create_authorization_request(
                action_type=tool.name,
                category=tool.category,
                resource=resource_target,
                description=tool.risk_description,
                payload=params,
                context=context,
            )
            return {
                "status": "requires_authorization",
                "action_id": action_id,
                "tool_name": tool.name,
                "category": tool.category.value,
                "resource": resource_target,
                "description": tool.risk_description,
                "parameters": params
            }

        return await self._run_tool(tool, params)

    async def execute_approved_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        """
        Executes a pending action previously approved by the user.
        Only called by the authorization endpoint with the server-stored payload.
        """
        tool = self.tools.get(action.get("action_type"))
        if not tool:
            return {"status": "error", "error": "Ferramenta da autorização não existe mais."}
        if not (tool.is_protected or tool.always_confirm):
            return {"status": "error", "error": "Ação livre não deveria exigir autorização."}
        params = action.get("payload", {})
        return await self._run_tool(tool, params)

    def tool_descriptions(self):
        return {name: _SHORT_DESCRIPTIONS.get(name, tool.description) for name, tool in self.tools.items()}

    def get_ollama_tools(self, names=None) -> List[Dict[str, Any]]:
        """Compact schemas for the selected tools, in stable registration order."""
        tools = []
        for tool in self.tools.values():
            if names is not None and tool.name not in names:
                continue
            description = _SHORT_DESCRIPTIONS.get(tool.name, tool.description)
            if tool.needs_approval:
                description += " Requires user approval."
            tools.append({
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": description,
                    "parameters": _compact_parameters(tool.parameters),
                },
            })
        if names is not None and DISCOVER in names:
            tools.append(DISCOVERY_SCHEMA)
        return tools

    def get_tool_schemas_for_prompt(self, names=None) -> str:
        """Text representation for engines without native function calls."""
        return 'For a tool call output only {"name":"tool","arguments":{}}. Available tools:\n' + "\n".join(
            json.dumps(item["function"], ensure_ascii=False, separators=(",", ":"))
            for item in self.get_ollama_tools(names)
        )


tool_registry = ToolRegistry()
