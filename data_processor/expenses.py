"""
診所支出類匯入處理（Sprint 2.7）

對應 schema:
  - cash_expense       (2.7a) 一筆一列
  - contract_expense   (2.7a) 橫向月度表 → 轉長表
  - check_expense      (2.7b) 一年一檔，每列一個年/月，多廠商重複欄組
  - inventory_transfer (2.7b) 一年一檔，按月區塊，雙欄向 (澤沛pay澤豐 / 澤豐pay澤沛)

⚠️ 調貨 amount 留 NULL，等 Sprint 2.8 product_pricing 表上線後由 trigger 帶入

年度 sheet（v18，院長 2026-12-09 跨年度檢視）：
  現金支出／合約支出／調貨整理 都是「同一年記在同一個 sheet」，115 年一個 sheet，
  116 年會在同一檔新增第 2 個 sheet（如「116年支出明細」「116合約支出」「116調貨整理」）。
  舊版只讀 sheet 0 → 新年度 sheet 永遠讀不到，且現金支出會把 115 sheet 的資料標成
  UI 選的年份。自 v18 起**全部 sheet 都讀**：
    - 合約／調貨：列本身帶民國年月（11601、11601調貨整理），sheet 名不影響。
    - 現金支出：每個 sheet 的年份依序取 sheet 名開頭 3 碼（「116年支出明細」）
      → R0C0 表頭（「116年」）；判讀不到年份的 sheet 一律略過（UI 已拿掉民國年選項，不猜年）。
"""

from __future__ import annotations

import hashlib
import re
from datetime import date
from pathlib import Path
from typing import IO

import pandas as pd


# ─── 年度 sheet 共用 ──────────────────────────────────────

_SHEET_YEAR_RE = re.compile(r"^\s*(\d{3})(?!\d)")
_HEADER_YEAR_RE = re.compile(r"^\s*(\d{3})\s*年")


def read_all_sheets(file_obj: IO) -> dict[str, pd.DataFrame]:
    """讀取檔內全部 sheet（header=None），保留原順序。"""
    file_obj.seek(0)
    return pd.read_excel(file_obj, sheet_name=None, header=None)


def roc_year_of_sheet(sheet_name: str, df: pd.DataFrame | None = None) -> tuple[int | None, str]:
    """判讀 sheet 的民國年 → (year, 來源)。

    來源：'sheet名'（「115支出明細」「116年支出明細」開頭 3 碼）
          'R0C0'（表頭左上「115年」）
          ''    （判讀不到）
    """
    m = _SHEET_YEAR_RE.match(str(sheet_name))
    if m and 100 <= int(m.group(1)) <= 130:
        return int(m.group(1)), "sheet名"
    if df is not None and df.shape[0] and df.shape[1]:
        v = df.iloc[0, 0]
        if pd.notna(v):
            m = _HEADER_YEAR_RE.match(str(v))
            if m and 100 <= int(m.group(1)) <= 130:
                return int(m.group(1)), "R0C0"
    return None, ""


def current_roc_year() -> int:
    return date.today().year - 1911


# ─── 現金支出 ─────────────────────────────────────────────


def _to_int(v) -> int:
    if pd.isna(v):
        return 0
    if isinstance(v, str):
        s = v.replace(",", "").strip()
        if not s or s in ("-", "—"):
            return 0
        try:
            return int(float(s))
        except ValueError:
            return 0
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _to_float(v) -> float | None:
    if pd.isna(v):
        return None
    if isinstance(v, str):
        s = v.strip().replace(",", "")
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _norm_str(v) -> str | None:
    if pd.isna(v):
        return None
    s = str(v).strip()
    return s if s else None


def _row_hash_cash(rec: dict) -> str:
    parts = [
        str(rec.get("clinic_id") or ""),
        str(rec.get("expense_date") or ""),
        str(rec.get("amount") or ""),
        str(rec.get("description") or ""),
    ]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


# 接受半形 -、全形 －、en dash –、em dash —、空格、直接接括號（「支票(中)」）
_CHECK_PREFIX_RE = re.compile(r"^支票[\-‐-―－\s(（]")
_CHECK_VENDOR_RE = re.compile(
    r"^支票[\-‐-―－\s]*([^(（]*?)[(（]([^)）]*)[)）]"
)


