import os
import re
import json
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
CORS(app)


@app.after_request
def add_no_cache(response):
    """Prevent browser from caching HTML so changes appear immediately."""
    if "text/html" in response.content_type:
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response

BRIGHTDATA_CUSTOMER = os.environ.get("BRIGHTDATA_CUSTOMER", "")
BRIGHTDATA_ZONE = os.environ.get("BRIGHTDATA_ZONE", "isp_proxy1")
BRIGHTDATA_PASSWORD = os.environ.get("BRIGHTDATA_PASSWORD", "")
BRIGHTDATA_HOST = "brd.superproxy.io"
BRIGHTDATA_PORT = int(os.environ.get("BRIGHTDATA_PORT", "44445"))
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")


def get_proxy_url():
    return (
        f"http://brd-customer-{BRIGHTDATA_CUSTOMER}-zone-{BRIGHTDATA_ZONE}"
        f":{BRIGHTDATA_PASSWORD}@{BRIGHTDATA_HOST}:{BRIGHTDATA_PORT}"
    )


def truncate_query(query, max_words=8):
    """Keep queries short to avoid bot detection and 503 errors."""
    words = query.replace(" buy online", "").split()
    short = " ".join(words[:max_words])
    return short + " buy online"


def search_google_shopping(query, num_results=4):
    """Search Google Shopping — tries proxy first, falls back to direct."""
    query = truncate_query(query)
    print(f"  Searching: {query}")
    url = "https://www.google.com/search"
    params = {
        "q": query,
        "tbm": "shop",
        "gl": "us",
        "hl": "en",
        "num": num_results,
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }

    # Try Bright Data proxy first if configured
    if BRIGHTDATA_PASSWORD and BRIGHTDATA_PASSWORD != "your_password_here":
        proxy = get_proxy_url()
        try:
            resp = requests.get(
                url, params=params, headers=headers,
                proxies={"http": proxy, "https": proxy},
                verify=False, timeout=15,
            )
            resp.raise_for_status()
            results = parse_shopping_results(resp.text)
            if results:
                return results
            print("  Proxy returned no results, trying direct...")
        except Exception as e:
            print(f"  Proxy failed ({e}), trying direct...")

    # Direct request (works from residential IPs for small volumes)
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=15)
        resp.raise_for_status()
        print(f"  Google Shopping returned {len(resp.text)} bytes")
        results = parse_shopping_results(resp.text)
        print(f"  Parsed {len(results)} products from Google Shopping")
        if results:
            return results
        else:
            debug_path = os.path.join(os.path.dirname(__file__), "debug_google.html")
            if not os.path.exists(debug_path):
                with open(debug_path, "w") as f:
                    f.write(resp.text)
                print(f"  Saved debug HTML to {debug_path}")
            print("  No products parsed — Google may have changed their HTML structure")
    except Exception as e:
        print(f"  Direct Google Shopping failed: {e}")

    # Final fallback: generate curated product links
    return generate_fallback_products(query)


def extract_script_images(html):
    """Google Shopping embeds real product images in script tags as base64 or URLs."""
    image_map = {}
    for match in re.finditer(r"var\s+_setImagesSrc\s*=.*?'(ii[^']+)'\s*.*?'(https?://[^']+|data:image/[^']+)'", html, re.DOTALL):
        image_map[match.group(1)] = match.group(2)
    for match in re.finditer(r"s='(data:image/[^']{20,})'.*?ii=\['([^']+)'\]", html, re.DOTALL):
        image_map[match.group(2)] = match.group(1)
    for match in re.finditer(r"'(https://encrypted-tbn\d+\.gstatic\.com/images\?[^']+)'", html):
        url = match.group(1).replace("\\u003d", "=").replace("\\u0026", "&")
        image_map[f"gimg_{len(image_map)}"] = url
    return image_map


