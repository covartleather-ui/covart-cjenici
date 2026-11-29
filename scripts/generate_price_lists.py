#!/usr/bin/env python3
import csv
from collections import Counter
import json
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
CURRENT = ROOT / "current"
ARCHIVE = ROOT / "archive"
STATE_FILE = ROOT / "state.json"
TZ = ZoneInfo("Europe/Zagreb")

SHOP = os.environ.get("SHOPIFY_SHOP", "6ffdpq-40.myshopify.com")
TOKEN = os.environ.get("SHOPIFY_ADMIN_ACCESS_TOKEN", "")
CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "")
API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-07")
EVENT_NAME = os.environ.get("GITHUB_EVENT_NAME", "")
SCHEDULE_CRON = os.environ.get("SCHEDULE_CRON", "")

# NN 132/2026, article 3: preserve statutory order; optional fields may be empty.
COVART_MBO = os.environ.get("COVART_MBO", "98946498").strip()
ADDRESS_SLUG = "jarcec-2-10297-igrisce"
FORMAT_VERSION = "NN132_2026"
PRODUCT_HEADER = [
    "naziv", "sifra", "marka", "neto_kolicina", "jedinica_mjere",
    "maloprodajna_cijena", "poseban_oblik_prodaje",
    "naziv_posebnog_oblika_prodaje", "cijena_za_jedinicu_mjere",
    "barkod", "ean_barkod", "bazna_cijena",
]
SERVICE_HEADER = [
    "naziv_usluge", "maloprodajna_cijena", "poseban_oblik_prodaje",
    "naziv_posebnog_oblika_prodaje", "bazna_cijena",
]

# Immutable, regulation-named files are also mirrored under these stable paths.
# The stable paths guarantee an unchanged URL whenever the price list changes.
# The canonical names include the publication sequence and timestamp.
STABLE_NAMES = {
    "webshop_csv": f"{COVART_MBO}_webshop_{ADDRESS_SLUG}_WEB01_ROBA_AKTUALNI.csv",
    "webshop_xml": f"{COVART_MBO}_webshop_{ADDRESS_SLUG}_WEB01_ROBA_AKTUALNI.xml",
    "workshop_csv": f"{COVART_MBO}_pokretni-poslovni-prostor_{ADDRESS_SLUG}_PPP01_ROBA_AKTUALNI.csv",
    "workshop_xml": f"{COVART_MBO}_pokretni-poslovni-prostor_{ADDRESS_SLUG}_PPP01_ROBA_AKTUALNI.xml",
    "services_csv": f"{COVART_MBO}_usluzni-objekt_{ADDRESS_SLUG}_USL01_USLUGE_AKTUALNI.csv",
    "services_xml": f"{COVART_MBO}_usluzni-objekt_{ADDRESS_SLUG}_USL01_USLUGE_AKTUALNI.xml",
}


def publication_file_names(sequence, stamp):
    if not (COVART_MBO.isdigit() and len(COVART_MBO) == 8):
        stop("Matični broj obrta mora imati 8 znamenaka")
    return {
        key: name.replace("_AKTUALNI.", f"_{sequence}_{stamp}.")
        for key, name in STABLE_NAMES.items()
    }