def _parse_check_desc(desc: str) -> tuple[str, str, str]:
    """
    解析「支票-XXX(銀行)」格式 → (vendor, bank, note)

    例：
      「支票-順天(無票合約-中)」 → ("順天", "中信", "無票合約-中")
      「支票-天一(中)」          → ("天一", "中信", "")
      「支票-莊松榮(玉)」         → ("莊松榮", "玉山", "")
      「支票-大墩-(玉)」          → ("大墩-", "玉山", "")
    """
    m = _CHECK_VENDOR_RE.match(desc)
    if m:
        vendor = m.group(1).strip().rstrip("-").strip() or m.group(1).strip()
        info = m.group(2).strip()
        # 銀行判斷：含「中」→ 中信；含「玉」→ 玉山
        bank = "中信" if "中" in info else ("玉山" if "玉" in info else "中信")
        # note 保留括號內非銀行字樣（如「無票合約」）
        note = info if not (info in ("中", "玉", "中延", "玉延")) else ""
        return vendor, bank, note
    # fallback：去掉「支票-」前綴當 vendor
    vendor = re.sub(r"^支票[-\s]", "", desc).strip()
    return vendor, "中信", ""


def parse_cash_expense(
    file_obj: IO,
    source_filename: str,
    clinic_id: int,
    roc_year: int | None = None,
) -> list[dict]:
    """
    解析現金支出 xlsx（全部年度 sheet）。

    結構（每個 sheet）：
      R0: 表頭（C0=「115年」, C2-3=描述+支出, 末欄=備註）
      R1-Rn: C0=月, C1=日(可能小數如 5.0), C2=描述, C3=金額, C末=備註(可選)

    Args:
        roc_year: 民國年**預設值**——只在 sheet 名與 R0C0 都判讀不到年份時用於第 1 個 sheet；
                  None（UI 預設）→ 判讀不到年份的 sheet 一律略過，不猜年。

    Returns:
        list[dict] 對應 cash_expense 表的 row
    """
    cash, _ = parse_cash_expense_split(
        file_obj, source_filename, clinic_id, roc_year=roc_year
    )
    return cash


def parse_cash_expense_split(
    file_obj: IO,
    source_filename: str,
    clinic_id: int,
    roc_year: int | None = None,
) -> tuple[list[dict], list[dict]]:
    """
    解析現金支出 xlsx，分流：
    - 描述以「支票-」開頭 → check_expense records
    - 其他 → cash_expense records

    Returns:
        (cash_records, check_records)
    """
    cash, check, _meta = parse_cash_expense_split_ex(
        file_obj, source_filename, clinic_id, roc_year=roc_year
    )
    return cash, check


def parse_cash_expense_split_ex(
    file_obj: IO,
    source_filename: str,
    clinic_id: int,
    roc_year: int | None = None,
) -> tuple[list[dict], list[dict], dict]:
    """同 parse_cash_expense_split，另回傳 meta 供 UI 顯示每個 sheet 的年份判讀。

    meta["sheets"] = [{sheet, roc_year, year_source('sheet名'/'R0C0'/'預設'/''),
                       cash_rows, check_rows, skipped_reason}]
    規則：年份 ← sheet 名開頭 3 碼 → R0C0「115年」。判讀不到年份的 sheet **一律略過**
          （避免備註 sheet 被誤讀、也不猜年份）；只有呼叫端明確給 roc_year 時，
          第 1 個 sheet 才允許退回該預設年（UI 自 v18.1 起已不提供年份選項，不會傳）。
    """
    fallback_year = roc_year
    cash_records: list[dict] = []
    check_records: list[dict] = []
    seen_check: set[tuple[str, str, str, int]] = set()
    meta: dict = {"sheets": []}

    for idx, (sheet_name, df) in enumerate(read_all_sheets(file_obj).items()):
        year, source = roc_year_of_sheet(sheet_name, df)
        info = {"sheet": sheet_name, "roc_year": year, "year_source": source,
                "cash_rows": 0, "check_rows": 0, "skipped_reason": None}
        if year is None:
            if idx == 0 and fallback_year:
                year, info["roc_year"], info["year_source"] = fallback_year, fallback_year, "預設"
            else:
                info["skipped_reason"] = (
                    "sheet 名／表頭都沒有民國年，略過"
                    "（請把 sheet 名改成「NNN年支出明細」或表頭左上填「NNN年」）"
                )
                meta["sheets"].append(info)
                continue
        n_cash, n_check = _collect_cash_rows(
            df, clinic_id, year, cash_records, check_records, seen_check
        )
        info["cash_rows"], info["check_rows"] = n_cash, n_check
        meta["sheets"].append(info)

    return cash_records, _merge_check_records(check_records), meta


