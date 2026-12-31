"""Price catalogue: downloads the shared price files, indexes them for search,
works out how fresh each store really is, and matches products between stores."""
import gzip, json, os, re, sqlite3, urllib.request
from datetime import date, timedelta

STORES = ("woolworths", "coles", "aldi")
SOURCE = "https://raw.githubusercontent.com/plentysoftware/restock-prices/main/"
AGENT = "GroceriesHomeAssistant/0.1 (personal use)"
OWN = {"woolworths", "woolworth", "essentials", "essential", "macro", "coles", "cole", "homebrand"}
STOP = {"the", "and", "with", "of", "pack", "each", "approx", "in", "a", "x", "per", "bottle", "pk", "for", "fresh"}
SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*(kg|g|ml|l|litres?|pack|pk|ea|each)\b", re.I)


def fetch(url, headers=None, timeout=60, data=None, method=None):
    req = urllib.request.Request(url, headers={"User-Agent": AGENT, **(headers or {})}, data=data, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def bar_key(code):
    """One key for the same product's 8, 12, 13 and 14 digit codes. None if not a valid barcode."""
    d = re.sub(r"\D", "", str(code or ""))
    if len(d) not in (8, 12, 13, 14):
        return None
    d = d.zfill(14)
    total = sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(d[:13]))
    if (10 - total % 10) % 10 != int(d[13]) or not d.strip("0"):
        return None
    if d.startswith(("02", "002")):  # store-packed meat, deli, fruit: the price or weight is inside the code
        return "S" + d.lstrip("0")[:7]
    return d[1:13]


def norm(s):
    s = SIZE.sub(lambda m: f" {m[1]}{m[2].lower()} ", (s or "").lower().replace("'", "").replace("’", ""))
    return re.sub(r"[^a-z0-9.%]+", " ", s).strip()


def stem(t):
    return t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t


def words(s):
    return [stem(t) for t in norm(s).split() if t not in STOP and not re.fullmatch(r"[\d.]+(kg|g|ml|l|litres?|pack|pk|ea|each)?", t)]


def unit_price(price, qty, unit):
    if not qty or not unit:
        return None, None
    if unit in ("g", "ml"):
        return price * 100 / qty, "100 " + ("g" if unit == "g" else "mL")
    return price / qty, "each"


def usual(hist, end):
    """Typical price over the six months to `end`: at least 60% of days were at or below it,
    so a short sale never becomes the "usual" price."""
    if (end - date.fromisoformat(hist[-1][0])).days >= 42:
        return hist[-1][1]  # held for six weeks: that's the normal price now, not a sale
    start, days = (end - timedelta(182)).isoformat(), {}
    for i, (d, p) in enumerate(hist):
        upto = min(hist[i + 1][0] if i + 1 < len(hist) else end.isoformat(), end.isoformat())
        n = (date.fromisoformat(upto) - date.fromisoformat(max(d, start))).days
        if n > 0:
            days[p] = days.get(p, 0) + n
    if not days:
        return hist[-1][1]
    left = 0.6 * sum(days.values())
    for p in sorted(days):
        left -= days[p]
        if left <= 0:
            return p
    return max(days)


def freshness(changes, products, asof):
    """Changes per day -> (is stale, date prices were last updated in bulk)."""
    def week(end):
        return sum(changes.get((end - timedelta(i)).isoformat(), 0) for i in range(8))
    base = sorted(week(asof - timedelta(i)) for i in range(0, 91, 7))
    typical = base[int(len(base) * 0.75)]
    if typical < max(10, products * 0.005):
        return True, None
    for i in range(0, 120):
        if week(asof - timedelta(i)) >= typical * 0.25:
            # the last busy day in that week, not the end of the window
            wk = [(changes.get((asof - timedelta(i + j)).isoformat(), 0), asof - timedelta(i + j)) for j in range(8)]
            top = max(c for c, _ in wk)
            return i > 2, max(d for c, d in wk if c >= top * 0.25).isoformat()
    return True, None


