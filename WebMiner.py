#!/usr/bin/env python3
# WebMiner v1.0 - Enhanced Web Scraper/Searcher

import os
import re
import sys
import time
import json
import csv
import inspect
import itertools
import argparse
import requests
from contextlib import contextmanager, suppress
from email.message import Message
from urllib.parse import urlparse, urljoin, urlsplit, unquote, urldefrag
from datetime import datetime, timezone
from typing import Optional, List, Dict

try:
    from bs4 import BeautifulSoup
except ImportError:
    BeautifulSoup = None

try:
    from colorama import Fore, Style, init as _colorama_init
except ImportError:
    class _PlainColors:
        def __getattr__(self, _name: str) -> str:
            return ""

    Fore = _PlainColors()
    Style = _PlainColors()
    _colorama_init = None

try:
    from tqdm import tqdm
except ImportError:
    # Fallback if tqdm not available
    def tqdm(iterable, *args, **kwargs):
        return iterable

# Lazily loaded on first search so importing WebMiner has no side effects or prints
search = None
GOOGLESEARCH_AVAILABLE: Optional[bool] = None

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}
RETRYABLE_STATUS_CODES = {408, 429}
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB per image
MAX_IMAGE_STEM_LENGTH = 80
SAFE_IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".webp",
    ".bmp", ".svg", ".ico", ".tiff", ".tif", ".avif",
}
WINDOWS_RESERVED_NAMES = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class _AnsiStrippingWriter:
    """File wrapper that strips ANSI escape sequences on write."""

    def __init__(self, stream):
        self._stream = stream

    def write(self, data: str) -> int:
        self._stream.write(ANSI_ESCAPE_RE.sub("", data))
        return len(data)

    def flush(self) -> None:
        self._stream.flush()

    def isatty(self) -> bool:
        return False

    def __getattr__(self, name: str):
        return getattr(self._stream, name)


def _ensure_googlesearch() -> bool:
    """Lazily import googlesearch unless availability was explicitly set."""
    global search, GOOGLESEARCH_AVAILABLE
    if GOOGLESEARCH_AVAILABLE is not None:
        return bool(GOOGLESEARCH_AVAILABLE and callable(search))
    try:
        from googlesearch import search as gs_search
        if callable(gs_search):
            search = gs_search
            GOOGLESEARCH_AVAILABLE = True
            return True
    except ImportError:
        try:
            import googlesearch
            gs_search = getattr(googlesearch, 'search', None)
            if callable(gs_search):
                search = gs_search
                GOOGLESEARCH_AVAILABLE = True
                return True
        except ImportError:
            pass
    GOOGLESEARCH_AVAILABLE = False
    return False


def _safe_input(prompt: str) -> Optional[str]:
    """Read user input, returning None on EOF or Ctrl+C."""
    try:
        return input(prompt)
    except (KeyboardInterrupt, EOFError):
        print()
        return None


def _get_header_ci(headers, name: str) -> Optional[str]:
    """Case-insensitive header lookup compatible with dicts and requests headers."""
    if not headers:
        return None
    val = headers.get(name)
    if val is None:
        val = headers.get(name.lower())
    if val is None and isinstance(headers, dict):
        target = name.lower()
        for key, candidate in headers.items():
            if isinstance(key, str) and key.lower() == target:
                val = candidate
                break
    return val if isinstance(val, str) else None


def _sanitize_image_filename(path: str, idx: int) -> tuple:
    """Return a safe (stem, ext) pair stripped of traversal and unsafe characters."""
    unquoted = unquote(path or "")
    normalized = unquoted.replace("\\", "/").rstrip("/")
    raw_name = normalized.split("/")[-1] if normalized else ""
    stem, ext = os.path.splitext(raw_name)

    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem)
    stem = re.sub(r"_+", "_", stem).strip("._-")
    if not stem:
        stem = f"image_{idx}"
    if stem.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
        stem = f"img_{stem}"
    if len(stem) > MAX_IMAGE_STEM_LENGTH:
        stem = stem[:MAX_IMAGE_STEM_LENGTH].rstrip("._-") or f"image_{idx}"

    ext = ext.lower()
    if ext not in SAFE_IMAGE_EXTENSIONS:
        ext = ".jpg"
    return stem, ext