def _collect_cash_rows(
    df: pd.DataFrame,
    clinic_id: int,
    roc_year: int,
    cash_records: list[dict],
    check_records: list[dict],
    seen_check: set[tuple[str, str, str, int]],
) -> tuple[int, int]:
    """單一 sheet（一年）的逐列解析；回傳 (現金筆數, 支票筆數)。"""
    note_col = None
    if df.shape[0] > 0:
        for c in range(df.shape[1] - 1, -1, -1):
            v = df.iloc[0, c]
            if pd.notna(v) and "備註" in str(v):
                note_col = c
                break
    if df.shape[1] < 4:
        return 0, 0

    n_cash = n_check = 0
    ad_y = roc_year + 1911
    for r in range(1, df.shape[0]):
        month = _to_int(df.iloc[r, 0])
        day = _to_int(df.iloc[r, 1])
        desc = _norm_str(df.iloc[r, 2])
        amount = _to_int(df.iloc[r, 3])
        if not (month and day and desc and amount):
            continue
        if not (1 <= month <= 12) or not (1 <= day <= 31):
            continue
        try:
            expense_date = f"{ad_y:04d}-{month:02d}-{day:02d}"
            pd.Timestamp(expense_date)
        except Exception:
            continue
        accrual_month = f"{ad_y:04d}-{month:02d}-01"
        row_note = _norm_str(df.iloc[r, note_col]) if note_col is not None else None

        if _CHECK_PREFIX_RE.match(desc):
            # 分流到 check_expense
            vendor, bank, info_note = _parse_check_desc(desc)
            note_text = "；".join(filter(None, [info_note, row_note])) or None
            key = (accrual_month, vendor, bank, amount)
            if key in seen_check:
                # 同月份多筆同廠商同銀行同金額：合併避免 UNIQUE 衝突
                continue
            seen_check.add(key)
            check_records.append({
                "issue_month": accrual_month,
                "vendor": vendor,
                "amount": amount,
                "bank": bank,
                "note": note_text,
            })
            n_check += 1
        else:
            rec = {
                "clinic_id": clinic_id,
                "expense_date": expense_date,
                "description": desc,
                "amount": amount,
                "note": row_note,
                "accrual_month": accrual_month,
            }
            rec["raw_row_hash"] = _row_hash_cash(rec)
            cash_records.append(rec)
            n_cash += 1
    return n_cash, n_check


# ─── 合約支出（橫向月度表 → 長表）─────────────────────


def parse_contract_expense(
    file_obj: IO,
    source_filename: str,
    clinic_id: int,
) -> list[dict]:
    """
    解析合約支出 xlsx（橫向月度表）。

    結構（澤豐）：
      R0: 表頭（廠商名稱列）
      R1+: 列 = YYYYMM (民國)，欄 = 各廠商金額
      最後若干欄是「月總」「年總支出」等彙總欄，需略過
      可能有「房租(玉)」這類含括號的廠商名

    結構（澤沛）：
      多段表頭（R1=備註行 R2=廠商行；115年表頭在 R17/R18）
      可能含 114年下半年資料

    策略：
      1. 找所有看起來是月份的列（C0 形如 11501-11512 或 11401-11412）
      2. 由該列向上找最近一個「廠商表頭」列（含「簽口」/「叫貨」/「房租」等）
      3. 對每個 (月份, 廠商) cell 抓金額；月總欄略過

    v18：讀**全部 sheet**（116 年會新增「116合約支出」sheet）；月份列自帶民國年，
    跨 sheet 以 (月份, 廠商) 去重（先出現者優先）。
    """
    records: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for _sheet_name, df in read_all_sheets(file_obj).items():
        _collect_contract_rows(df, clinic_id, records, seen)
    return records