QUERY = r"""
query CovartPriceLists {
  products(first: 250, query: "status:active") {
    nodes {
      title
      vendor
      anchor: metafield(namespace: "custom", key: "anchor_price") { value }
      variants(first: 250) {
        nodes {
          sku
          barcode
          price
          compareAtPrice
          availableForSale
          net: metafield(namespace: "custom", key: "net_quantity") { value }
          ean: metafield(namespace: "custom", key: "ean_barcode") { value }
          anchor: metafield(namespace: "custom", key: "anchor_price") { value }
        }
      }
    }
  }
  service: metaobjects(type: "covart_service_price", first: 250) {
    nodes {
      name: field(key: "name") { value }
      current: field(key: "current_price") { value }
      anchor: field(key: "anchor_price") { value }
      special: field(key: "special_sale") { value }
      specialName: field(key: "special_sale_name") { value }
      active: field(key: "active") { value }
    }
  }
  workshop: metaobjects(type: "covart_workshop_product", first: 250) {
    nodes {
      name: field(key: "name") { value }
      sku: field(key: "sku") { value }
      brand: field(key: "brand") { value }
      unit: field(key: "unit") { value }
      current: field(key: "current_price") { value }
      anchor: field(key: "anchor_price") { value }
      special: field(key: "special_sale") { value }
      specialName: field(key: "special_sale_name") { value }
      barcode: field(key: "barcode") { value }
      ean: field(key: "ean_barcode") { value }
      net: field(key: "net_quantity") { value }
      availability: field(key: "availability") { value }
      active: field(key: "active") { value }
    }
  }
}
"""

# Identifier preparation runs before the public price-list generator. A code in
# Shopify is an internal identifier, not a registered GS1/EAN barcode.
IDENTIFIERS_QUERY = r"""
query CovartIdentifierAudit($after: String) {
  products(first: 250, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id title status
      anchor: metafield(namespace: "custom", key: "anchor_price") { value }
      variants(first: 250) {
        pageInfo { hasNextPage }
        nodes {
          id sku barcode
          anchor: metafield(namespace: "custom", key: "anchor_price") { value }
        }
      }
    }
  }
  workshop: metaobjects(type: "covart_workshop_product", first: 250) {
    pageInfo { hasNextPage }
    nodes {
      sku: field(key: "sku") { value }
      barcode: field(key: "barcode") { value }
    }
  }
  currentAppInstallation { accessScopes { handle } }
}
"""

ASSIGN_IDENTIFIERS_MUTATION = r"""
mutation CovartAssignIdentifiers($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(
    productId: $productId,
    variants: $variants,
    allowPartialUpdates: false
  ) {
    productVariants { id sku barcode }
    userErrors { field message }
  }
}
"""


