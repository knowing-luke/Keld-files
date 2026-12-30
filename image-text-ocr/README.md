# Image Text Extractor (OCR)

Give this Actor a list of image URLs and it returns the text found in each image, with a confidence score and, if you want, the position of every word. It reads PNG, JPEG, WebP, TIFF, BMP and GIF files using the open-source [Tesseract](https://github.com/tesseract-ocr/tesseract) OCR engine.

**Common uses:** image to text conversion, OCR for screenshots, photos of documents, receipts and scanned pages, and bulk text extraction from image URLs in English, Spanish, French, German, Italian or Portuguese.

It only fetches the URLs you give it. It does not crawl, follow links on pages, log in anywhere or use proxies.

## Who it is for

- People who have screenshots, scanned pages, receipts, labels or photographed documents online and need the text in a spreadsheet, database or script.
- Developers who want OCR as one API call or one step in an Apify workflow, without installing and maintaining Tesseract themselves.
- Anyone who needs word positions (bounding boxes), for example to highlight or redact text or to find where a value sits on a form.

It works best on clear, printed text: screenshots, scans and well-lit photos of documents. See [Limits](#limits) for what it does not do well.

## Input

| Field | Type | Default | What it does |
| --- | --- | --- | --- |
| `imageUrls` | list of strings | required | Direct `http://` or `https://` links to the images. One result per URL. |
| `languages` | list of strings | `["eng"]` | Languages in the images, as Tesseract codes. Available: `eng` (English), `spa` (Spanish), `fra` (French), `deu` (German), `ita` (Italian), `por` (Portuguese). Pick only the ones you need; extra languages make OCR slower and can reduce accuracy. |
| `outputDetail` | `"text"` or `"words"` | `"text"` | `"text"` returns the text and the average confidence. `"words"` also returns every word with its own confidence and box. |
| `autoRotate` | boolean | `false` | Detects pages that lie sideways or upside down (90, 180 or 270 degrees) and turns them upright before reading. Needs a few lines of text to work. It does not straighten slightly tilted pages. |
| `grayscale` | boolean | `true` | Converts images to grayscale before reading. Uses less memory and is usually just as accurate. |
| `upscaleSmallImages` | boolean | `true` | Enlarges images whose longer side is under 1200 px (by up to 3x) before reading, which helps with small text. |
| `maxImageSizeMb` | integer | `20` | Largest file that will be downloaded. Bigger files are reported as failed. |
| `maxMegapixels` | integer | `40` | Largest image (width x height) that will be decoded. Bigger images are refused straight from the file header, which protects the run from files built to exhaust memory. |
| `timeoutSecs` | integer | `30` | Time limit for each download attempt, and separately for the OCR of each image. |
| `maxConcurrency` | integer | `4` | How many images are downloaded and processed at the same time. The OCR step itself runs on as many images at once as the run has CPU cores. |

Example input:

```json
{
    "imageUrls": [
        "https://raw.githubusercontent.com/tesseract-ocr/test/main/testing/phototest.tif"
    ],
    "languages": ["eng"],
    "outputDetail": "words"
}
```

## Output

One dataset item per input URL, whether it worked or not. Items are written as each image finishes, so their order can differ from the input order; match them by `url`.

| Field | Meaning |
| --- | --- |
| `url` | The URL exactly as you gave it. |
| `status` | `"ok"` or `"error"`. An image with no text in it is `"ok"` with empty `text`. |
| `error` | Why the image failed, or `null`. |
| `text` | The recognised text, with line breaks. `null` on error. |
| `mean_confidence` | Average word confidence reported by Tesseract, 0 to 100. `null` when no words were found. |
| `word_count` | Number of words recognised. |
| `language` | The language codes used, joined with `+` (for example `eng+spa`). |
| `width`, `height` | Size of the image in pixels (after applying the photo's EXIF orientation). |
| `rotation` | Degrees the image was turned clockwise before reading. Always `0` unless `autoRotate` is on. |
| `words` | Only with `outputDetail: "words"`. A list of `{text, confidence, left, top, width, height}`. Boxes are in pixels of the original image, even if the image was upscaled or rotated for reading. |
| `processing_ms` | Time spent on this image (download, decoding, OCR). |

Example item (actual output for the image in the example input, with `words` shortened to the first two entries):

```json
{
    "url": "https://raw.githubusercontent.com/tesseract-ocr/test/main/testing/phototest.tif",
    "status": "ok",
    "error": null,
    "text": "This is a lot of 12 point text to test the\nocr code and see if it works on all types\nof file format.\n\nThe quick brown dog jumped over the\nlazy fox. The quick brown dog jumped\nover the lazy fox. The quick brown dog\njumped over the lazy fox. The quick\nbrown dog jumped over the lazy fox.",
    "mean_confidence": 96.15,
    "word_count": 60,
    "language": "eng",
    "width": 640,
    "height": 480,
    "rotation": 0,
    "words": [
        { "text": "This", "confidence": 95.92, "left": 36, "top": 92, "width": 60, "height": 24 },
        { "text": "is", "confidence": 94.91, "left": 109, "top": 92, "width": 20, "height": 24 }
    ],
    "processing_ms": 314
}
```

Example of a failed item:

```json
{
    "url": "https://example.com/missing.png",
    "status": "error",
    "error": "HTTP 404 Not Found",
    "text": null,
    "mean_confidence": null,
    "word_count": null,
    "language": "eng",
    "width": null,
    "height": null,
    "rotation": null,
    "processing_ms": 6
}
```

## Pricing

This Actor uses pay-per-event pricing. You are charged one `result` event for each image that is processed successfully (`status: "ok"`), including images that turn out to contain no text. Images that fail (broken link, not an image, too large, timeout) are not charged a `result` event. The current price per result, and any other charge that applies (such as Apify's standard Actor start event), is shown on the Actor's page in Apify Store.

If you set a maximum charge for a run, the Actor stops cleanly when that limit is reached and logs how many images were left unprocessed.

## How images are handled

- Downloads are streamed to disk with a size limit; a file is never loaded into memory unchecked.
- Redirects are followed (up to 5). Temporary errors (timeouts, connection errors, HTTP 408, 425, 429, 500, 502, 503, 504) are retried twice with a short pause. Other errors, such as 404, are not retried.
- The file type is detected from the file's content, not from its extension or the server's content type.
- For animated GIF or WebP and multi-page TIFF files, only the first frame or page is read.
- Transparent backgrounds are treated as white.
- Photos are turned according to their EXIF orientation tag before reading.

## Limits

- **Printed text only.** Tesseract is built for printed and typed text. Handwriting, stylised fonts, text over busy photo backgrounds and CAPTCHAs give poor or no results.
- **Quality in, quality out.** Blurry, dark, low-contrast or heavily compressed images produce errors. A low `mean_confidence` is a warning sign that the text should be checked by a person.
- **Six languages.** English, Spanish, French, German, Italian and Portuguese. Other languages and scripts are not installed.
- **No layout understanding.** You get text in reading order and word boxes. Tables are not rebuilt as rows and columns, and form fields are not labelled.
- **Tilted pages.** `autoRotate` fixes quarter turns only. Pages tilted by a few degrees are read as they are.
- **Images only.** PDF files are not supported. No images wider or taller than 32,767 px.
- **Size limits.** 20 MB and 40 megapixels per image by default; both can be raised in the input. Very large images take longer and may need a longer `timeoutSecs` or more memory.
- **Public URLs.** The image must be reachable with a plain GET request. Pages that need a login, cookies or a browser are not supported.

## Technical details

- OCR engine: Tesseract 5 (the `tesseract` command-line program, LSTM engine, automatic page segmentation), installed from Debian packages on the official Apify Python image. The Debian release used by that image ships Tesseract 5.5.0; the exact version is printed at the start of every run log.
- Language data: Debian's `tesseract-ocr-*` packages (the "fast" models, version 4.1.0) for `eng`, `spa`, `fra`, `deu`, `ita`, `por`, plus `osd` for orientation detection.
- Memory: the default is 1024 MB. More memory also gives the run more CPU, which makes OCR faster; consider 2048 MB or more for very large images (tens of megapixels).

## FAQ

**Is an image with no text an error?**
No. It is returned with `status: "ok"`, empty `text` and `word_count: 0`, and it counts as a result.

**Why is the text wrong or empty for my image?**
The usual causes are small or blurry text, the wrong language selected, a sideways image (turn on `autoRotate`), or content Tesseract does not handle well such as handwriting. Try a higher-resolution original if you have one.

**Can I use several languages at once?**
Yes, for example `["eng", "deu"]`. Tesseract then considers both for every word. It is slower, so only list languages that really appear.

**What coordinates do the word boxes use?**
Pixels of the image as normally displayed, with `left` and `top` measured from the top-left corner. This stays true when the Actor upscales or rotates the image internally.

**Does it keep my images?**
No. Each image is saved to a temporary folder inside the run, read, and deleted. Only the results are stored, in your run's dataset.

**Can it read PDFs?**
No. Convert the pages to images first.

**What happens to a URL that is not an image?**
You get an item with `status: "error"` and a message such as "Not a supported image", and no `result` charge.

**Does the order of the results match my input?**
Not necessarily. Images are processed in parallel and saved as they finish. Use the `url` field to match results to your input.

## Related tools

Like Image Text Extractor (OCR)? These tools from the same publisher work the same way: you supply the URLs and pay per successful result, and items that could not be processed are not charged.

- [Broken Link & URL Status Checker](https://apify.com/keldandco/broken-link-url-status-checker) checks the HTTP status of a list of URLs, or finds the broken links on pages you supply.
- [Bulk File Downloader](https://apify.com/keldandco/bulk-file-downloader) downloads a list of file URLs into storage, with checksums and an optional ZIP.
- [PDF Text Extractor](https://apify.com/keldandco/pdf-text-extractor) returns the text of PDFs as plain text or Markdown, per document or per page.
- [Image Converter & Resizer](https://apify.com/keldandco/image-converter-resizer) converts images to WebP, AVIF, JPEG or PNG and resizes them.