def _collect_contract_rows(
    df: pd.DataFrame, clinic_id: int, records: list[dict], seen: set[tuple[str, str]]
) -> None:
    """單一 sheet 的橫向月度表 → 追加到 records。"""
    # 找出所有月份列（C0 像 11501）
    month_pattern = re.compile(r"^(\d{3})(\d{2})\.?\d*$")  # 11501 或 11501.0
    month_rows: list[tuple[int, str]] = []
    for r in range(df.shape[0]):
        v = df.iloc[r, 0]
        if pd.isna(v):
            continue
        s = str(v).strip()
        m = month_pattern.match(s)
        if m:
            roc_y = int(m.group(1))
            mo = int(m.group(2))
            if 1 <= mo <= 12 and 100 <= roc_y <= 130:
                ad_y = roc_y + 1911
                month_rows.append((r, f"{ad_y:04d}-{mo:02d}-01"))

    # 對每個月份列，找該列上方最近一個「廠商表頭列」
    # 廠商列特徵：欄位含「簽口」、「叫貨」、「房租」、「合約」、「應收帳款」
    vendor_keywords = ("簽口", "叫貨", "房租", "合約", "通知書", "通知單", "明細")

    def find_vendor_header(row_idx: int) -> dict[int, str] | None:
        """從 row_idx 往上找含「簽口」「房租」等關鍵字的列，回傳 {col: vendor_name}"""
        for r in range(row_idx - 1, -1, -1):
            cells = df.iloc[r]
            keyword_hits = sum(
                1 for v in cells
                if pd.notna(v) and any(k in str(v) for k in vendor_keywords)
            )
            if keyword_hits >= 2:
                vendors = {}
                for c, v in enumerate(cells):
                    if pd.isna(v):
                        continue
                    name = str(v).strip()
                    if not name:
                        continue
                    # 排除「月總/年總」彙總欄
                    if any(skip in name for skip in (
                        "月總", "年總", "年平均", "支出", "記帳方式"
                    )):
                        continue
                    # 排除「電子發票」「收款單」等備註行（通常含 *0.93 等）
                    if "*" in name or name.startswith("11"):
                        continue
                    # 留下含關鍵字的合法廠商
                    if any(k in name for k in vendor_keywords) or len(name) <= 12:
                        vendors[c] = name
                return vendors
        return None

    for row_idx, service_month in month_rows:
        vendor_map = find_vendor_header(row_idx)
        if not vendor_map:
            continue
        for col, vendor in vendor_map.items():
            if col >= df.shape[1]:
                continue
            val = df.iloc[row_idx, col]
            if pd.isna(val):
                # 留空 = 該月該廠商資料未填（不寫入；完整度診斷會抓出來）
                continue
            amount = _to_float(val)
            if amount is None:
                # 非數字（標題殘留等）才跳過；0 視為「已填」要寫入，
                # 供完整度診斷判定「填 0 算完整、留空才算缺」
                continue
            key = (service_month, vendor)
            if key in seen:
                continue
            seen.add(key)
            records.append({
                "clinic_id": clinic_id,
                "service_month": service_month,
                "vendor": vendor,
                # 合約款都是整數 NTD；用 int(round(...)) 避免 excel 浮點誤差
                # （如 73963.000000001 會被舊邏輯 round to 73963.00 但 int() 截成 73962）
                "amount": int(round(amount)),
                "note": None,
            })


# ─── 支票支出 (check_expense) ───────────────────────────


# 銀行短碼 → 全名（院長指示忽略「延」字）
_BANK_MAP = {
    "玉": "玉山", "玉延": "玉山",
    "中": "中信", "中延": "中信",
}


def _merge_check_records(records: list[dict]) -> list[dict]:
    """同 (issue_month, vendor, bank) 多張支票 → 合併加總。

    check_expense 表 UNIQUE(issue_month, vendor, bank)（當初假設每月每廠商
    每銀行一張支票）；廠商同月開兩張（如 11508 順天中信 10,479+1,449）時，
    同批 upsert 重複鍵會報 21000「cannot affect row a second time」。
    以檔案為準合併金額，note 保留各張明細供對帳。
    """
    merged: dict[tuple, dict] = {}
    for r in records:
        key = (r["issue_month"], r["vendor"], r["bank"])
        cur = merged.get(key)
        if cur is None:
            merged[key] = dict(r, _amounts=[r["amount"]])
            continue
        cur["_amounts"].append(r["amount"])
        cur["amount"] += r["amount"]
        extra_note = r.get("note")
        if extra_note and extra_note not in (cur.get("note") or ""):
            cur["note"] = f"{cur['note']}；{extra_note}" if cur.get("note") else extra_note
    out = []
    for rec in merged.values():
        amounts = rec.pop("_amounts")
        if len(amounts) > 1:
            detail = f"{len(amounts)}張合併：" + "+".join(f"{a:,}" for a in amounts)
            rec["note"] = f"{rec['note']}；{detail}" if rec.get("note") else detail
        out.append(rec)
    return out


