"""Static, PWA, and fallback-data integrity tests for Which Card?."""

import html.parser
import json
import pathlib
import re
import struct
import unittest
import zlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
PUBLIC_DIR = ROOT / "public"
INDEX_HTML = PUBLIC_DIR / "index.html"
MANIFEST_FILE = PUBLIC_DIR / "manifest.webmanifest"
HEADERS_FILE = PUBLIC_DIR / "_headers"


class _HtmlInspector(html.parser.HTMLParser):
    """Collects element IDs, inline event handlers, and script contents."""

    def __init__(self):
        super().__init__()
        self.ids = []
        self.handlers = []
        self.links = []
        self.in_script = False
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        if "id" in attr_map:
            self.ids.append(attr_map["id"])
        for name, val in attrs:
            if name.startswith("on") and val:
                self.handlers.append((tag, name, val))
        if tag == "link" and "href" in attr_map:
            self.links.append(attr_map["href"])
        if tag == "script":
            self.in_script = True
            self.scripts.append([])

    def handle_endtag(self, tag):
        if tag == "script" and self.in_script:
            self.in_script = False

    def handle_data(self, data):
        if self.in_script and self.scripts:
            self.scripts[-1].append(data)


def read_png_dimensions(path: pathlib.Path):
    """Return (width, height) from a PNG file header, or raise ValueError."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"{path.name} is not a valid PNG signature")
    chunk_type = data[12:16]
    if chunk_type != b"IHDR":
        raise ValueError(f"{path.name} missing IHDR chunk")
    return struct.unpack(">II", data[16:24])


def read_png_idat_distinct_bytes(path: pathlib.Path) -> int:
    """Return the count of distinct byte values in decompressed PNG IDAT data."""
    data = path.read_bytes()
    pos = 8
    idat_chunks = []
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk_data = data[pos + 8 : pos + 8 + length]
        if ctype == b"IDAT":
            idat_chunks.append(chunk_data)
        pos += 12 + length
    raw = zlib.decompress(b"".join(idat_chunks))
    return len(set(raw))


def extract_js_literal(script_text: str, const_name: str):
    """Extract a JSON-compatible JS object/array assigned to `const <name> = ...;`."""
    pattern = rf"const\s+{re.escape(const_name)}\s*=\s*"
    match = re.search(pattern, script_text)
    if not match:
        raise AssertionError(f"Could not find const {const_name} in index.html")
    start = match.end()
    opening = script_text[start]
    closing = "}" if opening == "{" else "]"
    depth = 0
    in_str = False
    quote_char = ""
    escaped = False
    for idx in range(start, len(script_text)):
        ch = script_text[idx]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote_char:
                in_str = False
        else:
            if ch in ('"', "'"):
                in_str = True
                quote_char = ch
            elif ch == opening:
                depth += 1
            elif ch == closing:
                depth -= 1
                if depth == 0:
                    raw = script_text[start : idx + 1]
                    # Strip JS // line comments outside strings and quote unquoted keys
                    cleaned_lines = []
                    for line in raw.splitlines():
                        stripped = re.sub(r'^\s*//.*$', "", line)
                        cleaned_lines.append(stripped)
                    cleaned = "\n".join(cleaned_lines)
                    cleaned = re.sub(
                        r"([{\[,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)",
                        r'\1"\2"\3',
                        cleaned,
                    )
                    return json.loads(cleaned)
    raise AssertionError(f"Unterminated literal for {const_name}")


class TestPwaAssetsAndHtml(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html_text = INDEX_HTML.read_text(encoding="utf-8")
        cls.parser = _HtmlInspector()
        cls.parser.feed(cls.html_text)
        cls.script_text = "\n".join("".join(parts) for parts in cls.parser.scripts)
        cls.manifest = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))

    def test_required_files_exist(self):
        for rel in ("index.html", "manifest.webmanifest", "sw.js", "_headers", "icon-180.png", "icon-192.png", "icon-512.png"):
            self.assertTrue((PUBLIC_DIR / rel).is_file(), f"Missing required file: public/{rel}")

    def test_manifest_structure_and_icons(self):
        for key in ("name", "short_name", "start_url", "display", "icons"):
            self.assertIn(key, self.manifest)
        self.assertEqual(self.manifest["display"], "standalone")
        self.assertEqual(self.manifest["id"], "/")
        self.assertEqual(self.manifest["start_url"], "/")
        self.assertEqual(self.manifest["scope"], "/")
        self.assertGreaterEqual(len(self.manifest["icons"]), 2)

        for icon in self.manifest["icons"]:
            icon_path = PUBLIC_DIR / icon["src"]
            self.assertTrue(icon_path.is_file(), f"Missing icon referenced in manifest: {icon['src']}")
            w, h = read_png_dimensions(icon_path)
            expected_w, expected_h = map(int, icon["sizes"].split("x"))
            self.assertEqual((w, h), (expected_w, expected_h), f"Dimension mismatch for {icon['src']}")
            self.assertGreater(
                read_png_idat_distinct_bytes(icon_path),
                32,
                f"Icon {icon['src']} appears to be blank or single-color",
            )

        # Also verify Apple touch icon referenced in index.html
        self.assertIn("manifest.webmanifest", self.parser.links)
        self.assertIn("icon-180.png", self.parser.links)
        self.assertEqual(read_png_dimensions(PUBLIC_DIR / "icon-180.png"), (180, 180))
        self.assertGreater(
            read_png_idat_distinct_bytes(PUBLIC_DIR / "icon-180.png"),
            32,
            "icon-180.png appears to be blank or single-color",
        )

    def test_service_worker_registered_and_valid(self):
        self.assertIn('serviceWorker.register("./sw.js")', self.script_text)
        sw_text = (PUBLIC_DIR / "sw.js").read_text(encoding="utf-8")
        self.assertIn('addEventListener("fetch"', sw_text)
        self.assertIn("self.location.origin", sw_text)
        self.assertIn('url.pathname.startsWith("/api/")', sw_text)
        self.assertIn("!response.redirected", sw_text)

    def test_security_headers_present_and_no_public_sheet_urls(self):
        headers_text = HEADERS_FILE.read_text(encoding="utf-8")
        self.assertIn("Content-Security-Policy:", headers_text)
        self.assertIn("X-Content-Type-Options: nosniff", headers_text)
        self.assertIn("X-Frame-Options: DENY", headers_text)
        self.assertNotIn("docs.google.com/spreadsheets/d/e/", self.html_text)
        self.assertNotIn("docs.google.com/forms/d/e/", self.html_text)

    def test_dom_ids_unique_and_complete(self):
        self.assertEqual(len(self.parser.ids), len(set(self.parser.ids)), "Duplicate DOM element IDs found")
        required_ids = {
            "ttsToggle",
            "syncStatus",
            "signOutBtn",
            "offlineBanner",
            "appAlertBanner",
            "authView",
            "authErrorBox",
            "mainApp",
            "tabLookup",
            "tabWallet",
            "tabAudit",
            "tabUpdates",
            "cardCount",
            "auditCount",
            "updatesCount",
            "pendingUpdatesBanner",
            "viewLookup",
            "viewWallet",
            "viewAudit",
            "viewUpdates",
            "queryInput",
            "micBtn",
            "voiceBanner",
            "resultBox",
            "walletSearch",
            "walletFilters",
            "walletSummary",
            "walletList",
            "auditFilters",
            "auditSummary",
            "auditList",
            "updatesFilters",
            "updatesSummary",
            "updatesList",
        }
        self.assertTrue(required_ids.issubset(set(self.parser.ids)))

    def test_inline_handlers_reference_defined_functions(self):
        defined_funcs = set(re.findall(r"(?:async\s+)?function\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", self.script_text))
        js_keywords = {"if", "else", "for", "while", "switch", "catch"}
        for tag, attr, expr in self.parser.handlers:
            expr_no_strings = re.sub(r"'[^']*'|\"[^\"]*\"", "", expr)
            called = [fn for fn in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(", expr_no_strings) if fn not in js_keywords]
            self.assertTrue(called, f"No function call found in {tag} {attr}={expr!r}")
            for fn in called:
                self.assertIn(fn, defined_funcs, f"Handler {attr}={expr!r} calls undefined function {fn}")

    def test_fallback_db_integrity(self):
        db = extract_js_literal(self.script_text, "FALLBACK_DB")
        cards = db["cards"]
        rules = db["categoryRules"]
        overrides = db["merchantOverrides"]

        self.assertEqual(len(cards), 13, "Expected 13 household cards in FALLBACK_DB")
        card_names = {c["Card Name"] for c in cards}
        for c in cards:
            self.assertTrue(c.get("Card Name"))
            self.assertIn(c.get("Cardholder"), {"Mark", "Yael"})
            self.assertTrue(c.get("Network"))

        # Catch-all rule must exist so fallback lookup always resolves
        self.assertTrue(
            any("everywhere else" in r["Category"].lower() for r in rules),
            "Missing 'Everywhere Else' catch-all rule in FALLBACK_DB",
        )
        for r in rules:
            self.assertTrue(r.get("Category"))
            self.assertIn(r.get("#1 Best Card"), card_names, f"Unknown #1 Best Card in rule {r.get('Category')}")

        for m in overrides:
            self.assertTrue(m.get("Merchant Name"))
            self.assertIn(m.get("Best Card"), card_names, f"Unknown Best Card in override {m.get('Merchant Name')}")

    def test_merchant_clues_have_valid_structure(self):
        clues = extract_js_literal(self.script_text, "MERCHANT_CATEGORY_CLUES")
        self.assertGreaterEqual(len(clues), 8)
        for clue in clues:
            self.assertTrue(clue.get("categoryMatch"))
            self.assertTrue(clue.get("label"))
            self.assertTrue(clue.get("keywords"))

    def test_hooks_json_allows_evaluate_script(self):
        hooks_path = ROOT / ".agents" / "hooks.json"
        self.assertTrue(hooks_path.is_file(), "Missing .agents/hooks.json")
        hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        hook_entry = hooks["allow-devtools-evaluate-script"]["PreToolUse"][0]
        self.assertRegex("evaluate_script", hook_entry["matcher"])
        self.assertRegex("mcp_chrome_devtools_evaluate_script", hook_entry["matcher"])
        self.assertNotRegex("run_command", hook_entry["matcher"])
        script_path = ROOT / ".agents" / "allow-evaluate-script.mjs"
        self.assertTrue(script_path.is_file(), "Missing .agents/allow-evaluate-script.mjs")


if __name__ == "__main__":
    unittest.main(verbosity=2)