def parse_shopping_results(html):
    """Extract product cards from Google Shopping HTML."""
    soup = BeautifulSoup(html, "html.parser")
    products = []
    script_images = extract_script_images(html)

    # Strategy 1: known class-based selectors (may be outdated)
    for sel in [
        ".sh-dgr__gr-auto", ".sh-dlr__list-result", ".sh-np__click-target",
        "[data-docid]", ".sh-pr__product-results-grid div[data-prmn]",
    ]:
        for item in soup.select(sel):
            product = extract_product(item)
            if product:
                products.append(product)
        if products:
            break

    # Strategy 2: find links to Google Shopping product pages
    if not products:
        for link in soup.select("a[href*='/shopping/product/']"):
            parent = link.find_parent("div")
            if parent:
                product = extract_product(parent)
                if product:
                    products.append(product)

    # Strategy 3: find links with /url?q= redirects (merchant links)
    if not products:
        for link in soup.select("a[href*='/url?q=']"):
            href = link.get("href", "")
            actual_url = extract_redirect_url(href)
            if "google.com" in actual_url:
                continue
            name = link.get_text(strip=True)
            if not name or len(name) < 4:
                parent = link.find_parent("div")
                if parent:
                    h = parent.select_one("h3, h4, [role='heading']")
                    if h:
                        name = h.get_text(strip=True)
            if name and len(name) > 3:
                products.append({
                    "name": name[:120],
                    "imageUrl": None,
                    "pageUrl": actual_url,
                    "source": extract_domain(actual_url),
                    "price": None,
                    "linkType": "product",
                })

    # Strategy 4: regex-based extraction from raw HTML
    if not products:
        for m in re.finditer(r'/url\?q=(https?://(?!www\.google)[^&"]+)', html):
            url = requests.utils.unquote(m.group(1))
            products.append({
                "name": extract_domain(url),
                "imageUrl": None,
                "pageUrl": url,
                "source": extract_domain(url),
                "price": None,
                "linkType": "product",
            })
            if len(products) >= 3:
                break

    print(f"  Parse strategies found {len(products)} products")

    # Fill in missing images from script-extracted image URLs
    script_imgs = list(script_images.values())
    for i, p in enumerate(products):
        if not p.get("imageUrl") and i < len(script_imgs):
            p["imageUrl"] = script_imgs[i]

    return products[:3]


def extract_product(item):
    """Parse a single product card element."""
    # Product name
    name_el = (
        item.select_one("h3")
        or item.select_one("h4")
        or item.select_one("[aria-label]")
        or item.select_one(".tAxDx, .EI11Pd, .Xjkr3b")
    )
    name = name_el.get_text(strip=True) if name_el else None
    if not name or len(name) < 2:
        return None

    # Price
    price = None
    price_el = (
        item.select_one(".a8Pemb, .HRLxBb, .kHxwFf")
        or item.select_one("span[aria-label*='$']")
        or item.select_one("b")
    )
    if price_el:
        price_text = price_el.get_text(strip=True)
        if "$" in price_text:
            price = price_text

    # Image — Google uses http URLs, base64 data URIs, and lazy-load attrs
    img_url = None
    img_el = item.select_one("img")
    if img_el:
        for attr in ("src", "data-src", "data-original"):
            val = img_el.get(attr, "")
            if val and (val.startswith("http") or val.startswith("data:image")):
                img_url = val
                break

    # Link
    page_url = None
    link_el = item.select_one("a[href]")
    if link_el:
        href = link_el.get("href", "")
        page_url = extract_redirect_url(href)

    # Merchant/source
    source = ""
    merchant_el = item.select_one(".aULzUe, .IuHnof, .E5ocAb")
    if merchant_el:
        source = merchant_el.get_text(strip=True)
    elif page_url:
        source = extract_domain(page_url)

    if not page_url:
        return None

    return {
        "name": name[:120],
        "imageUrl": img_url,
        "pageUrl": page_url,
        "source": source,
        "price": price,
        "linkType": "product",
    }