def parse_check_expense(file_obj: IO, source_filename: str) -> list[dict]:
    """
    解析 @@支票支出115.xlsx 共用檔。

    結構：
      R1: 表頭（廠商/金額/銀行 重複出現）
      R2+: 列 = 民國年/月（如 115/01），每列多組「廠商/金額/銀行」三聯欄

    策略：
      1. R1 找出所有「廠商」欄索引（值 == '廠商'）
      2. 每個廠商欄 c → 金額 c+1 → 銀行 c+2（但實際 layout 有變動，需動態識別）
      3. 對每個資料列，掃所有 (廠商, 金額, 銀行) 三聯，若三者皆有效則收一筆

    院長指示：忽略「玉延/中延」的「延」字，按金額對帳即可。

    v18：sheet 不再寫死「支票支出表115」——讀所有名稱符合「支票支出表NNN」的 sheet
    （沒有符合的就讀第 1 個 sheet）；列本身帶民國年月。
    （備註：UI 已改由「現金支出」描述「支票-」開頭自動分流，本函式僅保留備援。）
    """
    sheets = read_all_sheets(file_obj)
    targets = [df for sn, df in sheets.items() if re.match(r"^\s*支票支出表\s*\d{3}", str(sn))]
    if not targets and sheets:
        targets = [next(iter(sheets.values()))]

    records: list[dict] = []
    seen: set[tuple[str, str, str, int]] = set()
    for df in targets:
        _collect_check_rows(df, records, seen)
    return _merge_check_records(records)


def _collect_check_rows(
    df: pd.DataFrame, records: list[dict], seen: set[tuple[str, str, str, int]]
) -> None:
    if df.shape[0] < 3:
        return

    # R1 找「廠商」欄；金額在 +1，銀行在 +2
    header = df.iloc[1]
    vendor_cols: list[int] = []
    for c in range(df.shape[1] - 2):
        if pd.notna(header[c]) and str(header[c]).strip() == "廠商":
            vendor_cols.append(c)

    month_re = re.compile(r"^(\d{3})/(\d{1,2})$")

    for r in range(2, df.shape[0]):
        cell = df.iloc[r, 0]
        if pd.isna(cell):
            continue
        m = month_re.match(str(cell).strip())
        if not m:
            continue
        roc_y, mo = int(m.group(1)), int(m.group(2))
        if not (100 <= roc_y <= 130 and 1 <= mo <= 12):
            continue
        ad_y = roc_y + 1911
        issue_month = f"{ad_y:04d}-{mo:02d}-01"

        for vc in vendor_cols:
            vendor = _norm_str(df.iloc[r, vc])
            amount = _to_int(df.iloc[r, vc + 1])
            bank_raw = _norm_str(df.iloc[r, vc + 2]) if vc + 2 < df.shape[1] else None
            if not vendor or amount <= 0 or not bank_raw:
                continue
            bank = _BANK_MAP.get(bank_raw, bank_raw)
            if bank not in ("玉山", "中信"):
                continue
            key = (issue_month, vendor, bank, amount)
            if key in seen:
                continue
            seen.add(key)
            records.append({
                "issue_month": issue_month,
                "vendor": vendor,
                "amount": amount,
                "bank": bank,
                "note": (
                    f"原始銀行欄: {bank_raw}（含『延』字，已忽略）"
                    if "延" in bank_raw else None
                ),
            })


# ─── 調貨整理 (inventory_transfer) ───────────────────────


# 月份區塊標題：'11501調貨整理'
_TRANSFER_MONTH_RE = re.compile(r"^(\d{3})(\d{2})\s*調貨整理")