def load(folder, store, name):
    with gzip.open(os.path.join(folder, name.format(store))) as f:
        return json.load(f)


def download(folder, state):
    """Fetch new files if the published date moved. Returns the index, or None if nothing new."""
    index = json.loads(fetch(SOURCE + "window/index.json"))
    mark = index.get("updated")
    if mark and mark == state:
        return None
    os.makedirs(folder, exist_ok=True)
    for s in STORES:
        for n in (f"{s}.json.gz", f"{s}-details.json.gz"):
            raw = fetch(SOURCE + "latest/" + n, timeout=180)
            with open(os.path.join(folder, n), "wb") as f:
                f.write(raw)
    return index


def build(folder, index, path):
    tmp = path + ".new"
    for x in (tmp, tmp + "-journal"):
        if os.path.exists(x):
            os.remove(x)
    db = sqlite3.connect(tmp)
    db.executescript("""
      PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
      CREATE TABLE p(id TEXT PRIMARY KEY, store TEXT, name TEXT, brand TEXT, size TEXT, qty REAL, unit TEXT,
        bar TEXT, price REAL, special INT, member INT, promo TEXT, since TEXT, seen TEXT, usual REAL, low REAL,
        high REAL, first TEXT, hist TEXT, url TEXT, img TEXT, own INT, w TEXT);
      CREATE VIRTUAL TABLE f USING fts5(t, tokenize='porter unicode61 remove_diacritics 2');
      CREATE TABLE meta(store TEXT PRIMARY KEY, products INT, asof TEXT, stale INT, moved TEXT);
      CREATE TABLE info(k TEXT PRIMARY KEY, v TEXT);
    """)
    known, n = set(), 0
    for s in STORES:
        products = load(folder, s, "{}.json.gz")["tables"]["products"]
        details = load(folder, s, "{}-details.json.gz").get("products", {})
        asof = date.fromisoformat(index["shops"][s]["to"])
        changes = {}
        for x in products:
            raw = sorted((h["date"], h["price"], h) for h in x["prices"] if h.get("price"))
            if not raw:
                continue
            hist = []
            for d, pr, _ in raw:
                if not hist or hist[-1][1] != pr:
                    if hist:
                        changes[d] = changes.get(d, 0) + 1
                    hist.append([d, pr])
            last, price = raw[-1][2], raw[-1][1]
            brand = (x.get("brand") or "").strip()
            name = x["name"].strip()
            if s == "aldi" and brand and brand.lower() not in name.lower():
                name = f"{brand.title()} {name}"
            size = x.get("size") or ""
            if (not size or s == "aldi") and x.get("qty"):
                q, u = x["qty"], x.get("qty_unit")
                size = f"{q / 1000:g}{'kg' if u == 'g' else 'L'}" if u in ("g", "ml") and q >= 1000 else f"{q:g}{ {'g': 'g', 'ml': 'mL'}.get(u, ' pack')}"
            b0 = (words(brand) or [""])[0]
            if s != "aldi":
                known.add(b0)
                own = int(bool(OWN & set(norm(name).split()[:2])) or b0 in OWN)
            else:
                own = int(not b0 or b0 not in known)
            w = words(x["name"] if own else name)
            w = [t for t in w if t not in OWN]
            det = details.get(x["id"], {})
            n += 1
            url = det.get("url") or ""
            img = x.get("image_url") or ""
            db.execute("INSERT OR IGNORE INTO p(rowid,id,store,name,brand,size,qty,unit,bar,price,special,member,promo,since,seen,usual,low,high,first,hist,url,img,own,w)"
                       " VALUES(" + ",".join("?" * 24) + ")",
                       (n, x["id"], s, name, brand, size, x.get("qty"), x.get("qty_unit"), bar_key(x.get("barcode")), price,
                        int(bool(last.get("is_special"))), int(bool(last.get("member_only"))), last.get("promo"),
                        hist[-1][0], raw[-1][0], hist[-1][1], min(h[1] for h in hist), max(h[1] for h in hist),
                        hist[0][0], json.dumps(hist), url if url.startswith("https://") else "", img if img.startswith("https://") else "",
                        own, " ".join(dict.fromkeys(w))))
            db.execute("INSERT INTO f(rowid,t) VALUES(?,?)", (n, norm(f"{name} {size}") + " " + " ".join(m.replace("-", "").lower() for m in re.findall(r"\w+-\w+", name))))
        stale, moved = freshness(changes, len(products), asof)
        end = date.fromisoformat(moved) if stale and moved else asof  # don't count days nobody was checking
        db.executemany("UPDATE p SET usual=? WHERE rowid=?",
                       [(usual(json.loads(h), end), i) for i, h in db.execute("SELECT rowid, hist FROM p WHERE store=?", (s,)).fetchall()])
        db.execute("INSERT INTO meta VALUES(?,?,?,?,?)", (s, len(products), asof.isoformat(), int(stale), moved))
    db.execute("INSERT INTO info VALUES('updated',?)", (index.get("updated"),))
    db.execute("CREATE INDEX pb ON p(bar)")
    db.commit()
    db.close()
    os.replace(tmp, path)


