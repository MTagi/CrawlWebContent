"""
FastAPI wrapper to expose the crawler as an HTTP API with Swagger UI.
Run: uvicorn api:app --reload --port 8000
"""

from __future__ import annotations

from typing import List

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, HttpUrl

from web_crawler import SameHostCrawler


app = FastAPI(
    title="Same-host crawler",
    description="Crawl all reachable pages on the same host and extract main text.",
    version="1.0.0",
)


class CrawlRequest(BaseModel):
    start_url: HttpUrl
    max_pages: int = Field(200, ge=0, le=10000, description="0 = no limit")
    concurrency: int = Field(15, ge=1, le=100)
    timeout: int = Field(12, ge=1, le=60, description="Per-request timeout in seconds")
    allow_path_regex: str | None = Field(
        default=None,
        description="Chỉ crawl URL có path khớp regex này (start_url luôn được phép).",
    )


class Page(BaseModel):
    url: str
    title: str
    text: str


class CrawlResponse(BaseModel):
    count: int
    duration_ms: float
    pages: List[Page]


@app.get("/", summary="Health check")
async def root():
    return {"status": "ok", "message": "Use /docs for Swagger UI"}


@app.post("/crawl", response_model=CrawlResponse, summary="Crawl same-host pages")
async def crawl(request: CrawlRequest):
    import time

    started = time.perf_counter()
    try:
        crawler = SameHostCrawler(
            start_url=str(request.start_url),
            max_pages=request.max_pages,
            concurrency=request.concurrency,
            request_timeout=request.timeout,
            allow_path_regex=request.allow_path_regex,
        )
        results = await crawler.crawl()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # pragma: no cover - surface unexpected errors to client
        raise HTTPException(status_code=500, detail="Crawler failed") from exc

    duration_ms = (time.perf_counter() - started) * 1000.0
    pages = [Page(url=r.url, title=r.title, text=r.text) for r in results]
    return CrawlResponse(count=len(pages), duration_ms=duration_ms, pages=pages)