def extract_redirect_url(href):
    """Pull the real URL out of Google's redirect wrapper."""
    if "/url?q=" in href or "url?q=" in href:
        from urllib.parse import urlparse, parse_qs
        parsed = urlparse(href)
        qs = parse_qs(parsed.query)
        if "q" in qs:
            return qs["q"][0]
    if href.startswith("http"):
        return href
    if href.startswith("/"):
        return "https://www.google.com" + href
    return href


def extract_domain(url):
    try:
        from urllib.parse import urlparse
        return urlparse(url).hostname.replace("www.", "")
    except Exception:
        return ""


def fetch_image_thumbnails(query, count=8):
    """Fetch product image thumbnails from Google Images."""
    from urllib.parse import quote_plus
    url = "https://www.google.com/search"
    params = {"q": query, "tbm": "isch", "gl": "us", "hl": "en"}
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
    }
    try:
        resp = requests.get(url, params=params, headers=headers, timeout=10)
        resp.raise_for_status()
        thumbnails = re.findall(
            r'"(https://encrypted-tbn0\.gstatic\.com/images\?[^"]+)"',
            resp.text,
        )
        clean = [t.replace("\\u003d", "=").replace("\\u0026", "&") for t in thumbnails]
        return clean[:count]
    except Exception as e:
        print(f"  Image thumbnail fetch failed: {e}")
        return []


def scrape_amazon_first_product(query):
    """Scrape the first individual product from Amazon search results."""
    from urllib.parse import quote_plus
    short_query = truncate_query(query, max_words=6)
    url = f"https://www.amazon.com/s?k={quote_plus(short_query)}"
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=8)
        resp.raise_for_status()
        print(f"  Amazon returned {len(resp.text)} bytes")
        soup = BeautifulSoup(resp.text, "html.parser")

        # Primary selector
        items = soup.select('div[data-component-type="s-search-result"]')
        # Fallback selector
        if not items:
            items = soup.select('div[data-asin]')
        print(f"  Amazon product containers found: {len(items)}")

        for item in items:
            asin = item.get("data-asin", "").strip()
            if not asin:
                continue
            name_el = item.select_one("h2 a span") or item.select_one("h2 span") or item.select_one("h2")
            name = name_el.get_text(strip=True) if name_el else None
            if not name or len(name) < 3:
                continue
            price = None
            price_el = item.select_one("span.a-price span.a-offscreen")
            if price_el:
                price = price_el.get_text(strip=True)
            img_url = None
            img_el = item.select_one("img.s-image") or item.select_one("img[src*='images-amazon']")
            if img_el:
                img_url = img_el.get("src")
            print(f"  Amazon product found: {name[:50]}... price={price}")
            return {
                "name": name[:120],
                "imageUrl": img_url,
                "pageUrl": f"https://www.amazon.com/dp/{asin}",
                "source": "amazon.com",
                "price": price,
                "linkType": "product",
            }
        if not items:
            if "captcha" in resp.text.lower() or "robot" in resp.text.lower():
                print("  Amazon returned CAPTCHA/robot check page")
            else:
                print("  Amazon returned HTML but no product containers found")
    except Exception as e:
        print(f"  Amazon scrape failed: {e}")
    return None


def generate_fallback_products(query):
    """Generate product links when Google Shopping scraping fails."""
    from urllib.parse import quote_plus
    q = quote_plus(query)
    results = []

    amazon_product = scrape_amazon_first_product(query)
    if amazon_product:
        results.append(amazon_product)

    thumbnails = fetch_image_thumbnails(query, count=2)

    results.append({
        "name": f"Shop {query.title()}",
        "source": "Google Shopping",
        "storeId": "google",
        "pageUrl": f"https://www.google.com/search?tbm=shop&q={q}",
        "imageUrl": thumbnails[0] if len(thumbnails) > 0 else None,
        "price": None,
        "linkType": "search",
    })
    results.append({
        "name": f"Shop {query.title()}",
        "source": "amazon.com",
        "storeId": "amazon",
        "pageUrl": f"https://www.amazon.com/s?k={q}",
        "imageUrl": thumbnails[1] if len(thumbnails) > 1 else None,
        "price": None,
        "linkType": "search",
    })

    return results


