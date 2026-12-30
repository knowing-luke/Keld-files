# Bulk File Downloader

Give it a list of file URLs. It downloads each file, saves it to the run's key-value store, and writes one row per URL to the dataset with the file name, size, SHA-256 checksum and a direct link to the stored file. Optionally it also builds one ZIP with all the files.

**Common uses:** bulk download files from a list of URLs, save a list of links as real files, download many PDFs, images, CSVs or archives in one run, and turn a list of file links into a single ZIP.

It does one thing: fetch the URLs you supply. It does not crawl pages, follow links, log in, or use proxies.

## What it does

- Downloads every URL in your list, several at a time.
- Streams each file to disk and then to storage, so large files do not need large memory.
- Follows redirects and reports the final URL.
- Detects the file name from the `Content-Disposition` header, or from the URL path.
- Gives every stored file a safe, unique key, even when several URLs have the same file name.
- Computes the SHA-256 checksum and byte size of every file.
- Rejects files over your size limit without downloading the whole file.
- Retries temporary errors (timeouts, network errors, HTTP 408/425/429/500/502/503/504) with growing waits.
- Writes one dataset row per URL, for failures too, with a clear error message.
- Optionally stores one ZIP archive of all successfully downloaded files.

## Who it is for

- People who have a list of PDFs, images, exports or other documents and want them in one place.
- Automation builders who need files in Apify storage so another Actor, Make, Zapier, n8n or their own code can pick them up.
- Anyone who needs checksums and sizes to verify or de-duplicate a batch of files.

## Input

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `urls` | array | required | The files to download. In Apify Console you can paste a list, upload a text file, or link to a text file with one URL per line. Over the API, pass objects such as `{"url": "https://example.com/file.pdf"}`. Only `http://` and `https://` URLs are accepted. |
| `createZip` | boolean | `false` | Also build one ZIP of all successfully downloaded files, stored under the key `ALL_FILES.zip`. |
| `fileNamePattern` | string | `{filename}` | How stored files are named. Placeholders: `{filename}`, `{name}` (without extension), `{ext}` (with the dot), `{index}` (position in the list: `0001`, `0002`, ...), `{host}`, `{hash}` (first 12 characters of the SHA-256). |
| `maxConcurrency` | integer | `10` | How many files are downloaded at the same time (1-50). |
| `timeoutSecs` | integer | `60` | Maximum time for one download attempt of one file, from connecting to the last byte (1-3600 seconds). Raise it for large files or slow servers. |
| `maxFileSizeMb` | integer | `100` | Files larger than this are rejected (1-2000 MB). |
| `maxRetries` | integer | `2` | How many times a download is tried again after a temporary error (0-10). |

Example input:

```json
{
    "urls": [
        { "url": "https://www.w3.org/WAI/ER/tests/xhtml/testfiles/resources/pdf/dummy.pdf" },
        { "url": "https://www.rfc-editor.org/rfc/rfc9110.txt" }
    ],
    "createZip": true,
    "fileNamePattern": "{index}-{filename}"
}
```

## Output

### Dataset: one item per URL

A successful download:

```json
{
    "url": "https://example.com/download?id=7",
    "final_url": "https://cdn.example.com/files/report-2024.pdf",
    "status": "ok",
    "http_status": 200,
    "content_type": "application/pdf",
    "size_bytes": 482113,
    "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
    "key": "report-2024.pdf",
    "record_url": "https://api.apify.com/v2/key-value-stores/<store-id>/records/report-2024.pdf",
    "filename": "report-2024.pdf",
    "error": null
}
```

A failed download:

```json
{
    "url": "https://example.com/missing.pdf",
    "final_url": "https://example.com/missing.pdf",
    "status": "error",
    "http_status": 404,
    "content_type": null,
    "size_bytes": null,
    "sha256": null,
    "key": null,
    "record_url": null,
    "filename": null,
    "error": "HTTP 404 Not Found"
}
```

The values above are illustrations of the format. `record_url` may also carry a `signature` parameter, depending on your storage access settings.

Items are written as downloads finish, so their order can differ from the order of your list. Use `url` to match them.

### Key-value store: the files