def _get_meta_content(soup, attr_name: str, target_value: str) -> str:
    """Return stripped content of the first matching meta tag (case-insensitive)."""
    target = target_value.lower()
    for tag in soup.find_all("meta"):
        val = tag.get(attr_name)
        if isinstance(val, str) and val.strip().lower() == target:
            content = tag.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


def _run_google_search(term: str, num_results: int = 20) -> list:
    """Invoke search() across incompatible googlesearch package signatures."""
    try:
        params = inspect.signature(search).parameters
    except (TypeError, ValueError):
        params = {}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if "num_results" in params:
        results = search(term, num_results=num_results)
    elif "num" in params or "stop" in params:
        kwargs = {}
        if "num" in params:
            kwargs["num"] = num_results
        if "stop" in params:
            kwargs["stop"] = num_results
        results = search(term, **kwargs)
    elif has_var_kw:
        results = search(term, num_results=num_results)
    else:
        results = search(term)
    return list(itertools.islice(results, num_results))


@contextmanager
def _open_unique_file(
    base_name: str,
    timestamp: str,
    ext: str,
    *,
    encoding: str = "utf-8",
    newline: Optional[str] = None,
):
    """Reserve a unique export name and remove our file if writing or closing fails."""
    clean_ext = ext.lstrip(".")
    suffix = 0
    while True:
        candidate = (
            f"{base_name}_{timestamp}.{clean_ext}"
            if suffix == 0
            else f"{base_name}_{timestamp}_{suffix}.{clean_ext}"
        )
        try:
            file_obj = open(candidate, "x", encoding=encoding, newline=newline)
            break
        except FileExistsError:
            suffix += 1
    identity = None
    try:
        with file_obj as stream:
            identity = os.fstat(stream.fileno())
            yield candidate, stream
    except BaseException:
        # The path might have been replaced while the file was open.
        with suppress(FileNotFoundError):
            if identity is not None and os.path.samestat(identity, os.lstat(candidate)):
                os.unlink(candidate)
        raise


def _make_unique_dir(base_name: str, timestamp: str) -> str:
    """Atomically create a unique timestamped directory, appending _1, _2, ... on collision."""
    suffix = 0
    while True:
        candidate = (
            f"{base_name}_{timestamp}"
            if suffix == 0
            else f"{base_name}_{timestamp}_{suffix}"
        )
        try:
            os.makedirs(candidate, exist_ok=False)
            return candidate
        except FileExistsError:
            if not os.path.lexists(candidate):
                raise
            suffix += 1

BANNER1 = '''
░██╗░░░░░░░██╗███████╗██████╗░███╗░░░███╗██╗███╗░░██╗███████╗██████╗░
░██║░░██╗░░██║██╔════╝██╔══██╗████╗░████║██║████╗░██║██╔════╝██╔══██╗
░╚██╗████╗██╔╝█████╗░░██████╦╝██╔████╔██║██║██╔██╗██║█████╗░░██████╔╝
░░████╔═████║░██╔══╝░░██╔══██╗██║╚██╔╝██║██║██║╚████║██╔══╝░░██╔══██╗
░░╚██╔╝░╚██╔╝░███████╗██████╦╝██║░╚═╝░██║██║██║░╚███║███████╗██║░░██║
░░░╚═╝░░░╚═╝░░╚══════╝╚═════╝░╚═╝░░░░░╚═╝╚═╝╚═╝░░╚══╝╚══════╝╚═╝░░╚═╝
'''

BANNER2 = '''
        WebMiner v1.0 - Web Scraping & Search Tool
'''

HISTORY = []

def clear_screen():
    """Clear the terminal screen"""
    os.system('cls' if os.name == 'nt' else 'clear')

def banner():
    """Display the WebMiner banner"""
    print(Fore.CYAN + BANNER1 + Style.RESET_ALL)
    print(Fore.MAGENTA + BANNER2 + Style.RESET_ALL)

def is_valid_url(url) -> bool:
    """Validate URL format (strict http/https with valid host and port)."""
    if not isinstance(url, str) or not url:
        return False
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return False
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if "\\" in parsed.netloc:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)

def _join_http_reference(base: str, reference: str) -> str:
    parts = urlsplit(reference)
    if parts.scheme or reference.startswith("//") or not parts.path:
        return urljoin(base, reference)

    # Merge path segments without losing repeated slashes. The root is
    # implicit so extra ".." components cannot remove its leading slash.
    origin = urlsplit(base)
    path = parts.path
    if not path.startswith("/"):
        path = origin.path.rpartition("/")[0] + "/" + path
    segments = []
    for segment in path[1:].split("/"):
        if segment == "..":
            if segments:
                segments.pop()
        elif segment != ".":
            segments.append(segment)
    if path.endswith(("/.", "/..")):
        segments.append("")
    return parts._replace(scheme=origin.scheme, netloc=origin.netloc,
                          path="/" + "/".join(segments)).geturl()