def stop(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    raise SystemExit(1)

def money(value):
    if value is None:
        return None
    try:
        parsed = json.loads(value)
        if isinstance(parsed, dict) and "amount" in parsed:
            return float(parsed["amount"])
    except (json.JSONDecodeError, TypeError):
        pass
    return float(value)

def resolve_anchor(product, variant):
    """Variant override, otherwise explicitly entered product-wide base price."""
    raw = field(variant, "anchor", None)
    if raw is None or raw == "":
        raw = field(product, "anchor", None)
    try:
        value = money(raw)
        import math
        if value is not None and math.isfinite(value) and value >= 0:
            return value
    except (ValueError, TypeError, OverflowError):
        pass
    stop(f"Missing or invalid anchor price for '{product.get('title', '')}', "
         f"variant {variant.get('id', variant.get('sku', ''))}. "
         "Set custom.anchor_price on the variant or product in Shopify. "
         "Historical/reference prices must not be fabricated.")

def dec(value):
    if value is None:
        stop("Missing required monetary value")
    return f"{float(value):.2f}"

def field(node, name, default=""):
    part = node.get(name)
    if not part:
        return default
    return part.get("value", default)

def shopify_token():
    if CLIENT_ID and CLIENT_SECRET:
        payload = urllib.parse.urlencode({
            "grant_type": "client_credentials",
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"https://{SHOP}/admin/oauth/access_token",
            data=payload,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                token_data = json.load(response)
        except urllib.error.HTTPError as exc:
            stop(f"Shopify token request failed (HTTP {exc.code})")
        except Exception as exc:
            stop(f"Shopify token request failed ({type(exc).__name__})")
        access_token = token_data.get("access_token")
        if not access_token:
            stop("Shopify token response did not contain an access token")
        return access_token
    if TOKEN:
        return TOKEN
    stop("Configure SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET, or a legacy SHOPIFY_ADMIN_ACCESS_TOKEN")

def graphql(query=QUERY, variables=None, access_token=None):
    access_token = access_token or shopify_token()
    url = f"https://{SHOP}/admin/api/{API_VERSION}/graphql.json"
    payload = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "X-Shopify-Access-Token": access_token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        stop(f"Shopify request failed: {exc}")
    if result.get("errors"):
        stop("Shopify GraphQL returned errors: " + json.dumps(result["errors"], ensure_ascii=False))
    return result["data"]

def is_valid_schedule(now):
    if EVENT_NAME != "schedule" or SCHEDULE_CRON == "45 * * * *":
        return True
    offset = int(now.utcoffset().total_seconds() // 3600)
    valid_hours = {2: {"5", "8"}, 1: {"6", "9"}}
    cron_hour = SCHEDULE_CRON.split()[1] if len(SCHEDULE_CRON.split()) >= 2 else ""
    return cron_hour in valid_hours.get(offset, set())

def load_state():
    if not STATE_FILE.exists():
        return {"last_sequence": 0, "last_date": None, "last_publication": None}
    return json.loads(STATE_FILE.read_text(encoding="utf-8"))

def write_csv(path, header, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=header, delimiter=";", lineterminator="\r\n")
        writer.writeheader()
        writer.writerows(rows)

def xml_doc(root_name, attrs, item_name, header, rows):
    root = ET.Element(root_name, attrs)
    for row in rows:
        item = ET.SubElement(root, item_name)
        for key in header:
            child = ET.SubElement(item, key)
            child.text = str(row.get(key, ""))
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"

def validate_csv(path, expected_rows, header):
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f, delimiter=";"))
    if len(rows) != expected_rows:
        stop(f"{path}: expected {expected_rows} rows, got {len(rows)}")
    if not rows:
        stop(f"{path}: CSV contains no data rows")
    if list(rows[0].keys()) != header:
        stop(f"{path}: unexpected CSV header")

def validate_xml(path, item_name, expected_rows):
    tree = ET.parse(path)
    count = len(tree.getroot().findall(item_name))
    if count != expected_rows:
        stop(f"{path}: expected {expected_rows} XML items, got {count}")

def current_rows_match(datasets):
    try:
        manifest = json.loads((CURRENT / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("format_version") != FORMAT_VERSION:
            return False
        for key, expected in datasets.items():
            path = ROOT / manifest["files"][key]
            if path.parent != CURRENT:
                return False
            with path.open("r", encoding="utf-8-sig", newline="") as f:
                actual = list(csv.DictReader(f, delimiter=";"))
            # API ordering alone is not a price-list change; preserve duplicates.
            actual_rows = Counter(tuple(sorted(row.items())) for row in actual)
            expected_rows = Counter(tuple(sorted(row.items())) for row in expected)
            if actual_rows != expected_rows:
                return False
        return True
    except (OSError, KeyError, ValueError, csv.Error, json.JSONDecodeError):
        return False

def clean_current():
    CURRENT.mkdir(parents=True, exist_ok=True)
    for p in CURRENT.iterdir():
        if p.is_file() and p.suffix.lower() in {".csv", ".xml"}:
            p.unlink()



def ensure_identifiers(state):
    """Fill missing SKU/internal barcode only; NEVER invent historic anchor prices."""
    token = shopify_token()
    products = []
    used_skus = set()
    used_barcodes = set()
    last_number = int(state.get("last_barcode_number", 0))
    cursor = None
    scopes = set()

    while True:
        data = graphql(IDENTIFIERS_QUERY, {"after": cursor}, token)
        scopes = {scope["handle"] for scope in data["currentAppInstallation"]["accessScopes"]}
        workshop = data["workshop"]
        if workshop["pageInfo"]["hasNextPage"]:
            stop("Identifier audit: workshop metaobjects exceed the first 250; add pagination")
        for item in workshop["nodes"]:
            for key, target in (("sku", used_skus), ("barcode", used_barcodes)):
                value = (item.get(key) or {}).get("value")
                if value:
                    target.add(value.strip())

        page = data["products"]
        for product in page["nodes"]:
            if product["variants"]["pageInfo"]["hasNextPage"]:
                stop(f"Identifier audit: more than 250 variants in {product['title']}; add pagination")
            products.append(product)
            for variant in product["variants"]["nodes"]:
                for key, target in (("sku", used_skus), ("barcode", used_barcodes)):
                    value = variant.get(key)
                    if value:
                        target.add(value.strip())
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]

    # Reserve all previously issued COV serials, even on archived products.
    for code in used_barcodes:
        if code.startswith("COV") and code[3:].isdigit():
            last_number = max(last_number, int(code[3:]))

    updates = []
    for product in products:
        if product["status"] != "ACTIVE":
            continue
        pending = []
        for variant in product["variants"]["nodes"]:
            resolve_anchor(product, variant)
            item = {"id": variant["id"]}
            if not (variant.get("sku") or "").strip():
                # Stable collision-proof fallback, not a merchant-defined product code.
                candidate = "AUTO-" + variant["id"].rsplit("/", 1)[-1]
                if candidate in used_skus:
                    stop(f"Automatic SKU collision: {candidate}")
                item["inventoryItem"] = {"sku": candidate}
                used_skus.add(candidate)
            if not (variant.get("barcode") or "").strip():
                while True:
                    last_number += 1
                    candidate = f"COV{last_number:07d}"
                    if candidate not in used_barcodes:
                        break
                item["barcode"] = candidate
                used_barcodes.add(candidate)
            if len(item) > 1:
                pending.append(item)
        if pending:
            updates.append((product, pending))

    if updates and "write_products" not in scopes:
        stop(
            "Automatic SKU/barcode generation requires Shopify app scope "
            "'write_products'. Update Shopify app permissions used by GitHub Actions."
        )
    if "write_products" not in scopes:
        print("WARNING: Shopify GitHub app has no 'write_products' scope; "
              "automatic identifiers will need this permission for future products.")

    for product, pending in updates:
        data = graphql(ASSIGN_IDENTIFIERS_MUTATION, {
            "productId": product["id"], "variants": pending,
        }, token)["productVariantsBulkUpdate"]
        if data["userErrors"]:
            stop(
                f"Could not auto-fill identifiers for '{product['title']}': "
                + json.dumps(data["userErrors"], ensure_ascii=False)
            )
        returned = {v["id"]: v for v in data["productVariants"]}
        for item in pending:
            variant = returned.get(item["id"])
            if not variant:
                stop(f"Shopify did not confirm identifier update for {item['id']}")
            expected_sku = item.get("inventoryItem", {}).get("sku")
            if expected_sku and variant.get("sku") != expected_sku:
                stop(f"Shopify did not confirm SKU update for {item['id']}")
            expected_barcode = item.get("barcode")
            if expected_barcode and variant.get("barcode") != expected_barcode:
                stop(f"Shopify did not confirm barcode update for {item['id']}")
        print(f"Auto-filled identifiers for {len(pending)} variants in: {product['title']}")

    if last_number != int(state.get("last_barcode_number", 0)):
        state["last_barcode_number"] = last_number
        STATE_FILE.write_text(json.dumps(
            state, ensure_ascii=False, indent=2
        ) + "\n", encoding="utf-8")
    print(f"Identifier audit passed: {len(products)} products, "
          f"{sum(len(items) for _, items in updates)} updated variants")


def verify_unique_product_skus(products):
    """Prevent ambiguous machine-readable listings when SKUs overlap."""
    used = {}
    for row in products:
        sku = row.get("sifra", "").strip()
        if not sku:
            stop("Active product has no SKU in price list")
        if sku in used:
            stop(
                f"Duplicate active product SKU {sku!r} on '{row['naziv']}' "
                f"and '{used[sku]}'. Assign a distinct SKU in Shopify."
            )
        used[sku] = row["naziv"]


def main():
    now = datetime.now(TZ)
    if not is_valid_schedule(now):
        print(f"Skipping inactive DST schedule slot: {SCHEDULE_CRON}")
        return

    state = load_state()
    today = now.date().isoformat()
    ensure_identifiers(state)
    data = graphql()
    products = []
    for p in data["products"]["nodes"]:
        for v in p["variants"]["nodes"]:
            price = float(v["price"])
            compare = float(v["compareAtPrice"]) if v.get("compareAtPrice") is not None else None
            sale = compare is not None and compare > price
            anchor = resolve_anchor(p, v)
            if not v.get("sku") or not v.get("barcode") or anchor is None:
                stop(f"Missing SKU/barcode/anchor price for Shopify variant in product: {p['title']}")
            products.append({
                "naziv": p["title"],
                "sifra": v["sku"],
                "marka": p.get("vendor") or "Covart",
                "neto_kolicina": (v.get("net") or {}).get("value", ""),
                "jedinica_mjere": "kom",
                "maloprodajna_cijena": dec(price),
                "poseban_oblik_prodaje": "DA" if sale else "NE",
                "naziv_posebnog_oblika_prodaje": "Sniženje" if sale else "",
                "cijena_za_jedinicu_mjere": dec(price),
                "barkod": v["barcode"],
                "ean_barkod": (v.get("ean") or {}).get("value", ""),
                "bazna_cijena": dec(anchor),
            })

    # Every active product variant must be uniquely identifiable in machine data.
    verify_unique_product_skus(products)

    workshop_only = []
    for n in data["workshop"]["nodes"]:
        if field(n, "active") != "true":
            continue
        price = money(field(n, "current"))
        anchor = money(field(n, "anchor"))
        sale = field(n, "special") == "true"
        required = {
            "name": field(n, "name"), "sku": field(n, "sku"), "brand": field(n, "brand"),
            "unit": field(n, "unit"), "barcode": field(n, "barcode"),
            "availability": field(n, "availability"),
        }
        if any(not x for x in required.values()) or price is None or anchor is None:
            stop("Workshop-only metaobject is missing required data: " + json.dumps(required, ensure_ascii=False))
        workshop_only.append({
            "naziv": required["name"],
            "sifra": required["sku"],
            "marka": required["brand"],
            "neto_kolicina": field(n, "net"),
            "jedinica_mjere": required["unit"],
            "maloprodajna_cijena": dec(price),
            "poseban_oblik_prodaje": "DA" if sale else "NE",
            "naziv_posebnog_oblika_prodaje": field(n, "specialName") if sale else "",
            "cijena_za_jedinicu_mjere": dec(price),
            "barkod": required["barcode"],
            "ean_barkod": field(n, "ean"),
            "bazna_cijena": dec(anchor),
        })

    services = []
    for n in data["service"]["nodes"]:
        if field(n, "active") != "true":
            continue
        price = money(field(n, "current"))
        anchor = money(field(n, "anchor"))
        name = field(n, "name")
        sale = field(n, "special") == "true"
        if not name or price is None or anchor is None:
            stop("Service metaobject is missing required data")
        services.append({
            "naziv_usluge": name,
            "maloprodajna_cijena": dec(price),
            "poseban_oblik_prodaje": "DA" if sale else "NE",
            "naziv_posebnog_oblika_prodaje": field(n, "specialName") if sale else "",
            "bazna_cijena": dec(anchor),
        })

    if not products or not services:
        stop("Source returned an empty required dataset")

    workshop = products + workshop_only
    # Apply the same change-only rule to scheduled, manual and push runs.
    if current_rows_match({
        "webshop_csv": products,
        "workshop_csv": workshop,
        "services_csv": services,
    }):
        print("No relevant Shopify price-list changes; publication skipped.")
        return

    sequence = int(state.get("last_sequence", 0)) + 1
    seq = f"{sequence:06d}"
    iso = now.isoformat(timespec="seconds")

    # Timestamp is local Croatia time (YYYYMMDD_HHMM) and is immutable in archives.
    stamp = now.strftime("%Y%m%d_%H%M")
    names = publication_file_names(seq, stamp)

    clean_current()
    day_archive = ARCHIVE / today
    day_archive.mkdir(parents=True, exist_ok=True)

    current_paths = {k: CURRENT / v for k, v in names.items()}
    write_csv(current_paths["webshop_csv"], PRODUCT_HEADER, products)
    write_csv(current_paths["workshop_csv"], PRODUCT_HEADER, workshop)
    write_csv(current_paths["services_csv"], SERVICE_HEADER, services)

    common = {
        "trgovac": "Covart, obrt za proizvodnju i usluge",
        "matični_broj_obrta": COVART_MBO,
        "adresa": "Jarčec 2, 10297 Igrišće",
        "broj_pohrane": seq,
        "datum_vrijeme": iso,
        "valuta": "EUR",
    }
    current_paths["webshop_xml"].write_text(xml_doc(
        "cjenik_proizvoda", {**common, "objekt": "Webshop", "oznaka_objekta": "WEB01"},
        "proizvod", PRODUCT_HEADER, products), encoding="utf-8")
    current_paths["workshop_xml"].write_text(xml_doc(
        "cjenik_proizvoda", {**common, "objekt": "Pokretni poslovni prostor", "oznaka_objekta": "PPP01"},
        "proizvod", PRODUCT_HEADER, workshop), encoding="utf-8")
    current_paths["services_xml"].write_text(xml_doc(
        "cjenik_usluga", {**common, "objekt": "Uslužni objekt", "oznaka_objekta": "USL01"},
        "usluga", SERVICE_HEADER, services), encoding="utf-8")

    validate_csv(current_paths["webshop_csv"], len(products), PRODUCT_HEADER)
    validate_csv(current_paths["workshop_csv"], len(workshop), PRODUCT_HEADER)
    validate_csv(current_paths["services_csv"], len(services), SERVICE_HEADER)
    validate_xml(current_paths["webshop_xml"], "proizvod", len(products))
    validate_xml(current_paths["workshop_xml"], "proizvod", len(workshop))
    validate_xml(current_paths["services_xml"], "usluga", len(services))

    # Current stable URL targets update atomically with each committed publication.
    for key, stable_name in STABLE_NAMES.items():
        shutil.copy2(current_paths[key], CURRENT / stable_name)

    # Do not modify or remove past price-list publications.
    for p in current_paths.values():
        shutil.copy2(p, day_archive / p.name)

    manifest = {
        "merchant": "Covart, obrt za proizvodnju i usluge",
        "matični_broj_obrta": COVART_MBO,
        "format_version": FORMAT_VERSION,
        "published_at": iso,
        "storage_sequence": seq,
        "currency": "EUR",
        "files": {k: f"current/{v}" for k, v in names.items()},
        "stable_files": {k: f"current/{v}" for k, v in STABLE_NAMES.items()},
        "counts": {
            "webshop_products": len(products),
            "workshop_products": len(workshop),
            "services_and_delivery": len(services),
        },
    }
    (CURRENT / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    STATE_FILE.write_text(json.dumps({
        "last_sequence": sequence,
        "last_date": today,
        "last_publication": iso,
        "counts": manifest["counts"],
        "last_barcode_number": state.get("last_barcode_number", 0),
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # Keep all previous published CSV/XML archives for audit and price history.
    print(json.dumps(manifest, ensure_ascii=False))

if __name__ == "__main__":
    main()
