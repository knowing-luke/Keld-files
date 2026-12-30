# Image Converter & Resizer

Convert a list of image URLs to **WebP, JPEG, PNG or AVIF** and optionally resize them. Each converted image is saved to the run's key-value store, and the dataset gets one row per URL with the download link, sizes before and after, and the percentage saved.

**Common uses:** convert PNG or JPEG to WebP or AVIF in bulk, resize a batch of images to fixed dimensions, shrink image file sizes for a website with the quality setting, and strip EXIF metadata before publishing.

The Actor fetches only the URLs you give it. It does not crawl pages, does not use proxies and does not log in anywhere.

## What it does

- Downloads each image (streamed, with a size limit and a timeout, retrying temporary failures).
- Reads JPEG, PNG, WebP, GIF, BMP, TIFF and AVIF. The format is detected from the file content, not from the URL or the `Content-Type` header.
- Converts to WebP (default), JPEG, PNG or AVIF with a quality setting.
- Resizes in one of three ways: **fit** inside a box, **exact** size, or **cover** (crop to fill).
- Applies the EXIF orientation to the pixels, so photos taken with a rotated phone or camera come out upright.
- Strips EXIF, XMP and comments by default (camera model, GPS position and so on). You can keep them.
- Keeps the ICC colour profile by default. CMYK images are converted to RGB for WebP, PNG and AVIF.
- Fills transparent areas with a background colour when the output is JPEG.
- Refuses images with too many pixels after reading only the file header, so a "decompression bomb" cannot exhaust memory.
- Reports every URL: one dataset item per input URL with `status` `ok` or `error` and a readable error message.

## Who it is for

- Developers and site owners who want smaller images (WebP or AVIF) without setting up an image pipeline.
- Shop and catalogue owners who need product photos in one format and size.
- Anyone who has a list of image links and needs thumbnails or web-sized copies, from the Apify Console, the API, a schedule or an integration.

## Input

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `imageUrls` | array of strings | required | Direct `http://` or `https://` links to images. |
| `outputFormat` | `webp`, `jpeg`, `png`, `avif` | `webp` | Format of the converted images. |
| `quality` | integer 1-100 | `82` | Quality for JPEG, WebP and AVIF. Ignored for PNG (lossless). |
| `resizeMode` | `none`, `fit`, `exact`, `cover` | `none` | See "Resize modes" below. |
| `width` | integer | none | Target width in pixels. |
| `height` | integer | none | Target height in pixels. |
| `neverUpscale` | boolean | `true` | Never enlarge an image. |
| `stripMetadata` | boolean | `true` | Remove EXIF, XMP and comments. The EXIF orientation is always applied first. |
| `keepIccProfile` | boolean | `true` | Keep the embedded colour profile. |
| `backgroundColor` | string | `#FFFFFF` | Fill colour for transparent areas when the output is JPEG. Hex value or CSS colour name. |
| `maxInputSizeMb` | integer | `25` | Larger downloads are stopped and reported as an error. |
| `maxMegapixels` | integer | `60` | Images with more pixels (width x height, in millions) are refused. |
| `timeoutSecs` | integer | `30` | Time limit for one download attempt. |
| `maxConcurrency` | integer | `8` | Number of parallel downloads. |
| `maxRetries` | integer | `2` | Retries after timeouts, network errors and HTTP 408, 425, 429, 500, 502, 503, 504. |
| `outputKeyPattern` | string | `{index}-{name}.{ext}` | Name of each output in the key-value store. |

### Resize modes

Sizes refer to the upright image, after the EXIF orientation is applied.

- **none** - keep the size.
- **fit** - scale the image to fit inside `width` x `height`, keeping the aspect ratio. Give `width`, `height` or both. A 2000x1000 image with a 800x800 box becomes 800x400.
- **exact** - stretch or squeeze to exactly `width` x `height`. The aspect ratio may change.
- **cover** - scale the image so it fills `width` x `height` completely and crop the overflow evenly around the centre. A 2000x1000 image with 400x400 becomes 400x400, showing the middle of the picture.

With `neverUpscale` on (the default): in **fit**, a smaller image keeps its size; in **exact**, each side is capped at the source size; in **cover**, the image is only cropped to the requested aspect ratio, so the output is smaller than requested (a 40x30 image with 400x400 becomes 30x30).

### Output names

`outputKeyPattern` accepts these placeholders:

| Placeholder | Meaning | Example |
| --- | --- | --- |
| `{index}` | Position in the input list, four digits | `0007` |
| `{name}` | File name from the URL, without extension | `beach` |
| `{ext}` | Extension of the output | `webp`, `jpg`, `png`, `avif` |
| `{format}` | Output format | `jpeg` |
| `{hash}` | 10 characters derived from the URL | `3f2a9c01be` |
| `{width}`, `{height}` | Size of the output in pixels | `1200`, `900` |

Characters that key-value store keys do not allow are replaced with `-`. If two images would get the same name, the later one gets a numeric suffix.

### Example input

```json
{
    "imageUrls": [
        "https://example.com/photos/beach.jpg",
        "https://example.com/photos/logo.png"
    ],
    "outputFormat": "webp",
    "quality": 82,
    "resizeMode": "fit",
    "width": 1200,
    "height": 1200
}
```

## Output

The converted files are in the run's default **key-value store**, with the right content type. The **dataset** has one item per input URL:

```json
{
    "url": "https://example.com/photos/beach.jpg",
    "status": "ok",
    "error": null,
    "key": "0001-beach.webp",
    "output_url": "https://api.apify.com/v2/key-value-stores/STORE_ID/records/0001-beach.webp",
    "input_format": "jpeg",
    "output_format": "webp",
    "input_bytes": 2483172,
    "output_bytes": 187540,
    "saved_percent": 92.45,
    "input_width": 4032,
    "input_height": 3024,
    "output_width": 1200,
    "output_height": 900,
    "animated_input": false
}
```