def _resolve_http_url(base: str, reference: str) -> Optional[str]:
    """Skip bad references without losing the rest of a page."""
    if not isinstance(reference, str) or not reference.strip():
        return None
    try:
        resolved = _join_http_reference(base, reference.strip())
        # Browsers escape literal spaces in document references. Keep invalid
        # hosts invalid and leave existing escapes such as %20 untouched.
        if " " in urlparse(resolved).netloc:
            return None
        resolved = resolved.replace(" ", "%20")
    except ValueError:
        return None
    return resolved if is_valid_url(resolved) else None


def retry_request(url, retries=3, delay=2):
    """Make HTTP request with retry logic and backoff for transient errors."""
    last_error: Optional[Exception] = None
    for attempt in range(retries):
        response = None
        try:
            response = requests.get(url, headers=DEFAULT_HEADERS, timeout=10)
            response.raise_for_status()
            return response
        except requests.HTTPError as e:
            err_resp = getattr(e, "response", None)
            status = getattr(err_resp, "status_code", None)
            if status is None and response is not None:
                status = getattr(response, "status_code", None)
            if response is not None and hasattr(response, "close"):
                response.close()
            if (
                isinstance(status, int)
                and not isinstance(status, bool)
                and status not in RETRYABLE_STATUS_CODES
                and not (500 <= status < 600)
            ):
                print(Fore.RED + f"[!] Request failed with HTTP {status}: {e}" + Style.RESET_ALL)
                raise
            last_error = e
            print(Fore.RED + f"[!] Attempt {attempt+1} failed: {str(e)}" + Style.RESET_ALL)
        except (
            requests.exceptions.InvalidURL,
            requests.exceptions.MissingSchema,
            requests.exceptions.InvalidSchema,
        ):
            if response is not None and hasattr(response, "close"):
                response.close()
            raise
        except requests.RequestException as e:
            if response is not None and hasattr(response, "close"):
                response.close()
            last_error = e
            print(Fore.RED + f"[!] Attempt {attempt+1} failed: {str(e)}" + Style.RESET_ALL)
        if attempt < retries - 1:
            wait = delay * (2 ** attempt)
            print(Fore.YELLOW + f"[*] Retrying in {wait} seconds..." + Style.RESET_ALL)
            time.sleep(wait)
    if last_error is not None:
        raise requests.RequestException(f"Max retries exceeded: {last_error}") from last_error
    raise requests.RequestException("Max retries exceeded")

def print_filtered_matches(content, keyword):
    """Filter and display content matching keyword"""
    matches = [line for line in content if keyword.lower() in line.lower()]
    print(Fore.CYAN + f"\n{'='*60}" + Style.RESET_ALL)
    print(Fore.CYAN + f"Filtered Results ({len(matches)} matches for '{keyword}'):" + Style.RESET_ALL)
    print(Fore.CYAN + f"{'='*60}" + Style.RESET_ALL)
    for i, match in enumerate(matches, 1):
        print(f"{i}. {match[:200]}...")

def export_content(content: List[str], export_format: str, output_name: Optional[str]) -> Optional[str]:
    """Export scraped content to file"""
    name = output_name or "mined_content"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename: Optional[str] = None

    try:
        if export_format == 'json':
            filename = f"{name}_{timestamp}.json"
            with _open_unique_file(name, timestamp, "json") as (filename, f):
                json.dump({"data": content, "timestamp": timestamp, "count": len(content)}, f, indent=2)
            print(Fore.BLUE + f"[+] Content saved to {filename}" + Style.RESET_ALL)
        elif export_format == 'csv':
            filename = f"{name}_{timestamp}.csv"
            with _open_unique_file(name, timestamp, "csv", newline='') as (filename, f):
                writer = csv.writer(f)
                writer.writerow(["Index", "Content", "Length"])
                for idx, row in enumerate(content, 1):
                    writer.writerow([idx, row, len(row)])
            print(Fore.BLUE + f"[+] Content saved to {filename}" + Style.RESET_ALL)
        elif export_format == 'txt':
            filename = f"{name}_{timestamp}.txt"
            with _open_unique_file(name, timestamp, "txt") as (filename, f):
                f.write(f"WebMiner Export - {timestamp}\n")
                f.write(f"{'='*60}\n\n")
                f.write("\n\n".join([f"[{i}] {item}" for i, item in enumerate(content, 1)]))
            print(Fore.BLUE + f"[+] Content saved to {filename}" + Style.RESET_ALL)
    except OSError as e:
        failed_path = getattr(e, "filename", None) or filename
        print(Fore.RED + f"[!] Failed to save content to {failed_path}: {e}" + Style.RESET_ALL)
        return None
    return filename