def parse_inventory_transfer(
    file_obj: IO,
    source_filename: str,
    clinic_zefeng_id: int,
    clinic_zepei_id: int,
) -> list[dict]:
    """
    解析調貨整理 xlsx。

    結構（一年一檔，多月區塊堆疊）：
      R: '{ROCYM}調貨整理'  (區塊標題)
      R+1: 'X pay Y' | 空 | ... | 'Y pay X'
      R+2 ...: 商品名(C0) / 數量(C1)  ||  商品名(C6) / 數量(C7)
      （區塊間有空白列）

    左欄組（C0/C1）= 「澤沛 pay 澤豐」→ 從 澤豐 → 澤沛 調撥（澤豐出貨給澤沛，澤沛欠錢）
    右欄組（C6/C7）= 「澤豐 pay 澤沛」→ 從 澤沛 → 澤豐 調撥

    Args:
        clinic_zefeng_id: 澤豐 clinic_id
        clinic_zepei_id: 澤沛 clinic_id

    Returns:
        list[dict] 對應 inventory_transfer 表（amount/unit_price 暫 None）

    v18：讀**全部 sheet**（116 年會新增「116調貨整理」sheet）；區塊標題自帶民國年月。
    """
    records: list[dict] = []
    for _sheet_name, df in read_all_sheets(file_obj).items():
        _collect_transfer_rows(df, clinic_zefeng_id, clinic_zepei_id, records)
    return records


def _collect_transfer_rows(
    df: pd.DataFrame, clinic_zefeng_id: int, clinic_zepei_id: int, records: list[dict]
) -> None:
    """單一 sheet（多月區塊堆疊）→ 追加到 records。"""
    ncol = df.shape[1]

    def _clinic_of(text: str) -> int | None:
        """從表頭片語判斷診所：含『澤豐』→澤豐、含『澤沛』→澤沛。"""
        if "澤豐" in text:
            return clinic_zefeng_id
        if "澤沛" in text:
            return clinic_zepei_id
        return None

    current_month: str | None = None
    # 每月區塊的欄位群組：list of (item_col, qty_col, from_id, to_id)
    # 由「pay」表頭列動態偵測，不寫死欄號（檔案排版曾為 C0/C1 + C4/C5，
    # 早期版誤寫死 C6/C7 導致右欄『澤豐 pay 澤沛』整組讀不到）。
    groups: list[tuple[int, int, int, int]] = []

    for r in range(df.shape[0]):
        c0 = df.iloc[r, 0] if ncol > 0 else None
        c0_str = str(c0).strip() if pd.notna(c0) else ""

        # 月份區塊標題
        m = _TRANSFER_MONTH_RE.match(c0_str)
        if m:
            roc_y, mo = int(m.group(1)), int(m.group(2))
            ad_y = roc_y + 1911
            current_month = f"{ad_y:04d}-{mo:02d}-01"
            groups = []  # 等 'pay' 表頭列重新偵測欄位
            continue

        # 表頭列：掃整列找含『pay』的儲存格，逐一解析方向與欄位
        # 「A pay B」語意：A 付錢給 B → 貨從 B → A（from=B, to=A）。
        cells = [
            (c, str(df.iloc[r, c]).strip())
            for c in range(ncol) if pd.notna(df.iloc[r, c])
        ]
        pay_cells = [(c, v) for c, v in cells if "pay" in v.lower()]
        if pay_cells:
            new_groups: list[tuple[int, int, int, int]] = []
            for c, v in pay_cells:
                parts = re.split(r"pay", v, flags=re.I)
                payer = _clinic_of(parts[0]) if parts else None
                supplier = _clinic_of(parts[1]) if len(parts) > 1 else None
                if payer and supplier and c + 1 < ncol:
                    # item_col=c, qty_col=c+1, from=supplier(出貨方), to=payer(付款方)
                    new_groups.append((c, c + 1, supplier, payer))
            if new_groups:
                groups = new_groups
            continue

        if not (groups and current_month):
            continue

        # 資料列：依各群組欄位收錄
        for item_col, qty_col, from_id, to_id in groups:
            item = _norm_str(df.iloc[r, item_col])
            qty = _to_float(df.iloc[r, qty_col])
            if item and qty and qty > 0:
                records.append({
                    "transfer_month": current_month,
                    "from_clinic_id": from_id,
                    "to_clinic_id": to_id,
                    "item": item,
                    "qty": round(qty, 2),
                    "unit_price": None,
                    "amount": None,
                })
