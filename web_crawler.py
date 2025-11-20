"""
Asynchronous same-host crawler that collects readable text from pages.
Usage:
    python web_crawler.py https://example.com --max-pages 200 --output crawl.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from dataclasses import dataclass
from typing import Iterable, Optional, Pattern, Set
from urllib.parse import (
    urljoin,
    urlencode,
    urlsplit,
    urlunsplit,
    parse_qsl,
)

import httpx
from selectolax.parser import HTMLParser, Node

# Use uvloop for faster event loop when available.
try:  # pragma: no cover - perf optimization
    import uvloop

    uvloop.install()
except Exception:
    pass


TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "gclid",
    "fbclid",
    "mc_cid",
    "mc_eid",
}


@dataclass
class CrawlResult:
    url: str
    title: str
    text: str


def collapse_spaces(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def normalize_url(url: str) -> str:
    split = urlsplit(url)
    if not split.scheme:
        # Default to https if the user forgot a scheme.
        split = split._replace(scheme="https")

    qs = [
        (k, v)
        for k, v in parse_qsl(split.query, keep_blank_values=True)
        if k not in TRACKING_PARAMS
    ]
    cleaned_query = urlencode(qs, doseq=True)
    return urlunsplit(
        (split.scheme.lower(), split.netloc.lower(), split.path or "/", cleaned_query, "")
    )


def same_host(url: str, host: str) -> bool:
    split = urlsplit(url)
    return split.scheme in {"http", "https"} and split.netloc.lower() == host.lower()


def path_allowed(url: str, allow_pattern: Optional[Pattern[str]], start_url: str) -> bool:
    if allow_pattern is None or url == start_url:
        return True
    path = urlsplit(url).path or "/"
    return bool(allow_pattern.search(path))


def text_collapse(node: Optional[Node]) -> str:
    if node is None:
        return ""
    text = node.text(separator=" ", strip=True)
    return collapse_spaces(text)


def extract_links(tree: HTMLParser, base_url: str, host: str) -> Set[str]:
    links: Set[str] = set()
    for tag in tree.css("a[href]"):
        href = tag.attributes.get("href", "")
        if href.startswith(("mailto:", "tel:", "javascript:")):
            continue
        absolute = normalize_url(urljoin(base_url, href))
        if same_host(absolute, host):
            links.add(absolute)
    return links


def header_footer_tokens(tree: HTMLParser) -> Set[str]:
    tokens: Set[str] = set()
    for tag in tree.css("header, footer, nav"):
        text = text_collapse(tag)
        if len(text) >= 20:
            tokens.add(text)
    return tokens


def prune_tree(
    tree: HTMLParser, drop_chrome: bool, common_tokens: Optional[Set[str]]
) -> HTMLParser:
    for selector in ("script", "style", "noscript", "template"):
        for tag in tree.css(selector):
            tag.decompose()

    if drop_chrome:
        for selector in ("header", "footer", "nav", "aside"):
            for tag in tree.css(selector):
                tag.decompose()

    if common_tokens:
        # Remove nodes whose full text matches known chrome tokens.
        body = tree.body
        if body:
            for tag in list(body.traverse()):
                text = text_collapse(tag) if hasattr(tag, "text") else ""
                if text and text in common_tokens:
                    tag.decompose()

    return tree


def extract_main_text(
    tree: HTMLParser,
    drop_chrome: bool,
    common_tokens: Optional[Set[str]],
) -> str:
    tree = prune_tree(tree, drop_chrome=drop_chrome, common_tokens=common_tokens)
    body = tree.body
    if body is None:
        return ""

    candidates = []
    for node in tree.css("article, main, section, div"):
        text = text_collapse(node)
        word_count = len(text.split())
        if word_count >= 30:
            score = word_count + len(node.css("p")) * 2
            candidates.append((score, text))

    if candidates:
        return max(candidates, key=lambda item: item[0])[1]

    return text_collapse(body)


class SameHostCrawler:
    def __init__(
        self,
        start_url: str,
        max_pages: int = 200,
        concurrency: int = 15,
        request_timeout: int = 12,
        allow_path_regex: Optional[str] = None,
    ) -> None:
        normalized = normalize_url(start_url)
        parsed = urlsplit(normalized)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("Only http/https URLs are supported")
        self.start_url = normalized
        self.host = parsed.netloc.lower()
        self.max_pages = max_pages if max_pages > 0 else 0
        self.concurrency = max(1, concurrency)
        self.request_timeout = request_timeout
        try:
            self.allow_pattern: Optional[Pattern[str]] = (
                re.compile(allow_path_regex) if allow_path_regex else None
            )
        except re.error as exc:
            raise ValueError(f"Invalid allow_path_regex: {exc}") from exc

        self.client: Optional[httpx.AsyncClient] = None
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self.visited: Set[str] = set()
        self.enqueued: Set[str] = set()
        self.scheduled = 0
        self.results: list[CrawlResult] = []
        self.chrome_tokens: Set[str] = set()

    async def crawl(self) -> list[CrawlResult]:
        limits = httpx.Limits(
            max_connections=self.concurrency * 2,
            max_keepalive_connections=self.concurrency * 2,
        )
        headers = {
            "User-Agent": "WebAI-Crawler/1.0 (+https://example.com)",
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.6",
            "Accept-Language": "en-US,en;q=0.8",
            "Accept-Encoding": "gzip, deflate, br",
        }

        async with httpx.AsyncClient(
            headers=headers,
            limits=limits,
            http2=True,
            follow_redirects=True,
            timeout=self.request_timeout,
        ) as client:
            self.client = client
            await self._enqueue(self.start_url)

            workers = [asyncio.create_task(self._worker()) for _ in range(self.concurrency)]
            await self.queue.join()
            for w in workers:
                w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

        return self.results

    async def _enqueue(self, url: str) -> None:
        if url in self.visited or url in self.enqueued:
            return
        if self.max_pages and self.scheduled >= self.max_pages:
            return
        if not path_allowed(url, self.allow_pattern, self.start_url):
            return
        self.scheduled += 1
        self.enqueued.add(url)
        await self.queue.put(url)

    async def _worker(self) -> None:
        while True:
            url = await self.queue.get()
            try:
                self.enqueued.discard(url)
                if url in self.visited:
                    continue
                self.visited.add(url)
                await self._process_url(url)
            finally:
                self.queue.task_done()

    async def _process_url(self, url: str) -> None:
        assert self.client is not None
        try:
            resp = await self.client.get(url)
            if resp.status_code >= 400:
                return
            content_type = resp.headers.get("content-type", "")
            if "text/html" not in content_type:
                return
            html = resp.text
            final_url = normalize_url(str(resp.url))
        except Exception:
            return

        if not same_host(final_url, self.host):
            return

        tree = HTMLParser(html)
        if not tree.body:
            return
        if not self.chrome_tokens:
            self.chrome_tokens = header_footer_tokens(tree)

        title = text_collapse(tree.css_first("title")) if tree.css_first("title") else ""
        new_links = extract_links(tree, final_url, self.host)

        main_text = extract_main_text(
            tree=tree,
            drop_chrome=final_url != self.start_url,
            common_tokens=self.chrome_tokens if final_url != self.start_url else None,
        )
        self.results.append(CrawlResult(url=final_url, title=title, text=main_text))

        for link in new_links:
            if not path_allowed(link, self.allow_pattern, self.start_url):
                continue
            if link not in self.visited:
                await self._enqueue(link)


def parse_args(argv: Optional[Iterable[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Crawl all reachable pages on the same host and extract readable text.",
    )
    parser.add_argument("start_url", help="Starting URL to crawl (http/https).")
    parser.add_argument(
        "--max-pages",
        type=int,
        default=200,
        help="Maximum number of pages to crawl (0 = no limit).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=15,
        help="Number of concurrent requests (tune for faster/slower crawling).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=12,
        help="Per-request timeout in seconds.",
    )
    parser.add_argument(
        "--allow-path-regex",
        type=str,
        default="",
        help="Only crawl URLs whose path matches this regex (start URL always allowed).",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="",
        help="Optional path to save results as JSON. Defaults to STDOUT.",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = parse_args(argv)
    crawler = SameHostCrawler(
        start_url=args.start_url,
        max_pages=args.max_pages,
        concurrency=args.concurrency,
        request_timeout=args.timeout,
        allow_path_regex=args.allow_path_regex or None,
    )

    results = asyncio.run(crawler.crawl())
    payload = [result.__dict__ for result in results]

    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    else:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