def export_summary(url: str, title: str, description: str, keywords: str, counts: Dict[str, int], output_name: Optional[str]) -> Optional[str]:
    """Export page summary as JSON"""
    summary = {
        "url": url,
        "title": title,
        "meta_description": description,
        "meta_keywords": keywords,
        "element_counts": counts,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "mined_by": "WebMiner v1.0"
    }
    name = output_name or "mined_content"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"{name}_summary_{timestamp}.json"
    try:
        with _open_unique_file(f"{name}_summary", timestamp, "json") as (filename, f):
            json.dump(summary, f, indent=2)
        print(Fore.BLUE + f"[+] Summary saved to {filename}" + Style.RESET_ALL)
        return filename
    except OSError as e:
        failed_path = getattr(e, "filename", None) or filename
        print(Fore.RED + f"[!] Failed to save summary to {failed_path}: {e}" + Style.RESET_ALL)
        return None

def download_images(images, base_url: str, max_bytes: int = MAX_IMAGE_BYTES) -> Optional[str]:
    """Download all images from a webpage using streaming and safe filenames."""
    if not images:
        print(Fore.YELLOW + "[!] No images found to download." + Style.RESET_ALL)
        return None

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    img_dir: Optional[str] = None

    successful = 0
    seen_names = set()
    for idx, img in enumerate(tqdm(images, desc="Downloading images"), 1):
        img_url = _resolve_http_url(base_url, img.get('src'))
        if img_url is None:
            continue
        parsed_img = urlparse(img_url)

        resp = None
        file_obj = None
        created_path = None
        identity = None
        filename = None
        try:
            resp = requests.get(img_url, headers=DEFAULT_HEADERS, timeout=10, stream=True)
            resp.raise_for_status()

            headers = getattr(resp, "headers", None)
            content_type = _get_header_ci(headers, "Content-Type")
            if content_type and content_type.strip():
                media_type = content_type.split(";", 1)[0].strip().lower()
                if not media_type.startswith("image/") and media_type != "application/octet-stream":
                    continue

            content_length_raw = _get_header_ci(headers, "Content-Length")
            if content_length_raw is not None:
                try:
                    content_length = int(content_length_raw)
                except ValueError:
                    content_length = -1
                if content_length > max_bytes:
                    print(Fore.YELLOW + f"[!] Skipped image {img_url}: exceeds max size of {max_bytes} bytes" + Style.RESET_ALL)
                    continue

            stem, ext = _sanitize_image_filename(parsed_img.path, idx)

            total = 0
            for chunk in resp.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"exceeds max size of {max_bytes} bytes")
                if file_obj is None:
                    if img_dir is None:
                        img_dir = _make_unique_dir("images", timestamp)
                    img_dir_real = os.path.realpath(img_dir)
                    counter = 0
                    while True:
                        candidate_name = f"{stem}{ext}" if counter == 0 else f"{stem}_{counter}{ext}"
                        if candidate_name in seen_names:
                            counter += 1
                            continue
                        filepath = os.path.join(img_dir, candidate_name)
                        filepath_real = os.path.realpath(filepath)
                        if os.path.commonpath([img_dir_real, filepath_real]) != img_dir_real:
                            break
                        try:
                            file_obj = open(filepath, 'xb')
                            created_path = filepath
                            identity = os.fstat(file_obj.fileno())
                            filename = candidate_name
                            break
                        except FileExistsError:
                            counter += 1
                    if file_obj is None:
                        break
                file_obj.write(chunk)

            if file_obj is not None:
                file_obj.close()
                file_obj = None
                seen_names.add(filename)
                successful += 1
        except (requests.RequestException, OSError, ValueError) as e:
            if isinstance(e, ValueError):
                print(Fore.YELLOW + f"[!] Skipped image {img_url}: {e}" + Style.RESET_ALL)
        finally:
            # A successful close clears file_obj. Otherwise remove only our
            # unfinished file, even when Ctrl+C interrupts the response.
            if file_obj is not None:
                with suppress(OSError):
                    file_obj.close()
                with suppress(OSError):
                    if identity is not None and os.path.samestat(identity, os.lstat(created_path)):
                        os.unlink(created_path)
            if resp is not None and hasattr(resp, "close"):
                resp.close()

    if successful > 0:
        print(Fore.GREEN + f"[+] Downloaded {successful}/{len(images)} images to {img_dir}/" + Style.RESET_ALL)
        return img_dir
    if img_dir is not None:
        try:
            os.rmdir(img_dir)
        except OSError:
            pass
    print(Fore.YELLOW + f"[!] Downloaded 0/{len(images)} images." + Style.RESET_ALL)
    return None

