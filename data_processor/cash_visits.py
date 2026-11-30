"""
醫師自費統計逐筆匯入處理（Sprint 2.6）

對應資料字典 §3.4 / schema doctor_cash_visits

檔案結構：
  R0: 機構碼 + 診所名
  R1: "115年MM月01日至XX日醫師自費業績門診統計報表(醫師名)"
  R2: 列印日期 / 列印人員
  R3: 表頭
  R4-Rn: 逐筆病患就診明細
  最後一列: C0='總計'，各欄位為加總

欄位（v17 起依「表頭列」辨識欄位位置，不再寫死 C6-C17；表頭列＝含「病歷號」與「自費合計」的那一列）：
  日期 → visit_date（民國 115/03/05）
  病歷號 → chart_no
  姓名 → ⛔ 不寫入（隱私）
  病名 → diagnosis
  用藥 → prescription
  醫師(銷售人) → 用來 cross-check 檔名解析的醫師
  掛號費 → registration
  內服藥 → internal_drug
  外用藥 → external_drug
  針灸費 → acupuncture
  傷科費 → trauma
  脫臼費 → dislocation
  保養費 → wellness
  飲片費 → herb_decoction
  代煎費 → decoction_fee   ⭐ v17 新增（院長 2026-12-01）：醫資系統新版報表多出此欄（位於 檢驗費 與 其它 之間），
                           總計列通常標「不記」；有數字時照實匯入，抽成率預設 0%（不計獎金）。
                           表頭若沒有「代煎費」但費用區塊內有一欄「無標題／未知名稱」，視為代煎費。
  診察費 → consult
  檢驗費 → lab
  其它 → other
  自費合計 → cash_total
  地址／電話（澤豐） → ⛔ 不寫入（隱私）
  找不到表頭列時退回舊版固定欄位（C0-C17）。

檔名規則（多種格式並存；醫師姓名 2~4 個中文字，任何醫師主檔內的醫師都可，
2026-11-06 起不再寫死三位醫師——新進醫師如蔣慈芳建檔後即可辨識）：
  澤豐：澤豐{醫師}醫師自費統計{YYYYMM}.xlsx
        {醫師}醫師自費統計{YYYYMM}.xlsx     (呂敏盛無「澤豐」前綴)
  澤沛：{YYYYMM}月自費-{姓}.xlsx             (11501；單字簡稱→以醫師主檔姓氏唯一對應)
        {YYYYMM}自費-{姓}.xlsx               (11502+)
        {YYYYMM}{姓}醫師自費統計.xlsx        (11410 短名)
        {YYYYMM}{醫師}醫師自費統計.xlsx      (11412)
        澤沛{醫師}醫師自費統計{YYYYMM}.xlsx (相容)
  副檔名 .xls／.xlsx 皆可（醫資系統匯出的 .xls 實為 xlsx 內容，pandas 依內容自動判斷）。

⚠️ 隱私：姓名/地址/電話一律不寫入 DB
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import IO

import pandas as pd


# 舊版固定欄位（找不到表頭列時的 fallback）
CASH_COLS = {
    "日期": 0, "病歷號": 1, "姓名": 2, "病名": 3, "用藥": 4, "醫師": 5,
    "掛號費": 6, "內服藥": 7, "外用藥": 8, "針灸費": 9, "傷科費": 10,
    "脫臼費": 11, "保養費": 12, "飲片費": 13, "診察費": 14, "檢驗費": 15,
    "其它": 16, "自費合計": 17,
}

# 表頭文字（去除所有空白/全形空白後）→ 內部欄位名；底線開頭＝只用於辨識、不寫入 DB
HEADER_TO_FIELD = {
    "日期": "visit_date", "病歷號": "chart_no", "姓名": "_name",
    "病名": "diagnosis", "用藥": "prescription",
    "醫師": "_doctor", "醫師(銷售人)": "_doctor", "醫師（銷售人）": "_doctor",
    "掛號費": "registration", "內服藥": "internal_drug", "外用藥": "external_drug",
    "針灸費": "acupuncture", "傷科費": "trauma", "脫臼費": "dislocation",
    "保養費": "wellness", "飲片費": "herb_decoction",
    "代煎費": "decoction_fee",
    "診察費": "consult", "檢驗費": "lab", "其它": "other", "其他": "other",
    "自費合計": "cash_total", "地址": "_addr", "電話": "_phone",
}

# 舊版 11 個抽成欄位（順序固定：raw_row_hash 用，不可變動，否則舊資料會被視為新列重複匯入）
COMMISSION_FIELDS = [
    "registration", "internal_drug", "external_drug", "acupuncture", "trauma",
    "dislocation", "wellness", "herb_decoction", "consult", "lab", "other",
]
# v17 新增：代煎費（抽成率預設 0%）。hash 只在金額 ≠ 0 時才納入 → 既有資料 hash 不變
DECOCTION_FIELD = "decoction_fee"
ALL_FEE_FIELDS = COMMISSION_FIELDS + [DECOCTION_FIELD]
# 表頭驅動必備的欄位（缺任一即視為格式不符）
REQUIRED_FIELDS = ["visit_date", "chart_no", "_doctor", "cash_total"] + COMMISSION_FIELDS
# 總計列的「不列入統計」文字（視為 0）
_NOT_COUNTED_TOKENS = ("-", "—", "不計", "不記", "不列", "N/A")


# 單字簡稱 → 全名（歷史檔名慣例；有傳入 known_doctors 時以醫師主檔姓氏唯一對應為優先）
_DOCTOR_SHORTHAND = {"周": "周明毅", "胡": "胡舒婷", "呂": "呂敏盛"}
_CJK = r"[一-鿿]"
_NAME = rf"({_CJK}{{2,4}})"          # 醫師全名 2~4 字
_SURNAME = rf"({_CJK})"              # 單字簡稱


def _resolve_shorthand(ch: str, known_doctors=None) -> str:
    """單字簡稱 → 醫師全名：醫師主檔中同姓氏恰一位 → 採用；多位 → 要求改用全名；
    無法對應時退回歷史慣例表。"""
    if known_doctors:
        hits = sorted({n for n in known_doctors if n and str(n)[0] == ch})
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise ValueError(
                f"檔名簡稱「{ch}」對應多位醫師（{'、'.join(hits)}），請改用完整姓名命名檔案"
            )
    if ch in _DOCTOR_SHORTHAND:
        return _DOCTOR_SHORTHAND[ch]
    raise ValueError(f"檔名簡稱「{ch}」無法對應醫師主檔內任何醫師，請改用完整姓名命名檔案")


def _to_int(v) -> int:
    if pd.isna(v):
        return 0
    if isinstance(v, str):
        s = v.replace(",", "").strip()
        if not s or s in _NOT_COUNTED_TOKENS:
            return 0
        try:
            return int(float(s))
        except ValueError:
            return 0
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _roc_to_iso(s: str) -> str | None:
    """115/03/05 → 2026-03-05"""
    if not s or pd.isna(s):
        return None
    s = str(s).strip()
    m = re.match(r"(\d{2,3})/(\d{1,2})/(\d{1,2})", s)
    if not m:
        return None
    yr = int(m.group(1)) + 1911
    return f"{yr:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def clinic_hint_from_filename(filename: str) -> str | None:
    """
    從檔名推測該屬於哪家診所，用於 UI 防範誤選診所。
    回傳 '澤豐' / '澤沛' / None（無法判斷）。
    """
    name = Path(filename).stem
    if name.startswith("澤豐"):
        return "澤豐"
    if name.startswith("澤沛"):
        return "澤沛"
    # 澤沛短名格式（11501月自費-周 / 11503自費-胡）
    if re.match(rf"^\d{{5}}(?:月)?自費-{_CJK}$", name):
        return "澤沛"
    # 11410短名（11410周醫師自費統計）
    if re.match(rf"^\d{{5}}{_CJK}醫師自費統計$", name):
        return "澤沛"
    # YYYYMM 在前 + 醫師全名（11412周明毅醫師自費統計）→ 澤沛慣例
    if re.match(rf"^\d{{5}}{_CJK}{{2,4}}醫師自費統計$", name):
        return "澤沛"
    # 醫師完整名無前綴 + YYYYMM 在後（如「呂敏盛醫師自費統計11503」）→ 慣例為澤豐
    if re.match(rf"^{_CJK}{{2,4}}醫師自費統計\d{{5}}$", name):
        return "澤豐"
    return None


def parse_filename(filename: str, known_doctors=None) -> dict:
    """
    從檔名解析醫師、服務月份。醫師姓名不寫死（任何 2~4 字中文名皆可，
    呼叫端再以醫師主檔核對）；單字簡稱以 known_doctors（醫師主檔姓名清單）姓氏唯一對應。

    Returns:
        {'doctor': '周明毅', 'yyyymm': '11503', 'service_month': '2026-03-01'}

    Raises:
        ValueError: 檔名格式無法識別 / 簡稱無法對應
    """
    name = Path(filename).stem.strip()  # 去 .xlsx／.xls

    # 模式 1: 澤沛短名 — 11501月自費-周 / 11503自費-胡
    m = re.match(rf"^(\d{{5}})(?:月)?自費-{_SURNAME}$", name)
    if m:
        return _build_meta(_resolve_shorthand(m.group(2), known_doctors), m.group(1))

    # 模式 2: 完整名 — 澤豐周明毅醫師自費統計11503 / 周明毅醫師自費統計11503 /
    #         澤沛胡舒婷醫師自費統計11503 / 澤豐蔣慈芳醫師自費統計11510
    m = re.match(rf"^(?:澤豐|澤沛)?{_NAME}醫師自費統計(\d{{5}})$", name)
    if m:
        return _build_meta(m.group(1), m.group(2))

    # 模式 3: 11410短名 — 11410周醫師自費統計
    m = re.match(rf"^(\d{{5}}){_SURNAME}醫師自費統計$", name)
    if m:
        return _build_meta(_resolve_shorthand(m.group(2), known_doctors), m.group(1))

    # 模式 4: YYYYMM 在前 + 醫師全名 — 11412周明毅醫師自費統計
    m = re.match(rf"^(\d{{5}}){_NAME}醫師自費統計$", name)
    if m:
        return _build_meta(m.group(2), m.group(1))

    raise ValueError(
        f"檔名格式不符自費統計規則：{name}（可用格式：澤豐{{醫師}}醫師自費統計{{民國年月}}、"
        f"{{民國年月}}自費-{{姓}}、{{民國年月}}{{醫師}}醫師自費統計）"
    )


def _build_meta(doctor: str, yyyymm: str) -> dict:
    roc_y, roc_m = int(yyyymm[:3]), int(yyyymm[3:])
    service_month = f"{roc_y + 1911:04d}-{roc_m:02d}-01"
    return {"doctor": doctor, "yyyymm": yyyymm, "service_month": service_month}


def _row_hash(rec: dict) -> str:
    """用 (clinic_id, doctor_id, visit_date, chart_no, 各金額) 雜湊防重複匯入"""
    parts = [
        str(rec.get("clinic_id") or ""),
        str(rec.get("doctor_id") or ""),
        str(rec.get("visit_date") or ""),
        str(rec.get("chart_no") or ""),
        str(rec.get("cash_total") or ""),
    ]
    parts.extend(str(rec.get(f) or 0) for f in COMMISSION_FIELDS)
    # v17：代煎費 ≠ 0 才納入雜湊 → 舊檔（無此欄）重傳仍判定重複、不會重複匯入
    if rec.get(DECOCTION_FIELD):
        parts.append(f"{DECOCTION_FIELD}={rec[DECOCTION_FIELD]}")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _norm_header(v) -> str:
    """表頭格字串：去除所有空白（含全形空白）、全形括號轉半形。"""
    if v is None or pd.isna(v):
        return ""
    return re.sub(r"[\s　]+", "", str(v)).replace("（", "(").replace("）", ")")


def _locate_columns(df: pd.DataFrame) -> tuple[int, dict[str, int], list[str]]:
    """
    找表頭列並建立 {內部欄位: 欄索引}。回傳 (表頭列索引, cols, notes)。

    - 表頭列＝前 8 列中同時含「病歷號」與「自費合計」者
    - 費用區塊（掛號費 ～ 自費合計 之間）內若有「無標題／未知名稱」的欄，且表頭沒有「代煎費」
      → 視為代煎費（醫資系統新版報表在 檢驗費 與 其它 之間插入代煎費欄）
    - 找不到表頭列 → 退回舊版固定欄位 CASH_COLS（表頭列視為 R3、資料自 R4 起）
    """
    notes: list[str] = []
    header_idx = None
    for r in range(min(8, df.shape[0])):
        cells = [_norm_header(df.iloc[r, c]) for c in range(df.shape[1])]
        if "病歷號" in cells and "自費合計" in cells:
            header_idx = r
            break

    if header_idx is None:
        cols = {
            "visit_date": CASH_COLS["日期"], "chart_no": CASH_COLS["病歷號"],
            "_doctor": CASH_COLS["醫師"], "diagnosis": CASH_COLS["病名"],
            "prescription": CASH_COLS["用藥"], "registration": CASH_COLS["掛號費"],
            "internal_drug": CASH_COLS["內服藥"], "external_drug": CASH_COLS["外用藥"],
            "acupuncture": CASH_COLS["針灸費"], "trauma": CASH_COLS["傷科費"],
            "dislocation": CASH_COLS["脫臼費"], "wellness": CASH_COLS["保養費"],
            "herb_decoction": CASH_COLS["飲片費"], "consult": CASH_COLS["診察費"],
            "lab": CASH_COLS["檢驗費"], "other": CASH_COLS["其它"],
            "cash_total": CASH_COLS["自費合計"],
        }
        notes.append("找不到表頭列，採舊版固定欄位（C0-C17）")
        return 3, cols, notes

    cols: dict[str, int] = {}
    unknown: list[tuple[int, str]] = []
    for c in range(df.shape[1]):
        h = _norm_header(df.iloc[header_idx, c])
        field = HEADER_TO_FIELD.get(h)
        if field is None and "代煎" in h:
            field = DECOCTION_FIELD
        if field is None:
            unknown.append((c, h))
        elif field not in cols:          # 同名重複只取第一個
            cols[field] = c

    missing = [f for f in REQUIRED_FIELDS if f not in cols]
    if missing:
        raise ValueError(
            "表頭缺少欄位：" + "、".join(
                next((k for k, v in HEADER_TO_FIELD.items() if v == f), f) for f in missing
            )
        )

    # 費用區塊內的未知欄 → 代煎費（只接受恰 1 欄；0 欄＝舊版報表，無代煎費）
    lo, hi = cols["registration"], cols["cash_total"]
    unknown_in_block = [(c, h) for c, h in unknown if lo < c < hi]
    if DECOCTION_FIELD not in cols and unknown_in_block:
        if len(unknown_in_block) == 1:
            c, h = unknown_in_block[0]
            cols[DECOCTION_FIELD] = c
            label = h or "（無標題）"
            notes.append(f"表頭無「代煎費」，費用區第 {c + 1} 欄「{label}」視為代煎費")
        else:
            raise ValueError(
                "費用區塊有多個無法辨識的欄位："
                + "、".join(f"第 {c + 1} 欄「{h or '（無標題）'}」" for c, h in unknown_in_block)
            )
    elif unknown_in_block:
        notes.append(
            "費用區另有未知欄位（忽略）：" + "、".join(h or "（無標題）" for _, h in unknown_in_block)
        )
    return header_idx, cols, notes


def parse_cash_visits(
    file_obj: IO,
    source_filename: str,
    clinic_id: int,
    doctor_id: int,
    expected_doctor_name: str | None = None,
) -> tuple[list[dict], dict]:
    """
    解析一份醫師自費統計 xlsx，回傳 (records, totals_check)。

    Args:
        file_obj: file-like (Streamlit uploader)
        source_filename: 原始檔名（diagnostic）
        clinic_id: clinics.id
        doctor_id: doctors.id（呼叫端依檔名解析）
        expected_doctor_name: （選填）若提供，驗證「醫師(銷售人)」欄是否一致

    Returns:
        records: list[dict]，每筆對應 doctor_cash_visits 一個 row
                  （不含姓名/地址/電話；一律含 decoction_fee，舊版報表為 0）
        totals_check: {
          'parsed_total_raw':      逐筆 cash_total SUM（含掛號）,
          'parsed_total_excl_reg': 同上 − 掛號費,
          'file_total':            檔案最後「總計」列的 自費合計,
          'parsed_count':          len(records),
          'registration_handling': '含掛號' / '不含掛號' / '對不上',
          'by_field' / 'file_by_field' / 'field_diffs',
          'has_decoction_col':     檔案是否有代煎費欄,
          'decoction_total':       代煎費逐筆 SUM,
          'notes':                 欄位辨識備註（如「第 17 欄無標題視為代煎費」）,
          'matches':               bool（合計是否相符）,
        }

    Raises:
        ValueError: 檔案結構錯、找不到表頭/總計列、醫師不符
    """
    file_obj.seek(0)
    df = pd.read_excel(file_obj, sheet_name=0, header=None)

    header_idx, cols, notes = _locate_columns(df)
    has_decoction_col = DECOCTION_FIELD in cols

    # 找「總計」列（表頭列之後）
    total_row_idx = None
    for r in range(header_idx + 1, df.shape[0]):
        v = df.iloc[r, 0]
        if pd.notna(v) and "總計" in str(v):
            total_row_idx = r
            break
    if total_row_idx is None:
        raise ValueError(f"{source_filename}：找不到「總計」列")

    def cell(r: int, field: str):
        c = cols.get(field)
        return None if c is None or c >= df.shape[1] else df.iloc[r, c]

    records = []
    seen_doctors = set()

    for r in range(header_idx + 1, total_row_idx):
        date_iso = _roc_to_iso(cell(r, "visit_date"))
        if not date_iso:
            continue  # 空白列或無效日期，略過
        chart_no = _to_int(cell(r, "chart_no"))  # 0 也允許

        doc = cell(r, "_doctor")
        if doc is not None and pd.notna(doc):
            seen_doctors.add(str(doc).strip())

        rec = {
            "clinic_id": clinic_id,
            "doctor_id": doctor_id,
            "visit_date": date_iso,
            "chart_no": chart_no,
            "diagnosis": _str_or_none(cell(r, "diagnosis")),
            "prescription": _str_or_none(cell(r, "prescription")),
        }
        for f in ALL_FEE_FIELDS:
            rec[f] = _to_int(cell(r, f)) if f in cols else 0
        rec["cash_total"] = _to_int(cell(r, "cash_total"))
        rec["raw_row_hash"] = _row_hash(rec)
        records.append(rec)

    # 醫師一致性檢查
    if expected_doctor_name and seen_doctors:
        unexpected = seen_doctors - {expected_doctor_name}
        if unexpected:
            raise ValueError(
                f"{source_filename}：檔內醫師欄位含 {unexpected}，"
                f"但檔名指向 {expected_doctor_name}"
            )

    # 總計驗證
    # ⚠️ 檔案「總計列」自費合計 不一定含掛號費（掛號費格標「不計」或空）
    # 所以對帳邏輯：各費用欄 SUM 對齊；cash_total = 逐筆 SUM 或 逐筆 SUM − registration
    file_total = _to_int(cell(total_row_idx, "cash_total"))

    parsed_total_raw = sum(r["cash_total"] for r in records)
    parsed_total_excl_reg = parsed_total_raw - sum(r["registration"] for r in records)

    fee_fields = [f for f in ALL_FEE_FIELDS if f in cols]
    by_field = {f: sum(r[f] for r in records) for f in fee_fields}
    file_by_field = {f: _to_int(cell(total_row_idx, f)) for f in fee_fields}

    def _not_counted(field: str) -> bool:
        """總計列該欄標「不計／不記」等文字 → 該欄不列入對帳（代煎費常見）"""
        v = cell(total_row_idx, field)
        return isinstance(v, str) and v.strip() in _NOT_COUNTED_TOKENS

    # 對帳：欄位差異（除 registration 與總計列標「不計」的欄）
    # 兩家檔案行為不同：
    #   澤沛：總計 自費合計 = 各項目 SUM 不含掛號費（掛號費標「不計」）
    #   澤豐：總計 自費合計 = 含掛號費的逐筆 cash_total SUM（掛號費空白）
    # 所以「合計對帳」只要 raw 或 excl_reg 任一等於 file_total 就視為一致
    field_diffs = {
        f: (by_field[f], file_by_field[f])
        for f in fee_fields
        if f != "registration" and not _not_counted(f) and by_field[f] != file_by_field[f]
    }
    cash_total_match = (
        parsed_total_excl_reg == file_total or parsed_total_raw == file_total
    )
    totals_inclusive_reg = parsed_total_raw == file_total  # 澤豐風格
    totals_exclusive_reg = parsed_total_excl_reg == file_total  # 澤沛風格

    totals = {
        "parsed_total_raw": parsed_total_raw,
        "parsed_total_excl_reg": parsed_total_excl_reg,
        "file_total": file_total,
        "parsed_count": len(records),
        "registration_handling": (
            "含掛號" if totals_inclusive_reg else
            "不含掛號" if totals_exclusive_reg else "對不上"
        ),
        "by_field": by_field,
        "file_by_field": file_by_field,
        "field_diffs": field_diffs,
        "has_decoction_col": has_decoction_col,
        "decoction_total": by_field.get(DECOCTION_FIELD, 0),
        "notes": notes,
        "cash_total_match": cash_total_match,
        "matches": cash_total_match,
    }
    return records, totals


def _str_or_none(v) -> str | None:
    if pd.isna(v):
        return None
    s = str(v).strip()
    return s if s else None