def analyze_image_with_claude(image_path, label_hint=""):
    """Send an image to Claude Vision API and get descriptive shopping keywords."""
    img_dir = os.path.join(os.path.dirname(__file__), "images")
    full_path = os.path.join(img_dir, os.path.basename(image_path))

    if not os.path.isfile(full_path):
        return generate_fallback_keywords(label_hint)

    with open(full_path, "rb") as f:
        raw = f.read()

    image_data = base64.standard_b64encode(raw).decode("utf-8")

    # Detect actual image format from file header bytes, not extension
    if raw[:8] == b'\x89PNG\r\n\x1a\n':
        media_type = "image/png"
    elif raw[:2] == b'\xff\xd8':
        media_type = "image/jpeg"
    elif raw[:4] == b'RIFF' and raw[8:12] == b'WEBP':
        media_type = "image/webp"
    elif raw[:6] in (b'GIF87a', b'GIF89a'):
        media_type = "image/gif"
    else:
        ext = os.path.splitext(full_path)[1].lower()
        media_type = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                      ".png": "image/png", ".webp": "image/webp",
                      ".gif": "image/gif"}.get(ext, "image/jpeg")

    # Resize large images to stay within API limits (max ~5MB base64)
    file_size = os.path.getsize(full_path)
    if file_size > 3_500_000:
        print(f"  Skipping AI analysis for {image_path}: file too large ({file_size} bytes)")
        return generate_fallback_keywords(label_hint)

    models_to_try = ["claude-haiku-5-5", "claude-sonnet-5-5"]
    data = None

    for model_id in models_to_try:
        resp = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model_id,
                "max_tokens": 300,
                "messages": [{
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": image_data,
                            },
                        },
                        {
                            "type": "text",
                            "text": (
                                "You are a fashion shopping assistant. Look at this clothing item photo and generate "
                                "5-8 specific shopping keywords that would help find this exact item or very similar items "
                                "on shopping websites. Include: the type of garment, color, material/fabric, style, and any "
                                "notable details. Return ONLY a JSON array of keyword strings, nothing else. "
                                "Example: [\"camel wool trench coat\", \"double breasted\", \"belted\", \"knee length\", \"women's outerwear\"]"
                            ),
                        },
                    ],
                }],
            },
            timeout=30,
        )
        if resp.status_code == 200:
            data = resp.json()
            break
        else:
            error_body = resp.text[:500]
            print(f"  Claude API error ({model_id}): {resp.status_code} — {error_body}")

    if data is None:
        print(f"  All models failed for {image_path}, using fallback keywords")
        return generate_fallback_keywords(label_hint)

    text = data.get("content", [{}])[0].get("text", "[]")
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

    try:
        keywords = json.loads(text)
        if isinstance(keywords, list):
            return [str(k).strip() for k in keywords if str(k).strip()]
    except json.JSONDecodeError:
        pass

    return generate_fallback_keywords(label_hint)


def generate_fallback_keywords(label):
    """Generate keywords from the item label when Claude API is unavailable."""
    if not label:
        return ["clothing item"]
    words = label.lower().replace("-", " ").replace("_", " ").split()
    keywords = [label]
    if len(words) >= 2:
        keywords.append(words[-1])
        keywords.append(" ".join(words[:2]))
    keywords.append("women's " + words[-1] if words else "clothing")
    return keywords


