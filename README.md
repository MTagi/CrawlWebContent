# WebAI Same-Host Crawler

Crawler và API trích xuất nội dung chính từ toàn bộ các URL nội bộ (cùng host). Mục tiêu: nhanh, tiết kiệm tài nguyên, giảm trùng lặp header/footer.

## Công nghệ và tối ưu
- **Async HTTP**: `httpx` với HTTP/2 + keep-alive pooling, hạn `max_connections` dựa trên concurrency để tận dụng băng thông.
- **Event loop nhanh**: `uvloop` (nếu có trên Linux/macOS) thay loop mặc định, giảm overhead.
- **Parser tốc độ cao**: `selectolax` (Rust backend) nhanh hơn BeautifulSoup/lxml cho DOM traversal.
- **Loại bỏ chrome**: bắt token từ `header/footer/nav` trang gốc, và gỡ chúng ở các trang sau; cũng loại bỏ `script/style/noscript/template`.
- **Chọn nội dung chính**: ưu tiên `article/main/section/div` có nhiều từ và `<p>`, fallback toàn bộ body đã làm sạch.
- **Chuẩn hóa URL**: hạ lowercase scheme/host, mặc định https, bỏ query tracking (`utm_*`, `gclid`, `fbclid`, ...), giữ path; giúp giảm trùng lặp.
- **Chống trùng**: set `visited` + `enqueued`; kiểm tra cùng host trước khi crawl; chỉ nhận `content-type` chứa `text/html`.
- **Thân thiện I/O**: gzip/brotli (`Accept-Encoding`), timeout ngắn để tránh treo request.

## Cách crawler hoạt động (tóm tắt)
1. Chuẩn hóa URL khởi đầu, kiểm tra scheme http/https.
2. Tạo hàng đợi async; enqueue URL gốc; khởi chạy worker theo `concurrency`.
3. Mỗi URL: GET -> bỏ nếu không phải HTML hoặc status >= 400 hoặc khác host.
4. Parse bằng selectolax; lưu token header/footer/nav lần đầu (trang gốc).
5. Trích title, liên kết nội bộ, và nội dung chính (đã bỏ chrome, script/style, token lặp).
6. Enqueue liên kết nội bộ mới, lặp đến khi hết queue hoặc đạt `max_pages`.

## Cài đặt
```bash
conda create -y -n webcrawler python=3.11
conda activate webcrawler
pip install -r requirements.txt
```

## Chạy CLI
```bash
python web_crawler.py https://example.com --max-pages 200 --concurrency 15 --timeout 12 --output crawl.json --allow-path-regex "/product|/item"
```
- `--max-pages 0` để không giới hạn.
- `--allow-path-regex` để chỉ crawl URL có path khớp regex (ví dụ chỉ sản phẩm); `start_url` luôn được phép.
- Kết quả: JSON list `{url, title, text}` (UTF-8).

## Chạy API (FastAPI + Swagger)
```bash
uvicorn api:app --reload --port 8000
```
- Health: `GET /`
- Swagger UI: `GET /docs`
- Crawl: `POST /crawl` body:
  ```json
  {
    "start_url": "https://example.com",
    "max_pages": 200,
    "concurrency": 15,
    "timeout": 12,
    "allow_path_regex": "/product|/item"
  }
  ```
- Response: `{ "count": n, "duration_ms": t, "pages": [ {url, title, text}, ... ] }`

## Tinh chỉnh hiệu năng
- Tăng/giảm `--concurrency` theo băng thông và độ ổn định của site; nếu gặp 429/5xx, giảm concurrency hoặc tăng timeout.
- `max_pages` để chặn crawl quá rộng; thêm filter path (có thể chỉnh trong code) nếu muốn chỉ lấy sản phẩm.
- Timeout thấp giúp giải phóng slot nhanh; có thể tăng với site chậm.
- Nếu cần render JS: chỉ bật Playwright/renderer ngoài luồng khi thực sự cần (chưa tích hợp mặc định để giữ nhẹ).

## Hạn chế/ghi chú
- Không render JS; chỉ HTML tĩnh.
- Không phân trang ưu tiên; FIFO queue thuần túy, có thể đổi sang priority nếu cần.
- Không lưu frontier/visited ngoài RAM; cho crawl lớn có thể chuyển sang Redis/Bloom filter.
