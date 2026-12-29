# WebMiner

> Command-line web scraping and search utility for learning and small, authorized data-collection tasks.

## Features

- Scrape a URL and extract page title, metadata (case-insensitive, with `og:description` fallback), paragraphs, headings, resolved/deduplicated HTTP links, and image sources
- Filter extracted content by keyword
- Export content as JSON, CSV, or TXT
- Download images found on a page using streaming, sanitized filenames, and a 10 MiB per-image limit
- Optional Google-search integration through `googlesearch-python`
- Interactive and command-line modes (including `--log` with ANSI escape stripping)
- Retry handling with backoff for transient HTTP errors (`408`, `429`, `5xx`, and network failures)
- Collision-safe timestamped exports and image directories (incrementing numeric suffixes on same-second collisions) and in-memory command history

## Installation

Python 3.8+ is recommended.

```bash
python -m pip install requests beautifulsoup4 colorama tqdm googlesearch-python
```

`requests` is required. `beautifulsoup4`, `colorama`, `tqdm`, and `googlesearch-python` are optional at import time (`beautifulsoup4` is required to scrape HTML pages, and `googlesearch-python` is required for search).

## Usage

Interactive mode:

```bash
python WebMiner.py
```

Scrape and export:

```bash
python WebMiner.py --url https://example.com --format json --headless
```

Filter the console preview by keyword. The export still contains all extracted rows. Paragraphs and headings preserve word spacing across inline formatting and treat line breaks as spaces.

```bash
python WebMiner.py --url https://example.com --format txt --filter python --headless
```

Download page images:

```bash
python WebMiner.py --url https://example.com --download-images --output example --headless
```

Search:

```bash
python WebMiner.py --search "python tutorials"
python WebMiner.py --search "python tutorials" --headless --format json --output results
```

Write plain-text terminal logs (ANSI color codes stripped):

```bash
python WebMiner.py --url https://example.com --headless --log run.log
```

Link resolution preserves repeated path separators, including those in the HTML base URL. Interrupting an image transfer removes the incomplete file and keeps previous downloads.

Search accepts `--format json`, `--format csv` and `--format txt`. An explicit format saves results even for an empty search result set. JSON and CSV use the same layout as page exports. With only `--output`, headless search retains its text format.

### Exit status and redirects

For single commands, exit code `0` indicates success, including a search with no results. Code `1` indicates an invalid URL, an unavailable dependency, a failed request or export, or an image batch that saved no files despite finding image tags. Image batches with some successful downloads report the count and keep those files. An interrupted command can return `130`.

Choose either `--url` or `--search` per run. Supplying both exits with code `2` before any requests or file writes. Headless mode requires `--url` or a nonempty `--search` term. Without a command it exits with code `2` before opening the menu or a log.

WebMiner passes an explicit HTTP charset to the HTML parser. Without one, the parser uses the page metadata and encoding detection. If a content, summary or search export fails while writing or closing, WebMiner removes the incomplete file and preserves previous exports.

Literal spaces in link and image paths are encoded once. Fragment links that resolve to another document are included. Links and image downloads use the first HTML `<base href>` resolved against the final page URL. Missing, malformed or non-HTTP(S) bases fall back to that page URL. Malformed references are skipped individually. The summary records the final page URL, history keeps the requested URL and exported image sources retain their original HTML values.

## Responsible use

Only scrape websites and resources you are permitted to access. Respect applicable terms, robots policies, rate limits, copyright, privacy requirements, and other restrictions.

This is a learning utility, not a guarantee that a particular website permits automated collection.

## Current limitations

- Static HTML is parsed; JavaScript-rendered content is not executed.
- URL checking is format-oriented and does not establish that a target is safe or permitted to access.
- Image downloads enforce HTTP status checks, safe `Content-Type` filtering, filename sanitization, and a 10 MiB per-image cap, but still fetch remote responses directly and should be treated cautiously for untrusted targets.
- Search behavior depends on the optional third-party search package and service availability.
- There is no persistent database or distributed crawling system.
- The image downloader resolves relative paths against the document base, numbers duplicate filenames, and allocates unique timestamped directories on same-second collisions.

## Testing

The tests cover URL validation, retry backoff and 4xx handling, link resolution/deduplication, metadata extraction, full exports, same-second collision-safe export filenames and image directories, image streaming/sanitization/size caps, search signature handling, history consistency, `--log` ANSI stripping and stream restoration, export `OSError` handling, and interactive EOF/Ctrl+C handling using simulated HTTP responses.

```bash
python -m unittest discover -s tests
# or with pytest:
pytest
```

A GitHub Actions workflow also runs the test/syntax checks.

## Development

The scraper currently uses `requests` + BeautifulSoup for HTTP fetching and HTML parsing. Retries are built into the request helper, while interactive features and export formats remain in the main script.

## License

See [LICENSE](LICENSE).
