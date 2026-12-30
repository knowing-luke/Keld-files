# Bulk URL Status & Broken Link Checker

Check the HTTP status of many URLs in one run, or find the broken links on pages you supply.

**Common uses:** a bulk HTTP status code checker for a list of URLs, a broken link checker or dead link finder for the pages you list, a 404 checker after a site migration, and a redirect checker that shows every hop and the final URL.

For every URL you get the status code, whether it is broken, the full redirect chain, the final URL, the response time, the content type and the content length.

## What it does

The Actor has two modes.

**Check a list of URLs** (default). You paste a list of URLs. Each one is requested once and you get one result per URL.

**Check links on pages.** You paste a list of page URLs. For each page the Actor downloads that one page, collects the links in `<a href>` attributes (and, if you switch it on, the addresses in `<img src>`), turns relative links into absolute ones, removes duplicates and checks every link. It does **not** crawl: links found on the linked pages are never followed. You get one result for the page itself and one for each checked link.

The Actor only requests the URLs you enter and, in the second mode, the links found on those pages. It does not use proxies, does not log in anywhere and does not run JavaScript.

## Who it is for

- Site owners and content editors who want to find dead links on specific pages.
- SEO and migration work: checking that a list of old URLs redirects to the right place, or that a sitemap's URLs all answer 200.
- Anyone with a spreadsheet of URLs who needs the status of each one.

## Input

| Field | Type | Default | What it does |
| --- | --- | --- | --- |
| `urls` | list of strings | required | The URLs to check (list mode) or the pages whose links to check (page mode). Must start with `http://` or `https://`. |
| `mode` | `"list"` or `"pageLinks"` | `"list"` | `list`: check each URL. `pageLinks`: check the links on each page. |
| `includeImages` | boolean | `false` | Page mode: also check `<img src>` addresses. |
| `maxLinksPerPage` | integer | `500` | Page mode: the most unique links checked per page. |
| `dedupeAcrossPages` | boolean | `true` | Page mode: a link that appears on several of your pages is checked for the first page only. |
| `maxPageSizeMb` | integer | `5` | Page mode: the most HTML read from one page. |
| `maxConcurrency` | integer | `20` | URLs checked at the same time. |
| `maxConcurrencyPerHost` | integer | `5` | Requests sent to one website at the same time. |
| `timeoutSecs` | integer | `20` | How long to wait for each response. |
| `retries` | integer | `1` | Extra attempts after a timeout, a connection error or a 429, 502, 503 or 504 answer. |
| `followRedirects` | boolean | `true` | Follow redirects and report each step. |
| `maxRedirects` | integer | `10` | The most redirects followed for one URL. |
| `headFirst` | boolean | `true` | Send HEAD first and repeat as GET when the HEAD answer is an error. |
| `userAgent` | string | (built in) | Custom User-Agent header. |

Example input:

```json
{
    "urls": ["https://example.com/", "https://example.com/old-page"],
    "mode": "list",
    "timeoutSecs": 20
}
```

### How a URL is checked

1. With `headFirst` on, the Actor sends a HEAD request, which asks for headers only.
2. If the HEAD answer is 4xx or 5xx (except 429), the same URL is requested again with GET, because many servers answer HEAD with 405, 403, 501 or even 404 for pages that work. The same happens when a server accepts the connection but does not answer the HEAD request within 10 seconds (or within `timeoutSecs`, if that is shorter). The GET answer is the result. The body is not downloaded.
3. Redirects (301, 302, 303, 307, 308) are followed one by one, up to `maxRedirects`, and each step is recorded.
4. Timeouts, connection errors and 429, 502, 503, 504 answers are tried again, up to `retries` times, with a growing pause in between.

## Output

One dataset item per checked URL. Results are stored as they finish, so they are not in input order.

Example item (a link found on a page, which redirects once and then answers 200):

```json
{
    "url": "http://example.com/old-page",
    "source_page": "https://example.com/",
    "item_type": "link",
    "element": "a",
    "status": "ok",
    "http_status": 200,
    "ok": true,
    "is_broken": false,
    "redirected": true,
    "redirect_chain": [
        { "url": "http://example.com/old-page", "status": 301, "location": "https://example.com/new-page" }
    ],
    "final_url": "https://example.com/new-page",
    "response_time_ms": 184,
    "content_type": "text/html; charset=utf-8",
    "content_length": 5120,
    "method": "HEAD",
    "attempts": 1,
    "links_found": null,
    "links_checked": null,
    "note": null,
    "error": null,
    "checked_at": "2026-12-26T22:51:11+00:00"
}
```