def _page_text(tag) -> str:
    # Join before collapsing whitespace. Stripping each text node loses word
    # boundaries, while inserting spaces at every tag breaks words like web<em>site</em>.
    return " ".join(tag.get_text().split())


def scrape_url(url, **kwargs) -> bool:
    """Fetch a page and report whether scraping and requested exports succeeded."""
    HISTORY.append({'type':'scrape', 'url':url, 'time':datetime.now().isoformat()})
    
    if not is_valid_url(url):
        print(Fore.RED + "[!] Invalid URL format. Use format: https://example.com" + Style.RESET_ALL)
        return False

    if BeautifulSoup is None:
        print(Fore.RED + "[!] BeautifulSoup is unavailable. Install: pip install beautifulsoup4" + Style.RESET_ALL)
        return False

    print(Fore.CYAN + f"\n[*] Scraping: {url}" + Style.RESET_ALL)
    
    try:
        response = retry_request(url)
    except Exception as e:
        print(Fore.RED + f"[!] Error fetching URL: {e}" + Style.RESET_ALL)
        return False
    
    try:
        raw_html = response.content
        content_type = _get_header_ci(getattr(response, "headers", None), "Content-Type")
        final_url = getattr(response, "url", None)
        page_url = final_url if is_valid_url(final_url) else url
    finally:
        if hasattr(response, "close"):
            response.close()
    # Only use a charset explicitly supplied by the server. Requests may
    # supply a default encoding even when the page declares its own charset.
    charset = None
    if content_type and isinstance(raw_html, bytes):
        header = Message()
        header["Content-Type"] = content_type
        charset = header.get_content_charset()
    soup = BeautifulSoup(raw_html, 'html.parser', from_encoding=charset)
    base_tag = soup.find('base', href=True)
    base_url = page_url
    if base_tag is not None:
        base_url = _resolve_http_url(page_url, base_tag.get('href')) or page_url
    content = []
    
    # Extract title and meta information
    for line_break in soup.find_all("br"):
        line_break.replace_with(" ")
    raw_title = _page_text(soup.title) if soup.title else ""
    title = raw_title or "(No Title Found)"
    desc = (
        _get_meta_content(soup, "name", "description")
        or _get_meta_content(soup, "property", "og:description")
        or "(No Meta Description)"
    )
    keywords = _get_meta_content(soup, "name", "keywords") or "(No Meta Keywords)"
    
    # Display page info
    print(Fore.MAGENTA + f"\n{'='*60}" + Style.RESET_ALL)
    print(Fore.MAGENTA + f"Page Title: {title}" + Style.RESET_ALL)
    print(Fore.MAGENTA + f"Meta Description: {desc[:100]}..." + Style.RESET_ALL)
    print(Fore.MAGENTA + f"{'='*60}" + Style.RESET_ALL)
    
    # Extract all elements
    paragraphs = soup.find_all('p')
    links = soup.find_all('a')
    headings = soup.find_all(['h1','h2','h3','h4','h5','h6'])
    images = soup.find_all('img')
    
    # Extract text from paragraphs
    text_data = [text for p in paragraphs if (text := _page_text(p))]
    content.extend(text_data)
    
    # Display text content (limited)
    if text_data:
        print(Fore.GREEN + f"\n--- Page Text (showing first 5) ---" + Style.RESET_ALL)
        for i, t in enumerate(text_data[:5], 1):
            print(f"{i}. {t[:150]}...")
        if len(text_data) > 5:
            print(Fore.YELLOW + f"... and {len(text_data)-5} more paragraphs" + Style.RESET_ALL)
    
    # Extract all headings; limit only console preview
    if headings:
        heading_items = [(h.name, text) for h in headings if (text := _page_text(h))]
        print(Fore.GREEN + f"\n--- Headings ({len(heading_items)} found) ---" + Style.RESET_ALL)
        for h_name, h_text in heading_items[:10]:
            print(f"{h_name.upper()}: {h_text}")
        if len(heading_items) > 10:
            print(Fore.YELLOW + f"... and {len(heading_items)-10} more headings" + Style.RESET_ALL)
        for h_name, h_text in heading_items:
            content.append(f"{h_name}: {h_text}")
    
    # Extract all resolved HTTP links (deduplicated preserving order); limit only console preview
    if links:
        http_links = []
        seen_links = set()
        document_url = urldefrag(page_url).url
        for link in links:
            raw_href = link.get('href')
            if not isinstance(raw_href, str):
                continue
            href = raw_href.strip()
            resolved = _resolve_http_url(base_url, href)
            if not resolved:
                continue
            # A base href can send even a fragment to a different document.
            if href.startswith('#') and urldefrag(resolved).url == document_url:
                continue
            if resolved not in seen_links:
                seen_links.add(resolved)
                http_links.append(resolved)
        print(Fore.GREEN + f"\n--- Links (showing first 10 of {len(http_links)}) ---" + Style.RESET_ALL)
        for href in http_links[:10]:
            print(f"  → {href}")
        content.extend(http_links)
    
    # Extract all image sources; limit only console preview
    if images:
        img_entries = [
            (img.get('src'), img.get('alt') or 'No alt text')
            for img in images
            if isinstance(img.get('src'), str) and img.get('src').strip()
        ]
        print(Fore.GREEN + f"\n--- Images ({len(img_entries)} found) ---" + Style.RESET_ALL)
        for i, (src, alt) in enumerate(img_entries[:5], 1):
            print(f"{i}. {src[:80]}... (alt: {alt[:30]})")
        for src, _ in img_entries:
            content.append(src)
    
    # Summary statistics
    counts = {
        'paragraphs': len(paragraphs), 
        'headings': len(headings), 
        'links': len(links), 
        'images': len(images)
    }
    print(Fore.CYAN + f"\n{'='*60}" + Style.RESET_ALL)
    print(Fore.CYAN + "Summary Statistics:" + Style.RESET_ALL)
    print(Fore.CYAN + f"  • Paragraphs: {counts['paragraphs']}" + Style.RESET_ALL)
    print(Fore.CYAN + f"  • Headings: {counts['headings']}" + Style.RESET_ALL)
    print(Fore.CYAN + f"  • Links: {counts['links']}" + Style.RESET_ALL)
    print(Fore.CYAN + f"  • Images: {counts['images']}" + Style.RESET_ALL)
    print(Fore.CYAN + f"{'='*60}\n" + Style.RESET_ALL)
    
    # Export summary
    success = export_summary(page_url, title, desc, keywords, counts, kwargs.get('output')) is not None
    
    # Download images
    should_download = kwargs.get('download_images', False)
    if not should_download and not kwargs.get('headless', False):
        ans = _safe_input("\nDownload all images? (y/n): ")
        if ans is None:
            return False
        should_download = ans.strip().lower() == 'y'
    if should_download:
        if download_images(images, base_url) is None and images:
            success = False
    
    # Filter content
    if 'filter' in kwargs and kwargs['filter']:
        print_filtered_matches(content, kwargs['filter'])
    elif not kwargs.get('headless', False):
        ans = _safe_input("\nEnter keyword to filter content (or press Enter to skip): ")
        if ans is None:
            return False
        keyword_search = ans.strip()
        if keyword_search:
            print_filtered_matches(content, keyword_search)
    
    # Export content
    if content or kwargs.get('format'):
        fmt = kwargs.get('format')
        if not fmt:
            if kwargs.get('headless', False):
                fmt = "skip"
            else:
                ans = _safe_input("\nSave content? (json/csv/txt/skip): ")
                if ans is None:
                    return False
                fmt = ans.strip().lower()
        if fmt in ['json','csv','txt']:
            if export_content(content, fmt, kwargs.get('output')) is None:
                success = False
    return success

