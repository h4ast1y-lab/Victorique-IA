import asyncio
from html import unescape
import ipaddress
import re
import socket
import urllib.parse
from typing import Any, Dict
from xml.etree import ElementTree
import httpx

def _plain(html: str) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", "", html)).split())


def _duck_results(html: str):
    links = re.findall(
        r"""<a\b(?=[^>]*\bclass=['"]result-link['"])[^>]*\bhref=['"]([^'"]+)['"][^>]*>(.*?)</a>""",
        html, re.S,
    )
    snippets = re.findall(r"""<td\b[^>]*\bclass=['"]result-snippet['"][^>]*>(.*?)</td>""", html, re.S)
    # On pages with no snippet for a result, avoid associating a later result's
    # snippet with the wrong citation.
    if len(snippets) != len(links):
        snippets = [""] * len(links)
    for (link, title), snippet in zip(links, snippets):
        link = unescape(link)
        url = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query).get("uddg", [link])[0]
        yield {"title": _plain(title), "url": url, "snippet": _plain(snippet)}


def _rss_results(data: bytes):
    if len(data) > 256_000 or b"<!doctype" in data.lower():
        return []
    try:
        tree = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        return []
    return [
        {"title": _plain(item.findtext("title", "")), "url": item.findtext("link", ""),
         "snippet": _plain(item.findtext("description", ""))}
        for item in tree.findall("./channel/item")
    ]


async def search_web(query: str, max_results: int = 5) -> Dict[str, Any]:
    """Search public pages after the user enables web search or approves the tool."""
    limit = max(1, min(10, max_results))
    term = re.sub(r"^(?:quem (?:foi|é|era|são)|who (?:is|was|were))\s+", "", query, flags=re.I)
    term = term.strip().rstrip("?") or query
    sources = (
        ("DuckDuckGo", "https://lite.duckduckgo.com/lite/", {"q": term}),
        ("Bing", "https://www.bing.com/search", {"q": term, "format": "rss"}),
    )
    async with httpx.AsyncClient(timeout=5.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
        for source, url, params in sources:
            try:
                response = await client.get(url, params=params)
                if response.status_code != 200:
                    continue
                parsed = _duck_results(response.text) if source == "DuckDuckGo" else _rss_results(response.content)
                results = [item for item in parsed if _is_safe_public_url(item["url"])][:limit]
                if results:
                    return {"query": query, "total_found": len(results), "results": results, "source": f"Web ({source})"}
            except (httpx.HTTPError, ValueError):
                continue
    return {"query": query, "error": "A busca não retornou fontes públicas.", "results": []}


async def public_web_results(query: str) -> list[dict[str, str]]:
    """Bounded read-only search for a turn where the user enabled automatic web."""
    try:
        response = await search_web(query, max_results=4)
    except (httpx.HTTPError, TimeoutError):
        return []
    return [
        {"title": unescape(item["title"])[:120], "url": item["url"][:1000], "snippet": item["snippet"][:360]}
        for item in response.get("results", []) if _is_safe_public_url(item["url"])
    ]


MAX_REDIRECTS = 5
MAX_PAGE_BYTES = 3 * 1024 * 1024  # a page bigger than this is cut before parsing
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")


def _ip_is_public(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    # is_global is False for private, loopback, link-local, CGNAT (100.64/10),
    # reserved and unspecified ranges, in IPv4 and IPv6 alike.
    return ip.is_global and not ip.is_multicast


def _is_safe_public_url(url: str) -> bool:
    """Syntactic check: http(s), a host, and no obviously internal name or IP.

    The host is resolved again right before each request (see _host_is_public),
    which also catches names and odd notations that point inside the network.
    """
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        if not host or parsed.username or parsed.password:
            return False
        if host == "localhost" or host.endswith(_BLOCKED_SUFFIXES):
            return False
        try:
            ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            return True  # a name: resolved and checked before connecting
        return _ip_is_public(host)
    except Exception:
        return False


def _host_is_public(host: str) -> bool:
    """Every address the host resolves to must be public (blocks SSRF)."""
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    return bool(infos) and all(_ip_is_public(str(info[4][0])) for info in infos)


def _blocked(url: str, reason: str) -> Dict[str, Any]:
    return {"url": url, "error": reason, "status": "error"}


async def read_url(url: str, max_chars: int = 6000) -> Dict[str, Any]:
    """
    Lê e extrai o conteúdo em texto limpo de uma página web específica.
    Requisito de segurança: deve ser autorizada explicitamente pelo usuário.
    """
    url = (url or "").strip()
    if not _is_safe_public_url(url):
        return _blocked(url, "URL inválida ou não permitida (apenas URLs públicas http/https são aceitas).")

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    }

    try:
        # Redirects are followed by hand so every hop is checked again: a
        # public page must not bounce the request to 127.0.0.1 or the LAN.
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            current = url
            for _hop in range(MAX_REDIRECTS + 1):
                host = urllib.parse.urlparse(current).hostname or ""
                if not await asyncio.to_thread(_host_is_public, host):
                    return _blocked(current, "Endereço interno ou inexistente; só páginas públicas podem ser lidas.")
                async with client.stream("GET", current, headers=headers) as resp:
                    if resp.is_redirect and resp.headers.get("location"):
                        current = urllib.parse.urljoin(str(resp.url), resp.headers["location"])
                        if not _is_safe_public_url(current):
                            return _blocked(current, "A página redirecionou para um endereço não permitido.")
                        continue
                    if resp.status_code != 200:
                        return _blocked(current, f"Não foi possível acessar a página (HTTP {resp.status_code})")
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body.extend(chunk)
                        if len(body) >= MAX_PAGE_BYTES:
                            break
                    try:
                        html = bytes(body[:MAX_PAGE_BYTES]).decode(resp.encoding or "utf-8", errors="replace")
                    except LookupError:  # unknown charset in the headers
                        html = bytes(body[:MAX_PAGE_BYTES]).decode("utf-8", errors="replace")
                    break
            else:
                return _blocked(url, "Redirecionamentos demais.")
            url = current
            # Extrai título
            title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
            title = title_match.group(1).strip() if title_match else "Sem título"
            title = re.sub(r"\s+", " ", title)

            # Remove scripts, estilos e navegações
            clean = re.sub(r"<script.*?</script>", "", html, flags=re.DOTALL | re.IGNORECASE)
            clean = re.sub(r"<style.*?</style>", "", clean, flags=re.DOTALL | re.IGNORECASE)
            clean = re.sub(r"<svg.*?</svg>", "", clean, flags=re.DOTALL | re.IGNORECASE)
            clean = re.sub(r"<nav.*?</nav>", "", clean, flags=re.DOTALL | re.IGNORECASE)
            clean = re.sub(r"<header.*?</header>", "", clean, flags=re.DOTALL | re.IGNORECASE)
            clean = re.sub(r"<footer.*?</footer>", "", clean, flags=re.DOTALL | re.IGNORECASE)
            # Remove tags HTML
            clean = re.sub(r"<[^>]+>", " ", clean)
            # Normaliza espaços
            clean = re.sub(r"\s+", " ", clean).strip()

            if len(clean) > max_chars:
                clean = clean[:max_chars] + "... [conteúdo truncado por limite de tamanho]"

            return {
                "url": url,
                "title": title,
                "content": clean,
                "status": "success",
                "length_chars": len(clean),
                "source": "Web (Página externa)"
            }
    except Exception as e:
        return {
            "url": url,
            "error": f"Erro de conexão ao acessar a página: {str(e)}",
            "status": "error"
        }
