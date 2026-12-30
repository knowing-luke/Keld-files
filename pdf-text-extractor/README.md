# PDF Text Extractor

Give this Actor a list of PDF URLs and it returns the text of each PDF as plain text or Markdown, for the whole document or page by page. Each result also has the page count, the document metadata (title, author, creation date) and a flag that tells you when a PDF is probably a scan with no text in it.

**Common uses:** convert PDF to text or PDF to Markdown from a URL, extract text from many PDFs at once, pull the text of selected pages with a page range, and prepare documents for search indexes, RAG pipelines and LLM prompts.

It reads the text that is already stored in the PDF. It does **not** do OCR, so scanned or image-only PDFs come back with empty text and `is_probably_scanned: true`.

## What it does

For every URL in the input the Actor:

1. downloads the file, in a stream, and stops early if the file is larger than your limit or is not a PDF,
2. extracts the text of the pages you asked for,
3. saves one item to the dataset, whether the PDF worked or not.

A failed PDF never stops the run. Its item has `status: "error"` and an `error` message that says what went wrong (for example `HTTP 404 Not Found`, `Not a PDF`, `PDF is encrypted and requires a password`).

The Actor only fetches the URLs you give it. It does not crawl, follow links inside PDFs, log in anywhere or use proxies.

## Who it is for

- People who feed documents to search indexes, RAG pipelines or language models and need the text of many PDFs in one go.
- Analysts and researchers who collect reports, papers, filings or manuals as PDF and want to search or process their text.
- Developers who need a simple "URL in, text out" step in an automation, without running a PDF library themselves.

## Input

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `urls` | array of strings | required | Direct links to PDF files (http or https). One dataset item is produced per URL. |
| `outputFormat` | `"text"` or `"markdown"` | `"text"` | Plain text, or Markdown with headings, paragraphs and bullet lists (best effort, see below). |
| `perPage` | boolean | `false` | Also return a `pages` list with the text of each page. |
| `pageRange` | string | all pages | Pages to extract, for example `1-5,8` or `10-`. Pages are numbered from 1. Applied to every PDF. |
| `includeMetadata` | boolean | `true` | Include title, author, creation date and other metadata stored in the PDF. |
| `maxFileSizeMb` | integer | `50` | Larger files are not processed (1 to 500). |
| `maxPages` | integer | `500` | At most this many pages are extracted per PDF (1 to 10,000). |
| `timeoutSecs` | integer | `60` | Time allowed for downloading one PDF, per attempt (1 to 600). |
| `maxConcurrency` | integer | `5` | Number of PDFs downloaded at the same time (1 to 20). |

Example input:

```json
{
    "urls": [
        "https://example.com/reports/annual-report-2024.pdf",
        "https://example.com/manuals/user-guide.pdf"
    ],
    "outputFormat": "text",
    "perPage": true,
    "pageRange": "1-3"
}
```

## Output

One dataset item per input URL. Example of a successful item (with `perPage: true` and `pageRange: "1-3"`, texts shortened):

```json
{
    "url": "https://example.com/reports/annual-report-2024.pdf",
    "status": "ok",
    "error": null,
    "page_count": 48,
    "pages_extracted": 3,
    "char_count": 5214,
    "is_probably_scanned": false,
    "pages_without_text": 0,
    "truncated": false,
    "size_bytes": 1834022,
    "metadata": {
        "title": "Annual report 2024",
        "author": "Example Ltd",
        "producer": "Example PDF Writer 3.1",
        "creation_date": "2025-02-03T09:15:00+01:00"
    },
    "note": null,
    "output_format": "text",
    "text": "Annual report 2024\nExample Ltd\n...",
    "text_key": null,
    "text_url": null,
    "pages": [
        { "page": 1, "text": "Annual report 2024\nExample Ltd\n..." },
        { "page": 2, "text": "Contents\n..." },
        { "page": 3, "text": "Letter from the chair\n..." }
    ],
    "pages_key": null,
    "pages_url": null
}
```

Example of a failed item:

```json
{
    "url": "https://example.com/missing.pdf",
    "status": "error",
    "error": "HTTP 404 Not Found",
    "page_count": null,
    "pages_extracted": null,
    "char_count": null,
    "is_probably_scanned": null,
    "pages_without_text": null,
    "truncated": null,
    "size_bytes": null,
    "metadata": null,
    "note": null,
    "output_format": "text",
    "text": null,
    "text_key": null,
    "text_url": null
}
```

| Field | Description |
| --- | --- |
| `url` | The input URL. |
| `status` | `"ok"` or `"error"`. |
| `error` | What went wrong, or `null`. |
| `page_count` | Number of pages in the PDF. |
| `pages_extracted` | Number of pages whose text was extracted (after `pageRange` and `maxPages`). |
| `char_count` | Number of characters in the returned text or Markdown. |
| `is_probably_scanned` | `true` when at least 80% of the extracted pages have no text layer. |
| `pages_without_text` | Number of extracted pages that are pictures or outlined shapes with almost no text. |
| `truncated` | `true` when not all selected pages were extracted (`maxPages` or the extraction time limit). |
| `size_bytes` | Size of the downloaded file. |
| `metadata` | Title, author, subject, keywords, creator, producer, creation date, modification date. Only values present in the file are included; dates are ISO 8601. `null` when `includeMetadata` is off. |
| `note` | Remarks in plain English: scanned PDF, truncation, pages that could not be read, text moved to the key-value store. |
| `output_format` | `"text"` or `"markdown"`. |
| `text` or `markdown` | The extracted content; the field is named after the output format. Pages are separated by a blank line. |
| `pages` | Only with `perPage: true`: `[{ "page": 1, "text": "..." }]` (the key is `markdown` in Markdown mode). |
| `text_key`, `text_url` | Set when the text is too large for a dataset item (see Limits). |
| `pages_key`, `pages_url` | Only with `perPage: true`: set when the pages list is too large for a dataset item. |

