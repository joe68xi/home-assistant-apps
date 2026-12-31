"""Groceries: a small Home Assistant app. Standard library only."""
import json, math, os, re, sqlite3, threading, time, traceback, urllib.error, urllib.parse
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import prices as P

DATA = os.environ.get("DATA_DIR", "/data")
HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG, APP = os.path.join(DATA, "catalog.db"), os.path.join(DATA, "app.db")
with open(os.path.join(HERE, "config.yaml")) as f:  # the one place the version number is written
    VERSION = re.search(r'^version:\s*"?([\w.-]+)', f.read(), re.M)[1]
DEV = os.environ.get("DEV") == "1"
HA = os.environ.get("HA_URL", "http://supervisor/core/api")
WG = os.environ.get("WG_URL", "https://api.whichgrocer.com/v2")
OFF = os.environ.get("OFF_URL", "https://world.openfoodfacts.org/api/v2/product/")
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
SINCE = None  # when this version first ran, in seconds
LOCK = threading.RLock()
STATUS = {"loading": False, "error": None, "ha_error": None, "ha_at": None}
SYNC = threading.Event()
NAMES = {"woolworths": "Woolworths", "coles": "Coles", "aldi": "ALDI"}
LIVE_STORES = ("woolworths", "coles")
TABLES = ("items", "links", "barcodes", "list", "manual", "live", "settings", "log")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items(id INTEGER PRIMARY KEY, name TEXT NOT NULL, stock REAL DEFAULT 0, min REAL DEFAULT 0,
  target REAL, fav INT DEFAULT 0, lock TEXT, ref_qty REAL, ref_unit TEXT, img TEXT, created TEXT);
