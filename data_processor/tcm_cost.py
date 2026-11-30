"""
科中成本表（澤豐澤沛金流結算用）— 寫入 tcm_concentrate_pricing（price 欄 ＝ 成本）

v17（院長 2026-12-01）起，科中價目改以「中藥盤點系統（tcm-inventory）的成本表」為準，兩種取得方式：
  A. 直接讀盤點系統 Supabase（secrets [tcm_inventory] url / secret_key）→ 依盤點系統同一套規則算成本 → 覆蓋寫入
     （匯入區「🔄 從盤點系統更新」按鈕；每按一次抓最新版，副本留在財務系統 DB，平時結算不必連過去）
  B. 離線備援：上傳盤點系統「💰 進價/成本表 → 匯出成本價目＆叫貨順序表」的 Excel
     檔名 科中進貨成本價目&叫貨順序表_{診所}_{YYYYMMDD}.xlsx，兩 sheet「科學中藥-複方」「科學中藥-單方」：
       R0  B 欄「{診所}  YYYY/MM/DD」
       R1  B 欄「複方」／「單方」
       R2  表頭：A 空｜品項｜<廠牌…>｜廠1｜廠2｜廠3｜櫃｜(備註)
       R3+ 資料：A 欄注音首碼（只標該組第一列）；區段標記列 A 欄「特級用藥(高貴藥)」「特.用藥(自費藥)」（B 欄空）
           成本格：數字＝成本；文字（時價、160(50g)、大墩3000/KG…）＝備註，不入表

成本 ＝ 進價 × 廠牌倍數（盤點系統 price_table_brands.formula：複方 天一 5/6*0.65、港香蘭 10/11*0.65、港K裝 10/11*0.65/5、
莊松榮 10/11*0.7、科達 0.7、順天堂 0.7、順K裝 0.7/5；單方 天一/港香蘭 0.65、莊松榮/科達/順天堂 0.7），無條件進位取整
—— 與盤點系統 pages_price.calc_cost 一致。倍數已含 0.65/0.70 折數，所以調貨金額 ＝ qty × 成本（不再另乘比例）。
特. 品項（自費科中）的進價自動取同名健保品項（無則取同名高貴藥材），與盤點系統 build_linked_sources 同規則。
列入範圍與盤點系統預設匯出一致：兩診所任一啟用的品項 ＋ 已列出特. 品項的健保來源。

source_filename 一律含「成本表」（COST_SOURCE_TAG）；inventory_pricing.is_cost_basis 以此判斷 price 是成本還是舊版進價。
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from datetime import datetime
from fractions import Fraction
from typing import IO

import pandas as pd


KINDS = ("複方", "單方")
COST_SOURCE_TAG = "成本表"
# 成本表 R2 表頭：廠牌欄之後的欄位（讀到其中任一即停止收廠牌）
TRAILING_HEADERS = ("廠1", "廠2", "廠3", "櫃", "備註")
SHEET_NAME_PATTERNS = {
    "複方": r"^科學中藥[\-－]複(方)?$",
    "單方": r"^科學中藥[\-－]單方$",
}
# 盤點系統成本表最少應有的筆數（防止連線異常只讀到一部分就把全表覆蓋掉）
MIN_RECORDS_TO_OVERWRITE = 100


def is_cost_basis(source_filename) -> bool:
    """tcm_concentrate_pricing 列的 price 是否為「成本」（v17 成本表）；False＝舊版進價表資料。"""
    return COST_SOURCE_TAG in (source_filename or "")


def inventory_source_label(now: datetime | None = None) -> str:
    now = now or datetime.now()
    return f"{COST_SOURCE_TAG}（盤點系統 {now:%Y-%m-%d %H:%M}）"


def upload_source_label(filename: str) -> str:
    return f"{COST_SOURCE_TAG}上傳：{filename}"


# ══════════════════════════════════════════════
#  共用：成本計算（與盤點系統 pages_price 一致）
# ══════════════════════════════════════════════

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def eval_formula(expr) -> Fraction:
    """倍數算式 → 精確分數。只接受數字與 + - * / ( )，例如 5/6*0.65、0.7/5。"""
    s = str(expr).strip().replace("×", "*").replace("÷", "/").replace("＊", "*").replace("／", "/")
    if not s or not re.fullmatch(r"[0-9.\s+\-*/()]+", s):
        raise ValueError(f"算式「{expr}」只能含數字與 + - * / ( )")
    code = _NUM_RE.sub(lambda m: f"Fraction('{m.group()}')", s)
    val = eval(code, {"__builtins__": {}}, {"Fraction": Fraction})  # noqa: S307 — 已以正規表示式限制為純算術
    if not isinstance(val, Fraction) or not (0 < val < 10):
        raise ValueError(f"算式「{expr}」算出 {float(val):g}，不合理")
    return val


def calc_cost(price, multiplier: Fraction) -> int | None:
    """成本 = 進價 × 倍數，無條件進位取整（與盤點系統／原 Excel ROUNDUP 一致）。"""
    if price is None or multiplier is None:
        return None
    return math.ceil(Fraction(str(price)) * multiplier)


# ══════════════════════════════════════════════
#  B. 上傳成本表 Excel
# ══════════════════════════════════════════════

def _to_cost(v) -> int | None:
    """成本格 → 整數成本；文字（時價、160(50g)…）或空白 → None。"""
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    if isinstance(v, (int, float)):
        return int(round(v)) if v > 0 else None
    s = str(v).replace(",", "").strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        f = float(s)
        return int(round(f)) if f > 0 else None
    return None


def _norm_str(v) -> str | None:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return None
    s = str(v).strip()
    return s if s else None


def _find_sheet(sheet_names, kind: str) -> str | None:
    pat = SHEET_NAME_PATTERNS[kind]
    for sn in sheet_names:
        if re.match(pat, sn.strip()):
            return sn
    return None


def _parse_cost_sheet(df: pd.DataFrame, kind: str, meta: dict) -> list[dict]:
    """單張成本表 sheet → [{category, product_name, vendor, price}]。"""
    # 表頭列：B 欄 == 品項
    header_idx = None
    for r in range(min(10, df.shape[0])):
        if df.shape[1] > 1 and _norm_str(df.iloc[r, 1]) == "品項":
            header_idx = r
            break
    if header_idx is None:
        raise ValueError(f"{kind}：找不到表頭列（B 欄「品項」）")

    vendor_cols: dict[int, str] = {}
    trailing_found = False
    for c in range(2, df.shape[1]):
        h = _norm_str(df.iloc[header_idx, c])
        if h is None or h in TRAILING_HEADERS:
            trailing_found = trailing_found or (h in TRAILING_HEADERS)
            if h in TRAILING_HEADERS:
                break
            continue
        vendor_cols[c] = h
    if not trailing_found:
        raise ValueError(
            f"{kind}：表頭沒有「廠1／櫃」欄 → 這是「進價表」而不是「成本表」，"
            "請改用盤點系統「💰 進價/成本表 → 匯出成本價目＆叫貨順序表」的檔案"
        )
    if not vendor_cols:
        raise ValueError(f"{kind}：表頭沒有任何廠牌欄")

    # R0 B 欄「澤豐  2026/11/30」
    m = re.search(r"(\d{4}/\d{1,2}/\d{1,2})", str(df.iloc[0, 1]) if df.shape[1] > 1 else "")
    if m and not meta.get("as_of"):
        meta["as_of"] = m.group(1)
        meta["clinic"] = re.sub(r"\s*\d{4}/\d{1,2}/\d{1,2}.*$", "", str(df.iloc[0, 1])).strip() or None

    records: list[dict] = []
    for r in range(header_idx + 1, df.shape[0]):
        product = _norm_str(df.iloc[r, 1])
        if not product:
            continue  # 區段標記列（A 欄「特級用藥(高貴藥)」…）或空列
        for c, vendor in vendor_cols.items():
            raw = df.iloc[r, c]
            cost = _to_cost(raw)
            if cost is None:
                if _norm_str(raw):
                    meta["text_cells"] = meta.get("text_cells", 0) + 1
                continue
            records.append({
                "category": kind, "product_name": product, "vendor": vendor, "price": cost,
            })
    meta.setdefault("vendors", {})[kind] = list(vendor_cols.values())
    return records


def parse_cost_workbook(
    file_obj: IO, source_filename: str, effective_month: str,
) -> tuple[list[dict], dict]:
    """
    解析盤點系統匯出的「科中進貨成本價目&叫貨順序表_{診所}_{YYYYMMDD}.xlsx」→ 兩 sheet 合併。

    Returns:
        records: list[dict] 對應 tcm_concentrate_pricing：
                 category(複方/單方), product_name, vendor, price(成本), effective_month, source_filename
        meta: {as_of, clinic, vendors{kind:[…]}, text_cells, by_kind{kind:n}, duplicates}
    """
    file_obj.seek(0)
    xl = pd.ExcelFile(file_obj)
    meta: dict = {"text_cells": 0, "by_kind": {}, "duplicates": 0}
    out: list[dict] = []
    seen: set[tuple[str, str, str]] = set()
    found_any = False
    for kind in KINDS:
        sn = _find_sheet(xl.sheet_names, kind)
        if not sn:
            continue
        found_any = True
        df = xl.parse(sheet_name=sn, header=None)
        recs = _parse_cost_sheet(df, kind, meta)
        n = 0
        for rec in recs:
            key = (rec["category"], rec["vendor"], rec["product_name"])
            if key in seen:
                meta["duplicates"] += 1
                continue
            seen.add(key)
            rec["effective_month"] = effective_month
            rec["source_filename"] = upload_source_label(source_filename)
            out.append(rec)
            n += 1
        meta["by_kind"][kind] = n
    if not found_any:
        raise ValueError(
            "找不到「科學中藥-複方」「科學中藥-單方」sheet（實際 sheet："
            + "、".join(xl.sheet_names) + "）"
        )
    return out, meta


# ══════════════════════════════════════════════
#  A. 直接讀盤點系統 Supabase
# ══════════════════════════════════════════════

_VARIANTS = str.maketrans({"蔘": "參", "术": "朮", "姜": "薑", "芪": "耆", "荆": "荊"})


def _product_kind(cat_name) -> str:
    """分類名稱含「複方」→ 複方；其餘（單方、水藥材、非健保藥材…）→ 單方。（同盤點系統 product_kind）"""
    return "複方" if "複方" in (cat_name or "") else "單方"


def _product_section(cat_name) -> str:
    """含「高貴」→ 高貴；含「自費」→ 自費（特. 品項，進價自動取同名健保品項）；其餘 → 健保。（同盤點系統）"""
    name = cat_name or ""
    if "高貴" in name:
        return "高貴"
    return "自費" if "自費" in name else "健保"


def _norm_name(name, strip_b: bool = True) -> str:
    """品名正規化（找同名健保品項用）：去括號註記、去 特./特級、去 -規格後綴、異體字統一；
    strip_b=True 另去掉健保「B」版本尾碼（天麻B → 天麻）。（同盤點系統 _norm_name）"""
    s = str(name).strip().replace("（", "(").replace("）", ")")
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"[-－—]+.*$", "", s)
    s = re.sub(r"^特[.．級]", "", s)
    for a, b in (("瓜蔞", "栝樓"), ("栝婁", "栝樓"), ("栝簍", "栝樓"), ("栝蔞", "栝樓"), ("龜粄", "龜板")):
        s = s.replace(a, b)
    s = re.sub(r"\s+", "", s.translate(_VARIANTS))
    return re.sub(r"(?<=[一-鿿])[BＢ]$", "", s) if strip_b else s


def _build_linked_sources(products: list[dict], cat_names: dict, active: dict) -> dict:
    """{特.品項 id: 來源品項 id}：同單複方、正規化品名相同的健保品項（無則高貴藥材）；
    多候選 → 先取仍啟用者，再取非 B 版、去「特.」後完全同名者，否則最短名。（同盤點系統 build_linked_sources）"""
    by_key: dict = {}
    by_key_precious: dict = {}
    for p in products:
        cname = cat_names.get(p["category_id"], "")
        key = (_product_kind(cname), _norm_name(p["name"]))
        sec = _product_section(cname)
        if sec == "健保":
            by_key.setdefault(key, []).append(p)
        elif sec == "高貴":
            by_key_precious.setdefault(key, []).append(p)
    out: dict = {}
    for p in products:
        cname = cat_names.get(p["category_id"], "")
        if _product_section(cname) != "自費":
            continue
        key = (_product_kind(cname), _norm_name(p["name"]))
        cands = by_key.get(key) or by_key_precious.get(key) or []
        if not cands:
            continue
        if len(cands) > 1:
            act = [c for c in cands if active.get(c["id"])]
            cands = act or cands
        if len(cands) > 1:
            plain = _norm_name(p["name"], strip_b=False)
            non_b = [c for c in cands if _norm_name(c["name"], strip_b=False) == plain]
            bare = re.sub(r"^特[.．]", "", p["name"]).strip()
            exact = [c for c in (non_b or cands) if c["name"].strip() == bare]
            cands = exact or sorted(non_b or cands, key=lambda c: len(c["name"]))
        out[p["id"]] = cands[0]["id"]
    return out


def _fetch_all(sb, table: str, cols: str, order: str = "id", chunk: int = 1000) -> list[dict]:
    """PostgREST 單次上限 1000 筆 → range 分頁全部取回。"""
    out: list[dict] = []
    offset = 0
    while True:
        rows = (
            sb.table(table).select(cols).order(order)
            .range(offset, offset + chunk - 1).execute().data
        ) or []
        out.extend(rows)
        if len(rows) < chunk:
            break
        offset += chunk
    return out


def fetch_cost_rows_from_inventory(
    url: str, key: str, effective_month: str, now: datetime | None = None,
) -> tuple[list[dict], dict]:
    """
    連盤點系統 Supabase（需 secret key；RLS 擋 anon），依盤點系統規則算出成本表。

    Returns:
        records: 同 parse_cost_workbook（source_filename＝「成本表（盤點系統 YYYY-MM-DD HH:MM）」）
        meta: {as_of, brands[(kind, name, formula, multiplier)], n_products, n_included, by_kind{kind:n},
               text_cells, unlinked_special[特. 品名…], no_price[品名…], duplicates}
    Raises:
        連線／權限錯誤原樣抛出；資料不完整（price_table_brands 空）→ ValueError
    """
    from supabase import create_client  # 延遲匯入：純解析路徑不需要

    sb = create_client(url, key)
    brands = {b["id"]: b["name"] for b in _fetch_all(sb, "brands", "id, name")}
    cat_names = {c["id"]: c["name"] for c in _fetch_all(sb, "categories", "id, name")}
    products = _fetch_all(sb, "products", "id, name, category_id")
    ptb = _fetch_all(sb, "price_table_brands", "id, kind, brand_id, multiplier, formula, sort_order", order="sort_order")
    prices_rows = _fetch_all(sb, "product_prices", "product_id, brand_id, price, note")
    stock_rows = _fetch_all(sb, "clinic_stock", "product_id, clinic_id, is_active")
    if not ptb:
        raise ValueError("盤點系統 price_table_brands 為空（尚未設定成本表廠牌／倍數）")
    if not products or not prices_rows:
        raise ValueError("盤點系統 products / product_prices 讀不到資料（請確認 secret key 權限）")

    # 任一診所啟用即算啟用（進價全院共用）
    active: dict[int, bool] = {}
    for r in stock_rows:
        active[r["product_id"]] = bool(active.get(r["product_id"])) or bool(r.get("is_active"))

    # 廠牌倍數（formula 優先，精確分數）
    brand_cols: dict[str, list[dict]] = {k: [] for k in KINDS}
    meta_brands = []
    for r in ptb:
        formula = (r.get("formula") or "").strip()
        try:
            mult = eval_formula(formula) if formula else Fraction(str(r["multiplier"]))
        except Exception:
            mult = Fraction(str(r["multiplier"] if r["multiplier"] is not None else "0.7"))
        name = brands.get(r["brand_id"], f"#{r['brand_id']}")
        brand_cols.setdefault(r["kind"], []).append({"brand_id": r["brand_id"], "name": name, "multiplier": mult})
        meta_brands.append((r["kind"], name, formula or f"{float(mult):.6f}".rstrip("0").rstrip("."), float(mult)))

    prices: dict[tuple[int, int], dict] = {
        (r["product_id"], r["brand_id"]): {"price": r["price"], "note": r.get("note")} for r in prices_rows
    }
    linked = _build_linked_sources(products, cat_names, active)
    sections = {p["id"]: _product_section(cat_names.get(p["category_id"], "")) for p in products}

    # 列入範圍：任一診所啟用 ＋ 已列出特. 品項的來源（即使停用）
    keep = {p["id"] for p in products if active.get(p["id"])}
    for pid in list(keep):
        if sections.get(pid) == "自費" and linked.get(pid):
            keep.add(linked[pid])

    out: list[dict] = []
    seen: dict[tuple[str, str, str], bool] = {}   # key → 已寫入列是否為啟用品項
    meta: dict = {
        "as_of": None, "brands": meta_brands, "n_products": len(products), "n_included": 0,
        "by_kind": Counter(), "text_cells": 0, "unlinked_special": [], "no_price": [], "duplicates": 0,
    }
    src_label = inventory_source_label(now)
    for p in sorted(products, key=lambda x: x["id"]):
        if p["id"] not in keep:
            continue
        cname = cat_names.get(p["category_id"], "")
        kind = _product_kind(cname)
        is_special = sections[p["id"]] == "自費"
        src = linked.get(p["id"]) if is_special else p["id"]
        if is_special and not src:
            meta["unlinked_special"].append(p["name"])
            continue
        meta["n_included"] += 1
        wrote = False
        for b in brand_cols.get(kind, []):
            pr = prices.get((src, b["brand_id"]))
            if not pr:
                continue
            cost = calc_cost(pr["price"], b["multiplier"]) if pr["price"] is not None else None
            if cost is None or cost <= 0:
                if pr.get("note"):
                    meta["text_cells"] += 1
                continue
            key = (kind, b["name"], p["name"])
            if key in seen:
                # 同名品項在同單複方兩個分類都有（如 特級白參 高貴 vs 單方）：啟用者優先，否則先到先贏
                if seen[key] or not active.get(p["id"]):
                    meta["duplicates"] += 1
                    continue
                out[:] = [r for r in out if (r["category"], r["vendor"], r["product_name"]) != key]
            seen[key] = bool(active.get(p["id"]))
            out.append({
                "category": kind, "product_name": p["name"], "vendor": b["name"], "price": int(cost),
                "effective_month": effective_month, "source_filename": src_label,
            })
            wrote = True
        if wrote:
            meta["by_kind"][kind] += 1
        else:
            meta["no_price"].append(p["name"])
    meta["as_of"] = src_label
    meta["by_kind"] = dict(meta["by_kind"])
    out.sort(key=lambda r: (KINDS.index(r["category"]), r["product_name"], r["vendor"]))
    return out, meta


def pivot_costs(records: list[dict]) -> pd.DataFrame:
    """[{category, product_name, vendor, price}] → 品項 × 廠牌 寬表（預覽／查成本用）。"""
    if not records:
        return pd.DataFrame(columns=["類別", "品項"])
    df = pd.DataFrame(records)
    vendors = list(dict.fromkeys(df["vendor"]))
    wide = (
        df.pivot_table(index=["category", "product_name"], columns="vendor", values="price", aggfunc="first")
        .reindex(columns=vendors)
        .reset_index()
        .rename(columns={"category": "類別", "product_name": "品項"})
    )
    wide["類別"] = pd.Categorical(wide["類別"], categories=list(KINDS), ordered=True)
    wide = wide.sort_values(["類別", "品項"]).reset_index(drop=True)
    wide["類別"] = wide["類別"].astype(str)
    for v in vendors:   # 有空格時 pandas 會變 float（228.0）→ 改可空整數
        wide[v] = pd.to_numeric(wide[v], errors="coerce").round().astype("Int64")
    return wide