def fts(tokens, op):
    toks = [t.replace('"', "") for t in tokens if t]
    return op.join(f'"{t}"' + ("*" if i == len(toks) - 1 and len(t) > 2 else "") for i, t in enumerate(toks))


def search(db, q, store=None, limit=60):
    toks = norm(q).split()
    if not toks:
        return []
    where, args = ("AND p.store=?", [store]) if store in STORES else ("", [])
    sql = f"SELECT p.* FROM f JOIN p ON p.rowid=f.rowid WHERE f MATCH ? {where} LIMIT 4000"
    rows = db.execute(sql, [fts(toks, " AND ")] + args).fetchall()
    if not rows and len(toks) > 1:
        rows = db.execute(sql, [fts(toks, " OR ")] + args).fetchall()
    want = set(words(q))
    sized = [t for t in toks if SIZE.fullmatch(t)]

    def score(r):
        w = words(r["name"])
        hit = sum(1 for t in want if t in w)
        s = 2 * hit / max(1, len(want)) + hit / max(1, len(w)) + 0.3 * r["own"]
        if w and w[-1] in want:
            s += 1.2
        text = norm(f"{r['name']} {r['size']}").split()
        return s + sum(0.6 for t in sized if t in text)
    return sorted(rows, key=lambda r: (-score(r), r["price"]))[:limit]


def similar(db, r, per=4):
    """Likely matches for product r at the other stores, best first."""
    a = set((r["w"] or "").split())
    out = {s: [] for s in STORES if s != r["store"]}
    if not a:
        return out
    rows = db.execute("SELECT p.* FROM f JOIN p ON p.rowid=f.rowid WHERE f MATCH ? AND p.store<>? LIMIT 9000",
                      [" OR ".join(f'"{t}"' for t in a), r["store"]]).fetchall()
    for x in rows:
        b = set((x["w"] or "").split())
        if not a & b:
            continue
        s = 2 * len(a & b) / (len(a) + len(b))
        if r["qty"] and x["qty"] and r["unit"] == x["unit"]:
            k = min(r["qty"], x["qty"]) / max(r["qty"], x["qty"])
            s += 0.25 if k > 0.94 else 0.05 if k > 0.6 else -0.25
        elif r["qty"] or x["qty"]:
            s -= 0.05
        s += 0.12 if r["own"] and x["own"] else 0
        if r["bar"] and r["bar"] == x["bar"]:
            s = 3
        if s >= 0.62:
            out[x["store"]].append((s, x))
    return {k: [x for _, x in sorted(v, key=lambda t: (-t[0], t[1]["price"]))[:per]] for k, v in out.items()}
