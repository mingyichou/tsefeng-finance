"""
澤豐中醫水煎藥材費用統計表 → decoction_expense（v18，院長 2026-12-09）

背景：澤豐大量請澤沛煎煮患者的客製水藥並寄送到澤豐或患者家，產生的
藥材費＋代煎費＋運費應由 **澤豐 支付給 澤沛**，納入每月「澤豐澤沛金流結算」
（豐PAY沛）。檔案由澤沛櫃台維護：
  `@澤豐中醫聯盟\\澤沛診所行政表單(櫃台電腦)\\行政&工作事項\\@澤豐中醫水煎藥材費用統計表.xlsx`

檔案結構（一年一個 sheet，sheet 名以民國年開頭，如「115澤豐中醫水煎藥材費用」；
明年新增「116…」sheet，本解析器**讀全部 sheet**）：
  R1: 「115年澤豐客製水藥藥材金額」（標題，略過）
  R2: 日期 | 姓名 | 水煎藥材+代煎費金額+運費      ← 表頭列（以「日期」＋「姓名」定位）
  R3+: 2026-11-19 | 陳玠宇 | 560（儲存格常是公式 =280+280，讀取值即可）
       …
       (空) | 月總結 | 3200（=SUM）                 ← 小計列，略過但留作對帳
       2026-12-05 | 林浩宏 | (空)                   ← 金額空白 → 略過並提示
  非患者列（如「藥材-川七 450」）一樣是澤豐應付的藥材費，照實收錄。

結算月份 settle_month ＝ 日期所屬月份（與檔內「月總結」分段一致）。
寫入採**全月覆蓋**（檔內出現的每個月份先刪再寫），與調貨整理相同，重傳即修正。
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import IO

import pandas as pd

SHEET_YEAR_RE = re.compile(r"^\s*(\d{3})")          # sheet 名開頭民國年：115澤豐中醫水煎藥材費用
_SUBTOTAL_TOKENS = ("總結", "合計", "小計", "總計")
_AMOUNT_HEADER_HINTS = ("金額", "費用", "水煎", "藥材")
_HEADER_SCAN_ROWS = 8


def _clean(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    try:
        if pd.isna(v):
            return ""
    except (TypeError, ValueError):
        pass
    return str(v).replace("　", " ").strip()


def _to_amount(v) -> int | None:
    """金額 → int；空白／非數字 → None。"""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, str):
        s = v.replace(",", "").strip()
        if not s:
            return None
        try:
            return int(round(float(s)))
        except ValueError:
            return None
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return None


def parse_cell_date(v, sheet_roc_year: int | None = None) -> date | None:
    """日期儲存格 → date。

    接受：Excel 真日期（datetime/Timestamp）、「115/11/19」「115.11.19」（民國）、
    「2026/11/19」（西元）、「11/19」「11月19日」（無年 → 用 sheet 名的民國年；
    沒有就用今年）。
    """
    if v is None:
        return None
    if isinstance(v, (datetime, pd.Timestamp)):
        if pd.isna(v):
            return None
        return v.date() if isinstance(v, datetime) else v.to_pydatetime().date()
    if isinstance(v, date):
        return v
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    s = _clean(v)
    if not s:
        return None
    m = re.match(r"^(\d{2,4})\s*[/\-.年]\s*(\d{1,2})\s*[/\-.月]\s*(\d{1,2})\s*日?$", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 1000:
            y += 1911
    else:
        m = re.match(r"^(\d{1,2})\s*[/\-.月]\s*(\d{1,2})\s*日?$", s)
        if not m:
            return None
        mo, d = int(m.group(1)), int(m.group(2))
        y = (sheet_roc_year + 1911) if sheet_roc_year else date.today().year
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def sheet_roc_year(sheet_name: str) -> int | None:
    m = SHEET_YEAR_RE.match(str(sheet_name))
    if not m:
        return None
    y = int(m.group(1))
    return y if 100 <= y <= 130 else None


def _locate_header(df: pd.DataFrame) -> tuple[int, int, int, int] | None:
    """回傳 (header_row, date_col, name_col, amount_col)；找不到 → None。"""
    for r in range(min(_HEADER_SCAN_ROWS, df.shape[0])):
        cells = {c: _clean(df.iat[r, c]) for c in range(df.shape[1])}
        date_col = next((c for c, v in cells.items() if v == "日期"), None)
        name_col = next((c for c, v in cells.items() if v == "姓名"), None)
        if date_col is None or name_col is None:
            continue
        amount_col = next(
            (c for c, v in cells.items()
             if c not in (date_col, name_col) and any(h in v for h in _AMOUNT_HEADER_HINTS)),
            None,
        )
        if amount_col is None:
            # 退路：姓名欄右邊第一個有標題的欄
            amount_col = next(
                (c for c, v in cells.items() if c > name_col and v), None
            )
        if amount_col is None:
            continue
        return r, date_col, name_col, amount_col
    return None


def parse_decoction_expense(
    file_obj: IO,
    source_filename: str,
    payer_clinic_id: int,
    payee_clinic_id: int,
) -> tuple[list[dict], dict]:
    """解析全部 sheet → (records, meta)。

    records（對應 decoction_expense 表）：
      expense_date / settle_month / patient_name / amount /
      payer_clinic_id（澤豐，付款方）/ payee_clinic_id（澤沛，煎藥方）/ note / source_filename
    meta：
      sheets        : [{sheet, roc_year, rows, skipped_reason}]
      subtotals     : [{sheet, row, label, amount, month}]  檔內「月總結」列（供對帳）
      no_amount     : [{sheet, row, date, name}]            有日期但金額空白 → 略過
      year_mismatch : [{sheet, row, date, name}]            日期年份 ≠ sheet 名年份
      by_month      : {settle_month: {"count": n, "total": sum}}
      subtotal_diff : [{month, file_subtotal, parsed_total}]  月總結 ≠ 逐筆加總（提示）
    """
    file_obj.seek(0)
    sheets = pd.read_excel(file_obj, sheet_name=None, header=None)

    records: list[dict] = []
    meta: dict = {
        "sheets": [], "subtotals": [], "no_amount": [],
        "year_mismatch": [], "by_month": {}, "subtotal_diff": [],
    }

    for sheet_name, df in sheets.items():
        roc_year = sheet_roc_year(sheet_name)
        info = {"sheet": sheet_name, "roc_year": roc_year, "rows": 0, "skipped_reason": None}
        loc = _locate_header(df) if df.shape[0] else None
        if loc is None:
            info["skipped_reason"] = "找不到「日期／姓名」表頭列"
            meta["sheets"].append(info)
            continue
        hdr, date_col, name_col, amount_col = loc

        # 「月總結」列是該段落（上方逐筆）的小計 → 以最近一筆資料的月份對應
        last_month: str | None = None
        seg_total = 0
        for r in range(hdr + 1, df.shape[0]):
            name = _clean(df.iat[r, name_col])
            raw_date = df.iat[r, date_col]
            amount = _to_amount(df.iat[r, amount_col])
            row_no = r + 1  # Excel 列號

            if name and any(t in name for t in _SUBTOTAL_TOKENS):
                meta["subtotals"].append({
                    "sheet": sheet_name, "row": row_no, "label": name,
                    "amount": amount, "month": last_month, "parsed_total": seg_total,
                })
                if amount is not None and last_month and amount != seg_total:
                    meta["subtotal_diff"].append({
                        "month": last_month, "file_subtotal": amount,
                        "parsed_total": seg_total, "sheet": sheet_name, "row": row_no,
                    })
                seg_total = 0
                continue

            d = parse_cell_date(raw_date, roc_year)
            if d is None:
                continue  # 空白列／標題殘留
            if amount is None or amount == 0:
                meta["no_amount"].append({
                    "sheet": sheet_name, "row": row_no, "date": d.isoformat(), "name": name,
                })
                continue
            if roc_year and d.year != roc_year + 1911:
                meta["year_mismatch"].append({
                    "sheet": sheet_name, "row": row_no, "date": d.isoformat(), "name": name,
                })

            settle_month = d.replace(day=1).isoformat()
            if settle_month != last_month:
                seg_total = 0
                last_month = settle_month
            seg_total += amount

            records.append({
                "expense_date": d.isoformat(),
                "settle_month": settle_month,
                "patient_name": name or "（未填姓名）",
                "amount": amount,
                "payer_clinic_id": payer_clinic_id,
                "payee_clinic_id": payee_clinic_id,
                "note": None,
                "source_filename": source_filename,
            })
            info["rows"] += 1
        meta["sheets"].append(info)

    by_month: dict[str, dict] = {}
    for rec in records:
        slot = by_month.setdefault(rec["settle_month"], {"count": 0, "total": 0})
        slot["count"] += 1
        slot["total"] += rec["amount"]
    meta["by_month"] = dict(sorted(by_month.items()))
    return records, meta


def summarize_decoction(rows: list[dict], fz_id: int, fp_id: int) -> dict:
    """結算頁用：decoction_expense 列 → 兩方向合計與明細。

    payer=澤豐、payee=澤沛 → 豐PAY沛（常態）；反向 → 沛PAY豐（保留彈性）。
    """
    feng_to_pei = 0
    pei_to_feng = 0
    detail: list[dict] = []
    for r in rows:
        amt = int(r.get("amount") or 0)
        payer, payee = r.get("payer_clinic_id"), r.get("payee_clinic_id")
        if payer == fz_id and payee == fp_id:
            direction = "豐PAY沛"
            feng_to_pei += amt
        elif payer == fp_id and payee == fz_id:
            direction = "沛PAY豐"
            pei_to_feng += amt
        else:
            continue
        detail.append({
            "方向": direction,
            "日期": r.get("expense_date"),
            "姓名/項目": r.get("patient_name"),
            "金額": amt,
            "備註": r.get("note") or "",
        })
    detail.sort(key=lambda x: (x["方向"], x["日期"] or ""))
    return {"feng_to_pei": feng_to_pei, "pei_to_feng": pei_to_feng, "detail": detail}
