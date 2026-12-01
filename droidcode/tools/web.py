from __future__ import annotations

import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urljoin

import httpx

from ..permissions import Action
from ..process import clip
from .base import Prepared, Tool, ToolError, obj, string

MAX_BYTES = 1_000_000
REDIRECTS = {301, 302, 303, 307, 308}


class MarkdownParser(HTMLParser):
    ignore = {"script", "style", "svg", "template", "noscript", "nav", "footer", "iframe"}
    block = {"p", "div", "article", "section", "main", "blockquote", "table", "tr", "ul", "ol", "title"}

    def __init__(self, url: str):
        super().__init__(convert_charrefs=True)
        self.url = url
        self.output: list[str] = []
        self.skipping: list[str] = []
        self.links: list[str] = []
        self.pre = False

    def handle_starttag(self, tag, attrs):
        if tag in self.ignore:
            self.skipping.append(tag)
            return
        if self.skipping:
            return
        if tag in self.block:
            self.output.append("\n\n")
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.output.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "br":
            self.output.append("\n")
        elif tag == "li":
            self.output.append("\n- ")
        elif tag == "pre":
            self.pre = True
            self.output.append("\n\n" + "\x60" * 3 + "\n")
        elif tag == "code" and not self.pre:
            self.output.append("\x60")
        elif tag == "a":
            href = dict(attrs).get("href")
            target = urljoin(self.url, href) if href else ""
            allowed = target.startswith(("http://", "https://"))
            self.links.append(target if allowed else "")
            if allowed:
                self.output.append("[")
        elif tag == "td" and self.output:
            self.output.append(" | ")

    def handle_endtag(self, tag):
        if self.skipping:
            if tag == self.skipping[-1]:
                self.skipping.pop()
            return
        if tag == "a" and self.links:
            target = self.links.pop()
            if target:
                self.output.append(f"](<{target.replace('>', '%3E').replace(' ', '%20')}>)")
        elif tag == "pre":
            self.pre = False
            self.output.append("\n" + "\x60" * 3 + "\n\n")
        elif tag == "code" and not self.pre:
            self.output.append("\x60")
        elif tag in self.block or tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.output.append("\n\n")

    def handle_data(self, data):
        if not self.skipping:
            self.output.append(data if self.pre else re.sub(r"\s+", " ", data))

    def markdown(self) -> str:
        text = "".join(self.output).strip()
        blocks = text.split("\x60" * 3)
        for index in range(0, len(blocks), 2):
            blocks[index] = re.sub(r"\n[ \t]*(?:\n[ \t]*){2,}", "\n\n", blocks[index])
        return ("\x60" * 3).join(blocks)


def address(url: httpx.URL) -> str:
    if url.scheme not in ("http", "https") or not url.host or url.userinfo:
        raise ToolError("Use uma URL HTTP(S) pública sem credenciais.")
    if url.port not in (None, 80 if url.scheme == "http" else 443):
        raise ToolError("web_fetch usa apenas as portas HTTP(S) padrão.")
    answers = socket.getaddrinfo(url.raw_host.decode("ascii"), None, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(item[4][0] for item in answers))
    for item in addresses:
        parsed = ipaddress.ip_address(item)
        checked = getattr(parsed, "ipv4_mapped", None) or parsed
        if not checked.is_global or checked.is_multicast:
            raise ToolError("web_fetch exige resolução DNS para endereços públicos.")
    if not addresses:
        raise ToolError("O domínio não resolveu para um endereço público.")
    return addresses[0]


class WebFetch(Tool):
    name = "web_fetch"
    description = "Baixa uma página HTTP(S) pública e converte texto HTML em Markdown."
    schema = obj(url=string(minLength=1, maxLength=8192))
    read_only = True

    def prepare(self, args, state) -> Prepared:
        url = httpx.URL(args["url"])
        return Prepared(Action(self.name, str(url)), lambda: self.fetch(url))

    @staticmethod
    def fetch(url: httpx.URL) -> dict:
        with httpx.Client(timeout=httpx.Timeout(18, connect=6), trust_env=False,
                          limits=httpx.Limits(max_keepalive_connections=0),
                          follow_redirects=False) as client:
            for _ in range(6):
                host = url.raw_host.decode("ascii")
                ip = address(url)
                pinned_host = f"[{ip}]" if ":" in ip else ip
                pinned = url.copy_with(host=pinned_host, fragment=None)
                host_header = f"[{host}]" if ":" in host else host
                # httpcore passes sni_hostname to the TLS backend for name validation.
                request = client.build_request(
                    "GET", pinned,
                    headers={"Host": host_header, "User-Agent": "DroidCode/0.1", "Accept-Encoding": "identity"},
                    extensions={"sni_hostname": host},
                )
                response = client.send(request, stream=True)
                try:
                    if response.status_code in REDIRECTS and response.headers.get("location"):
                        url = url.join(response.headers["location"])
                        continue
                    response.raise_for_status()
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise ToolError("A página retornou um corpo comprimido apesar do pedido de texto direto.")
                    kind = response.headers.get("content-type", "").lower()
                    if kind and not (kind.startswith("text/") or "xhtml" in kind
                                     or "json" in kind or "xml" in kind):
                        raise ToolError("O endereço retornou conteúdo que não é texto.")
                    data = bytearray()
                    truncated = False
                    for chunk in response.iter_bytes(chunk_size=16384):
                        room = MAX_BYTES - len(data)
                        data.extend(chunk[:room])
                        if len(chunk) > room:
                            truncated = True
                            break
                    try:
                        body = data.decode(response.encoding or "utf-8", errors="replace")
                    except LookupError:
                        body = data.decode("utf-8", errors="replace")
                    if "html" in kind or (not kind and body.lstrip().startswith("<")):
                        parser = MarkdownParser(str(url))
                        parser.feed(body)
                        parser.close()
                        body = parser.markdown()
                    text = clip(body, 24_000)
                    if truncated and text == body:
                        text = clip(body + "\n[...truncado, use offset/limit]", 24_000)
                    return {"url": str(url), "markdown": text,
                            "truncated": truncated or text != body}
                finally:
                    response.close()
        raise ToolError("A página excedeu o limite de redirecionamentos.")