| Field | Meaning |
| --- | --- |
| `url` | The URL that was checked. |
| `source_page` | Page mode: the page on which the link was found. `null` otherwise. |
| `item_type` | `url` (list mode), `page` (a page you entered in page mode) or `link` (a link found on a page). |
| `element` | For links: `a` or `img`. |
| `status` | `ok` when an HTTP status was received, including 404 or 500. `error` when no HTTP answer came back. |
| `http_status` | Status code of the final response, or `null`. |
| `ok` | `true` when the final status is 2xx. |
| `is_broken` | `true` for 4xx, 5xx, a network failure, or more redirects than allowed. |
| `redirected` | `true` when the URL answered with at least one redirect. |
| `redirect_chain` | Every redirect received: requested URL, status, and where it pointed. |
| `final_url` | The last URL requested. |
| `response_time_ms` | Time until the response headers arrived, summed over the redirect steps of the last attempt. |
| `content_type`, `content_length` | From the final response's headers, when the server sent them. |
| `method` | `HEAD` or `GET`, whichever produced the result. |
| `attempts` | 1 plus the retries used. |
| `links_found`, `links_checked`, `note` | Page items only: unique links on the page, how many were queued for checking, and remarks (skipped links, truncated page, not an HTML page). |
| `error` | Why the check failed, starting with a short code: `timeout`, `dns_error`, `connection_refused`, `connection_error`, `ssl_error`, `invalid_response`, `invalid_url`. Also set to `too_many_redirects: ...` when a redirect chain or loop was cut off. |
| `checked_at` | UTC time of the check. |

Two things worth knowing when you filter results:

- A URL that ends on a 3xx status (redirects not followed, or a redirect without a target) has `ok: false` and `is_broken: false`.
- A redirect loop has `status: "ok"` (HTTP answers were received), `is_broken: true` and an `error` that starts with `too_many_redirects`.

## Pricing

This Actor uses pay-per-event pricing with one event, `result`. The current price is shown on the Actor's pricing tab.

- One `result` is charged for each URL for which an HTTP status was obtained. A 404 or a 500 is a completed check and is charged.
- A URL that gives no HTTP answer (DNS failure, timeout, refused connection, TLS error, invalid URL) is stored in the dataset and **not** charged.
- In page mode, the page itself counts as one result and each checked link as one more.
- If you set a maximum charge for the run, the Actor stops when it is reached; URLs not yet checked are skipped.

## Limits

- No JavaScript is run. Links that a page adds with scripts are not seen.
- Only `<a href>` and, optionally, `<img src>` are collected. `srcset`, CSS, scripts, iframes and `<link>` tags are not.
- No cookies, logins or proxies. Pages behind a login are reported as whatever the server answers to an anonymous request. A site that redirects in a loop until a cookie is set is reported as a redirect loop.
- Some sites answer 403 or 429 to automated requests even though the page works in a browser. The Actor reports what it received.
- A page that says "not found" but answers 200 (a "soft 404") is reported as 200.
- `#fragment` parts are ignored: the Actor does not check that an anchor exists inside the target page.
- In page mode at most `maxPageSizeMb` of HTML is read per page, and a page's character set is taken from its HTTP header only.
- Requests use HTTP/1.1.
- If the platform restarts a run part-way (a rare server migration), the run starts again from the beginning and can add duplicate items.
- A run in which no URL at all returns an HTTP status finishes as failed, although the dataset still holds one item per URL with the reason.

## FAQ

**Does it crawl my whole site?**
No. In page mode it reads only the pages you list and checks the links on them. To cover a whole site, enter all its page URLs, for example from your sitemap.

**Does it download the files it checks?**
No. It reads the status line and headers only. For a GET request the connection is closed as soon as the headers arrive. The only bodies it reads are the HTML pages you list in page mode.

**Why is a URL that works in my browser reported as 403 or 429?**
The site treats automated requests differently. Try a lower `maxConcurrencyPerHost`, or set `userAgent`. The Actor does not try to get around blocking.

**Why does a result say `method: "GET"` when HEAD is on?**
The HEAD request returned an error status or got no answer, so the URL was checked again with GET and that answer was used.

**Are `mailto:`, `tel:` and `javascript:` links checked?**
No. They are skipped, together with empty links, links that only contain a `#fragment`, and anything else that is not http or https. The page's `note` says how many were skipped.

**What happens with an invalid URL in my list?**
It gets its own item with `status: "error"` and `error: "invalid_url: ..."`. The other URLs are still checked.

**How do I get only the broken ones?**
Filter the dataset on `is_broken` being true, or export it and filter in a spreadsheet.

## Related tools

Like Broken Link & URL Status Checker? These tools from the same publisher work the same way: you supply the URLs and pay per successful result, and items that could not be processed are not charged.

- [Bulk File Downloader](https://apify.com/keldandco/bulk-file-downloader) downloads a list of file URLs into storage, with checksums and an optional ZIP.
- [PDF Text Extractor](https://apify.com/keldandco/pdf-text-extractor) returns the text of PDFs as plain text or Markdown, per document or per page.
- [Image Text Extractor (OCR)](https://apify.com/keldandco/image-text-ocr) reads the text in images and screenshots in six languages.
- [Image Converter & Resizer](https://apify.com/keldandco/image-converter-resizer) converts images to WebP, AVIF, JPEG or PNG and resizes them.