Each file is stored in the run's default key-value store under the key shown in `key`. Keys only use the characters Apify allows (`a-z A-Z 0-9 ! - _ . ' ( )`), so spaces and other characters become `_`, and accented letters lose their accents. The original name stays in `filename`.

### OUTPUT record: the run summary

```json
{
    "total": 25,
    "ok": 15,
    "failed": 10,
    "not_processed": 0,
    "total_bytes": 2098540,
    "charge_limit_reached": false,
    "zip_key": "ALL_FILES.zip",
    "zip_url": "https://api.apify.com/v2/key-value-stores/<store-id>/records/ALL_FILES.zip",
    "zip_size_bytes": 2099911,
    "zip_file_count": 15,
    "zip_error": null
}
```

`zip_key` and `zip_url` are filled only when you turn on `createZip` and at least one file was downloaded. File names inside the ZIP are the same as the keys.

## Pricing

This Actor uses pay-per-event pricing. It charges one `result` event for each file that is successfully downloaded and stored. URLs that fail (not found, timed out, too large, invalid) are written to the dataset but do not trigger a `result` event. The ZIP is not charged separately.

See the Pricing tab of the Actor for the current price per result and any other fees that apply to a run.

If you set a maximum cost for a run, the Actor stops starting new downloads once the limit is reached. The remaining URLs are reported with the error "Not processed: the maximum charge limit set for this run was reached."

## Limits

- **Direct, public links only.** No login, cookies, custom headers, form posts or JavaScript rendering. If a URL returns a web page, that page is what gets saved.
- **No proxies.** Requests come from Apify's servers. Sites that block data-center traffic will fail.
- **http and https only.** Other schemes (`ftp://`, `file://`, ...) and URLs with an embedded user name or password are rejected.
- **Size limit.** 100 MB per file by default, up to 2000 MB if you raise it. Bigger limits need a longer `timeoutSecs`.
- **The timeout covers the whole file.** A 60 second timeout means the whole download attempt must finish in 60 seconds.
- **Disk space depends on memory.** Files pass through the run's disk, and a run's disk is twice its memory. With the default 512 MB that is about 1 GB. For large files or a large ZIP, give the run more memory. If the disk fills up, the affected files or the ZIP are reported as failed, and the rest of the run continues.
- **ZIP size.** The whole ZIP must fit on the run's disk next to the files currently being downloaded.
- **Up to 100,000 URLs per run**, and up to 10 redirects per URL.
- **Duplicates are downloaded twice.** The same URL listed twice gives two files and two dataset items.
- **Request-list objects.** Only `url` and `requestsFromUrl` are used. Other properties such as `method` or `headers` are ignored.
- **Storage time.** Files stay in the run's key-value store for as long as your Apify plan keeps run storage.

## FAQ

**Am I charged for failed downloads?**
No `result` event is charged for a URL that fails.

**How do I get the files?**
Use the `record_url` of each dataset item, open the run's key-value store in Apify Console, read the records with the Apify API, or turn on `createZip` and download `ALL_FILES.zip`.

**Who can open a `record_url`?**
Anyone who has the link. Share it only with people who should see the file.

**Two of my URLs have the same file name. What happens?**
Both are kept. The second gets a number: `report.pdf`, `report-2.pdf`. To control names yourself, use `fileNamePattern`, for example `{index}-{filename}`.

**Why did a large file time out?**
The timeout applies to the whole download. Raise `timeoutSecs`, and lower `maxConcurrency` if many large files come from the same server.

**Why was a file rejected as too large?**
It is over `maxFileSizeMb`. Raise the limit and run those URLs again.

**Can it download from a site that needs a login or an API key?**
No. It only fetches links that work without credentials. Time-limited signed links work as long as they are still valid at the moment the file is downloaded.

**Does it check that the content is what I expect?**
No. It stores what the server sends and reports the content type, size and SHA-256 so you can check.

**What happens if the run is restarted by the platform?**
Finished URLs are remembered. A restarted run continues with the remaining URLs and does not download or charge the finished ones again.

**Is there a file type restriction?**
No. Any content type is stored as it is.

## Related tools

Like Bulk File Downloader? These tools from the same publisher work the same way: you supply the URLs and pay per successful result, and items that could not be processed are not charged.

- [Broken Link & URL Status Checker](https://apify.com/keldandco/broken-link-url-status-checker) checks the HTTP status of a list of URLs, or finds the broken links on pages you supply.
- [PDF Text Extractor](https://apify.com/keldandco/pdf-text-extractor) returns the text of PDFs as plain text or Markdown, per document or per page.
- [Image Text Extractor (OCR)](https://apify.com/keldandco/image-text-ocr) reads the text in images and screenshots in six languages.
- [Image Converter & Resizer](https://apify.com/keldandco/image-converter-resizer) converts images to WebP, AVIF, JPEG or PNG and resizes them.