def search_term(term, headless: bool = False, output: Optional[str] = None,
                export_format: Optional[str] = None) -> bool:
    """Perform Google search"""
    HISTORY.append({'type':'search', 'term':term, 'time':datetime.now().isoformat()})

    if not _ensure_googlesearch():
        print(Fore.RED + "[!] Google search is unavailable." + Style.RESET_ALL)
        print(Fore.YELLOW + "[!] Install with: pip install googlesearch-python" + Style.RESET_ALL)
        print(Fore.YELLOW + "[!] If already installed, try: pip uninstall googlesearch-python && pip install googlesearch-python" + Style.RESET_ALL)
        return False
    
    print(Fore.CYAN + f"\n{'='*60}" + Style.RESET_ALL)
    print(Fore.CYAN + f"Google Search Results for: '{term}'" + Style.RESET_ALL)
    print(Fore.CYAN + f"{'='*60}\n" + Style.RESET_ALL)
    
    try:
        results = _run_google_search(term, num_results=20)
        if not results:
            print(Fore.YELLOW + "[i] No results found." + Style.RESET_ALL)
            if not export_format:
                return True
        
        for i, result in enumerate(results, start=1):
            print(f"{i:2}. {result}")
        
        print(Fore.CYAN + f"\n{'='*60}" + Style.RESET_ALL)
        if export_format in ("json", "csv"):
            return export_content(results, export_format, output or "search_results") is not None
        if headless or export_format:
            should_save = bool(output or export_format)
        else:
            ans = _safe_input("\nSave results to file? (y/n): ")
            if ans is None:
                return False
            should_save = ans.strip().lower() == 'y'

        if should_save:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base_name = output or "search_results"
            filename = f"{base_name}_{timestamp}.txt"
            try:
                with _open_unique_file(base_name, timestamp, "txt") as (filename, f):
                    f.write(f"Google Search: {term}\n")
                    f.write(f"Timestamp: {timestamp}\n")
                    f.write(f"{'='*60}\n\n")
                    f.write("\n".join([f"{i}. {r}" for i, r in enumerate(results, 1)]))
                print(Fore.BLUE + f"[+] Results saved to {filename}" + Style.RESET_ALL)
            except OSError as e:
                failed_path = getattr(e, "filename", None) or filename
                print(Fore.RED + f"[!] Failed to save results to {failed_path}: {e}" + Style.RESET_ALL)
                return False
        
    except Exception as e:
        print(Fore.RED + f"[!] Error during search: {e}" + Style.RESET_ALL)
        return False
    return True