A failed item looks like this:

```json
{
    "url": "https://example.com/photos/missing.jpg",
    "status": "error",
    "error": "HTTP 404",
    "key": null,
    "output_url": null,
    "input_format": null,
    "output_format": null,
    "input_bytes": null,
    "output_bytes": null,
    "saved_percent": null,
    "input_width": null,
    "input_height": null,
    "output_width": null,
    "output_height": null,
    "animated_input": null
}
```

Notes on the fields:

- `input_width` and `input_height` are the dimensions stored in the file, before the EXIF orientation is applied. For a rotated phone photo they are swapped compared to the output.
- `saved_percent` is `(1 - output_bytes / input_bytes) x 100`. It is negative when the output is larger than the input, which can happen, for example, when a small JPEG is converted to PNG.
- `output_url` is the URL of the key-value store record. The files stay available for as long as the run's storage is kept (this depends on your Apify plan and on whether you name the store).
- Items appear in the order the images finish, not in input order. Use `url` or the `{index}` in `key` to match them.

## Pricing

The Actor uses pay-per-event pricing. You pay for one `result` event for each image that was converted and stored successfully. Images that fail (broken link, not an image, too large, and so on) are still listed in the dataset but are not charged a `result` event. See the Pricing tab of the Actor for the current price.

If you set a maximum cost for a run, the Actor stops cleanly when the limit is reached; images that were not delivered are not charged.

## Limits

- **Animated GIF, WebP, PNG and AVIF:** only the first frame is converted. The item says so with `animated_input: true`.
- **Not supported as input:** SVG, HEIC/HEIF, PDF, ICO, PSD, RAW camera formats and JPEG 2000.
- **Multi-page TIFF:** only the first page is converted.
- **PNG output is 8 bits per channel.** 16-bit greyscale images are scaled down to 8 bits.
- **CMYK:** converted to RGB for WebP, PNG and AVIF. If the file has an embedded ICC profile the conversion is colour-managed and the output gets an sRGB profile; without a profile a simple formula is used and colours are approximate. JPEG output stays CMYK.
- **Dropping the colour profile** (`keepIccProfile: false`) does not convert the colours to sRGB. Images in a wide-gamut colour space such as Display P3 can then look less saturated. Leave the option on unless you know your images are sRGB.
- **Kept metadata** (`stripMetadata: false`): EXIF is written to all four formats; XMP to JPEG, WebP and AVIF but not to PNG. The orientation tag is reset because the pixels are already upright.
- **WebP** images can be at most 16383 pixels on a side.
- **Memory:** converting needs memory in proportion to the pixel count. As a rule of thumb, with 512 MB you can convert images up to about 20 megapixels to WebP (30 to JPEG or PNG) and about 9 megapixels to AVIF; with 1 GB about 45 and 21 megapixels; the default limit of 60 megapixels needs 2 GB (4 GB for AVIF). When you resize large JPEGs to a much smaller size, far less memory is needed. An image that does not fit is reported as an error with the amount of memory it would need; the rest of the run continues.
- **Speed:** AVIF encoding is several times slower than WebP or JPEG. Very large images (above 20 megapixels) take disproportionately longer to encode as WebP.
- Images are fetched with a plain HTTP client that identifies itself as `ImageConverterResizer`. Servers that block automated clients, require cookies or a login, or only serve images to a browser will return an error.
- The Actor does not check where a URL points. Give it only URLs you are allowed to fetch.

## FAQ

**Can I upload files instead of giving URLs?**
The input is a list of URLs. You can upload files to an Apify key-value store and pass the URLs of those records, as long as they can be read without logging in.

**Why did my image get bigger?**
Lossless PNG output of a photo is much larger than a JPEG. Converting an already well-compressed image at a high quality setting can also add bytes. Look at `saved_percent` and lower `quality` or choose WebP or AVIF.

**What quality should I use?**
The default of 82 is a common choice for photos on the web. Go lower (60-75) for thumbnails, higher (90+) when the images will be edited again.

**Why is an item marked `error`?**
The `error` field says why: an HTTP status (`HTTP 404`), a timeout, a file that is too large or has too many pixels, a file that is not a supported image, or a corrupt image. Fix the URL or raise the matching limit and run those URLs again.

**Is the location data in my photos removed?**
Yes, with the default `stripMetadata: true` all EXIF data (including GPS), XMP and comments are left out of the output.

**Does it keep transparency?**
Yes for WebP, PNG and AVIF. JPEG has no transparency, so transparent areas are filled with `backgroundColor`.

**In what order are images processed?**
In parallel, up to `maxConcurrency` downloads at a time. Results are written as they finish.

**How do I download all converted images at once?**
Open the run's key-value store in Apify Console, or use the Apify API to list the keys of the store and download the records. Each dataset item has the direct link in `output_url`.

## Related tools

Like Image Converter & Resizer? These tools from the same publisher work the same way: you supply the URLs and pay per successful result, and items that could not be processed are not charged.

- [Broken Link & URL Status Checker](https://apify.com/keldandco/broken-link-url-status-checker) checks the HTTP status of a list of URLs, or finds the broken links on pages you supply.
- [Bulk File Downloader](https://apify.com/keldandco/bulk-file-downloader) downloads a list of file URLs into storage, with checksums and an optional ZIP.
- [PDF Text Extractor](https://apify.com/keldandco/pdf-text-extractor) returns the text of PDFs as plain text or Markdown, per document or per page.
- [Image Text Extractor (OCR)](https://apify.com/keldandco/image-text-ocr) reads the text in images and screenshots in six languages.