Items are saved as soon as each PDF is finished, so their order can differ from the order of your URLs. Use `url` to match results to inputs.

### Markdown output

In Markdown mode the Actor looks at font sizes and line spacing:

- a short line in a clearly larger font than the body text becomes a heading (`#`, `##` or `###`, by how much larger it is),
- lines that belong to one paragraph are joined, and paragraphs are separated by a blank line,
- lines that start with a bullet character become `- ` list items.

This is a best-effort guess, meant for reports, papers and manuals with ordinary headings. It does not reconstruct tables, columns of numbers, bold or italic text, footnotes or links, and it can mistake large decorative text for a heading. If you need the exact line layout of the page, use the `text` format.

### Scanned PDFs

A scanned PDF is a set of pictures of pages. There is no text in it to extract, and this Actor does not run OCR. Such a PDF gives `status: "ok"`, `is_probably_scanned: true`, an empty or nearly empty `text`, and a `note` that says so. Use the flag to route those files to an OCR tool.

## Pricing

This Actor uses pay-per-event pricing. You are charged one `result` event for each PDF that is processed successfully (`status: "ok"`). PDFs that fail are not charged a `result` event. The price per result is shown on the Actor's page in Apify Store.

Two things to know:

- A scanned PDF is processed successfully (it is downloaded, read and flagged), so it counts as a result even though its text is empty.
- If you set a maximum cost for a run, the Actor stops cleanly when that amount is reached and reports how many URLs were left unprocessed.

## Limits

- **No OCR.** Text in images is not read.
- **No passwords.** PDFs that need a password to open give an error item. PDFs that only restrict printing or copying, and open without a password, are extracted normally.
- **File size:** 50 MB by default, up to 500 MB with `maxFileSizeMb`. Downloaded files are kept on the run's disk until they are read, so raise the run's memory (which also raises disk space) or lower `maxConcurrency` when you allow very large files.
- **Pages:** 500 per PDF by default, up to 10,000 with `maxPages`.
- **Extraction time:** reading one PDF is stopped after 5 minutes. The pages read until then are returned with `truncated: true`. More memory for the run also means more CPU and faster extraction.
- **Very long text:** when the text of one PDF is larger than about 5 MB, it is saved as a file in the run's default key-value store instead of the dataset item. The item then has `text: null`, the record key in `text_key` and its URL in `text_url`.
- **Downloads:** only `http` and `https` URLs, up to 10 redirects, no cookies, logins or proxies. Temporary server errors (HTTP 408, 425, 429, 500, 502, 503, 504) and network errors are retried up to two more times with a growing delay; a timed-out download is retried once.
- **Reading order** is the order in which the PDF stores its text. This is usually the natural order, but multi-column or heavily designed pages can come out in a different order.
- **Memory:** the default of 512 MB is enough for typical documents.

## FAQ

**The URL opens a PDF in my browser, but I get "Not a PDF". Why?**
The server sent something else to the Actor, usually an HTML page: a login page, a cookie or consent page, a viewer page that loads the PDF with JavaScript, or a block page. The Actor needs a direct link that returns the PDF file itself without logging in.

**Can it read password-protected PDFs?**
No. They return an error item and are not charged a `result` event.

**Does it extract tables?**
It extracts the text inside tables, in reading order, but not the table structure.

**Does it extract images, links or form fields?**
No, only text and document metadata.

**Why is `is_probably_scanned` true for my PDF?**
At least 80% of the extracted pages are pictures (or shapes) with almost no text. If only some pages are scans, the flag stays `false`, and `pages_without_text` and `note` tell you how many pages had no text.

**Why is the text of two columns mixed, or in an odd order?**
The Actor returns text in the order stored in the PDF and does not analyse the page layout. See Limits.

**Are the results in the same order as my URLs?**
Not necessarily. PDFs are processed in parallel and saved as they finish.

**What happens with duplicate URLs?**
Each entry in `urls` is processed and gives its own item.

**Can I use it from the API or from an AI agent?**
Yes. It is a regular Apify Actor: run it through the Apify API, the client libraries, integrations or the Apify MCP server. The dataset schema describes every output field.

**Which library does the extraction?**
[PDFium](https://pdfium.googlesource.com/pdfium/), the PDF engine of the Chromium project, through the `pypdfium2` Python package.

## Related tools

Like PDF Text Extractor? These tools from the same publisher work the same way: you supply the URLs and pay per successful result, and items that could not be processed are not charged.

- [Broken Link & URL Status Checker](https://apify.com/keldandco/broken-link-url-status-checker) checks the HTTP status of a list of URLs, or finds the broken links on pages you supply.
- [Bulk File Downloader](https://apify.com/keldandco/bulk-file-downloader) downloads a list of file URLs into storage, with checksums and an optional ZIP.
- [Image Text Extractor (OCR)](https://apify.com/keldandco/image-text-ocr) reads the text in images and screenshots in six languages.
- [Image Converter & Resizer](https://apify.com/keldandco/image-converter-resizer) converts images to WebP, AVIF, JPEG or PNG and resizes them.