def show_history():
    """Display command history"""
    if not HISTORY:
        print(Fore.YELLOW + "\n[i] No history yet." + Style.RESET_ALL)
        return
    
    print(Fore.YELLOW + f"\n{'='*60}" + Style.RESET_ALL)
    print(Fore.YELLOW + "Command History" + Style.RESET_ALL)
    print(Fore.YELLOW + f"{'='*60}" + Style.RESET_ALL)
    for i, entry in enumerate(HISTORY, 1):
        entry_type = entry['type'].capitalize()
        target = entry.get('url', '') or entry.get('term', '')
        timestamp = entry['time'].split('T')[1].split('.')[0] if 'T' in entry['time'] else entry['time']
        print(f"{i:2}. [{entry_type}] {target} @ {timestamp}")
    print(Fore.YELLOW + f"{'='*60}\n" + Style.RESET_ALL)

def show_help():
    """Display help information"""
    help_text = f"""
{Fore.CYAN}{'='*60}
WebMiner v1.0 - Help & Usage Guide
{'='*60}{Style.RESET_ALL}

{Fore.GREEN}INTERACTIVE MENU OPTIONS:{Style.RESET_ALL}
  [1] Scrape URL       - Extract content from any webpage
  [2] Google Search    - Search Google and get top results  
  [3] Show History     - View your command history
  [h] Help            - Show this help message
  [c] Clear Screen    - Clear terminal and show banner
  [x] Exit            - Exit WebMiner

{Fore.GREEN}COMMAND-LINE ARGUMENTS:{Style.RESET_ALL}
  --url URL                 Scrape specified URL
  --search TERM            Perform Google search
  --format {{json,csv,txt}}  Export format
  --download-images        Download all images from page
  --output NAME            Output filename (without extension)
  --filter KEYWORD         Filter content by keyword
  --headless               Non-interactive mode
  --log PATH               Save terminal output to file

{Fore.GREEN}EXAMPLES:{Style.RESET_ALL}
  python WebMiner.py --url https://example.com --format json
  python WebMiner.py --search "python tutorials" 
  python WebMiner.py --url https://site.com --download-images --output mydata

{Fore.GREEN}DEPENDENCIES:{Style.RESET_ALL}
  pip install requests beautifulsoup4 colorama tqdm googlesearch-python

{Fore.CYAN}{'='*60}{Style.RESET_ALL}
"""
    print(help_text)

