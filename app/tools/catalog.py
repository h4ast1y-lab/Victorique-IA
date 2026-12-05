"""Select a small catalog from the current task without another model call."""
import re
import unicodedata


DISCOVER = "discover_tools"
GROUPS = {
    "documents": ("search_documents", "read_file"),
    "files": ("list_directory", "search_files", "read_file"),
    "write": ("write_file", "create_directory", "create_document"),
    "edit": ("edit_word", "edit_spreadsheet", "edit_pdf", "read_file"),
    "organize": ("move_files", "rename_file", "delete_file", "list_directory", "search_files"),
    "web": ("search_web", "read_url"),
    "system": ("get_system_metrics", "get_system_info"),
    "math": ("calculate",),
    "music": ("spotify_tocar", "spotify_controlar", "spotify_fila", "spotify_tocando", "spotify_buscar"),
}
PATTERNS = {
    "documents": r"document|anexo|\bpdf\b|relatorio|planilha|contrato|\bdocx\b|\bxlsx\b",
    "files": r"\barquivos?\b|\bpastas?\b|diretorio|[a-z]:\\|\b(?:files?|folders?)\b",
    "write": r"(cri[ea]|salv|grav|escrev|ger[ea]).{0,36}(arquiv|document|pasta|pdf|planilha|relatorio)",
    "edit": r"edit|revis|corrig|alter|atualiz",
    "organize": r"organiz|renome|mov[ea]|apag|delet|exclu",
    "web": r"internet|\bsite\b|noticia|naveg|\bweb\b|\bonline\b",
    "system": r"\b(?:cpu|ram|gpu|vram|hardware|processador)\b|memoria.{0,16}(uso|livre)",
    "math": r"calcul|\b\d+\s*[-+*/×÷]\s*\d+",
    "music": r"spotify|musica|\balbum\b|playlist|\bfaixa\b|\bpodcast\b|(?:que|qual) (?:esta )?tocando",
}
SPECIALTIES = {
    "edit": {
        "edit_word": r"\b(?:word|docx)\b",
        "edit_spreadsheet": r"planilha|\b(?:excel|xlsx|xlsm|csv|tsv)\b",
        "edit_pdf": r"\bpdf\b",
    },
    "music": {
        "spotify_controlar": r"paus|volume|aleatori|repit|curtir|descurtir|pul[ae]|retom",
        "spotify_tocar": r"\b(?:toca|toque|reproduza)\b",
        "spotify_fila": r"\bfila\b",
        "spotify_buscar": r"busqu|procur|pesquis",
        "spotify_tocando": r"\btocando\b|\bqual musica\b",
    },
    "system": {
        "get_system_metrics": r"uso|livre|temperatura|consumo|ocupad",
        "get_system_info": r"especifica|configuracao|\bqual modelo\b",
    },
}
DISCOVERY_SCHEMA = {
    "type": "function", "function": {
        "name": DISCOVER, "description": "Find tools for a task when the available tools are insufficient.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                       "required": ["query"], "additionalProperties": False},
    },
}


def normalize(text):
    return "".join(c for c in unicodedata.normalize("NFKD", text.casefold()) if not unicodedata.combining(c))


def factual_web_query(text):
    """Bias automatic lookup toward named entities, current facts and explicit research."""
    clean = normalize(text).strip()
    if not clean or len(clean) > 500 or "\n" in clean or re.search(r"https?://|[a-z]:[\\/]", clean):
        return False
    if re.search(PATTERNS["documents"], clean) or re.search(r"\b(meu|minha|meus|minhas|senha|token|cpf)\b", clean):
        return False
    return bool(re.search(
        r"^(?:quem (?:foi|e|sao|era)|quando (?:nasceu|morreu|surgiu|ocorreu|terminou|comecou|foi)|"
        r"onde (?:fica|nasceu|ocorreu)|qual (?:e )?a (?:capital|populacao)|"
        r"where is|who (?:is|was|were)|pesquis\w*|busque na web|procure na internet)"
        r"\b|\b(?:ultimas noticias|cotacao|previsao do tempo|atualmente|hoje em dia|cite fontes|com fontes|dados atualizados|"
        r"qual (?:e )?o (?:preco|valor)|latest news|current price)\b", clean,
    ))


def select(query, names, *, documents=False, previous=()):
    query = normalize(query).strip()
    document_task = documents or bool(re.search(PATTERNS["documents"], query))
    selected = set()
    for group, pattern in PATTERNS.items():
        if re.search(pattern, query):
            if group == "edit" and not document_task:
                continue
            direct = {name for name, match in SPECIALTIES.get(group, {}).items() if re.search(match, query)}
            selected.update(direct or GROUPS[group])
            if group == "edit":
                selected.add("read_file")
    if re.search(r"https?://", query):
        selected.add("read_url")
    if not document_task and re.search(r"\bpesquis\w*\b", query) and not selected:
        selected.add("search_web")
    if documents:
        selected.update(GROUPS["documents"])
    if re.search(r"^(?:e|agora|tambem|continue|de novo|repita)\b", query):
        selected.update(previous)
    selected.update(name for name in names if name in query)
    return selected.intersection(names)


def for_turn(query, names, *, documents=False, previous=()):
    selected = select(query, names, documents=documents, previous=previous)
    ambiguous = re.search(
        r"\b(abra|busque|procure|encontre|pesquise|execute|verifique|acesse|veja|confira|continue|faca|mostre)\b",
        normalize(query),
    )
    if selected or ambiguous:
        selected.add(DISCOVER)
    return selected


def discover(query, descriptions, offered):
    """Offer only new matches. Keep discovery itself independent of executors."""
    matches = select(query, descriptions) - offered
    if matches:
        return matches
    words = set(re.findall(r"\b\w{4,}\b", normalize(query)))
    ranked = []
    for name, description in descriptions.items():
        if name not in offered:
            score = len(words.intersection(re.findall(r"\b\w{4,}\b", normalize(name.replace("_", " ") + " " + description))))
            if score:
                ranked.append((-score, name))
    return {name for _, name in sorted(ranked)[:4]}
