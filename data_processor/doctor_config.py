"""
醫師配置日期版本化共用模組（v12）

醫師-診所角色（doctor_clinic）、診薪（doctor_session_fees）、
勞健保扣除額（doctor_insurance_deductions）自 v12 起皆帶
effective_from / effective_to 生效區間，本模組提供：

  - 月份界線與區間重疊判斷
  - doctor_clinic 依薪資月份過濾 + 同 (醫師,診所) 取最新生效列
  - 診薪解析：取「該月月底有效」的版本計整月
  - 勞健保扣除：
      勞保 = 按日比例（扣除額/30 × 當月在保天數；整月在保扣全額）
      健保 = 當月任一天在保即扣全額
  - migration 未跑時的 fallback（無日期欄位視為永久有效）

月份歸屬規則（與院長確認的語意）：
  - 角色列與該月有任何重疊 → 該月參與計算（診數本來就按實際看診）
  - 診薪/院長津貼採「該月最後一天有效」的版本計整月
    → 調參數請以月初（如 10/1）為生效日，才不會整月用新值
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta


# ─── v15 新制薪資參數（doctor_session_fees 新欄位；migration 未跑時的預設）───
# v16：加 sales_tier_mode（銷售獎金算法，院長 2026-11-06）
#   progressive＝累進級距：≤10 萬部分×r1 ＋ 10~15 萬部分×r2 ＋ >15 萬部分×r3
#   whole      ＝全額級距：銷售額 <10 萬 → 全額×r1；10 萬~<15 萬 → 全額×r2；≥15 萬 → 全額×r3
DEFAULT_SALARY_PARAMS: dict[str, float | str] = {
    "license_fee_base": 0,   # 執照費基數（元／週診；該院執照費 = 基數 × 該院週診數）
    "weekly_sessions_fz": 0, # 澤豐週診數（診／週）
    "weekly_sessions_fp": 0, # 澤沛週診數（診／週）
    "opening_fee": 0,        # 開診費（元／診，業績薪）
    "nhi_rate": 34.0,        # 健保抽成 %
    "sales_rate_1": 20.0,    # 銷售 ≤100,000 %
    "sales_rate_2": 23.0,    # 銷售 100,001~150,000 %
    "sales_rate_3": 25.0,    # 銷售 150,001+ %
    "operation_rate": 40.0,  # 操作（針灸+傷科+脫臼）%
    "sales_tier_mode": "progressive",  # 銷售獎金算法（v16）
}
SALARY_TEXT_FIELDS = ("sales_tier_mode",)
SALARY_NUMERIC_FIELDS = tuple(k for k in DEFAULT_SALARY_PARAMS if k not in SALARY_TEXT_FIELDS)
SALARY_PARAM_FIELDS = tuple(DEFAULT_SALARY_PARAMS)      # 全部（含 v16 文字欄）
SALARY_PARAM_FIELDS_V15 = SALARY_NUMERIC_FIELDS           # v15 既有欄（v16 migration 未跑時的 select）
SALES_TIER_MODES = ("progressive", "whole")
SALES_TIER_MODE_LABEL = {
    "progressive": "累進級距（各級距部分各自比例）",
    "whole": "全額級距（達到級距後全銷售額同一比例）",
}
WEEKLY_SESSIONS_FIELD = {"澤豐": "weekly_sessions_fz", "澤沛": "weekly_sessions_fp"}


def normalize_sales_tier_mode(v) -> str:
    """DB／UI 來的值 → 'progressive' | 'whole'（空值或未知一律累進）。"""
    s = str(v or "").strip().lower()
    return s if s in SALES_TIER_MODES else "progressive"


def license_fee_for_clinic(params: dict, clinic_short: str) -> int:
    """該院當月執照費 = 執照費基數 × 該院週診數（院長 2026-09-13：基數 1250、澤豐 6 診／澤沛 2 診
    → 澤豐 7,500、澤沛 2,500）。未知診所 → 0。"""
    key = WEEKLY_SESSIONS_FIELD.get(clinic_short)
    if not key:
        return 0
    return round(float(params.get("license_fee_base") or 0) * float(params.get(key) or 0))


# ─── 日期工具 ────────────────────────────────────────────────


def parse_date(v) -> date | None:
    """DB 回傳的 date 字串（或 None）轉 date。"""
    if v is None or v == "":
        return None
    if isinstance(v, date):
        return v
    return date.fromisoformat(str(v)[:10])


def month_bounds(service_month: str) -> tuple[date, date]:
    """'YYYY-MM-01' → (月初, 月底)"""
    start = date.fromisoformat(service_month)
    last = calendar.monthrange(start.year, start.month)[1]
    return start, date(start.year, start.month, last)


def row_overlaps_month(row: dict, m_start: date, m_end: date) -> bool:
    """生效區間與月份有任何重疊。無 effective_from 欄（未跑 migration）視為永久有效。"""
    ef_from = parse_date(row.get("effective_from"))
    ef_to = parse_date(row.get("effective_to"))
    if ef_from and ef_from > m_end:
        return False
    if ef_to and ef_to < m_start:
        return False
    return True


# ─── doctor_clinic 角色配置 ──────────────────────────────────


def active_dc_rows(dc_rows: list[dict], service_month: str) -> list[dict]:
    """
    過濾出該月有效的角色列；同 (doctor_id, clinic_id) 若有多列重疊
    （如月中調津貼），取 effective_from 最新的一列。
    """
    m_start, m_end = month_bounds(service_month)
    best: dict[tuple[int, int], dict] = {}
    for r in dc_rows:
        if not row_overlaps_month(r, m_start, m_end):
            continue
        key = (r["doctor_id"], r["clinic_id"])
        cur = best.get(key)
        if cur is None:
            best[key] = r
            continue
        new_from = parse_date(r.get("effective_from")) or date.min
        cur_from = parse_date(cur.get("effective_from")) or date.min
        if new_from > cur_from:
            best[key] = r
    return list(best.values())


def fetch_doctor_clinic(sb) -> list[dict]:
    """讀 doctor_clinic 含生效日期；migration 未跑時 fallback 舊欄位。"""
    try:
        return sb.table("doctor_clinic").select(
            "id, doctor_id, clinic_id, role, director_allowance, "
            "effective_from, effective_to, note"
        ).execute().data
    except Exception:
        return sb.table("doctor_clinic").select(
            "doctor_id, clinic_id, role, director_allowance"
        ).execute().data


# ─── 診薪版本 ────────────────────────────────────────────────


def fetch_session_fees(sb) -> list[dict]:
    """讀 doctor_session_fees；欄位逐級 fallback：
    v16 全欄（含 sales_tier_mode）→ v15 欄（無 v16 migration）→ 基本欄（無 v15）→ 表不存在回 []。"""
    base = "id, doctor_id, session_fee, effective_from, effective_to, note"
    for extra in (SALARY_PARAM_FIELDS, SALARY_PARAM_FIELDS_V15, ()):
        cols = base + (", " + ", ".join(extra) if extra else "")
        try:
            return sb.table("doctor_session_fees").select(cols).execute().data
        except Exception:
            continue
    return []


def _best_fee_row(fee_rows: list[dict], doctor_id: int, service_month: str) -> dict | None:
    """該醫師該月適用的薪資參數列 = effective_from ≤ 月底、取最新的一筆。"""
    _, m_end = month_bounds(service_month)
    best_row = None
    best_from = None
    for r in fee_rows:
        if r["doctor_id"] != doctor_id:
            continue
        ef_from = parse_date(r.get("effective_from")) or date.min
        if ef_from > m_end:
            continue
        if best_from is None or ef_from > best_from:
            best_from, best_row = ef_from, r
    return best_row


def resolve_salary_params(
    fee_rows: list[dict],
    doctors: dict[int, dict],
    doctor_id: int,
    service_month: str,
) -> dict:
    """
    該醫師該月適用薪資參數（v15）：{session_fee, license_fee, opening_fee, nhi_rate,
    sales_rate_1/2/3, operation_rate}。
    取歷史列中 effective_from ≤ 月底、最新的一筆；無任何歷史列 → 診薪 fallback
    doctors.session_fee、新制參數用 DEFAULT_SALARY_PARAMS；列上缺欄（migration 未跑）同預設。
    """
    params: dict = dict(DEFAULT_SALARY_PARAMS)
    row = _best_fee_row(fee_rows, doctor_id, service_month)
    if row is not None:
        params["session_fee"] = float(row.get("session_fee") or 0)
        for k in SALARY_NUMERIC_FIELDS:
            if row.get(k) is not None:
                params[k] = float(row[k])
        params["sales_tier_mode"] = normalize_sales_tier_mode(row.get("sales_tier_mode"))
    else:
        doc = doctors.get(doctor_id) or {}
        params["session_fee"] = float(doc.get("session_fee") or 0)
    return params


def resolve_session_fee(
    fee_rows: list[dict],
    doctors: dict[int, dict],
    doctor_id: int,
    service_month: str,
) -> float:
    """該醫師該月適用診薪（= resolve_salary_params()['session_fee']）。"""
    return resolve_salary_params(fee_rows, doctors, doctor_id, service_month)["session_fee"]


# ─── 勞健保扣除（按日比例）──────────────────────────────────


def insurance_segments(
    ins_rows: list[dict],
    clinic_id: int,
    doctor_id: int,
) -> list[dict]:
    """
    把該 (診所, 醫師) 的投保異動快照展開成時間軸段。

    快照語意（v12.1，院長裁定）：每筆 = 異動生效日起的完整狀態
    （勞保扣/健保扣/投保額），有效至**下一筆異動的前一天**；
    最後一筆無限期。退保 = 新增一筆該欄為 0 的異動，不用退保日。
    相容舊資料：若某筆自帶 effective_to 且早於下一筆，該筆提前結束，
    中間空窗視為未投保。

    Returns:
        [{"start": date, "end": date|None, "labor": int, "nhi": int, "base": int}]
        依 start 排序；end=None 表示無限期。
    """
    rows = sorted(
        (r for r in ins_rows
         if r["clinic_id"] == clinic_id and r["doctor_id"] == doctor_id),
        key=lambda r: parse_date(r.get("effective_from")) or date.min,
    )
    segments: list[dict] = []
    for i, r in enumerate(rows):
        start = parse_date(r.get("effective_from")) or date.min
        next_start = (
            parse_date(rows[i + 1].get("effective_from")) if i + 1 < len(rows) else None
        )
        end = previous_day(next_start) if next_start else None
        ef_to = parse_date(r.get("effective_to"))
        if ef_to and (end is None or ef_to < end):
            end = ef_to
        if end and end < start:
            continue
        segments.append({
            "start": start, "end": end,
            "labor": int(r.get("labor_deduction") or 0),
            "nhi": int(r.get("nhi_deduction") or 0),
            "base": int(r.get("insurance_base") or 0),
        })
    return segments


def insurance_for_month(
    ins_rows: list[dict],
    clinic_id: int,
    doctor_id: int,
    service_month: str,
) -> dict:
    """
    該 (主聘診所, 醫師, 月份) 的勞健保扣除（快照時間軸）。

    勞保：依天數比例 = round(扣除額 / 30 × 當月在保天數)；
          整月在保扣全額；同額相鄰段先合併（只改健保不影響勞保比例）；
          月中調額各段分別比例後加總。
    健保：當月任一天在保即扣全額（取該月最後一個健保>0 的快照值）。
    投保額：取該月最後一個投保額>0 的快照值（顯示用）。

    Returns:
        {"labor": int, "nhi": int, "base": int, "note": str | None}
    """
    m_start, m_end = month_bounds(service_month)

    overlapping = []
    for s in insurance_segments(ins_rows, clinic_id, doctor_id):
        if s["start"] > m_end:
            continue
        if s["end"] and s["end"] < m_start:
            continue
        overlapping.append({
            **s,
            "start": max(s["start"], m_start),
            "end": min(s["end"], m_end) if s["end"] else m_end,
        })
    if not overlapping:
        return {"labor": 0, "nhi": 0, "base": 0, "note": None}

    # 健保 / 投保額：該月最後一個 >0 的快照值，全額
    nhi = next((s["nhi"] for s in reversed(overlapping) if s["nhi"] > 0), 0)
    base = next((s["base"] for s in reversed(overlapping) if s["base"] > 0), 0)

    # 勞保：同額相鄰段合併後逐段按日比例
    merged: list[dict] = []
    for s in overlapping:
        if merged and merged[-1]["labor"] == s["labor"] \
                and s["start"] == merged[-1]["end"] + timedelta(days=1):
            merged[-1]["end"] = s["end"]
        else:
            merged.append(dict(s))

    labor_total = 0
    notes: list[str] = []
    for s in merged:
        amount = s["labor"]
        if amount <= 0:
            continue
        if s["start"] <= m_start and s["end"] >= m_end:
            labor_total += amount            # 整月在保 → 全額
        else:
            covered_days = min((s["end"] - s["start"]).days + 1, 30)
            prorated = round(amount / 30 * covered_days)
            labor_total += prorated
            notes.append(
                f"勞保按日比例 {covered_days}/30 天"
                f"（{amount:,} → {prorated:,}）"
            )

    # 健保非整月在保仍扣全額（規則：當月在保即全額），註記提示
    if nhi > 0:
        nhi_full_month = any(
            s["nhi"] > 0 and s["start"] <= m_start and s["end"] >= m_end
            for s in overlapping
        )
        if not nhi_full_month:
            notes.append("健保當月在保即扣全額")

    return {
        "labor": labor_total,
        "nhi": nhi,
        "base": base,
        "note": "；".join(notes) if notes else None,
    }


def current_insurance_snapshot(
    ins_rows: list[dict],
    clinic_id: int,
    doctor_id: int,
    on_date: date | None = None,
) -> dict:
    """該 (診所, 醫師) 在指定日（預設今天）的投保狀態快照（UI 帶入現行值用）。"""
    on_date = on_date or date.today()
    for s in reversed(insurance_segments(ins_rows, clinic_id, doctor_id)):
        if s["start"] <= on_date and (s["end"] is None or s["end"] >= on_date):
            return {"labor": s["labor"], "nhi": s["nhi"], "base": s["base"]}
    return {"labor": 0, "nhi": 0, "base": 0}


# ─── 在職狀態判斷（系統設定 UI 用）──────────────────────────


def doctor_employment_status(dc_rows: list[dict], today: date | None = None) -> dict[int, dict]:
    """
    依 doctor_clinic 全部列彙整每位醫師在職狀態。

    Returns:
        {doctor_id: {
            "active": bool,          # 今日（或未來）仍有有效角色列
            "last_end": date | None, # 全部角色都結束時的最後結束日
        }}
    """
    today = today or date.today()
    out: dict[int, dict] = {}
    by_doctor: dict[int, list[dict]] = {}
    for r in dc_rows:
        by_doctor.setdefault(r["doctor_id"], []).append(r)
    for did, rows in by_doctor.items():
        active = False
        ends: list[date] = []
        for r in rows:
            ef_to = parse_date(r.get("effective_to"))
            if ef_to is None or ef_to >= today:
                active = True
            else:
                ends.append(ef_to)
        out[did] = {
            "active": active,
            "last_end": max(ends) if (ends and not active) else None,
        }
    return out


def previous_day(d: date) -> date:
    return d - timedelta(days=1)


# ─── 圖表醫師排序（院長 2026-12-31）──────────────────────────
# 原則：先澤豐再澤沛；院內 負責醫(director) → 受雇醫(regular，依到職日) → 支援醫(support，依支援起日)。
ROLE_ORDER = {"director": 0, "regular": 1, "support": 2}
ROLE_LABEL = {"director": "負責醫", "regular": "受雇醫", "support": "支援醫"}
_UNCONFIGURED_ROLE_RANK = 9   # 不在 doctor_clinic 的 (診所, 醫師) → 排該診所最後、依姓名


def _ef_from(r: dict) -> date:
    return parse_date(r.get("effective_from")) or date.min


def doctor_order_keys(
    dc_rows: list[dict],
    service_month: str | None,
    clinic_order: list[int],
) -> dict[tuple[int, int], tuple]:
    """回傳 {(clinic_id, doctor_id): (診所序, 角色序, 到職日, doctor_id)}，直接當排序鍵。

    - 角色：取該月有效的配置列（active_dc_rows）；該月無有效列（已離職／尚未到職）用最新一列。
    - 到職日：該醫師在該診所所有配置列中最早的 effective_from（含已結束列；缺欄位視為最早）。
    - clinic_order：診所顯示順序（[澤豐 id, 澤沛 id]）；不在清單的診所排最後。
    """
    crank = {cid: i for i, cid in enumerate(clinic_order)}
    by_pair: dict[tuple[int, int], list[dict]] = {}
    for r in dc_rows:
        by_pair.setdefault((r["clinic_id"], r["doctor_id"]), []).append(r)
    active: dict[tuple[int, int], dict] = {}
    if service_month:
        for r in active_dc_rows(dc_rows, service_month):
            active[(r["clinic_id"], r["doctor_id"])] = r
    keys: dict[tuple[int, int], tuple] = {}
    for pair, rows in by_pair.items():
        role_row = active.get(pair) or max(rows, key=_ef_from)
        role = str(role_row.get("role") or "")
        keys[pair] = (
            crank.get(pair[0], len(crank)),
            ROLE_ORDER.get(role, 3),
            min(_ef_from(r) for r in rows),
            pair[1],
        )
    return keys


def doctor_sort_key(
    keys: dict[tuple[int, int], tuple],
    clinic_id: int,
    doctor_id: int,
    name: str = "",
    clinic_order: list[int] | tuple[int, ...] = (),
) -> tuple:
    """單一 (診所, 醫師) 的排序鍵；不在配置表 → 該診所最後、依姓名。"""
    k = keys.get((clinic_id, doctor_id))
    if k:
        return k
    crank = list(clinic_order).index(clinic_id) if clinic_id in clinic_order else len(clinic_order)
    return (crank, _UNCONFIGURED_ROLE_RANK, date.max, name)


def doctor_sort_key_any(
    keys: dict[tuple[int, int], tuple],
    doctor_id: int,
    name: str = "",
) -> tuple:
    """「全院」用：該醫師在各診所鍵中最前面的一個（先澤豐再澤沛、再角色、再到職日）。"""
    cands = [k for (c, d), k in keys.items() if d == doctor_id]
    return min(cands) if cands else (99, _UNCONFIGURED_ROLE_RANK, date.max, name)