def main_menu():
    """Main interactive menu"""
    banner()
    print(Fore.GREEN + "[*] Type 'h' for help and usage guide" + Style.RESET_ALL)
    
    while True:
        print(f"\n{Fore.YELLOW}[1]{Style.RESET_ALL} Scrape URL  {Fore.YELLOW}[2]{Style.RESET_ALL} Google Search  {Fore.YELLOW}[3]{Style.RESET_ALL} Show History")
        print(f"{Fore.YELLOW}[h]{Style.RESET_ALL} Help  {Fore.YELLOW}[c]{Style.RESET_ALL} Clear Screen  {Fore.YELLOW}[x]{Style.RESET_ALL} Exit")
        
        raw_choice = _safe_input(f"\n{Fore.CYAN}[?]{Style.RESET_ALL} ")
        if raw_choice is None:
            print(Fore.MAGENTA + "\n[x] Exiting WebMiner... Goodbye!" + Style.RESET_ALL)
            break
        choice = raw_choice.strip().lower()
        
        if choice == '1':
            raw_url = _safe_input(f"{Fore.GREEN}Enter URL to scrape: {Style.RESET_ALL}")
            if raw_url is None:
                continue
            url = raw_url.strip()
            if url:
                scrape_url(url)
        elif choice == '2':
            raw_term = _safe_input(f"{Fore.GREEN}Enter search term: {Style.RESET_ALL}")
            if raw_term is None:
                continue
            term = raw_term.strip()
            if term:
                search_term(term)
        elif choice == '3':
            show_history()
        elif choice == 'h':
            show_help()
        elif choice == 'c':
            clear_screen()
            banner()
        elif choice == 'x':
            print(Fore.MAGENTA + "\n[x] Exiting WebMiner... Goodbye!" + Style.RESET_ALL)
            break
        else:
            print(Fore.RED + "[!] Invalid option. Type 'h' for help." + Style.RESET_ALL)

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description='WebMiner v1.0 - Advanced Web Scraper and Search Tool',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python WebMiner.py --url https://example.com --format json
  python WebMiner.py --search "web scraping" --output results
  python WebMiner.py --url https://site.com --download-images
        """
    )
    command = parser.add_mutually_exclusive_group()
    command.add_argument('--url', help='Scrape specified URL')
    command.add_argument('--search', help='Google Search for a term')
    parser.add_argument('--format', choices=['json','csv','txt'], help='Export format')
    parser.add_argument('--download-images', action='store_true', help='Download all images from page')
    parser.add_argument('--output', help='Output file name base (without extension)')
    parser.add_argument('--filter', help='Keyword to filter content')
    parser.add_argument('--headless', action='store_true', help='Non-interactive mode')
    parser.add_argument('--log', help='Path for terminal log output')
    args = parser.parse_args(argv)
    if args.headless and args.url is None and not (args.search or "").strip():
        parser.error("--headless requires --url or a nonempty --search term")

    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    log_file = None
    if args.log:
        try:
            log_file = open(args.log, 'w', encoding='utf-8')
        except OSError as e:
            print(Fore.RED + f"[!] Could not open log file '{args.log}': {e}" + Style.RESET_ALL, file=orig_stderr)
            return 1
        writer = _AnsiStrippingWriter(log_file)
        sys.stdout = writer
        sys.stderr = writer
    elif _colorama_init is not None:
        _colorama_init(autoreset=True)

    try:
        if args.url is not None:
            success = scrape_url(
                args.url,
                format=args.format,
                download_images=args.download_images,
                output=args.output,
                filter=args.filter,
                headless=args.headless,
            )
            return 0 if success else 1
        if args.search is not None:
            success = search_term(args.search, headless=args.headless, output=args.output,
                                  export_format=args.format)
            return 0 if success else 1
        main_menu()
    except KeyboardInterrupt:
        print(Fore.MAGENTA + "\n[x] Interrupted. Exiting WebMiner..." + Style.RESET_ALL)
        return 130
    finally:
        if log_file is not None:
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr
            try:
                log_file.flush()
            finally:
                log_file.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