CREATE TABLE IF NOT EXISTS links(item_id INT, product_id TEXT, PRIMARY KEY(item_id, product_id));
CREATE TABLE IF NOT EXISTS barcodes(key TEXT PRIMARY KEY, item_id INT);
CREATE TABLE IF NOT EXISTS list(item_id INTEGER PRIMARY KEY, qty REAL, ticked INT DEFAULT 0, auto INT DEFAULT 0, store TEXT, added TEXT);
CREATE TABLE IF NOT EXISTS manual(item_id INT, store TEXT, price REAL, at TEXT, PRIMARY KEY(item_id, store));
CREATE TABLE IF NOT EXISTS live(product_id TEXT, at TEXT, price REAL, special INT, stock INT, source TEXT, PRIMARY KEY(product_id, at));
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY, at TEXT, item_id INT, delta REAL, was REAL, list_was TEXT, undone INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS ha(store TEXT, item_id INT, summary TEXT, ticked INT, PRIMARY KEY(store, item_id));
"""


class Oops(Exception):
    """A problem to show the person, in plain words."""


def app():
    db = sqlite3.connect(APP, timeout=20)
    db.row_factory = sqlite3.Row
    return db


def catalog():
    if not os.path.exists(CATALOG):
        return None
    db = sqlite3.connect(f"file:{CATALOG}?mode=ro", uri=True, timeout=20)
    db.row_factory = sqlite3.Row
    return db


def today():
    return date.today().isoformat()


def options():
    try:
        with open(os.path.join(DATA, "options.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def setting(db, k, default=None):
    r = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else default


def save(db, k, v):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, json.dumps(v)))


# ---------- prices ----------

def product(r, live=None, stale=None):
    """A catalogue row as the screens need it, with any newer price laid over it."""
    p = {k: r[k] for k in ("id", "store", "name", "brand", "size", "qty", "unit", "price", "promo", "since", "usual", "low", "high", "url", "img")}
    p.update(special=bool(r["special"]), member=bool(r["member"]), source="shared", at=r["seen"], out=False)
    asof = (stale or {}).get(r["store"])
    p["old"] = bool(asof and r["seen"] < (date.fromisoformat(asof["asof"]) - timedelta(8)).isoformat())
    p["est"] = False
    if asof:
        p["at"] = max(r["seen"], asof["moved"] or r["seen"])
    if live and live["at"][:10] >= r["seen"]:
        p.update(price=live["price"], special=bool(live["special"]), promo=None, member=False, source=live["source"],
                 at=live["at"][:10], since=live["at"][:10], out=live["stock"] == 0)
        p["old"] = live["at"][:10] < (date.today() - timedelta(8)).isoformat()
    if p["old"] and p["source"] == "shared" and p["price"] < p["usual"]:
        p.update(price=p["usual"], est=True, special=False)  # a sale this old has very likely ended
    p["each"], p["per"] = P.unit_price(p["price"], p["qty"], p["unit"])
    return p


def stale_stores(cat):
    return {r["store"]: dict(r) for r in cat.execute("SELECT * FROM meta WHERE stale=1")} if cat else {}


def live_prices(db, ids=None):
    rows = db.execute("SELECT * FROM live ORDER BY at").fetchall()
    return {r["product_id"]: r for r in rows if ids is None or r["product_id"] in ids}


def products(db, cat, ids):
    ids = list(ids)
    if not cat or not ids:
        return {}
    live, stale, out = live_prices(db, set(ids)), stale_stores(cat), {}
    for i in range(0, len(ids), 400):
        part = ids[i:i + 400]
        for r in cat.execute(f"SELECT * FROM p WHERE id IN ({','.join('?' * len(part))})", part):
            out[r["id"]] = product(r, live.get(r["id"]), stale)
    return out


def packs(item, prod, qty):
    """How many of this pack cover what the item needs (2 x 1 L does the job of 1 x 2 L)."""
    if item["ref_qty"] and prod["qty"] and item["ref_unit"] == prod["unit"]:
        return max(1, math.ceil(item["ref_qty"] * qty / prod["qty"] - 0.12))
    return max(1, math.ceil(qty))


def choices(item, links, manual, qty):
    """Cheapest way to buy this item at each store: {store: {...}}"""
    out = {}
    for p in links:
        if p["out"]:
            continue
        n = packs(item, p, qty)
        c = {"store": p["store"], "product": p["id"], "name": p["name"], "size": p["size"], "price": p["price"], "packs": n,
             "total": round(n * p["price"], 2), "old": p["old"], "est": p["est"], "at": p["at"], "url": p["url"]}
        if p["store"] not in out or c["total"] < out[p["store"]]["total"]:
            out[p["store"]] = c
    for m in manual:
        out[m["store"]] = {"store": m["store"], "product": None, "name": item["name"], "size": "", "price": m["price"],
                           "packs": max(1, math.ceil(qty)), "total": round(max(1, math.ceil(qty)) * m["price"], 2), "old": False, "est": False, "at": m["at"], "url": ""}
    return out


def plan(rows, shops):
    """Give every item its cheapest store, then price up the one- and two-store alternatives."""
    main = [s for s in P.STORES if s in shops]

    def pick(opts, allowed, prefer=()):
        ok = [o for s, o in opts.items() if s in allowed or s not in P.STORES]
        return min(ok, key=lambda o: (o["total"], -prefer.count(o["store"]) if prefer else 0), default=None)

    first = [pick(r["options"], main) for r in rows]
    prefer = [c["store"] for c in first if c]
    for r in rows:
        c = r["options"].get(r["lock"]) if r["lock"] else None
        if r["ticked"] and r["store"] in r["options"]:
            c = r["options"][r["store"]]
        c = c or pick(r["options"], main, prefer)
        r["choice"] = c
        r["at"] = c["store"] if c else (r["lock"] or "any")
    todo = [r for r in rows if r["options"] and not r["ticked"]]
    bought = sum(r["choice"]["total"] for r in rows if r["ticked"] and r["choice"])
    out = []
    for mask in range(1, 2 ** len(P.STORES)):  # every combination, so switching stores is an informed choice
        use = [s for i, s in enumerate(P.STORES) if mask >> i & 1]
        cs = [(r, (r["options"].get(r["lock"]) if r["lock"] in use or (r["lock"] and r["lock"] not in P.STORES) else None) or pick(r["options"], use)) for r in todo]
        got = [c for _, c in cs if c]
        used = {c["store"] for c in got if c["store"] in P.STORES}
        if used != set(use):
            continue
        out.append({"stores": use, "total": round(bought + sum(c["total"] for c in got), 2), "missing": [r["name"] for r, c in cs if not c],
                    "old": any(c["old"] for c in got)})
    out.sort(key=lambda s: (len(s["missing"]), s["total"], len(s["stores"])))
    return out


def everything():
    db, cat = app(), catalog()
    try:
        items = [dict(r) for r in db.execute("SELECT * FROM items ORDER BY name COLLATE NOCASE")]
        links, manual, codes = {}, {}, {}
        allp = products(db, cat, {r[0] for r in db.execute("SELECT DISTINCT product_id FROM links")})
        for r in db.execute("SELECT * FROM links"):
            if r["product_id"] in allp:
                links.setdefault(r["item_id"], []).append(allp[r["product_id"]])
        for r in db.execute("SELECT * FROM manual"):
            manual.setdefault(r["item_id"], []).append(dict(r))
        for r in db.execute("SELECT * FROM barcodes"):
            codes[r["item_id"]] = codes.get(r["item_id"], 0) + 1
        lst = {r["item_id"]: dict(r) for r in db.execute("SELECT * FROM list")}
        shops = setting(db, "shops", list(P.STORES))
        rows = []
        for it in items:
            it["products"] = links.get(it["id"], [])
            it["manual"] = manual.get(it["id"], [])
            it["codes"] = codes.get(it["id"], 0)
            opts = choices(it, it["products"], it["manual"], 1)
            it["best"] = min(opts.values(), key=lambda o: o["total"], default=None)
            it["hit"] = bool(it["target"] and it["best"] and it["best"]["total"] <= it["target"])
            if it["id"] in lst:
                l = lst[it["id"]]
                rows.append({**{k: it[k] for k in ("id", "name", "lock", "img", "hit")}, **l,
                             "options": choices(it, it["products"], it["manual"], l["qty"])})
        plans = plan(rows, shops)
        meta = {r["store"]: dict(r) for r in cat.execute("SELECT * FROM meta")} if cat else {}
        last = db.execute("SELECT log.*, items.name FROM log JOIN items ON items.id=log.item_id WHERE undone=0 ORDER BY log.id DESC LIMIT 1").fetchone()
        return {"version": VERSION, "since": SINCE, "items": items, "list": rows, "plans": plans, "shops": shops, "meta": meta, "status": STATUS,
                "key": bool(options().get("whichgrocer_api_key")), "credits": setting(db, "credits"), "live_at": setting(db, "live_at"),
                "ha": {"on": bool(TOKEN), "lists": setting(db, "ha_lists", {})}, "last": dict(last) if last else None, "today": today()}
    finally:
        db.close()
        if cat:
            cat.close()


# ---------- changes ----------

def need(db, item_id):
    r = db.execute("SELECT * FROM items WHERE id=?", (item_id,)).fetchone()
    if not r:
        raise Oops("That item has been deleted. Pull down or reopen the page to refresh.")
    return r


def num(v, lo=0, hi=99999):
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise Oops("Enter a number.")
    if not (lo <= v <= hi) or math.isnan(v):
        raise Oops(f"Enter a number from {lo:g} to {hi:g}.")
    return v


def find_product(pid):
    cat = catalog()
    if not cat:
        raise Oops("Prices are still downloading. Try again in a minute.")
    try:
        r = cat.execute("SELECT * FROM p WHERE id=?", (pid,)).fetchone()
    finally:
        cat.close()
    if not r:
        raise Oops("That product is no longer in the price list.")
    return r


def tidy(r):
    size = (r["size"] or "").strip()
    return r["name"] if not size or P.norm(size) in P.norm(r["name"]) or P.norm(size).replace(" ", "") in P.norm(r["name"]) else f"{r['name']} {size}"


def new_item(db, name, r=None):
    name = re.sub(r"\s+", " ", str(name or "")).strip()[:120]
    if not name:
        raise Oops("Give the item a name.")
    c = db.execute("INSERT INTO items(name, ref_qty, ref_unit, img, created) VALUES(?,?,?,?,?)",
                   (name, r["qty"] if r else None, r["unit"] if r else None, r["img"] if r else None, today()))
    if r:
        link(db, c.lastrowid, r)
    return c.lastrowid


def link(db, item_id, r):
    it = need(db, item_id)
    db.execute("INSERT OR IGNORE INTO links VALUES(?,?)", (item_id, r["id"]))
    if not it["ref_qty"] and r["qty"]:
        db.execute("UPDATE items SET ref_qty=?, ref_unit=? WHERE id=?", (r["qty"], r["unit"], item_id))
    if not it["img"] and r["img"]:
        db.execute("UPDATE items SET img=? WHERE id=?", (r["img"], item_id))
    if r["bar"]:
        db.execute("INSERT OR IGNORE INTO barcodes VALUES(?,?)", (r["bar"], item_id))


def item_for(db, body):
    """The household item meant by a request: an id, a product, or just a name."""
    if body.get("item_id"):
        return need(db, body["item_id"])["id"]
    if body.get("product_id"):
        r = db.execute("SELECT item_id FROM links WHERE product_id=?", (body["product_id"],)).fetchone()
        if r:
            return r[0]
        p = find_product(body["product_id"])
        return new_item(db, tidy(p), p)
    r = db.execute("SELECT id FROM items WHERE name=? COLLATE NOCASE", (str(body.get("name", "")).strip(),)).fetchone()
    return r[0] if r else new_item(db, body.get("name"))


def restock(db, item_id):
    """Keep the automatic part of the list in step with stock levels."""
    it = need(db, item_id)
    l = db.execute("SELECT * FROM list WHERE item_id=?", (item_id,)).fetchone()
    short = math.ceil(it["min"] - it["stock"]) if it["min"] else 0
    if short > 0 and not l:
        db.execute("INSERT INTO list(item_id, qty, auto, added) VALUES(?,?,1,?)", (item_id, short, today()))
    elif l and l["auto"] and not l["ticked"]:
        if short > 0:
            db.execute("UPDATE list SET qty=? WHERE item_id=?", (short, item_id))
        else:
            db.execute("DELETE FROM list WHERE item_id=?", (item_id,))


def move_stock(db, item_id, delta, bought=False):
    it = need(db, item_id)
    l = db.execute("SELECT * FROM list WHERE item_id=?", (item_id,)).fetchone()
    db.execute("INSERT INTO log(at, item_id, delta, was, list_was) VALUES(?,?,?,?,?)",
               (datetime.now().isoformat(timespec="seconds"), item_id, delta, it["stock"], json.dumps(dict(l)) if l else None))
    db.execute("UPDATE items SET stock=? WHERE id=?", (max(0, it["stock"] + delta), item_id))
    if bought and l:
        if l["qty"] - delta <= 0:
            db.execute("DELETE FROM list WHERE item_id=?", (item_id,))
        elif l["ticked"] or not l["auto"]:
            db.execute("UPDATE list SET qty=? WHERE item_id=?", (l["qty"] - delta, item_id))
    restock(db, item_id)


def lookup(code):
    """Ask Open Food Facts what a barcode is. Only the barcode is sent."""
    digits = re.sub(r"\D", "", code)
    try:
        j = json.loads(P.fetch(f"{OFF}{digits}.json?fields=product_name,brands,quantity", timeout=8))
        x = j.get("product") or {}
        name = " ".join(str(t) for t in ((x.get("brands") or "").split(",")[0], x.get("product_name") or "") if t).strip()
        return {"name": name, "size": x.get("quantity") or ""} if name else None
    except Exception:
        return None


def do_scan(body):
    code, mode = str(body.get("code", "")), body.get("mode", "add")
    key = P.bar_key(code)
    if not key:
        raise Oops("That isn't a grocery barcode. Try scanning it again.")
    with LOCK:
        db = app()
        try:
            r = db.execute("SELECT item_id FROM barcodes JOIN items ON items.id=item_id WHERE key=?", (key,)).fetchone()
            item_id, fresh = (r[0] if r else None), False
            if not item_id:
                cat = catalog()
                hits = cat.execute("SELECT * FROM p WHERE bar=? ORDER BY length(name)", (key,)).fetchall() if cat else []
                if cat:
                    cat.close()
                if hits:
                    have = db.execute(f"SELECT item_id FROM links WHERE product_id IN ({','.join('?' * len(hits))})", [h["id"] for h in hits]).fetchone()
                    if have:
                        item_id = have[0]
                    else:
                        item_id, fresh = new_item(db, tidy(hits[0]), hits[0]), True
                    stores = {}
                    for h in hits:
                        if h["store"] not in stores:
                            stores[h["store"]] = 1
                            link(db, item_id, h)
            if item_id:
                return scanned(db, item_id, mode, fresh)
        finally:
            db.close()
    guess, cat, sugg = lookup(code), catalog(), []
    if guess and cat:
        db = app()
        try:
            live, stale = live_prices(db), stale_stores(cat)
            sugg = [product(x, live.get(x["id"]), stale) for x in P.search(cat, f"{guess['name']} {guess['size']}", limit=12)]
        finally:
            db.close()
    if cat:
        cat.close()
    return {"status": "unknown", "code": re.sub(r"\D", "", code), "guess": guess, "suggestions": sugg, "packed": key.startswith("S")}


def scanned(db, item_id, mode, fresh=False):
    if mode == "add":
        move_stock(db, item_id, 1, bought=True)
    elif mode == "used":
        move_stock(db, item_id, -1)
    elif mode == "list":
        it, l = need(db, item_id), db.execute("SELECT * FROM list WHERE item_id=?", (item_id,)).fetchone()
        db.execute("INSERT INTO log(at, item_id, delta, was, list_was) VALUES(?,?,0,?,?)",
                   (datetime.now().isoformat(timespec="seconds"), item_id, it["stock"], json.dumps(dict(l)) if l else None))
        db.execute("INSERT INTO list(item_id, qty, added) VALUES(?,1,?) ON CONFLICT(item_id) DO UPDATE SET qty=qty+1, auto=0, ticked=0", (item_id, today()))
    db.commit()
    SYNC.set()
    it = need(db, item_id)
    return {"status": "ok", "item_id": item_id, "name": it["name"], "stock": it["stock"], "min": it["min"], "new": fresh, "mode": mode,
            "listed": bool(db.execute("SELECT 1 FROM list WHERE item_id=?", (item_id,)).fetchone())}


def act(name, b):
    with LOCK:
        db = app()
        try:
            out = change(db, name, b) or {}
            db.commit()
        finally:
            db.close()
    SYNC.set()
    return out


def change(db, name, b):
    if name == "item":
        r = find_product(b["product_id"]) if b.get("product_id") else None
        return {"item_id": item_for(db, b) if r else new_item(db, b.get("name"))}
    if name == "item/update":
        it = need(db, b.get("item_id"))
        if "name" in b:
            n = str(b["name"]).strip()[:120]
            if not n:
                raise Oops("Give the item a name.")
            db.execute("UPDATE items SET name=? WHERE id=?", (n, it["id"]))
        if "min" in b:
            db.execute("UPDATE items SET min=? WHERE id=?", (num(b["min"] or 0, 0, 999), it["id"]))
        if "target" in b:
            db.execute("UPDATE items SET target=? WHERE id=?", (num(b["target"], 0.01) if b["target"] not in (None, "") else None, it["id"]))
        if "fav" in b:
            db.execute("UPDATE items SET fav=? WHERE id=?", (int(bool(b["fav"])), it["id"]))
        if "lock" in b:
            db.execute("UPDATE items SET lock=? WHERE id=?", (b["lock"] or None, it["id"]))
        if "stock" in b:
            move_stock(db, it["id"], num(b["stock"], 0, 9999) - it["stock"])
        restock(db, it["id"])
    elif name == "item/delete":
        it = need(db, b.get("item_id"))
        gone = {"items": [dict(it)]}
        for t in ("links", "barcodes", "list", "manual", "log"):
            gone[t] = [dict(r) for r in db.execute(f"SELECT * FROM {t} WHERE item_id=?", (it["id"],))]
            db.execute(f"DELETE FROM {t} WHERE item_id=?", (it["id"],))
        db.execute("DELETE FROM items WHERE id=?", (it["id"],))
        save(db, "deleted", gone)
    elif name == "item/undelete":
        put(db, setting(db, "deleted", {}))
        save(db, "deleted", {})
    elif name == "link":
        it = need(db, b.get("item_id"))
        for pid in b.get("product_ids") or [b.get("product_id")]:
            link(db, it["id"], find_product(pid))
    elif name == "unlink":
        db.execute("DELETE FROM links WHERE item_id=? AND product_id=?", (b.get("item_id"), b.get("product_id")))
    elif name == "list/add":
        i, q = item_for(db, b), num(b.get("qty", 1), 0.1, 999)
        db.execute("INSERT INTO list(item_id, qty, added) VALUES(?,?,?) ON CONFLICT(item_id) DO UPDATE SET qty=CASE WHEN ticked THEN ? ELSE qty+? END, auto=0, ticked=0",
                   (i, q, today(), q, q))
        return {"item_id": i}
    elif name == "list/set":
        i = need(db, b.get("item_id"))["id"]
        if "qty" in b:
            q = num(b["qty"], 0, 999)
            if q == 0:
                db.execute("DELETE FROM list WHERE item_id=?", (i,))
            else:
                db.execute("UPDATE list SET qty=?, auto=0 WHERE item_id=?", (q, i))
        if "ticked" in b:
            db.execute("UPDATE list SET ticked=?, store=? WHERE item_id=?", (int(bool(b["ticked"])), b.get("store") if b["ticked"] else None, i))
    elif name == "list/remove":  # one item, or the whole list when no item is named
        rows = [dict(x) for x in db.execute("SELECT * FROM list" + (" WHERE item_id=?" if b.get("item_id") else ""), [b["item_id"]] if b.get("item_id") else [])]
        save(db, "removed", rows)
        db.executemany("DELETE FROM list WHERE item_id=?", [(x["item_id"],) for x in rows])
        return {"count": len(rows)}
    elif name == "list/unremove":
        have = {x[0] for x in db.execute("SELECT item_id FROM list")}
        put(db, {"list": [x for x in setting(db, "removed", []) if x["item_id"] not in have]})
        save(db, "removed", [])
    elif name == "list/finish":
        done = db.execute("SELECT * FROM list WHERE ticked=1").fetchall()
        for l in done:
            db.execute("DELETE FROM list WHERE item_id=?", (l["item_id"],))
            if b.get("stock"):
                move_stock(db, l["item_id"], l["qty"])
            else:  # cleared, not counted: don't put it straight back on the list
                pass
        return {"count": len(done)}
    elif name == "stock":
        move_stock(db, need(db, b.get("item_id"))["id"], num(b.get("delta"), -999, 999))
    elif name == "undo":
        l = db.execute("SELECT * FROM log WHERE undone=0 ORDER BY id DESC LIMIT 1").fetchone()
        if l:
            db.execute("UPDATE items SET stock=? WHERE id=?", (l["was"], l["item_id"]))
            db.execute("DELETE FROM list WHERE item_id=?", (l["item_id"],))
            if l["list_was"]:
                put(db, {"list": [json.loads(l["list_was"])]})
            db.execute("UPDATE log SET undone=1 WHERE id=?", (l["id"],))
    elif name == "barcode":
        key = P.bar_key(b.get("code"))
        if not key:
            raise Oops("That barcode doesn't look right. Scan it again.")
        i = item_for(db, b)
        db.execute("INSERT OR REPLACE INTO barcodes VALUES(?,?)", (key, i))
        return scanned(db, i, b.get("mode", "add"))
    elif name == "barcode/forget":
        db.execute("DELETE FROM barcodes WHERE item_id=?", (b.get("item_id"),))
    elif name == "manual":
        i, store = need(db, b.get("item_id"))["id"], str(b.get("store", "")).strip()[:40]
        if not store or store.lower() in NAMES:
            raise Oops("Enter the shop's name, such as Chemist or Butcher.")
        store = store[0].upper() + store[1:]
        if b.get("price") in (None, ""):
            db.execute("DELETE FROM manual WHERE item_id=? AND store=?", (i, store))
        else:
            db.execute("INSERT OR REPLACE INTO manual VALUES(?,?,?,?)", (i, store, num(b["price"], 0.01), today()))
    elif name == "price":  # "the shelf says something different"
        p = find_product(b.get("product_id"))
        db.execute("INSERT OR REPLACE INTO live VALUES(?,?,?,0,1,'you')", (p["id"], datetime.now().isoformat(timespec="seconds"), num(b.get("price"), 0.01)))
    elif name == "settings":
        if "shops" in b:
            s = [x for x in P.STORES if x in b["shops"]]
            if not s:
                raise Oops("Keep at least one store switched on.")
            save(db, "shops", s)
        if "ha_lists" in b:
            save(db, "ha_lists", {k: v for k, v in b["ha_lists"].items() if k in P.STORES and re.fullmatch(r"todo\.\w+", v or "")})
            db.execute("DELETE FROM ha")
    elif name == "restore":
        d = b.get("backup") or {}
        if d.get("format") != "groceries-backup" or not isinstance(d.get("tables"), dict):
            raise Oops("That file isn't a Groceries backup.")
        for t in TABLES:
            db.execute(f"DELETE FROM {t}")
        put(db, d["tables"])
    else:
        raise Oops("This page is out of date. Close it and open it again.")


def put(db, tables):
    for t in TABLES:
        cols = {r[1] for r in db.execute(f"PRAGMA table_info({t})")}
        for row in tables.get(t, []):
            row = {k: v for k, v in row.items() if k in cols}
            if row:
                db.execute(f"INSERT OR REPLACE INTO {t}({','.join(row)}) VALUES({','.join('?' * len(row))})", list(row.values()))


# ---------- WhichGrocer: current prices for the things you buy ----------

def live_needed(db, scope):
    sql = "SELECT DISTINCT product_id FROM links" + (" WHERE item_id IN (SELECT item_id FROM list)" if scope == "list" else "")
    asked = setting(db, "asked", {})  # every lookup costs a credit, found or not, so remember what was asked
    recent = {k for k, at in asked.items() if at >= (date.today() - timedelta(1)).isoformat()}
    return sorted(r[0] for r in db.execute(sql) if r[0].split(":")[0] in LIVE_STORES and r[0] not in recent)


def live_refresh(scope):
    key = options().get("whichgrocer_api_key")
    if not key:
        raise Oops("Add your WhichGrocer API key in the app's Configuration tab first.")
    db, cat = app(), catalog()
    try:
        ids, got = live_needed(db, scope), 0
        names = {r["id"]: r["name"] for r in cat.execute("SELECT id, name FROM p")} if cat else {}
        for i in range(0, len(ids), 50):
            if i:
                time.sleep(float(os.environ.get("WG_PAUSE", 6)))
            part = [x.replace(":", "_", 1) for x in ids[i:i + 50]]
            try:
                j = json.loads(P.fetch(f"{WG}/products?ids={urllib.parse.quote(','.join(part), safe=',')}", {"Authorization": f"Bearer {key}"}))
            except urllib.error.HTTPError as e:
                raise Oops({401: "WhichGrocer didn't accept that API key. Check it in the Configuration tab.",
                            403: "WhichGrocer says the account isn't active or needs a card on file.",
                            429: "WhichGrocer's limit is reached. Try again in a minute, or next month if your credits are used up."}
                           .get(e.code, f"WhichGrocer had a problem (error {e.code}). Try again later."))
            except OSError:
                raise Oops("Couldn't reach WhichGrocer. Check the internet connection and try again.")
            with LOCK:
                for x in j.get("data") or []:
                    pid = str(x.get("id", "")).replace("_", ":", 1)
                    if pid not in ids or not isinstance(x.get("price"), (int, float)) or x["price"] <= 0 or x.get("last_seen_at"):
                        continue
                    if not set(P.words(x.get("name"))) & set(P.words(names.get(pid))):
                        continue  # same number, different product: don't trust it
                    at = str(x.get("updated_at") or "")[:19] or datetime.now().isoformat(timespec="seconds")
                    db.execute("INSERT OR REPLACE INTO live VALUES(?,?,?,?,?,'whichgrocer')",
                               (pid, at, x["price"], int(bool(x.get("is_special"))), 0 if x.get("out_of_stock") else 1))
                    got += 1
                save(db, "asked", {**setting(db, "asked", {}), **{x: today() for x in ids[i:i + 50]}})
                m = j.get("meta") or {}
                save(db, "credits", {"left": m.get("credits_remaining"), "at": today()})
                save(db, "live_at", datetime.now().isoformat(timespec="minutes"))
                db.commit()
        return {"asked": len(ids), "updated": got}
    finally:
        db.close()
        if cat:
            cat.close()


# ---------- Home Assistant to-do lists ----------

def ha(path, body=None):
    return json.loads(P.fetch(HA + path, {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}, 20,
                              json.dumps(body).encode() if body is not None else None) or b"null")


def ha_lists():
    if not TOKEN:
        return []
    return sorted(({"id": s["entity_id"], "name": s["attributes"].get("friendly_name") or s["entity_id"]}
                   for s in ha("/states") if s["entity_id"].startswith("todo.")), key=lambda s: s["name"].lower())


def ha_sync():
    db = app()
    try:
        lists = setting(db, "ha_lists", {})
        if not TOKEN or not lists:
            return
        remote = {}
        for store, ent in lists.items():
            r = ha("/services/todo/get_items?return_response", {"entity_id": ent, "status": ["needs_action", "completed"]})
            remote[store] = {i["summary"]: i.get("status") == "completed" for i in r["service_response"][ent]["items"]}
        # ticks made in Home Assistant come back here first
        with LOCK:
            for h in db.execute("SELECT * FROM ha").fetchall():
                now = remote.get(h["store"], {}).get(h["summary"])
                l = db.execute("SELECT * FROM list WHERE item_id=?", (h["item_id"],)).fetchone()
                if l and now is not None and now != bool(h["ticked"]) and bool(l["ticked"]) == bool(h["ticked"]):
                    db.execute("UPDATE list SET ticked=?, store=? WHERE item_id=?", (int(now), h["store"] if now else None, h["item_id"]))
                    db.execute("UPDATE ha SET ticked=? WHERE store=? AND item_id=?", (int(now), h["store"], h["item_id"]))
            db.commit()
        want = {s: {} for s in lists}
        for r in everything()["list"]:
            c = r["choice"]
            n = c["packs"] if c else r["qty"]
            text = f"{n:g} × {c['name']} {c['size']}".strip() + f" (${c['total']:.2f})" if c else f"{n:g} × {r['name']}"
            for s in ([r["at"]] if r["at"] in want else list(want)[:1] if r["at"] == "any" else []):
                want[s][r["id"]] = (text, bool(r["ticked"]))
        for store, ent in lists.items():
            mine = {h["item_id"]: h for h in db.execute("SELECT * FROM ha WHERE store=?", (store,))}
            there = remote[store]
            for i, h in mine.items():
                if i not in want[store] or want[store][i][0] != h["summary"]:
                    if h["summary"] in there:
                        ha("/services/todo/remove_item", {"entity_id": ent, "item": [h["summary"]]})
                    db.execute("DELETE FROM ha WHERE store=? AND item_id=?", (store, i))
            for i, (text, done) in want[store].items():
                h = mine.get(i)
                same = h and h["summary"] == text
                if not same or text not in there:
                    if same and done:
                        continue  # cleared from the Home Assistant list after being ticked
                    if text not in there:
                        ha("/services/todo/add_item", {"entity_id": ent, "item": text})
                    there[text] = False
                if there[text] != done:
                    ha("/services/todo/update_item", {"entity_id": ent, "item": text, "status": "completed" if done else "needs_action"})
                db.execute("INSERT OR REPLACE INTO ha VALUES(?,?,?,?)", (store, i, text, int(done)))
            db.commit()
        STATUS.update(ha_error=None, ha_at=datetime.now().isoformat(timespec="minutes"))
    finally:
        db.close()


def update_catalog(force=False):
    if STATUS["loading"]:
        return
    STATUS.update(loading=True)
    try:
        cat, state = catalog(), None
        if cat:
            state = cat.execute("SELECT v FROM info WHERE k='updated'").fetchone()[0]
            cat.close()
        folder = os.path.join(DATA, "catalog-files")
        index = P.download(folder, None if force else state)
        if index:
            print("Prices: building the catalogue", flush=True)
            P.build(folder, index, CATALOG)
            print("Prices: ready", flush=True)
        STATUS.update(error=None, checked=datetime.now().isoformat(timespec="minutes"))
    except Exception as e:
        print("Prices: update failed:", repr(e), flush=True)
        STATUS.update(error="Couldn't download the latest price list. It will try again within the hour.")
    finally:
        STATUS.update(loading=False)


def price_loop():
    while True:
        update_catalog()
        time.sleep(3600 if STATUS["error"] else 6 * 3600)


def sync_loop():
    while True:
        SYNC.wait(60)
        SYNC.clear()
        time.sleep(1.5)
        try:
            ha_sync()
        except Exception as e:
            print("To-do lists:", repr(e), flush=True)
            STATUS.update(ha_error="Couldn't update the Home Assistant to-do lists. Check they still exist in Settings.")


# ---------- web ----------

def specials(q, store, mine):
    db, cat = app(), catalog()
    if not cat:
        return []
    try:
        live, stale = live_prices(db), stale_stores(cat)
        sql, args = "SELECT * FROM p WHERE usual > price * 1.05" + "".join(f" AND store<>'{s}'" for s in stale), []
        rows = {r["id"]: r for r in cat.execute(sql)}
        for i in live:  # stores with old prices still show anything checked individually
            x = cat.execute("SELECT * FROM p WHERE id=?", (i,)).fetchone()
            if x:
                rows[i] = x
        rows = [r for r in rows.values() if store not in P.STORES or r["store"] == store]
        if q:
            ok = {r["id"] for r in P.search(cat, q, store if store in P.STORES else None, 1500)}
            rows = [r for r in rows if r["id"] in ok]
        linked = {r[0] for r in db.execute("SELECT product_id FROM links")}
        if mine:
            rows = [r for r in rows if r["id"] in linked]
        out = []
        for r in rows:
            p = product(r, live.get(r["id"]), stale)
            if p["usual"] > p["price"] * 1.05:
                p["off"] = round(100 * (1 - p["price"] / p["usual"]))
                p["mine"] = p["id"] in linked
                out.append(p)
        return sorted(out, key=lambda p: (not p["mine"], -p["off"]))[:80]
    finally:
        db.close()
        cat.close()


def get(path, q):
    if path == "state":
        return everything()
    if path == "ha":
        try:
            return {"lists": ha_lists()}
        except Exception:
            raise Oops("Couldn't read your Home Assistant to-do lists. Restart the app and try again.")
    if path == "specials":
        return {"results": specials(q.get("q", ""), q.get("store"), q.get("mine") == "1")}
    db, cat = app(), catalog()
    try:
        if path == "live":
            return {"list": len(live_needed(db, "list")), "all": len(live_needed(db, "all"))}
        if path == "backup":
            return {"format": "groceries-backup", "v": 1, "at": today(),
                    "tables": {t: [dict(r) for r in db.execute(f"SELECT * FROM {t}")] for t in TABLES}}
        if not cat:
            raise Oops("Prices are still downloading. This takes a minute or two the first time.")
        live, stale = live_prices(db), stale_stores(cat)
        if path == "search":
            rows = [product(r, live.get(r["id"]), stale) for r in P.search(cat, q.get("q", ""), q.get("store"))]
            if q.get("sort") == "unit":
                per = [r["per"] for r in rows if r["per"]]
                main = max(set(per), key=per.count) if per else None
                rows.sort(key=lambda r: (r["per"] != main, r["each"] is None, r["each"] or 0))
            elif q.get("sort") == "price":
                rows.sort(key=lambda r: r["price"])
            linked = {r["product_id"]: r["item_id"] for r in db.execute("SELECT * FROM links")}
            for r in rows:
                r["item_id"] = linked.get(r["id"])
            return {"results": rows}
        if path in ("product", "similar"):
            r = cat.execute("SELECT * FROM p WHERE id=?", (q.get("id"),)).fetchone()
            if not r:
                raise Oops("That product is no longer in the price list.")
            if path == "similar":
                return {"matches": {s: [product(x, live.get(x["id"]), stale) for x in v] for s, v in P.similar(cat, r).items()}}
            p, hist = product(r, live.get(r["id"]), stale), json.loads(r["hist"])
            for l in db.execute("SELECT * FROM live WHERE product_id=? ORDER BY at", (r["id"],)):
                if l["at"][:10] >= hist[-1][0]:
                    hist.append([l["at"][:10], l["price"]])
            p["hist"] = hist
            it = db.execute("SELECT item_id FROM links WHERE product_id=?", (r["id"],)).fetchone()
            p["item_id"] = it[0] if it else None
            return p
        raise Oops("This page is out of date. Close it and open it again.")
    finally:
        db.close()
        if cat:
            cat.close()


FILES = {"": ("index.html", "text/html; charset=utf-8"), "index.html": ("index.html", "text/html; charset=utf-8"),
         "zxing.js": ("zxing.js", "text/javascript"), "zxing_reader.wasm": ("zxing_reader.wasm", "application/wasm")}


class Web(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Groceries"

    def log_message(self, *a):
        pass

    def send(self, code, body, kind="application/json", cache="no-store"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(raw)

    def handle_any(self, body=None):
        if not DEV and self.client_address[0] != "172.30.32.2":  # only Home Assistant's own sign-in may reach this
            return self.send(403, {"error": "Open Groceries from the Home Assistant sidebar."})
        u = urllib.parse.urlparse(self.path)
        path = u.path.strip("/")
        try:
            if body is None and path in FILES:
                name, kind = FILES[path]
                with open(os.path.join(HERE, "web", name), "rb") as f:
                    raw = f.read()
                    if name.endswith("html"):
                        raw = raw.replace(b"__VERSION__", VERSION.encode())
                    return self.send(200, raw, kind, "no-cache" if name.endswith("html") else "max-age=86400")
            if not path.startswith("api/"):
                return self.send(404, {"error": "Not found"})
            path = path[4:]
            if body is None:
                return self.send(200, get(path, dict(urllib.parse.parse_qsl(u.query))))
            if path == "scan":
                return self.send(200, do_scan(body))
            if path == "live":
                return self.send(200, live_refresh("all" if body.get("scope") == "all" else "list"))
            if path == "refresh":
                threading.Thread(target=update_catalog, args=(True,), daemon=True).start()
                return self.send(200, {})
            return self.send(200, act(path, body))
        except Oops as e:
            self.send(400, {"error": str(e)})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            self.send(500, {"error": "Something went wrong. The app's log has the details."})

    def do_GET(self):
        self.handle_any()

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 20_000_000:
                raise ValueError
            body = json.loads(self.rfile.read(n) or b"{}")
            assert isinstance(body, dict)
        except (ValueError, AssertionError):
            self.close_connection = True
            return self.send(400, {"error": "That request couldn't be read."})
        self.handle_any(body)


def first_run():
    """When this version first ran here: kept in a file, so a restart doesn't change it."""
    path = os.path.join(DATA, "version.json")
    try:
        with open(path) as f:
            seen = json.load(f)
        if seen["version"] == VERSION:
            return float(seen["since"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    now = time.time()
    try:
        with open(path, "w") as f:
            json.dump({"version": VERSION, "since": now}, f)
    except OSError as e:
        print("Version file:", repr(e), flush=True)
    return now


def main():
    global SINCE
    os.makedirs(DATA, exist_ok=True)
    SINCE = first_run()
    db = app()
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(SCHEMA)
    db.commit()
    db.close()
    if os.environ.get("NO_LOOPS") != "1":
        threading.Thread(target=price_loop, daemon=True).start()
        threading.Thread(target=sync_loop, daemon=True).start()
    port = int(os.environ.get("PORT", 8099))
    print(f"Groceries is running on port {port}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", port), Web).serve_forever()


if __name__ == "__main__":
    main()
