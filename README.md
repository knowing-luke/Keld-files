# Keld-files

Five small utilities for the Apify platform. Each folder is one self-contained Actor (Python).

| Folder | What it does |
|---|---|
| `bulk-file-downloader` | Downloads a list of file URLs into storage, optionally as one ZIP |
| `bulk-url-status-checker` | Checks a list of URLs, or the links on a page, for status, redirects and breakage |
| `pdf-text-extractor` | Extracts text or Markdown from PDFs |
| `image-text-ocr` | Extracts text from images (OCR) |
| `image-converter-resizer` | Converts and resizes images (WebP, AVIF, JPEG, PNG) |

Each Actor acts only on URLs the user supplies. Each folder has its own README and a local
self-test (`python3 selftest.py`).

To build one on Apify from this repository, set the Actor's source to Git repository with the URL
`https://github.com/knowing-luke/Keld-files#main:<folder>`.