@app.route("/api/generate-keywords", methods=["POST"])
def api_generate_keywords():
    """Analyze wardrobe images and generate shopping keywords for each."""
    data = request.get_json(silent=True) or {}
    items = data.get("items", [])
    if not items or not isinstance(items, list):
        return jsonify({"error": "items array is required"}), 400

    use_ai = bool(ANTHROPIC_API_KEY)
    capped = items[:20]

    def process_item(item):
        label = item.get("label", "clothing")
        image_src = item.get("imageSrc", "")
        filename = image_src.split("/")[-1] if image_src else ""
        try:
            if use_ai and filename:
                kw = analyze_image_with_claude(filename, label)
            else:
                kw = generate_fallback_keywords(label)
        except Exception as e:
            print(f"  AI keyword generation failed for {label}: {type(e).__name__}: {e}")
            kw = generate_fallback_keywords(label)
        return {"label": label, "imageSrc": image_src, "keywords": kw, "ai_generated": use_ai}

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(process_item, it): i for i, it in enumerate(capped)}
        results = [None] * len(capped)
        for fut in as_completed(futures):
            results[futures[fut]] = fut.result()

    return jsonify({"results": results, "ai_enabled": use_ai})


@app.route("/api/search", methods=["POST"])
def api_search():
    """Search for similar products based on a text query."""
    data = request.get_json(silent=True) or {}
    query = data.get("query", "").strip()
    if not query:
        return jsonify({"error": "query is required"}), 400

    try:
        products = search_google_shopping(query)
        return jsonify({"results": products})
    except Exception as e:
        return jsonify({"error": "Search failed", "detail": str(e)}), 500


@app.route("/api/search-batch", methods=["POST"])
def api_search_batch():
    """Search for multiple items (one query per wardrobe item)."""

    data = request.get_json(silent=True) or {}
    queries = data.get("queries", [])
    if not queries or not isinstance(queries, list):
        return jsonify({"error": "queries array is required"}), 400

    capped = [q for q in queries[:20] if q.get("query", "").strip()]

    def search_item(item):
        query = item.get("query", "").strip()
        label = item.get("label", query)
        image_src = item.get("imageSrc", None)
        try:
            products = search_google_shopping(query)
            return {"label": label, "imageSrc": image_src, "results": products}
        except Exception as e:
            return {"label": label, "imageSrc": image_src, "results": [], "error": str(e)}

    import time
    results = []
    for it in capped:
        results.append(search_item(it))
        time.sleep(0.5)

    return jsonify({"results": results})


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "configured": True,
        "proxy_configured": bool(BRIGHTDATA_PASSWORD),
        "ai_configured": bool(ANTHROPIC_API_KEY),
        "zone": BRIGHTDATA_ZONE,
    })


# Serve static images
@app.route("/images/<path:filename>")
def serve_image(filename):
    return send_from_directory("images", filename)


# List available mock images
@app.route("/api/mock-images", methods=["GET"])
def list_mock_images():
    img_dir = os.path.join(os.path.dirname(__file__), "images")
    if not os.path.isdir(img_dir):
        return jsonify({"images": []})
    allowed = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
    images = []
    for f in sorted(os.listdir(img_dir)):
        ext = os.path.splitext(f)[1].lower()
        if ext in allowed:
            label = os.path.splitext(f)[0].replace("-", " ").replace("_", " ").title()
            images.append({"filename": f, "label": label, "src": "/images/" + f})
    return jsonify({"images": images})


# Serve the frontend (no-cache so browser always gets latest)
@app.route("/")
def index():
    resp = send_from_directory(".", "closet.html")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


if __name__ == "__main__":
    if not BRIGHTDATA_PASSWORD:
        print("\n  WARNING: BRIGHTDATA_PASSWORD is not set.")
        print("  Copy .env.example to .env and add your credentials.\n")
    if not ANTHROPIC_API_KEY:
        print("  NOTE: ANTHROPIC_API_KEY is not set — using label-based keywords.")
        print("  Add your key to .env for AI-powered image analysis.\n")
    else:
        print("  AI image analysis: enabled (Claude Vision)\n")
    port = int(os.environ.get("PORT", "8000"))
    print(f"  ClosetAI server running at http://localhost:{port}\n")
    app.run(host="0.0.0.0", debug=("RENDER" not in os.environ), port=port)
